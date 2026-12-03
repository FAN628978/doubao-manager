from __future__ import annotations

import asyncio
import json
import shutil
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from playwright.async_api import async_playwright, expect


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

from doubao_manager.chrome_runtime import extension_launch_args, resolve_project_chrome  # noqa: E402


TOKENS = {"token-a-" + "a" * 36: ("job-a", "账号 A"), "token-b-" + "b" * 36: ("job-b", "账号 B")}
POSTS: list[str] = []
EMPTY_QUEUE = threading.Event()
TIMER = {"enabled": False, "interval_seconds": 60, "deadline_ms": 0, "revision": 0}
LIMIT = {"processing_limit": 2}
ZOOM = {"zoom_percent": 75}


def payload(token: str) -> dict:
    job_id, account = TOKENS[token]
    labels = ["提交素材", "确认发送", "发送确认语", "下载视频", "推送服务器"]
    keys = ["prepare", "send", "confirm", "download", "push"]
    return {
        "job_id": job_id, "next_task_job_id": "" if EMPTY_QUEUE.is_set() else "job-next",
        "next_task_timer": TIMER.copy(),
        **LIMIT,
        "account_id": account, "account_name": account,
        "project_id": f"project-{job_id[-1]}", "episode_id": "ep01", "shot_id": "shot01",
        "task_name": f"分镜 {job_id}", "status": "awaiting_manual_send", "submit_mode": "manual",
        "error_code": "", "error_message": "", "updated_at": "2026-11-02T10:00:00+08:00",
        "last_action_at": "2026-11-02T10:00:00+08:00", "last_action": "Mock 任务已同步",
        "recovery": {}, "events": [],
        "actions": [
            {
                "key": key, "label": label, "enabled": True, "reason": "",
                "confirm": "" if key in ("download", "push") else "确认测试？",
            }
            for key, label in zip(keys, labels)
        ],
        "confirmation_presets": [{"id": "preset_default", "name": "默认确认语", "text": "确认"}],
        "takeover": {"active": False, "can_takeover": True, "can_resume": False},
        "manual_controls": [
            {
                "key": "exhaust_quota", "label": "额度清理", "enabled": True,
                "reason": "", "confirm": "确认标记？",
            },
            {
                "key": "pause_account", "label": "暂停使用", "enabled": True,
                "reason": "", "confirm": "暂停当前账号接收新任务",
            },
            {
                "key": "restart_auto", "label": "换号自动执行", "enabled": True,
                "reason": "", "confirm": "确认换号自动执行？",
            },
            {
                "key": "restart_same_account", "label": "本号重新执行", "enabled": True,
                "reason": "", "confirm": "使用本账号重新提交任务",
            },
            {
                "key": "next_task", "label": "下一个任务", "enabled": not EMPTY_QUEUE.is_set(),
                "reason": "", "confirm": "确认取出下一个任务？",
            },
        ],
    }


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        parsed = urlparse(self.path)
        token = parse_qs(parsed.query).get("binding_token", [""])[0]
        if parsed.path == "/api/v1/extension/tasks/resolve" and token in TOKENS:
            body = json.dumps(payload(token), ensure_ascii=False).encode()
            self.send_response(200)
        elif parsed.path == "/api/settings/browser-zoom":
            body = json.dumps(ZOOM).encode()
            self.send_response(200)
        else:
            body = json.dumps({"detail": "not found"}).encode()
            self.send_response(404)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_PUT(self):  # noqa: N802
        assert self.path == "/api/settings/processing-limit"
        value = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["processing_limit"]
        assert type(value) is int and value >= 0
        LIMIT["processing_limit"] = value
        body = json.dumps(LIMIT).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_PATCH(self):  # noqa: N802
        assert self.path == "/api/settings/next-task-timer"
        patch = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        TIMER.update(patch)
        TIMER["deadline_ms"] = int((time.time() + TIMER["interval_seconds"]) * 1000) if TIMER["enabled"] else 0
        TIMER["revision"] += 1
        body = json.dumps(TIMER).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):  # noqa: N802
        if self.path == "/api/v1/videos/generations/__processing_limit__6/dispatch":
            LIMIT["processing_limit"] = 6
            body = json.dumps(LIMIT).encode()
        else:
            if self.path.endswith(("/dispatch-next", "/restart-auto")):
                assert self.headers.get("X-Operator-Action") == "true"
            POSTS.append(self.path)
            body = b'{"ok":true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        return


