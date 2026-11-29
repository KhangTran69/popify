"""Seal, replicate and verify one bounded, same-timeline PostgreSQL recovery set.

An independently held catalog digest authenticates the expected ciphertext
identities. A verified catalog is NOT evidence that a recovery key is usable
or that recovery succeeded. No command deletes WAL or retires keys.
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from scripts.archive_custody import (
    copy_archive,
    fingerprint,
    private_dir,
    private_reader,
    read_digest,
    require_same_directory,
    sync_dir,
    verify,
)
from scripts.wal_archive import inspect_entry, restore

HEX = re.compile(r"[0-9a-f]{64}")
LSN = re.compile(r"[0-9A-F]{1,8}/[0-9A-F]{1,8}")
KEY = re.compile(r"[0-9A-F]{40}")
TARGET = re.compile(r"[a-zA-Z0-9_]{1,63}")
MAX_SEGMENTS = 1024
MAX_CATALOG = 1024 * 1024
MAX_BACKUP_MANIFEST = 64 * 1024 * 1024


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


def load_private(path, limit):
    with private_reader(path) as (source, before):
        if before.st_size > limit:
            raise ValueError("Recovery metadata exceeds size bound")
        raw = source.read(limit + 1)
        if len(raw) != before.st_size or fingerprint(os.fstat(source.fileno())) != fingerprint(before):
            raise ValueError("Recovery metadata changed")
    return unique_json(raw)


def lsn_value(value):
    if not isinstance(value, str) or not LSN.fullmatch(value):
        raise ValueError("Invalid PostgreSQL LSN")
    high, low = value.split("/")
    return (int(high, 16) << 32) | int(low, 16)


def segment_names(timeline, start, end, size):
    if (type(timeline) is not int or not 1 <= timeline <= 0xFFFFFFFF
            or type(size) is not int or not 2**20 <= size <= 2**30 or size & (size - 1)):
        raise ValueError("Invalid timeline or WAL segment size")
    first, last = lsn_value(start), lsn_value(end)
    if last <= first:
        raise ValueError("Recovery target must follow backup start")
    first, last = first // size, (last - 1) // size
    if last - first + 1 > MAX_SEGMENTS:
        raise ValueError("Recovery chain exceeds segment count bound")
    per_log = 2**32 // size
    return [f"{timeline:08X}{number // per_log:08X}{number % per_log:08X}"
            for number in range(first, last + 1)]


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


def seal(root, manifest, *, cluster, target, target_lsn, segment_size, base_recipient):
    root, manifest = Path(root), Path(manifest)
    private_dir(root)
    timeline, start, end, names = backup_range(manifest, target_lsn, segment_size)
    base = verify(root / "base.gpg")
    catalog = {"version": 1, "cluster": cluster, "target": target, "target_lsn": target_lsn,
               "timeline": timeline, "start_lsn": start, "backup_end_lsn": end,
               "segment_size": segment_size, "base": base,
               "base_manifest_sha256": read_digest(manifest)["sha256"], "base_recipient": base_recipient,
               "wal": [inspect_entry(root / "wal", name) for name in names]}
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
    fields = {"version", "cluster", "target", "target_lsn", "timeline", "start_lsn", "backup_end_lsn",
              "segment_size", "base", "base_manifest_sha256", "base_recipient", "wal"}
    if (not isinstance(catalog, dict) or set(catalog) != fields
            or type(catalog["version"]) is not int or catalog["version"] != 1
            or not isinstance(catalog["cluster"], str) or not re.fullmatch(r"[0-9]{1,20}", catalog["cluster"])
            or not isinstance(catalog["target"], str) or not TARGET.fullmatch(catalog["target"])
            or not isinstance(catalog["base_recipient"], str) or not KEY.fullmatch(catalog["base_recipient"])
            or not valid_digest(catalog["base_manifest_sha256"])):
        raise ValueError("Invalid recovery catalog")
    if not lsn_value(catalog["start_lsn"]) < lsn_value(catalog["backup_end_lsn"]) <= lsn_value(catalog["target_lsn"]):
        raise ValueError("Invalid backup recovery range")
    names = segment_names(catalog["timeline"], catalog["start_lsn"], catalog["target_lsn"], catalog["segment_size"])
    base, wal = catalog["base"], catalog["wal"]
    if (not isinstance(base, dict) or set(base) != {"version", "archive", "bytes", "sha256"}
            or type(base["version"]) is not int or base["version"] != 1 or base["archive"] != "base.gpg"
            or type(base["bytes"]) is not int or base["bytes"] <= 0 or not valid_digest(base["sha256"])
            or not isinstance(wal, list) or len(wal) != len(names)):
        raise ValueError("Invalid recovery catalog archive list")
    for expected, item in zip(names, wal, strict=True):
        if (not isinstance(item, dict) or set(item) != {"version", "name", "recipient", "source", "ciphertext"}
                or type(item["version"]) is not int or item["version"] != 1 or item["name"] != expected
                or not isinstance(item["recipient"], str) or not KEY.fullmatch(item["recipient"])):
            raise ValueError("Missing, duplicate or out-of-order WAL segment")
        for part in ("source", "ciphertext"):
            value = item[part]
            if (not isinstance(value, dict) or set(value) != {"bytes", "sha256"}
                    or type(value["bytes"]) is not int or value["bytes"] <= 0 or not valid_digest(value["sha256"])):
                raise ValueError("Invalid WAL catalog digest")
        if item["source"]["bytes"] != catalog["segment_size"]:
            raise ValueError("Unexpected WAL segment length")
    return catalog


def verify_set(root, expected_digest):
    root = Path(root)
    private_dir(root)
    path = root / "catalog.json"
    if not valid_digest(expected_digest) or read_digest(path)["sha256"] != expected_digest:
        raise ValueError("Recovery catalog differs from independent digest")
    catalog = validate_catalog(load_private(path, MAX_CATALOG))
    if verify(root / "base.gpg", catalog["base"]["sha256"]) != catalog["base"]:
        raise ValueError("Base backup receipt mismatch")
    for entry in catalog["wal"]:
        if inspect_entry(root / "wal", entry["name"]) != entry:
            raise ValueError("WAL receipt mismatch")
    if read_digest(path)["sha256"] != expected_digest:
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
    source_info, target_info = private_dir(source), private_dir(destination.parent)
    if source.resolve() == destination.resolve() or (require_distinct_device and source_info.st_dev == target_info.st_dev):
        raise ValueError("Require an independent recovery set destination")
    catalog = verify_set(source, expected_digest)
    if destination.exists() or destination.is_symlink():
        result = verify_set(destination, expected_digest)
        require_same_directory(destination.parent, target_info)
        return result
    stage = Path(tempfile.mkdtemp(prefix=".set-incomplete-", dir=destination.parent))
    try:
        copy_archive(source / "base.gpg", stage, require_distinct_device=False,
                     expected_sha256=catalog["base"]["sha256"])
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
            restore(root / "wal", entry["name"], stage / entry["name"], entry["ciphertext"]["sha256"])
        sync_dir(stage)
        stage.rename(destination)
        sync_dir(destination.parent)
    finally:
        if stage.exists():
            shutil.rmtree(stage)
    return catalog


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
    for mode in ("verify", "replicate", "restore-wal"):
        cmd = sub.add_parser(mode)
        cmd.add_argument("root")
        if mode != "verify":
            cmd.add_argument("destination")
        cmd.add_argument("--expected-sha256", required=True)
        if mode == "replicate":
            cmd.add_argument("--confirm-approved-target", action="store_true", required=True)
            cmd.add_argument("--confirm-disposable", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.mode == "names":
            print("\n".join(backup_range(args.manifest, args.target_lsn, args.segment_size)[3]))
            return 0
        if args.mode == "seal":
            print(seal(args.root, args.manifest, cluster=args.cluster, target=args.target,
                       target_lsn=args.target_lsn, segment_size=args.segment_size, base_recipient=args.base_recipient))
            return 0
        if args.mode == "replicate":
            if args.confirm_disposable and not (os.environ.get("CI") == "true"
                    and os.environ.get("POPIFY_CONFIRM_DISPOSABLE") == "1"):
                parser.error("Same-filesystem simulation is disposable CI only")
            catalog = replicate(args.root, args.destination, args.expected_sha256,
                                require_distinct_device=not args.confirm_disposable)
        elif args.mode == "restore-wal":
            catalog = restore_wal(args.root, args.destination, args.expected_sha256)
        else:
            catalog = verify_set(args.root, args.expected_sha256)
        print(json.dumps({"status": "verified", "wal_segments": len(catalog["wal"]),
                          "required_recipients": len({catalog["base_recipient"], *(item["recipient"] for item in catalog["wal"])})}))
        return 0
    except (OSError, ValueError, subprocess.SubprocessError):
        print(json.dumps({"status": "unavailable", "detail": "Recovery set verification failed; preserve all copies and inspect privately."}))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
