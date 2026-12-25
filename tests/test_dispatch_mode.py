"""新任务的自动调度与自动执行设置可独立组合。

只验证建单与放行语义，不启动浏览器：用假的 perform 模拟执行阶段。
"""
import asyncio
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app as application
import web_api


CLICK = {"X-Operator-Action": "true"}


def _seed(tmp_path):
    with application.db() as conn:
        conn.execute(
            "INSERT INTO accounts(id,name,note,profile_dir,created_at) VALUES(?,?,?,?,?)",
            ("account_1", "账号一", "", str(tmp_path / "p1"), "2026-01-01T00:00:00+00:00"),
        )


@pytest.fixture
def bridge(tmp_path, monkeypatch):
    monkeypatch.setenv("DOUBAO_TEST_MODE", "1")
    monkeypatch.setattr(application, "DB_PATH", tmp_path / "dispatch.sqlite3")
    application.init_db()
    web_api.recover_interrupted_jobs(application.db)
    _seed(tmp_path)

    started = []
    execution_accounts = []
    execution_entries = []
    closed_accounts = []
    failure_pages = []
    failures = {"remaining": 0, "code": "WORKER_EXCEPTION"}
    completion = {"enabled": False}

    class Page:
        closed = False

        async def goto(self, *_args, **_kwargs):
            pass

        async def wait_for_timeout(self, _milliseconds):
            pass

        def is_closed(self):
            return self.closed

        async def close(self):
            self.closed = True

    class Context:
        pages = []

        async def new_page(self):
            return Page()

    async def fake_perform(ctx, req, assets, target, status, page_url, binding,
                           on_manual_ready=None, confirmation_text="",
                           close_on_success=False, on_review_page=None):
        started.append(req.submit_mode)
        execution_accounts.append(req.account_id)
        execution_entries.append(req._submit_entry)
        if failures["remaining"]:
            failures["remaining"] -= 1
            page = Page()
            failure_pages.append(page)
            await on_review_page(page)
            raise web_api.ReviewNeeded(failures["code"], "模拟执行异常")
        # 每个 TestClient 使用自己的事件循环，阻塞事件必须在当前循环里创建。
        if not completion["enabled"]:
            await asyncio.Event().wait()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"video")
        return {"output": str(target),
                "video_url": "https://example.com/v.mp4",
                "web_page_url": "https://www.doubao.com/chat/x"}

    async def fake_browser(account_id):
        return Context()

    async def fake_close_browser(account_id):
        closed_accounts.append(account_id)

    # facade 会在 mount 时同步 perform，所以先替换再挂载。
    monkeypatch.setattr(web_api, "perform", fake_perform)
    monkeypatch.setattr(web_api, "automatic_step_delay", lambda mode: asyncio.sleep(0))

    def session(*, track_browser_close=False, browser_window_accounts=None):
        """一个挂载 = 一个进程；用 with 才能拿到贯穿多次请求的持久事件循环。

        TestClient 不在上下文里时每个请求各用一个 portal，worker 任务会在请求结束
        后被取消，所以跨请求的“等名额/重启恢复”断言必须走这里。
        """
        app_ = FastAPI()
        web_api.mount_video_api(
            app_, db=application.db, get_account=application.get_account,
            get_job=application.get_job, browser=fake_browser,
            base_dir=tmp_path, downloads_dir=tmp_path / "videos",
            serialize=application.job_row,
            close_browser=fake_close_browser if track_browser_close else None,
            browser_window_accounts=browser_window_accounts,
        )
        return TestClient(app_)

    return {
        "client": session(),
        "session": session,
        "started": started,
        "execution_accounts": execution_accounts,
        "execution_entries": execution_entries,
        "closed_accounts": closed_accounts,
        "failure_pages": failure_pages,
        "failures": failures,
        "completion": completion,
    }


@pytest.mark.parametrize("remaining", [0, 2, 30])
@pytest.mark.parametrize("legacy_override", [False, True])
def test_restart_excludes_original_account_even_with_more_quota(
    bridge, tmp_path, remaining, legacy_override
):
    with bridge["client"] as client:
        with application.db() as conn:
            conn.execute(
                "INSERT INTO accounts(id,name,note,profile_dir,created_at) "
                "VALUES('account_2','second','',?,'2026-01-02T00:00:00+00:00')",
                (str(tmp_path / "p2"),),
            )
            conn.executemany(
                "INSERT INTO account_quota(account_id,day,reserved_seconds,consumed_seconds) "
                "VALUES(?,?,0,?)",
                [("account_1", web_api.local_day(), 30 - remaining),
                 ("account_2", web_api.local_day(), 30)],
            )
        setting = client.put(
            "/api/settings/ignore-quota-check",
            json={"ignore_quota_check": legacy_override},
        )
        assert setting.status_code == 200, setting.text
        created = client.post("/api/v1/videos/generations", json={
            "account_id": "account_1", "prompt": "choose maximum remaining quota",
            "duration": 4, "auto_start": False,
        })
        assert created.status_code == 202, created.text
        job_id = created.json()["id"]
        with application.db() as conn:
            conn.execute("UPDATE jobs SET status='needs_review' WHERE id=?", (job_id,))
        restarted = client.post(f"/api/v1/videos/generations/{job_id}/restart-auto")
        assert restarted.status_code == 200, restarted.text
        state = _wait_status(client, job_id, set(web_api.ACTIVE))
        assert state["account_id"] == "account_2", state
        assert state["web"]["quota_state"] == "reserved", state
        with application.db() as conn:
            quota = web_api.quota_summary(conn, "account_1")
        assert quota["consumed_seconds"] == 30 - remaining
        assert quota["reserved_seconds"] == 0
        with application.db() as conn:
            assert web_api.quota_summary(conn, "account_2")["reserved_seconds"] == 4


def _resume_in_loop(client):
    """像 lifespan 那样在有事件循环处调用启动恢复（否则 create_task 会静默失败）。"""
    async def _call():
        return client.app.state.video_resume_queue()
    return client.portal.call(_call)


def _set_mode(client, mode):
    response = client.put("/api/settings/video-submit-mode", json={"submit_mode": mode})
    assert response.status_code == 200, response.text


def _set_auto_dispatch(client, enabled):
    response = client.put(
        "/api/settings/auto-dispatch",
        json={"auto_dispatch_enabled": enabled},
    )
    assert response.status_code == 200, response.text


def _wait_status(client, job_id, wanted, timeout=10.0):
    deadline = time.time() + timeout
    state = {}
    while time.time() < deadline:
        state = client.get(f"/api/v1/videos/generations/{job_id}").json()
        if state["status"] in wanted:
            return state
        time.sleep(0.01)
    return state


def test_pausing_running_account_prevents_queued_job_from_starting(bridge):
    with bridge["session"]() as client:
        base = "/api/v1/videos/generations"
        client.put("/api/settings/processing-limit", json={"processing_limit": 1}).raise_for_status()
        request = {"account_id": "account_1", "submit_mode": "auto", "auto_start": True}
        first = client.post(base, json={**request, "prompt": "正在执行"}).json()["id"]
        assert _wait_status(client, first, set(web_api.ACTIVE))["status"] in web_api.ACTIVE
        waiting = client.post(base, json={**request, "prompt": "等待名额"}).json()["id"]
        client.post(f"{base}/{first}/pause-account").raise_for_status()
        assert client.get(f"{base}/{first}").json()["status"] in web_api.ACTIVE
        client.post(f"{base}/{first}/cancel?confirm_cancel=true").raise_for_status()
        for _ in range(100):
            job = client.get(f"{base}/{waiting}").json()
            if job["web"]["next_retry_at"]:
                break
            time.sleep(0.01)
        assert job["web"]["next_retry_at"] and job["status"] == "queued"
        assert bridge["execution_accounts"] == ["account_1"]
        assert client.get("/api/settings/processing-limit").json()["active_processing"] == 0


def test_auto_execution_alone_does_not_release_new_jobs(bridge):
    """自动执行不能绕过全局倒计时。"""
    client = bridge["client"]
    _set_mode(client, "auto")

    created = client.post("/api/v1/videos/generations", json={
        "prompt": "自动任务", "duration": 4,
    })
    assert created.status_code == 202, created.text
    job = created.json()

    assert job["status"] == "queued" and not job["web"]["dispatched_at"]
    assert bridge["started"] == []


def test_manual_mode_waits_in_pending_until_dispatched(bridge):
    """关闭自动调度时先待处理；放行后仍保留人工执行方式。"""
    client = bridge["client"]
    _set_mode(client, "manual")
    _set_auto_dispatch(client, False)

    created = client.post("/api/v1/videos/generations", json={
        "prompt": "手动任务", "duration": 4,
    })
    assert created.status_code == 202, created.text
    job = created.json()
    assert job["status"] == "queued"
    assert job["web"]["submit_mode"] == "manual"
    # 没有进入调度：执行阶段一次都没开始。
    time.sleep(0.2)
    assert bridge["started"] == []
    state = client.get(f"/api/v1/videos/generations/{job['id']}").json()
    assert state["status"] == "queued"

    # 操作者点击“进入调度”。
    dispatched = client.post(f"/api/v1/videos/generations/{job['id']}/dispatch")
    assert dispatched.status_code == 200, dispatched.text
    state = _wait_status(client, job["id"], set(web_api.ACTIVE))
    assert state["status"] in web_api.ACTIVE, state
    # 调度与执行方式互不覆盖：放行后仍停在人工发送步骤。
    assert state["web"]["submit_mode"] == "manual"
    assert bridge["started"] == ["manual"]


def test_dispatch_rejects_jobs_already_running(bridge):
    client = bridge["client"]
    _set_mode(client, "manual")
    job = client.post("/api/v1/videos/generations", json={
        "prompt": "重复放行", "duration": 4,
    }).json()

    assert client.post(f"/api/v1/videos/generations/{job['id']}/dispatch").status_code == 200
    _wait_status(client, job["id"], set(web_api.ACTIVE))
    again = client.post(f"/api/v1/videos/generations/{job['id']}/dispatch")
    assert again.status_code == 409


