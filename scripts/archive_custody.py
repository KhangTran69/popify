"""Copy encrypted archives to an approved independent mounted backup store.

Only ciphertext is copied. An immutable manifest is the completion marker.
The digest detects corruption, not an attacker who can replace both files.
Keep the expected digest and provenance independently with the recovery custodian.
"""

import argparse
import hashlib
import json
import os
import re
import stat
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

CHUNK = 1024 * 1024
MAX_MANIFEST_BYTES = 4096
MAX_INVENTORY_ENTRIES = 10000
ARCHIVE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\.gpg")
DIGEST = re.compile(r"[0-9a-f]{64}")


def private_dir(path):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError("Require an owner-only archive directory")
    return info


def require_same_directory(path, before):
    after = private_dir(path)
    if (after.st_dev, after.st_ino) != (before.st_dev, before.st_ino):
        raise ValueError("Custody directory identity changed")


def validate_json_depth(value, maximum=32):
    """Independent structural limit; Python's recursion limit is configurable."""
    stack = [(value, 0)]
    while stack:
        item, depth = stack.pop()
        if depth > maximum:
            raise ValueError("Metadata nesting exceeds allowed depth")
        if isinstance(item, dict):
            stack.extend((child, depth + 1) for child in item.values())
        elif isinstance(item, list):
            stack.extend((child, depth + 1) for child in item)
    return value


def strict_json(raw):
    def unique_pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("Duplicate archive metadata field")
            result[key] = value
        return result

    def invalid_constant(_):
        raise ValueError("Invalid archive metadata constant")

    try:
        return validate_json_depth(
            json.loads(raw, object_pairs_hook=unique_pairs, parse_constant=invalid_constant)
        )
    except RecursionError:
        raise ValueError("Archive metadata nesting exceeds parser limit") from None


@contextmanager
def private_reader(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o077
            or info.st_size <= 0
        ):
            raise ValueError("Require a nonempty owner-only regular file")
        with os.fdopen(fd, "rb", closefd=False) as source:
            yield source, info
    finally:
        os.close(fd)


def fingerprint(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def require_same_file_name(path, before, parent):
    """Verify the named file and directory still identify the observed descriptor."""
    try:
        current = path.lstat()
        current_parent = path.parent.stat()
    except FileNotFoundError:
        raise ValueError("Archive name or directory changed while reading") from None
    if fingerprint(current) != fingerprint(before) or (
        current_parent.st_dev,
        current_parent.st_ino,
    ) != (parent.st_dev, parent.st_ino):
        raise ValueError("Archive name or directory changed while reading")


def read_digest(path, output=None, *, maximum_bytes=None):
    path = Path(path)
    parent = path.parent.stat()
    digest, size = hashlib.sha256(), 0
    with private_reader(path) as (source, before):
        if maximum_bytes is not None and before.st_size > maximum_bytes:
            raise ValueError("Archive exceeds configured size bound")
        while data := source.read(CHUNK):
            digest.update(data)
            size += len(data)
            if maximum_bytes is not None and size > maximum_bytes:
                raise ValueError("Archive exceeds configured size bound")
            if output is not None:
                output.write(data)
        if size != before.st_size or fingerprint(os.fstat(source.fileno())) != fingerprint(before):
            raise ValueError("Archive changed while reading")
        require_same_file_name(path, before, parent)
    return {"bytes": size, "sha256": digest.hexdigest()}


def verify_ciphertext_stream(source, before, expected, *, deadline=None):
    """Bind decryption to the verified bytes on the same open descriptor."""
    if before.st_size != expected["bytes"]:
        raise ValueError("Recovery ciphertext differs from verified receipt")
    digest = hashlib.sha256()
    size = 0
    while data := source.read(CHUNK):
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError("Recovery ciphertext verification budget exhausted")
        digest.update(data)
        size += len(data)
        if size > expected["bytes"]:
            raise ValueError("Recovery ciphertext differs from verified receipt")
    if (
        size != expected["bytes"]
        or digest.hexdigest() != expected["sha256"]
        or fingerprint(os.fstat(source.fileno())) != fingerprint(before)
    ):
        raise ValueError("Recovery ciphertext differs from verified receipt")
    source.seek(0)


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def archive_path(path):
    path = Path(path)
    private_dir(path.parent)
    if not ARCHIVE_NAME.fullmatch(path.name):
        raise ValueError("Use a simple unique .gpg archive name")
    return path


def manifest_path(archive):
    return archive.with_name(archive.name + ".manifest.json")


def read_manifest(archive):
    path = manifest_path(archive)
    parent = path.parent.stat()
    with private_reader(path) as (source, before):
        if before.st_size > MAX_MANIFEST_BYTES:
            raise ValueError("Invalid archive manifest size")
        data = strict_json(source.read(MAX_MANIFEST_BYTES + 1))
        if fingerprint(os.fstat(source.fileno())) != fingerprint(before):
            raise ValueError("Manifest changed while reading")
        require_same_file_name(path, before, parent)
    if (
        not isinstance(data, dict)
        or set(data) != {"version", "archive", "bytes", "sha256"}
        or type(data["version"]) is not int
        or data["version"] != 1
        or data["archive"] != archive.name
        or type(data["bytes"]) is not int
        or data["bytes"] <= 0
        or not isinstance(data["sha256"], str)
        or not DIGEST.fullmatch(data["sha256"])
    ):
        raise ValueError("Invalid archive manifest")
    return data


def verify(archive, expected_sha256=None):
    archive = archive_path(archive)
    parent = private_dir(archive.parent)
    receipt_path = manifest_path(archive)
    receipt_identity = receipt_path.lstat()
    archive_identity = archive.lstat()
    manifest = read_manifest(archive)
    if expected_sha256 is not None and (
        not DIGEST.fullmatch(expected_sha256) or manifest["sha256"] != expected_sha256
    ):
        raise ValueError("Archive differs from independently recorded digest")
    if read_digest(archive) != {"bytes": manifest["bytes"], "sha256": manifest["sha256"]}:
        raise ValueError("Archive integrity mismatch")
    require_same_file_name(receipt_path, receipt_identity, parent)
    require_same_file_name(archive, archive_identity, parent)
    require_same_directory(archive.parent, parent)
    return manifest


def publish_manifest(archive, manifest):
    destination = manifest_path(archive)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=archive.parent, prefix=".manifest-", delete=False
        ) as output:
            temporary = output.name
            output.write((json.dumps(manifest, sort_keys=True) + "\n").encode("ascii"))
            output.flush()
            os.fsync(output.fileno())
        try:
            os.link(temporary, destination, follow_symlinks=False)
        except FileExistsError:
            if read_manifest(archive) != manifest:
                raise ValueError("Conflicting immutable manifest") from None
        sync_dir(archive.parent)
    finally:
        if temporary is not None:
            os.unlink(temporary)


