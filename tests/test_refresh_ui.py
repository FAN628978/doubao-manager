"""分镜任务前端的刷新机制回归。

覆盖曾出现的问题：
1. 行签名漏字段，数据变了界面不更新；
2. 原地更新对行序敏感，任务增删后整表重绘；
3. 列表变空时残留旧行；
4. 搜索框聚焦后自动刷新被永久冻结；
5. 静默刷新失败时不提示。

真实 Chromium + 真实 app.js / index.html，后端接口用路由拦截提供数据。
"""
import asyncio
import json
import os
import sys
from pathlib import Path

import pytest
from playwright.async_api import async_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

STATIC = Path(__file__).resolve().parents[1] / "src" / "static"
APP_JS = (STATIC / "app.js").read_text(encoding="utf-8")
INDEX_HTML = (STATIC / "index.html").read_text(encoding="utf-8")
STYLES = (STATIC / "styles.css").read_text(encoding="utf-8")


async def launch_chromium(pw):
    exe = os.getenv("DOUBAO_TEST_CHROMIUM_EXE")
    if not exe and Path("/usr/bin/chromium").is_file():
        exe = "/usr/bin/chromium"
    options = dict(headless=True, args=["--no-sandbox"])
    if exe:
        options["executable_path"] = exe
    else:
        options["channel"] = "chrome"
    return await pw.chromium.launch(**options)


def _job(job_id, status="downloaded", **overrides):
    job = {
        "id": job_id,
        "project_id": "项目",
        "episode_id": "EP01",
        "shot_id": job_id,
        "prompt": "提示词",
        "account_id": "account_1",
        "status": status,
        "video_path": None,
        "error_message": "",
        "created_at": "2026-01-01T00:00:00+00:00",
        "updated_at": "2026-01-01T00:00:00+00:00",
        "task_name": "",
        "is_web_generation": True,
        "submit_mode": "manual",
        "web_page_url": "",
        "has_task_page": False,
        "duration": 4,
        "mode": "text2video",
        "ratio": "16:9",
        "model": "",
        "error_code": "",
        "recall_state": "",
        "can_push_result": False,
        "result_pushed_at": "",
        "result_push_error": "",
        "archived_at": "",
        "archived": False,
        "operator_takeover": False,
        "manual_confirm_sent": False,
    }
    job.update(overrides)
    return job


class Server:
    """极简路由拦截：用可变数据回答 /api/*。"""

    def __init__(self):
        self.jobs = []
        self.fail = False
        self.feedback_delay = 0
        self.feedback_error = False
        self.feedback_requests = 0
        self.auto_dispatch_enabled = True
        self.auto_dispatch_updates = []
        self.auto_dispatch_interval_seconds = 5
        self.auto_dispatch_interval_updates = []
        self.scheduled_dispatch_enabled = False
        self.scheduled_dispatch_time = "02:00"
        self.scheduled_dispatch_updates = []
        self.accepting_tasks = True
        self.task_acceptance_updates = []
        self.submit_mode = "auto"
        self.submit_mode_updates = []
        self.video_submit_entry = "home"
        self.video_submit_entry_updates = []
        self.video_model = "Seedance 2.0 Fast"
        self.video_model_updates = []
        self.browser_zoom_percent = 75
        self.browser_zoom_updates = []
        self.ignore_quota_check = False
        self.ignore_quota_updates = []
        self.auto_switch_on_exception = False
        self.auto_switch_on_exception_updates = []
        self.job_account_updates = []
        self.accounts = [{
            "id": "account_1", "name": "账号一", "note": "",
            "priority": 0, "paused": False,
            "archived": False, "sequence": 1, "browser_open": False,
            "quota": {
                "remaining_seconds": 30, "consumed_seconds": 0,
                "reserved_seconds": 0, "daily_limit_seconds": 30,
            },
        }]

    async def handle(self, route):
        url = route.request.url
        if self.fail:
            await route.fulfill(status=500, body='{"detail":"本地服务不可用"}',
                                content_type="application/json")
            return
        if url.endswith("/api/test/feedback"):
            self.feedback_requests += 1
            if self.feedback_delay:
                await asyncio.sleep(self.feedback_delay)
            if self.feedback_error:
                await route.fulfill(
                    status=500,
                    content_type="application/json",
                    body='{"detail":"反馈测试失败"}',
                )
            else:
                await route.fulfill(status=200, content_type="application/json",
                                    body='{"ok":true}')
            return
        if url.endswith("/api/test/feedback-chain"):
            if self.feedback_delay:
                await asyncio.sleep(self.feedback_delay)
            await route.fulfill(status=200, content_type="application/json",
                                body='{"ok":true}')
            return
        if url.endswith("/api/jobs"):
            await route.fulfill(status=200, content_type="application/json",
                                body=_json(self.jobs))
        elif url.endswith("/api/accounts"):
            await route.fulfill(status=200, content_type="application/json",
                                body=_json(self.accounts))
        elif url.endswith("/api/stats"):
            await route.fulfill(status=200, content_type="application/json",
                                body=_json({"accounts_total": 1, "pending": 0,
                                            "processing": 0, "attention": 0,
                                            "finished": sum(1 for j in self.jobs
                                                            if j["status"] == "downloaded" and not j["archived"]),
                                            "archived": sum(1 for j in self.jobs if j["archived"]),
                                            "stopped": 0, "queued": 0}))
        elif url.endswith("/api/settings/video-submit-mode"):
            if route.request.method == "PUT":
                body = json.loads(route.request.post_data or "{}")
                self.submit_mode = body.get("submit_mode") or "manual"
                self.submit_mode_updates.append(self.submit_mode)
            await route.fulfill(status=200, content_type="application/json",
                                body=_json({"submit_mode": self.submit_mode}))
        elif url.endswith("/api/settings/video-submit-entry"):
            if route.request.method == "PUT":
                body = json.loads(route.request.post_data)
                self.video_submit_entry = body["submit_entry"]
                self.video_submit_entry_updates.append(self.video_submit_entry)
            await route.fulfill(status=200, content_type="application/json",
                                body=_json({"submit_entry": self.video_submit_entry}))
        elif url.endswith("/api/settings/next-task-timer"):
            if route.request.method == "PATCH":
                patch = json.loads(route.request.post_data)
                if "enabled" in patch:
                    self.auto_dispatch_enabled = patch["enabled"]
                    self.auto_dispatch_updates.append(self.auto_dispatch_enabled)
                if "interval_seconds" in patch:
                    self.auto_dispatch_interval_seconds = patch["interval_seconds"]
                    self.auto_dispatch_interval_updates.append(self.auto_dispatch_interval_seconds)
            await route.fulfill(status=200, content_type="application/json", body=_json({
                "enabled": self.auto_dispatch_enabled,
                "interval_seconds": self.auto_dispatch_interval_seconds,
            }))
        elif url.endswith("/api/settings/scheduled-dispatch"):
            if route.request.method == "PUT":
                body = json.loads(route.request.post_data or "{}")
                self.scheduled_dispatch_enabled = bool(
                    body.get("scheduled_dispatch_enabled")
                )
                self.scheduled_dispatch_time = (
                    body.get("scheduled_dispatch_time") or "02:00"
                )
                self.scheduled_dispatch_updates.append((
                    self.scheduled_dispatch_enabled,
                    self.scheduled_dispatch_time,
                ))
            await route.fulfill(
                status=200,
                content_type="application/json",
                body=_json({
                    "scheduled_dispatch_enabled":
                        self.scheduled_dispatch_enabled,
                    "scheduled_dispatch_time": self.scheduled_dispatch_time,
                    "scheduled_dispatch_last_date": "",
                }),
            )
        elif url.endswith("/api/settings/task-acceptance"):
            if route.request.method == "PUT":
                body = json.loads(route.request.post_data or "{}")
                self.accepting_tasks = bool(body.get("accepting_tasks"))
                self.task_acceptance_updates.append(self.accepting_tasks)
            await route.fulfill(
                status=200,
                content_type="application/json",
                body=_json({"accepting_tasks": self.accepting_tasks}),
            )
        elif url.endswith("/api/settings/video-models"):
            if route.request.method == "PUT":
                body = json.loads(route.request.post_data or "{}")
                self.video_model = body.get("model")
                self.video_model_updates.append(self.video_model)
            await route.fulfill(
                status=200,
                content_type="application/json",
                body=_json({
                    "model": self.video_model,
                    "available_models": [
                        "Seedance 2.0 Fast",
                    ],
                }),
            )
        elif url.endswith("/api/settings/browser-zoom"):
            if route.request.method == "PUT":
                body = json.loads(route.request.post_data or "{}")
                self.browser_zoom_percent = body["zoom_percent"]
                self.browser_zoom_updates.append(self.browser_zoom_percent)
            await route.fulfill(status=200, content_type="application/json",
                                body=_json({"zoom_percent": self.browser_zoom_percent}))
        elif url.endswith("/api/settings/processing-limit"):
            await route.fulfill(status=200, content_type="application/json",
                                body=_json({"processing_limit": 3}))
        elif url.endswith("/api/settings/ignore-quota-check"):
            if route.request.method == "PUT":
                body = json.loads(route.request.post_data or "{}")
                self.ignore_quota_check = bool(body.get("ignore_quota_check"))
                self.ignore_quota_updates.append(self.ignore_quota_check)
            await route.fulfill(
                status=200,
                content_type="application/json",
                body=_json({"ignore_quota_check": self.ignore_quota_check}),
            )
        elif url.endswith("/api/settings/auto-switch-on-exception"):
            if route.request.method == "PUT":
                body = json.loads(route.request.post_data or "{}")
                self.auto_switch_on_exception = bool(
                    body.get("auto_switch_on_exception")
                )
                self.auto_switch_on_exception_updates.append(
                    self.auto_switch_on_exception
                )
            await route.fulfill(
                status=200,
                content_type="application/json",
                body=_json({
                    "auto_switch_on_exception": self.auto_switch_on_exception,
                }),
            )
        elif "/api/jobs/" in url and url.endswith("/account"):
            job_id = url.split("/api/jobs/", 1)[1].rsplit("/account", 1)[0]
            body = json.loads(route.request.post_data or "{}")
            account_id = body.get("account_id") or None
            self.job_account_updates.append((job_id, account_id))
            job = next(item for item in self.jobs if item["id"] == job_id)
            job["account_id"] = account_id
            await route.fulfill(
                status=200,
                content_type="application/json",
                body=_json(job),
            )
        else:
            await route.fulfill(status=200, content_type="application/json", body="{}")


