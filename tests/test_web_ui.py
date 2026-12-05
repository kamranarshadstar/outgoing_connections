"""Web UI helpers that need no database: validation, redirects, export paths."""
import os

import pytest

os.environ.setdefault("UI_PASSWORD", "test-password-123")
os.environ.setdefault("UI_SESSION_SECRET", "x" * 40)
os.environ.setdefault("POSTGRES_USER", "u")
os.environ.setdefault("POSTGRES_PASSWORD", "p")

app = pytest.importorskip("app")


def test_rule_form_validation():
    values, err = app.rule_form_values("country", "de", "isp3", "100", "1")
    assert err is None and values["match_value"] == "DE" and values["enabled"] is True
    values, err = app.rule_form_values("domain", "*.Example.COM", "isp2", "5", None)
    assert err is None and values["match_value"] == "example.com" and values["enabled"] is False
    assert "Match value" in app.rule_form_values("ip", "nope", "isp1", "1", "1")[1]
    assert "Target ISP" in app.rule_form_values("org", "Google", "isp 2/../x", "1", "1")[1]
    assert "Priority" in app.rule_form_values("org", "Google", "isp2", "-1", "1")[1]
    assert "Priority" in app.rule_form_values("org", "Google", "isp2", "abc", "1")[1]


@pytest.mark.parametrize("target,expected", [
    ("/rules", "/rules"), ("/destinations?q=x", "/destinations?q=x"),
    ("//evil.example", "/"), ("https://evil.example", "/"), ("", "/"), (None, "/"),
])
def test_safe_next_blocks_open_redirects(target, expected):
    assert app.safe_next(target) == expected


@pytest.mark.parametrize("path,allowed", [
    ("routes.json", True), ("routes.csv", True), ("status.json", True), ("isp/isp2.txt", True),
    ("../.env", False), ("isp/../../etc/passwd", False), ("isp/a/b.txt", False), ("other.json", False),
])
def test_export_download_whitelist(path, allowed):
    assert bool(app.EXPORT_FILE_RE.match(path)) is allowed


def test_like_escaping():
    assert app._like("50%_off\\") == "50\\%\\_off\\\\"


def test_ago():
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    assert app.ago(None) == "never"
    assert app.ago(now - timedelta(minutes=5)) == "5m ago"
    assert app.ago(now - timedelta(days=2, hours=3)) == "2d ago"


def test_live_endpoint_requires_login():
    from fastapi.testclient import TestClient
    res = TestClient(app.app).get("/api/live")
    assert res.status_code == 401 and res.json() == {"error": "login required"}