async def verify_context(
    playwright, executable: Path, profile: str, api_base: str, extension_root: Path, restarted=False,
):
    context = await playwright.chromium.launch_persistent_context(
        user_data_dir=profile,
        executable_path=str(executable),
        headless=True,
        args=[*extension_launch_args(extension_root), "--no-first-run"],
    )

    async def mock_doubao(route):
        suffix = "a" if route.request.url.endswith("/a") else "b"
        token = next(value for value in TOKENS if value.startswith(f"token-{suffix}-"))
        await route.fulfill(
            content_type="text/html",
            body=f'''<!doctype html><html><head>
                <meta name="doubao-manager-task-binding" content="{token}">
            </head><body>
                <div data-testid="chat_input" style="position:fixed; right:32px; bottom:180px">
                    <button type="submit" data-testid="chat_input_send_button" style="width:36px; height:36px">发送</button>
                </div>
            </body></html>''',
        )

    await context.route("https://www.doubao.com/chat/mock/**", mock_doubao)
    first = context.pages[0] if context.pages else await context.new_page()
    default_scale = await first.evaluate("window.devicePixelRatio")

    async def expect_zoom(page, factor):
        await page.wait_for_function(
            "ratio => Math.abs(window.devicePixelRatio - ratio) < 0.001",
            arg=default_scale * factor, timeout=8000,
        )

    zoom_factor = ZOOM["zoom_percent"] / 100
    if not restarted:
        async def mock_unbound(route):
            await route.fulfill(content_type="text/html", body="<!doctype html><title>Unbound</title>")

        for url, factor in [
            ("https://www.doubao.com/", 0.75),
            ("https://doubao.com/chat/unbound", 0.75),
            ("https://example.test/", 1),
        ]:
            await context.route(url, mock_unbound)
            await first.goto(url)
            await expect_zoom(first, factor)
            if factor == 0.75:
                await first.reload()
                await expect_zoom(first, factor)

    await first.goto("https://www.doubao.com/chat/mock/a")
    await first.locator("#doubao-manager-extension-root").wait_for(state="attached")
    for _ in range(50):
        if context.service_workers:
            break
        await first.wait_for_timeout(100)
    if not context.service_workers:
        raise RuntimeError("扩展 Service Worker 未启动")
    await context.service_workers[0].evaluate(
        "base => chrome.storage.local.set({apiBase: base})", api_base
    )
    await first.reload()
    second = await context.new_page()
    await second.goto("https://www.doubao.com/chat/mock/b")
    await expect_zoom(first, zoom_factor)
    await expect_zoom(second, zoom_factor)

    async def panel_text(page):
        await page.wait_for_function(
            "document.querySelector('#doubao-manager-extension-root')?.shadowRoot?.textContent.includes('推送服务器')"
        )
        return await page.locator("#doubao-manager-extension-root").evaluate(
            "host => host.shadowRoot.textContent"
        )

    first_text, second_text = await panel_text(first), await panel_text(second)
    assert "账号 A" in first_text and "job-a" in first_text and "账号 B" not in first_text
    assert "账号 B" in second_text and "job-b" in second_text and "账号 A" not in second_text
    for label in [
        "提交素材", "确认发送", "发送确认语", "下载视频", "推送服务器",
        "额度清理", "暂停使用", "换号自动执行", "本号重新执行", "下一个任务",
    ]:
        assert label in first_text
    if not restarted:
        await first.bring_to_front()
        original_viewport = first.viewport_size
        send = first.get_by_test_id("chat_input_send_button")
        card = first.locator(".db-panel-card")
        await first.set_viewport_size({"width": 1000, "height": 560})
        await send.click(trial=True, timeout=5000)
        card_box, send_box = await card.bounding_box(), await send.bounding_box()
        assert card_box["y"] + card_box["height"] <= send_box["y"]
        composer = first.get_by_test_id("chat_input")
        await composer.evaluate("el => Object.assign(el.style, {top: '150px', bottom: 'auto'})")
        await send.click(trial=True, timeout=5000)
        card_box, send_box = await card.bounding_box(), await send.bounding_box()
        assert card_box["y"] >= send_box["y"] + send_box["height"]
        await composer.evaluate("el => Object.assign(el.style, {top: '', bottom: '180px'})")
        await first.set_viewport_size(original_viewport)
        limit = first.get_by_role("spinbutton", name="全局并发数")
        other_limit = second.get_by_role("spinbutton", name="全局并发数")
        save = first.get_by_role("button", name="保存", exact=True)
        await expect(limit).to_have_value("2")
        await limit.fill("-1")
        await save.click()
        assert not await limit.evaluate("input => input.validity.valid")
        assert LIMIT["processing_limit"] == 2
        await limit.fill("4")
        LIMIT["processing_limit"] = 3
        await expect(other_limit).to_have_value("3", timeout=10000)
        await expect(limit).to_have_value("4")
        await save.click()
        await expect(other_limit).to_have_value("4", timeout=10000)
        await limit.fill("0")
        await limit.press("Enter")
        await expect(other_limit).to_have_value("0", timeout=10000)
        expected_posts = [
            "/api/v1/videos/generations/job-a/prepare-manual",
            "/api/v1/videos/generations/job-a/send?confirm_send=true",
            "/api/v1/videos/generations/job-a/send-confirmation?confirm_send=true",
            "/api/v1/videos/generations/job-a/recall?force_redownload=true",
            "/api/v1/videos/generations/job-a/push-result",
            "/api/v1/videos/generations/__exhaust_quota__job-a/dispatch",
            "/api/v1/videos/generations/__pause_account__job-a/dispatch",
            "/api/v1/videos/generations/job-a/restart-auto",
            "/api/v1/videos/generations/job-a/restart-auto?keep_account=true",
            "/api/v1/videos/generations/job-a/dispatch-next",
        ]
        for index, action in enumerate(
            ["prepare", "send", "confirm", "download", "push", "exhaust_quota", "pause_account", "restart_auto",
             "restart_same_account", "next_task"],
            start=1,
        ):
            if action == "exhaust_quota":
                await first.get_by_role("button", name="额度清理", exact=True).click()
            elif action == "pause_account":
                menu = first.locator(".db-quota-menu")
                toggle = menu.locator("summary")
                pause = menu.get_by_role("button", name="暂停使用", exact=True)
                await expect(pause).to_be_hidden()
                await toggle.click()
                await expect(menu.locator("button")).to_have_text(["暂停使用"])
                await pause.press("Escape")
                await expect(pause).to_be_hidden()
                await toggle.click()
                await pause.click()
                await expect(pause).to_be_hidden()
            else:
                await first.locator(
                    "#doubao-manager-extension-root"
                ).locator(f'[data-task-action="{action}"]').click()
            for _ in range(50):
                if len(POSTS) >= index:
                    break
                await first.wait_for_timeout(100)
        assert POSTS == expected_posts, POSTS
        timer = first.get_by_role("switch", name="定时")
        seconds = first.get_by_role("spinbutton", name="倒计时秒数")
        assert not await timer.is_checked()
        await seconds.fill("0")
        await timer.click()
        assert not await timer.is_checked()
        await seconds.fill("2")
        await timer.check()
        await first.wait_for_function(
            """document.querySelector('#doubao-manager-extension-root').shadowRoot
            .querySelector('.db-next-timer [type=number]').value === '1'""",
            polling=50,
        )
        await second.locator('[role="switch"]:checked').wait_for()
        assert TIMER["enabled"] and TIMER["interval_seconds"] == 2
        await first.reload()
        await first.locator('[role="switch"]:checked').wait_for()
        EMPTY_QUEUE.set()
        await second.bring_to_front()
        await second.locator('[data-task-action="next_task"]:disabled').wait_for()
        await second.get_by_role("switch", name="全局定时").uncheck()
        await first.locator('[role="switch"]:not(:checked)').wait_for()
        assert not TIMER["enabled"] and await seconds.input_value() == "2"
        EMPTY_QUEUE.clear()
        assert POSTS == expected_posts, "标签页只显示全局倒计时；派发由服务端负责"
        assert await first.locator(
            "#doubao-manager-extension-root"
        ).locator('[data-role="confirm"]').count() == 0
        ZOOM["zoom_percent"] = 90
        await first.reload()
        await expect_zoom(first, 0.9)
        await expect_zoom(second, 0.9)
        unbound = await context.new_page()
        await unbound.goto("https://doubao.com/chat/unbound")
        await expect_zoom(unbound, 0.9)
        await unbound.close()
    if restarted:
        assert "job-a" in first_text
        assert context.service_workers[0].url.endswith("/cached-worker.js")
        await first.get_by_role("button", name="任务", exact=True).click()
        limit = first.get_by_role("spinbutton", name="全局并发数")
        await expect(limit).to_have_value("0")
        await limit.fill("6")
        await first.get_by_role("button", name="保存", exact=True).click()
        await expect(first.locator('[data-role="feedback"]')).to_have_text("全局并发数已保存")
        assert LIMIT["processing_limit"] == 6
    await first.locator("#doubao-manager-extension-root").evaluate(
        "host => host.shadowRoot.querySelector('[data-action=close]').click()"
    )
    assert not first.is_closed() and not second.is_closed()
    await context.close()