def test_timer_reuses_open_account_after_lowering_window_limit(bridge):
    windows = {"account_2", "retained_window"}
    with bridge["session"](browser_window_accounts=lambda: windows) as client:
        with application.db() as conn:
            conn.execute("INSERT INTO accounts(id,name,profile_dir,created_at,paused) "
                         "VALUES('account_2','账号二','p2','2026-01-02',1)")
        client.put("/api/settings/processing-limit", json={"processing_limit": 1}).raise_for_status()
        queued = client.post("/api/v1/videos/generations", json={
            "prompt": "定时复用账号窗口", "auto_start": False,
        }).json()
        timer_url = "/api/settings/next-task-timer"
        initial = client.patch(timer_url, json={"enabled": True, "interval_seconds": 1}).json()
        timer = client.portal.start_task_soon(client.app.state.video_next_task_timer)
        try:
            for _ in range(60):
                if client.get(timer_url).json()["revision"] > initial["revision"]:
                    break
                time.sleep(0.05)
            else:
                pytest.fail("全局定时未触发")
            waiting = client.get(f"/api/v1/videos/generations/{queued['id']}").json()
            assert not waiting["web"]["dispatched_at"]
            with application.db() as conn:
                conn.execute("UPDATE accounts SET paused=0 WHERE id='account_2'")
            job = _wait_status(client, queued["id"], set(web_api.ACTIVE))
            assert job["account_id"] == "account_2"
            manual = client.post("/api/v1/videos/generations", json={
                "account_id": "account_1", "prompt": "显式手动放行", "auto_start": False,
            }).json()
            client.post(f"/api/v1/videos/generations/{manual['id']}/dispatch", headers=CLICK).raise_for_status()
            assert _wait_status(client, manual["id"], set(web_api.ACTIVE))["account_id"] == "account_1"
        finally:
            timer.cancel()


def test_shared_timer_dispatches_one_per_period_without_panels(bridge):
    path = "/api/settings/next-task-timer"
    with bridge["session"]() as client:
        _set_mode(client, "manual")
        _set_auto_dispatch(client, False)
        client.put("/api/settings/processing-limit", json={"processing_limit": 0})
        assert client.patch(path, json={"interval_seconds": 0}).status_code == 422
        initial = client.patch(path, json={"interval_seconds": 1}).json()
        assert not initial["enabled"] and initial["deadline_ms"] == 0
        enabled = client.patch(path, json={"enabled": True}).json()
        assert enabled == client.patch(path, json={"enabled": True}).json()

    with bridge["session"]() as client:
        assert client.patch(path, json={}).json() == enabled
        loop = client.portal.start_task_soon(client.app.state.video_next_task_timer)
        try:
            # An empty period advances the shared deadline as well.
            for _ in range(60):
                current = client.patch(path, json={}).json()
                if current["revision"] > enabled["revision"]:
                    break
                time.sleep(0.05)
            assert current["deadline_ms"] > enabled["deadline_ms"]
            for index in range(3):
                response = client.post("/api/v1/videos/generations", json={
                    "prompt": f"timer {index}", "account_id": "account_1",
                })
                assert response.status_code == 202

            def released_count():
                with application.db() as conn:
                    return conn.execute(
                        "SELECT COUNT(*) FROM video_web_jobs WHERE dispatched_at<>'' "
                        "AND submit_mode='auto' AND bypass_processing_limit=0"
                    ).fetchone()[0]

            for expected in (1, 2):
                for _ in range(60):
                    if released_count() >= expected:
                        break
                    time.sleep(0.05)
                assert released_count() == expected
            stopped = client.patch(path, json={"enabled": False}).json()
            assert stopped["deadline_ms"] == 0 and stopped["interval_seconds"] == 1
            time.sleep(1.2)
            assert released_count() == 2
        finally:
            loop.cancel()


@pytest.mark.parametrize("keep_account", [True, False])
@pytest.mark.parametrize("enabled", [True, False])
def test_restart_refreshes_only_an_enabled_shared_timer(bridge, keep_account, enabled):
    path = "/api/settings/next-task-timer"
    with bridge["client"] as client:
        job = client.post("/api/v1/videos/generations", json={
            "account_id": "account_1", "prompt": "重跑后重新计时", "auto_start": False,
        }).json()
        before = client.patch(path, json={"enabled": enabled, "interval_seconds": 90}).json()
        restarted_at = int(time.time() * 1000)
        response = client.post(f"/api/v1/videos/generations/{job['id']}/restart-auto",
                               params={"keep_account": keep_account})
        assert response.status_code == 200, response.text
        timer = client.get(path).json()
        if enabled:
            assert timer["revision"] == before["revision"] + 1
            assert restarted_at + 90_000 <= timer["deadline_ms"] <= int(time.time() * 1000) + 90_000
        else:
            assert timer == before
        rejected = client.post("/api/v1/videos/generations/missing/restart-auto")
        assert rejected.status_code == 404
        assert client.get(path).json() == timer


def test_global_timer_skips_full_processing_queue(bridge, tmp_path):
    path = "/api/settings/next-task-timer"
    with application.db() as conn:
        conn.execute(
            "INSERT INTO accounts(id,name,note,profile_dir,created_at) VALUES(?,?,?,?,?)",
            ("account_2", "账号二", "", str(tmp_path / "p2"), "2026-01-02"),
        )
    with bridge["session"]() as client:
        client.put("/api/settings/processing-limit", json={"processing_limit": 1})
        current = client.post("/api/v1/videos/generations", json={
            "account_id": "account_1", "prompt": "占用唯一名额", "auto_start": True,
        }).json()
        _wait_status(client, current["id"], set(web_api.ACTIVE))
        waiting = client.post("/api/v1/videos/generations", json={
            "account_id": "account_1", "prompt": "已经手动放行，等待同一账号",
        }).json()
        assert client.post(f"/api/v1/videos/generations/{waiting['id']}/dispatch").status_code == 200
        next_job = client.post("/api/v1/videos/generations", json={
            "account_id": "account_2", "prompt": "等待全局倒计时",
        }).json()
        enabled = client.patch(path, json={"enabled": True, "interval_seconds": 1}).json()
        loop = client.portal.start_task_soon(client.app.state.video_next_task_timer)
        try:
            for _ in range(60):
                timer = client.patch(path, json={}).json()
                if timer["revision"] >= enabled["revision"] + 2:
                    break
                time.sleep(0.05)
            assert timer["revision"] >= enabled["revision"] + 2
            untouched = client.get(f"/api/v1/videos/generations/{next_job['id']}").json()
            ordinary = client.get(f"/api/v1/videos/generations/{waiting['id']}").json()
            assert untouched["status"] == "queued"
            assert not untouched["web"]["dispatched_at"]
            assert ordinary["web"]["submit_mode"] == "manual"
            assert not ordinary["web"]["bypass_processing_limit"]

            client.put("/api/settings/processing-limit", json={"processing_limit": 2})
            started = _wait_status(client, next_job["id"], set(web_api.ACTIVE), timeout=4)
            assert started["status"] in web_api.ACTIVE
            assert started["web"]["submit_mode"] == "auto"
            assert not started["web"]["bypass_processing_limit"]
            assert client.get("/api/v1/videos/queue/status").json()["processing"] == 2
        finally:
            loop.cancel()


def test_dispatch_next_starts_oldest_other_pending_job(bridge):
    """网页面板的“下一个任务”只放行最早待处理任务，并复用原调度流程。"""
    with bridge["session"]() as client:
        _set_mode(client, "manual")
        current = client.post("/api/v1/videos/generations", json={
            "prompt": "当前任务", "duration": 4,
        }).json()
        next_job = client.post("/api/v1/videos/generations", json={
            "account_id": "account_1", "prompt": "下一个任务", "duration": 4,
        }).json()

        response = client.post(
            f"/api/v1/videos/generations/{current['id']}/dispatch-next", headers=CLICK
        )
        assert response.status_code == 200, response.text
        assert response.json()["job_id"] == next_job["id"]
        untouched = client.get(
            f"/api/v1/videos/generations/{current['id']}"
        ).json()
        started = _wait_status(client, next_job["id"], set(web_api.ACTIVE))
        assert untouched["status"] == "queued"
        assert not untouched["web"]["dispatched_at"]
        assert started["status"] in web_api.ACTIVE
        assert started["account_id"] == "account_1"
        assert started["web"]["submit_mode"] == "auto"
        assert bridge["started"] == ["auto"]
        assert untouched["web"]["submit_mode"] == "manual"


@pytest.mark.parametrize("clicked", [False, True], ids=["program", "click"])
@pytest.mark.parametrize("action", ["dispatch", "prepare-manual", "dispatch-next",
                                    "restart-auto", "restart-auto?keep_account=true"])
def test_processing_exemption_depends_on_action_source(bridge, tmp_path, action, clicked):
    with application.db() as conn:
        conn.execute(
            "INSERT INTO accounts(id,name,note,profile_dir,created_at) VALUES(?,?,?,?,?)",
            ("account_2", "账号二", "", str(tmp_path / "p2"), "2026-01-02"),
        )
    with bridge["session"]() as client:
        _set_mode(client, "auto")
        base = "/api/v1/videos/generations"
        client.put("/api/settings/processing-limit", json={"processing_limit": 1}).raise_for_status()
        blocker = client.post(base, json={
            "account_id": "account_1", "prompt": "占用名额", "auto_start": True,
        }).json()["id"]
        assert _wait_status(client, blocker, set(web_api.ACTIVE))["status"] in web_api.ACTIVE
        job = client.post(base, json={
            "prompt": "测试操作来源", "account_id": None if action == "restart-auto" else "account_2",
        }).json()["id"]
        target = blocker if action == "dispatch-next" else job
        client.post(f"{base}/{target}/{action}", headers=CLICK if clicked else {}).raise_for_status()
        if not clicked:
            waiting = client.get(f"{base}/{job}").json()
            assert waiting["status"] == "queued" and waiting["web"]["dispatched_at"]
            assert bridge["execution_accounts"] == ["account_1"]
            client.post(f"{base}/{blocker}/cancel?confirm_cancel=true").raise_for_status()
        state = _wait_status(client, job, set(web_api.ACTIVE))
        assert state["status"] in web_api.ACTIVE
        assert bool(state["web"]["bypass_processing_limit"]) == clicked
        assert bridge["started"] == ["auto", "manual" if action == "prepare-manual" else "auto"]
        assert client.get("/api/v1/videos/queue/status").json()["processing"] == (2 if clicked else 1)


