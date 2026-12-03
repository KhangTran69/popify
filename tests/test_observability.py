import re

from app import main
from app.db import get_db
from app.observability import _line
from tests.conftest import client, override_db


def test_ready_reports_database_readiness():
    response = client.get("/ready")
    assert response.status_code == 200
    assert response.json() == {"status": "ready"}


def test_metrics_is_content_free_and_parseable():
    response = client.get("/metrics")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    assert "# TYPE popify_pending_approvals gauge" in response.text
    for line in response.text.splitlines():
        if line and not line.startswith("#"):
            name, _, value = line.rpartition(" ")
            assert re.fullmatch(r"[-+]?\d+(\.\d+)?", value), line
    assert "@" not in response.text and "example.test" not in response.text


def test_ready_reports_503_when_database_unavailable():
    class Broken:
        def execute(self, *args, **kwargs):
            raise RuntimeError("database down")

        def close(self):
            pass

    def broken_db():
        yield Broken()

    main.app.dependency_overrides[get_db] = broken_db
    try:
        response = client.get("/ready")
    finally:
        main.app.dependency_overrides[get_db] = override_db
    assert response.status_code == 503
    assert response.json() == {"detail": "database unavailable"}


def test_label_escaping_is_safe():
    assert _line("m", 1, {"k": 'a"b\\c'}) == 'm{k="a\\"b\\\\c"} 1'
