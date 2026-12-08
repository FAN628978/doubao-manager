import json
import socket
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient

import app as application
from doubao_manager import hub_agent


def test_restart_applies_pulled_settings_and_preserves_local_state(tmp_path, monkeypatch):
    defaults = json.loads(application.DEFAULT_SETTINGS_PATH.read_text(encoding="utf-8"))
    defaults["hub"].update(hub_url="http://localhost:8770", name="", auto_connect=False)
    defaults["tasks"].update(timer_enabled=True, timer_interval_seconds=86400, processing_limit=4)
    path = tmp_path / "settings.defaults.json"
    path.write_text(json.dumps(defaults), encoding="utf-8")
    monkeypatch.setattr(application, "DEFAULT_SETTINGS_PATH", path)
    monkeypatch.setattr(application, "DB_PATH", tmp_path / "manager.sqlite3")
    monkeypatch.setattr(application, "async_playwright", lambda: AsyncMock())
    ctl = application.hub_control
    hub_agent.write_json(ctl.path, {"local_key": "local", "hub": "http://localhost:8000"})
    presets_url = "/api/v1/videos/confirmation-presets"

    with TestClient(application.app) as client:
        assert ctl.status()["hub_url"] == "http://localhost:8770"
        assert ctl.status()["name"] == socket.gethostname()
        assert client.get("/api/settings/processing-limit").json()["processing_limit"] == 4
        timer = client.get("/api/settings/next-task-timer").json()
        assert timer["enabled"] and timer["deadline_ms"] > 0
        assert client.put("/api/settings/processing-limit", json={"processing_limit": 1}).is_success
        assert client.post(presets_url, json={"name": "本机临时", "text": "仅本次使用"}).is_success
        assert client.put(f"{presets_url}/preset_default", json={"name": "默认", "text": "本机修改"}).is_success
        assert json.loads(path.read_text(encoding="utf-8")) == defaults

    defaults["tasks"].update(processing_limit=5, browser_zoom_percent=120)
    shared_presets = [
        {"id": "preset_default", "name": "默认", "text": "新的默认确认语"},
        {"id": "preset_custom", "name": "备选", "text": "另一条确认语"},
    ]
    defaults["tasks"]["confirmation_presets"] = shared_presets
    defaults["hub"].update(hub_url="http://localhost:9000", auto_accept=False)
    path.write_text(json.dumps(defaults), encoding="utf-8")
    with TestClient(application.app) as client:
        assert client.get("/api/settings/processing-limit").json()["processing_limit"] == 5
        assert client.get("/api/settings/browser-zoom").json()["zoom_percent"] == 120
        assert client.get("/api/settings/next-task-timer").json() == timer
        presets = client.get(presets_url).json()
        assert [{key: p[key] for key in ("id", "name", "text")} for p in presets] == shared_presets
        assert client.get("/api/v1/videos/confirm-answer").json() == {"text": "新的默认确认语"}
        saved = hub_agent.read_json(ctl.path)
        assert saved["local_key"] == "local"
        assert saved["hub_url"] == "http://localhost:9000" and not saved["auto_accept"]
        assert saved["journal_hub"] == "http://localhost:8000"
        assert saved["journal_scope"] == saved["hub_url"]
