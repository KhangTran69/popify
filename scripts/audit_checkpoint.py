"""Private keyed audit integrity checkpoints; no raw audit content is exported.

Use only an approved read-only custodian connection and an independent key.
This detects changes to previously observed rows; it cannot prove that all
events were recorded or establish immutable off-host custody.
"""

import argparse
import hashlib
import hmac
import json
import os
import re
import tempfile
import time
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from scripts.archive_custody import fingerprint, private_dir, private_reader, strict_json, sync_dir
from scripts.audit_health import publish as publish_health
from scripts.recovery_chain import write_private

MAX_ROWS = 50000
MAX_ROW_BYTES = 1048576
MAX_MANIFEST_BYTES = 8000000
DIGEST = re.compile(r"[0-9a-f]{64}")


def mac(key, domain, payload):
    if not isinstance(key, bytes) or len(key) != 32:
        raise ValueError("Require a distinct 32-byte checkpoint key")
    return hmac.new(key, domain + b"\0" + payload, hashlib.sha256).hexdigest()


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")


def row_entry(key, row_id, representation):
    if type(row_id) is not int or row_id <= 0 or not isinstance(representation, str):
        raise ValueError("Invalid audit row")
    raw = representation.encode("utf-8")
    if not raw or len(raw) > MAX_ROW_BYTES:
        raise ValueError("Audit row exceeds checkpoint limit")
    return mac(key, b"audit-id-v1", str(row_id).encode("ascii")), mac(key, b"audit-row-v1", raw)


def make_checkpoint(key, rows):
    entries = {}
    for row_id, representation in rows:
        tag, digest = row_entry(key, row_id, representation)
        if tag in entries or len(entries) >= MAX_ROWS:
            raise ValueError("Duplicate or oversized audit checkpoint")
        entries[tag] = digest
    body = {"version": 1, "entries": entries}
    return {**body, "authentication": mac(key, b"audit-manifest-v1", canonical(body))}


def verify_manifest(key, value):
    if (
        not isinstance(value, dict)
        or set(value) != {"version", "entries", "authentication"}
        or type(value["version"]) is not int
        or value["version"] != 1
        or not isinstance(value["entries"], dict)
        or len(value["entries"]) > MAX_ROWS
        or not isinstance(value["authentication"], str)
        or not DIGEST.fullmatch(value["authentication"])
    ):
        raise ValueError("Invalid audit checkpoint")
    entries = value["entries"]
    if any(
        not isinstance(tag, str)
        or not DIGEST.fullmatch(tag)
        or not isinstance(digest, str)
        or not DIGEST.fullmatch(digest)
        for tag, digest in entries.items()
    ):
        raise ValueError("Invalid audit checkpoint entries")
    body = {"version": 1, "entries": entries}
    expected = mac(key, b"audit-manifest-v1", canonical(body))
    if not hmac.compare_digest(expected, value["authentication"]):
        raise ValueError("Audit checkpoint authentication failed")
    return entries


def compare(key, previous, current):
    earlier = verify_manifest(key, previous)
    later = verify_manifest(key, current)
    # A lower sequence value may commit after a higher one. Compare the exact
    # set of previously observed rows rather than treating max(id) as a frontier.
    missing = sum(tag not in later for tag in earlier)
    changed = sum(
        tag in later and not hmac.compare_digest(digest, later[tag])
        for tag, digest in earlier.items()
    )
    return {
        "status": "verified" if not missing and not changed else "inconsistent",
        "previous_rows": len(earlier),
        "current_rows": len(later),
        "missing_rows": missing,
        "changed_rows": changed,
        "additional_rows": len(later.keys() - earlier.keys()),
    }


def capture(target, key):
    if target.dialect.name != "postgresql":
        raise ValueError("Audit checkpoint requires PostgreSQL")
    deadline = time.monotonic() + 30
    with target.begin() as connection:
        connection.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        connection.exec_driver_sql("SET LOCAL statement_timeout = '5s'")
        connection.exec_driver_sql("SET LOCAL lock_timeout = '2s'")
        connection.exec_driver_sql("SET LOCAL TIME ZONE 'UTC'")
        # PostgreSQL jsonb gives a stable semantic representation for a supported
        # server version. Compare all fields, including actor, timestamps and details.
        with connection.execution_options(yield_per=128).execute(
            text("""
                SELECT id, CASE WHEN octet_length(representation) <= :row_bytes
                                THEN representation ELSE NULL END
                FROM (
                    SELECT id, to_jsonb(audit_events)::text AS representation
                    FROM audit_events ORDER BY id LIMIT :limit
                ) AS audit_snapshot ORDER BY id
                """),
            {"row_bytes": MAX_ROW_BYTES, "limit": MAX_ROWS + 1},
        ) as result:

            def rows():
                for row in result:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("Audit checkpoint time budget exhausted")
                    yield row

            checkpoint = make_checkpoint(key, rows())
            if time.monotonic() >= deadline:
                raise TimeoutError("Audit checkpoint time budget exhausted")
    return checkpoint