def _json(value):
    import json
    return json.dumps(value, ensure_ascii=False)


async def _open_page(browser, server):
    page = await browser.new_page()
    await page.route("**/api/**", server.handle)

    async def serve_index(route, request):
        await route.fulfill(status=200, content_type="text/html; charset=utf-8",
                            body=INDEX_HTML)

    async def serve_app(route, request):
        await route.fulfill(status=200, content_type="application/javascript; charset=utf-8",
                            body=APP_JS)

    async def serve_css(route, request):
        await route.fulfill(status=200, content_type="text/css; charset=utf-8", body=STYLES)

    await page.route("http://local.test/", serve_index)
    await page.route("http://local.test/index.html", serve_index)
    await page.route("http://local.test/static/app.js", serve_app)
    await page.route("http://local.test/static/styles.css", serve_css)
    await page.goto("http://local.test/", wait_until="domcontentloaded")
    await page.wait_for_function("() => window.switchView && document.getElementById('jobsTable')")
    return page


async def _show_finished(page):
    await page.evaluate("() => setJobSection('finished')")
    await page.wait_for_timeout(120)


def test_removed_claude_recovery_does_not_block_manual_actions_or_settings():
    async def run():
        server = Server()
        server.jobs = [_job(
            "job_review", status="needs_review", has_task_page=True,
            web_page_url="https://www.doubao.com/chat/review",
            recovery={"active": True, "state": "acting", "detail": "Claude 处理中"},
        )]
        requests = []
        original_handle = server.handle

        async def handle(route):
            requests.append(route.request.url)
            await original_handle(route)

        server.handle = handle
        async with async_playwright() as pw:
            browser = await launch_chromium(pw)
            try:
                page = await _open_page(browser, server)
                await page.evaluate("() => {switchView('jobs');setJobSection('processing')}")
                row = page.locator("#jobsTable tr[data-job-id='job_review']")
                assert "Claude" not in await row.inner_text()
                assert "需要人工打开任务页面检查" in await row.inner_text()
                assert await row.get_by_role("button", name="1 提交素材", exact=True).is_enabled()
                assert await row.get_by_role("button", name="4 下载视频", exact=True).is_enabled()
                await page.evaluate("() => openSubmitModeSettings()")
                assert await page.locator("#claudeRecoverySettingToggle").count() == 0
                await page.evaluate("() => $('submitModeForm').requestSubmit()")
                await page.wait_for_function(
                    "() => !document.getElementById('submitModeModal').classList.contains('show')"
                )
                assert server.submit_mode_updates == ["auto"]
                assert not any("claude-recovery" in url for url in requests)
            finally:
                await browser.close()

    asyncio.run(run())


def test_silent_refresh_updates_changed_row_content():
    """数据变化后静默刷新必须更新到界面（行签名不能漏字段）。"""

    async def run():
        server = Server()
        server.jobs = [_job("job_a", status="downloaded")]
        async with async_playwright() as pw:
            browser = await launch_chromium(pw)
            try:
                page = await _open_page(browser, server)
                await page.evaluate("() => switchView('jobs')")
                await _show_finished(page)
                before = await page.inner_text("#jobsTable")
                assert "✔ 归档" in before, before

                # 后端把该任务标记为已归档：行的归档按钮应消失。
                server.jobs = [_job("job_a", status="downloaded",
                                    archived=True,
                                    archived_at="2026-02-02T00:00:00+00:00")]
                await page.evaluate("() => refreshAll({silent:true})")
                await page.wait_for_timeout(250)
                after = await page.inner_text("#jobsTable")
                # 归档后该任务离开“处理完”，当前分区应变成空状态。
                assert "✔ 归档" not in after, after
                assert await page.locator("#jobsTable tr[data-job-id]").count() == 0

                # 切到“已归档”能看到它。
                await page.evaluate("() => setJobSection('archived')")
                await page.wait_for_timeout(200)
                archived_text = await page.inner_text("#jobsTable")
                assert "job_a" in archived_text, archived_text
            finally:
                await browser.close()

    asyncio.run(run())


def test_undispatch_single_and_bulk_return_jobs_to_pending():
    async def run():
        server = Server()
        server.jobs = [
            _job("job_waiting", status="queued", dispatched_at="2026-11-22T00:00:00Z"),
            _job("job_pending", status="queued", dispatched_at=""),
            _job("job_running", status="opening", dispatched_at="2026-11-22T00:00:00Z"),
        ]
        requests = []
        original_handle = server.handle

        async def handle(route):
            if route.request.url.endswith("/undispatch"):
                assert route.request.method == "POST"
                requests.append(route.request.url)
                server.jobs[0]["dispatched_at"] = ""
                await route.fulfill(status=200, content_type="application/json", body="{}")
            else:
                await original_handle(route)

        server.handle = handle
        async with async_playwright() as pw:
            browser = await launch_chromium(pw)
            try:
                page = await _open_page(browser, server)
                await page.evaluate("() => {switchView('jobs');setJobSection('queue')}")
                row = page.locator("#jobsTable tr[data-job-id='job_waiting']")
                assert await row.get_by_role("button", name="取消放行", exact=True).is_enabled()
                assert await page.locator("#jobsTable tr[data-job-id='job_pending']").get_by_role(
                    "button", name="取消放行", exact=True
                ).count() == 0
                await row.get_by_role("button", name="取消放行", exact=True).click()
                await page.wait_for_function("() => !state.jobs[0].dispatched_at")
                assert await row.get_by_role("button", name="取消放行", exact=True).count() == 0
                assert await row.get_by_role("button", name="▶ 进入调度 · 人工发送", exact=True).is_enabled()
                server.jobs[0]["dispatched_at"] = "2026-11-22T00:00:00Z"
                await page.evaluate("() => refreshAll()")
                await page.evaluate("() => {state.selectedJobIds=new Set(state.jobs.map(j=>j.id));syncJobBulkControls()}")
                bulk = page.locator('[data-bulk-action="undispatch"]')
                assert await bulk.locator(".bulk-n").inner_text() == "1"
                await bulk.click()
                await page.wait_for_function("() => !state.bulkJobAction && !state.jobs[0].dispatched_at")
                assert len(requests) == 2
                assert all("/job_waiting/undispatch" in url for url in requests)
            finally:
                await browser.close()

    asyncio.run(run())


