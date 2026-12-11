"""No live registry calls in the image-acquisition regression suite."""

import subprocess
from pathlib import Path

import pytest
import yaml

from scripts import ci_images


def response(code, error=""):
    return subprocess.CompletedProcess([], code, "", error)


def test_transient_registry_failures_retry_only_acquisition():
    replies = iter(
        (
            response(1, "docker.io/library/postgres: auth.docker.io/token: 504 Gateway Timeout"),
            response(1, "auth.docker.io: context deadline exceeded"),
            response(0),
        )
    )
    calls, delays = [], []

    def pull(command, **kwargs):
        calls.append(command)
        assert kwargs["timeout"] == ci_images.PULL_TIMEOUT_SECONDS
        return next(replies)

    assert ci_images.acquire("postgres:16-alpine", run=pull, sleep=delays.append)
    assert calls == [["docker", "pull", "postgres:16-alpine"]] * 3
    assert delays == list(ci_images.RETRY_DELAYS)


@pytest.mark.parametrize(
    "message",
    [
        "auth.docker.io: 401 Unauthorized",
        "docker.io/library/postgres: manifest unknown",
        "docker.io/library/postgres: digest mismatch",
        "application assertion failed: 504 Gateway Timeout",
    ],
)
def test_permanent_failures_are_not_retried(message):
    calls = []

    def pull(*_args, **_kwargs):
        calls.append(1)
        return response(1, message)

    assert not ci_images.acquire("postgres:16-alpine", run=pull, sleep=pytest.fail)
    assert calls == [1]


def test_timeout_budget_exhausts_and_fails_closed():
    delays = []

    def pull(command, **kwargs):
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    assert not ci_images.acquire("nginx:1.28-alpine", run=pull, sleep=delays.append)
    assert delays == list(ci_images.RETRY_DELAYS)


def test_image_allowlist_matches_existing_compose_and_gateway_references():
    root = Path(__file__).resolve().parents[1]
    compose = yaml.safe_load((root / "docker-compose.yml").read_text())
    images = {item["image"] for item in compose["services"].values() if "image" in item}
    gateway = (root / "deploy/staging.compose.yml").read_text()
    assert "image: nginx:1.28-alpine" in gateway
    assert ci_images.ALLOWED_IMAGES == images | {"nginx:1.28-alpine"}
    with pytest.raises(ValueError):
        ci_images.acquire("unreviewed:latest")
