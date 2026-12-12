"""Read-only preflight for a rendered restricted private mock staging profile.

Consume sensitive Compose JSON on stdin; never print its values or launch
containers. This checks configuration, not deployed topology or approval.
"""

import argparse
import json
import sys
from urllib.parse import unquote, urlsplit

MAX_CONFIG_BYTES = 512 * 1024
NETWORKS = {
    "api": {"data_plane", "worker_plane", "operator_plane"},
    "db": {"data_plane"},
    "n8n": {"worker_plane"},
    "operator-gateway": {"operator_plane", "ingress_plane"},
}
REQUIRED_API = {
    "POPIFY_ENV": "production",
    "PRIVATE_MOCK_STAGING": "true",
    "REQUIRE_RESTRICTED_RUNTIME": "true",
    "MANAGED_IDENTITY": "true",
    "COOKIE_SECURE": "true",
    "LLM_MODE": "mock",
    "ALLOW_EXTERNAL_AI": "false",
    "SHOPIFY_WEBHOOK_SECRET": "",
    "SHOPIFY_ADMIN_TOKEN": "",
    "OPENAI_API_KEY": "",
    "MOCK_ACTION_FAILURES": "0",
    "MOCK_ACTION_AMBIGUOUS": "false",
    "TRUSTED_PROXY_CIDRS": "172.28.10.0/24",
}
PLACEHOLDERS = {
    "replace-with-a-random-url-safe-password",
    "replace-with-random-key-before-sharing",
    "local-development-secret-change-me",
    "change-me-in-real-use",
    "local-demo-secret",
    "demo-change-me",
}


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate configuration field")
        result[key] = value
    return result