@pytest.mark.parametrize("mode", ["manual", "auto"])
def test_dispatch_next_bypasses_full_limit_and_ordinary_waiters(bridge, tmp_path, mode):
    with application.db() as conn:
        conn.executemany(
            "INSERT INTO accounts(id,name,note,profile_dir,created_at) VALUES(?,?,?,?,?)",
            [(f"account_{i}", f"账号{i}", "", str(tmp_path / f"p{i}"), f"2026-01-0{i}")
             for i in (2, 3)],
        )
    with bridge["session"]() as client:
        _set_mode(client, mode)
        _set_auto_dispatch(client, False)
        client.put("/api/settings/processing-limit", json={"processing_limit": 1})
        current = client.post("/api/v1/videos/generations", json={
            "account_id": "account_1", "prompt": "当前任务", "auto_start": True,
        }).json()
        assert _wait_status(client, current["id"], set(web_api.ACTIVE))["status"] in web_api.ACTIVE
        ordinary = client.post("/api/v1/videos/generations", json={
            "account_id": "account_2", "prompt": "普通调度仍等名额",
        }).json()
        assert client.post(
            f"/api/v1/videos/generations/{ordinary['id']}/dispatch"
        ).status_code == 200
        next_job = client.post("/api/v1/videos/generations", json={
            "prompt": "手动下一个自动分配账号",
        }).json()
        response = client.post(f"/api/v1/videos/generations/{current['id']}/dispatch-next", headers=CLICK)
        assert response.status_code == 200, response.text
        assert response.json()["job_id"] == ordinary["id"]
        state = _wait_status(client, ordinary["id"], set(web_api.ACTIVE))
        assert state["status"] in web_api.ACTIVE
        assert state["account_id"] == "account_2"
        assert bridge["started"] == [mode, "auto"]
        assert state["web"]["submit_mode"] == "auto"
        assert client.get(
            f"/api/v1/videos/generations/{next_job['id']}"
        ).json()["status"] == "queued"
        queue = client.get("/api/v1/videos/queue/status").json()
        assert queue["processing"] == 2
        assert queue["processing_limit"] == 1


@pytest.mark.parametrize("action", ["recall", "send-confirmation?confirm_send=true"])
def test_program_cannot_resume_manual_handoff_at_full_capacity(bridge, tmp_path, action):
    with application.db() as conn:
        conn.execute(
            "INSERT INTO accounts(id,name,note,profile_dir,created_at) VALUES(?,?,?,?,?)",
            ("account_2", "账号二", "", str(tmp_path / "p2"), "2026-01-02"),
        )
    with bridge["session"]() as client:
        base = "/api/v1/videos/generations"
        client.put("/api/settings/processing-limit", json={"processing_limit": 1}).raise_for_status()
        blocker = client.post(base, json={
            "account_id": "account_1", "prompt": "占用名额", "auto_start": True,
        }).json()["id"]
        assert _wait_status(client, blocker, set(web_api.ACTIVE))["status"] in web_api.ACTIVE
        job = client.post(base, json={"account_id": "account_2", "prompt": "前次人工放行"}).json()["id"]
        with application.db() as conn:
            conn.execute("UPDATE jobs SET status='needs_review' WHERE id=?", (job,))
            conn.execute("UPDATE video_web_jobs SET bypass_processing_limit=1,web_page_url=? WHERE job_id=?",
                         ("https://www.doubao.com/chat/original", job))
        response = client.post(f"{base}/{job}/{action}")
        assert response.status_code == 409 and "全局并发已满" in response.json()["detail"]
        assert client.get(f"{base}/{job}").json()["status"] == "needs_review"
        assert client.get("/api/v1/videos/queue/status").json()["processing"] == 1


def test_next_button_promotes_auto_dispatched_workers_at_full_limit(bridge, tmp_path):
    with application.db() as conn:
        conn.executemany(
            "INSERT INTO accounts(id,name,note,profile_dir,created_at) VALUES(?,?,?,?,?)",
            [(f"account_{i}", f"账号{i}", "", str(tmp_path / f"p{i}"), f"2026-01-0{i}")
             for i in (2, 3)],
        )
    with bridge["session"]() as client:
        _set_mode(client, "auto")
        _set_auto_dispatch(client, True)
        client.put("/api/settings/processing-limit", json={"processing_limit": 1})
        current = client.post("/api/v1/videos/generations", json={
            "account_id": "account_1", "prompt": "已满并发", "auto_start": True,
        }).json()
        assert _wait_status(client, current["id"], set(web_api.ACTIVE))["status"] in web_api.ACTIVE
        token = "full-limit-task-binding-" + "a" * 32
        with application.db() as conn:
            conn.execute(
                "UPDATE video_web_jobs SET extension_binding_token=? WHERE job_id=?",
                (token, current["id"]),
            )
        for i in (2, 3):
            waiting = client.post("/api/v1/videos/generations", json={
                "account_id": f"account_{i}", "prompt": f"已自动放行但等待名额{i}", "auto_start": True,
            }).json()
            worker = client.app.state.video_pending[waiting["id"]]
            state = client.get(f"/api/v1/videos/generations/{waiting['id']}").json()
            assert state["status"] == "queued"
            assert state["web"]["dispatched_at"]
            resolved = client.get(
                "/api/v1/extension/tasks/resolve", params={"binding_token": token}
            ).json()
            control = next(c for c in resolved["manual_controls"] if c["key"] == "next_task")
            assert control["enabled"] is True
            assert resolved["next_task_job_id"] == waiting["id"]
            response = client.post(f"/api/v1/videos/generations/{current['id']}/dispatch-next", headers=CLICK)
            assert response.status_code == 200, response.text
            assert response.json()["job_id"] == waiting["id"]
            state = _wait_status(client, waiting["id"], set(web_api.ACTIVE))
            assert state["status"] in web_api.ACTIVE
            assert client.app.state.video_pending[waiting["id"]] is worker
            assert client.get("/api/v1/videos/queue/status").json()["processing"] == i
        assert bridge["execution_accounts"] == ["account_1", "account_2", "account_3"]


@pytest.mark.parametrize("action", ["dispatch-next", "restart-same-account"])
def test_manual_dispatch_waits_for_same_account_then_bypasses_limit(bridge, tmp_path, action):
    with application.db() as conn:
        conn.execute(
            "INSERT INTO accounts(id,name,note,profile_dir,created_at) VALUES(?,?,?,?,?)",
            ("account_2", "账号二", "", str(tmp_path / "p2"), "2026-01-02"),
        )
    with bridge["session"]() as client:
        _set_mode(client, "auto")
        _set_auto_dispatch(client, False)
        client.put("/api/settings/processing-limit", json={"processing_limit": 1})
        current = client.post("/api/v1/videos/generations", json={
            "account_id": "account_1", "prompt": "当前任务", "auto_start": True,
        }).json()
        assert _wait_status(client, current["id"], set(web_api.ACTIVE))["status"] in web_api.ACTIVE
        waiting = client.post("/api/v1/videos/generations", json={
            "account_id": "account_1", "prompt": "同账号等待",
        }).json()

        def dispatch(job):
            if action == "dispatch-next":
                response = client.post(f"/api/v1/videos/generations/{current['id']}/dispatch-next", headers=CLICK)
                assert response.json()["job_id"] == job["id"]
            else:
                response = client.post(f"/api/v1/videos/generations/{job['id']}/restart-auto?keep_account=true", headers=CLICK)
                assert response.json()["id"] == job["id"]
            assert response.status_code == 200, response.text

        dispatch(waiting)
        assert client.get(
            f"/api/v1/videos/generations/{waiting['id']}"
        ).json()["status"] == "queued"
        assert bridge["started"] == ["auto"]
        other = client.post("/api/v1/videos/generations", json={
            "account_id": "account_2", "prompt": "另一账号手动超出上限",
        }).json()
        dispatch(other)
        assert _wait_status(client, other["id"], set(web_api.ACTIVE))["status"] in web_api.ACTIVE
        assert client.post(
            f"/api/v1/videos/generations/{current['id']}/cancel?confirm_cancel=true"
        ).status_code == 200
        state = _wait_status(client, waiting["id"], set(web_api.ACTIVE))
        assert state["status"] in web_api.ACTIVE
        assert state["account_id"] == "account_1"
        assert client.get("/api/v1/videos/queue/status").json()["processing"] == 2