def test_incremental_refresh_handles_added_and_removed_rows():
    """任务增减时增量刷新即可，不依赖整表重绘。"""

    async def run():
        server = Server()
        server.jobs = [_job("job_a"), _job("job_b")]
        async with async_playwright() as pw:
            browser = await launch_chromium(pw)
            try:
                page = await _open_page(browser, server)
                await page.evaluate("() => switchView('jobs')")
                await _show_finished(page)
                assert await page.locator("#jobsTable tr[data-job-id]").count() == 2

                # 新增一个任务并静默刷新。
                server.jobs = [_job("job_c"), _job("job_a"), _job("job_b")]
                await page.evaluate("() => refreshAll({silent:true})")
                await page.wait_for_timeout(200)
                ids = await page.eval_on_selector_all(
                    "#jobsTable tr[data-job-id]",
                    "rows => rows.map(r => r.dataset.jobId)")
                assert ids == ["job_c", "job_a", "job_b"], ids

                # 删除一个任务并静默刷新。
                server.jobs = [_job("job_a"), _job("job_b")]
                await page.evaluate("() => refreshAll({silent:true})")
                await page.wait_for_timeout(200)
                ids = await page.eval_on_selector_all(
                    "#jobsTable tr[data-job-id]",
                    "rows => rows.map(r => r.dataset.jobId)")
                assert ids == ["job_a", "job_b"], ids
            finally:
                await browser.close()

    asyncio.run(run())


def test_empty_list_does_not_leave_stale_rows():
    async def run():
        server = Server()
        server.jobs = [_job("job_a")]
        async with async_playwright() as pw:
            browser = await launch_chromium(pw)
            try:
                page = await _open_page(browser, server)
                await page.evaluate("() => switchView('jobs')")
                await _show_finished(page)
                assert await page.locator("#jobsTable tr[data-job-id]").count() == 1

                server.jobs = []
                await page.evaluate("() => refreshAll({silent:true})")
                await page.wait_for_timeout(200)
                assert await page.locator("#jobsTable tr[data-job-id]").count() == 0
                text = await page.inner_text("#jobsTable")
                assert "还没有分镜任务" in text or "暂无任务" in text
            finally:
                await browser.close()

    asyncio.run(run())


def test_search_focus_does_not_freeze_auto_refresh():
    """聚焦搜索框不应让自动刷新永久暂停。"""

    async def run():
        async with async_playwright() as pw:
            browser = await launch_chromium(pw)
            try:
                page = await _open_page(browser, Server())
                await page.evaluate("() => switchView('jobs')")
                await page.focus("#jobSearch")
                paused = await page.evaluate("() => autoRefreshPaused()")
                assert paused is False
            finally:
                await browser.close()

    asyncio.run(run())


def test_job_search_matches_project_episode_and_shot_path():
    async def run():
        server = Server()
        server.jobs = [
            _job(
                "job_match", status="generating",
                project_id="摄政王-上端", episode_id="第十四集", shot_id="分镜#15",
                prompt="不会参与搜索的提示词",
            ),
            _job(
                "job_other", status="generating",
                project_id="摄政王-上端", episode_id="第十三集", shot_id="分镜#15",
            ),
        ]
        async with async_playwright() as pw:
            browser = await launch_chromium(pw)
            try:
                page = await _open_page(browser, server)
                await page.evaluate("() => switchView('jobs')")
                await page.fill(
                    "#jobSearch", "摄政王-上端 / 第十四集 / 分镜#15"
                )
                rows = page.locator("#jobsTable tr[data-job-id]")
                assert await rows.count() == 1
                assert await rows.first.get_attribute("data-job-id") == "job_match"
                matches = rows.first.locator("mark.job-search-match")
                assert await matches.count() == 3
                assert await matches.all_inner_texts() == [
                    "摄政王-上端", "第十四集", "分镜#15",
                ]
            finally:
                await browser.close()

    asyncio.run(run())


def test_silent_refresh_failure_is_visible_and_recovers():
    """静默刷新失败要露出提示，恢复后自动消失。"""

    async def run():
        server = Server()
        server.jobs = [_job("job_a")]
        async with async_playwright() as pw:
            browser = await launch_chromium(pw)
            try:
                page = await _open_page(browser, server)
                await page.evaluate("() => switchView('jobs')")
                await _show_finished(page)

                server.fail = True
                await page.evaluate("() => refreshAll({silent:true})")
                await page.wait_for_timeout(200)
                status = page.locator("#refreshStatus")
                assert await status.evaluate("el => el.classList.contains('show')") is True
                assert "刷新失败" in await status.inner_text()

                server.fail = False
                await page.evaluate("() => refreshAll({silent:true})")
                await page.wait_for_timeout(200)
                assert await status.evaluate("el => el.classList.contains('show')") is False
            finally:
                await browser.close()

    asyncio.run(run())


def test_shift_select_anchor_survives_silent_refresh():
    """静默刷新不应清空 Shift 连选锚点。"""

    async def run():
        server = Server()
        server.jobs = [_job("job_a"), _job("job_b"), _job("job_c")]
        async with async_playwright() as pw:
            browser = await launch_chromium(pw)
            try:
                page = await _open_page(browser, server)
                await page.evaluate("() => switchView('jobs')")
                await _show_finished(page)

                first = page.locator("#jobsTable tr[data-job-id='job_a'] .job-select-input")
                await first.click()
                assert await page.evaluate("() => state.lastJobCheckIndex") == 0

                await page.evaluate("() => refreshAll({silent:true})")
                await page.wait_for_timeout(200)
                assert await page.evaluate("() => state.lastJobCheckIndex") == 0

                third = page.locator("#jobsTable tr[data-job-id='job_c'] .job-select-input")
                await third.click(modifiers=["Shift"])
                selected = await page.evaluate("() => [...state.selectedJobIds]")
                assert sorted(selected) == ["job_a", "job_b", "job_c"], selected
            finally:
                await browser.close()

    asyncio.run(run())


def test_takeover_task_enables_all_five_process_buttons():
    async def run():
        server = Server()
        server.jobs = [_job(
            "job_takeover",
            status="needs_review",
            operator_takeover=False,
        )]
        async with async_playwright() as pw:
            browser = await launch_chromium(pw)
            try:
                page = await _open_page(browser, server)
                await page.evaluate(
                    "() => {switchView('jobs');setJobSection('processing')}"
                )
                buttons = page.locator(
                    "#jobsTable tr[data-job-id='job_takeover'] .next-row > button"
                )
                async def handle_takeover(route):
                    assert route.request.method == "POST"
                    active = route.request.url.endswith("/takeover")
                    server.jobs[0]["operator_takeover"] = active
                    server.jobs[0]["status"] = "needs_review" if active else "generating"
                    await route.fulfill(json={})

                await page.route("**/generations/job_takeover/takeover", handle_takeover)
                await page.route("**/generations/job_takeover/resume-takeover", handle_takeover)
                await page.get_by_role("button", name="人工接管", exact=True).click()
                resume = page.get_by_role("button", name="恢复原任务流程", exact=True)
                await resume.wait_for()
                assert await buttons.count() >= 5
                for index in range(5):
                    assert not await buttons.nth(index).is_disabled()
                await resume.click()
                await page.get_by_role("button", name="人工接管", exact=True).wait_for()
                assert server.jobs[0]["status"] == "generating"
            finally:
                await browser.close()

    asyncio.run(run())


