import json
import ssl
import time
from datetime import datetime, timedelta, timezone

import pytest

from codex_hub import __version__
from codex_hub import server_health as health


@pytest.mark.parametrize("destination,category", [
    ("https://hub.example.invalid:8443/hub/", "redirect_origin"),
    ("https://203.0.113.10/hub/", "redirect_origin"),
    ("http://hub.example.invalid/hub/", "redirect_origin"),
    ("/hub", "redirect_loop"),
])
def test_public_redirect_rejects_internal_port_and_wrong_origin(monkeypatch, destination, category):
    requested = []
    def response(url, timeout):
        requested.append(url)
        return 308, {"Location": destination}, b"", time.time() + 20 * 86400
    monkeypatch.setattr(health, "_https_response", response)
    result = health.probe_entry("https://hub.example.invalid/hub", "/hub")
    assert result == {"ok": False, "category": category}
    assert requested == ["https://hub.example.invalid/hub"]


def test_relative_redirects_and_short_lived_compatibility_certificate(monkeypatch):
    responses = iter([
        (308, {"Location": "/hub/"}, b""),
        (303, {"Location": "/hub/login"}, b""),
        (200, {"X-Hub-Page": __version__}, b"login"),
    ])
    def response(url, timeout):
        return (*next(responses), time.time() + 5 * 86400)
    monkeypatch.setattr(health, "_https_response", response)
    result = health.probe_entry("https://203.0.113.10/hub", "/hub")
    assert result["ok"] and result["redirects"] == 2


@pytest.mark.parametrize("body,headers,category", [
    (b"network sign-in", {}, "unexpected_page"),
    (b"login", {"X-Hub-Page": "0.1"}, "unexpected_page"),
])
def test_login_requires_current_application_marker(monkeypatch, body, headers, category):
    monkeypatch.setattr(health, "_https_response", lambda *a: (200, headers, body, time.time() + 20 * 86400))
    assert health.probe_entry("https://hub.example.invalid/hub", "/hub/login")["category"] == category


def test_certificate_expiry_and_invalid_chain_are_visible(monkeypatch):
    monkeypatch.setattr(health, "_https_response", lambda *a: (200, {"X-Hub-Page": __version__}, b"", time.time() + 86400))
    result = health.probe_entry("https://hub.example.invalid/hub", "/hub/login")
    assert not result["ok"] and result["category"] == "certificate_expiring"
    def invalid(*args):
        raise ssl.SSLCertVerificationError("private error detail")
    monkeypatch.setattr(health, "_https_response", invalid)
    assert health.probe_entry("https://hub.example.invalid/hub", "/") == {"ok": False, "category": "certificate_invalid"}


@pytest.mark.parametrize("body,expected", [(b'{"ok":true}', True), (b'{"ok":false}', False), (b"portal", False)])
def test_health_requires_valid_payload(monkeypatch, body, expected):
    monkeypatch.setattr(health, "_https_response", lambda *a: (200, {}, body, time.time() + 20 * 86400))
    assert health.probe_entry("https://hub.example.invalid/hub", "/hub/healthz", health=True)["ok"] is expected


def test_snapshot_detects_stopped_monitor_and_confirmations_are_per_failure(tmp_path, capsys):
    path = tmp_path / "health.json"
    def report(failures):
        return {"collected_at": datetime.now(timezone.utc).isoformat(), "failures": failures}
    assert health.record_health(path, report(["nginx"]))
    assert health.record_health(path, report(["public_home"]))
    assert not health.record_health(path, report(["public_home"]))
    capsys.readouterr()
    assert not health.record_health(path, report(["public_home"]))
    assert capsys.readouterr().out == ""
    assert health.record_health(path, report([]))
    assert json.loads(capsys.readouterr().out)["server_health"] == "healthy"
    stale = report([])
    stale["collected_at"] = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    path.write_text(json.dumps(stale))
    assert health.read_snapshot(path) == {"available": False, "category": "stale"}
    path.write_text("[]")
    assert not health.read_snapshot(path)["available"]