@pytest.mark.parametrize("resume", [False, True], ids=["redispatch", "resume"])
def test_automatic_redispatch_waits_after_manual_allocation_deferral(bridge, tmp_path, resume):
    with application.db() as conn:
        conn.execute(
            "INSERT INTO accounts(id,name,note,profile_dir,created_at) VALUES(?,?,?,?,?)",
            ("account_2", "账号二", "", str(tmp_path / "p2"), "2026-01-02"),
        )
    with bridge["session"]() as client:
        _set_mode(client, "manual")
        _set_auto_dispatch(client, False)
        client.put("/api/settings/processing-limit", json={"processing_limit": 1})
        current = client.post("/api/v1/videos/generations", json={
            "account_id": "account_1", "prompt": "当前任务", "auto_start": True,
        }).json()
        assert _wait_status(client, current["id"], set(web_api.ACTIVE))["status"] in web_api.ACTIVE
        next_job = client.post("/api/v1/videos/generations", json={"prompt": "稍后自动重派"}).json()
        with application.db() as conn:
            conn.execute("UPDATE accounts SET paused=1")
        response = client.post(f"/api/v1/videos/generations/{current['id']}/dispatch-next", headers=CLICK)
        assert response.status_code == 200, response.text
        deadline = time.time() + 5
        while time.time() < deadline:
            state = client.get(f"/api/v1/videos/generations/{next_job['id']}").json()
            if state["web"]["next_retry_at"]:
                break
            time.sleep(0.01)
        assert state["web"]["next_retry_at"]
        assert state["account_id"] is None
        assert state["web"]["submit_mode"] == "auto"
        with application.db() as conn:
            conn.execute("UPDATE accounts SET paused=0")
            conn.execute("UPDATE video_web_jobs SET next_retry_at='' WHERE job_id=?", (next_job["id"],))
            # Older versions persisted the operator exemption across worker restarts.
            conn.execute("UPDATE video_web_jobs SET bypass_processing_limit=1 WHERE job_id=?", (next_job["id"],))

        async def redispatch():
            return client.app.state.video_redispatch()

        assert (_resume_in_loop(client) if resume else client.portal.call(redispatch)) == 1
        waiting = client.get(f"/api/v1/videos/generations/{next_job['id']}").json()
        assert waiting["status"] == "queued"
        assert not waiting["web"]["bypass_processing_limit"]
        assert bridge["started"] == ["manual"]
        client.put("/api/settings/processing-limit", json={"processing_limit": 2}).raise_for_status()
        state = _wait_status(client, next_job["id"], set(web_api.ACTIVE))
        assert state["status"] in web_api.ACTIVE
        assert state["account_id"] == "account_2"
        assert state["web"]["submit_mode"] == "auto"
        assert bridge["started"] == ["manual", "auto"]
        assert client.get("/api/v1/videos/queue/status").json()["processing"] == 2
        assert client.post(
            f"/api/v1/videos/generations/{next_job['id']}/cancel?confirm_cancel=true"
        ).status_code == 200
        assert client.post(
            f"/api/v1/videos/generations/{next_job['id']}/reset?confirm_reset=true"
        ).status_code == 200
        with application.db() as conn:
            assert conn.execute(
                "SELECT bypass_processing_limit FROM video_web_jobs WHERE job_id=?",
                (next_job["id"],),
            ).fetchone()[0] == 0


def test_setting_default_is_manual_and_persists(bridge):
    """新库的自动调度与自动执行默认均关闭，且可分别持久化。"""
    client = bridge["client"]
    assert client.get("/api/settings/video-submit-mode").json()["submit_mode"] == "manual"
    assert client.get("/api/settings/auto-dispatch").json()["auto_dispatch_enabled"] is False
    _set_mode(client, "auto")
    _set_auto_dispatch(client, True)
    assert client.get("/api/settings/video-submit-mode").json()["submit_mode"] == "auto"
    assert client.get("/api/settings/auto-dispatch").json()["auto_dispatch_enabled"] is True
    assert client.get("/api/settings/next-task-timer").json()["enabled"] is True


@pytest.mark.parametrize("mode", ["manual", "auto"])
def test_queued_jobs_use_the_saved_submit_entry_when_they_start(bridge, mode):
    settings_url = "/api/settings/video-submit-entry"
    with bridge["client"] as client:
        assert client.get(settings_url).json() == {"submit_entry": "home"}
        _set_mode(client, mode)
        created = client.post("/api/v1/videos/generations", json={
            "prompt": "切换提交入口前建单",
        })
        assert created.status_code == 202, created.text
        job_id = created.json()["id"]
        saved = client.put(settings_url, json={"submit_entry": "ai_creation"})
        assert saved.status_code == 200, saved.text
        assert saved.json() == {"submit_entry": "ai_creation"}
        assert client.put(settings_url, json={"submit_entry": "unknown"}).status_code == 422

    bridge["completion"]["enabled"] = True
    with bridge["session"]() as client:
        assert client.get(settings_url).json() == saved.json()
        dispatched = client.post(f"/api/v1/videos/generations/{job_id}/dispatch")
        assert dispatched.status_code == 200, dispatched.text
        state = _wait_status(client, job_id, {"downloaded"})
        assert state["status"] == "downloaded", state
        assert bridge["started"] == [mode]
        assert bridge["execution_entries"] == ["ai_creation"]

        saved = client.put(settings_url, json={"submit_entry": "home"})
        assert saved.status_code == 200, saved.text
        assert client.get(settings_url).json() == {"submit_entry": "home"}


def test_browser_zoom_setting_defaults_validates_and_persists(bridge):
    path = "/api/settings/browser-zoom"
    with bridge["client"] as client:
        assert client.get(path).json() == {"zoom_percent": 75}
        assert client.put(path, json={"zoom_percent": 90}).json() == {"zoom_percent": 90}
        for invalid in (24, 501, 75.5, True, "90"):
            assert client.put(path, json={"zoom_percent": invalid}).status_code == 422

    with bridge["session"]() as client:
        assert client.get(path).json() == {"zoom_percent": 90}


def test_auto_dispatch_interval_defaults_and_persists(bridge):
    client = bridge["client"]
    assert client.get("/api/settings/auto-dispatch-interval").json() == {
        "auto_dispatch_interval_seconds": 60,
    }

    updated = client.put(
        "/api/settings/auto-dispatch-interval",
        json={"auto_dispatch_interval_seconds": 12},
    )
    assert updated.status_code == 200
    assert updated.json() == {"auto_dispatch_interval_seconds": 12}
    assert client.get("/api/settings/auto-dispatch-interval").json() == {
        "auto_dispatch_interval_seconds": 12,
    }
    assert client.put(
        "/api/settings/auto-dispatch-interval",
        json={"auto_dispatch_interval_seconds": 0},
    ).status_code == 422


def test_scheduled_dispatch_setting_defaults_and_persists(bridge):
    client = bridge["client"]
    assert client.get("/api/settings/scheduled-dispatch").json() == {
        "scheduled_dispatch_enabled": False,
        "scheduled_dispatch_time": "02:00",
        "scheduled_dispatch_last_date": "",
    }

    updated = client.put(
        "/api/settings/scheduled-dispatch",
        json={
            "scheduled_dispatch_enabled": True,
            "scheduled_dispatch_time": "03:15",
        },
    )
    assert updated.status_code == 200
    assert updated.json()["scheduled_dispatch_enabled"] is True
    assert updated.json()["scheduled_dispatch_time"] == "03:15"
    assert client.put(
        "/api/settings/scheduled-dispatch",
        json={
            "scheduled_dispatch_enabled": True,
            "scheduled_dispatch_time": "25:00",
        },
    ).status_code == 422


def test_scheduled_dispatch_releases_pending_jobs_once_per_local_day(bridge, tmp_path):
    with application.db() as conn:
        conn.execute(
            "INSERT INTO accounts(id,name,note,profile_dir,created_at) VALUES(?,?,?,?,?)",
            ("account_2", "账号二", "", str(tmp_path / "p2"), "2026-01-02"),
        )
    with bridge["session"]() as client:
        _set_mode(client, "auto")
        _set_auto_dispatch(client, False)
        client.put("/api/settings/processing-limit", json={"processing_limit": 1})
        first = client.post("/api/v1/videos/generations", json={
            "prompt": "凌晨批量任务一", "duration": 4, "account_id": "account_1",
        }).json()
        second = client.post("/api/v1/videos/generations", json={
            "prompt": "凌晨批量任务二", "duration": 4, "account_id": "account_2",
        }).json()
        setting = client.put(
            "/api/settings/scheduled-dispatch",
            json={
                "scheduled_dispatch_enabled": True,
                "scheduled_dispatch_time": "02:00",
            },
        ).json()

        async def run_at(value):
            return client.app.state.video_run_scheduled_dispatch(value)

        zone = timezone(timedelta(hours=8))
        previous_date = setting["scheduled_dispatch_last_date"] or "2026-11-06"
        run_date = datetime.strptime(previous_date, "%Y-%m-%d").date() + timedelta(days=1)
        assert client.portal.call(
            run_at, datetime.combine(run_date, datetime.min.time(), zone).replace(
                hour=1, minute=59
            )
        ) == 0
        assert client.portal.call(
            run_at, datetime.combine(run_date, datetime.min.time(), zone).replace(
                hour=2
            )
        ) == 2
        jobs = [client.get(f"/api/v1/videos/generations/{job['id']}").json()
                for job in (first, second)]
        assert all(job["web"]["dispatched_at"] for job in jobs)
        running, = [job for job in jobs if job["status"] in web_api.ACTIVE]
        waiting, = [job for job in jobs if job["status"] == "queued"]
        assert bridge["execution_accounts"] == [running["account_id"]]
        assert client.post(
            f"/api/v1/videos/generations/{running['id']}/cancel?confirm_cancel=true"
        ).status_code == 200
        assert _wait_status(client, waiting["id"], set(web_api.ACTIVE))["status"] in web_api.ACTIVE

        late = client.post("/api/v1/videos/generations", json={
            "prompt": "当天触发后新来的任务", "duration": 4,
        }).json()
        assert client.portal.call(
            run_at, datetime.combine(run_date, datetime.min.time(), zone).replace(
                hour=23
            )
        ) == 0
        assert not client.get(
            f"/api/v1/videos/generations/{late['id']}"
        ).json()["web"]["dispatched_at"]
        assert client.portal.call(
            run_at,
            datetime.combine(
                run_date + timedelta(days=1), datetime.min.time(), zone
            ).replace(hour=2, minute=1),
        ) == 1
        assert client.get(
            f"/api/v1/videos/generations/{late['id']}"
        ).json()["web"]["dispatched_at"]


def test_auto_switch_on_exception_setting_defaults_off_and_persists(bridge):
    client = bridge["client"]
    assert client.get("/api/settings/auto-switch-on-exception").json() == {
        "auto_switch_on_exception": False,
    }
    updated = client.put(
        "/api/settings/auto-switch-on-exception",
        json={"auto_switch_on_exception": True},
    )
    assert updated.status_code == 200
    assert updated.json() == {"auto_switch_on_exception": True}
    assert client.get("/api/settings/auto-switch-on-exception").json() == {
        "auto_switch_on_exception": True,
    }


