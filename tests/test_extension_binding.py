import asyncio
import sqlite3
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import app as application
import web_api
from doubao_manager.web.config import DAILY_VIDEO_SECONDS
from doubao_manager.web.quota import quota_summary
from doubao_manager.web.schema import ensure_schema


class BoundPage:
    def __init__(self):
        self.init_scripts = []
        self.evaluated = []
        self.closed = False

    async def add_init_script(self, script):
        self.init_scripts.append(script)

    async def evaluate(self, script):
        self.evaluated.append(script)

    def is_closed(self):
        return self.closed


def build_bridge(tmp_path, monkeypatch, browser_impl=None):
    monkeypatch.delenv("DOUBAO_LOCAL_API_KEY", raising=False)
    monkeypatch.setattr(application, "DB_PATH", tmp_path / "extension.sqlite3")
    application.init_db()
    ensure_schema(application.db)
    with application.db() as connection:
        connection.execute(
            "INSERT INTO accounts(id,name,note,profile_dir,created_at) VALUES(?,?,?,?,?)",
            ("account_1", "扩展账号", "", "data/profiles/account_1", "2026-01-01"),
        )
        for index in range(2):
            job_id = f"job_{index}"
            connection.execute(
                "INSERT INTO jobs(id,project_id,episode_id,shot_id,prompt,account_id,status,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (job_id, "project", "ep01", f"shot{index}", "prompt", "account_1",
                 "awaiting_manual_send", "2026-01-01", "2026-01-02"),
            )
            connection.execute(
                "INSERT INTO video_web_jobs(job_id,task_name,submit_mode,phase) VALUES(?,?,?,?)",
                (job_id, f"分镜 {index}", "manual", "awaiting_manual_send"),
            )
            connection.execute(
                "INSERT INTO video_web_events(job_id,status,message,timestamp) VALUES(?,?,?,?)",
                (job_id, "awaiting_manual_send", f"任务 {index} 已准备", "2026-01-02T03:04:05+00:00"),
            )
        connection.execute(
            "INSERT INTO accounts(id,name,note,profile_dir,created_at) VALUES(?,?,?,?,?)",
            ("account_2", "第二账号", "", "data/profiles/account_2", "2026-01-01"),
        )
        connection.execute(
            "INSERT INTO jobs(id,project_id,episode_id,shot_id,prompt,account_id,status,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            ("job_other_account", "other", "ep02", "shot9", "prompt", "account_2",
             "awaiting_manual_send", "2026-01-01", "2026-01-02"),
        )
        connection.execute(
            "INSERT INTO video_web_jobs(job_id,task_name,submit_mode,phase) VALUES(?,?,?,?)",
            ("job_other_account", "其他账号分镜", "manual", "awaiting_manual_send"),
        )

    async def browser(_account_id):
        if browser_impl is not None:
            return await browser_impl(_account_id)
        raise AssertionError("绑定解析不应启动浏览器")

    bridge = FastAPI()
    web_api.mount_video_api(
        bridge,
        db=application.db,
        get_account=application.get_account,
        get_job=application.get_job,
        browser=browser,
        base_dir=tmp_path,
        downloads_dir=tmp_path / "videos",
        serialize=application.job_row,
    )
    return bridge


def test_explicit_tab_tokens_resolve_distinct_tasks(tmp_path, monkeypatch):
    bridge = build_bridge(tmp_path, monkeypatch)
    first, second = BoundPage(), BoundPage()
    first_token = asyncio.run(bridge.state.video_bind_task_page("job_0", first))
    second_token = asyncio.run(bridge.state.video_bind_task_page("job_1", second))

    assert first_token != second_token
    assert len(first_token) >= 32
    assert first_token in first.init_scripts[0]
    assert "doubao-manager-task-binding" in first.init_scripts[0]
    assert "X-API-Key" not in first.init_scripts[0]
    assert bridge.state.video_prepared_pages["job_0"] is first
    assert bridge.state.video_prepared_pages["job_1"] is second

    with TestClient(bridge) as client:
        assert client.put("/api/settings/processing-limit", json={"processing_limit": 4}).is_success
        resolved_first = client.get(
            "/api/v1/extension/tasks/resolve", params={"binding_token": first_token}
        )
        resolved_second = client.get(
            "/api/v1/extension/tasks/resolve", params={"binding_token": second_token}
        )
        assert resolved_first.status_code == 200, resolved_first.text
        assert resolved_second.status_code == 200, resolved_second.text
        assert resolved_first.json()["job_id"] == "job_0"
        assert resolved_second.json()["job_id"] == "job_1"
        assert resolved_first.json()["processing_limit"] == resolved_second.json()["processing_limit"] == 4
        assert resolved_first.json()["account_name"] == "扩展账号"
        assert resolved_first.json()["last_action"] == "任务 0 已准备"
        assert resolved_first.json()["recall_state"] == ""
        actions = resolved_first.json()["actions"]
        assert [action["label"] for action in actions] == [
            "提交素材", "确认发送", "发送确认语", "下载视频", "推送服务器"
        ]
        assert [action["enabled"] for action in actions] == [True, True, True, True, False]
        assert actions[3]["confirm"] == ""
        assert actions[4]["confirm"] == ""
        generation = client.get("/api/v1/videos/generations/job_0").json()
        assert "extension_binding_token" not in generation["web"]


