"""Read-only restricted staging preflight negative cases."""

from copy import deepcopy

import pytest

from scripts.staging_preflight import NETWORKS, REQUIRED_API, check


def rendered():
    owner, runtime, app, worker, key = ("a" * 32, "b" * 32, "c" * 32, "d" * 32, "e" * 32)
    services = {
        name: {"networks": dict.fromkeys(networks, {})} for name, networks in NETWORKS.items()
    }
    services["api"].update(
        user="10001:10001",
        read_only=True,
        init=True,
        cap_drop=["ALL"],
        security_opt=["no-new-privileges:true"],
        tmpfs=["/tmp:rw,noexec,nosuid,nodev,size=64m,mode=1777"],
        environment={
            **REQUIRED_API,
            "DATABASE_URL": f"postgresql+psycopg://runtime:{runtime}@db:5432/commerceops",
            "APP_SECRET": app,
            "N8N_WEBHOOK_SECRET": worker,
            "N8N_ENCRYPTION_KEY": key,
            "OPERATOR_ORIGIN": "https://localhost:8444",
        },
    )
    services["db"].update(
        environment={
            "POSTGRES_USER": "owner",
            "POSTGRES_DB": "commerceops",
            "POSTGRES_PASSWORD": owner,
        },
        volumes=[{"target": "/var/lib/postgresql/data", "type": "volume"}],
    )
    services["n8n"].update(
        environment={
            "N8N_WEBHOOK_SECRET": worker,
            "N8N_ENCRYPTION_KEY": key,
            "N8N_DIAGNOSTICS_ENABLED": "false",
            "N8N_UNVERIFIED_PACKAGES_ENABLED": "false",
            "EXECUTIONS_DATA_PRUNE": "true",
        },
        volumes=[
            {"target": "/home/node/.n8n", "type": "volume"},
            {"target": "/workflows", "type": "bind", "read_only": True},
            {"target": "/commerceops-scripts", "type": "bind", "read_only": True},
        ],
    )
    services["operator-gateway"].update(
        ports=[{"host_ip": "127.0.0.1", "target": 8443, "published": "8444"}],
        volumes=[
            {"target": "/etc/nginx/nginx.conf", "type": "bind", "read_only": True},
            {"target": "/etc/nginx/tls", "type": "bind", "read_only": True},
        ],
    )
    networks = {
        name: {"internal": name != "ingress_plane"} for name in set().union(*NETWORKS.values())
    }
    networks["operator_plane"]["ipam"] = {"config": [{"subnet": "172.28.10.0/24"}]}
    return {"services": services, "networks": networks}


def test_preflight_is_read_only():
    config = rendered()
    previous = deepcopy(config)
    assert check(config) == []
    assert config == previous


@pytest.mark.parametrize(
    ("path", "value", "issue"),
    [
        (("services", "api", "ports"), [{"target": 8000}], "unexpected_host_port"),
        (("services", "api", "privileged"), True, "privileged_container"),
        (("services", "api", "read_only"), False, "api_isolation"),
        (("services", "api", "command"), ["sh"], "api_command_override"),
        (("services", "api", "environment", "ALLOW_EXTERNAL_AI"), "true", "unsafe_api_mode"),
        (("services", "api", "environment", "POSTGRES_PASSWORD"), "a" * 32, "owner_env_present"),
        (("services", "api", "environment", "APP_SECRET"), "b" * 32, "credential_reuse"),
        (
            ("services", "api", "environment", "N8N_WEBHOOK_SECRET"),
            "x" * 32,
            "worker_secret_mismatch",
        ),
        (
            ("services", "api", "environment", "OPERATOR_ORIGIN"),
            "http://localhost",
            "operator_origin",
        ),
        (
            ("services", "operator-gateway", "ports"),
            [{"host_ip": "0.0.0.0"}],
            "nonloopback_gateway",
        ),
        (("services", "n8n", "extra_hosts"), ["example.test:127.0.0.1"], "host_mapping_override"),
        (("networks", "worker_plane", "internal"), False, "noninternal_service_network"),
    ],
)
def test_preflight_rejects_configuration_drift(path, value, issue):
    config = rendered()
    target = config
    for part in path[:-1]:
        target = target[part]
    target[path[-1]] = value
    assert issue in check(config)


@pytest.mark.parametrize("field", ["devices", "volumes_from", "post_start", "pre_stop"])
def test_preflight_rejects_host_resource_and_lifecycle_overrides(field):
    config = rendered()
    config["services"]["api"][field] = ["unexpected"]
    expected = (
        "host_resource_override"
        if field in ("devices", "volumes_from")
        else "lifecycle_hook_override"
    )
    assert expected in check(config)


def test_preflight_rejects_dispatch_without_worker_and_preview_override():
    config = rendered()
    env = config["services"]["api"]["environment"]
    env.update(N8N_DISPATCH_ENABLED="true", N8N_BASE_URL="", POPIFY_PREVIEW_MODE="1")
    assert set(check(config)) >= {"worker_origin", "unsafe_api_mode"}