def test_worker_failure_stays_for_human_review_with_legacy_claude_setting(bridge, monkeypatch):
    monkeypatch.setenv("DOUBAO_AGENT_ENABLED", "1")
    monkeypatch.setenv("DOUBAO_BROWSER_IDLE_CLOSE_SECONDS", "0")
    with application.db() as conn:
        conn.execute(
            "INSERT INTO local_settings(key,value) VALUES('claude_recovery_enabled','1')"
        )
    bridge["failures"]["remaining"] = 1
    with bridge["session"](track_browser_close=True) as client:
        assert client.get("/api/settings/claude-recovery").status_code == 404
        assert client.put(
            "/api/settings/claude-recovery", json={"claude_recovery_enabled": True}
        ).status_code == 404
        assert client.post("/api/internal/agent-recovery/tool", json={}).status_code == 404
        assert not hasattr(client.app.state, "video_recovery_service")
        assert not hasattr(client.app.state, "video_resume_recovery")
        _set_mode(client, "auto")
        _set_auto_dispatch(client, True)
        created = client.post("/api/v1/videos/generations", json={
            "prompt": "异常后等待人工复查", "duration": 4, "auto_start": True,
        })
        assert created.status_code == 202, created.text
        state = _wait_status(client, created.json()["id"], {"needs_review"})
        assert state["status"] == "needs_review", state
        assert state["web"]["error_code"] == "WORKER_EXCEPTION"
        assert state["web"]["quota_state"] == "released"
        assert "recovery" not in state
        assert bridge["execution_accounts"] == ["account_1"]
        assert not client.app.state.video_idle_close_tasks
        assert bridge["closed_accounts"] == []
        assert not bridge["failure_pages"][0].is_closed()


def test_worker_exception_reselects_largest_quota_account_and_restarts_once(bridge, tmp_path):
    with application.db() as conn:
        conn.execute(
            "INSERT INTO accounts(id,name,note,profile_dir,created_at) VALUES(?,?,?,?,?)",
            (
                "account_2",
                "账号二",
                "",
                str(tmp_path / "p2"),
                "2026-01-02T00:00:00+00:00",
            ),
        )

    bridge["failures"]["remaining"] = 1
    bridge["completion"]["enabled"] = True
    with bridge["session"](track_browser_close=True) as client:
        _set_mode(client, "auto")
        _set_auto_dispatch(client, True)
        client.put(
            "/api/settings/auto-switch-on-exception",
            json={"auto_switch_on_exception": True},
        )
        timer_path = "/api/settings/next-task-timer"
        timer_before = client.get(timer_path).json()
        created = client.post(
            "/api/v1/videos/generations",
            json={"prompt": "异常后换号", "duration": 4, "auto_start": True},
        )
        assert created.status_code == 202, created.text

        state = _wait_status(client, created.json()["id"], {"downloaded"})

        assert client.get(timer_path).json()["revision"] == timer_before["revision"] + 1
        assert bridge["execution_accounts"][:2] == ["account_1", "account_2"]
        assert bridge["started"][:2] == ["auto", "auto"]
        assert state["account_id"] == "account_2"
        assert state["status"] == "downloaded"
        assert state["web"]["submit_mode"] == "auto"
        events = client.get(f"/api/v1/videos/generations/{state['id']}/events").json()
        assert any("已自动换号并重新执行" in event["message"] for event in events)
        assert bridge["closed_accounts"] == ["account_2"]
        assert not bridge["failure_pages"][0].is_closed()


@pytest.mark.parametrize(("source", "failure", "outcome"), [
    ("worker", "DETAIL_SAVE_NOT_FOUND", "success"),
    ("worker", "WAIT_TIMEOUT", "success"),
    ("worker", "RESULT_URL_NOT_FOUND", "save_failed"),
    ("worker", "DETAIL_SAVE_FAILED", "different_chat"),
    ("recall", "DETAIL_SAVE_FAILED", "success"),
    ("recall", "DETAIL_SAVE_FAILED", "save_failed"),
])
def test_download_recovery_uses_original_result_once(bridge, monkeypatch, source, failure, outcome):
    url = "https://www.doubao.com/chat/recover-download"
    submitted = []
    downloads = []
    bound_page = None

    async def fail_after_submit(ctx, req, assets, target, status, page_url, binding, **callbacks):
        nonlocal bound_page
        submitted.append(req.account_id)
        bound_page = await ctx.new_page()
        await callbacks["on_review_page"](bound_page)
        await binding(1)
        await page_url(url)
        await status("generating", "任务已提交")
        raise web_api.ReviewNeeded(failure, "首次下载未完成")

    async def read_result(page):
        live_url = url + "-other" if outcome == "different_chat" else url
        return {"url": live_url, "videoCards": 2, "videoUrls": [], "text": "",
                "runningLast": False, "awaitingConfirm": False, "failed": False}

    async def download(page, known_urls, target, *, card_index, allow_known):
        downloads.append((page, card_index, allow_known))
        if (source == "recall" and len(downloads) == 1) or outcome == "save_failed":
            raise web_api.ReviewNeeded(failure, "保存失败")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"video")
        return {"output": str(target), "video_url": url + "/video"}

    monkeypatch.setattr(web_api, "perform", fail_after_submit)
    monkeypatch.setattr(web_api, "read_state", read_result)
    monkeypatch.setattr(web_api, "download_result_video", download)
    with bridge["session"]() as client:
        client.put("/api/settings/auto-switch-on-exception", json={"auto_switch_on_exception": True}).raise_for_status()
        created = client.post("/api/v1/videos/generations", json={
            "account_id": "account_1", "prompt": "下载恢复", "duration": 4, "auto_start": False,
            "submit_mode": "auto",
        })
        created.raise_for_status()
        job_id = created.json()["id"]
        endpoint = f"/api/v1/videos/generations/{job_id}"
        if source == "recall":
            with application.db() as conn:
                conn.execute("UPDATE jobs SET status='needs_review' WHERE id=?", (job_id,))
                conn.execute("UPDATE video_web_jobs SET web_page_url=?,result_card_index=1 WHERE job_id=?",
                             (url, job_id))
            state = client.post(endpoint + "/download-result?confirm_review=true").json()
        else:
            client.post(endpoint + "/dispatch").raise_for_status()
            state = _wait_status(client, job_id, {"downloaded", "needs_review"})
        assert state["status"] == ("downloaded" if outcome == "success" else "needs_review"), state
        assert state["account_id"] == "account_1"
        assert state["web"]["recall_state"] == ""
        assert state["web"]["operator_takeover"] == 0
        assert submitted == (["account_1"] if source == "worker" else [])
        page = bound_page if source == "worker" else downloads[0][0]
        if outcome == "different_chat":
            assert not downloads
        else:
            assert downloads == [(page, 1, True)] * (1 if source == "worker" else 2)
        events = client.get(endpoint + "/events").json()
        assert sum("自动恢复原任务流程" in event["message"] for event in events) == 1
        assert state["quota"]["consumed_seconds"] == (4 if outcome == "success" else 0)
        if outcome == "success":
            assert state["video_path"] and state["web"]["quota_state"] == "consumed"
            assert state["web"]["result_source"] == "bound_web_recall"
        else:
            expected_error = "RESULT_BINDING_MISSING" if outcome == "different_chat" else failure
            assert state["web"]["error_code"] == expected_error and not state["video_path"]
            assert state["web"]["web_page_url"] == url
            assert not page.is_closed()


@pytest.mark.parametrize("source", ["worker", "recall"])
@pytest.mark.parametrize("replacement_available", [True, False])
def test_daily_quota_exhaustion_requeues_on_another_account(
    bridge, tmp_path, monkeypatch, source, replacement_available,
):
    if replacement_available:
        with application.db() as conn:
            conn.execute(
                "INSERT INTO accounts(id,name,note,profile_dir,created_at) "
                "VALUES('account_2','second','',?,'2026-01-02T00:00:00+00:00')",
                (str(tmp_path / "p2"),),
            )
    bridge["completion"]["enabled"] = True
    url = "https://www.doubao.com/chat/quota-exhausted"
    if source == "recall":
        async def read_quota_page(_page):
            return {"dailyQuotaExhausted": True, "videoCards": 0, "url": url}

        monkeypatch.setattr(web_api, "read_state", read_quota_page)
    else:
        bridge["failures"].update(remaining=1, code=web_api.DAILY_QUOTA_EXHAUSTED)

    with bridge["session"](track_browser_close=True) as client:
        assert client.get("/api/settings/auto-switch-on-exception").json() == {
            "auto_switch_on_exception": False,
        }
        created = client.post("/api/v1/videos/generations", json={
            "account_id": "account_1", "prompt": "网页报告免费额度用完",
            "duration": 4, "submit_mode": "manual" if source == "recall" else "auto",
            "auto_start": False,
        })
        assert created.status_code == 202, created.text
        job_id = created.json()["id"]
        endpoint = f"/api/v1/videos/generations/{job_id}"
        if source == "recall":
            with application.db() as conn:
                conn.execute("UPDATE jobs SET status='needs_review' WHERE id=?", (job_id,))
                conn.execute("UPDATE video_web_jobs SET web_page_url=? WHERE job_id=?", (url, job_id))
        started = client.post(endpoint + ("/recall" if source == "recall" else "/dispatch"))
        assert started.status_code == 200, started.text

        if replacement_available:
            state = _wait_status(client, job_id, {"downloaded"})
            assert state["status"] == "downloaded", state
            assert state["account_id"] == "account_2"
        else:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                state = client.get(endpoint).json()
                if state["web"]["next_retry_at"]:
                    break
                time.sleep(0.02)
            assert state["status"] == "queued" and state["web"]["next_retry_at"], state
            assert state["account_id"] is None
            assert state["web"]["dispatched_at"]
        assert state["web"]["submit_mode"] == "auto"
        assert state["web"]["excluded_account_id"] == "account_1"
        events = [event["message"] for event in client.get(endpoint + "/events").json()]
        cleaned = next(i for i, message in enumerate(events) if "已清理账号" in message)
        restarted = next(i for i, message in enumerate(events) if "解除原账号" in message)
        assert cleaned < restarted

    expected_accounts = ["account_1"] if source == "worker" else []
    if replacement_available:
        expected_accounts.append("account_2")
    assert bridge["execution_accounts"] == expected_accounts
    assert bridge["closed_accounts"][0] == "account_1"
    with application.db() as conn:
        quota = web_api.quota_summary(conn, "account_1")
        assert quota["remaining_seconds"] == 3
        assert quota["reserved_seconds"] == 0
        assert quota["manually_exhausted"] is False
        assert conn.execute("SELECT paused FROM accounts WHERE id='account_1'").fetchone()[0] == 0


