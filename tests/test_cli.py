from __future__ import annotations

import json
import shutil

import pytest
from typer.testing import CliRunner

from pils_service import __version__
from pils_service.cli import app
from pils_service.store import ScanRecord, Store
from tests.conftest import fixture_cases

CASES = fixture_cases()
needs_fixtures = pytest.mark.skipif(not CASES, reason="no receipts in tests/fixtures (kept out of git)")
runner = CliRunner(env={"COLUMNS": "200"})


@pytest.fixture
def scans(env):
    """A scan log with one good scan, one needing review and one failure."""
    store = Store(env / "scans.db")
    store.insert(
        ScanRecord(
            id="01A", source="upload", success=True, duration_ms=120, format="bml",
            timing={"preprocess": 5, "ocr": 110, "parse": 1, "total": 120},
            image_bytes=1000, image_sha256="a" * 64,
            result={"amount": "140.00", "recipient_account": "7730000351257"}, warnings=[],
        )
    )
    store.insert(
        ScanRecord(
            id="01B", source="url", success=True, duration_ms=300, format="bml", needs_review=True,
            result={"amount": None}, warnings=["amount: could not be read"],
        )
    )
    store.insert(ScanRecord(id="01C", source="upload", success=False, duration_ms=4, error_code="unknown_format"))
    store.close()
    return env


def _json(*args: str):
    result = runner.invoke(app, list(args))
    assert result.exit_code == 0, result.output
    return json.loads(result.output)


def test_version():
    result = runner.invoke(app, ["version"])
    assert result.exit_code == 0 and result.output.strip() == __version__


def test_status_when_service_is_down(scans, monkeypatch):
    monkeypatch.setenv("PILS_SERVICE_PORT", "59999")
    from pils_service.config import get_settings

    get_settings.cache_clear()
    report = _json("status", "--json")
    assert report["health"] is None
    assert report["today"]["count"] == 3

    text = runner.invoke(app, ["status"])
    assert text.exit_code == 0
    assert "Pils Service is down" in text.output


def test_status_without_scan_log(env):
    assert _json("status", "--json")["today"] is None


def test_logs(scans):
    assert [s["id"] for s in _json("logs", "--json")] == ["01A", "01B", "01C"]
    assert [s["id"] for s in _json("logs", "--json", "--failed")] == ["01C"]
    assert [s["id"] for s in _json("logs", "--json", "--review")] == ["01B"]
    assert [s["id"] for s in _json("logs", "--json", "--format", "bml", "--last", "1")] == ["01B"]
    assert _json("logs", "--json", "--since", "2999-01-01") == []
    table = runner.invoke(app, ["logs"])
    assert table.exit_code == 0 and "unknown_format" in table.output


def test_show(scans):
    scan = _json("show", "01A", "--json")
    assert scan["result"]["amount"] == "140.00"
    assert scan["result"]["recipient_account"] == "*********1257"
    assert scan["timing"]["ocr"] == 110
    assert runner.invoke(app, ["show", "01A"]).exit_code == 0
    assert runner.invoke(app, ["show", "missing"]).exit_code == 1


def test_stats(scans):
    report = _json("stats", "--json", "--days", "7")
    assert report["count"] == 3
    assert report["success_rate"] == pytest.approx(0.6667)
    assert report["by_format"]["bml"]["count"] == 2
    assert report["errors"] == {"unknown_format": 1}
    assert runner.invoke(app, ["stats", "--today"]).exit_code == 0


def test_read_commands_without_scan_log(env):
    for command in (["logs"], ["stats"], ["show", "x"], ["prune"]):
        result = runner.invoke(app, command)
        assert result.exit_code == 1 and "No scan log" in result.output


@needs_fixtures
def test_test_command(env):
    image, expected = CASES[0]
    body = _json("test", str(image), "--raw-text", "--save-debug", str(env / "debug"))
    assert body["data"] == expected["data"]
    assert body["raw_text"]
    assert (env / "debug" / "preprocessed.png").exists()


def test_test_command_on_unsupported_file(env):
    path = env / "note.jpg"
    path.write_text("not an image")
    result = runner.invoke(app, ["test", str(path)])
    assert result.exit_code == 1
    assert json.loads(result.output)["error"]["code"] == "unsupported_image_type"


@needs_fixtures
def test_bench(env):
    folder = CASES[0][0].parent
    report = _json("bench", str(folder), "--json", "--repeat", "2")
    assert report["summary"]["images"] >= 1
    assert report["summary"]["p50_ms"] > 0
    assert report["results"][0]["result"] == "ok"
    assert runner.invoke(app, ["bench", str(folder), "--repeat", "1"]).exit_code == 0


def test_key_lifecycle(env):
    assert _json("key", "list", "--json") == []  # no database yet

    created = runner.invoke(app, ["key", "create", "web"])
    assert created.exit_code == 0
    key = created.output.strip().splitlines()[-1]
    assert key.startswith("pils_")
    assert runner.invoke(app, ["key", "create", "web"]).exit_code == 1  # name taken
    assert runner.invoke(app, ["key", "create", "env"]).exit_code == 1  # reserved

    store = Store(env / "scans.db")
    assert store.find_key(key)["name"] == "web"
    store.insert(ScanRecord(id="01K", source="upload", success=True, duration_ms=1, key_id=store.find_key(key)["id"]))

    listed = _json("key", "list", "--json")
    assert [(k["name"], k["disabled"], k["request_count"], k["requests_today"]) for k in listed] == [("web", False, 1, 1)]
    assert key not in json.dumps(listed)
    table = runner.invoke(app, ["key", "list"])
    assert table.exit_code == 0 and "web" in table.output and key not in table.output
    assert _json("logs", "--json", "--key", "web")[0]["key_name"] == "web"
    assert _json("stats", "--json")["by_key"]["web"]["count"] == 1

    assert runner.invoke(app, ["key", "disable", "web"]).exit_code == 0
    assert store.find_key(key) is None
    assert _json("key", "list", "--json")[0]["disabled"] is True
    assert runner.invoke(app, ["key", "enable", "web"]).exit_code == 0
    assert store.find_key(key)["name"] == "web"

    assert runner.invoke(app, ["key", "delete", "web"], input="n\n").exit_code == 1  # declined
    assert store.find_key(key) is not None
    assert runner.invoke(app, ["key", "delete", "web", "--yes"]).exit_code == 0
    assert store.find_key(key) is None
    assert runner.invoke(app, ["key", "disable", "web"]).exit_code == 1  # gone
    store.close()


def test_serve_refuses_without_any_key(env, monkeypatch):
    from pils_service.config import get_settings

    monkeypatch.delenv("PILS_SERVICE_API_KEY")
    get_settings.cache_clear()
    result = runner.invoke(app, ["serve"])
    assert result.exit_code == 1 and "No API key exists" in result.output


def test_prune(scans):
    result = runner.invoke(app, ["prune"])
    assert result.exit_code == 0 and "Deleted 0 log rows" in result.output


@pytest.mark.skipif(shutil.which("systemctl") is not None, reason="would control a real service")
def test_service_commands_without_systemd(env):
    for command in (["service", "start"], ["service", "stop"], ["service", "restart"]):
        result = runner.invoke(app, command)
        assert result.exit_code == 1 and "systemd is not available" in result.output