def test_unknown_or_short_binding_is_never_guessed(tmp_path, monkeypatch):
    bridge = build_bridge(tmp_path, monkeypatch)
    with TestClient(bridge) as client:
        assert client.get(
            "/api/v1/extension/tasks/resolve", params={"binding_token": "short"}
        ).status_code == 404
        assert client.get(
            "/api/v1/extension/tasks/resolve", params={"binding_token": "x" * 43}
        ).status_code == 404


def test_content_script_uses_only_explicit_binding_marker():
    content = (ROOT / "browser/extension/content.js").read_text(encoding="utf-8")
    assert 'meta[name="doubao-manager-task-binding"]' in content
    assert "document.title" not in content
    assert "location.href" not in content
    assert "confirmAction" not in content


def test_extension_panel_actions_do_not_render_confirmation_prompt():
    panel = (ROOT / "browser/extension/panel.js").read_text(encoding="utf-8")
    assert "确认执行" not in panel
    assert "data-role=\"confirm\"" not in panel


def test_extension_panel_hides_redundant_task_metadata():
    panel = (ROOT / "browser/extension/panel.js").read_text(encoding="utf-8")
    for label in ("项目", "集数", "分镜", "任务 ID"):
        assert f"<dt>{label}</dt>" not in panel


def test_extension_panel_actions_are_not_frozen_while_requesting():
    content = (ROOT / "browser/extension/content.js").read_text(encoding="utf-8")
    panel = (ROOT / "browser/extension/panel.js").read_text(encoding="utf-8")
    assert "actionRunning" not in content
    assert "setBusy" not in content
    assert "setBusy" not in panel


def test_extension_panel_shows_resumed_recall_as_generating():
    panel = (ROOT / "browser/extension/panel.js").read_text(encoding="utf-8")
    assert 'task.recall_state === "recalling" && task.status === "downloaded"' in panel
    assert '正在原任务页面等待生成结果' in panel
    assert '? "正在下载视频"' not in panel


def test_extension_actions_call_existing_task_apis():
    background = (ROOT / "browser/extension/task-worker.js").read_text(encoding="utf-8")
    content = (ROOT / "browser/extension/content.js").read_text(encoding="utf-8")
    expected = [
        "/dispatch", "/prepare-manual", "/send?confirm_send=true",
        "/send-confirmation?confirm_send=true", "/recall?force_redownload=true",
        "/push-result", "/exhaust-account-quota", "/dispatch-next",
    ]
    for endpoint in expected:
        assert endpoint in background
    assert "taskActions[message.action]" in background
    assert "当前扩展版本不支持任务操作" in background
    assert "任务 ID 缺失" in background
    assert 'action: accountActionPrefix ? "dispatch" : action' in content
    assert 'task.next_task_job_id' not in content
    assert 'exhaust_quota: "__exhaust_quota__", pause_account: "__pause_account__"' in content


def test_cached_worker_can_save_processing_limit(tmp_path, monkeypatch):
    bridge = build_bridge(tmp_path, monkeypatch)
    monkeypatch.setenv("DOUBAO_LOCAL_API_KEY", "limit-test")
    headers = {"X-API-Key": "limit-test"}
    prefix = "/api/v1/videos/generations/__processing_limit__"
    with TestClient(bridge) as client:
        assert client.post(prefix + "6/dispatch").status_code == 401
        for value in (6, 0):
            result = client.post(f"{prefix}{value}/dispatch", headers=headers)
            assert result.json()["processing_limit"] == value
            assert client.get("/api/settings/processing-limit").json() == result.json()
        assert client.post(prefix + "-1/dispatch", headers=headers).status_code == 422
        assert client.get("/api/settings/processing-limit").json()["processing_limit"] == 0