async def verify_saved_zoom(playwright, executable: Path, profile: str) -> None:
    context = await playwright.chromium.launch_persistent_context(
        profile, executable_path=str(executable), headless=True, args=["--disable-extensions"],
    )
    try:
        page = context.pages[0] if context.pages else await context.new_page()
        await page.goto("about:blank")
        default_scale = await page.evaluate("window.devicePixelRatio")

        async def mock_page(route):
            await route.fulfill(content_type="text/html", body="<!doctype html><title>Saved zoom</title>")

        for url, factor in [
            ("https://www.doubao.com/chat/new-window", 0.9),
            ("https://doubao.com/chat/new-window", 0.9),
            ("https://example.test/", 1),
        ]:
            await page.route(url, mock_page)
            await page.goto(url)
            scale = await page.evaluate("window.devicePixelRatio")
            assert abs(scale - default_scale * factor) < 0.001, f"{url}: unexpected zoom {scale / default_scale}"
        assert not context.service_workers
    finally:
        await context.close()


async def check() -> None:
    executable = resolve_project_chrome(PROJECT_ROOT)
    if executable is None:
        raise RuntimeError("尚未安装项目专用 Chrome")
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        api_base = f"http://127.0.0.1:{server.server_port}"
        with tempfile.TemporaryDirectory(prefix="doubao-extension-panel-") as temp:
            root = Path(temp)
            profile = str(root / "profile")
            source = PROJECT_ROOT / "browser" / "extension"
            extension = shutil.copytree(source, root / "browser" / "extension")
            manifest = json.loads((extension / "manifest.json").read_text(encoding="utf-8"))
            manifest["version"] = "1.0.5"
            manifest["background"]["service_worker"] = "background.js"
            (extension / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            legacy_worker = extension / "background.js"
            legacy_worker.write_text(
                'chrome.runtime.onMessage.addListener((msg, sender, reply) => {'
                'reply({ok:false,error:"unsupported action"});});', encoding="utf-8",
            )
            async with async_playwright() as playwright:
                old = await playwright.chromium.launch_persistent_context(
                    profile, executable_path=str(executable), headless=True,
                    args=extension_launch_args(root),
                )
                try:
                    worker = old.service_workers[0] if old.service_workers else await old.wait_for_event("serviceworker")
                    assert worker.url.endswith("/background.js")
                    assert await worker.evaluate("chrome.runtime.getManifest().version") == "1.0.5"
                    await worker.evaluate("base => chrome.storage.local.set({apiBase: base})", api_base)
                finally:
                    await old.close()
                legacy_worker.unlink()
                shutil.copy2(source / "manifest.json", extension / "manifest.json")
                await verify_context(playwright, executable, profile, api_base, root)
                await verify_saved_zoom(playwright, executable, profile)
                # Pair the current panel with a worker lacking processingLimit.update.
                cached_manifest = json.loads((source / "manifest.json").read_text(encoding="utf-8"))
                cached_manifest["background"]["service_worker"] = "cached-worker.js"
                (extension / "manifest.json").write_text(json.dumps(cached_manifest), encoding="utf-8")
                worker_js = (source / "task-worker.js").read_text(encoding="utf-8")
                (extension / "cached-worker.js").write_text(
                    worker_js.replace('"processingLimit.update"', '"unused-in-cached-worker"'), encoding="utf-8"
                )
                await verify_context(playwright, executable, profile, api_base, root, restarted=True)
        assert POSTS == [
            "/api/v1/videos/generations/job-a/prepare-manual",
            "/api/v1/videos/generations/job-a/send?confirm_send=true",
            "/api/v1/videos/generations/job-a/send-confirmation?confirm_send=true",
            "/api/v1/videos/generations/job-a/recall?force_redownload=true",
            "/api/v1/videos/generations/job-a/push-result",
            "/api/v1/videos/generations/__exhaust_quota__job-a/dispatch",
            "/api/v1/videos/generations/__pause_account__job-a/dispatch",
            "/api/v1/videos/generations/job-a/restart-auto",
            "/api/v1/videos/generations/job-a/restart-auto?keep_account=true",
            "/api/v1/videos/generations/job-a/dispatch-next",
        ], "关闭扩展面板不应额外调用任务或浏览器关闭接口"
    finally:
        server.shutdown()
        server.server_close()
    print("[OK] 全局并发数与倒计时跨任务同步、刷新恢复及原有面板验收通过")


if __name__ == "__main__":
    asyncio.run(check())
