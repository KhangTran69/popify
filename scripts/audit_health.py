"""Private aggregate receipt for an independently scheduled audit comparison."""

import os
import tempfile
import time
from pathlib import Path

from scripts.archive_custody import private_dir, sync_dir
from scripts.archive_lifecycle import custody_lock
from scripts.recovery_chain import load_private, write_private
from scripts.recovery_health import valid_epoch

LIMIT = 4096


def validate_receipt(data):
    fields = {"version", "checked_at_epoch", "status"}
    if isinstance(data, dict) and data.get("version") == 2:
        fields.add("baseline_binding")
    if (
        not isinstance(data, dict)
        or set(data) != fields
        or type(data["version"]) is not int
        or data["version"] not in (1, 2)
        or not valid_epoch(data["checked_at_epoch"])
        or data["status"] not in ("verified", "inconsistent", "unavailable")
    ):
        raise ValueError("Invalid audit health receipt")
    if data["version"] == 2 and (
        data["baseline_binding"] not in ("matched", "unavailable")
        or ((data["baseline_binding"] == "unavailable") != (data["status"] == "unavailable"))
    ):
        raise ValueError("Invalid audit baseline binding")
    return data


def publish(path, check, *, now=None, require_anchor=False):
    """Serialize the comparison, not only its final write."""
    path = Path(path)
    private_dir(path.parent)
    with custody_lock(path.parent):
        previous = (
            validate_receipt(load_private(path, LIMIT, single_link=True))
            if path.exists() or path.is_symlink()
            else None
        )
        started = int(time.time()) if now is None else now
        if not valid_epoch(started) or (
            previous is not None and started < previous["checked_at_epoch"]
        ):
            raise ValueError("Audit health clock rollback")
        status = check()
        receipt = {"version": 1, "checked_at_epoch": started, "status": status}
        if require_anchor:
            receipt.update(
                version=2, baseline_binding="unavailable" if status == "unavailable" else "matched"
            )
        validate_receipt(receipt)
        with tempfile.TemporaryDirectory(prefix=".audit-health-", dir=path.parent) as directory:
            candidate = Path(directory) / "status.json"
            write_private(candidate, receipt)
            os.replace(candidate, path)
            sync_dir(path.parent)
        return receipt


def read_status(path, now, maximum_age):
    try:
        path = Path(path)
        private_dir(path.parent)
        receipt = validate_receipt(load_private(path, LIMIT, single_link=True))
        age = now - receipt["checked_at_epoch"]
        if not 0 <= age <= maximum_age:
            raise ValueError("Audit health receipt is stale")
    except (OSError, ValueError):
        return None
    return receipt
