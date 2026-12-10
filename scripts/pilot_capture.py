"""Local-only, preregistered active-handling observation capture.

The resulting private evidence is input to pilot_value, never a gate decision.
No application connection, customer identifiers, wall-clock timestamps or
unapproved collection. Run in a dedicated, trusted owner-only directory.
"""

import argparse
import json
import os
import sys
import tempfile
import time
from pathlib import Path

from scripts.archive_custody import fingerprint, private_dir, private_reader, sync_dir
from scripts.archive_lifecycle import custody_lock
from scripts.pilot_value import (
    MAX_CASES_PER_COHORT,
    MAX_INPUT_BYTES,
    MAX_INTERVALS_PER_CASE,
    MAX_RELATIVE_MILLISECONDS,
    WORK_STRATA,
    parse_evidence,
    summarize,
)

PHASES = ("baseline", "observed")
STATES = ("unobserved", "recording", "recorded", "missing")
ERRORS = {"ok": False, "error": True, "unassessed": None}


def evidence(state):
    """Strip only capture state; preserve every preregistered case in its cohort."""
    if (
        not isinstance(state, dict)
        or type(state.get("version")) is not int
        or state["version"] != 1
    ):
        raise ValueError("Invalid capture version")
    required = {"version", "scope", "sessions"}
    if not required <= set(state) <= required | {"target_percent", "minimum_reportable_cases"}:
        raise ValueError("Invalid capture fields")
    sessions = state["sessions"]
    if not isinstance(sessions, dict) or not sessions or not set(sessions) <= WORK_STRATA:
        raise ValueError("Invalid capture categories")
    exported = {key: value for key, value in state.items() if key not in ("version", "sessions")}
    exported["sessions"] = {}
    recording = 0
    for category, pair in sessions.items():
        if not isinstance(pair, dict) or set(pair) != set(PHASES):
            raise ValueError("Invalid capture phases")
        exported["sessions"][category] = {}
        for phase, cohort in pair.items():
            if not isinstance(cohort, dict) or set(cohort) != {
                "measurement_revision",
                "error_rubric_revision",
                "cases",
            }:
                raise ValueError("Invalid capture cohort")
            cases = cohort["cases"]
            if not isinstance(cases, list) or not 1 <= len(cases) <= MAX_CASES_PER_COHORT:
                raise ValueError("Invalid preregistered case count")
            output = []
            for case in cases:
                if not isinstance(case, dict) or set(case) != {"state", "intervals", "error"}:
                    raise ValueError("Invalid capture case")
                status = case["state"]
                if status not in STATES:
                    raise ValueError("Invalid capture case state")
                if status == "recording":
                    recording += 1
                if status in ("unobserved", "recording") and case["error"] is not None:
                    raise ValueError("Unfinished observations cannot have an error assessment")
                if status != "recorded" and case["intervals"] is not None:
                    raise ValueError("Unfinished or missing observations cannot contain intervals")
                if status == "recorded" and case["intervals"] is None:
                    raise ValueError("A recorded case requires intervals")
                output.append({"intervals": case["intervals"], "error": case["error"]})
            exported["sessions"][category][phase] = {**cohort, "cases": output}
    if recording > 1:
        raise ValueError("Multiple interrupted captures require investigation")
    summarize(exported)
    return exported


def read_state(root):
    root = Path(root)
    private_dir(root)
    with private_reader(root / "capture.json") as (source, before):
        if before.st_nlink != 1 or before.st_size > MAX_INPUT_BYTES:
            raise ValueError("Invalid capture custody or size")
        raw = source.read(MAX_INPUT_BYTES + 1)
        if len(raw) != before.st_size or fingerprint(os.fstat(source.fileno())) != fingerprint(
            before
        ):
            raise ValueError("Capture state changed during reading")
    state = parse_evidence(raw)
    evidence(state)
    return state


