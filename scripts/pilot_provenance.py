"""Private plan and exact-export bindings for separately reviewed pilot evidence."""

import hashlib
import hmac
import json
import re

from scripts.local_evidence import read_private_bytes

MAX_PLAN_BYTES = 16_384
MAX_SEAL_BYTES = 256
MAX_PROTOCOL_BYTES = 65_536


def valid_binding(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[0-9a-f]{64}", value))


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")


def protocol_digest(path):
    """Bind the exact selected, private measurement/rubric document bytes."""
    raw = read_private_bytes(path, MAX_PROTOCOL_BYTES)
    try:
        text = raw.decode("utf-8")
    except UnicodeError:
        raise ValueError("Measurement protocol must be bounded UTF-8 text") from None
    if not text.strip() or "\0" in text:
        raise ValueError("Measurement protocol must be nonempty UTF-8 text")
    return hashlib.sha256(b"popify-pilot-protocol-v1\0" + raw).hexdigest()


def verify_protocol(evidence, path):
    expected = evidence.get("protocol_digest")
    if expected is None:
        if path is not None:
            raise ValueError("Legacy session evidence has no selected protocol binding")
        return False
    if not valid_binding(expected) or path is None:
        raise ValueError("Protocol-bound evidence requires its selected measurement document")
    if not hmac.compare_digest(expected, protocol_digest(path)):
        raise ValueError("Measurement protocol differs from the selected document")
    return True


def plan_for(evidence):
    """Project validated session evidence to its immutable preregistration fields."""
    binding = evidence.get("capture_binding")
    if not valid_binding(binding) or "sessions" not in evidence:
        raise ValueError("A bound session capture is required")
    protocol = evidence.get("protocol_digest")
    if protocol is not None and not valid_binding(protocol):
        raise ValueError("Invalid measurement protocol binding")
    return {
        "version": 2 if protocol is not None else 1,
        "capture_binding": binding,
        "scope": evidence["scope"],
        **({"protocol_digest": protocol} if protocol is not None else {}),
        **{
            name: evidence[name]
            for name in ("target_percent", "minimum_reportable_cases")
            if name in evidence
        },
        "cohorts": {
            category: {
                phase: {
                    "measurement_revision": cohort["measurement_revision"],
                    "error_rubric_revision": cohort["error_rubric_revision"],
                    "case_count": len(cohort["cases"]),
                }
                for phase, cohort in pair.items()
            }
            for category, pair in evidence["sessions"].items()
        },
    }


def verify_plan(evidence, path, parse):
    expected = parse(read_private_bytes(path, MAX_PLAN_BYTES))
    if not hmac.compare_digest(canonical(expected), canonical(plan_for(evidence))):
        raise ValueError("Session evidence does not match the selected preregistration")


def export_digest(raw):
    return hashlib.sha256(b"popify-pilot-export-v1\0" + raw).hexdigest()


def verify_export(raw, path, parse):
    expected = parse(read_private_bytes(path, MAX_SEAL_BYTES))
    if (
        not isinstance(expected, dict)
        or set(expected) != {"version", "sha256"}
        or type(expected["version"]) is not int
        or expected["version"] != 1
        or not valid_binding(expected["sha256"])
        or not hmac.compare_digest(expected["sha256"], export_digest(raw))
    ):
        raise ValueError("Pilot export differs from the independently selected bytes")
