import asyncio
import hashlib
import io
import json
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from doubao_manager.chrome_runtime import (
    ChromeInstallError,
    chrome_platform,
    install_project_chrome,
    resolve_project_chrome,
    set_doubao_zoom_preferences,
)


class Response:
    def __init__(self, body: bytes):
        self.body = io.BytesIO(body)
        self.headers = {"Content-Length": str(len(body))}

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, size=-1):
        return self.body.read(size)


def chrome_archive() -> bytes:
    output = io.BytesIO()
    executable = "chrome.exe" if sys.platform == "win32" else "chrome"
    with zipfile.ZipFile(output, "w") as package:
        package.writestr(f"chrome-test/{executable}", b"mock chrome" * 100_000)
    return output.getvalue()


def test_platform_detection():
    assert chrome_platform("Windows", "AMD64") == "win64"
    assert chrome_platform("Windows", "x86") == "win32"
    assert chrome_platform("Darwin", "arm64") == "mac-arm64"
    assert chrome_platform("Linux", "x86_64") == "linux64"
    with pytest.raises(ChromeInstallError):
        chrome_platform("Linux", "arm64")


def test_account_navigation_error_retains_connected_window(monkeypatch):
    import app as application

    page = SimpleNamespace(
        url="about:blank", bring_to_front=AsyncMock(),
        goto=AsyncMock(side_effect=TimeoutError("navigation timed out")),
    )
    context = SimpleNamespace(browser=None, pages=[page], close=AsyncMock())
    monkeypatch.setattr(application, "playwright_runtime", object())
    monkeypatch.setattr(application, "open_contexts", {"account_1": context})
    monkeypatch.setattr(application, "context_locks", {})

    with pytest.raises(TimeoutError, match="navigation timed out"):
        asyncio.run(application.open_account_browser("account_1"))

    context.close.assert_not_awaited()
    assert application.open_contexts["account_1"] is context


def test_browser_window_count_tracks_cancellation_and_close_failure(tmp_path, monkeypatch):
    import app as application

    async def run():
        started = asyncio.Event()
        finish = asyncio.Event()
        context = SimpleNamespace(on=lambda *_: None, close=AsyncMock(side_effect=RuntimeError("busy")))

        async def launch(**_):
            started.set()
            await finish.wait()
            return context

        monkeypatch.setattr(application, "playwright_runtime", SimpleNamespace(
            chromium=SimpleNamespace(launch_persistent_context=launch)))
        monkeypatch.setattr(application, "open_contexts", {})
        monkeypatch.setattr(application, "context_locks", {})
        monkeypatch.setattr(application, "get_account", lambda _: {"profile_dir": "profile"})
        monkeypatch.setattr(application, "account_sequence", lambda _: 1)
        monkeypatch.setattr(application, "portable_path", lambda _: tmp_path / "profile")
        monkeypatch.setattr(application, "DOWNLOADS_DIR", tmp_path)
        monkeypatch.setattr(application, "read_browser_zoom_percent", lambda _: 100)
        monkeypatch.setattr(application, "resolve_project_chrome", lambda _: None)
        task = asyncio.create_task(application.open_account_browser("account_1"))
        await started.wait()
        task.cancel()
        await asyncio.sleep(0)
        assert application.browser_window_accounts() == {"account_1"}
        finish.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        with pytest.raises(RuntimeError, match="busy"):
            await application.close_account_browser_context("account_1")
        assert application.browser_window_accounts() == {"account_1"}

        close_started = asyncio.Event()
        finish_close = asyncio.Event()

        async def slow_close():
            # The context's close callback can run before close() finishes.
            application.open_contexts.pop("account_1")
            close_started.set()
            await finish_close.wait()

        context.close = slow_close
        closing = asyncio.create_task(application.close_account_browser_context("account_1"))
        await close_started.wait()
        assert application.browser_window_accounts() == {"account_1"}
        finish_close.set()
        await closing
        assert not application.browser_window_accounts()

    asyncio.run(asyncio.wait_for(run(), timeout=5))


def test_startup_zoom_updates_only_doubao_in_the_last_used_profile(tmp_path):
    (tmp_path / "Local State").write_text('{"profile":{"last_used":"Profile 1"}}', encoding="utf-8")
    profile = tmp_path / "Profile 1"
    profile.mkdir()
    path = profile / "Preferences"
    old = {
        "profile": {"name": "Existing"},
        "partition": {"per_host_zoom_levels": {"x": {"example.test": {"zoom_level": 1}}}},
    }
    path.write_text(json.dumps(old), encoding="utf-8")

    set_doubao_zoom_preferences(tmp_path, 90)

    updated = json.loads(path.read_text(encoding="utf-8"))
    assert updated["profile"] == old["profile"]
    levels = updated["partition"]["per_host_zoom_levels"]["x"]
    assert levels["example.test"] == {"zoom_level": 1}
    for host in ("doubao.com", "www.doubao.com"):
        assert 1.2 ** levels[host]["zoom_level"] == pytest.approx(0.9)
    assert not (tmp_path / "Default").exists()


