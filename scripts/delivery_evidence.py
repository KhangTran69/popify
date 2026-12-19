"""Bounded local evidence of completed alert receipt verification, not receiver uptime."""

import hashlib
import hmac
import json
import re
from pathlib import Path
from urllib.parse import urlsplit

from scripts.check_operations import atomic_write, locked_state
from scripts.local_evidence import read_private_bytes
from scripts.recovery_health import valid_epoch


def https_endpoint(url):
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or not parsed.path.startswith("/")
        or parsed.path.startswith("//")
        or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in url)
        or not url.isascii()
        or parsed.port == 0
    ):
        raise ValueError("Require an approved HTTPS receiver URL without credentials or query")
    return parsed.hostname, parsed.port or 443, parsed.path


def read_binding_input(path, maximum):
    return read_private_bytes(path, maximum)


def read_binding_key(path):
    key = read_binding_input(path, 32)
    if len(key) != 32:
        raise ValueError("Require an independent 32-byte delivery binding key")
    return key


def receiver_binding(key, endpoint):
    if not isinstance(key, bytes) or len(key) != 32:
        raise ValueError("Invalid delivery binding key")
    payload = json.dumps(endpoint, separators=(",", ":"), ensure_ascii=True).encode("ascii")
    return hmac.new(key, b"popify-delivery-endpoint-v1\0" + payload, hashlib.sha256).hexdigest()


def expected_receiver_binding(url_file, key_file):
    url = read_binding_input(url_file, 4096).decode("ascii").removesuffix("\n")
    return receiver_binding(read_binding_key(key_file), https_endpoint(url))


