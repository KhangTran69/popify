import os
import re
import secrets
from collections.abc import Mapping
from ipaddress import ip_network
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_STORE_POLICIES = {
    "refund": "Refund requests are reviewed by an operator; no refund is automatic.",
    "cancellation": "Cancellation requests are reviewed by an operator; no cancellation is automatic.",
    "damaged_item": "Ask for a photo and brief description; do not promise reimbursement.",
    "order_status": "Only share the recorded status; do not infer a delivery date.",
    "other": "A support operator will review this request.",
}


def canonical_shop_domain(value: str) -> str:
    """One DNS label under the Shopify store domain, not a URL or suffix match."""
    domain = value.strip().lower()
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.myshopify\.com", domain):
        raise ValueError("Expected a single myshopify.com store hostname")
    return domain


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", hide_input_in_errors=True)
    database_url: str = "sqlite:///./commerceops.db"
    preview_mode: bool = False
    app_secret: str = "local-development-secret-change-me"
    shopify_webhook_secret: str = ""
    shopify_store_domain: str = ""
    shopify_admin_token: str = ""
    shopify_api_version: str = "2026-10"
    managed_identity: bool = False
    require_restricted_runtime: bool = False
    private_mock_staging: bool = False
    operator_session_minutes: int = Field(default=480, ge=15, le=480)
    operator_max_sessions: int = Field(default=5, ge=1, le=5)
    operator_origin: str = ""
    trusted_proxy_cidrs: str = ""
    allow_external_ai: bool = False
    operator_username: str = "operator"
    operator_password: str = "demo-change-me"
    llm_mode: Literal["mock", "openai"] = "mock"
    openai_api_key: str = ""
    openai_model: str = "gpt-4.1-mini"
    n8n_base_url: str = "http://n8n:5678"
    n8n_webhook_secret: str = "local-demo-secret"
    n8n_dispatch_enabled: bool = False
    order_delay_hours: int = Field(default=48, ge=1, le=8760)
    human_review_alert_seconds: int = Field(default=86400, ge=60, le=604800)
    mock_action_failures: int = Field(default=0, ge=0, le=10)
    mock_action_ambiguous: bool = False
    max_action_attempts: int = Field(default=3, ge=1, le=10)
    max_delivery_attempts: int = Field(default=3, ge=1, le=10)
    retry_base_seconds: int = Field(default=30, ge=1, le=3600)
    mock_retry_after_seconds: int = Field(default=0, ge=0, le=86400)
    store_policies: dict[str, str] = DEFAULT_STORE_POLICIES.copy()

    @field_validator("n8n_base_url")
    @classmethod
    def validate_worker_origin(cls, value):
        if not value:
            return ""
        try:
            parsed = urlsplit(value)
            port = parsed.port
            valid = (
                parsed.scheme in ("http", "https")
                and parsed.hostname
                and parsed.username is None
                and parsed.password is None
                and (port is None or port > 0)
                and parsed.path in ("", "/")
                and not parsed.query
                and not parsed.fragment
                and not any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value)
                and "\\" not in value
                and value
                in (f"{parsed.scheme}://{parsed.netloc}", f"{parsed.scheme}://{parsed.netloc}/")
            )
        except ValueError:
            valid = False
        if not valid:
            raise ValueError("N8N_BASE_URL must be an HTTP(S) origin without credentials")
        return value.rstrip("/")

    @field_validator("operator_origin")
    @classmethod
    def validate_operator_origin(cls, value):
        if not value:
            return ""
        parsed = urlsplit(value)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path
            or parsed.query
            or parsed.fragment
            or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value)
            or "\\" in value
            or value != "https://" + parsed.netloc
        ):
            raise ValueError("OPERATOR_ORIGIN must be an HTTPS origin without a path")
        # Accessing port also rejects malformed or out-of-range port numbers.
        port = parsed.port
        if port == 0:
            raise ValueError("OPERATOR_ORIGIN must use a nonzero HTTPS port")
        host = parsed.hostname
        if ":" in host:
            host = "[" + host + "]"
        return "https://" + host + (f":{port}" if port and port != 443 else "")

    @field_validator("trusted_proxy_cidrs")
    @classmethod
    def validate_trusted_proxy_cidrs(cls, value):
        if not value.strip():
            return ""
        parts = [part.strip() for part in value.split(",")]
        if not 1 <= len(parts) <= 16 or any(not part for part in parts):
            raise ValueError("TRUSTED_PROXY_CIDRS must contain 1 to 16 CIDR networks")
        try:
            networks = [ip_network(part, strict=True) for part in parts]
        except ValueError:
            raise ValueError(
                "TRUSTED_PROXY_CIDRS entries must be canonical CIDR networks"
            ) from None
        for version, maximum in ((4, 2**32 - 1), (6, 2**128 - 1)):
            ranges = sorted(
                (int(network.network_address), int(network.broadcast_address))
                for network in networks
                if network.version == version
            )
            covered_through = -1
            for start, end in ranges:
                if start > covered_through + 1:
                    break
                covered_through = max(covered_through, end)
            if ranges and ranges[0][0] == 0 and covered_through == maximum:
                raise ValueError("TRUSTED_PROXY_CIDRS cannot trust every address")
        return ",".join(str(network) for network in networks)

    @field_validator("shopify_store_domain")
    @classmethod
    def validate_shop_domain(cls, value):
        return canonical_shop_domain(value) if value else ""

    @model_validator(mode="after")
    def validate_store_policies(self):
        expected = {"refund", "cancellation", "damaged_item", "order_status", "other"}
        if set(self.store_policies) != expected:
            raise ValueError(
                "STORE_POLICIES must define refund, cancellation, damaged_item, order_status, and other"
            )
        if any(not value.strip() or len(value) > 2000 for value in self.store_policies.values()):
            raise ValueError("Each STORE_POLICIES entry must contain 1 to 2000 characters")
        return self


