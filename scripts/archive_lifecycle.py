"""Custodian-only rotation and redundant ciphertext pruning.

Do not run on live data without an approved retention/key-custody procedure.
Neither operation removes the last copy or automatically prunes WAL chains.
"""

import argparse
import fcntl
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path

from scripts.archive_custody import (
    DIGEST,
    archive_path,
    fingerprint,
    manifest_path,
    private_dir,
    private_reader,
    publish_manifest,
    read_digest,
    read_manifest,
    require_same_directory,
    strict_json,
    sync_dir,
    verify,
)
from scripts.local_evidence import read_bounded

FINGERPRINT = re.compile(r"[0-9A-Fa-f]{40}")
ROTATION_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,80}")


@contextmanager
def custody_lock(directory):
    """Serialize custodian lifecycle operations in an owner-only directory."""
    directory = Path(directory)
    before = private_dir(directory)
    directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        opened = os.fstat(directory_fd)
        if (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
            raise ValueError("Custody directory changed before lock acquisition")
        fd = os.open(
            ".lifecycle.lock",
            os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK,
            0o600,
            dir_fd=directory_fd,
        )
        try:

            def check_identity():
                info = os.fstat(fd)
                named = os.stat(".lifecycle.lock", dir_fd=directory_fd, follow_symlinks=False)
                current = private_dir(directory)
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_uid != os.geteuid()
                    or info.st_mode & 0o077
                    or info.st_nlink != 1
                    or (info.st_dev, info.st_ino) != (named.st_dev, named.st_ino)
                    or (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino)
                ):
                    raise ValueError("Invalid or replaced custody lock")

            check_identity()
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            check_identity()
            yield
            check_identity()
        finally:
            os.close(fd)
    finally:
        os.close(directory_fd)


def prune_redundant(
    source,
    retained,
    expected_sha256,
    *,
    minimum_receipt_age_days,
    apply=False,
    require_distinct_device=True,
    now=None,
):
    """Delete only an explicitly named verified redundant copy, never a chain.

    If interrupted after ciphertext unlink, the remaining receipt allows a
    retry to finish cleanup. The independently retained copy must verify on
    every invocation. Operators must quiesce transfers/retention on both stores.
    """
    source, retained = archive_path(source), archive_path(retained)
    if (
        source.name != retained.name
        or source.parent.resolve() == retained.parent.resolve()
        or not 1 <= minimum_receipt_age_days <= 36500
        or not DIGEST.fullmatch(expected_sha256)
    ):
        raise ValueError("Invalid redundant-copy prune request")
    source_directory = private_dir(source.parent)
    retained_directory = private_dir(retained.parent)
    if require_distinct_device and source_directory.st_dev == retained_directory.st_dev:
        raise ValueError("Require independently mounted retained copy")

    # Physical recovery-set bases must never be pruned as standalone archives.
    # A matching ciphertext alone cannot prove the surviving WAL chain exists.
    def check_directories():
        require_same_directory(source.parent, source_directory)
        require_same_directory(retained.parent, retained_directory)
        if source.name == "base.gpg" or any(
            (p.parent / "catalog.json").exists() or (p.parent / "catalog.json").is_symlink()
            for p in (source, retained)
        ):
            raise ValueError("Recovery-set components cannot be individually pruned")

    check_directories()
    current = time.time() if now is None else now
    # Lock both stores in a deterministic order. Otherwise two opposing
    # prune requests could each verify the other copy and remove both.
    with ExitStack() as locks:
        for directory in sorted((source.parent.resolve(), retained.parent.resolve())):
            locks.enter_context(custody_lock(directory))
        check_directories()
        retained_identity = retained.lstat()
        retained_receipt = manifest_path(retained)
        retained_receipt_identity = retained_receipt.lstat()
        survivor = verify(retained, expected_sha256)
        source_receipt = manifest_path(source)
        if (
            not source.exists()
            and not source.is_symlink()
            and not source_receipt.exists()
            and not source_receipt.is_symlink()
        ):
            return {"status": "already_absent", "applied": False}
        receipt_identity = source_receipt.lstat()
        if read_manifest(source) != survivor:
            raise ValueError("Redundant copy does not match retained receipt")
        if fingerprint(source_receipt.lstat()) != fingerprint(receipt_identity):
            raise ValueError("Redundant copy receipt changed")
        if current - receipt_identity.st_mtime < minimum_receipt_age_days * 86400:
            raise ValueError("Receipt has not reached approved minimum age")
        exists = source.exists() or source.is_symlink()
        source_identity = source.lstat() if exists else None
        if exists:
            verify(source, expected_sha256)
            left, right = source.lstat(), retained.lstat()
            if fingerprint(left) != fingerprint(source_identity):
                raise ValueError("Redundant copy changed")
            if (left.st_dev, left.st_ino) == (right.st_dev, right.st_ino):
                raise ValueError("Retained archive is not an independent copy")
        if not apply:
            return {"status": "eligible" if exists else "interrupted_cleanup", "applied": False}
        # Revalidate the surviving bytes before unlinking the explicitly named
        # copy. No recursive deletion, glob-based selection or WAL-chain pruning.
        verify(retained, expected_sha256)
        check_directories()
        if (
            fingerprint(retained.lstat()) != fingerprint(retained_identity)
            or fingerprint(retained_receipt.lstat()) != fingerprint(retained_receipt_identity)
        ):
            raise ValueError("Retained copy changed")
        if fingerprint(source_receipt.lstat()) != fingerprint(receipt_identity):
            raise ValueError("Redundant copy receipt changed")
        if source_identity is not None:
            if fingerprint(source.lstat()) != fingerprint(source_identity):
                raise ValueError("Redundant copy changed")
            source.unlink()
            sync_dir(source.parent)
        check_directories()
        if source.exists() or source.is_symlink():
            raise ValueError("Redundant copy reappeared during cleanup")
        if fingerprint(source_receipt.lstat()) != fingerprint(receipt_identity):
            raise ValueError("Redundant copy receipt changed")
        source_receipt.unlink()
        sync_dir(source.parent)
        return {"status": "pruned", "applied": True}