def copy_archive(source, destination_dir, *, require_distinct_device=True, expected_sha256=None):
    source = archive_path(source)
    destination_dir = Path(destination_dir)
    destination_info = private_dir(destination_dir)
    source_info = private_dir(source.parent)
    if source.parent.resolve() == destination_dir.resolve():
        raise ValueError("Source and destination must be distinct directories")
    if require_distinct_device and source_info.st_dev == destination_info.st_dev:
        raise ValueError("Require an independently mounted destination filesystem")
    destination = destination_dir / source.name
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=destination_dir, prefix=".ciphertext-", delete=False
        ) as output:
            temporary = Path(output.name)
            measured = read_digest(source, output)
            if expected_sha256 is not None and (
                not DIGEST.fullmatch(expected_sha256) or measured["sha256"] != expected_sha256
            ):
                raise ValueError("Source differs from independently recorded digest")
            output.flush()
            os.fsync(output.fileno())
        if read_digest(temporary) != measured:
            raise ValueError("Copied ciphertext failed verification")
        manifest = {"version": 1, "archive": source.name, **measured}
        require_same_directory(destination_dir, destination_info)
        # Reject an existing conflicting manifest before publishing new bytes.
        try:
            existing_manifest = read_manifest(destination)
        except FileNotFoundError:
            pass
        else:
            if existing_manifest != manifest:
                raise ValueError("Conflicting immutable manifest")
        try:
            os.link(temporary, destination, follow_symlinks=False)
        except FileExistsError:
            if read_digest(destination) != measured:
                raise ValueError("Conflicting immutable archive") from None
        sync_dir(destination_dir)
        publish_manifest(destination, manifest)
        result = verify(destination, measured["sha256"])
        require_same_directory(destination_dir, destination_info)
        return result
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def inventory(directory, *, older_than_days, now=None):
    """Report integrity and age of receipts; never delete an archive."""
    directory = Path(directory)
    private_dir(directory)
    current = time.time() if now is None else now
    result = {
        "verified": 0,
        "invalid_or_incomplete": 0,
        "older_than_threshold": 0,
        "oldest_receipt_seconds": None,
        "older_than_days": older_than_days,
    }
    names = set()
    with os.scandir(directory) as entries:
        for index, entry in enumerate(entries):
            if index >= MAX_INVENTORY_ENTRIES:
                raise ValueError("Archive inventory exceeds entry bound")
            name = entry.name.removesuffix(".manifest.json")
            if ARCHIVE_NAME.fullmatch(name):
                names.add(name)
    for name in names:
        archive = directory / name
        try:
            verify(archive)
            age = max(0, int(current - manifest_path(archive).lstat().st_mtime))
        except (OSError, ValueError):
            result["invalid_or_incomplete"] += 1
            continue
        result["verified"] += 1
        result["older_than_threshold"] += int(age >= older_than_days * 86400)
        result["oldest_receipt_seconds"] = max(result["oldest_receipt_seconds"] or 0, age)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    copy = sub.add_parser("copy")
    copy.add_argument("source")
    copy.add_argument("destination")
    copy.add_argument("--expected-sha256")
    copy.add_argument("--confirm-approved-target", action="store_true", required=True)
    copy.add_argument(
        "--confirm-disposable", action="store_true", help="CI-only same-filesystem simulation"
    )
    check = sub.add_parser("verify")
    check.add_argument("archive")
    check.add_argument("--expected-sha256", required=True)
    listing = sub.add_parser("inventory")
    listing.add_argument("directory")
    listing.add_argument("--older-than-days", type=int, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "copy":
            if args.confirm_disposable and not (
                os.environ.get("CI") == "true"
                and os.environ.get("POPIFY_CONFIRM_DISPOSABLE") == "1"
            ):
                parser.error("Same-filesystem simulation is disposable CI only")
            result = copy_archive(
                args.source,
                args.destination,
                require_distinct_device=not args.confirm_disposable,
                expected_sha256=args.expected_sha256,
            )
        elif args.command == "verify":
            result = verify(args.archive, args.expected_sha256)
        else:
            if not 1 <= args.older_than_days <= 36500:
                parser.error("Age threshold must be between 1 and 36500 days")
            result = inventory(args.directory, older_than_days=args.older_than_days)
        print(json.dumps(result, sort_keys=True))
        return 2 if result.get("invalid_or_incomplete") else 0
    except (OSError, ValueError):
        print(
            json.dumps(
                {
                    "status": "unavailable",
                    "detail": "Archive integrity or custody check failed; preserve existing files.",
                }
            )
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
