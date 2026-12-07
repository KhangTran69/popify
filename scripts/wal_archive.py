"""Private PostgreSQL WAL archive command with immutable encrypted segments.

Use a dedicated public-only GPG keyring and an independently mounted custody
filesystem. Never acknowledge an incomplete or conflicting archive.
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
    fingerprint,
    private_dir,
    private_reader,
    read_digest,
    require_same_directory,
    strict_json,
    sync_dir,
    verify_ciphertext_stream,
)

WAL_NAME = re.compile(r"(?:[0-9A-F]{24}|[0-9A-F]{8}\.history|[0-9A-F]{24}\.[0-9A-F]{8}\.backup)")
RECIPIENT = re.compile(r"[0-9A-Fa-f]{40}")
DIGEST = re.compile(r"[0-9a-f]{64}")
MAX_WAL_BYTES = 2**30
MAX_METADATA_BYTES = 2**20
MAX_CIPHERTEXT_BYTES = MAX_WAL_BYTES + 4 * 2**20


def validate_name(name):
    if not WAL_NAME.fullmatch(name):
        raise ValueError("Invalid PostgreSQL archive name")


def command(*args, **kwargs):
    return subprocess.run(
        ["gpg", "--batch", "--no-tty", *args],
        check=True,
        stderr=subprocess.DEVNULL,
        timeout=120,
        **kwargs,
    )


def require_public_keyring(recipient):
    if not RECIPIENT.fullmatch(recipient):
        raise ValueError("Require verified full recipient fingerprint")
    command("--list-keys", recipient, stdout=subprocess.DEVNULL)
    keys = command("--with-colons", "--list-secret-keys", stdout=subprocess.PIPE).stdout
    if any(line.startswith((b"sec:", b"ssb:")) for line in keys.splitlines()):
        raise ValueError("Archive keyring must contain only public keys")


def inspect_entry(root, name):
    validate_name(name)
    root = Path(root)
    private_dir(root)
    entry = root / name
    private_dir(entry)
    with private_reader(entry / "receipt.json") as (source, info):
        if info.st_size > 4096:
            raise ValueError("Invalid WAL receipt size")
        receipt = strict_json(source.read(4097))
        if fingerprint(os.fstat(source.fileno())) != fingerprint(info):
            raise ValueError("WAL receipt changed while reading")
    if (
        not isinstance(receipt, dict)
        or set(receipt) != {"version", "name", "recipient", "source", "ciphertext"}
        or type(receipt["version"]) is not int
        or receipt["version"] != 1
        or receipt["name"] != name
        or not isinstance(receipt["recipient"], str)
        or not RECIPIENT.fullmatch(receipt["recipient"])
    ):
        raise ValueError("Invalid WAL receipt")
    for key in ("source", "ciphertext"):
        item = receipt[key]
        if (
            not isinstance(item, dict)
            or set(item) != {"bytes", "sha256"}
            or type(item["bytes"]) is not int
            or item["bytes"] <= 0
            or not isinstance(item["sha256"], str)
            or not DIGEST.fullmatch(item["sha256"])
        ):
            raise ValueError("Invalid WAL receipt digest")
    source_bound = MAX_WAL_BYTES if len(name) == 24 else MAX_METADATA_BYTES
    if (
        receipt["source"]["bytes"] > source_bound
        or receipt["ciphertext"]["bytes"] > MAX_CIPHERTEXT_BYTES
    ):
        raise ValueError("WAL receipt exceeds configured size bound")
    if (
        read_digest(entry / "segment.gpg", maximum_bytes=MAX_CIPHERTEXT_BYTES)
        != receipt["ciphertext"]
    ):
        raise ValueError("Archived WAL ciphertext integrity mismatch")
    return receipt


def archive(source, name, root, recipient, *, require_distinct_device=True):
    validate_name(name)
    source, root = Path(source), Path(root)
    root_info = private_dir(root)
    recipient = recipient.upper()
    require_public_keyring(recipient)
    with private_reader(source) as (handle, before):
        if require_distinct_device and before.st_dev == root_info.st_dev:
            raise ValueError("Require independently mounted WAL custody storage")
        source_bound = MAX_WAL_BYTES if len(name) == 24 else MAX_METADATA_BYTES
        measured = read_digest(source, maximum_bytes=source_bound)
        if fingerprint(os.fstat(handle.fileno())) != fingerprint(before):
            raise ValueError("WAL source changed")
        try:
            existing = inspect_entry(root, name)
        except FileNotFoundError:
            # An incomplete published entry must never be replaced.
            if (root / name).exists() or (root / name).is_symlink():
                raise ValueError("Incomplete immutable WAL entry") from None
        else:
            if existing["source"] != measured:
                raise ValueError("Conflicting archived WAL segment")
            # Key rotation affects new segments. Existing valid segments keep
            # their original recipient and must retain matching recovery keys.
            sync_dir(root / name)
            sync_dir(root)
            require_same_directory(root, root_info)
            return existing
        stage = Path(tempfile.mkdtemp(prefix=".wal-incomplete-", dir=root))
        try:
            encrypted = stage / "segment.gpg"
            with encrypted.open("xb") as output:
                os.fchmod(output.fileno(), 0o600)
                command(
                    "--trust-model",
                    "always",
                    "--recipient",
                    recipient,
                    "--encrypt",
                    stdin=handle,
                    stdout=output,
                )
                output.flush()
                os.fsync(output.fileno())
            if (
                fingerprint(os.fstat(handle.fileno())) != fingerprint(before)
                or read_digest(source, maximum_bytes=source_bound) != measured
            ):
                raise ValueError("WAL source changed during encryption")
            receipt = {
                "version": 1,
                "name": name,
                "recipient": recipient,
                "source": measured,
                "ciphertext": read_digest(encrypted, maximum_bytes=MAX_CIPHERTEXT_BYTES),
            }
            with (stage / "receipt.json").open("xb") as output:
                os.fchmod(output.fileno(), 0o600)
                output.write((json.dumps(receipt, sort_keys=True) + "\n").encode("ascii"))
                output.flush()
                os.fsync(output.fileno())
            sync_dir(stage)
            require_same_directory(root, root_info)
            # A complete directory is the atomic publication marker. A racing
            # publisher cannot replace a nonempty committed directory.
            try:
                stage.rename(root / name)
            except OSError:
                existing = inspect_entry(root, name)
                if existing["source"] != measured:
                    raise ValueError("Conflicting archived WAL segment") from None
                receipt = existing
            sync_dir(root)
            require_same_directory(root, root_info)
            return receipt
        finally:
            if stage.exists():
                shutil.rmtree(stage)


def restore(root, name, destination, expected_sha256):
    receipt = inspect_entry(root, name)
    if not DIGEST.fullmatch(expected_sha256) or receipt["ciphertext"]["sha256"] != expected_sha256:
        raise ValueError("WAL differs from independently recorded ciphertext digest")
    destination = Path(destination)
    private_dir(destination.parent)
    with tempfile.NamedTemporaryFile(
        dir=destination.parent, prefix=".wal-restore-", delete=False
    ) as output:
        temporary = Path(output.name)
        try:
            with private_reader(Path(root) / name / "segment.gpg") as (source, before):
                verify_ciphertext_stream(source, before, receipt["ciphertext"])
                command("--decrypt", stdin=source, stdout=output)
                if fingerprint(os.fstat(source.fileno())) != fingerprint(before):
                    raise ValueError("WAL ciphertext changed")
            output.flush()
            os.fsync(output.fileno())
            if read_digest(temporary, maximum_bytes=MAX_WAL_BYTES) != receipt["source"]:
                raise ValueError("Decrypted WAL integrity mismatch")
            os.link(temporary, destination, follow_symlinks=False)
            sync_dir(destination.parent)
        finally:
            temporary.unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="mode", required=True)
    save = sub.add_parser("archive")
    save.add_argument("source")
    save.add_argument("name")
    save.add_argument("root")
    save.add_argument("recipient")
    save.add_argument("--confirm-disposable", action="store_true")
    recover = sub.add_parser("restore")
    recover.add_argument("root")
    recover.add_argument("name")
    recover.add_argument("destination")
    recover.add_argument("--expected-sha256", required=True)
    args = parser.parse_args(argv)
    try:
        if args.mode == "archive":
            if args.confirm_disposable and not (
                os.environ.get("CI") == "true"
                and os.environ.get("POPIFY_CONFIRM_DISPOSABLE") == "1"
            ):
                parser.error("Same-filesystem simulation is disposable CI only")
            archive(
                args.source,
                args.name,
                args.root,
                args.recipient,
                require_distinct_device=not args.confirm_disposable,
            )
        else:
            restore(args.root, args.name, args.destination, args.expected_sha256)
        return 0
    except (OSError, ValueError, subprocess.SubprocessError):
        print("WAL custody operation failed; inspect private storage, keyring and archive health.")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