def gpg_args(keyring, *args):
    return ["gpg", "--homedir", str(keyring), "--batch", "--no-tty", *args]


def gpg_check(keyring, *args):
    return subprocess.run(
        gpg_args(keyring, *args),
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=120,
    ).stdout


def stream_reencrypt(
    source, destination, expected_sha256, old_keyring, new_public_keyring, recipient
):
    """Call only after validating keyrings; caller owns private staging cleanup."""
    if read_digest(source)["sha256"] != expected_sha256:
        raise ValueError("Original ciphertext differs from expected digest")
    with private_reader(source) as (original, before), destination.open("xb") as output:
        os.fchmod(output.fileno(), 0o600)
        # No passphrases on the command line; use the custodian's
        # approved GPG agent. Check BOTH processes before publication.
        with subprocess.Popen(
            gpg_args(old_keyring, "--decrypt"),
            stdin=original,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        ) as decrypt:
            try:
                subprocess.run(
                    gpg_args(
                        new_public_keyring,
                        "--trust-model",
                        "always",
                        "--recipient",
                        recipient,
                        "--encrypt",
                    ),
                    stdin=decrypt.stdout,
                    stdout=output,
                    stderr=subprocess.DEVNULL,
                    check=True,
                    timeout=120,
                )
                decrypt.stdout.close()
                if decrypt.wait(timeout=120) != 0:
                    raise ValueError("Original archive decryption failed")
            finally:
                if decrypt.poll() is None:
                    decrypt.kill()
                    decrypt.wait()
        output.flush()
        os.fsync(output.fileno())
        if fingerprint(os.fstat(original.fileno())) != fingerprint(before):
            raise ValueError("Original archive changed during rotation")
    if read_digest(source)["sha256"] != expected_sha256:
        raise ValueError("Original ciphertext changed during rotation")

    return read_digest(destination)


def verify_rotation(entry, old_digest, recipient):
    private_dir(entry)
    receipt = read_bounded(entry / "rotation.json", 4096, strict_json, private=True)
    if (
        not isinstance(receipt, dict)
        or set(receipt) != {"version", "original_sha256", "recipient", "rotated_sha256"}
        or type(receipt["version"]) is not int
        or receipt["version"] != 1
        or receipt["original_sha256"] != old_digest
        or receipt["recipient"] != recipient
        or not isinstance(receipt["rotated_sha256"], str)
        or not DIGEST.fullmatch(receipt["rotated_sha256"])
    ):
        raise ValueError("Conflicting rotation receipt")
    verify(entry / "rotated.gpg", receipt["rotated_sha256"])
    return receipt


