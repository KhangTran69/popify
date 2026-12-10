"""Startup security checks are shared by the application and container migrator."""

from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.config import Settings, validate_runtime_configuration
from scripts import migrate, startup

ENV = {
    "POPIFY_ENV": "production",
    "COOKIE_SECURE": "true",
    "N8N_ENCRYPTION_KEY": "synthetic-config-encryption-key-32-characters",
}


def configuration(**changes):
    values = {
        "managed_identity": True,
        "preview_mode": False,
        "app_secret": "synthetic-config-application-secret-32-characters",
        "n8n_webhook_secret": "synthetic-config-worker-secret-32-characters",
        "shopify_webhook_secret": "",
        "shopify_store_domain": "",
        "shopify_admin_token": "",
        "openai_api_key": "",
        "llm_mode": "mock",
        "allow_external_ai": False,
    }
    return Settings(**{**values, **changes})


@pytest.mark.parametrize(
    "origin",
    [
        "https://localhost:0",
        "https://localhost\\invalid",
        "https://local\x00host",
        "https://local\x7fhost",
        "https://localhost:65536",
        "https://synthetic-secret@localhost",
    ],
)
def test_operator_origin_rejects_ambiguous_input(origin):
    with pytest.raises(ValidationError) as error:
        Settings(operator_origin=origin)
    assert "synthetic-secret" not in str(error.value)


def test_operator_origin_canonicalizes_valid_https():
    assert Settings(operator_origin="https://LOCALHOST:443").operator_origin == "https://localhost"
    assert Settings(operator_origin="https://[::1]:8444").operator_origin == "https://[::1]:8444"


@pytest.mark.parametrize(
    "changes",
    [
        {"shopify_webhook_secret": "synthetic-config-worker-secret-32-characters"},
        {"shopify_admin_token": "synthetic-config-application-secret-32-characters"},
        {"openai_api_key": "synthetic-config-encryption-key-32-characters"},
        {"shopify_webhook_secret": "synthetic-same-key", "openai_api_key": "synthetic-same-key"},
    ],
)
def test_production_integration_credentials_must_be_distinct(changes):
    with pytest.raises(RuntimeError, match="distinct") as error:
        validate_runtime_configuration(
            configuration(shopify_store_domain="demo.myshopify.com", **changes),
            "postgresql",
            ENV,
        )
    for secret in changes.values():
        assert secret not in str(error.value)


def test_startup_validates_before_migration(monkeypatch):
    config = configuration()
    monkeypatch.setattr(migrate, "settings", config)
    for key, value in ENV.items():
        monkeypatch.setenv(key, value)
    target = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))
    calls = []
    monkeypatch.setattr(migrate, "migrate", lambda db: calls.append(db))
    monkeypatch.setenv("COOKIE_SECURE", "false")
    with pytest.raises(RuntimeError, match="COOKIE_SECURE"):
        migrate.migrate_for_startup(target)
    assert not calls
    monkeypatch.setenv("COOKIE_SECURE", "true")
    migrate.migrate_for_startup(target)
    assert calls == [target]


@pytest.mark.parametrize(
    "changes,dialect,environment",
    [
        ({"preview_mode": True}, "postgresql", ENV),
        ({"managed_identity": False}, "postgresql", ENV),
        ({}, "sqlite", ENV),
        ({}, "postgresql", {**ENV, "POPIFY_ENV": "development"}),
    ],
)
def test_restricted_runtime_requires_managed_production_postgres(changes, dialect, environment):
    with pytest.raises(RuntimeError, match="Restricted runtime requires"):
        validate_runtime_configuration(
            configuration(require_restricted_runtime=True, **changes), dialect, environment
        )


def test_restricted_runtime_cannot_run_startup_migrations(monkeypatch):
    monkeypatch.setattr(migrate, "settings", configuration(require_restricted_runtime=True))
    for key, value in ENV.items():
        monkeypatch.setenv(key, value)
    target = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))
    calls = []
    monkeypatch.setattr(migrate, "migrate", lambda db: calls.append(db))
    with pytest.raises(RuntimeError, match="Startup migrations are disabled"):
        migrate.migrate_for_startup(target)
    assert not calls


@pytest.mark.parametrize("restricted", [False, True])
def test_container_launcher_only_migrates_in_legacy_mode(monkeypatch, restricted):
    monkeypatch.setattr(startup, "settings", configuration(require_restricted_runtime=restricted))
    for key, value in ENV.items():
        monkeypatch.setenv(key, value)
    target = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))
    monkeypatch.setattr(startup, "engine", target)
    calls = []
    monkeypatch.setattr(startup, "migrate_for_startup", lambda db: calls.append(db))
    commands = []
    monkeypatch.setattr(startup.os, "execv", lambda exe, args: commands.append((exe, args)))
    startup.main()
    assert calls == ([] if restricted else [target])
    assert len(commands) == 1
    assert commands[0][1][1:4] == ["-m", "uvicorn", "app.main:app"]


def private_configuration(**changes):
    return configuration(
        **{
            "private_mock_staging": True,
            "operator_origin": "https://localhost:8444",
            "trusted_proxy_cidrs": "172.28.10.0/24",
            "n8n_base_url": "http://n8n:5678",
            **changes,
        }
    )


def test_private_mock_profile_allows_only_expected_configuration():
    validate_runtime_configuration(private_configuration(), "postgresql", ENV)


@pytest.mark.parametrize(
    "changes",
    [
        {"operator_origin": ""},
        {"trusted_proxy_cidrs": ""},
        {"managed_identity": False},
        {"preview_mode": True},
        {"llm_mode": "openai"},
        {"allow_external_ai": True},
        {"shopify_webhook_secret": "synthetic-secret"},
        {"shopify_admin_token": "synthetic-secret"},
        {"openai_api_key": "synthetic-secret"},
        {"mock_action_failures": 1},
        {"mock_action_ambiguous": True},
        {"n8n_base_url": "https://other.example.test"},
        {"n8n_base_url": "", "n8n_dispatch_enabled": True},
    ],
)
def test_private_mock_profile_rejects_configuration_drift(changes):
    with pytest.raises(RuntimeError, match="isolation contract") as error:
        validate_runtime_configuration(private_configuration(**changes), "postgresql", ENV)
    assert "synthetic-secret" not in str(error.value)


def test_private_mock_profile_rejects_wrong_environment_or_database():
    for dialect, environment in (
        ("sqlite", ENV),
        ("postgresql", {**ENV, "POPIFY_ENV": "development"}),
    ):
        with pytest.raises(RuntimeError, match="isolation contract"):
            validate_runtime_configuration(private_configuration(), dialect, environment)