def test_task_acceptance_switch_rejects_only_new_tasks(bridge):
    client = bridge["client"]
    assert client.get("/api/settings/task-acceptance").json() == {
        "accepting_tasks": True,
    }

    stopped = client.put(
        "/api/settings/task-acceptance",
        json={"accepting_tasks": False},
    )
    assert stopped.status_code == 200
    rejected = client.post("/api/v1/videos/generations", json={
        "prompt": "不应接收的新任务", "duration": 4,
    })
    assert rejected.status_code == 503
    assert rejected.json()["detail"] == "本机当前已停止接受新任务"
    multipart_rejected = client.post(
        "/api/v1/videos",
        data={"prompt": "multipart 新任务"},
    )
    assert multipart_rejected.status_code == 503

    resumed = client.put(
        "/api/settings/task-acceptance",
        json={"accepting_tasks": True},
    )
    assert resumed.json() == {"accepting_tasks": True}
    accepted = client.post("/api/v1/videos/generations", json={
        "prompt": "恢复后接收的任务", "duration": 4, "auto_start": False,
    })
    assert accepted.status_code == 202


def test_timer_enabled_still_queues_manual_job_at_creation(bridge):
    client = bridge["client"]
    _set_mode(client, "manual")
    _set_auto_dispatch(client, True)

    created = client.post("/api/v1/videos/generations", json={
        "prompt": "自动调度但人工发送", "duration": 4,
    })
    assert created.status_code == 202, created.text
    state = created.json()
    assert state["status"] == "queued" and not state["web"]["dispatched_at"]
    assert state["web"]["submit_mode"] == "manual"
    assert bridge["started"] == []
    multipart = client.post("/api/v1/videos", data={"prompt": "等待全局定时", "submit_mode": "auto"})
    assert multipart.status_code == 202, multipart.text
    job_id = multipart.json()["job_id"]
    assert not client.get(f"/api/v1/videos/generations/{job_id}").json()["web"]["dispatched_at"]


@pytest.mark.parametrize("timer_enabled", [False, True])
def test_agent_auto_start_waits_for_local_dispatch(bridge, timer_enabled):
    timer_url = "/api/settings/next-task-timer"
    form = {"prompt": "等待本机放行", "auto_start": "true", "submit_mode": "auto",
            "idempotency_key": "agent-queued-job"}
    with bridge["session"]() as client:
        timer = client.patch(timer_url, json={"enabled": timer_enabled, "interval_seconds": 1}).json()
        created = client.post("/api/v1/videos", data=form)
        assert created.status_code == 202, created.text
        job_id = created.json()["job_id"]
        assert client.post("/api/v1/videos", data=form).json()["job_id"] == job_id
        job = client.get(f"/api/v1/videos/generations/{job_id}").json()
        assert job["status"] == "queued" and not job["web"]["dispatched_at"]
        assert client.get(timer_url).json() == timer
        assert not bridge["started"]

        if timer_enabled:
            loop = client.portal.start_task_soon(client.app.state.video_next_task_timer)
            try:
                job = _wait_status(client, job_id, set(web_api.ACTIVE))
                assert job["web"]["dispatched_at"]
                assert client.get(timer_url).json()["revision"] > timer["revision"]
            finally:
                loop.cancel()


def test_manual_dispatch_can_start_automatic_execution(bridge):
    client = bridge["client"]
    _set_mode(client, "auto")
    _set_auto_dispatch(client, False)

    created = client.post("/api/v1/videos/generations", json={
        "prompt": "手动调度但自动执行", "duration": 4,
    })
    assert created.status_code == 202, created.text
    job = created.json()
    assert job["status"] == "queued"
    assert job["web"]["submit_mode"] == "auto"
    time.sleep(0.1)
    assert bridge["started"] == []

    response = client.post(f"/api/v1/videos/generations/{job['id']}/dispatch")
    assert response.status_code == 200, response.text
    state = _wait_status(client, job["id"], set(web_api.ACTIVE))
    assert state["status"] in web_api.ACTIVE
    assert state["web"]["submit_mode"] == "auto"
    assert bridge["started"] == ["auto"]


def test_undispatched_auto_job_is_not_resumed_after_setting_saved(bridge):
    with bridge["session"]() as client:
        _set_mode(client, "auto")
        _set_auto_dispatch(client, False)
        job = client.post("/api/v1/videos/generations", json={
            "prompt": "关闭自动调度后等待人工放行", "duration": 4,
        }).json()
        assert job["status"] == "queued"
        assert not job["web"]["dispatched_at"]
        assert _resume_in_loop(client) == 0
        assert bridge["started"] == []

def test_pending_job_row_offers_dispatch_button():
    """待处理任务的首按钮是“进入调度”，调用 dispatch 接口而不是直接准备页面。"""
    import re

    source = (Path(__file__).resolve().parents[1] / "src" / "static" / "app.js").read_text(encoding="utf-8")
    body = source[source.index("function fixedJobActions"):]
    body = body[:body.index("\n  function filteredJobs")]
    # 待处理走 dispatchJob，其它状态才走 prepareManualJob。
    assert "pending?`dispatchJob(" in body
    assert "▶ 进入调度" in body
    assert "async function dispatchJob" in source
    assert "/dispatch`" in source


def test_bulk_prepare_uses_dispatch_and_only_for_pending():
    """批量“进入调度”只对待处理任务生效，并调用 dispatch 接口。"""
    source = (Path(__file__).resolve().parents[1] / "src" / "static" / "app.js").read_text(encoding="utf-8")
    assert "if(action==='prepare')return web&&['queued','ready'].includes(job.status)&&!job.dispatched_at;" in source
    assert "else if(action==='prepare')await operatorApi(`/api/v1/videos/generations/${id}/dispatch`" in source


def test_successful_dispatch_moves_job_out_of_pending(bridge):
    """放行后任务不再留在待处理队列。"""
    client = bridge["client"]
    _set_mode(client, "manual")
    job = client.post("/api/v1/videos/generations", json={
        "prompt": "放行后离开待处理", "duration": 4,
    }).json()
    pending_before = client.get("/api/v1/videos/queue/status").json()["pending"]
    assert pending_before == 1

    client.post(f"/api/v1/videos/generations/{job['id']}/dispatch")
    state = _wait_status(client, job["id"], set(web_api.ACTIVE))
    assert state["status"] in web_api.ACTIVE
    pending_after = client.get("/api/v1/videos/queue/status").json()["pending"]
    assert pending_after == 0


def test_queued_auto_job_without_account_resumes_after_restart(bridge, tmp_path):
    """自动任务未指定账号时也必须恢复，账号由 worker 在拿到名额后分配。"""
    with bridge["session"]() as client:
        _set_mode(client, "auto")
        client.put("/api/settings/processing-limit", json={"processing_limit": 1})

        blocker = client.post("/api/v1/videos/generations", json={
            "prompt": "占住处理名额", "duration": 4, "auto_start": True,
        }).json()
        _wait_status(client, blocker["id"], set(web_api.ACTIVE))

        probe = client.post("/api/v1/videos/generations", json={
            "prompt": "重启后恢复", "duration": 4, "auto_start": True,
        }).json()
        state = client.get(f"/api/v1/videos/generations/{probe['id']}").json()
        assert state["status"] == "queued"
        assert state["account_id"] is None

    # 模拟真实进程重启：先恢复被中断的状态，再启动自动队列。
    web_api.recover_interrupted_jobs(application.db, base_dir=tmp_path)
    with bridge["session"]() as client:
        assert _resume_in_loop(client) >= 1
        # The interrupted blocker now needs review and still owns its account.
        # Recovery must leave this task unassigned until the operator ends it.
        deadline = time.time() + 5
        while time.time() < deadline:
            state = client.get(f"/api/v1/videos/generations/{probe['id']}").json()
            if state["web"]["next_retry_at"]:
                break
            time.sleep(0.01)
        assert state["web"]["next_retry_at"]
        assert state["status"] == "queued"
        assert state["account_id"] is None
        assert state["web"]["quota_state"] == ""
        assert client.post(
            f"/api/v1/videos/generations/{blocker['id']}/cancel?confirm_cancel=true"
        ).status_code == 200
        with application.db() as conn:
            conn.execute("UPDATE video_web_jobs SET next_retry_at='' WHERE job_id=?", (probe["id"],))

        async def redispatch():
            return client.app.state.video_redispatch()

        assert client.portal.call(redispatch) == 1
        state = _wait_status(client, probe["id"], set(web_api.ACTIVE))
        events = client.get(
            f"/api/v1/videos/generations/{probe['id']}/events"
        ).json()
        assert state["status"] in web_api.ACTIVE, (state, events)
        assert state["account_id"] == "account_1"