def read_private(path, maximum):
    path = Path(path)
    private_dir(path.parent)
    with private_reader(path) as (source, before):
        if before.st_size > maximum:
            raise ValueError("Audit checkpoint input exceeds limit")
        raw = source.read(maximum + 1)
        if len(raw) > maximum or fingerprint(os.fstat(source.fileno())) != fingerprint(before):
            raise ValueError("Audit checkpoint input changed")
    return raw


def read_checkpoint(path, key, *, anchor_file=None):
    value = strict_json(read_private(path, MAX_MANIFEST_BYTES).decode("ascii"))
    verify_manifest(key, value)
    if anchor_file is not None:
        anchor = read_private(anchor_file, 65).decode("ascii").removesuffix("\n")
        if not DIGEST.fullmatch(anchor) or not hmac.compare_digest(
            anchor, value["authentication"]
        ):
            raise ValueError("Audit checkpoint differs from the supplied custody anchor")
    return value


def publish(path, key, value):
    path = Path(path)
    verify_manifest(key, value)
    private_dir(path.parent)
    with tempfile.TemporaryDirectory(prefix=".audit-checkpoint-", dir=path.parent) as directory:
        candidate = Path(directory) / "checkpoint.json"
        write_private(candidate, value)
        if candidate.stat().st_size > MAX_MANIFEST_BYTES:
            raise ValueError("Audit checkpoint output exceeds limit")
        os.link(candidate, path, follow_symlinks=False)
        sync_dir(path.parent)


def compare_for_health(key_file, previous_path, *, anchor_file=None):
    try:
        key = read_private(key_file, 32)
        if len(key) != 32:
            raise ValueError("Invalid checkpoint key")
        previous = read_checkpoint(previous_path, key, anchor_file=anchor_file)
        from app.db import engine

        return compare(key, previous, capture(engine, key))["status"]
    except (OSError, ValueError, SQLAlchemyError):
        return "unavailable"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--key-file", required=True)
    parser.add_argument("--previous")
    parser.add_argument("--anchor-file", help="Private independently supplied checkpoint authentication")
    parser.add_argument("--output")
    parser.add_argument("--status-file", help="publish only an aggregate comparison receipt")
    parser.add_argument("--confirm-approved-checkpoint", required=True, action="store_true")
    args = parser.parse_args(argv)
    if args.anchor_file and not args.previous:
        parser.error("A custody anchor requires a prior checkpoint")
    if args.status_file:
        if not args.previous or args.output:
            parser.error(
                "Health recording requires a prior checkpoint and no new checkpoint output"
            )
        if Path(args.status_file).resolve() in {
            Path(args.key_file).resolve(),
            Path(args.previous).resolve(),
            *([Path(args.anchor_file).resolve()] if args.anchor_file else []),
        }:
            parser.error("Health receipt must not replace the key or checkpoint")
        try:
            receipt = publish_health(
                args.status_file,
                lambda: compare_for_health(
                    args.key_file, args.previous, anchor_file=args.anchor_file
                ),
                require_anchor=bool(args.anchor_file),
            )
        except (OSError, ValueError):
            print(json.dumps({"status": "unavailable"}))
            return 2
        print(json.dumps(receipt, sort_keys=True))
        return 0 if receipt["status"] == "verified" else 2
    if not args.previous and not args.output:
        parser.error("Provide a prior checkpoint or a new output path")
    try:
        key = read_private(args.key_file, 32)
        if len(key) != 32:
            raise ValueError("Invalid checkpoint key")
        previous = (
            read_checkpoint(args.previous, key, anchor_file=args.anchor_file)
            if args.previous
            else None
        )
        from app.db import engine

        current = capture(engine, key)
        report = (
            compare(key, previous, current)
            if previous is not None
            else {"status": "baseline", "current_rows": len(current["entries"])}
        )
        if report["status"] == "inconsistent":
            print(json.dumps(report, sort_keys=True))
            return 2
        if args.output:
            publish(args.output, key, current)
    except (OSError, ValueError, SQLAlchemyError):
        print(json.dumps({"status": "unavailable", "detail": "Audit checkpoint not published."}))
        return 2
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