def test_cached_worker_can_save_shared_timer(tmp_path, monkeypatch):
    bridge = build_bridge(tmp_path, monkeypatch)
    monkeypatch.setenv("DOUBAO_LOCAL_API_KEY", "timer-test")
    headers = {"X-API-Key": "timer-test"}
    prefix = "/api/v1/videos/generations/__next_task_timer__"
    interval = prefix + '{"interval_seconds":90}/dispatch'
    with TestClient(bridge) as client:
        assert client.post(interval).status_code == 401
        assert client.post(interval, headers=headers).json()["interval_seconds"] == 90
        enabled = client.post(prefix + '{"enabled":true}/dispatch', headers=headers).json()
        assert enabled["enabled"] and enabled["interval_seconds"] == 90
        assert enabled["deadline_ms"] > 0
        assert client.post(prefix + '{"interval_seconds":0}/dispatch', headers=headers).status_code == 422
        assert client.get("/api/settings/next-task-timer").json() == enabled
        disabled = client.post(prefix + '{"enabled":false}/dispatch', headers=headers).json()
        assert disabled["deadline_ms"] == 0 and disabled["interval_seconds"] == 90


def test_extension_quota_cleanup_keeps_one_second_less_than_current_task(tmp_path, monkeypatch):
    bridge = build_bridge(tmp_path, monkeypatch)
    token = asyncio.run(bridge.state.video_bind_task_page("job_0", BoundPage()))
    with application.db() as connection:
        connection.execute(
            "UPDATE video_web_jobs SET duration=4 WHERE job_id='job_0'"
        )
        connection.execute(
            "INSERT INTO local_settings(key,value) VALUES(?, '1')",
            (web_api.quota_exhausted_setting_key("account_1"),),
        )

    with TestClient(bridge) as client:
        before = client.get(
            "/api/v1/extension/tasks/resolve", params={"binding_token": token}
        ).json()
        control = next(
            item for item in before["manual_controls"]
            if item["key"] == "exhaust_quota"
        )
        assert control["label"] == "额度清理"
        assert control["enabled"] is True

        marked = client.post(
            "/api/v1/videos/generations/__exhaust_quota__job_0/dispatch"
        )
        assert marked.status_code == 200, marked.text
        body = marked.json()
        assert body["account_id"] == "account_1"
        assert body["quota"]["manually_exhausted"] is False
        assert body["quota"]["consumed_seconds"] == DAILY_VIDEO_SECONDS - 3
        assert body["quota"]["remaining_seconds"] == 3

        job = client.get("/api/v1/videos/generations/job_0").json()
        assert job["status"] == "awaiting_manual_send"
        assert job["account_id"] == "account_1"

        after = client.get(
            "/api/v1/extension/tasks/resolve", params={"binding_token": token}
        ).json()
        control = next(
            item for item in after["manual_controls"]
            if item["key"] == "exhaust_quota"
        )
        assert control["label"] == "额度清理"
        assert control["enabled"] is True

        with application.db() as connection:
            connection.execute(
                "INSERT INTO local_settings(key,value) VALUES('ignore_quota_check','1') "
                "ON CONFLICT(key) DO UPDATE SET value='1'"
            )
            connection.execute(
                "INSERT INTO jobs(id,project_id,episode_id,shot_id,prompt,status,created_at,updated_at) "
                "VALUES('job_probe','','','','prompt','queued','2026-01-01','2026-01-01')"
            )
            # The second account must be idle before automatic allocation can use it.
            connection.execute("UPDATE jobs SET status='stopped' WHERE id='job_other_account'")
        assert bridge.state.video_assign_account_for("job_probe") == "account_2"

    with application.db() as connection:
        tomorrow = quota_summary(connection, "account_1", day="2099-01-01")
        assert tomorrow["manually_exhausted"] is False
        assert tomorrow["remaining_seconds"] == DAILY_VIDEO_SECONDS
        account = connection.execute(
            "SELECT paused FROM accounts WHERE id='account_1'"
        ).fetchone()
        assert account["paused"] == 0


