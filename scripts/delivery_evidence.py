"""Bounded local evidence of completed alert receipt verification, not receiver uptime."""

import hashlib
import hmac
import json
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

from scripts.archive_custody import fingerprint, private_dir, private_reader
from scripts.check_operations import atomic_write, locked_state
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
    path = Path(path)
    private_dir(path.parent)
    with private_reader(path) as (source, before):
        raw = source.read(maximum + 1)
        if len(raw) > maximum or fingerprint(os.fstat(source.fileno())) != fingerprint(before):
            raise ValueError("Invalid private delivery binding input")
    return raw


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
    receipt = {"version": 1, "kind": kind, "verified_at_epoch": now}
    if binding is not None:
        receipt.update(version=2, receiver_binding=binding)
    validate(receipt)
    with locked_state(evidence_path(outbox)) as (path, previous):
        if previous is not None and now < validate(previous)["verified_at_epoch"]:
            raise ValueError("Delivery evidence clock rollback")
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
        with locked_state(evidence_path(outbox)) as (_, data):
            validate(data)
        age = now - data["verified_at_epoch"]
        if age < 0 or data["kind"] != kind:
            raise ValueError("Delivery evidence does not match required scope")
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