def publish(path, value, *, replace=False):
    """Durably publish a bounded private file; initialization/export never clobber."""
    encoded = (json.dumps(value, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")
    if len(encoded) > MAX_INPUT_BYTES:
        raise ValueError("Capture exceeds the bounded evidence size")
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".capture-", delete=False) as out:
            temporary = out.name
            out.write(encoded)
            out.flush()
            os.fsync(out.fileno())
        if replace:
            os.replace(temporary, path)
        else:
            os.link(temporary, path, follow_symlinks=False)
            os.unlink(temporary)
        temporary = None
        sync_dir(path.parent)
    finally:
        if temporary is not None:
            os.unlink(temporary)


def save_state(root, state, *, replace=True):
    evidence(state)
    publish(root / "capture.json", state, replace=replace)


def init_capture(
    root,
    strata,
    *,
    scope,
    measurement_revision,
    error_rubric_revision,
    minimum=None,
    target=None,
    confirmed=False,
):
    root = Path(root)
    if scope == "operator_supplied" and not confirmed:
        raise ValueError("Approved protocol confirmation is required before operator capture")
    if scope not in ("synthetic", "operator_supplied"):
        raise ValueError("Invalid capture scope")
    if not isinstance(strata, dict) or not strata or not set(strata) <= WORK_STRATA:
        raise ValueError("Use fixed work categories")
    sessions = {}
    for category, count in strata.items():
        if type(count) is not int or not 1 <= count <= MAX_CASES_PER_COHORT:
            raise ValueError("Invalid preregistered case count")
        sessions[category] = {
            phase: {
                "measurement_revision": measurement_revision,
                "error_rubric_revision": error_rubric_revision,
                "cases": [
                    {"state": "unobserved", "intervals": None, "error": None} for _ in range(count)
                ],
            }
            for phase in PHASES
        }
    state = {"version": 1, "scope": scope, "sessions": sessions}
    if minimum is not None:
        state["minimum_reportable_cases"] = minimum
    if target is not None:
        state["target_percent"] = target
    with custody_lock(root):
        save_state(root, state, replace=False)


def all_cases(state):
    return [
        case
        for pair in state["sessions"].values()
        for cohort in pair.values()
        for case in cohort["cases"]
    ]


def select_case(state, category, phase, *, missing=False):
    if category not in state["sessions"] or phase not in PHASES:
        raise ValueError("Cohort was not preregistered")
    cases = state["sessions"][category][phase]["cases"]
    interrupted = [case for case in all_cases(state) if case["state"] == "recording"]
    if interrupted:
        if missing and any(case is interrupted[0] for case in cases):
            return interrupted[0]
        raise ValueError("Mark the interrupted observation missing before continuing")
    for case in cases:
        if case["state"] == "unobserved":
            return case
    raise ValueError("No unobserved case remains in this cohort")


def measure(read_command, clock):
    """Relative monotonic milliseconds; never continue a timer across processes."""
    origin = clock()
    previous = start = 0
    kind = "active"
    intervals = []
    while True:
        command = read_command(
            "active / waiting / pause / finish-ok / finish-error / finish-unassessed: "
        ).strip()
        elapsed = (clock() - origin) // 1_000_000
        if not previous <= elapsed <= MAX_RELATIVE_MILLISECONDS:
            raise ValueError("Observation clock or duration is invalid")
        previous = elapsed
        if command not in ("active", "waiting", "pause") and command not in (
            "finish-ok",
            "finish-error",
            "finish-unassessed",
        ):
            # A typo does not change the observation's current timing state.
            continue
        if command == kind:
            continue
        if kind != "pause" and elapsed > start:
            if len(intervals) >= MAX_INTERVALS_PER_CASE:
                raise ValueError("Observation exceeds interval bound")
            intervals.append({"start_ms": start, "end_ms": elapsed, "kind": kind})
        if command.startswith("finish-"):
            return intervals or None, ERRORS[command.removeprefix("finish-")]
        kind, start = command, elapsed


def record_case(root, category, phase, *, read_command=input, clock=time.monotonic_ns):
    root = Path(root)
    with custody_lock(root):
        state = read_state(root)
        case = select_case(state, category, phase)
        # A killed process leaves a durable recording marker. Never replay it
        # as a fresh measured case or infer an end time from process downtime.
        case["state"] = "recording"
        save_state(root, state)
        intervals, error = measure(read_command, clock)
        case.update(state="recorded" if intervals else "missing", intervals=intervals, error=error)
        save_state(root, state)


def mark_missing(root, category, phase, error=None):
    root = Path(root)
    if error is not None and type(error) is not bool:
        raise ValueError("Invalid error assessment")
    with custody_lock(root):
        state = read_state(root)
        case = select_case(state, category, phase, missing=True)
        case.update(state="missing", intervals=None, error=error)
        save_state(root, state)


def capture_status(root):
    with custody_lock(Path(root)):
        state = read_state(root)
        return {
            "scope": state["scope"],
            "cohorts": {
                category: {
                    phase: {
                        status: sum(case["state"] == status for case in cohort["cases"])
                        for status in STATES
                    }
                    for phase, cohort in pair.items()
                }
                for category, pair in state["sessions"].items()
            },
            "gate_decision": "not_evaluated",
        }


def export_capture(root):
    root = Path(root)
    with custody_lock(root):
        state = read_state(root)
        if any(case["state"] in ("unobserved", "recording") for case in all_cases(state)):
            raise ValueError("Finalize or mark every preregistered observation missing")
        publish(root / "evidence.json", evidence(state))


def parse_strata(items):
    strata = {}
    for item in items:
        category, separator, count = item.partition("=")
        if (
            not separator
            or category not in WORK_STRATA
            or category in strata
            or not count.isascii()
            or not count.isdecimal()
            or len(count) > 4
        ):
            raise ValueError("Use unique CATEGORY=COUNT entries")
        strata[category] = int(count)
    return strata


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    init = commands.add_parser("init")
    init.add_argument("--scope", choices=("synthetic", "operator_supplied"), required=True)
    init.add_argument("--stratum", action="append", required=True, metavar="CATEGORY=COUNT")
    init.add_argument("--measurement-revision", type=int, required=True)
    init.add_argument("--error-rubric-revision", type=int, required=True)
    init.add_argument("--minimum-reportable-cases", type=int)
    init.add_argument("--target-percent", type=float)
    init.add_argument("--confirm-approved-protocol", action="store_true")
    for name in ("record", "missing"):
        command = commands.add_parser(name)
        command.add_argument("category", choices=sorted(WORK_STRATA))
        command.add_argument("phase", choices=PHASES)
        if name == "missing":
            command.add_argument("--error", choices=ERRORS, default="unassessed")
    commands.add_parser("status")
    commands.add_parser("export")
    args = parser.parse_args(argv)
    try:
        root = args.directory
        if args.command == "init":
            init_capture(
                root,
                parse_strata(args.stratum),
                scope=args.scope,
                measurement_revision=args.measurement_revision,
                error_rubric_revision=args.error_rubric_revision,
                minimum=args.minimum_reportable_cases,
                target=args.target_percent,
                confirmed=args.confirm_approved_protocol,
            )
        elif args.command == "record":
            if not sys.stdin.isatty():
                raise ValueError("Interactive observer input required")
            record_case(root, args.category, args.phase)
        elif args.command == "missing":
            mark_missing(root, args.category, args.phase, ERRORS[args.error])
        elif args.command == "export":
            export_capture(root)
        else:
            print(json.dumps(capture_status(root), sort_keys=True))
            return 0
    except (OSError, ValueError, EOFError, KeyboardInterrupt):
        print(
            "Capture not completed; inspect private status. No interrupted timing is inferred.",
            file=sys.stderr,
        )
        return 2
    print(json.dumps({"status": "saved", "gate_decision": "not_evaluated"}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
