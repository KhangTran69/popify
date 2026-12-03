"""Bounded local physical capture, coordinated with promotion.

A physical backup spanning promotion is not a supported restore artifact.
Capture only a stable primary with a pinned cluster ID; retry a fresh
private staging directory after transient failure or promotion. No keys,
ciphertext publication, remote network access or retention operations here.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from scripts.archive_custody import (
    private_dir,
    require_same_directory,
    strict_json,
    sync_dir,
)
from scripts.archive_lifecycle import custody_lock

IDENTITY = re.compile(r"[0-9]{1,20}")
NAME = re.compile(r"[A-Za-z0-9_]{1,63}")
LSN = re.compile(r"[0-9A-F]{1,8}/[0-9A-F]{1,8}")
SOCKET = "/var/run/postgresql"


class RetryCapture(Exception):
    """A new attempt can safely restart after a transient boundary."""


def run(args, timeout):
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LC_ALL": "C", "PGCONNECT_TIMEOUT": "5"}
    return subprocess.run(
        args,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=True,
        timeout=timeout,
        text=True,
    ).stdout


def probe(user, database, timeout):
    sql = (
        "SELECT system_identifier, pg_is_in_recovery(), CASE WHEN pg_is_in_recovery() THEN 'standby' "
        "ELSE substring(pg_walfile_name(pg_current_wal_insert_lsn()),1,8) END FROM pg_control_system()"
    )
    result = (
        run(
            [
                "psql",
                "-X",
                "-w",
                "-h",
                SOCKET,
                "-U",
                user,
                "-d",
                database,
                "-At",
                "-F",
                "|",
                "-v",
                "ON_ERROR_STOP=1",
                "-c",
                sql,
            ],
            timeout,
        )
        .strip()
        .split("|")
    )
    if len(result) != 3 or not IDENTITY.fullmatch(result[0]) or result[1] not in ("t", "f"):
        raise ValueError("Invalid source identity observation")
    if result[1] == "t":
        if result[2] != "standby":
            raise ValueError("Conflicting standby observation")
        return result[0], None
    if not re.fullmatch(r"[0-9A-F]{8}", result[2]) or int(result[2], 16) == 0:
        raise ValueError("Invalid primary timeline")
    return result[0], int(result[2], 16)


def manifest_timeline(base):
    path = base / "backup_manifest"
    if path.stat().st_size > 64 * 1024 * 1024:
        raise ValueError("Backup manifest exceeds size bound")
    data = strict_json(path.read_bytes())
    ranges = data.get("WAL-Ranges") if isinstance(data, dict) else None
    if not isinstance(ranges, list) or len(ranges) != 1:
        raise RetryCapture("Backup spans an ambiguous timeline boundary")
    entry = ranges[0]
    if (
        not isinstance(entry, dict)
        or set(entry) != {"Timeline", "Start-LSN", "End-LSN"}
        or type(entry["Timeline"]) is not int
        or not 1 <= entry["Timeline"] <= 0xFFFFFFFF
        or any(
            not isinstance(entry[k], str) or not LSN.fullmatch(entry[k])
            for k in ("Start-LSN", "End-LSN")
        )
    ):
        raise ValueError("Invalid physical backup WAL range")

    def value(lsn):
        high, low = lsn.split("/")
        return (int(high, 16) << 32) | int(low, 16)

    if value(entry["Start-LSN"]) >= value(entry["End-LSN"]):
        raise ValueError("Invalid backup LSN ordering")
    return entry["Timeline"]


def control_identity(base, timeout):
    output = run(["pg_controldata", str(base)], timeout)
    lines = [
        line.split(":", 1)[1].strip()
        for line in output.splitlines()
        if line.startswith("Database system identifier:")
    ]
    if len(lines) != 1 or not IDENTITY.fullmatch(lines[0]):
        raise ValueError("Invalid captured control identity")
    return lines[0]


def capture(destination, expected_cluster, *, user, database, attempts=5, delay=2, budget=900):
    destination = Path(destination)
    if (
        not IDENTITY.fullmatch(expected_cluster)
        or not NAME.fullmatch(user)
        or not NAME.fullmatch(database)
        or type(attempts) is not int
        or not 1 <= attempts <= 30
        or not 1 <= delay <= 30
        or not 10 <= budget <= 3600
        or destination != destination.resolve()
    ):
        raise ValueError("Invalid physical capture configuration")
    parent = destination.parent
    parent_info = private_dir(parent)
    deadline = time.monotonic() + budget

    def remaining():
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise TimeoutError("Physical capture budget exhausted")
        return seconds

    with custody_lock(parent):
        if destination.exists() or destination.is_symlink():
            raise ValueError("Physical capture destination already exists")
        for attempt in range(1, attempts + 1):
            try:
                identity, before = probe(user, database, remaining())
                if identity != expected_cluster:
                    raise ValueError("Unexpected source cluster identity")
                if before is None:
                    raise RetryCapture("Source is still in recovery")
                with tempfile.TemporaryDirectory(
                    prefix=".capture-incomplete-", dir=parent
                ) as stage:
                    base = Path(stage) / "base"
                    run(
                        [
                            "pg_basebackup",
                            "-h",
                            SOCKET,
                            "-U",
                            user,
                            "-D",
                            str(base),
                            "--wal-method=stream",
                            "--checkpoint=fast",
                            "--no-password",
                        ],
                        remaining(),
                    )
                    run(["pg_verifybackup", str(base)], remaining())
                    if control_identity(base, remaining()) != expected_cluster:
                        raise ValueError("Captured cluster identity mismatch")
                    manifest = manifest_timeline(base)
                    identity, after = probe(user, database, remaining())
                    if identity != expected_cluster:
                        raise ValueError("Source cluster identity changed")
                    if before != after or manifest != before:
                        raise RetryCapture("Source timeline changed during physical capture")
                    require_same_directory(parent, parent_info)
                    if destination.exists() or destination.is_symlink():
                        raise ValueError("Physical capture destination collision")
                    base.rename(destination)
                    sync_dir(parent)
                    require_same_directory(parent, parent_info)
                    return {"status": "captured", "attempts": attempt, "timeline": before}
            except (RetryCapture, subprocess.SubprocessError):
                if attempt == attempts:
                    break
                print(
                    "capture_retry: discarded incomplete attempt; waiting for stable primary",
                    file=sys.stderr,
                    flush=True,
                )
                time.sleep(min(delay, remaining()))
    raise ValueError("No verified stable-primary capture within retry bound")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination")
    parser.add_argument("--expected-cluster", required=True)
    parser.add_argument("--user", required=True)
    parser.add_argument("--database", required=True)
    parser.add_argument("--attempts", type=int, default=5)
    parser.add_argument("--delay", type=int, default=2)
    parser.add_argument("--budget", type=int, default=900)
    args = parser.parse_args(argv)
    try:
        result = capture(
            args.destination,
            args.expected_cluster,
            user=args.user,
            database=args.database,
            attempts=args.attempts,
            delay=args.delay,
            budget=args.budget,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        print(
            json.dumps(
                {"status": "unavailable", "detail": "No verified physical capture published."}
            )
        )
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
