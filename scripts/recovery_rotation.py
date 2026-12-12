"""Rotate a complete encrypted recovery set without deleting the original.

The new catalog binds identical recovery metadata and plaintext WAL receipts
to newly encrypted objects. Independently rehearse the new set before
considering old key retirement. No key or original file is ever removed.
"""

import argparse
import json
import shutil
import subprocess
import tempfile
from contextlib import ExitStack
from pathlib import Path

from scripts.archive_custody import (
    private_dir,
    publish_manifest,
    read_digest,
    require_same_directory,
    sync_dir,
)
from scripts.archive_lifecycle import (
    FINGERPRINT,
    custody_lock,
    gpg_check,
    stream_reencrypt,
)
from scripts.recovery_chain import load_private, valid_digest, verify_set, write_private


def immutable_projection(catalog):
    return {
        **catalog,
        "base": {"archive": catalog["base"]["archive"]},
        "base_recipient": None,
        "wal": [
            {key: item[key] for key in ("version", "name", "source")} for item in catalog["wal"]
        ],
    }


def verify_rotation(source_catalog, destination, old_digest, recipient):
    private_dir(destination)
    receipt = load_private(destination / "rotation.json", 4096, single_link=True)
    if (
        not isinstance(receipt, dict)
        or set(receipt) != {"version", "original_sha256", "rotated_sha256", "recipient"}
        or type(receipt["version"]) is not int
        or receipt["version"] != 1
        or receipt["original_sha256"] != old_digest
        or receipt["recipient"] != recipient
        or not valid_digest(receipt["rotated_sha256"])
    ):
        raise ValueError("Conflicting recovery-set rotation receipt")
    rotated = verify_set(destination, receipt["rotated_sha256"])
    if (
        immutable_projection(rotated) != immutable_projection(source_catalog)
        or rotated["base_recipient"] != recipient
        or any(item["recipient"] != recipient for item in rotated["wal"])
    ):
        raise ValueError("Rotation changed recovery dependencies")
    return receipt


def rotate_set(source, destination, expected_digest, old_keyring, new_public_keyring, recipient):
    source, destination = Path(source), Path(destination)
    old_keyring, new_public_keyring = Path(old_keyring), Path(new_public_keyring)
    source_info, target_info = private_dir(source.parent), private_dir(destination.parent)
    for path in (old_keyring, new_public_keyring):
        private_dir(path)
    if (
        source != source.resolve()
        or destination != destination.resolve()
        or source == destination
        or source in destination.parents
        or destination in source.parents
        or old_keyring.resolve() == new_public_keyring.resolve()
        or not valid_digest(expected_digest)
        or not FINGERPRINT.fullmatch(recipient)
    ):
        raise ValueError("Invalid recovery-set rotation configuration")
    recipient = recipient.upper()
    gpg_check(new_public_keyring, "--list-keys", recipient)
    secret = gpg_check(new_public_keyring, "--with-colons", "--list-secret-keys")
    if any(line.startswith((b"sec:", b"ssb:")) for line in secret.splitlines()):
        raise ValueError("New encryption keyring must contain only public keys")
    with ExitStack() as locks:
        for directory in sorted({source.parent, destination.parent}):
            locks.enter_context(custody_lock(directory))
        original = verify_set(source, expected_digest)
        if destination.exists() or destination.is_symlink():
            return verify_rotation(original, destination, expected_digest, recipient)
        stage = Path(tempfile.mkdtemp(prefix=".set-rotation-", dir=destination.parent))
        try:
            base = stage / "base.gpg"
            measured = stream_reencrypt(
                source / "base.gpg",
                base,
                original["base"]["sha256"],
                old_keyring,
                new_public_keyring,
                recipient,
            )
            manifest = {"version": 1, "archive": "base.gpg", **measured}
            publish_manifest(base, manifest)
            (stage / "wal").mkdir(mode=0o700)
            rotated_wal = []
            for item in original["wal"]:
                name = item["name"]
                folder = stage / "wal" / name
                folder.mkdir(mode=0o700)
                encrypted = folder / "segment.gpg"
                measured = stream_reencrypt(
                    source / "wal" / name / "segment.gpg",
                    encrypted,
                    item["ciphertext"]["sha256"],
                    old_keyring,
                    new_public_keyring,
                    recipient,
                )
                replacement = {**item, "recipient": recipient, "ciphertext": measured}
                write_private(folder / "receipt.json", replacement)
                sync_dir(folder)
                rotated_wal.append(replacement)
            sync_dir(stage / "wal")
            catalog = {
                **original,
                "base": manifest,
                "base_recipient": recipient,
                "wal": rotated_wal,
            }
            write_private(stage / "catalog.json", catalog)
            digest = read_digest(stage / "catalog.json")["sha256"]
            receipt = {
                "version": 1,
                "original_sha256": expected_digest,
                "rotated_sha256": digest,
                "recipient": recipient,
            }
            write_private(stage / "rotation.json", receipt)
            verify_rotation(original, stage, expected_digest, recipient)
            verify_set(source, expected_digest)
            sync_dir(stage)
            require_same_directory(source.parent, source_info)
            require_same_directory(destination.parent, target_info)
            # No replacement of an existing complete set. A racing publisher
            # can only win if it has the identical verified rotation contract.
            try:
                stage.rename(destination)
            except OSError:
                return verify_rotation(original, destination, expected_digest, recipient)
            sync_dir(destination.parent)
            result = verify_rotation(original, destination, expected_digest, recipient)
            require_same_directory(destination.parent, target_info)
            return result
        finally:
            if stage.exists():
                shutil.rmtree(stage)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source")
    parser.add_argument("destination")
    parser.add_argument("--expected-sha256", required=True)
    parser.add_argument("--old-keyring", required=True)
    parser.add_argument("--new-public-keyring", required=True)
    parser.add_argument("--new-recipient", required=True)
    parser.add_argument("--confirm-approved-rotation", action="store_true", required=True)
    args = parser.parse_args(argv)
    try:
        result = rotate_set(
            args.source,
            args.destination,
            args.expected_sha256,
            args.old_keyring,
            args.new_public_keyring,
            args.new_recipient,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        print(
            json.dumps(
                {
                    "status": "unavailable",
                    "detail": "Recovery-set rotation failed; retain original set and keys.",
                }
            )
        )
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
