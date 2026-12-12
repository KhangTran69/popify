"""Private bounded watchdog observations, not service uptime or SLA evidence."""

import argparse
import hashlib
import hmac
import json
import os
import tempfile
import time
from pathlib import Path

from scripts.archive_custody import private_dir, require_same_directory, sync_dir
from scripts.check_operations import atomic_write, locked_state
from scripts.delivery_evidence import valid_binding
from scripts.local_evidence import read_private_bytes
from scripts.recovery_health import valid_epoch

MAX_OBSERVATIONS = 10000
STATUSES = ("healthy", "attention", "unavailable")


def schedule(scope, start, end, interval):
    if (
        scope not in ("synthetic", "operator_supplied")
        or not valid_epoch(start)
        or not valid_epoch(end)
        or type(interval) is not int
        or not 60 <= interval <= 86400
        or end <= start
        or (end - start) % interval
        or (end - start) // interval > MAX_OBSERVATIONS
    ):
        raise ValueError("Invalid bounded observation window")
    return {"scope": scope, "start": start, "end": end, "interval": interval}


def policy_binding(key_file, window, outbox, policy):
    """Bind one history to a selected policy without publishing paths or receiver identity."""
    key = read_private_bytes(key_file, 32)
    if len(key) != 32:
        raise ValueError("Require a distinct 32-byte history binding key")
    payload = {
        "window": schedule(**window),
        "source": str(Path(outbox).resolve()),
        "policy": policy,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    return hmac.new(
        key, b"popify-watchdog-history-policy-v1\0" + encoded, hashlib.sha256
    ).hexdigest()


def publish_policy(path, binding):
    """Publish a private selection once; never replace an earlier selection."""
    if not valid_binding(binding):
        raise ValueError("Invalid history policy")
    path = Path(path)
    parent = private_dir(path.parent)
    with tempfile.TemporaryDirectory(prefix=".watchdog-policy-", dir=path.parent) as temp:
        candidate = Path(temp) / "binding"
        with candidate.open("xb") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write((binding + "\n").encode("ascii"))
            handle.flush()
            os.fsync(handle.fileno())
        require_same_directory(path.parent, parent)
        os.link(candidate, path, follow_symlinks=False)
        sync_dir(path.parent)


def require_binding(data, expected_binding):
    if expected_binding is not None and not valid_binding(expected_binding):
        raise ValueError("Invalid expected history policy")
    actual = data.get("policy_binding")
    if (actual is None) != (expected_binding is None) or (
        actual is not None and not hmac.compare_digest(actual, expected_binding)
    ):
        raise ValueError("History does not match selected policy")


def validate(data):
    fields = {"version", "schedule", "observations"}
    if isinstance(data, dict) and data.get("version") == 2:
        fields.add("policy_binding")
    if (
        not isinstance(data, dict)
        or set(data) != fields
        or type(data["version"]) is not int
        or data["version"] not in (1, 2)
        or (data["version"] == 2 and not valid_binding(data["policy_binding"]))
        or not isinstance(data["schedule"], dict)
        or set(data["schedule"]) != {"scope", "start", "end", "interval"}
        or not isinstance(data["observations"], list)
        or len(data["observations"]) > MAX_OBSERVATIONS
    ):
        raise ValueError("Invalid watchdog observation history")
    window = schedule(**data["schedule"])
    previous = -1
    for item in data["observations"]:
        if (
            not isinstance(item, list)
            or len(item) != 2
            or not valid_epoch(item[0])
            or not window["start"] <= item[0] < window["end"]
            or item[0] <= previous
            or item[1] not in STATUSES
        ):
            raise ValueError("Invalid watchdog observation")
        previous = item[0]
    return data


def record(path, window, observed_at, status, *, binding=None):
    window = schedule(**window)
    if (
        not valid_epoch(observed_at)
        or not window["start"] <= observed_at < window["end"]
        or status not in STATUSES
    ):
        raise ValueError("Observation outside approved window")
    with locked_state(path) as (target, previous):
        if previous is None:
            data = {"version": 1, "schedule": window, "observations": []}
            if binding is not None:
                data.update(version=2, policy_binding=binding)
            validate(data)
        else:
            data = validate(previous)
            if data["schedule"] != window:
                raise ValueError("Observation window changed")
        require_binding(data, binding)
        observations = data["observations"]
        if observations:
            last = observations[-1]
            if last == [observed_at, status]:
                return
            if observed_at <= last[0]:
                raise ValueError("Observation clock rollback or conflict")
        if len(observations) >= MAX_OBSERVATIONS:
            raise ValueError("Observation history is full; preserve existing evidence")
        observations.append([observed_at, status])
        atomic_write(target, validate(data))


def summarize(data, now, *, expected_binding=None):
    data = validate(data)
    require_binding(data, expected_binding)
    window, observations = data["schedule"], data["observations"]
    if (
        not valid_epoch(now)
        or now < window["start"]
        or (observations and observations[-1][0] > now)
    ):
        raise ValueError("Invalid observation summary clock")
    completed = (min(now, window["end"]) - window["start"]) // window["interval"]
    expected = (window["end"] - window["start"]) // window["interval"]
    slots = {}
    partial = 0
    for observed_at, status in observations:
        slot = (observed_at - window["start"]) // window["interval"]
        if slot >= completed:
            partial += 1
            continue
        # A later healthy observation in the same interval does not erase a
        # previously observed failure. Missed slots are not counted as healthy.
        slots[slot] = max(slots.get(slot, 0), STATUSES.index(status))
    counts = {
        status: sum(value == i for value in slots.values()) for i, status in enumerate(STATUSES)
    }
    return {
        "scope": window["scope"],
        "interval_seconds": window["interval"],
        "expected_window_slots": expected,
        "completed_slots": completed,
        "unobserved_completed_slots": completed - len(slots),
        "observed_completed_slots_by_worst_status": counts,
        "observations_in_open_slot": partial,
        "window_complete": now >= window["end"],
        "policy_binding_verified": expected_binding is not None,
        "gate_decision": "not_evaluated",
        "interpretation": "Sampled watchdog states only, not elapsed availability or service SLA.",
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("history_file")
    parser.add_argument("--expected-policy-file")
    args = parser.parse_args(argv)
    try:
        with locked_state(args.history_file) as (_, data):
            expected = (
                read_private_bytes(args.expected_policy_file, 65).decode("ascii").removesuffix("\n")
                if args.expected_policy_file
                else None
            )
            result = summarize(data, int(time.time()), expected_binding=expected)
    except (OSError, ValueError):
        print(json.dumps({"status": "unavailable"}))
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
