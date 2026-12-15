"""Local-only, preregistered active-handling observation capture.

The resulting private evidence is input to pilot_value, never a gate decision.
No application connection, customer identifiers, wall-clock timestamps or
unapproved collection. Run in a dedicated, trusted owner-only directory.
"""

import argparse
import json
import os
import secrets
import sys
import tempfile
import time
from pathlib import Path

from scripts.archive_custody import private_dir, require_same_directory, sync_dir
from scripts.archive_lifecycle import custody_lock
from scripts.local_evidence import read_bounded, read_private_bytes
from scripts.pilot_provenance import (
    canonical,
    export_digest,
    plan_for,
    protocol_digest,
    valid_binding,
    verify_plan,
    verify_protocol,
)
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
        or state["version"] not in (1, 2, 3)
    ):
        raise ValueError("Invalid capture version")
    required = {"version", "scope", "sessions"}
    if state["version"] in (2, 3):
        required.add("capture_binding")
        if not valid_binding(state.get("capture_binding")):
            raise ValueError("Invalid capture generation")
    if state["version"] == 3:
        required.add("protocol_digest")
        if not valid_binding(state.get("protocol_digest")):
            raise ValueError("Invalid measurement protocol binding")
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

    def parse(raw):
        state = parse_evidence(raw)
        evidence(state)
        return state

    return read_bounded(root / "capture.json", MAX_INPUT_BYTES, parse, private=True)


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
    bound=False,
    protocol_file=None,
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
    if bound:
        state.update(version=2, capture_binding=secrets.token_hex(32))
    if protocol_file is not None:
        if not bound:
            raise ValueError("A selected protocol requires bound capture")
        if Path(protocol_file).parent.resolve() == root.resolve():
            raise ValueError("Select the measurement protocol outside the capture directory")
        state.update(version=3, protocol_digest=protocol_digest(protocol_file))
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


def record_case(
    root,
    category,
    phase,
    *,
    read_command=input,
    clock=time.monotonic_ns,
    expected_plan=None,
    expected_protocol=None,
):
    root = Path(root)
    with custody_lock(root):
        state = read_state(root)
        require_plan(state, expected_plan, expected_protocol)
        case = select_case(state, category, phase)
        # A killed process leaves a durable recording marker. Never replay it
        # as a fresh measured case or infer an end time from process downtime.
        case["state"] = "recording"
        save_state(root, state)
        intervals, error = measure(read_command, clock)
        # The selected plan is outside the capture lock. Revalidate it and the
        # recording marker before replacing private state with a timed case.
        if canonical(read_state(root)) != canonical(state):
            raise ValueError("Capture changed during observation; inspect the private state")
        require_plan(state, expected_plan, expected_protocol)
        case.update(state="recorded" if intervals else "missing", intervals=intervals, error=error)
        save_state(root, state)


def mark_missing(root, category, phase, error=None, *, expected_plan=None, expected_protocol=None):
    root = Path(root)
    if error is not None and type(error) is not bool:
        raise ValueError("Invalid error assessment")
    with custody_lock(root):
        state = read_state(root)
        require_plan(state, expected_plan, expected_protocol)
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


def require_plan(state, expected_plan, expected_protocol=None):
    verify_protocol(evidence(state), expected_protocol)
    if state["version"] in (2, 3):
        if expected_plan is None:
            raise ValueError("Bound capture requires the independently selected plan")
        verify_plan(evidence(state), expected_plan, parse_evidence)
    elif expected_plan is not None:
        raise ValueError("Legacy capture has no independent plan binding")


def publish_plan(root, *, expected_protocol=None):
    root = Path(root)
    with custody_lock(root):
        state = read_state(root)
        verify_protocol(evidence(state), expected_protocol)
        if any(case["state"] != "unobserved" for case in all_cases(state)):
            raise ValueError("Publish preregistration before any observations")
        publish(root / "plan.json", plan_for(evidence(state)))


def seal_export(root, expected_plan, output, *, expected_protocol=None):
    root, output = Path(root), Path(output)
    parent = private_dir(output.parent)
    source_directory = private_dir(root)
    if root.resolve() == output.parent.resolve():
        raise ValueError("Use a separate private directory for the selected export digest")
    with custody_lock(root):
        state = read_state(root)
        require_plan(state, expected_plan, expected_protocol)

        def parse(raw):
            exported = parse_evidence(raw)
            summarize(exported)
            return raw, exported

        raw, exported = read_bounded(root / "evidence.json", MAX_INPUT_BYTES, parse, private=True)
        if canonical(exported) != canonical(evidence(state)):
            raise ValueError("Export differs from the finalized capture")
        if any(case["state"] in ("unobserved", "recording") for case in all_cases(state)):
            raise ValueError("Finalize all preregistered observations before sealing")
        require_same_directory(root, source_directory)
        if read_state(root) != state:
            raise ValueError("Capture changed during sealing")
        require_plan(state, expected_plan, expected_protocol)
        if read_private_bytes(root / "evidence.json", MAX_INPUT_BYTES) != raw:
            raise ValueError("Export changed during sealing")
        require_same_directory(output.parent, parent)
        publish(output, {"version": 1, "sha256": export_digest(raw)})
        require_same_directory(output.parent, parent)


def export_capture(root, *, expected_plan=None, expected_protocol=None):
    root = Path(root)
    with custody_lock(root):
        state = read_state(root)
        require_plan(state, expected_plan, expected_protocol)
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
    init.add_argument("--bind-plan", action="store_true")
    init.add_argument("--protocol-file", type=Path)
    for name in ("record", "missing"):
        command = commands.add_parser(name)
        command.add_argument("category", choices=sorted(WORK_STRATA))
        command.add_argument("phase", choices=PHASES)
        command.add_argument("--expected-plan-file", type=Path)
        command.add_argument("--expected-protocol-file", type=Path)
        if name == "missing":
            command.add_argument("--error", choices=ERRORS, default="unassessed")
    commands.add_parser("status")
    plan = commands.add_parser("plan")
    plan.add_argument("--expected-protocol-file", type=Path)
    export = commands.add_parser("export")
    export.add_argument("--expected-plan-file", type=Path)
    export.add_argument("--expected-protocol-file", type=Path)
    seal = commands.add_parser("seal")
    seal.add_argument("--expected-plan-file", type=Path, required=True)
    seal.add_argument("--expected-protocol-file", type=Path)
    seal.add_argument("--output", type=Path, required=True)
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
                bound=args.bind_plan,
                protocol_file=args.protocol_file,
            )
        elif args.command == "record":
            if not sys.stdin.isatty():
                raise ValueError("Interactive observer input required")
            record_case(
                root,
                args.category,
                args.phase,
                expected_plan=args.expected_plan_file,
                expected_protocol=args.expected_protocol_file,
            )
        elif args.command == "missing":
            mark_missing(
                root,
                args.category,
                args.phase,
                ERRORS[args.error],
                expected_plan=args.expected_plan_file,
                expected_protocol=args.expected_protocol_file,
            )
        elif args.command == "plan":
            publish_plan(root, expected_protocol=args.expected_protocol_file)
        elif args.command == "export":
            export_capture(
                root,
                expected_plan=args.expected_plan_file,
                expected_protocol=args.expected_protocol_file,
            )
        elif args.command == "seal":
            seal_export(
                root,
                args.expected_plan_file,
                args.output,
                expected_protocol=args.expected_protocol_file,
            )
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
