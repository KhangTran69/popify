import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _normalized(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _locked_versions(filename):
    versions = {}
    for line in (ROOT / filename).read_text().splitlines():
        match = re.fullmatch(r"([A-Za-z0-9_.-]+)==([^;\s]+)", line.strip())
        if match:
            name, version = match.groups()
            key = _normalized(name)
            assert key not in versions, f"Duplicate lock pin: {filename}: {name}"
            versions[key] = version
    return versions


def _require_exact_pins(requirements, filename):
    locked = _locked_versions(filename)
    mismatches = []
    for requirement in requirements:
        match = re.fullmatch(r"([A-Za-z0-9_.-]+)(?:\[[^\]]+\])?==([^;\s]+)", requirement)
        assert match, f"dependency must use an exact version pin: {requirement}"
        name, expected = match.groups()
        actual = locked.get(_normalized(name))
        if actual != expected:
            mismatches.append(f"{name}: pyproject={expected}, {filename}={actual}")
    assert not mismatches, f"{filename} is stale:\n" + "\n".join(mismatches)


def test_runtime_lock_matches_every_exact_project_dependency():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    _require_exact_pins(project["dependencies"], "requirements.lock")


def test_optional_locks_match_every_exact_project_dependency():
    groups = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"][
        "optional-dependencies"
    ]
    _require_exact_pins(groups["test"], "requirements-test.lock")
    _require_exact_pins(groups["lint"], "requirements-test.lock")
    _require_exact_pins(groups["lint"], "requirements-lint.lock")


def test_shared_lock_pins_and_binary_driver_agree():
    combined = {}
    for filename in ("requirements.lock", "requirements-test.lock", "requirements-lint.lock"):
        for name, version in _locked_versions(filename).items():
            assert combined.setdefault(name, version) == version, (
                f"Conflicting shared pin: {filename}: {name}"
            )
    assert combined["psycopg"] == combined["psycopg-binary"], "Binary driver lock is stale"


if __name__ == "__main__":
    test_runtime_lock_matches_every_exact_project_dependency()
    test_optional_locks_match_every_exact_project_dependency()
    test_shared_lock_pins_and_binary_driver_agree()