def test_resumed_takeover_displays_generating_not_downloading():
    async def run():
        server = Server()
        server.jobs = [_job(
            "job_resumed",
            status="generating",
            recall_state="recalling",
        )]
        async with async_playwright() as pw:
            browser = await launch_chromium(pw)
            try:
                page = await _open_page(browser, server)
                await page.evaluate(
                    "() => {switchView('jobs');setJobSection('processing')}"
                )
                row = page.locator("#jobsTable tr[data-job-id='job_resumed']")
                text = await row.inner_text()
                assert await row.get_by_role("button", name="人工接管", exact=True).is_enabled()
                assert "生成中" in text
                assert "等待原结果" in text
                assert "重新下载中" not in text
            finally:
                await browser.close()

    asyncio.run(run())


def test_row_signature_covers_every_rendered_field():
    """行签名必须覆盖所有会显示在行里的字段，否则静默刷新会漏更新。"""
    import re

    path = Path(__file__).resolve().parents[1] / "src" / "static" / "app.js"
    source = path.read_text(encoding="utf-8")
    signature = re.search(r"function jobRowSignature\(j\)\{[^\n]*\}", source).group(0)
    fields = set(re.findall(r"j\.(\w+)", signature))
    # 这些字段会直接改变行的可见内容或按钮可用状态。
    must_have = {
        "id", "status", "dispatched_at", "archived", "archived_at", "account_id", "video_path",
        "submit_mode", "task_name", "has_task_page", "web_page_url",
        "session_url", "session_id", "result_card_index",
        "recall_state", "can_push_result", "result_pushed_at",
        "result_push_error", "operator_takeover", "error_code", "updated_at",
    }
    missing = must_have - fields
    assert not missing, f"行签名缺少字段：{sorted(missing)}"


def test_bulk_push_only_applies_to_unpushed_jobs():
    source = (STATIC / "app.js").read_text(encoding="utf-8")
    applies = source[source.index("function bulkApplies"):]
    applies = applies[:applies.index("\n  function bulkActionJobs")]
    assert "if(action==='push')" in applies
    assert "Boolean(job.can_push_result)&&!job.result_pushed_at" in applies


def test_restart_auto_is_available_for_every_unfinished_web_job():
    source = (STATIC / "app.js").read_text(encoding="utf-8")
    applies = source[source.index("function bulkApplies"):]
    applies = applies[:applies.index("\n  function bulkActionJobs")]
    assert "if(action==='auto')return web&&job.status!=='downloaded'" in applies
    auto_run = source[source.index("async function autoRunJob"):]
    auto_run = auto_run[:auto_run.index("\n  async function resendJob")]
    assert "recoveryActive" not in auto_run


def test_task_open_close_actions_target_bound_page_not_account_window():
    source = (STATIC / "app.js").read_text(encoding="utf-8")
    actions = source[source.index("function fixedJobActions"):]
    actions = actions[:actions.index("\n  function filteredJobs")]
    assert "label:'打开网页'" in actions
    assert "label:'关闭网页'" in actions
    assert "openJobPage" in actions
    assert "closeJobPage" in actions
    assert "/open-page`" in source
    assert "/close-page`" in source
    assert "function openJobWindow" not in source
    assert "function closeJobWindow" not in source


def test_incremental_update_is_not_order_sensitive():
    """原地更新必须按 id 对齐，不能因为行序不同就放弃增量更新。"""
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "src" / "static" / "app.js"
    source = path.read_text(encoding="utf-8")
    body = source[source.index("function updateJobsInPlace"):]
    body = body[:body.index("\n  function openJobActions")]
    # 不应再出现“行序不一致就 return false”的整表回退写法。
    assert "rows.some((row,i)=>row.dataset.jobId!==list[i].id)" not in body
    # 应按 id 建索引。
    assert "new Map(rows.map" in body
    # 空列表交给整表渲染，避免残留旧行。
    assert "if(!list.length)return false" in body


def test_redownload_replaces_even_a_playing_stale_video():
    source = (STATIC / "app.js").read_text(encoding="utf-8")
    assert 'data-video-version="${esc(videoVersion)}"' in source
    assert '/video?v=${encodeURIComponent(videoVersion)}' in source
    body = source[source.index("function updateJobsInPlace"):]
    body = body[:body.index("\n  function openJobActions")]
    assert "playing?.dataset.videoVersion" in body
    assert "playingVersion===latestVideoVersion" in body
    assert "&&!keepPlaying" in body


def test_playing_video_does_not_pause_latest_version_polling():
    source = (STATIC / "app.js").read_text(encoding="utf-8")
    start = source.index("function autoRefreshPaused")
    body = source[start:source.index("\n  }", start)]
    assert "#jobsTable video" not in body


def test_archived_videos_lazy_load_near_viewport_only():
    async def run():
        server = Server()
        server.jobs = [
            _job(
                f"job_{index}",
                video_path=f"job_{index}.mp4",
                archived=True,
                archived_at="2026-02-02T00:00:00+00:00",
            )
            for index in range(120)
        ]
        async with async_playwright() as pw:
            browser = await launch_chromium(pw)
            try:
                page = await _open_page(browser, server)
                await page.set_viewport_size({"width": 1280, "height": 720})
                await page.evaluate(
                    "() => {switchView('jobs');setJobSection('archived')}"
                )
                await page.wait_for_function(
                    "() => document.querySelectorAll('#jobsTable video').length === 120"
                )
                initial = await page.evaluate(
                    """() => {
                        const videos = [...document.querySelectorAll('#jobsTable video')];
                        return {
                            total: videos.length,
                            loaded: videos.filter(video => video.hasAttribute('src')).length,
                            lastLoaded: videos.at(-1).hasAttribute('src'),
                        };
                    }"""
                )
                assert initial["total"] == 120
                assert initial["loaded"] < initial["total"]
                assert initial["lastLoaded"] is False

                await page.locator("#jobsTable video").first.scroll_into_view_if_needed()
                await page.wait_for_function(
                    "() => document.querySelector('#jobsTable video').hasAttribute('src')"
                )
                await page.locator("#jobsTable video").last.scroll_into_view_if_needed()
                await page.wait_for_timeout(300)
                after_scroll = await page.evaluate(
                    """() => {
                        const videos = [...document.querySelectorAll('#jobsTable video')];
                        return {
                            firstLoaded: videos[0].hasAttribute('src'),
                            lastLoaded: videos.at(-1).hasAttribute('src'),
                            loaded: videos.filter(video => video.hasAttribute('src')).length,
                        };
                    }"""
                )
                assert after_scroll["firstLoaded"] is False
                assert after_scroll["lastLoaded"] is True
                assert after_scroll["loaded"] < initial["total"]
            finally:
                await browser.close()

    asyncio.run(run())


def test_search_focus_does_not_freeze_auto_refresh_source():
    """搜索框聚焦不应成为自动刷新暂停条件。"""
    from pathlib import Path

    source = (Path(__file__).resolve().parents[1] / "src" / "static" / "app.js").read_text(encoding="utf-8")
    start = source.index("function autoRefreshPaused")
    body = source[start:source.index("\n  }", start)]
    assert "freezeRefresh" in body
    assert "['INPUT','TEXTAREA','SELECT'].includes(active.tagName))return true" not in body


def test_new_task_creation_keeps_current_management_view():
    source = (STATIC / "app.js").read_text(encoding="utf-8")
    create_job = source[source.index("async function createJob"):]
    create_job = create_job[:create_job.index("function syncWebMode")]
    assert "switchView('jobs')" not in create_job

    web_submit = source[source.index("$('webForm').addEventListener"):]
    web_submit = web_submit[:web_submit.index("$('accountForm').addEventListener")]
    assert "switchView('jobs')" not in web_submit


def test_silent_refresh_has_visible_failure_state():
    """静默刷新失败要有可见提示，而不是完全静默。"""
    from pathlib import Path

    source = (Path(__file__).resolve().parents[1] / "src" / "static" / "app.js").read_text(encoding="utf-8")
    assert "setRefreshStatus(true" in source
    assert "refreshStatus" in source
    html = (Path(__file__).resolve().parents[1] / "src" / "static" / "index.html").read_text(encoding="utf-8")
    assert 'id="refreshStatus"' in html

