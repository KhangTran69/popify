"""Bind private recovery receipts to an independently selected catalog generation."""

import argparse
import hashlib
import hmac
import json
import os
import tempfile
from pathlib import Path

from scripts.archive_custody import fingerprint, private_dir, private_reader, sync_dir
from scripts.recovery_chain import valid_digest

KINDS = ("postgres", "stack")


def private_input(path, maximum):
    path = Path(path)
    private_dir(path.parent)
    with private_reader(path) as (source, before):
        if before.st_nlink != 1 or before.st_size > maximum:
            raise ValueError("Invalid private generation binding input")
        raw = source.read(maximum + 1)
        if len(raw) != before.st_size or fingerprint(os.fstat(source.fileno())) != fingerprint(
            before
        ):
            raise ValueError("Generation binding input changed")
    return raw


def generation_binding(key_file, kind, digest):
    if kind not in KINDS or not valid_digest(digest):
        raise ValueError("Invalid recovery generation")
    key = private_input(key_file, 32)
    if len(key) != 32:
        raise ValueError("Require a distinct 32-byte generation binding key")
    message = b"popify-recovery-generation-v1\0" + kind.encode("ascii") + b"\0"
    return hmac.new(key, message + digest.encode("ascii"), hashlib.sha256).hexdigest()


def read_expected(path):
    binding = private_input(path, 65).decode("ascii").removesuffix("\n")
    if not valid_digest(binding):
        raise ValueError("Invalid expected recovery generation binding")
    return binding


def require_binding(receipt, expected_file):
    if expected_file is None:
        if receipt["version"] == 4:
            raise ValueError("Bound receipt requires an independently selected generation")
        return
    if receipt["version"] != 4 or not hmac.compare_digest(
        read_expected(expected_file), receipt["generation_binding"]
    ):
        raise ValueError("Recovery evidence does not match the selected generation")


def public_status(receipt):
    return {key: value for key, value in receipt.items() if key != "generation_binding"}


def publish_expected(output, key_file, kind, digest):
    """Write only the opaque expectation; never overwrite existing evidence."""
    output = Path(output)
    private_dir(output.parent)
    if output.resolve() == Path(key_file).resolve():
        raise ValueError("Expected generation file must be separate from its key")
    binding = generation_binding(key_file, kind, digest)
    with tempfile.TemporaryDirectory(prefix=".generation-", dir=output.parent) as temporary:
        candidate = Path(temporary) / "binding"
        with candidate.open("xb") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write((binding + "\n").encode("ascii"))
            handle.flush()
            os.fsync(handle.fileno())
        os.link(candidate, output, follow_symlinks=False)
        sync_dir(output.parent)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kind", choices=KINDS, required=True)
    parser.add_argument("--expected-sha256", required=True)
    parser.add_argument("--key-file", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--confirm-approved-generation", action="store_true", required=True)
    args = parser.parse_args(argv)
    try:
        publish_expected(args.output, args.key_file, args.kind, args.expected_sha256)
    except (OSError, ValueError):
        print(json.dumps({"status": "unavailable"}))
        return 2
    print(json.dumps({"status": "published", "gate_decision": "not_evaluated"}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
