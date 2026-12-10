"""Offline aggregate operating-cost and maintenance-capacity assessment.

The supplied period, costs and effort are descriptive evidence only.
No credentials, personal records, network access or gate decision.
"""

import argparse
import json
import re
import sys
from pathlib import Path

from scripts.local_evidence import read_scoped_json
from scripts.pilot_value import MAX_INPUT_BYTES, parse_evidence

COST_CATEGORIES = (
    "hosting",
    "backup_and_storage",
    "monitoring_and_alerting",
    "support_tools",
    "labor",
    "other",
)
EFFORT_CATEGORIES = (
    "routine_operations",
    "incident_response",
    "releases_and_upgrades",
    "reviews_and_rehearsals",
)
MAX_AMOUNT = 10**12


def amount(value):
    if value is None:
        return None
    if type(value) is not int or not 0 <= value <= MAX_AMOUNT:
        raise ValueError("Amounts must be bounded nonnegative integer units or unknown")
    return value


def totals(values, categories):
    if not isinstance(values, dict) or set(values) != set(categories):
        raise ValueError("Supply all documented categories, using null for unknown amounts")
    validated = {name: amount(values[name]) for name in categories}
    missing = [name for name in categories if validated[name] is None]
    subtotal = sum(value for value in validated.values() if value is not None)
    return {
        "known_subtotal": subtotal,
        "total": None if missing else subtotal,
        "missing_categories": missing,
    }


def assess(evidence):
    required = {
        "scope",
        "measurement_basis",
        "period_days",
        "currency",
        "expenses_minor_units",
        "maintenance_minutes",
        "budget_minor_units",
        "available_maintenance_minutes",
    }
    if not isinstance(evidence, dict) or set(evidence) != required:
        raise ValueError("Only the documented aggregate assessment fields are accepted")
    scope, basis = evidence["scope"], evidence["measurement_basis"]
    days, currency = evidence["period_days"], evidence["currency"]
    if (
        scope not in ("synthetic", "operator_supplied")
        or basis not in ("estimate", "observed")
        or type(days) is not int
        or not 1 <= days <= 366
        or not isinstance(currency, str)
        or not re.fullmatch(r"[A-Z]{3}", currency)
    ):
        raise ValueError("Invalid assessment scope, period or currency notation")
    expenses = totals(evidence["expenses_minor_units"], COST_CATEGORIES)
    effort = totals(evidence["maintenance_minutes"], EFFORT_CATEGORIES)
    budget = amount(evidence["budget_minor_units"])
    capacity = amount(evidence["available_maintenance_minutes"])
    return {
        "scope": scope,
        "measurement_basis": basis,
        "period_days": days,
        "currency": currency,
        "expenses_minor_units": expenses,
        "maintenance_minutes": effort,
        "supplied_budget_minor_units": budget,
        "budget_remaining_minor_units": (
            budget - expenses["total"]
            if budget is not None and expenses["total"] is not None
            else None
        ),
        "supplied_available_maintenance_minutes": capacity,
        "remaining_maintenance_minutes": (
            capacity - effort["total"]
            if capacity is not None and effort["total"] is not None
            else None
        ),
        "gate_decision": "not_evaluated",
        "interpretation": (
            "Same-period aggregate arithmetic only; owner coverage, reliability, "
            "source records and sustainable operation require independent review."
        ),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, help="Private aggregate JSON evidence")
    args = parser.parse_args(argv)
    try:
        evidence = read_scoped_json(args.input, MAX_INPUT_BYTES, parse_evidence)
        report = assess(evidence)
    except (OSError, ValueError):
        print("Invalid or unavailable aggregate operating-cost evidence.", file=sys.stderr)
        return 2
    print(json.dumps(report, sort_keys=True, indent=2, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