def test_restart_auto_waits_for_processing_slot_before_allocating_account(bridge, tmp_path):
    with application.db() as conn:
        conn.execute(
            "INSERT INTO accounts(id,name,note,profile_dir,created_at) VALUES(?,?,?,?,?)",
            ("account_2", "账号二", "", str(tmp_path / "p2"), "2026-01-02"),
        )
    with bridge["session"]() as client:
        _set_mode(client, "manual")
        _set_auto_dispatch(client, False)
        client.put("/api/settings/processing-limit", json={"processing_limit": 1})
        blocker = client.post("/api/v1/videos/generations", json={
            "account_id": "account_2", "prompt": "占住名额", "duration": 4,
            "auto_start": True,
        }).json()
        assert _wait_status(client, blocker["id"], set(web_api.ACTIVE))["status"] in web_api.ACTIVE
        job = client.post("/api/v1/videos/generations", json={
            "account_id": "account_1", "prompt": "换号后自动分配", "duration": 4,
        }).json()

        response = client.post(f"/api/v1/videos/generations/{job['id']}/restart-auto")
        assert response.status_code == 200, response.text
        state = client.get(f"/api/v1/videos/generations/{job['id']}").json()
        assert state["status"] == "queued"
        assert state["account_id"] is None
        assert state["web"]["submit_mode"] == "auto"
        assert state["web"]["dispatched_at"]
        with application.db() as conn:
            assert web_api.quota_summary(conn, "account_1")["reserved_seconds"] == 0

        assert client.post(
            f"/api/v1/videos/generations/{blocker['id']}/cancel?confirm_cancel=true"
        ).status_code == 200
        state = _wait_status(client, job["id"], set(web_api.ACTIVE))
        assert state["status"] in web_api.ACTIVE
        assert state["account_id"] == "account_2"
        assert bridge["started"] == ["manual", "auto"]


@pytest.mark.parametrize("resume", [False, True], ids=["redispatch", "resume"])
def test_restart_auto_keeps_automatic_allocation_after_deferral(bridge, tmp_path, resume):
    with application.db() as conn:
        conn.execute(
            "INSERT INTO accounts(id,name,note,profile_dir,created_at) VALUES(?,?,?,?,?)",
            ("account_2", "账号二", "", str(tmp_path / "p2"), "2026-01-02"),
        )
    with bridge["session"]() as client:
        _set_mode(client, "manual")
        _set_auto_dispatch(client, False)
        job = client.post("/api/v1/videos/generations", json={
            "account_id": "account_1", "prompt": "暂不可分配时自动重试", "duration": 4,
        }).json()
        with application.db() as conn:
            conn.execute("UPDATE accounts SET paused=1")
        response = client.post(f"/api/v1/videos/generations/{job['id']}/restart-auto")
        assert response.status_code == 200, response.text
        deadline = time.time() + 5
        while time.time() < deadline:
            state = client.get(f"/api/v1/videos/generations/{job['id']}").json()
            if state["web"]["next_retry_at"]:
                break
            time.sleep(0.01)
        assert state["web"]["next_retry_at"]
        assert state["status"] == "queued"
        assert state["account_id"] is None
        assert state["web"]["submit_mode"] == "auto"
        assert bridge["started"] == []

        with application.db() as conn:
            conn.execute("UPDATE accounts SET paused=0")
            conn.execute("UPDATE video_web_jobs SET next_retry_at='' WHERE job_id=?", (job["id"],))

        async def redispatch():
            return client.app.state.video_redispatch()

        assert (_resume_in_loop(client) if resume else client.portal.call(redispatch)) == 1
        state = _wait_status(client, job["id"], set(web_api.ACTIVE))
        assert state["status"] in web_api.ACTIVE
        assert state["account_id"] == "account_2"
        assert bridge["started"] == ["auto"]


def test_restart_exclusion_survives_restart_and_only_affects_its_own_job(bridge, tmp_path):
    def wait_for_deferral(client, job_id):
        deadline = time.time() + 5
        while time.time() < deadline:
            state = client.get(f"/api/v1/videos/generations/{job_id}").json()
            if state["web"]["next_retry_at"]:
                break
            time.sleep(0.01)
        assert state["status"] == "queued"
        assert state["account_id"] is None
        assert state["web"]["next_retry_at"]
        assert state["web"]["excluded_account_id"] == "account_1"

    with bridge["session"]() as client:
        _set_mode(client, "manual")
        _set_auto_dispatch(client, False)
        job = client.post("/api/v1/videos/generations", json={
            "account_id": "account_1", "prompt": "只有原账号时等待其他账号", "duration": 4,
        }).json()
        for _ in range(2):
            response = client.post(f"/api/v1/videos/generations/{job['id']}/restart-auto")
            assert response.status_code == 200, response.text
            wait_for_deferral(client, job["id"])
        assert bridge["started"] == []

    # A new mount has no in-memory worker state; the exclusion must come from the DB.
    with bridge["session"]() as client:
        with application.db() as conn:
            conn.execute("UPDATE video_web_jobs SET next_retry_at='' WHERE job_id=?", (job["id"],))
        assert _resume_in_loop(client) == 1
        wait_for_deferral(client, job["id"])
        with application.db() as conn:
            assert web_api.quota_summary(conn, "account_1")["reserved_seconds"] == 0

        other = client.post("/api/v1/videos/generations", json={
            "prompt": "其他任务仍可使用原账号", "duration": 4, "auto_start": True,
        }).json()
        assert _wait_status(client, other["id"], set(web_api.ACTIVE))["account_id"] == "account_1"
        with application.db() as conn:
            conn.executemany(
                "INSERT INTO accounts(id,name,note,profile_dir,created_at) VALUES(?,?,?,?,?)",
                [("account_2", "账号二", "", str(tmp_path / "p2"), "2026-01-02"),
                 ("account_3", "账号三", "", str(tmp_path / "p3"), "2026-01-03")],
            )
            conn.execute(
                "INSERT INTO account_quota(account_id,day,reserved_seconds,consumed_seconds) "
                "VALUES('account_2',?,0,20)", (web_api.local_day(),),
            )
            conn.execute("UPDATE video_web_jobs SET next_retry_at='' WHERE job_id=?", (job["id"],))

        async def redispatch():
            return client.app.state.video_redispatch()

        assert client.portal.call(redispatch) == 1
        state = _wait_status(client, job["id"], set(web_api.ACTIVE))
        assert state["account_id"] == "account_3"
        assert state["web"]["submit_mode"] == "auto"


@pytest.mark.parametrize("occupied_status", [
    "opening", "generating", "awaiting_manual_send", "needs_review",
])
def test_automatic_queue_never_binds_or_reserves_busy_accounts(bridge, occupied_status):
    with bridge["session"]() as client:
        _set_mode(client, "auto")
        _set_auto_dispatch(client, False)
        client.put("/api/settings/processing-limit", json={"processing_limit": 0})
        occupied = client.post("/api/v1/videos/generations", json={
            "account_id": "account_1", "prompt": "账号已有任务", "duration": 4,
        }).json()
        # Persisted ownership must count even without a live worker/account lock.
        with application.db() as conn:
            conn.execute("UPDATE jobs SET status=? WHERE id=?", (occupied_status, occupied["id"]))
        waiting = client.post("/api/v1/videos/generations", json={
            "prompt": "等空闲账号再分配", "duration": 4,
        }).json()
        assert waiting["account_id"] is None
        assert waiting["web"]["quota_state"] == ""
        assert not waiting["web"]["dispatched_at"]
        response = client.post(f"/api/v1/videos/generations/{waiting['id']}/dispatch")
        assert response.status_code == 200, response.text
        deadline = time.time() + 5
        while time.time() < deadline:
            state = client.get(f"/api/v1/videos/generations/{waiting['id']}").json()
            if state["web"]["next_retry_at"]:
                break
            time.sleep(0.01)
        assert state["web"]["next_retry_at"]
        assert state["status"] == "queued"
        assert state["account_id"] is None
        assert state["web"]["quota_state"] == ""
        assert bridge["started"] == []
        with application.db() as conn:
            assert web_api.quota_summary(conn, "account_1")["reserved_seconds"] == 4
        assert client.post(
            f"/api/v1/videos/generations/{occupied['id']}/cancel?confirm_cancel=true"
        ).status_code == 200
        with application.db() as conn:
            conn.execute("UPDATE video_web_jobs SET next_retry_at='' WHERE job_id=?", (waiting["id"],))

        async def redispatch():
            return client.app.state.video_redispatch()

        assert client.portal.call(redispatch) == 1
        state = _wait_status(client, waiting["id"], set(web_api.ACTIVE))
        assert state["status"] in web_api.ACTIVE
        assert state["account_id"] == "account_1"
        assert bridge["started"] == ["auto"]


@pytest.mark.parametrize("manual_selection", [False, True])
def test_failed_task_tab_blocks_new_jobs_until_closed(bridge, monkeypatch, manual_selection):
    monkeypatch.setenv("DOUBAO_QUEUE_TICK_SECONDS", "1")
    bridge["failures"]["remaining"] = 1
    with bridge["client"] as client:
        _set_auto_dispatch(client, False)
        earlier = client.post("/api/v1/videos/generations", json={
            "account_id": "account_1", "prompt": "保留失败现场", "duration": 4,
            "submit_mode": "manual",
        }).json()
        original = f"/api/v1/videos/generations/{earlier['id']}"
        client.post(original + "/prepare-manual").raise_for_status()
        assert _wait_status(client, earlier["id"], {"needs_review"})["status"] == "needs_review"
        client.post(original + "/mark-failed?confirm_failed=true").raise_for_status()
        assert not bridge["failure_pages"][0].is_closed()
        job = client.post("/api/v1/videos/generations", json={
            "account_id": "account_1" if manual_selection else None,
            "prompt": "等待账号释放", "duration": 4, "auto_start": True,
        }).json()
        assert job["status"] == "queued"
        assert bridge["started"] == ["manual"]
        assert client.get("/api/settings/processing-limit").json()["active_processing"] == 0
        assert client.get(f"/api/v1/videos/generations/{job['id']}").json()["status"] == "queued"

        with application.db() as conn:
            conn.execute("INSERT INTO accounts(id,name,note,profile_dir,created_at) "
                         "VALUES('account_2','空闲账号','','p2','2026-01-02')")
        parallel = client.post("/api/v1/videos/generations", json={
            "prompt": "另一账号继续执行", "duration": 4, "auto_start": True,
        }).json()
        assert _wait_status(client, parallel["id"], set(web_api.ACTIVE))["account_id"] == "account_2"

        client.portal.call(bridge["failure_pages"][0].close)
        if not manual_selection:
            with application.db() as conn:
                conn.execute("UPDATE video_web_jobs SET next_retry_at='' WHERE job_id=?", (job["id"],))
            assert client.portal.call(client.app.state.video_redispatch) == 1
        resumed = _wait_status(client, job["id"], set(web_api.ACTIVE))
        assert resumed["account_id"] == "account_1"
        assert bridge["execution_accounts"] == ["account_1", "account_2", "account_1"]