def validate_runtime_configuration(
    config: Settings, database_dialect: str, environ: Mapping[str, str]
) -> None:
    """Check deployment compatibility without opening a database or exposing secrets."""
    environment = environ.get("POPIFY_ENV", "production").lower()
    if not config.preview_mode and environment not in {"development", "production"}:
        raise RuntimeError("POPIFY_ENV must be development or production.")
    if config.private_mock_staging and (
        config.preview_mode
        or environment != "production"
        or not config.managed_identity
        or database_dialect != "postgresql"
        or not config.operator_origin
        or not config.trusted_proxy_cidrs
        or config.llm_mode != "mock"
        or config.allow_external_ai
        or config.openai_api_key
        or config.shopify_admin_token
        or config.shopify_webhook_secret
        or config.mock_action_failures
        or config.mock_action_ambiguous
        or config.n8n_base_url not in ("", "http://n8n:5678")
        or (config.n8n_dispatch_enabled and not config.n8n_base_url)
    ):
        raise RuntimeError("Private mock staging configuration violates the isolation contract.")
    if config.require_restricted_runtime and (
        config.preview_mode
        or environment != "production"
        or not config.managed_identity
        or database_dialect != "postgresql"
    ):
        raise RuntimeError(
            "Restricted runtime requires production managed identity and PostgreSQL."
        )
    if not config.preview_mode and environment == "production":
        if not config.managed_identity or database_dialect != "postgresql":
            raise RuntimeError("Production requires managed operator identity and PostgreSQL.")
        if config.shopify_webhook_secret and not config.shopify_store_domain:
            raise RuntimeError("Production Shopify intake requires a store allowlist.")
        if config.llm_mode == "openai" and not config.allow_external_ai:
            raise RuntimeError("External AI processing requires explicit configuration approval.")
        required = {
            "APP_SECRET": config.app_secret,
            "N8N_WEBHOOK_SECRET": config.n8n_webhook_secret,
            "N8N_ENCRYPTION_KEY": environ.get("N8N_ENCRYPTION_KEY", ""),
        }
        placeholders = {
            "local-development-secret-change-me",
            "change-me-in-real-use",
            "replace-with-a-random-url-safe-password",
            "demo-change-me",
            "local-demo-secret",
            "replace-with-random-key-before-sharing",
        }
        missing = [name for name, value in required.items() if not value or value in placeholders]
        if missing:
            raise RuntimeError(
                "Production requires non-placeholder values for: " + ", ".join(missing)
            )
        minimum_lengths = {
            "APP_SECRET": (config.app_secret, 32),
            "N8N_WEBHOOK_SECRET": (config.n8n_webhook_secret, 32),
            "N8N_ENCRYPTION_KEY": (environ.get("N8N_ENCRYPTION_KEY", ""), 32),
        }
        weak = [name for name, (value, minimum) in minimum_lengths.items() if len(value) < minimum]
        if weak:
            raise RuntimeError("Production values are too short for: " + ", ".join(weak))
        # Optional integration credentials must not grant access to another trust boundary.
        credentials = {
            **required,
            "SHOPIFY_WEBHOOK_SECRET": config.shopify_webhook_secret,
            "SHOPIFY_ADMIN_TOKEN": config.shopify_admin_token,
            "OPENAI_API_KEY": config.openai_api_key,
        }
        configured = [value for value in credentials.values() if value]
        if len(set(configured)) != len(configured):
            raise RuntimeError(
                "Production application, worker, encryption and integration credentials must be distinct."
            )
        if environ.get("COOKIE_SECURE", "false").lower() != "true":
            raise RuntimeError("COOKIE_SECURE=true is required in production.")


def load_settings():
    if os.environ.get("POPIFY_PREVIEW_MODE") == "1":
        # Ignore .env and neutralize all outbound integration settings for the
        # disposable UI preview. The temporary database URL is supplied by its runner.
        return Settings(
            _env_file=None,  # type: ignore[call-arg]
            database_url=os.environ["DATABASE_URL"],
            preview_mode=True,
            managed_identity=False,
            require_restricted_runtime=False,
            private_mock_staging=False,
            allow_external_ai=False,
            app_secret=secrets.token_urlsafe(32),
            shopify_webhook_secret="",
            shopify_store_domain="",
            shopify_admin_token="",
            operator_username="preview",
            operator_password="preview-only",
            llm_mode="mock",
            openai_api_key="",
            n8n_base_url="",
            n8n_dispatch_enabled=False,
            n8n_webhook_secret=secrets.token_urlsafe(32),
            order_delay_hours=48,
            mock_action_failures=0,
            mock_action_ambiguous=False,
            max_action_attempts=3,
            max_delivery_attempts=3,
            retry_base_seconds=30,
            mock_retry_after_seconds=0,
            store_policies=DEFAULT_STORE_POLICIES.copy(),
        )
    return Settings()


settings = load_settings()