@pytest.mark.parametrize("known_size", [True, False])
def test_install_and_reuse_project_chrome(tmp_path, monkeypatch, known_size):
    target = chrome_platform()
    metadata_url = "https://metadata.test/stable.json"
    download_url = "https://downloads.test/chrome.zip"
    metadata = json.dumps({
        "channels": {"Stable": {"version": "123.0.1.2", "downloads": {
            "chrome": [{"platform": target, "url": download_url}]
        }}}
    }).encode()
    archive = chrome_archive()
    calls = []
    progress = []
    ticks = iter(range(100))
    monkeypatch.setattr("doubao_manager.chrome_runtime.time", SimpleNamespace(monotonic=ticks.__next__))

    def opener(request, timeout):
        calls.append((request.full_url, timeout))
        response = Response(metadata if request.full_url == metadata_url else archive)
        if not known_size:
            response.headers.clear()
        return response

    installed = install_project_chrome(
        tmp_path,
        metadata_url=metadata_url,
        opener=opener,
        version_probe=lambda _path: "123.0.1.2",
        progress=progress.append,
    )
    if known_size:
        assert any("23%" in message and "0.3 MB / 1.1 MB" in message for message in progress)
        assert "100%" in progress[-2]
    else:
        assert "Chrome 已下载 0.3 MB" in progress
        assert progress[-2] == "Chrome 已下载 1.1 MB"
    assert "解压" in progress[-1]
    assert installed.installed is True
    assert installed.executable.is_file()
    assert resolve_project_chrome(tmp_path) == installed.executable
    manifest = json.loads((tmp_path / "browser/chrome/install.json").read_text(encoding="utf-8"))
    assert manifest["version"] == "123.0.1.2"
    assert len(manifest["sha256"]) == 64

    reused = install_project_chrome(
        tmp_path,
        metadata_url=metadata_url,
        opener=opener,
        version_probe=lambda _path: "123.0.1.2",
    )
    assert reused.installed is False
    assert [url for url, _timeout in calls].count(download_url) == 1


def test_legacy_browser_remains_first_choice(tmp_path):
    legacy = tmp_path / "browser/chrome.exe"
    legacy.parent.mkdir(parents=True)
    legacy.write_bytes(b"legacy")
    managed = tmp_path / "browser/chrome/123/chrome-win64/chrome.exe"
    managed.parent.mkdir(parents=True)
    managed.write_bytes(b"managed")
    assert resolve_project_chrome(tmp_path) == legacy


@pytest.mark.parametrize("mirror_result", ["ok", "missing", "truncated", "invalid_zip", "wrong_version"])
def test_mirror_preferred_with_same_version_fallback(tmp_path, mirror_result):
    target = chrome_platform()
    path = f"123.0.1.2/{target}/chrome-{target}.zip"
    official = "https://storage.googleapis.com/chrome-for-testing-public/" + path
    mirror = "https://cdn.npmmirror.com/binaries/chrome-for-testing/" + path
    metadata_url = "https://metadata.test/stable.json"
    metadata = {"channels": {"Stable": {"version": "123.0.1.2", "downloads": {
        "chrome": [{"platform": target, "url": official}],
    }}}}
    archive = chrome_archive()
    calls = []
    messages = []

    def opener(request, timeout):
        url = request.full_url
        calls.append(url)
        if url == metadata_url:
            return Response(json.dumps(metadata).encode())
        assert url in (mirror, official)
        if url == mirror:
            if mirror_result == "missing":
                raise OSError("404 Not Found")
            if mirror_result == "invalid_zip":
                return Response(b"not a zip")
            if mirror_result == "truncated":
                response = Response(archive[:100])
                response.headers["Content-Length"] = str(len(archive))
                return response
        return Response(archive)

    def version_probe(_path):
        return "122" if calls[-1] == mirror and mirror_result == "wrong_version" else "123.0.1.2"

    installed = install_project_chrome(
        tmp_path, metadata_url=metadata_url, opener=opener,
        version_probe=version_probe, progress=messages.append,
    )
    fallback = mirror_result != "ok"
    assert calls == ([metadata_url, mirror, official] if fallback else [metadata_url, mirror])
    assert any("切换" in msg for msg in messages) == fallback
    manifest = json.loads((tmp_path / "browser/chrome/install.json").read_text(encoding="utf-8"))
    assert manifest["source_url"] == installed.source_url == calls[-1]
    assert installed.sha256 == hashlib.sha256(archive).hexdigest()
    assert resolve_project_chrome(tmp_path) == installed.executable


def test_rejects_corrupt_archive(tmp_path):
    target = chrome_platform()
    metadata_url = "https://metadata.test/stable.json"
    download_url = "https://downloads.test/chrome.zip"
    metadata = json.dumps({
        "channels": {"Stable": {"version": "123", "downloads": {
            "chrome": [{"platform": target, "url": download_url}]
        }}}
    }).encode()

    def opener(request, timeout):
        return Response(metadata if request.full_url == metadata_url else b"not a zip")

    with pytest.raises(ChromeInstallError, match="无法解压"):
        install_project_chrome(tmp_path, metadata_url=metadata_url, opener=opener)