def check(config):
    """Return fixed issue codes, never configuration values."""
    issues = set()

    def require(condition, code):
        if not condition:
            issues.add(code)

    services = config["services"]
    networks = config["networks"]
    require(set(services) == set(NETWORKS), "unexpected_services")
    require(set(networks) == set().union(*NETWORKS.values()), "unexpected_networks")
    for name in ("data_plane", "worker_plane", "operator_plane"):
        require(networks[name].get("internal") is True, "noninternal_service_network")
    require(networks["ingress_plane"].get("internal", False) is False, "invalid_ingress_network")
    require(
        networks["operator_plane"]["ipam"]["config"] == [{"subnet": "172.28.10.0/24"}],
        "proxy_network_mismatch",
    )
    for name, expected in NETWORKS.items():
        service = services[name]
        require(set(service["networks"]) == expected, "network_membership_mismatch")
        require(not service.get("network_mode"), "network_mode_override")
        require(not service.get("privileged"), "privileged_container")
        require(not service.get("pid") and not service.get("ipc"), "namespace_override")
        require(
            not service.get("devices") and not service.get("volumes_from"),
            "host_resource_override",
        )
        require(not service.get("cap_add"), "extra_capabilities")
        require(not service.get("extra_hosts"), "host_mapping_override")
        require(
            not service.get("post_start") and not service.get("pre_stop"),
            "lifecycle_hook_override",
        )
        if name != "operator-gateway":
            require(not service.get("ports"), "unexpected_host_port")
    api, db, n8n, gateway = (services[name] for name in ("api", "db", "n8n", "operator-gateway"))
    env = api["environment"]
    owner = db["environment"]
    worker = n8n["environment"]
    require(all(env.get(key) == value for key, value in REQUIRED_API.items()), "unsafe_api_mode")
    require(env.get("N8N_BASE_URL", "http://n8n:5678") in ("", "http://n8n:5678"), "worker_origin")
    require(
        not (env.get("N8N_DISPATCH_ENABLED") == "true" and env.get("N8N_BASE_URL") == ""),
        "worker_origin",
    )
    require(env.get("POPIFY_PREVIEW_MODE", "0") == "0", "unsafe_api_mode")
    require(api.get("user") == "10001:10001" and api.get("read_only") is True, "api_isolation")
    require(api.get("init") is True and set(api.get("cap_drop", [])) == {"ALL"}, "api_isolation")
    require("no-new-privileges:true" in api.get("security_opt", []), "api_isolation")
    require(api.get("tmpfs") == ["/tmp:rw,noexec,nosuid,nodev,size=64m,mode=1777"], "api_tmpfs")
    require(
        not api.get("volumes") and not api.get("secrets") and not api.get("configs"),
        "api_mount_override",
    )
    require(not api.get("entrypoint") and not api.get("command"), "api_command_override")
    require(
        not any(key in env for key in ("POSTGRES_PASSWORD", "POSTGRES_USER", "POSTGRES_DB")),
        "owner_env_present",
    )
    url = urlsplit(env["DATABASE_URL"])
    password = unquote(url.password or "")
    owner_password = owner.get("POSTGRES_PASSWORD")
    owner_user = owner.get("POSTGRES_USER")
    require(
        url.scheme == "postgresql+psycopg"
        and url.hostname == "db"
        and url.port == 5432
        and not url.query
        and not url.fragment
        and url.path == "/" + owner["POSTGRES_DB"]
        and bool(url.username)
        and unquote(url.username or "") != owner_user,
        "runtime_database_identity",
    )
    values = [
        password,
        owner_password,
        env.get("APP_SECRET"),
        env.get("N8N_WEBHOOK_SECRET"),
        worker.get("N8N_ENCRYPTION_KEY"),
    ]
    require(
        all(
            isinstance(value, str) and len(value) >= 32 and value not in PLACEHOLDERS
            for value in values
        ),
        "missing_or_weak_secret",
    )
    require(len(set(values)) == len(values), "credential_reuse")
    require(
        env.get("N8N_WEBHOOK_SECRET") == worker.get("N8N_WEBHOOK_SECRET"), "worker_secret_mismatch"
    )
    require(
        env.get("N8N_ENCRYPTION_KEY") == worker.get("N8N_ENCRYPTION_KEY"), "worker_key_mismatch"
    )
    if isinstance(owner_password, str) and owner_password:
        require(owner_password not in json.dumps(api), "owner_secret_in_api")
    require(
        worker.get("N8N_DIAGNOSTICS_ENABLED") == "false"
        and worker.get("N8N_UNVERIFIED_PACKAGES_ENABLED") == "false"
        and worker.get("EXECUTIONS_DATA_PRUNE") == "true",
        "unsafe_worker_mode",
    )
    ports = gateway.get("ports", [])
    require(
        len(ports) == 1
        and ports[0].get("host_ip") == "127.0.0.1"
        and ports[0].get("target") == 8443
        and str(ports[0].get("published")) == "8444"
        and ports[0].get("protocol", "tcp") == "tcp",
        "nonloopback_gateway",
    )
    origin = urlsplit(env["OPERATOR_ORIGIN"])
    require(
        origin.scheme == "https"
        and bool(origin.hostname)
        and origin.username is None
        and origin.password is None
        and not origin.path
        and not origin.query
        and not origin.fragment,
        "operator_origin",
    )
    mounts = {
        "db": {"/var/lib/postgresql/data": ("volume", False)},
        "n8n": {
            "/home/node/.n8n": ("volume", False),
            "/workflows": ("bind", True),
            "/commerceops-scripts": ("bind", True),
        },
        "operator-gateway": {
            "/etc/nginx/nginx.conf": ("bind", True),
            "/etc/nginx/tls": ("bind", True),
        },
    }
    for name, expected in mounts.items():
        entries = services[name].get("volumes", [])
        actual = {item["target"]: (item["type"], item.get("read_only", False)) for item in entries}
        require(len(entries) == len(expected) and actual == expected, "unexpected_mount")
    return sorted(issues)


def main(argv=None):
    argparse.ArgumentParser(description=__doc__).parse_args(argv)
    try:
        raw = sys.stdin.buffer.read(MAX_CONFIG_BYTES + 1)
        if not 0 < len(raw) <= MAX_CONFIG_BYTES:
            raise ValueError("Invalid size")
        issues = check(json.loads(raw, object_pairs_hook=unique_object))
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError):
        issues = ["invalid_rendered_configuration"]
    print(
        json.dumps(
            {
                "scope": "restricted_loopback_mock_configuration_only",
                "status": "failed" if issues else "verified",
                "issues": issues,
                "gate_decision": "not_evaluated",
            },
            sort_keys=True,
        )
    )
    return 2 if issues else 0


if __name__ == "__main__":
    sys.exit(main())
