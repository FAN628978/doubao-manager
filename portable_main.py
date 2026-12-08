from __future__ import annotations

import multiprocessing
import os
import sys
import threading
import webbrowser
from pathlib import Path

import uvicorn

SOURCE_DIR = Path(__file__).resolve().parent / "src"
if str(SOURCE_DIR) not in sys.path:
    sys.path.insert(0, str(SOURCE_DIR))

if __name__ == "__main__" and "--hub-agent" in sys.argv:
    import asyncio
    from doubao_manager.hub_agent import main as hub_agent_main

    sys.argv.remove("--hub-agent")
    asyncio.run(hub_agent_main())
    sys.exit(0)

from app import app


HOST = os.getenv("DOUBAO_HOST", "127.0.0.1")
PORT = int(os.getenv("DOUBAO_PORT", "8765"))


def open_manager() -> None:
    from doubao_manager.hub_agent import manager_url
    webbrowser.open(manager_url())


if __name__ == "__main__":
    multiprocessing.freeze_support()
    threading.Timer(1.5, open_manager).start()
    uvicorn.run(app, host=HOST, port=PORT)
