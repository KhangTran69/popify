"""Bind an exact PostgreSQL recovery point to matching n8n and configuration.

Ciphertext receipts and a separately held manifest digest bind a generation.
This does not prove coordinated capture or key usability without a rehearsal.
"""

import argparse
import json
import os
import subprocess
import tempfile
import time
from pathlib import Path

from scripts.archive_custody import (
    fingerprint,
    private_dir,
    private_reader,
    read_digest,
    sync_dir,
    verify,
    verify_ciphertext_stream,
)
from scripts.recovery_chain import (
    KEY,
    load_private,
    valid_digest,
    verify_set,
    write_private,
)
from scripts.recovery_health import check_key_usability

LIMIT = 8192


def seal(root, pg_digest, n8n_digest, config_digest, recipient):
    root = Path(root)
    private_dir(root)
    if not KEY.fullmatch(recipient):
        raise ValueError("Invalid stack recipient")
    pg = verify_set(root / "postgres", pg_digest)
    if pg["base_recipient"] != recipient or any(
        item["recipient"] != recipient for item in pg["wal"]
    ):
        raise ValueError("Stack recovery key does not match PostgreSQL generation")
    catalog = {
        "version": 1,
        "postgres_sha256": pg_digest,
        "cluster": pg["cluster"],
        "timeline": pg.get("target_timeline", pg["timeline"]),
        "target_lsn": pg["target_lsn"],
        "recipient": recipient,
        "n8n": verify(root / "n8n" / "rotated.gpg", n8n_digest),
        "configuration": verify(root / "configuration" / "rotated.gpg", config_digest),
    }
    # Atomic and immutable. A partial generation cannot be selected as a stack.
    with tempfile.TemporaryDirectory(prefix=".stack-catalog-", dir=root) as temporary:
        candidate = Path(temporary) / "stack.json"
        write_private(candidate, catalog)
        try:
            os.link(candidate, root / "stack.json", follow_symlinks=False)
        except FileExistsError:
            if load_private(root / "stack.json", LIMIT) != catalog:
                raise ValueError("Conflicting full-stack catalog") from None
        sync_dir(root)
    digest = read_digest(root / "stack.json", maximum_bytes=LIMIT)["sha256"]
    verify_stack(root, digest)
    return digest


def verify_stack(root, digest):
    root = Path(root)
    private_dir(root)
    path = root / "stack.json"
    if not valid_digest(digest):
        raise ValueError("Stack catalog differs from independent digest")
    data = load_private(path, LIMIT, expected_sha256=digest)
    if (
        not isinstance(data, dict)
        or set(data)
        != {
            "version",
            "postgres_sha256",
            "cluster",
            "timeline",
            "target_lsn",
            "recipient",
            "n8n",
            "configuration",
        }
        or type(data["version"]) is not int
        or data["version"] != 1
        or not isinstance(data["recipient"], str)
        or not KEY.fullmatch(data["recipient"])
        or type(data["timeline"]) is not int
    ):
        raise ValueError("Invalid stack catalog")
    pg = verify_set(root / "postgres", data["postgres_sha256"])
    if (
        data["cluster"] != pg["cluster"]
        or data["timeline"] != pg.get("target_timeline", pg["timeline"])
        or data["target_lsn"] != pg["target_lsn"]
        or data["recipient"] != pg["base_recipient"]
        or any(item["recipient"] != data["recipient"] for item in pg["wal"])
    ):
        raise ValueError("Stack PostgreSQL generation mismatch")
    for name in ("n8n", "configuration"):
        item = data[name]
        if not isinstance(item, dict) or not valid_digest(item.get("sha256")):
            raise ValueError("Invalid stack component receipt")
        private_dir(root / name)
        if verify(root / name / "rotated.gpg", item["sha256"]) != item:
            raise ValueError("Stack component receipt mismatch")
    if read_digest(path, maximum_bytes=LIMIT)["sha256"] != digest:
        raise ValueError("Stack catalog changed during verification")
    return data


def verify_stack_keys(root, digest, keyring, *, budget_seconds=900):
    """Check all encrypted PostgreSQL, n8n and configuration on the isolated custodian.

    No plaintext is written to disk or returned. A full restore rehearsal is
    still required to prove the application can resume safely.
    """
    if type(budget_seconds) is not int or not 1 <= budget_seconds <= 3600:
        raise ValueError("Invalid full-stack key verification budget")
    root, keyring = Path(root), Path(keyring)
    private_dir(keyring)
    deadline = time.monotonic() + budget_seconds
    before = verify_stack(root, digest)
    postgres = root / "postgres"
    pg_catalog = verify_set(postgres, before["postgres_sha256"])

    def remaining():
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("Full-stack key verification budget exhausted")
        return left

    # The existing PostgreSQL checker covers the base and all WAL/history
    # objects; it receives the remaining portion of the same deadline.
    check_key_usability(
        postgres, pg_catalog, before["postgres_sha256"], keyring, budget_seconds=remaining()
    )
    for name in ("n8n", "configuration"):
        with private_reader(root / name / "rotated.gpg") as (source, identity):
            verify_ciphertext_stream(source, identity, before[name], deadline=deadline)
            subprocess.run(
                [
                    "gpg",
                    "--homedir",
                    str(keyring),
                    "--batch",
                    "--no-tty",
                    "--pinentry-mode",
                    "error",
                    "--no-auto-key-retrieve",
                    "--decrypt",
                ],
                stdin=source,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=True,
                timeout=remaining(),
            )
            if fingerprint(os.fstat(source.fileno())) != fingerprint(identity):
                raise ValueError("Full-stack ciphertext changed during key verification")
    if verify_stack(root, digest) != before:
        raise ValueError("Full-stack catalog changed during key verification")
    remaining()
    return {"status": "verified", "components": 3}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="mode", required=True)
    create = sub.add_parser("seal")
    create.add_argument("root")
    create.add_argument("--postgres-sha256", required=True)
    create.add_argument("--n8n-sha256", required=True)
    create.add_argument("--configuration-sha256", required=True)
    create.add_argument("--recipient", required=True)
    check = sub.add_parser("verify")
    check.add_argument("root")
    check.add_argument("--expected-sha256", required=True)
    keys = sub.add_parser("verify-keys")
    keys.add_argument("root")
    keys.add_argument("--expected-sha256", required=True)
    keys.add_argument("--recovery-keyring", required=True)
    keys.add_argument("--key-check-budget-seconds", type=int, default=900)
    keys.add_argument("--confirm-isolated-custodian", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.mode == "seal":
            print(
                seal(
                    args.root,
                    args.postgres_sha256,
                    args.n8n_sha256,
                    args.configuration_sha256,
                    args.recipient,
                )
            )
        elif args.mode == "verify":
            verify_stack(args.root, args.expected_sha256)
            print(json.dumps({"status": "verified", "components": 3}))
        else:
            if not args.confirm_isolated_custodian:
                raise ValueError("Explicit isolated-custodian confirmation required")
            print(
                json.dumps(
                    verify_stack_keys(
                        args.root,
                        args.expected_sha256,
                        args.recovery_keyring,
                        budget_seconds=args.key_check_budget_seconds,
                    )
                )
            )
    except (OSError, ValueError, subprocess.SubprocessError):
        print(
            json.dumps(
                {
                    "status": "unavailable",
                    "detail": "Full-stack recovery generation unavailable; preserve all copies.",
                }
            )
        )
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