@pytest.mark.parametrize("manual_selection", [False, True])
def test_resume_releases_only_old_automatic_queue_bindings(bridge, manual_selection):
    with bridge["session"]() as client:
        _set_mode(client, "auto")
        _set_auto_dispatch(client, False)
        client.put("/api/settings/processing-limit", json={"processing_limit": 1})
        blocker = client.post("/api/v1/videos/generations", json={
            "account_id": "account_1", "prompt": "占住处理名额", "duration": 4, "auto_start": True,
            "auto_start": True,
        }).json()
        assert _wait_status(client, blocker["id"], set(web_api.ACTIVE))["status"] in web_api.ACTIVE
        waiting = client.post("/api/v1/videos/generations", json={
            "account_id": "account_1", "prompt": "旧版提前分配", "duration": 4,
        }).json()
        with application.db() as conn:
            conn.execute(
                "UPDATE video_web_jobs SET dispatched_at=? WHERE job_id=?",
                (web_api.ts(), waiting["id"]),
            )
            conn.execute(
                "INSERT INTO video_web_events(job_id,status,message,timestamp) VALUES(?,?,?,?)",
                (waiting["id"], "queued", "进入处理前分配账号 account_1，并预占 4 秒额度", web_api.ts()),
            )
        if manual_selection:
            assert client.post(
                f"/api/jobs/{waiting['id']}/account", json={"account_id": "account_1"}
            ).status_code == 200
        assert _resume_in_loop(client) == 1
        state = client.get(f"/api/v1/videos/generations/{waiting['id']}").json()
        assert state["status"] == "queued"
        assert state["account_id"] == ("account_1" if manual_selection else None)
        assert state["web"]["quota_state"] == ("reserved" if manual_selection else "")
        with application.db() as conn:
            assert web_api.quota_summary(conn, "account_1")["reserved_seconds"] == (
                8 if manual_selection else 4
            )


def test_manual_job_is_not_resumed_after_restart(bridge, tmp_path):
    """重启恢复不能替人工任务放行。"""
    with bridge["session"]() as client:
        _set_mode(client, "manual")
        job = client.post("/api/v1/videos/generations", json={
            "prompt": "等待人工放行", "duration": 4,
        }).json()
        assert job["web"]["submit_mode"] == "manual"

    web_api.recover_interrupted_jobs(application.db, base_dir=tmp_path)
    with bridge["session"]() as client:
        assert _resume_in_loop(client) == 0
        state = client.get(f"/api/v1/videos/generations/{job['id']}").json()
        assert state["status"] == "queued"
        assert state["web"]["dispatched_at"] == ""


def test_dispatched_job_reports_waiting_not_pending(bridge):
    """已放行但在等名额的任务仍为 queued，但不再计入“未放行待处理”。"""
    with bridge["session"]() as client:
        _set_mode(client, "manual")
        client.put("/api/settings/processing-limit", json={"processing_limit": 1})
        first = client.post("/api/v1/videos/generations", json={
            "prompt": "正在执行", "duration": 4,
        }).json()
        waiting = client.post("/api/v1/videos/generations", json={
            "prompt": "等待名额", "duration": 4,
        }).json()

        assert client.post(
            f"/api/v1/videos/generations/{first['id']}/dispatch"
        ).status_code == 200
        _wait_status(client, first["id"], set(web_api.ACTIVE))
        assert client.post(
            f"/api/v1/videos/generations/{waiting['id']}/dispatch"
        ).status_code == 200

        state = client.get(
            f"/api/v1/videos/generations/{waiting['id']}"
        ).json()
        assert state["status"] == "queued"
        assert state["web"]["dispatched_at"]

        queue = client.get("/api/v1/videos/queue/status").json()
        assert queue["pending"] == 1
        assert queue["pending_dispatched"] == 1
        assert queue["pending_undispatched"] == 0


def test_dispatch_button_shows_waiting_state():
    """已放行等名额时，首按钮显示排队状态并禁止重复点击。"""
    source = (
        Path(__file__).resolve().parents[1] / "src" / "static" / "app.js"
    ).read_text(encoding="utf-8")
    body = source[source.index("function fixedJobActions"):]
    body = body[:body.index("\n  function filteredJobs")]
    assert "'⏳ 已放行 · 排队中'" in source
    assert "disabled:!takeover&&(!canPrepare||dispatched)" in body
    assert "已交给调度器，正在等处理名额或可用账号" in source


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("submit_mode", ["manual", "auto"])
def test_undispatch_stops_waiting_worker_and_allows_redispatch(bridge, legacy, submit_mode):
    with bridge["session"]() as client:
        _set_mode(client, submit_mode)
        if not legacy:
            _set_auto_dispatch(client, False)
        client.put("/api/settings/processing-limit", json={"processing_limit": 1})
        blocker = client.post("/api/v1/videos/generations", json={
            "account_id": "account_1", "prompt": "占用名额", "duration": 4,
            "auto_start": True, "submit_mode": "auto",
        }).json()
        assert _wait_status(client, blocker["id"], set(web_api.ACTIVE))["status"] in web_api.ACTIVE
        waiting = client.post("/api/v1/videos/generations", json={
            "account_id": "account_1", "prompt": "可撤回的排队任务", "duration": 4,
            "auto_start": False, "submit_mode": submit_mode,
        }).json()
        job_id = waiting["id"]
        path = f"/api/v1/videos/generations/{job_id}"
        assert client.post(f"{path}/dispatch").status_code == 200
        response = client.post(f"{path}/undispatch")
        assert response.status_code == 200, response.text
        item = response.json()
        assert item["status"] == "queued"
        assert item["account_id"] == "account_1"
        assert item["web"]["dispatched_at"] == ""
        assert item["web"]["submit_mode"] == submit_mode
        with application.db() as conn:
            assert web_api.quota_summary(conn, "account_1")["reserved_seconds"] == 4
        # Repeating withdrawal must not subtract the running task's reservation.
        assert client.post(f"{path}/undispatch").status_code == 200
        with application.db() as conn:
            assert web_api.quota_summary(conn, "account_1")["reserved_seconds"] == 4
        async def tick():
            return client.app.state.video_redispatch()
        assert client.portal.call(tick) == 0
        assert _resume_in_loop(client) == 0
        queue = client.get("/api/v1/videos/queue/status").json()
        assert queue["pending_dispatched"] == 0
        assert queue["pending_undispatched"] == 1
        # A free processing slot must not wake the withdrawn worker.
        assert client.post(
            f"/api/v1/videos/generations/{blocker['id']}/cancel?confirm_cancel=true"
        ).status_code == 200
        assert client.portal.call(tick) == 0
        assert client.get(path).json()["status"] == "queued"
        assert len(bridge["started"]) == 1
        assert client.post(f"{path}/dispatch").status_code == 200
        state = _wait_status(client, job_id, set(web_api.ACTIVE))
        assert state["status"] in web_api.ACTIVE
        assert state["web"]["dispatched_at"]
        assert state["web"]["submit_mode"] == submit_mode
        with application.db() as conn:
            assert web_api.quota_summary(conn, "account_1")["reserved_seconds"] == 4


def test_undispatch_persists_across_restart_and_clears_bypass(bridge):
    with bridge["session"]() as client:
        _set_mode(client, "auto")
        job = client.post("/api/v1/videos/generations", json={
            "prompt": "重启后等待再次放行", "duration": 4, "auto_start": False,
        }).json()
        path = f"/api/v1/videos/generations/{job['id']}"
        with application.db() as conn:
            conn.execute(
                "UPDATE video_web_jobs SET dispatched_at=?,bypass_processing_limit=1,"
                "next_retry_at=? WHERE job_id=?", (web_api.ts(), web_api.ts(), job["id"]),
            )
        response = client.post(f"{path}/undispatch")
        assert response.status_code == 200, response.text
        assert not response.json()["web"]["bypass_processing_limit"]
        assert response.json()["web"]["next_retry_at"] == ""
    with bridge["session"]() as client:
        assert _resume_in_loop(client) == 0
        assert client.get(path).json()["web"]["dispatched_at"] == ""
        assert bridge["started"] == []


def test_undispatch_rejects_running_task(bridge):
    with bridge["session"]() as client:
        job = client.post("/api/v1/videos/generations", json={
            "prompt": "已经开始处理", "duration": 4, "auto_start": True,
            "submit_mode": "auto",
        }).json()
        path = f"/api/v1/videos/generations/{job['id']}"
        before = _wait_status(client, job["id"], set(web_api.ACTIVE))
        assert before["status"] in web_api.ACTIVE
        response = client.post(f"{path}/undispatch")
        assert response.status_code == 409, response.text
        assert client.get(path).json()["web"]["dispatched_at"] == before["web"]["dispatched_at"]


def test_reset_generation_clears_dispatched_at(bridge):
    """显式重置任务时清除“已放行”，让任务回到未放行状态。"""
    client = bridge["client"]
    _set_mode(client, "manual")
    job = client.post("/api/v1/videos/generations", json={
        "prompt": "重置放行标记", "duration": 4,
    }).json()

    with application.db() as conn:
        conn.execute(
            "UPDATE video_web_jobs SET dispatched_at=? WHERE job_id=?",
            ("2026-11-01T00:00:00+00:00", job["id"]),
        )

    reset = client.post(
        f"/api/v1/videos/generations/{job['id']}/reset?confirm_reset=true"
    )
    assert reset.status_code == 200, reset.text
    assert reset.json()["web"]["dispatched_at"] == ""
