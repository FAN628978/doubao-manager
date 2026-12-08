import sys
from pathlib import Path

import pytest


SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))


@pytest.fixture(autouse=True)
def isolate_manager_hub(tmp_path, monkeypatch):
    from doubao_manager.hub_control import HubControl

    root = tmp_path / "hub-agent"
    monkeypatch.setenv("DOUBAO_HUB_AGENT_DIR", str(root))
    monkeypatch.setattr(HubControl, "start", lambda self: None)
    application = sys.modules.get("app")
    if application is not None:
        monkeypatch.setattr(application.hub_control, "root", root)
        monkeypatch.setattr(application.hub_control, "path", root / "agent.json")
