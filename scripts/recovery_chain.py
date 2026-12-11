"""Seal, replicate and verify one bounded PostgreSQL recovery set.

An independently held catalog digest authenticates the expected ciphertext
identities. A verified catalog is NOT evidence that a recovery key is usable
or that recovery succeeded. No command deletes WAL or retires keys.
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from contextlib import ExitStack
from pathlib import Path

from scripts.archive_custody import (
    copy_archive,
    fingerprint,
    private_dir,
    private_reader,
    read_digest,
    require_same_directory,
    sync_dir,
    validate_json_depth,
    verify,
)
from scripts.archive_lifecycle import custody_lock
from scripts.local_evidence import read_bounded
from scripts.wal_archive import inspect_entry, restore

HEX = re.compile(r"[0-9a-f]{64}")
LSN = re.compile(r"[0-9A-F]{1,8}/[0-9A-F]{1,8}")
KEY = re.compile(r"[0-9A-F]{40}")
TARGET = re.compile(r"[a-zA-Z0-9_]{1,63}")
MAX_SEGMENTS = 1024
MAX_CATALOG = 1024 * 1024
MAX_BACKUP_MANIFEST = 64 * 1024 * 1024
MAX_HISTORY = 64 * 1024
MAX_TIMELINES = 32


# Only fixed diagnostic codes are emitted in explicitly disposable CI.
# Never write exception contents, ciphertext, paths, recipients or digests.
SYNTHETIC_SEAL_ERRORS = {
    "Only a single-timeline backup range is supported": "manifest-timeline",
    "Invalid backup WAL range": "manifest-range",
    "Target precedes completed base backup": "target-before-base-end",
    "Invalid PostgreSQL LSN": "invalid-lsn",
    "Invalid timeline or WAL segment size": "invalid-segment-layout",
    "Recovery chain exceeds segment count bound": "segment-count",
    "Require a nonempty owner-only regular file": "file-permission",
    "Invalid archive manifest": "base-manifest",
    "Required encrypted base or custody receipt missing": "missing-base",
    "Required encrypted WAL or custody receipt missing": "missing-wal",
    "Required WAL entry directory missing": "missing-wal-directory",
    "Required WAL custody receipt missing": "missing-wal-receipt",
    "Required WAL ciphertext missing": "missing-wal-ciphertext",
    "Backup manifest missing": "missing-manifest",
    "Archive integrity mismatch": "base-ciphertext",
    "Invalid WAL receipt": "wal-receipt",
    "Invalid WAL receipt digest": "wal-digest",
    "WAL receipt exceeds configured size bound": "wal-size-bound",
    "Archived WAL ciphertext integrity mismatch": "wal-ciphertext",
    "Missing, duplicate or out-of-order WAL segment": "wal-sequence",
    "Invalid WAL catalog digest": "wal-catalog-digest",
    "Unexpected WAL segment length": "wal-plaintext-length",
    "Invalid recovery catalog archive list": "catalog-archive-count",
    "Invalid recovery catalog": "catalog-fields",
    "Invalid backup recovery range": "catalog-range",
}


def unique_json(raw):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("Duplicate JSON field")
            result[key] = value
        return result

    def invalid(_):
        raise ValueError("Invalid JSON constant")

    return json.loads(raw, object_pairs_hook=pairs, parse_constant=invalid)


def load_private(path, limit, *, expected_sha256=None, single_link=False):
    def parse(raw):
        if expected_sha256 is not None and hashlib.sha256(raw).hexdigest() != expected_sha256:
            raise ValueError("Recovery metadata differs from independent digest")
        try:
            return validate_json_depth(unique_json(raw))
        except RecursionError:
            raise ValueError("Recovery metadata nesting exceeds parser limit") from None

    if single_link:
        # Mutable health/witness inputs must still name the parsed file after
        # validation; the descriptor alone does not establish current custody.
        return read_bounded(path, limit, parse, private=True)
    with private_reader(path) as (source, before):
        if before.st_size > limit:
            raise ValueError("Recovery metadata exceeds size bound")
        raw = source.read(limit + 1)
        if len(raw) != before.st_size or fingerprint(os.fstat(source.fileno())) != fingerprint(
            before
        ):
            raise ValueError("Recovery metadata changed")
    return parse(raw)


def lsn_value(value):
    if not isinstance(value, str) or not LSN.fullmatch(value):
        raise ValueError("Invalid PostgreSQL LSN")
    high, low = value.split("/")
    return (int(high, 16) << 32) | int(low, 16)


def segment_names(timeline, start, end, size):
    if (
        type(timeline) is not int
        or not 1 <= timeline <= 0xFFFFFFFF
        or type(size) is not int
        or not 2**20 <= size <= 2**30
        or size & (size - 1)
    ):
        raise ValueError("Invalid timeline or WAL segment size")
    first, last = lsn_value(start), lsn_value(end)
    if last <= first:
        raise ValueError("Recovery target must follow backup start")
    first, last = first // size, (last - 1) // size
    if last - first + 1 > MAX_SEGMENTS:
        raise ValueError("Recovery chain exceeds segment count bound")
    per_log = 2**32 // size
    return [
        f"{timeline:08X}{number // per_log:08X}{number % per_log:08X}"
        for number in range(first, last + 1)
    ]


def read_history(path):
    with private_reader(Path(path)) as (source, before):
        if before.st_size > MAX_HISTORY:
            raise ValueError("Timeline history exceeds size bound")
        raw = source.read(MAX_HISTORY + 1)
        if len(raw) != before.st_size or fingerprint(os.fstat(source.fileno())) != fingerprint(
            before
        ):
            raise ValueError("Timeline history changed")
    return raw


def parse_history(raw, target_timeline):
    """PostgreSQL history records contain parent TLI, switch LSN and reason."""
    if not 1 < target_timeline <= 0xFFFFFFFF or len(raw) > MAX_HISTORY:
        raise ValueError("Invalid target timeline")
    result = []
    for line in raw.decode("utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 2)
        if len(parts) < 2 or not re.fullmatch(r"[0-9]{1,10}", parts[0]):
            raise ValueError("Invalid timeline history row")
        result.append({"timeline": int(parts[0]), "switch_lsn": parts[1].upper()})
    validate_history(result, target_timeline)
    return result


def validate_history(history, target_timeline):
    if (
        type(target_timeline) is not int
        or not 1 < target_timeline <= 0xFFFFFFFF
        or not isinstance(history, list)
        or not 1 <= len(history) <= MAX_TIMELINES
    ):
        raise ValueError("Invalid timeline ancestry")
    previous_tli, previous_lsn = 0, -1
    for item in history:
        if not isinstance(item, dict) or set(item) != {"timeline", "switch_lsn"}:
            raise ValueError("Invalid timeline ancestry row")
        timeline, switch = item["timeline"], lsn_value(item["switch_lsn"])
        if (
            type(timeline) is not int
            or not previous_tli < timeline < target_timeline
            or switch < previous_lsn
        ):
            raise ValueError("Conflicting timeline ancestry")
        previous_tli, previous_lsn = timeline, switch
    if history[0]["timeline"] != 1:
        raise ValueError("Timeline ancestry must start at timeline one")
    return history


def fork_names(base_timeline, start, end, target_lsn, segment_size, target_timeline, history):
    validate_history(history, target_timeline)
    branches = [item["timeline"] for item in history] + [target_timeline]
    if base_timeline not in branches[:-1]:
        raise ValueError("Base is not an ancestor of the selected timeline")
    index = branches.index(base_timeline)
    if lsn_value(end) > lsn_value(history[index]["switch_lsn"]):
        raise ValueError("Fork predates completed base backup")
    if lsn_value(target_lsn) <= lsn_value(history[-1]["switch_lsn"]):
        raise ValueError("Target must follow selected timeline fork")
    names = []
    cursor = start
    for item in history[index:]:
        switch = item["switch_lsn"]
        if lsn_value(switch) > lsn_value(cursor):
            names.extend(segment_names(item["timeline"], cursor, switch, segment_size))
        cursor = switch
    names.extend(segment_names(target_timeline, cursor, target_lsn, segment_size))
    # PostgreSQL may request histories for intermediate descendants too.
    histories = [f"{timeline:08X}.history" for timeline in branches[index + 1 :]]
    if len(names) > MAX_SEGMENTS or len(set(names)) != len(names):
        raise ValueError("Recovery chain exceeds bound or contains duplicate WAL")
    return histories + names


def post_promotion_names(
    base_timeline, start, end, target_lsn, segment_size, target_timeline, history
):
    """Version 3 includes complete ancestry, even when replay starts after a fork."""
    validate_history(history, target_timeline)
    branches = [item["timeline"] for item in history] + [target_timeline]
    if type(base_timeline) is not int or base_timeline not in branches or base_timeline == 1:
        raise ValueError("Post-promotion base must belong to the selected ancestry")
    index = branches.index(base_timeline)
    if lsn_value(start) < lsn_value(history[index - 1]["switch_lsn"]):
        raise ValueError("Base begins before its timeline promotion")
    if index == len(history):
        names = segment_names(base_timeline, start, target_lsn, segment_size)
    else:
        names = [
            name
            for name in fork_names(
                base_timeline, start, end, target_lsn, segment_size, target_timeline, history
            )
            if not name.endswith(".history")
        ]
    return [f"{timeline:08X}.history" for timeline in branches[1:]] + names


def backup_range(manifest, target_lsn, segment_size):
    data = load_private(Path(manifest), MAX_BACKUP_MANIFEST)
    ranges = data.get("WAL-Ranges") if isinstance(data, dict) else None
    if not isinstance(ranges, list) or len(ranges) != 1:
        raise ValueError("Only a single-timeline backup range is supported")
    entry = ranges[0]
    if not isinstance(entry, dict) or set(entry) != {"Timeline", "Start-LSN", "End-LSN"}:
        raise ValueError("Invalid backup WAL range")
    start, end, timeline = entry["Start-LSN"], entry["End-LSN"], entry["Timeline"]
    if not lsn_value(start) < lsn_value(end) <= lsn_value(target_lsn):
        raise ValueError("Target precedes completed base backup")
    return timeline, start, end, segment_names(timeline, start, target_lsn, segment_size)


def write_private(path, data):
    with path.open("xb") as output:
        os.fchmod(output.fileno(), 0o600)
        output.write((json.dumps(data, sort_keys=True) + "\n").encode("ascii"))
        output.flush()
        os.fsync(output.fileno())


def seal(
    root,
    manifest,
    *,
    cluster,
    target,
    target_lsn,
    segment_size,
    base_recipient,
    target_timeline=None,
    history_dir=None,
):
    root, manifest = Path(root), Path(manifest)
    private_dir(root)
    timeline, start, end, names = backup_range(manifest, target_lsn, segment_size)
    ancestry = None
    version = 1
    history_digests = {}
    if timeline > 1 and target_timeline is None:
        raise ValueError(
            "Post-promotion base requires explicit target timeline and complete history"
        )
    if target_timeline is not None:
        if type(target_timeline) is not int or not 1 < target_timeline <= 0xFFFFFFFF:
            raise ValueError("Invalid target timeline")
        if history_dir is None:
            raise ValueError("Explicit target timeline requires verified history files")
        history_dir = Path(history_dir)
        private_dir(history_dir)
        target_name = f"{target_timeline:08X}.history"
        target_raw = read_history(history_dir / target_name)
        ancestry = parse_history(target_raw, target_timeline)
        version = 3 if timeline > 1 else 2
        names = (post_promotion_names if version == 3 else fork_names)(
            timeline, start, end, target_lsn, segment_size, target_timeline, ancestry
        )
        for name in names:
            if name.endswith(".history"):
                child = int(name[:8], 16)
                raw = target_raw if name == target_name else read_history(history_dir / name)
                prefix = [item for item in ancestry if item["timeline"] < child]
                if parse_history(raw, child) != prefix:
                    raise ValueError("Conflicting intermediate timeline history")
                history_digests[name] = {
                    "bytes": len(raw),
                    "sha256": hashlib.sha256(raw).hexdigest(),
                }
    elif history_dir is not None:
        raise ValueError("History files require an explicit target timeline")
    # Identify which component is incomplete without exposing a private path
    # or changing the fail-closed publication contract.
    try:
        base = verify(root / "base.gpg")
    except FileNotFoundError:
        raise ValueError("Required encrypted base or custody receipt missing") from None
    try:
        manifest_sha256 = read_digest(manifest)["sha256"]
    except FileNotFoundError:
        raise ValueError("Backup manifest missing") from None
    wal_receipts = []
    for name in names:
        # File existence is only a diagnostic precondition; inspect_entry
        # still verifies immutable metadata, owner-only access and ciphertext.
        entry = root / "wal" / name
        if not entry.is_dir() and not entry.is_symlink():
            raise ValueError("Required WAL entry directory missing")
        if not (entry / "receipt.json").exists() and not (entry / "receipt.json").is_symlink():
            raise ValueError("Required WAL custody receipt missing")
        if not (entry / "segment.gpg").exists() and not (entry / "segment.gpg").is_symlink():
            raise ValueError("Required WAL ciphertext missing")
        try:
            wal_receipts.append(inspect_entry(root / "wal", name))
        except FileNotFoundError:
            raise ValueError("Required encrypted WAL or custody receipt missing") from None
    catalog = {
        "version": 1,
        "cluster": cluster,
        "target": target,
        "target_lsn": target_lsn,
        "timeline": timeline,
        "start_lsn": start,
        "backup_end_lsn": end,
        "segment_size": segment_size,
        "base": base,
        "base_manifest_sha256": manifest_sha256,
        "base_recipient": base_recipient,
        "wal": wal_receipts,
    }
    if ancestry is not None:
        catalog.update(
            {"version": version, "target_timeline": target_timeline, "ancestry": ancestry}
        )
        for entry in catalog["wal"]:
            if (
                entry["name"] in history_digests
                and entry["source"] != history_digests[entry["name"]]
            ):
                raise ValueError("History plaintext differs from archived receipt")
    validate_catalog(catalog)
    # No partial catalog is visible to a reader.
    with tempfile.TemporaryDirectory(prefix=".catalog-", dir=root) as temporary:
        path = Path(temporary) / "catalog.json"
        write_private(path, catalog)
        try:
            os.link(path, root / "catalog.json", follow_symlinks=False)
        except FileExistsError:
            if load_private(root / "catalog.json", MAX_CATALOG) != catalog:
                raise ValueError("Conflicting recovery catalog") from None
        sync_dir(root)
    return read_digest(root / "catalog.json")["sha256"]


def valid_digest(value):
    return isinstance(value, str) and HEX.fullmatch(value) is not None


def validate_catalog(catalog):
    fields = {
        "version",
        "cluster",
        "target",
        "target_lsn",
        "timeline",
        "start_lsn",
        "backup_end_lsn",
        "segment_size",
        "base",
        "base_manifest_sha256",
        "base_recipient",
        "wal",
    }
    if isinstance(catalog, dict) and catalog.get("version") in (2, 3):
        fields |= {"target_timeline", "ancestry"}
    if (
        not isinstance(catalog, dict)
        or set(catalog) != fields
        or type(catalog["version"]) is not int
        or catalog["version"] not in (1, 2, 3)
        or not isinstance(catalog["cluster"], str)
        or not re.fullmatch(r"[0-9]{1,20}", catalog["cluster"])
        or not isinstance(catalog["target"], str)
        or not TARGET.fullmatch(catalog["target"])
        or not isinstance(catalog["base_recipient"], str)
        or not KEY.fullmatch(catalog["base_recipient"])
        or not valid_digest(catalog["base_manifest_sha256"])
    ):
        raise ValueError("Invalid recovery catalog")
    if (
        not lsn_value(catalog["start_lsn"])
        < lsn_value(catalog["backup_end_lsn"])
        <= lsn_value(catalog["target_lsn"])
    ):
        raise ValueError("Invalid backup recovery range")
    if catalog["version"] in (2, 3):
        selector = post_promotion_names if catalog["version"] == 3 else fork_names
        names = selector(
            catalog["timeline"],
            catalog["start_lsn"],
            catalog["backup_end_lsn"],
            catalog["target_lsn"],
            catalog["segment_size"],
            catalog["target_timeline"],
            catalog["ancestry"],
        )
    else:
        names = segment_names(
            catalog["timeline"],
            catalog["start_lsn"],
            catalog["target_lsn"],
            catalog["segment_size"],
        )
    base, wal = catalog["base"], catalog["wal"]
    if (
        not isinstance(base, dict)
        or set(base) != {"version", "archive", "bytes", "sha256"}
        or type(base["version"]) is not int
        or base["version"] != 1
        or base["archive"] != "base.gpg"
        or type(base["bytes"]) is not int
        or base["bytes"] <= 0
        or not valid_digest(base["sha256"])
        or not isinstance(wal, list)
        or len(wal) != len(names)
    ):
        raise ValueError("Invalid recovery catalog archive list")
    for expected, item in zip(names, wal, strict=True):
        if (
            not isinstance(item, dict)
            or set(item) != {"version", "name", "recipient", "source", "ciphertext"}
            or type(item["version"]) is not int
            or item["version"] != 1
            or item["name"] != expected
            or not isinstance(item["recipient"], str)
            or not KEY.fullmatch(item["recipient"])
        ):
            raise ValueError("Missing, duplicate or out-of-order WAL segment")
        for part in ("source", "ciphertext"):
            value = item[part]
            if (
                not isinstance(value, dict)
                or set(value) != {"bytes", "sha256"}
                or type(value["bytes"]) is not int
                or value["bytes"] <= 0
                or not valid_digest(value["sha256"])
            ):
                raise ValueError("Invalid WAL catalog digest")
        if expected.endswith(".history"):
            if item["source"]["bytes"] > MAX_HISTORY:
                raise ValueError("Unexpected timeline history length")
        elif item["source"]["bytes"] != catalog["segment_size"]:
            raise ValueError("Unexpected WAL segment length")
    return catalog


def verify_set(root, expected_digest):
    root = Path(root)
    private_dir(root)
    path = root / "catalog.json"
    if not valid_digest(expected_digest):
        raise ValueError("Recovery catalog differs from independent digest")
    catalog = validate_catalog(load_private(path, MAX_CATALOG, expected_sha256=expected_digest))
    if verify(root / "base.gpg", catalog["base"]["sha256"]) != catalog["base"]:
        raise ValueError("Base backup receipt mismatch")
    for entry in catalog["wal"]:
        if inspect_entry(root / "wal", entry["name"]) != entry:
            raise ValueError("WAL receipt mismatch")
    if read_digest(path, maximum_bytes=MAX_CATALOG)["sha256"] != expected_digest:
        raise ValueError("Recovery catalog changed")
    return catalog


def copy_private(source, destination):
    with private_reader(source) as (handle, before), destination.open("xb") as output:
        os.fchmod(output.fileno(), 0o600)
        shutil.copyfileobj(handle, output, length=1024 * 1024)
        output.flush()
        os.fsync(output.fileno())
        if fingerprint(os.fstat(handle.fileno())) != fingerprint(before):
            raise ValueError("Recovery set source changed")


def replicate(source, destination, expected_digest, *, require_distinct_device=True):
    source, destination = Path(source), Path(destination)
    if (
        source.resolve() == destination.resolve()
        or source.resolve() in destination.resolve().parents
        or destination.resolve() in source.resolve().parents
    ):
        raise ValueError("Require an independent non-nested recovery set destination")
    with ExitStack() as locks:
        for directory in sorted({source.parent.resolve(), destination.parent.resolve()}):
            locks.enter_context(custody_lock(directory))
        return replicate_locked(
            source, destination, expected_digest, require_distinct_device=require_distinct_device
        )


def replicate_locked(source, destination, expected_digest, *, require_distinct_device):
    source_info, target_info = private_dir(source), private_dir(destination.parent)
    if source.resolve() == destination.resolve() or (
        require_distinct_device and source_info.st_dev == target_info.st_dev
    ):
        raise ValueError("Require an independent recovery set destination")
    catalog = verify_set(source, expected_digest)
    if destination.exists() or destination.is_symlink():
        result = verify_set(destination, expected_digest)
        require_same_directory(destination.parent, target_info)
        return result
    stage = Path(tempfile.mkdtemp(prefix=".set-incomplete-", dir=destination.parent))
    try:
        copy_archive(
            source / "base.gpg",
            stage,
            require_distinct_device=False,
            expected_sha256=catalog["base"]["sha256"],
        )
        (stage / "wal").mkdir(mode=0o700)
        for entry in catalog["wal"]:
            name = entry["name"]
            folder = stage / "wal" / name
            folder.mkdir(mode=0o700)
            for filename in ("segment.gpg", "receipt.json"):
                copy_private(source / "wal" / name / filename, folder / filename)
            sync_dir(folder)
        sync_dir(stage / "wal")
        copy_private(source / "catalog.json", stage / "catalog.json")
        verify_set(stage, expected_digest)
        sync_dir(stage)
        require_same_directory(destination.parent, target_info)
        try:
            stage.rename(destination)
        except OSError:
            result = verify_set(destination, expected_digest)
            require_same_directory(destination.parent, target_info)
            return result
        sync_dir(destination.parent)
        result = verify_set(destination, expected_digest)
        require_same_directory(destination.parent, target_info)
        return result
    finally:
        if stage.exists():
            shutil.rmtree(stage)


def restore_wal(root, destination, expected_digest):
    root, destination = Path(root), Path(destination)
    private_dir(destination.parent)
    catalog = verify_set(root, expected_digest)
    if destination.exists() or destination.is_symlink():
        raise ValueError("Restore destination must not exist")
    stage = Path(tempfile.mkdtemp(prefix=".wal-restore-", dir=destination.parent))
    try:
        for entry in catalog["wal"]:
            restore(
                root / "wal", entry["name"], stage / entry["name"], entry["ciphertext"]["sha256"]
            )
        if catalog["version"] in (2, 3):
            for entry in catalog["wal"]:
                name = entry["name"]
                if name.endswith(".history"):
                    child = int(name[:8], 16)
                    prefix = [item for item in catalog["ancestry"] if item["timeline"] < child]
                    if parse_history(read_history(stage / name), child) != prefix:
                        raise ValueError("Decrypted history conflicts with catalog ancestry")
        sync_dir(stage)
        stage.rename(destination)
        sync_dir(destination.parent)
    finally:
        if stage.exists():
            shutil.rmtree(stage)
    return catalog


def recovery_target_settings(catalog):
    """Choose an exact recorded LSN and explicit timeline, never latest.

    The catalog target LSN is the end position returned by pg_create_restore_point.
    Stop before the next record at or beyond that boundary. Pause is the safe
    default; promotion requires separate reconciliation and authorization.
    """
    catalog = validate_catalog(catalog)
    timeline = catalog.get("target_timeline", catalog["timeline"])
    return (
        f"recovery_target_lsn = '{catalog['target_lsn']}'\n"
        f"recovery_target_timeline = '{timeline}'\n"
        "recovery_target_inclusive = false\n"
        "recovery_target_action = 'pause'\n"
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="mode", required=True)
    names = sub.add_parser("names")
    names.add_argument("manifest")
    names.add_argument("--target-lsn", required=True)
    names.add_argument("--segment-size", type=int, required=True)
    create = sub.add_parser("seal")
    create.add_argument("root")
    create.add_argument("manifest")
    create.add_argument("--cluster", required=True)
    create.add_argument("--target", required=True)
    create.add_argument("--target-lsn", required=True)
    create.add_argument("--segment-size", type=int, required=True)
    create.add_argument("--base-recipient", required=True)
    create.add_argument("--target-timeline", type=int)
    create.add_argument("--history-dir")
    create.add_argument("--diagnose-disposable", action="store_true")
    for mode in ("verify", "replicate", "restore-wal", "target-settings"):
        cmd = sub.add_parser(mode)
        cmd.add_argument("root")
        if mode in ("replicate", "restore-wal"):
            cmd.add_argument("destination")
        cmd.add_argument("--expected-sha256", required=True)
        if mode == "replicate":
            cmd.add_argument("--confirm-approved-target", action="store_true", required=True)
            cmd.add_argument("--confirm-disposable", action="store_true")
    args = parser.parse_args(argv)
    if (
        args.mode == "seal"
        and args.diagnose_disposable
        and not (
            os.environ.get("CI") == "true" and os.environ.get("POPIFY_CONFIRM_DISPOSABLE") == "1"
        )
    ):
        parser.error("Synthetic seal diagnostics are disposable CI only")
    try:
        if args.mode == "names":
            print("\n".join(backup_range(args.manifest, args.target_lsn, args.segment_size)[3]))
            return 0
        if args.mode == "seal":
            print(
                seal(
                    args.root,
                    args.manifest,
                    cluster=args.cluster,
                    target=args.target,
                    target_lsn=args.target_lsn,
                    segment_size=args.segment_size,
                    base_recipient=args.base_recipient,
                    target_timeline=args.target_timeline,
                    history_dir=args.history_dir,
                )
            )
            return 0
        if args.mode == "replicate":
            if args.confirm_disposable and not (
                os.environ.get("CI") == "true"
                and os.environ.get("POPIFY_CONFIRM_DISPOSABLE") == "1"
            ):
                parser.error("Same-filesystem simulation is disposable CI only")
            catalog = replicate(
                args.root,
                args.destination,
                args.expected_sha256,
                require_distinct_device=not args.confirm_disposable,
            )
        elif args.mode == "restore-wal":
            catalog = restore_wal(args.root, args.destination, args.expected_sha256)
        else:
            catalog = verify_set(args.root, args.expected_sha256)
        if args.mode == "target-settings":
            print(recovery_target_settings(catalog), end="")
            return 0
        print(
            json.dumps(
                {
                    "status": "verified",
                    "wal_segments": len(catalog["wal"]),
                    "required_recipients": len(
                        {catalog["base_recipient"], *(item["recipient"] for item in catalog["wal"])}
                    ),
                }
            )
        )
        return 0
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        if args.mode == "seal" and args.diagnose_disposable:
            if isinstance(exc, ValueError):
                reason = SYNTHETIC_SEAL_ERRORS.get(str(exc), "unclassified-validation")
            elif isinstance(exc, FileNotFoundError):
                reason = "missing-object"
            elif isinstance(exc, OSError):
                reason = "filesystem-operation"
            else:
                reason = "external-subprocess"
            print(f"CI recovery catalog seal failed at {reason}", file=sys.stderr)
        print(
            json.dumps(
                {
                    "status": "unavailable",
                    "detail": "Recovery set verification failed; preserve all copies and inspect privately.",
                }
            )
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