def test_extension_quota_cleanup_accounts_for_current_task_reservation(tmp_path, monkeypatch):
    bridge = build_bridge(tmp_path, monkeypatch)
    day = web_api.local_day()
    with application.db() as connection:
        connection.execute(
            "UPDATE video_web_jobs SET duration=4,quota_day=?,quota_state='reserved' "
            "WHERE job_id='job_0'",
            (day,),
        )
        connection.execute(
            "INSERT INTO account_quota(account_id,day,reserved_seconds,consumed_seconds) "
            "VALUES('account_1',?,4,0)",
            (day,),
        )

    with TestClient(bridge) as client:
        cleaned = client.post(
            "/api/v1/videos/generations/job_0/exhaust-account-quota"
        )
        assert cleaned.status_code == 200, cleaned.text
        assert cleaned.json()["quota"]["remaining_seconds"] == 0

    with application.db() as connection:
        connection.execute(
            "UPDATE account_quota SET reserved_seconds=0 "
            "WHERE account_id='account_1' AND day=?",
            (day,),
        )
        after_release = quota_summary(connection, "account_1", day=day)
    assert after_release["remaining_seconds"] == 3


@pytest.mark.parametrize("endpoint", [
    "/api/v1/videos/generations/job_0/pause-account",
    "/api/v1/videos/generations/__pause_account__job_0/dispatch",
    "/api/v1/videos/generations/__zero_quota__job_0/dispatch",
    "/api/v1/videos/generations/job_0/exhaust-account-quota?zero=true",
])
def test_extension_pause_account_preserves_quota_until_resumed(tmp_path, monkeypatch, endpoint):
    bridge = build_bridge(tmp_path, monkeypatch)
    page = BoundPage()
    token = asyncio.run(bridge.state.video_bind_task_page("job_0", page))
    day = web_api.local_day()
    with application.db() as connection:
        connection.execute(
            "UPDATE video_web_jobs SET duration=4,quota_day=?,quota_state='reserved' WHERE job_id='job_0'",
            (day,),
        )
        connection.execute(
            "INSERT INTO account_quota(account_id,day,reserved_seconds,consumed_seconds) "
            "VALUES('account_1',?,4,5)",
            (day,),
        )

    with TestClient(bridge) as client:
        controls = client.get(
            "/api/v1/extension/tasks/resolve", params={"binding_token": token}
        ).json()["manual_controls"]
        control = next(item for item in controls if item["key"] == "pause_account")
        assert control["label"] == "暂停使用"
        assert control["enabled"] is True

        monkeypatch.setenv("DOUBAO_LOCAL_API_KEY", "quota-test")
        assert client.post(endpoint).status_code == 401
        response = client.post(endpoint, headers={"X-API-Key": "quota-test"})
        assert response.status_code == 200, response.text
        assert response.json()["paused"] is True
        assert application.get_account("account_1")["paused"] == 1
        assert application.get_account("account_2")["paused"] == 0
        assert application.get_job("job_0")["status"] == "awaiting_manual_send"
        controls = client.get(
            "/api/v1/extension/tasks/resolve", params={"binding_token": token}, headers={"X-API-Key": "quota-test"}
        ).json()["manual_controls"]
        assert not next(item for item in controls if item["key"] == "pause_account")["enabled"]

    with application.db() as connection:
        quota = quota_summary(connection, "account_1", day=day)
        assert quota["remaining_seconds"] == DAILY_VIDEO_SECONDS - 9
        assert quota["manually_exhausted"] is False
        assert quota["reserved_seconds"] == 4
        assert quota["consumed_seconds"] == 5
        connection.execute("UPDATE jobs SET status='stopped' WHERE account_id='account_1'")
        connection.execute("UPDATE accounts SET paused=1 WHERE id='account_2'")
        connection.execute(
            "INSERT INTO jobs(id,project_id,episode_id,shot_id,prompt,status,created_at,updated_at) "
            "VALUES('job_probe','','','','prompt','queued','2026-01-01','2026-01-01')"
        )
    page.closed = True
    with pytest.raises(HTTPException, match="账号均已暂停使用"):
        bridge.state.video_assign_account_for("job_probe")
    with TestClient(application.app) as client:
        client.post("/api/accounts/account_1/resume").raise_for_status()
    assert bridge.state.video_assign_account_for("job_probe") == "account_1"


