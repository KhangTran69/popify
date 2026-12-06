import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _normalized(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def test_runtime_lock_matches_every_exact_project_dependency():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())
    locked_versions = {}
    for line in (ROOT / "requirements.lock").read_text().splitlines():
        match = re.fullmatch(r"([A-Za-z0-9_.-]+)==([^;\s]+)", line.rstrip("\\ ").strip())
        if match:
            locked_versions[_normalized(match.group(1))] = match.group(2)

    mismatches = []
    for requirement in project["project"]["dependencies"]:
        match = re.fullmatch(r"([A-Za-z0-9_.-]+)(?:\[[^\]]+\])?==([^;\s]+)", requirement)
        assert match, f"dependency must use an exact version pin: {requirement}"
        name, expected = match.groups()
        actual = locked_versions.get(_normalized(name))
        if actual != expected:
            mismatches.append(f"{name}: pyproject={expected}, requirements.lock={actual}")

    assert not mismatches, "runtime lock is stale:\n" + "\n".join(mismatches)


def _requirement_blocks(text: str):
    block = []
    for line in text.splitlines():
        payload = line.rstrip("\\ ").strip()
        if re.match(r"^[A-Za-z0-9_.-]+==", payload) and block:
            yield block
            block = [payload]
        elif re.match(r"^[A-Za-z0-9_.-]+==", payload):
            block = [payload]
        elif block:
            block.append(payload)
    if block:
        yield block


def test_every_locked_distribution_has_a_sha256_hash():
    for name in (
        "requirements.lock",
        "requirements-test.lock",
        "requirements-lint.lock",
        "requirements-audit.lock",
    ):
        blocks = list(_requirement_blocks((ROOT / name).read_text()))
        assert blocks, f"{name} has no pinned distributions"
        missing = [
            block[0]
            for block in blocks
            if not any(line.startswith("--hash=sha256:") for line in block)
        ]
        assert not missing, f"{name} is missing hashes for: {missing}"


def test_workflow_actions_are_pinned_to_full_commit_shas():
    for path in sorted((ROOT / ".github" / "workflows").glob("*.yml")):
        for line in path.read_text().splitlines():
            if "uses:" not in line:
                continue
            reference = line.split("uses:", 1)[1].strip().split()[0]
            assert re.search(r"@[0-9a-f]{40}$", reference), (
                f"{path.name} uses an unpinned action: {reference}"
            )


def test_container_images_are_pinned_to_digests():
    references = []
    for name in ("docker-compose.yml", "deploy/staging.compose.yml", ".github/workflows/ci.yml"):
        for line in (ROOT / name).read_text().splitlines():
            if line.strip().startswith("image:"):
                references.append(line.split("image:", 1)[1].strip().split()[0])
    for line in (ROOT / "Dockerfile").read_text().splitlines():
        if line.startswith("FROM "):
            references.append(line.split()[1])
    assert references
    unpinned = [reference for reference in references if "@sha256:" not in reference]
    assert not unpinned, f"container images are not digest-pinned: {unpinned}"


def test_dependency_audit_publishes_an_sbom_and_attestation():
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    assert "cyclonedx_py requirements" in workflow
    assert "pip freeze --all --local --exclude-editable" in workflow
    assert "actions/attest-build-provenance@" in workflow