def valid_binding(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[0-9a-f]{64}", value))


def evidence_path(outbox):
    path = Path(outbox)
    return path.with_name(path.name + ".delivery.json")


def selection_path(outbox):
    path = Path(outbox)
    return path.with_name(path.name + ".receiver.json")


def validate_selection(data):
    if (
        not isinstance(data, dict)
        or set(data) != {"version", "receiver_binding"}
        or type(data["version"]) is not int
        or data["version"] != 1
        or not valid_binding(data["receiver_binding"])
    ):
        raise ValueError("Invalid durable receiver selection")
    return data["receiver_binding"]


def restore_hold_path(outbox):
    path = Path(outbox)
    return path.with_name(path.name + ".restore.json")


def validate_restore_hold(data):
    fields = {
        "version",
        "checkpoint_sha256",
        "receiver_binding",
        "previous_delivery_epoch",
        "released_at_epoch",
    }
    if isinstance(data, dict) and data.get("version") == 2:
        fields.add("pair_sha256")
    if (
        not isinstance(data, dict)
        or set(data) != fields
        or type(data["version"]) is not int
        or data["version"] not in (1, 2)
        or (
            data["version"] == 2
            and (
                not valid_binding(data["pair_sha256"])
                or not valid_binding(data["receiver_binding"])
            )
        )
        or not valid_binding(data["checkpoint_sha256"])
        or (data["receiver_binding"] is not None and not valid_binding(data["receiver_binding"]))
        or any(
            data[key] is not None and not valid_epoch(data[key])
            for key in ("previous_delivery_epoch", "released_at_epoch")
        )
    ):
        raise ValueError("Invalid restored alert handoff hold")
    return data


def require_restored_handoff_released(outbox, binding):
    with locked_state(restore_hold_path(outbox)) as (_, data):
        hold = validate_restore_hold(data) if data is not None else None
    if hold is not None and (
        hold["released_at_epoch"] is None or hold["receiver_binding"] != binding
    ):
        raise ValueError("Restored alert handoff requires separate custody authorization")
    return hold


def enforce_selection(outbox, binding, *, initialize=False, unresolved_retry=False):
    """Called under the relay lock before sending; never replace a selected receiver."""
    if binding is not None and not valid_binding(binding):
        raise ValueError("Invalid selected receiver")
    require_restored_handoff_released(outbox, binding)
    previously_bound = False
    with locked_state(evidence_path(outbox)) as (_, receipt):
        if receipt is not None:
            validate(receipt)
            previously_bound = receipt["version"] == 2
            if receipt["version"] == 2 and (
                binding is None or not hmac.compare_digest(receipt["receiver_binding"], binding)
            ):
                raise ValueError("Receiver differs from bound receipt")
    with locked_state(selection_path(outbox)) as (path, previous):
        if previous is not None:
            actual = validate_selection(previous)
            if binding is None or not hmac.compare_digest(actual, binding):
                raise ValueError("Receiver differs from durable selection")
            return
        if previously_bound:
            raise ValueError("Bound receipt exists without durable receiver selection")
        if binding is not None and initialize:
            if unresolved_retry:
                raise ValueError("Cannot bind an unresolved legacy delivery to a new receiver")
            atomic_write(path, {"version": 1, "receiver_binding": binding})


def selected_receiver_status(outbox, expected_binding):
    """Observe the selection without changing it or exposing the destination."""
    try:
        require_restored_handoff_released(outbox, expected_binding)
        with locked_state(selection_path(outbox)) as (_, data):
            actual = validate_selection(data) if data is not None else None
        if actual is None:
            if expected_binding is not None:
                return "unavailable"
            with locked_state(evidence_path(outbox)) as (_, receipt):
                if receipt is not None and validate(receipt)["version"] == 2:
                    return "unavailable"
            return "unselected"
        if expected_binding is None or not hmac.compare_digest(actual, expected_binding):
            return "unavailable"
        return "matched"
    except (OSError, ValueError):
        return "unavailable"


def validate(data):
    fields = {"version", "kind", "verified_at_epoch"}
    if isinstance(data, dict) and data.get("version") == 2:
        fields.add("receiver_binding")
    if (
        not isinstance(data, dict)
        or set(data) != fields
        or type(data["version"]) is not int
        or data["version"] not in (1, 2)
        or data["kind"] not in ("local", "https")
        or not valid_epoch(data["verified_at_epoch"])
    ):
        raise ValueError("Invalid delivery evidence")
    if data["version"] == 2 and (
        data["kind"] != "https" or not valid_binding(data["receiver_binding"])
    ):
        raise ValueError("Invalid HTTPS receiver binding")
    return data


def record(outbox, kind, now, *, binding=None):
    hold = require_restored_handoff_released(outbox, binding)
    if hold is not None and (
        (binding is None and kind != "local") or (binding is not None and kind != "https")
    ):
        raise ValueError("Restored delivery evidence must match receiver custody")
    receipt = {"version": 1, "kind": kind, "verified_at_epoch": now}
    if binding is not None:
        receipt.update(version=2, receiver_binding=binding)
    validate(receipt)
    with locked_state(evidence_path(outbox)) as (path, previous):
        if previous is not None:
            validate(previous)
            if now < previous["verified_at_epoch"]:
                raise ValueError("Delivery evidence clock rollback")
            if previous["version"] == 2 and (
                binding is None or not hmac.compare_digest(previous["receiver_binding"], binding)
            ):
                raise ValueError("Receiver differs from bound receipt")
        atomic_write(path, receipt)


def inspect(outbox, kind, now, maximum_age, *, expected_binding=None):
    if (
        kind not in ("local", "https")
        or not valid_epoch(now)
        or type(maximum_age) is not int
        or not 60 <= maximum_age <= 366 * 86400
        or (
            expected_binding is not None
            and (kind != "https" or not valid_binding(expected_binding))
        )
    ):
        raise ValueError("Invalid required delivery evidence configuration")
    try:
        hold = require_restored_handoff_released(outbox, expected_binding)
        if (
            expected_binding is not None
            and selected_receiver_status(outbox, expected_binding) != "matched"
        ):
            raise ValueError("Durable receiver selection is unavailable")
        with locked_state(evidence_path(outbox)) as (_, data):
            validate(data)
        if hold is not None and (
            data["verified_at_epoch"] < hold["released_at_epoch"]
            or (
                hold["previous_delivery_epoch"] is not None
                and data["verified_at_epoch"] <= hold["previous_delivery_epoch"]
            )
        ):
            raise ValueError("Restored historical delivery is not a fresh observation")
        age = now - data["verified_at_epoch"]
        if age < 0 or data["kind"] != kind:
            raise ValueError("Delivery evidence does not match required scope")
        if data["version"] == 2 and expected_binding is None:
            raise ValueError("Bound delivery evidence requires its selected receiver")
        if expected_binding is not None and (
            data["version"] != 2
            or not hmac.compare_digest(expected_binding, data["receiver_binding"])
        ):
            raise ValueError("Delivery evidence does not match the expected receiver")
    except (OSError, ValueError):
        return {"status": "unobserved", "kind": kind, "age_seconds": None}
    return {
        "status": "stale" if age > maximum_age else "observed",
        "kind": kind,
        "age_seconds": age,
    }