def test_extension_always_exposes_next_pending_control(tmp_path, monkeypatch):
    bridge = build_bridge(tmp_path, monkeypatch)
    token = asyncio.run(bridge.state.video_bind_task_page("job_0", BoundPage()))
    with TestClient(bridge) as client:
        empty = client.get(
            "/api/v1/extension/tasks/resolve", params={"binding_token": token}
        ).json()
        control = next(
            item for item in empty["manual_controls"] if item["key"] == "next_task"
        )
        assert control["label"] == "下一个任务"
        assert control["enabled"] is False
        assert empty["next_task_job_id"] == ""

        with application.db() as connection:
            connection.execute(
                "UPDATE jobs SET status='queued' WHERE id='job_1'"
            )
        available = client.get(
            "/api/v1/extension/tasks/resolve", params={"binding_token": token}
        ).json()
        control = next(
            item for item in available["manual_controls"] if item["key"] == "next_task"
        )
        assert control["enabled"] is True
        assert available["next_task_job_id"] == "job_1"


def test_extension_restart_auto_control_never_freezes(tmp_path, monkeypatch):
    bridge = build_bridge(tmp_path, monkeypatch)
    token = asyncio.run(bridge.state.video_bind_task_page("job_0", BoundPage()))
    with TestClient(bridge) as client:
        restartable = client.get(
            "/api/v1/extension/tasks/resolve", params={"binding_token": token}
        ).json()
        control = next(
            item for item in restartable["manual_controls"]
            if item["key"] == "restart_auto"
        )
        assert control["label"] == "换号自动执行"
        assert control["enabled"] is True
        assert control["reason"] == ""

        with application.db() as connection:
            connection.execute("UPDATE jobs SET status='downloaded' WHERE id='job_0'")
        downloaded = client.get(
            "/api/v1/extension/tasks/resolve", params={"binding_token": token}
        ).json()
        control = next(
            item for item in downloaded["manual_controls"]
            if item["key"] == "restart_auto"
        )
        assert control["enabled"] is True
        assert control["reason"] == ""


def test_restart_same_account_restarts_only_bound_manual_task(tmp_path, monkeypatch):
    async def blocked_browser(_account_id):
        await asyncio.Event().wait()

    bridge = build_bridge(tmp_path, monkeypatch, blocked_browser)
    with application.db() as connection:
        connection.execute("UPDATE video_web_jobs SET duration=4,ratio='16:9' WHERE job_id='job_0'")
    token = asyncio.run(bridge.state.video_bind_task_page("job_0", BoundPage()))
    other_token = asyncio.run(bridge.state.video_bind_task_page("job_1", BoundPage()))
    resolve = "/api/v1/extension/tasks/resolve"
    restart = "/api/v1/videos/generations/job_0/restart-auto?keep_account=true"
    with TestClient(bridge) as client:
        client.post("/api/v1/videos/generations/job_0/takeover").raise_for_status()
        panel = client.get(resolve, params={"binding_token": token}).json()
        control = next(c for c in panel["manual_controls"] if c["key"] == "restart_same_account")
        assert control["enabled"] and control["label"] == "本号重新执行"
        response = client.post(restart)
        assert response.status_code == 200, response.text
        job = response.json()
        assert job["id"] == "job_0" and job["account_id"] == "account_1"
        assert job["web"]["submit_mode"] == "auto" and not job["web"]["operator_takeover"]
        assert client.get(resolve, params={"binding_token": token}).status_code == 404
        other = client.get(resolve, params={"binding_token": other_token}).json()
        assert other["status"] == "awaiting_manual_send" and other["job_id"] == "job_1"