def test_processing_section_contains_normal_and_abnormal_subgroups():
    """“待人工”并入“正在处理”：顶部 4 个标签，处理内部再分正常 / 异常待人工。"""
    source = (Path(__file__).resolve().parents[1] / "src" / "static" / "app.js").read_text(encoding="utf-8")
    # 顶部不再有独立的 attention 队列。
    assert "{key:'attention'" not in source
    assert "'needs_review'" in source
    # 正在处理包含等待人工状态。
    processing = source[source.index("{key:'processing'"):source.index("{key:'finished'")]
    assert "'awaiting_manual_send'" in processing and "'needs_review'" in processing
    # 子分组：正常 / 异常待人工。
    assert "key:'normal'" in processing and "key:'abnormal'" in processing
    assert "异常待人工" in processing

    html = (Path(__file__).resolve().parents[1] / "src" / "static" / "index.html").read_text(encoding="utf-8")
    assert html.count("data-job-section=") == 4
    assert 'data-job-section="attention"' not in html


def test_subgroup_classification_logic():
    """needs_review / awaiting_manual_send 归入异常待人工，执行阶段归入正常。"""
    import re

    source = (Path(__file__).resolve().parents[1] / "src" / "static" / "app.js").read_text(encoding="utf-8")
    defs = source[source.index("const jobGroupDefs="):source.index("function jobSectionKey")]
    normal = re.search(r"key:'normal',.*?statuses:new Set\(\[(.*?)\]\)", defs, re.S).group(1)
    abnormal = re.search(r"key:'abnormal',.*?statuses:new Set\(\[(.*?)\]\)", defs, re.S).group(1)
    for stage in ("opening", "configuring", "generating", "downloading"):
        assert f"'{stage}'" in normal
    for wait in ("awaiting_manual_send", "needs_review"):
        assert f"'{wait}'" in abnormal
        assert f"'{wait}'" not in normal


def test_cancel_task_controls_use_dedicated_endpoint():
    root = Path(__file__).resolve().parents[1]
    source = (root / "src" / "static" / "app.js").read_text(encoding="utf-8")
    html = (root / "src" / "static" / "index.html").read_text(encoding="utf-8")

    assert "action==='cancel'" in source
    assert "/cancel?confirm_cancel=true" in source
    assert "cancelSelectedJobs()" in html
    assert 'data-bulk-action="cancel"' in html
    assert "onclick=\"cancelJob('${esc(j.id)}')\"" in source
    assert '>取消任务</button>' in source


def test_processing_stat_includes_attention(tmp_path, monkeypatch):
    """概览“正在处理”卡片包含待人工，与标签计数一致。"""
    import app as application
    from fastapi.testclient import TestClient

    monkeypatch.setattr(application, "DB_PATH", tmp_path / "stats.sqlite3")
    with TestClient(application.app) as client:
        account = client.post("/api/accounts", json={"name": "a"}).json()
        job = client.post("/api/v1/videos/generations", json={
            "prompt": "统计口径", "duration": 4, "account_id": account["id"],
            "submit_mode": "manual",
        }).json()
        assert "id" in job, job
        with application.db() as conn:
            conn.execute("UPDATE jobs SET status='needs_review' WHERE id=?", (job["id"],))
        stats = client.get("/api/stats").json()
        assert stats["attention"] == 1
        assert stats["processing"] == 1
        assert stats["processing_running"] == 0


def test_subgroup_bar_renders_and_filters_in_browser():
    """真实页面：正在处理下出现 全部 / 正常 / 异常待人工，点击可筛选。"""
    async def run():
        server = Server()
        server.jobs = [
            _job("job_run", status="generating"),
            _job("job_wait", status="needs_review"),
            _job("job_manual", status="awaiting_manual_send"),
        ]
        async with async_playwright() as pw:
            browser = await launch_chromium(pw)
            try:
                page = await _open_page(browser, server)
                await page.evaluate("() => switchView('jobs')")
                await page.evaluate("() => setJobSection('processing')")
                await page.wait_for_timeout(150)

                tabs = await page.eval_on_selector_all(
                    "#jobSubgroupBar .job-subgroup-tab",
                    "els => els.map(e => e.textContent.trim())")
                assert len(tabs) == 3, tabs
                assert any("正常" in t for t in tabs)
                assert any("异常待人工" in t for t in tabs)

                # 默认全部：三个任务都在处理分区下。
                ids = await page.eval_on_selector_all(
                    "#jobsTable tr[data-job-id]", "rows => rows.map(r => r.dataset.jobId)")
                assert sorted(ids) == ["job_manual", "job_run", "job_wait"], ids

                # 只看异常待人工。
                await page.evaluate("() => setJobSubgroup('abnormal')")
                await page.wait_for_timeout(150)
                ids = await page.eval_on_selector_all(
                    "#jobsTable tr[data-job-id]", "rows => rows.map(r => r.dataset.jobId)")
                assert sorted(ids) == ["job_manual", "job_wait"], ids

                # 只看正常。
                await page.evaluate("() => setJobSubgroup('normal')")
                await page.wait_for_timeout(150)
                ids = await page.eval_on_selector_all(
                    "#jobsTable tr[data-job-id]", "rows => rows.map(r => r.dataset.jobId)")
                assert ids == ["job_run"], ids

                # 切到别的队列时子分组栏隐藏。
                await page.evaluate("() => setJobSection('queue')")
                await page.wait_for_timeout(150)
                hidden = await page.eval_on_selector("#jobSubgroupBar",
                                                    "el => el.classList.contains('hidden')")
                assert hidden is True
            finally:
                await browser.close()

    asyncio.run(run())

def test_frontend_assets_are_not_cached(tmp_path, monkeypatch):
    """页面与静态资源必须带 no-cache，否则升级后浏览器仍用旧 app.js。"""
    import app as application
    from fastapi.testclient import TestClient

    monkeypatch.setattr(application, "DB_PATH", tmp_path / "cache.sqlite3")
    with TestClient(application.app) as client:
        for path in ("/", "/static/app.js", "/static/styles.css"):
            response = client.get(path)
            assert response.status_code == 200, path
            header = response.headers.get("cache-control", "")
            assert "no-cache" in header, f"{path} 缺少 no-cache：{header!r}"
        # API 响应不受影响。
        api = client.get("/api/health")
        assert api.headers.get("cache-control") is None


def _add_feedback_button(page, label, endpoint, refresh_after=False):
    return page.evaluate(
        """({label, endpoint, refreshAfter}) => {
            const button = document.createElement('button');
            button.id = 'feedbackTest';
            button.className = 'btn primary';
            button.textContent = label;
            button.dataset.clicks = '0';
            button.addEventListener('click', async () => {
                button.dataset.clicks = String(Number(button.dataset.clicks) + 1);
                try {
                    await api(endpoint);
                    if (refreshAfter) await refreshAll();
                    toast('测试操作成功');
                } catch (error) {
                    toast(error.message, true);
                }
            });
            document.body.appendChild(button);
        }""",
        {"label": label, "endpoint": endpoint, "refreshAfter": refresh_after},
    )


def test_button_feedback_loading_success_and_duplicate_click_guard():
    async def run():
        server = Server()
        server.feedback_delay = 2.0
        async with async_playwright() as pw:
            browser = await launch_chromium(pw)
            try:
                page = await _open_page(browser, server)
                await _add_feedback_button(page, "测试操作", "/api/test/feedback")
                button = page.locator("#feedbackTest")
                await button.click()
                await page.wait_for_selector("#feedbackTest.is-loading")
                loading = await page.evaluate(
                    """() => {
                        const button = document.querySelector('#feedbackTest');
                        return {
                            text: button.textContent,
                            disabled: button.disabled,
                            ariaBusy: button.getAttribute('aria-busy'),
                        };
                    }"""
                )
                assert "处理中" in loading["text"], loading
                assert loading["disabled"] is True, loading
                assert loading["ariaBusy"] == "true", loading

                await page.evaluate("() => document.querySelector('#feedbackTest').click()")
                await page.evaluate("() => document.querySelector('#feedbackTest').click()")
                assert await button.get_attribute("data-clicks") == "1"
                assert server.feedback_requests == 1

                await page.wait_for_selector("#feedbackTest.is-success", timeout=6000)
                assert "已完成" in await button.inner_text()
                assert await button.is_disabled()
                await page.wait_for_function(
                    """() => {
                        const button = document.querySelector('#feedbackTest');
                        return !button.classList.contains('is-loading')
                            && !button.classList.contains('is-success')
                            && !button.disabled
                            && button.textContent === '测试操作';
                    }""",
                    timeout=3000,
                )
                assert await button.get_attribute("aria-busy") is None
            finally:
                await browser.close()

    asyncio.run(run())


