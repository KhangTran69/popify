from starlette.requests import Request

from app.config import Settings
from app.security import trusted_client_address


def request(peer, headers=None):
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/login",
            "headers": [
                (name.lower().encode("latin-1"), value.encode("latin-1"))
                for name, value in (headers or [])
            ],
            "client": (peer, 50000),
            "scheme": "https",
            "server": ("testserver", 443),
            "query_string": b"",
        }
    )


def test_forwarded_address_requires_a_trusted_direct_peer(monkeypatch):
    from app import security

    monkeypatch.setattr(security.settings, "trusted_proxy_cidrs", "172.28.10.0/24")
    assert (
        trusted_client_address(request("198.51.100.7", [("X-Forwarded-For", "203.0.113.20")]))
        == "198.51.100.7"
    )
    assert (
        trusted_client_address(request("172.28.10.2", [("X-Forwarded-For", "203.0.113.20")]))
        == "203.0.113.20"
    )


def test_ambiguous_forwarded_addresses_fail_closed_to_one_bucket(monkeypatch):
    from app import security

    monkeypatch.setattr(security.settings, "trusted_proxy_cidrs", "172.28.10.0/24")
    ambiguous = (
        request("172.28.10.2"),
        request("172.28.10.2", [("X-Forwarded-For", "203.0.113.20, 203.0.113.21")]),
        request(
            "172.28.10.2",
            [
                ("X-Forwarded-For", "203.0.113.20"),
                ("X-Forwarded-For", "203.0.113.21"),
            ],
        ),
        request("172.28.10.2", [("X-Forwarded-For", "not-an-address")]),
        request("172.28.10.2", [("X-Forwarded-For", "0.0.0.0")]),
    )
    assert {trusted_client_address(item) for item in ambiguous} == {"invalid-forwarded-client"}


def test_trusted_proxy_configuration_rejects_unbounded_or_malformed_networks():
    import pytest
    from pydantic import ValidationError

    for value in (
        "0.0.0.0/0",
        "::/0",
        "0.0.0.0/1,128.0.0.0/1",
        "::/1,8000::/1",
        "private",
        "172.28.10.2/24",
    ):
        with pytest.raises(ValidationError):
            Settings(trusted_proxy_cidrs=value)
    assert (
        Settings(trusted_proxy_cidrs="172.28.10.0/24, 2001:db8::/64").trusted_proxy_cidrs
        == "172.28.10.0/24,2001:db8::/64"
    )