def test_takeover_and_resume_affect_only_bound_task(tmp_path, monkeypatch):
    async def blocked_browser(_account_id):
        await asyncio.Event().wait()

    bridge = build_bridge(tmp_path, monkeypatch, browser_impl=blocked_browser)
    page = BoundPage()
    token = asyncio.run(bridge.state.video_bind_task_page("job_0", page))
    other_page = BoundPage()
    asyncio.run(bridge.state.video_bind_task_page("job_1", other_page))

    with TestClient(bridge) as client:
        takeover = client.post("/api/v1/videos/generations/job_0/takeover")
        assert takeover.status_code == 200, takeover.text
        assert takeover.json()["web"]["operator_takeover"] == 1
        resolved = client.get(
            "/api/v1/extension/tasks/resolve", params={"binding_token": token}
        ).json()
        assert resolved["takeover"]["active"] is True
        assert all(action["enabled"] for action in resolved["actions"])
        assert resolved["manual_controls"][0]["key"] == "resume_takeover"
        with application.db() as connection:
            other = connection.execute(
                "SELECT operator_takeover FROM video_web_jobs WHERE job_id='job_1'"
            ).fetchone()
        assert other["operator_takeover"] == 0

        blocked = client.post("/api/v1/videos/generations/job_0/resume-takeover")
        assert blocked.status_code == 409
        with application.db() as connection:
            assert connection.execute(
                "SELECT operator_takeover FROM video_web_jobs WHERE job_id='job_0'"
            ).fetchone()[0] == 1
            connection.execute("UPDATE jobs SET status='stopped' WHERE id='job_1'")
        resumed = client.post("/api/v1/videos/generations/job_0/resume-takeover")
        assert resumed.status_code == 200, resumed.text
        assert resumed.json()["status"] == "generating"
        assert resumed.json()["web"]["recall_state"] == "recalling"
        assert resumed.json()["web"]["operator_takeover"] == 0
        assert bridge.state.video_prepared_pages["job_1"] is other_page
        assert not other_page.is_closed()


@pytest.mark.parametrize("takeover_status", [
    "opening", "configuring", "uploading", "submitting",
    "confirming", "generating", "downloading", "awaiting_manual_send",
    "needs_review", "stopped", "queued", "ready", "downloaded",
])
def test_takeover_and_resume_by_task_status(
    tmp_path, monkeypatch, takeover_status
):
    async def blocked_browser(_account_id):
        await asyncio.Event().wait()

    bridge = build_bridge(tmp_path, monkeypatch, browser_impl=blocked_browser)
    page = BoundPage()
    token = asyncio.run(bridge.state.video_bind_task_page("job_0", page))
    with application.db() as connection:
        connection.execute("UPDATE jobs SET status=? WHERE id='job_0'", (takeover_status,))
        connection.execute("UPDATE jobs SET status='stopped' WHERE id='job_1'")
    with TestClient(bridge) as client:
        panel = client.get("/api/v1/extension/tasks/resolve", params={"binding_token": token}).json()
        assert panel["takeover"]["can_takeover"]
        assert panel["manual_controls"][0]["key"] == "takeover"
        client.post("/api/v1/videos/generations/job_0/takeover").raise_for_status()
        if takeover_status == "queued":
            with application.db() as connection:
                connection.execute("UPDATE video_web_jobs SET dispatched_at='2026-01-01' WHERE job_id='job_0'")
            assert client.portal.call(bridge.state.video_resume_queue) == 0
        resolved = client.get(
            "/api/v1/extension/tasks/resolve",
            params={"binding_token": token},
        ).json()
        assert resolved["manual_controls"][0]["key"] == "resume_takeover"
        assert resolved["manual_controls"][0]["enabled"] is True

        response = client.post("/api/v1/videos/generations/job_0/resume-takeover")
        assert response.status_code == 200, response.text
        assert response.json()["web"]["operator_takeover"] == 0
        if takeover_status in ("queued", "ready", "downloaded"):
            assert response.json()["status"] == takeover_status
            assert not response.json()["web"]["recall_state"]
            return
        assert response.json()["status"] == "generating"
        assert response.json()["web"]["recall_state"] == "recalling"
        with application.db() as connection:
            event = connection.execute(
                "SELECT status,message FROM video_web_events WHERE job_id='job_0' "
                "ORDER BY id DESC LIMIT 1"
            ).fetchone()
        assert event["status"] == "generating"
        assert "继续等待原结果" in event["message"]


@pytest.mark.parametrize(("code", "expected"), [
    ("GENERATION_FAILED", "needs_review"),
    ("USER_CANCELED", "stopped"),
    ("MANUAL_CONFIRMED_FAILED", "stopped"),
])
def test_legacy_failed_task_preserves_session_and_takeover(tmp_path, monkeypatch, code, expected):
    bridge = build_bridge(tmp_path, monkeypatch)
    token = asyncio.run(bridge.state.video_bind_task_page("job_0", BoundPage()))
    url = "https://www.doubao.com/chat/12345678"
    with application.db() as connection:
        connection.execute("UPDATE jobs SET status='failed' WHERE id='job_0'")
        connection.execute(
            "UPDATE video_web_jobs SET phase='failed',error_code=?,web_page_url=? WHERE job_id='job_0'",
            (code, url),
        )
    web_api.recover_interrupted_jobs(application.db, base_dir=tmp_path)
    with TestClient(bridge) as client:
        task = client.get("/api/v1/videos/generations/job_0").json()
        assert task["status"] == task["web"]["phase"] == expected
        assert task["web"]["error_code"] == code
        assert task["web"]["web_page_url"] == url
        panel = client.get("/api/v1/extension/tasks/resolve", params={"binding_token": token}).json()
        assert panel["takeover"]["can_takeover"]
        assert client.post("/api/v1/videos/generations/job_0/takeover").json()["web"]["operator_takeover"]