def test_button_feedback_error_is_visible_and_restores_button():
    async def run():
        server = Server()
        server.feedback_delay = 0.05
        server.feedback_error = True
        async with async_playwright() as pw:
            browser = await launch_chromium(pw)
            try:
                page = await _open_page(browser, server)
                await _add_feedback_button(page, "失败操作", "/api/test/feedback")
                button = page.locator("#feedbackTest")
                await button.click()
                await page.wait_for_function(
                    "() => document.querySelector('#toast').classList.contains('error')"
                )
                assert "反馈测试失败" in await page.locator("#toast").inner_text()
                await page.wait_for_function(
                    """() => {
                        const button = document.querySelector('#feedbackTest');
                        return !button.classList.contains('is-loading')
                            && !button.disabled
                            && button.textContent === '失败操作';
                    }""",
                    timeout=3000,
                )
            finally:
                await browser.close()

    asyncio.run(run())


def test_consecutive_api_calls_keep_original_button_content():
    async def run():
        server = Server()
        server.feedback_delay = 0.05
        async with async_playwright() as pw:
            browser = await launch_chromium(pw)
            try:
                page = await _open_page(browser, server)
                await _add_feedback_button(
                    page, "连续操作", "/api/test/feedback-chain", refresh_after=True
                )
                await page.locator("#feedbackTest").click()
                await page.wait_for_function(
                    """() => {
                        const button = document.querySelector('#feedbackTest');
                        return !button.classList.contains('is-loading')
                            && !button.classList.contains('is-success')
                            && !button.disabled
                            && button.textContent === '连续操作';
                    }""",
                    timeout=4000,
                )
                assert "处理中" not in await page.locator("#feedbackTest").inner_text()
            finally:
                await browser.close()

    asyncio.run(run())


def test_button_styles_cover_states_focus_and_reduced_motion():
    for selector in (
        ".btn:hover:not(:disabled)",
        ".btn:active:not(:disabled)",
        ".btn.is-loading",
        ".btn.is-success",
        "button:focus-visible",
        "@media(prefers-reduced-motion:reduce)",
    ):
        assert selector in STYLES, selector


def test_mobile_buttons_do_not_clip_labels():
    async def run():
        server = Server()
        server.jobs = [_job("job_a", status="downloaded", video_path="job_a.mp4")]
        async with async_playwright() as pw:
            browser = await launch_chromium(pw)
            try:
                page = await _open_page(browser, server)
                await page.set_viewport_size({"width": 390, "height": 844})
                await page.evaluate("() => switchView('accounts')")
                assert await page.evaluate(
                    """() => [...document.querySelectorAll('button')]
                        .filter(button => button.offsetParent !== null)
                        .every(button => button.scrollWidth <= button.clientWidth + 1
                            && button.scrollHeight <= button.clientHeight + 1)"""
                )
                await page.evaluate(
                    "() => {switchView('jobs');setJobSection('finished')}"
                )
                await page.wait_for_timeout(150)
                clipped = await page.evaluate(
                    """() => [...document.querySelectorAll('button')]
                        .filter(button => button.offsetParent !== null)
                        .filter(button => button.scrollWidth > button.clientWidth + 1
                            || button.scrollHeight > button.clientHeight + 1)
                        .map(button => button.textContent.trim())"""
                )
                assert clipped == [], clipped
            finally:
                await browser.close()

    asyncio.run(run())


def test_automation_switches_are_saved_independently():
    async def run():
        server = Server()
        async with async_playwright() as pw:
            browser = await launch_chromium(pw)
            try:
                page = await _open_page(browser, server)
                await page.evaluate("() => openSubmitModeSettings()")
                assert await page.is_checked("#taskAcceptanceSettingToggle")
                assert await page.is_checked("#autoDispatchSettingToggle")
                assert await page.is_checked("#autoExecutionSettingToggle")
                assert await page.input_value(
                    "#autoDispatchIntervalSetting"
                ) == "5"
                assert not await page.is_checked(
                    "#scheduledDispatchSettingToggle"
                )
                assert await page.input_value(
                    "#scheduledDispatchTimeSetting"
                ) == "02:00"
                assert await page.is_enabled(
                    "#scheduledDispatchTimeSetting"
                )
                assert await page.inner_text(
                    "#scheduledDispatchCountdown"
                ) == "定时已关闭 · 可先设置执行时间"
                assert await page.inner_text("#dispatchFlowState") == "按全局倒计时放行"
                assert await page.inner_text("#executionFlowState") == "自动执行完整流程"
                assert await page.locator("#videoModelSetting option").all_text_contents() == [
                    "Seedance 2.0 Fast"
                ]
                assert await page.input_value("#videoModelSetting") == "Seedance 2.0 Fast"
                assert await page.input_value("#videoSubmitEntrySetting") == "home"
                assert await page.input_value("#browserZoomSetting") == "75"
                assert await page.locator("#submitModeModal").get_by_text("会员", exact=False).count() == 0

                await page.click("#autoDispatchSettingToggle")
                await page.fill("#autoDispatchIntervalSetting", "12")
                await page.click("#scheduledDispatchSettingToggle")
                await page.fill("#scheduledDispatchTimeSetting", "03:15")
                countdown = await page.evaluate("""
                    () => {
                        updateScheduledDispatchCountdown(
                            new Date(2026, 10, 6, 2, 14, 59)
                        );
                        return document.querySelector(
                            '#scheduledDispatchCountdown'
                        ).textContent;
                    }
                """)
                assert countdown == "距离下次执行还有 01:00:01"
                next_day_countdown = await page.evaluate("""
                    () => {
                        updateScheduledDispatchCountdown(
                            new Date(2026, 10, 6, 4, 0, 0)
                        );
                        return document.querySelector(
                            '#scheduledDispatchCountdown'
                        ).textContent;
                    }
                """)
                assert next_day_countdown == "距离下次执行还有 23:15:00"
                await page.select_option("#videoModelSetting", "Seedance 2.0 Fast")
                await page.select_option("#videoSubmitEntrySetting", "ai_creation")
                await page.get_by_label("豆包页面缩放").fill("90")
                assert not await page.is_checked("#autoDispatchSettingToggle")
                assert await page.is_checked("#autoExecutionSettingToggle")
                assert await page.inner_text("#dispatchFlowState") == "等待手动放行"
                await page.evaluate("() => $('submitModeForm').requestSubmit()")
                await page.wait_for_function(
                    "() => !document.getElementById('submitModeModal').classList.contains('show')"
                )

                assert server.auto_dispatch_updates == [False]
                assert server.auto_dispatch_interval_updates == [12]
                assert server.scheduled_dispatch_updates == [(True, "03:15")]
                assert server.submit_mode_updates == ["auto"]
                assert server.video_submit_entry_updates == ["ai_creation"]
                assert server.browser_zoom_updates == [90]
                assert server.video_model_updates == [
                    "Seedance 2.0 Fast"
                ]
                assert await page.evaluate(
                    "() => state.autoDispatchEnabled"
                ) is False
                assert await page.evaluate(
                    "() => state.autoDispatchIntervalSeconds"
                ) == 12
                assert await page.evaluate(
                    "() => state.scheduledDispatchEnabled"
                ) is True
                assert await page.evaluate(
                    "() => state.scheduledDispatchTime"
                ) == "03:15"
                assert await page.evaluate("() => state.submitMode") == "auto"
                await page.reload()
                await page.wait_for_function("() => state.videoSubmitEntry === 'ai_creation'")
                await page.evaluate("() => openSubmitModeSettings()")
                assert await page.input_value("#videoSubmitEntrySetting") == "ai_creation"
                assert await page.input_value("#browserZoomSetting") == "90"
            finally:
                await browser.close()

    asyncio.run(run())