def rotate(source, expected_sha256, destination, name, old_keyring, new_public_keyring, recipient):
    """Stream authenticated decrypt -> encrypt, preserving the original archive.

    The new keyring must contain no secret keys. A new independent recovery-key
    decryption test is required before any old-key retirement. Plaintext exists
    only in the process pipe, never as a file in the rotation directory.
    """
    source, destination = archive_path(source), Path(destination)
    old_keyring, new_public_keyring = Path(old_keyring), Path(new_public_keyring)
    for directory in (destination, old_keyring, new_public_keyring):
        private_dir(directory)
    if (
        old_keyring.resolve() == new_public_keyring.resolve()
        or not ROTATION_NAME.fullmatch(name)
        or not FINGERPRINT.fullmatch(recipient)
        or not DIGEST.fullmatch(expected_sha256)
    ):
        raise ValueError("Invalid key rotation configuration")
    recipient = recipient.upper()
    source_directory = private_dir(source.parent)
    target_directory = private_dir(destination)
    gpg_check(new_public_keyring, "--list-keys", recipient)
    secret = gpg_check(new_public_keyring, "--with-colons", "--list-secret-keys")
    if any(line.startswith((b"sec:", b"ssb:")) for line in secret.splitlines()):
        raise ValueError("New encryption keyring must contain only public keys")
    entry = destination / name
    with ExitStack() as locks:
        for directory in sorted({source.parent.resolve(), destination.resolve()}):
            locks.enter_context(custody_lock(directory))
        require_same_directory(source.parent, source_directory)
        require_same_directory(destination, target_directory)
        verify(source, expected_sha256)
        if entry.exists() or entry.is_symlink():
            return verify_rotation(entry, expected_sha256, recipient)
        stage = Path(tempfile.mkdtemp(prefix=".rotation-incomplete-", dir=destination))
        try:
            encrypted = stage / "rotated.gpg"
            stream_reencrypt(
                source, encrypted, expected_sha256, old_keyring, new_public_keyring, recipient
            )
            measured = read_digest(encrypted)
            publish_manifest(encrypted, {"version": 1, "archive": encrypted.name, **measured})
            receipt = {
                "version": 1,
                "original_sha256": expected_sha256,
                "recipient": recipient,
                "rotated_sha256": measured["sha256"],
            }
            with (stage / "rotation.json").open("xb") as output:
                os.fchmod(output.fileno(), 0o600)
                output.write((json.dumps(receipt, sort_keys=True) + "\n").encode("ascii"))
                output.flush()
                os.fsync(output.fileno())
            sync_dir(stage)
            verify(source, expected_sha256)
            require_same_directory(source.parent, source_directory)
            require_same_directory(destination, target_directory)
            stage.rename(entry)
            sync_dir(destination)
            result = verify_rotation(entry, expected_sha256, recipient)
            require_same_directory(destination, target_directory)
            return result
        finally:
            if stage.exists():
                shutil.rmtree(stage)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="mode", required=True)
    prune = sub.add_parser("prune-redundant")
    prune.add_argument("source")
    prune.add_argument("retained")
    prune.add_argument("--expected-sha256", required=True)
    prune.add_argument("--minimum-receipt-age-days", type=int, required=True)
    prune.add_argument("--apply", action="store_true")
    prune.add_argument("--confirm-approved-retention", action="store_true")
    rotation = sub.add_parser("rotate")
    rotation.add_argument("source")
    rotation.add_argument("destination")
    rotation.add_argument("name")
    rotation.add_argument("--expected-sha256", required=True)
    rotation.add_argument("--old-keyring", required=True)
    rotation.add_argument("--new-public-keyring", required=True)
    rotation.add_argument("--new-recipient", required=True)
    rotation.add_argument("--confirm-approved-rotation", action="store_true", required=True)
    args = parser.parse_args(argv)
    if args.mode == "prune-redundant" and args.apply and not args.confirm_approved_retention:
        parser.error("Applying a prune requires approved retention confirmation")
    try:
        if args.mode == "prune-redundant":
            result = prune_redundant(
                args.source,
                args.retained,
                args.expected_sha256,
                minimum_receipt_age_days=args.minimum_receipt_age_days,
                apply=args.apply,
            )
        else:
            result = rotate(
                args.source,
                args.expected_sha256,
                args.destination,
                args.name,
                args.old_keyring,
                args.new_public_keyring,
                args.new_recipient,
            )
        print(json.dumps(result, sort_keys=True))
        return 0
    except (OSError, ValueError, subprocess.SubprocessError):
        print(
            json.dumps(
                {
                    "status": "unavailable",
                    "detail": "Custody operation failed; preserve remaining archives and inspect privately.",
                }
            )
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