def test_takeover_cancels_only_current_running_worker(tmp_path, monkeypatch):
    bridge = build_bridge(tmp_path, monkeypatch)
    current_page, other_page = BoundPage(), BoundPage()
    asyncio.run(bridge.state.video_bind_task_page("job_0", current_page))
    asyncio.run(bridge.state.video_bind_task_page("job_1", other_page))
    with application.db() as connection:
        connection.execute("UPDATE jobs SET status='opening' WHERE id='job_0'")

    with TestClient(bridge) as client:
        async def install_worker():
            bridge.state.video_pending["job_0"] = asyncio.create_task(
                asyncio.Event().wait()
            )

        client.portal.call(install_worker)
        response = client.post("/api/v1/videos/generations/job_0/takeover")
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "needs_review"
        assert response.json()["web"]["error_code"] == "MANUAL_TAKEOVER"
        assert "job_0" not in bridge.state.video_pending
        assert bridge.state.video_prepared_pages["job_0"] is current_page
        assert bridge.state.video_prepared_pages["job_1"] is other_page
        with application.db() as connection:
            other = connection.execute(
                "SELECT operator_takeover FROM video_web_jobs WHERE job_id='job_1'"
            ).fetchone()
        assert other["operator_takeover"] == 0


def test_binding_survives_page_and_service_restart_across_accounts(tmp_path, monkeypatch):
    bridge = build_bridge(tmp_path, monkeypatch)
    original = asyncio.run(bridge.state.video_bind_task_page("job_0", BoundPage()))
    refreshed = asyncio.run(bridge.state.video_bind_task_page("job_0", BoundPage()))
    other_account = asyncio.run(
        bridge.state.video_bind_task_page("job_other_account", BoundPage())
    )
    assert refreshed == original
    assert other_account != original

    async def browser(_account_id):
        raise AssertionError("恢复绑定不应启动浏览器")

    restarted = FastAPI()
    web_api.mount_video_api(
        restarted,
        db=application.db,
        get_account=application.get_account,
        get_job=application.get_job,
        browser=browser,
        base_dir=tmp_path,
        downloads_dir=tmp_path / "videos",
        serialize=application.job_row,
    )
    after_service_restart = asyncio.run(
        restarted.state.video_bind_task_page("job_0", BoundPage())
    )
    assert after_service_restart == original

    with TestClient(restarted) as client:
        first = client.get(
            "/api/v1/extension/tasks/resolve", params={"binding_token": original}
        ).json()
        second = client.get(
            "/api/v1/extension/tasks/resolve", params={"binding_token": other_account}
        ).json()
        assert (first["job_id"], first["account_id"]) == ("job_0", "account_1")
        assert (second["job_id"], second["account_id"]) == (
            "job_other_account", "account_2"
        )


def test_closing_panel_never_calls_browser_close_api():
    panel = (ROOT / "browser/extension/panel.js").read_text(encoding="utf-8")
    assert 'root.classList.add("is-closed")' in panel
    assert "close-page" not in panel
    assert "close-window" not in panel


def test_extension_resolve_honors_local_api_key(tmp_path, monkeypatch):
    bridge = build_bridge(tmp_path, monkeypatch)
    token = asyncio.run(bridge.state.video_bind_task_page("job_0", BoundPage()))
    monkeypatch.setenv("DOUBAO_LOCAL_API_KEY", "extension-secret")
    with TestClient(bridge) as client:
        missing = client.get(
            "/api/v1/extension/tasks/resolve", params={"binding_token": token}
        )
        accepted = client.get(
            "/api/v1/extension/tasks/resolve",
            params={"binding_token": token},
            headers={"X-API-Key": "extension-secret"},
        )
        assert missing.status_code == 401
        assert accepted.status_code == 200