def test_task_acceptance_switch_is_saved_from_task_settings():
    async def run():
        server = Server()
        async with async_playwright() as pw:
            browser = await launch_chromium(pw)
            try:
                page = await _open_page(browser, server)
                await page.evaluate("() => openSubmitModeSettings()")
                assert await page.is_checked("#taskAcceptanceSettingToggle")
                assert await page.inner_text("#acceptanceFlowState") == "接受新任务"

                await page.click("#taskAcceptanceSettingToggle")
                assert not await page.is_checked("#taskAcceptanceSettingToggle")
                assert await page.inner_text("#acceptanceFlowState") == "停止接收任务"
                assert "已停止" in await page.inner_text(
                    "#taskAcceptanceSettingState"
                )
                await page.evaluate("() => $('submitModeForm').requestSubmit()")
                await page.wait_for_function(
                    "() => !document.getElementById('submitModeModal').classList.contains('show')"
                )

                assert server.task_acceptance_updates == [False]
                assert await page.evaluate("() => state.acceptingTasks") is False
            finally:
                await browser.close()

    asyncio.run(run())


def test_auto_switch_on_exception_is_saved_from_task_settings():
    async def run():
        server = Server()
        async with async_playwright() as pw:
            browser = await launch_chromium(pw)
            try:
                page = await _open_page(browser, server)
                await page.evaluate("() => openSubmitModeSettings()")
                assert not await page.is_checked(
                    "#autoSwitchOnExceptionSettingToggle"
                )

                await page.click("#autoSwitchOnExceptionSettingToggle")
                assert "已开启" in await page.inner_text(
                    "#autoSwitchOnExceptionSettingState"
                )
                await page.evaluate("() => $('submitModeForm').requestSubmit()")
                await page.wait_for_function(
                    "() => !document.getElementById('submitModeModal').classList.contains('show')"
                )

                assert server.auto_switch_on_exception_updates == [True]
                assert await page.evaluate(
                    "() => state.autoSwitchOnException"
                ) is True
            finally:
                await browser.close()

    asyncio.run(run())


def test_task_settings_modal_body_scrolls_on_short_viewport():
    async def run():
        server = Server()
        async with async_playwright() as pw:
            browser = await launch_chromium(pw)
            try:
                page = await _open_page(browser, server)
                await page.set_viewport_size({"width": 1000, "height": 560})
                await page.evaluate("() => openSubmitModeSettings()")
                dimensions = await page.locator(
                    "#submitModeModal .task-settings-body"
                ).evaluate(
                    "el => ({clientHeight: el.clientHeight, scrollHeight: el.scrollHeight})"
                )
                assert dimensions["scrollHeight"] > dimensions["clientHeight"]
                await page.locator(
                    "#submitModeModal .task-settings-body"
                ).evaluate("el => { el.scrollTop = el.scrollHeight; }")
                assert await page.locator(
                    "#submitModeModal .task-settings-body"
                ).evaluate("el => el.scrollTop") > 0
                assert await page.locator(
                    "#submitModeModal .modal-foot"
                ).is_visible()
            finally:
                await browser.close()

    asyncio.run(run())


def test_task_settings_show_fixed_largest_remainder_selection():
    async def run():
        server = Server()
        server.accounts = [
            {
                "id": "account_low", "name": "low", "note": "",
                "priority": 100, "paused": False,
                "archived": False, "sequence": 1, "browser_open": False,
                "quota": {"remaining_seconds": 0},
            },
            {
                "id": "account_max", "name": "max", "note": "",
                "priority": 0, "paused": False,
                "archived": False, "sequence": 2, "browser_open": False,
                "quota": {"remaining_seconds": 12},
            },
            {
                "id": "account_paused", "name": "paused", "note": "",
                "priority": 0, "paused": True,
                "archived": False, "sequence": 3, "browser_open": False,
                "quota": {"remaining_seconds": 30},
            },
            {
                "id": "account_busy", "name": "busy", "note": "",
                "priority": 0, "paused": False,
                "archived": False, "sequence": 4, "browser_open": True,
                "quota": {"remaining_seconds": 30},
            },
        ]
        server.jobs = [
            _job("busy_job", status="generating", account_id="account_busy")
        ]
        async with async_playwright() as pw:
            browser = await launch_chromium(pw)
            try:
                page = await _open_page(browser, server)
                await page.evaluate("() => openSubmitModeSettings()")
                assert await page.locator("#ignoreQuotaSettingToggle").count() == 0
                assert "选择剩余额度最大的账号" in await page.inner_text("#submitModeModal")
                assert "不判断本地额度是否足够" in await page.inner_text("#submitModeModal")
                await page.evaluate("() => $('submitModeForm').requestSubmit()")
                await page.wait_for_function(
                    "() => !document.getElementById('submitModeModal').classList.contains('show')"
                )
                assert server.ignore_quota_updates == []
                await page.evaluate("() => openModal('webModal')")
                # 新任务默认保持“进入处理前自动分配”；最大剩余额度选择由
                # 后端在真正执行时完成，操作者也可以手动选定账号。
                assert await page.input_value("#webAccount") == ""
                assert "自动分配" in await page.locator(
                    "#webAccount option"
                ).first.inner_text()
                await page.evaluate("() => closeModal('webModal')")

                await page.evaluate("() => openSubmitModeSettings()")
                assert await page.locator("#ignoreQuotaSettingToggle").count() == 0
            finally:
                await browser.close()

    asyncio.run(run())


def test_pending_web_job_can_select_or_restore_automatic_account():
    async def run():
        server = Server()
        server.jobs = [_job(
            "job_pending_account",
            status="queued",
            account_id=None,
            dispatched_at="",
        )]
        async with async_playwright() as pw:
            browser = await launch_chromium(pw)
            try:
                page = await _open_page(browser, server)
                await page.evaluate("() => switchView('jobs')")
                await page.evaluate("() => setJobSection('queue')")
                select = page.locator(
                    "tr[data-job-id='job_pending_account'] .web-account-select"
                )
                assert await select.input_value() == ""
                assert "自动分配" in await select.locator("option").first.inner_text()

                await select.select_option("account_1")
                await page.wait_for_function(
                    "() => state.jobs.find(j => j.id === 'job_pending_account').account_id === 'account_1'"
                )
                assert server.job_account_updates == [
                    ("job_pending_account", "account_1")
                ]

                await select.select_option("")
                await page.wait_for_function(
                    "() => state.jobs.find(j => j.id === 'job_pending_account').account_id === null"
                )
                assert server.job_account_updates[-1] == (
                    "job_pending_account", None
                )
            finally:
                await browser.close()

    asyncio.run(run())


def test_account_list_scrolls_and_filters_all_profiles():
    async def run():
        server = Server()
        template = server.accounts[0]
        server.accounts = [{
            **template,
            "id": f"account_{index:02d}",
            "name": f"账号{index:02d}",
            "sequence": index,
            "quota": dict(template["quota"]),
        } for index in range(1, 46)]
        async with async_playwright() as pw:
            browser = await launch_chromium(pw)
            try:
                page = await _open_page(browser, server)
                await page.evaluate("() => switchView('accounts')")

                assert await page.locator("#accountsTable tr").count() == 45
                scroll = page.locator(".account-scroll")
                top = await scroll.evaluate("el => (el.scrollTop = el.scrollHeight, el.scrollTop)")
                assert top > 0
                await page.evaluate("() => renderAccounts()")
                assert await scroll.evaluate("el => el.scrollTop") == top

                await page.fill("#accountSearch", "账号45")
                assert await page.locator("#accountsTable tr").count() == 1
                assert "账号45" in await page.inner_text("#accountsTable")
            finally:
                await browser.close()

    asyncio.run(run())


