from unittest.mock import AsyncMock

from fastapi.testclient import TestClient

import app as application


def test_restart_preserves_confirmation_presets_in_database(tmp_path, monkeypatch):
    monkeypatch.setattr(application, "DB_PATH", tmp_path / "manager.sqlite3")
    monkeypatch.setattr(application, "async_playwright", lambda: AsyncMock())
    presets_url = "/api/v1/videos/confirmation-presets"

    with TestClient(application.app) as client:
        assert client.post(
            presets_url, json={"name": "本机预设", "text": "仅本机使用"}
        ).is_success
        assert client.put(
            f"{presets_url}/preset_default",
            json={"name": "默认", "text": "修改后的默认确认语"},
        ).is_success

    with TestClient(application.app) as client:
        presets = client.get(presets_url).json()
        assert any(
            preset["name"] == "本机预设" and preset["text"] == "仅本机使用"
            for preset in presets
        )
        assert client.get("/api/v1/videos/confirm-answer").json() == {
            "text": "修改后的默认确认语"
        }
