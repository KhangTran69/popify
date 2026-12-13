"""Exercise split-role credential separation in the disposable hosted staging job."""

import json
import os
import re
import secrets
import subprocess
import time
from pathlib import Path

from scripts.staging_preflight import check as check_preflight
from scripts.verify_private_boundary import verify as verify_private_boundary
from scripts.verify_staging import call, client, login

BASE = ["docker", "compose", "-f", "docker-compose.yml", "-f", "deploy/staging.compose.yml"]
RESTRICTED = [*BASE, "-f", "deploy/restricted-runtime.compose.yml"]
ROLE = "popify_runtime_ci"
SECRET_KEYS = ("POSTGRES_PASSWORD", "APP_SECRET", "N8N_WEBHOOK_SECRET", "N8N_ENCRYPTION_KEY")
RUNTIME_KEYS = SECRET_KEYS[1:]


def execute(command, stage, *, env=None, stdin=None, timeout=150):
    # Compose configuration and SQL input contain synthetic credentials. Never
    # echo command output, configuration, or subprocess error details.
    try:
        result = subprocess.run(
            command,
            input=stdin,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise RuntimeError(f"Disposable staging step failed: {stage}.") from None
    if result.returncode:
        raise RuntimeError(f"Disposable staging step failed: {stage} ({result.returncode}).")
    return result.stdout


def synthetic_settings():
    if (
        os.environ.get("GITHUB_ACTIONS") != "true"
        or os.environ.get("POPIFY_CONFIRM_DISPOSABLE") != "1"
    ):
        raise RuntimeError("Requires the explicitly disposable hosted staging fixture.")
    values = dict(
        line.split("=", 1)
        for line in Path(".env").read_text(encoding="utf-8").splitlines()
        if line and not line.startswith("#") and "=" in line
    )
    if (
        values.get("POSTGRES_DB") != "commerceops"
        or values.get("POSTGRES_USER") != "commerceops"
        or values.get("LLM_MODE") != "mock"
        or any(
            values.get(key)
            for key in ("SHOPIFY_WEBHOOK_SECRET", "SHOPIFY_ADMIN_TOKEN", "OPENAI_API_KEY")
        )
        or any(not re.fullmatch(r"[a-f0-9]{64}", values.get(key, "")) for key in SECRET_KEYS)
        or len({values[key] for key in SECRET_KEYS}) != len(SECRET_KEYS)
    ):
        raise RuntimeError("Unexpected disposable staging configuration.")
    return values


def verify_composed_environment(env, values, runtime_url):
    previous = json.loads(execute([*BASE, "config", "--format", "json"], "base config"))
    candidate = json.loads(
        execute([*RESTRICTED, "config", "--format", "json"], "restricted config", env=env)
    )
    issues = check_preflight(candidate)
    assert not issues, issues
    old_api = previous["services"]["api"]
    api = candidate["services"]["api"]
    variables = api["environment"]
    assert variables["DATABASE_URL"] == runtime_url
    assert variables["REQUIRE_RESTRICTED_RUNTIME"] == "true"
    assert not any(
        key in variables for key in ("POSTGRES_PASSWORD", "POSTGRES_USER", "POSTGRES_DB")
    )
    assert values["POSTGRES_PASSWORD"] not in json.dumps(api)
    for key in RUNTIME_KEYS:
        assert variables[key] == values[key]
    for key, expected in (
        ("POPIFY_ENV", "production"),
        ("PRIVATE_MOCK_STAGING", "true"),
        ("MANAGED_IDENTITY", "true"),
        ("COOKIE_SECURE", "true"),
        ("LLM_MODE", "mock"),
        ("ALLOW_EXTERNAL_AI", "false"),
        ("SHOPIFY_WEBHOOK_SECRET", ""),
        ("SHOPIFY_ADMIN_TOKEN", ""),
        ("OPENAI_API_KEY", ""),
    ):
        assert variables[key] == expected
    for key in ("networks", "ports", "user", "read_only", "cap_drop", "security_opt", "tmpfs"):
        assert api.get(key) == old_api.get(key)
    for name in ("db", "n8n", "operator-gateway"):
        assert candidate["services"][name] == previous["services"][name]
    print("PASS: rendered restricted profile excludes owner credentials and preserves isolation.")


def verify_runtime_container(env):
    execute(
        [*RESTRICTED, "exec", "-T", "api", "python", "-"],
        "runtime credential and database checks",
        env=env,
        stdin="""
import os
from app.config import settings
from app.db import engine
from sqlalchemy.exc import DBAPIError

assert settings.require_restricted_runtime and settings.private_mock_staging
assert settings.managed_identity and settings.llm_mode == "mock"
assert not settings.allow_external_ai
assert not any(key in os.environ for key in ("POSTGRES_PASSWORD", "POSTGRES_USER", "POSTGRES_DB"))
with engine.connect() as connection:
    assert connection.exec_driver_sql("SELECT current_user").scalar_one() == "popify_runtime_ci"
    assert connection.exec_driver_sql("SELECT count(*) FROM orders").scalar_one() > 0
try:
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE prohibited_staging_ddl (id integer)")
except DBAPIError as exc:
    assert getattr(exc.orig, "sqlstate", None) == "42501"
else:
    raise AssertionError("Restricted API database login could perform DDL")
""",
    )
    print("PASS: running API has only runtime credentials and cannot perform application DDL.")


def verify_gateway():
    admin = client(str(Path(os.environ["POPIFY_STAGING_TLS_DIR"]) / "tls.crt"))
    for _ in range(30):
        try:
            if call(admin, "/ready")[0] == 200:
                break
        except OSError:
            pass
        time.sleep(1)
    else:
        raise RuntimeError("Restricted API did not become ready through the HTTPS gateway.")
    report = verify_private_boundary(str(Path(os.environ["POPIFY_STAGING_TLS_DIR"]) / "tls.crt"))
    assert report["status"] == "verified", report
    token = login(admin, "ci-staging-admin")
    assert call(admin, "/operators")[0] == 200
    assert call(admin, "/metrics")[0] == 404
    assert call(admin, "/api/n8n/triage-next")[0] == 404
    assert call(admin, "/logout", {"csrf_token": token})[0] == 303
    print("PASS: existing managed identity and private HTTPS boundary survive role separation.")


def run():
    values = synthetic_settings()
    password = secrets.token_hex(32)
    runtime_url = f"postgresql+psycopg://{ROLE}:{password}@db:5432/commerceops"
    path = Path(os.environ["RUNNER_TEMP"]) / "popify-runtime.env"
    env = {
        **os.environ,
        "POPIFY_RUNTIME_ENV_FILE": str(path),
        "POPIFY_RUNTIME_DATABASE_URL": runtime_url,
    }
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            for key in RUNTIME_KEYS:
                stream.write(f"{key}={values[key]}\n")
        verify_composed_environment(env, values, runtime_url)
        execute(
            [
                *BASE,
                "exec",
                "-T",
                "db",
                "psql",
                "-X",
                "-v",
                "ON_ERROR_STOP=1",
                "-U",
                "commerceops",
                "-d",
                "commerceops",
            ],
            "synthetic runtime login provisioning",
            stdin=f"CREATE ROLE {ROLE} LOGIN PASSWORD '{password}';\n",
        )
        execute(
            [
                *BASE,
                "exec",
                "-T",
                "api",
                "python",
                "-m",
                "scripts.runtime_role",
                ROLE,
                "--schema",
                "public",
                "--apply",
            ],
            "synthetic runtime grant configuration",
        )
        execute(
            [
                *RESTRICTED,
                "up",
                "-d",
                "--no-deps",
                "--force-recreate",
                "--wait",
                "--wait-timeout",
                "120",
                "api",
            ],
            "restricted API replacement",
            env=env,
        )
        verify_runtime_container(env)
        verify_gateway()
    finally:
        path.unlink()


if __name__ == "__main__":
    run()