def test_account_batch_only_applies_to_selected_matches_and_keeps_failures():
    async def run():
        server = Server()
        template = server.accounts[0]
        server.accounts = [
            {**template, "id": key, "name": name, "sequence": index}
            for index, (key, name) in enumerate([("a", "组 A1"), ("b", "组 A2"), ("c", "组 B")], 1)
        ]
        calls = []

        async def read(route):
            account_id = route.request.url.split("/")[-2]
            calls.append(("start", account_id))
            await asyncio.sleep(0.1)
            calls.append(("respond", account_id))
            if account_id == "a":
                await route.fulfill(status=409, json={"detail": "需要登录"})
            else:
                await route.fulfill(json={"doubao_id_read": True})

        async with async_playwright() as pw:
            browser = await launch_chromium(pw)
            try:
                page = await _open_page(browser, server)
                await page.route("**/api/accounts/*/read-login-methods", read)
                await page.get_by_role("button", name="账号管理").click()
                head = page.locator("#accountSelectAll")
                await head.check()
                await page.fill("#accountSearch", "组 A")
                assert await page.locator(".account-check:checked").count() == 2
                await page.evaluate("() => refreshAll()")
                assert await head.is_checked()
                await page.locator("#accountBatchRun").click()
                await page.locator("#accountBatchResult").get_by_text("成功 1 个，失败 1 个", exact=False).wait_for()
                assert calls == [("start", "a"), ("respond", "a"), ("start", "b"), ("respond", "b")]
                assert await page.locator('.account-check:checked').input_value() == "a"
                assert await head.evaluate("el => el.indeterminate")
                await page.route("**/api/accounts/a/read-login-methods", lambda route: route.fulfill(
                    json={"doubao_id_read": True, "output_settings_applied": False}
                ))
                await page.locator("#accountBatchRun").click()
                await page.locator("#accountBatchResult").filter(has_text="素材合规确认，请重试").wait_for()
                assert await page.locator('.account-check:checked').input_value() == "a"
                await page.locator("#accountBatchAction").select_option("delete")
                page.once("dialog", lambda dialog: dialog.dismiss())
                await page.locator("#accountBatchRun").click()
                assert await page.locator('.account-check:checked').input_value() == "a"
                assert await page.locator("#accountBatchAction").input_value() == "delete"

                requests = []

                async def record(route):
                    requests.append((route.request.method, route.request.url.split("/api/accounts/")[1]))
                    await route.fulfill(json={"ok": True})

                await page.route("**/api/accounts/**", record)
                for action in ("open", "close", "pause", "resume", "delete"):
                    await head.check()
                    await page.locator("#accountBatchAction").select_option(action)
                    if action == "delete":
                        page.once("dialog", lambda dialog: dialog.accept())
                    await page.locator("#accountBatchRun").click()
                    await page.wait_for_function("() => !state.accountBatch && !state.selectedAccountIds.size")
                    assert requests == [
                        ("DELETE", key) if action == "delete" else ("POST", f"{key}/{action}")
                        for key in ("a", "b")
                    ]
                    requests.clear()
            finally:
                await browser.close()

    asyncio.run(run())


def test_select_unread_accounts_within_search():
    async def run():
        server = Server()
        template = server.accounts[0]
        bound = [{"method": "抖音", "value": "示例昵称"}]
        server.accounts = [
            {**template, "id": key, "name": name, "doubao_id": public_id, "login_bindings": bindings}
            for key, name, public_id, bindings in (
                ("a", "组 A1", None, None), ("b", "组 A2", "user_b", []),
                ("c", "组 A3", "user_c", bound), ("d", "组 B1", None, None),
                ("e", "组 A4", None, bound), ("f", "组 A5", "user_f", [{"method": "抖音", "value": None}]),
            )
        ]
        async with async_playwright() as pw:
            browser = await launch_chromium(pw)
            try:
                page = await _open_page(browser, server)
                await page.get_by_role("button", name="账号管理").click()
                await page.fill("#accountSearch", "组 A")
                await page.locator("#accountSelectAll").check()
                await page.select_option("#accountBatchAction", "close")
                select_unread = page.get_by_role("button", name="选择未读取")
                await select_unread.click()
                selected = await page.locator(".account-check:checked").evaluate_all("els => els.map(el => el.value)")
                assert set(selected) == {"a", "e", "f"}
                assert await page.locator("#accountBatchAction").input_value() == "read-login-methods"
                assert await page.locator("#accountBatchRun").is_enabled()
                await page.fill("#accountSearch", "组 A2")
                assert await select_unread.is_disabled()
                await page.fill("#accountSearch", "组 A")
                filters = page.locator("#accountFilters")
                unread = filters.get_by_role("checkbox", name="未读取 （4）")
                assert not await unread.is_visible()
                await filters.locator("summary").click()
                await unread.check()
                assert await page.locator(".account-check").evaluate_all("els => els.map(el => el.value)") == ["a", "e", "f"]
                await filters.get_by_role("button", name="清空筛选").click()
                assert await page.locator(".account-check").count() == 5
                await page.keyboard.press("Escape")
                assert not await unread.is_visible()
            finally:
                await browser.close()

    asyncio.run(run())


def test_multi_binding_filter_combines_with_search_and_duplicate_ids():
    async def run():
        server = Server()
        template = server.accounts[0]
        server.accounts = [
            {**template, "id": key, "name": key, "doubao_id": public_id,
             "login_bindings": [{"method": method, "value": None} for method in methods] if methods is not None else None}
            for key, public_id, methods in (
                ("a", "shared", ["手机号", "抖音"]), ("b", "shared", ["手机号"]),
                ("c", "unique", ["手机号", "抖音", "Apple ID"]), ("d", None, None), ("e", None, []),
            )
        ]
        async with async_playwright() as pw:
            browser = await launch_chromium(pw)
            try:
                page = await _open_page(browser, server)
                await page.get_by_role("button", name="账号管理").click()
                summary = page.locator("#accountFilters summary")
                await summary.click()
                multi = page.get_by_role("checkbox", name="多绑定账号 （2）")
                await multi.click()
                rows = page.locator("#accountsTable .account-check")
                assert await rows.evaluate_all("els => els.map(el => el.value)") == ["a", "c"]
                await page.fill("#accountSearch", "unique")
                assert await rows.input_value() == "c"
                await page.get_by_role("checkbox", name="重复豆包号 （2）").check()
                assert await page.get_by_text("没有符合当前筛选条件的账号。").is_visible()
                assert "筛选（2）" in await summary.inner_text()
                await page.fill("#accountSearch", "")
                assert await rows.input_value() == "a"
                await multi.click()
                assert await rows.count() == 2
            finally:
                await browser.close()

    asyncio.run(run())


def test_account_duplicate_filter_checks_all_profiles_and_updates_after_refresh():
    async def run():
        server = Server()
        template = server.accounts[0]
        server.accounts = [
            {**template, "id": f"account_{index:02d}", "name": f"账号{index:02d}", "sequence": index}
            for index in range(1, 22)
        ]
        server.accounts[0].update(name="同名账号", doubao_id="user_123")
        server.accounts[1].update(name="同名账号", doubao_id="user_456")
        server.accounts[2]["doubao_id"] = "  "
        server.accounts[-1].update(name="另一账号", doubao_id=" user_123 ", paused=True)
        async with async_playwright() as pw:
            browser = await launch_chromium(pw)
            try:
                page = await _open_page(browser, server)
                await page.get_by_role("button", name="账号管理").click()
                summary = page.locator("#accountFilters summary")
                duplicate_filter = page.get_by_role("checkbox", name="重复豆包号", exact=False)
                table = page.locator("#accountsTable")
                marks = table.get_by_text("豆包号重复", exact=True)
                await summary.click()
                await page.get_by_role("checkbox", name="重复豆包号 （2）", exact=True).wait_for()
                assert await marks.count() == 2

                await page.fill("#accountSearch", "account_01")
                assert await marks.count() == 1
                await page.fill("#accountSearch", "")
                assert await marks.count() == 2

                await duplicate_filter.click()
                assert await duplicate_filter.is_checked()
                assert await table.locator("tr").count() == 2
                assert await marks.count() == 2
                assert await table.get_by_text("已暂停", exact=True).count() == 1
                paused_filter = page.get_by_role("checkbox", name="暂停使用 （1）")
                await paused_filter.check()
                assert await table.locator(".account-check").input_value() == "account_21"
                await paused_filter.uncheck()

                server.accounts[-1]["doubao_id"] = "user_789"
                await page.locator("#view-accounts").get_by_role("button", name="刷新").click()
                await table.get_by_text("没有符合当前筛选条件的账号。").wait_for()
                assert not await duplicate_filter.is_visible()
                await summary.click()
                assert await page.get_by_role("checkbox", name="重复豆包号 （0）").is_checked()

                await duplicate_filter.click()
                assert not await duplicate_filter.is_checked()
                assert await table.locator("tr").count() == 21
            finally:
                await browser.close()

    asyncio.run(run())
