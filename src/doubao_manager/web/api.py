from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import os
import re
import secrets
import sqlite3
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, List, Optional
from urllib.parse import urlparse

import httpx
from fastapi import File, Form, Header, HTTPException, UploadFile
from fastapi.responses import FileResponse
from PIL import Image, UnidentifiedImageError
from pydantic import ValidationError


from ..hub_agent import callback_headers, service_tls
from ..hub_control import allow_auto_return, authorized_callback_url, inherit_callback
from .automation import *
from .config import (
    ACTIVE,
    ACCOUNT_SWITCH_RULE_MATCHED,
    CHAT_PAGE_URL,
    DAILY_QUOTA_EXHAUSTED,
    DAILY_VIDEO_SECONDS,
    DEFAULT_DAILY_QUOTA_DETECTION_PATTERN,
    DEFAULT_ROLLING_QUOTA_DETECTION_PATTERN,
    ROLLING_QUOTA_EXHAUSTED,
    MANUAL_FAILED,
    MANUAL_WAIT,
    MAX_IMAGE,
    MAX_VIDEO,
    MODEL_SUBMISSION_UNSUPPORTED,
    DEFAULT_ACCOUNT_SWITCH_DETECTION_PATTERN,
    DEFAULT_VIDEO_MODEL,
    DEFAULT_VIDEO_SUBMIT_ENTRY,
    MODES,
    REAL_CHAT_URL,
    TERMINAL,
    USER_CANCELED,
    VIDEO_MODELS,
    VIDEO_SUBMIT_PAGES,
)
from .models import (
    AutoDispatchIntervalSetting,
    AutoDispatchSetting,
    AccountSwitchSetting,
    AccountSwitchRule,
    BrowserZoomSetting,
    ConfirmationPresetInput,
    ConfirmationReplySetting,
    ConfirmationSendRequest,
    IgnoreQuotaSetting,
    NextTaskTimerUpdate,
    ProcessingLimitSetting,
    QueueAccountRequest,
    ReviewNeeded,
    ScheduledDispatchSetting,
    SubmitModeSetting,
    TaskAcceptanceSetting,
    ThemeSetting,
    VideoModelSetting,
    VideoRequest,
    VideoSubmitEntry,
    VideoSubmitEntrySetting,
)
from .quota import (
    account_value,
    account_daily_limit,
    local_day,
    quota_exhausted_setting_key,
    quota_held_today,
    quota_summary,
    recover_interrupted_jobs,
    reserve_quota,
    settle_quota,
)
from .schema import default_processing_limit, ensure_schema as ensure_web_schema
from .schema import read_browser_zoom_percent
from .utils import adaptive_poll, automatic_step_delay, concise_job_title, error_code_from_exception, quota_resume_at_from_text, safe, set_job_page_title, ts

logger = logging.getLogger(__name__)


OperatorAction = Annotated[bool, Header(alias="X-Operator-Action")]


# These failures can be recovered by watching the submitted result again.
RESULT_RECOVERY_ERRORS = {
    "DETAIL_SAVE_NOT_FOUND", "DETAIL_SAVE_FAILED", "RESULT_URL_NOT_FOUND",
    "DOWNLOAD_HTTP_ERROR", "PARTIAL_DOWNLOAD", "INVALID_VIDEO_SIZE", "INVALID_VIDEO",
    "WAIT_TIMEOUT",
}


class BrowserWindowsFull(HTTPException):
    def __init__(self):
        super().__init__(409, "账号窗口已达并发上限，等待可复用的账号或窗口关闭")


def session_binding(url: str) -> tuple[str, str]:
    """Return the persisted session URL and id for a recognizable Doubao chat URL."""
    value = (url or "").strip()
    match = CHAT_PAGE_URL.search(value)
    return value, match.group(1) if match else ""


def mount_video_api(app, *, db, get_account, get_job, browser, base_dir, downloads_dir, serialize,
                    close_browser=None, existing_browser=None, browser_window_accounts=None):
    base = Path(base_dir).resolve()
    downloads = Path(downloads_dir).resolve()
    asset_dir = base / "data" / "web_assets"
    asset_dir.mkdir(parents=True, exist_ok=True)

    def stored_path(path: Path, root: Path) -> str:
        resolved, allowed = path.resolve(), root.resolve()
        if resolved != allowed and allowed not in resolved.parents:
            raise ValueError(f"只能保存 data 目录内的文件路径：{path}")
        return str(resolved.relative_to(base))

    def resolved_path(value: str, root: Path) -> Path:
        raw = Path(value)
        if raw.is_absolute():
            raise HTTPException(409, "data 中存在绝对文件路径，请使用当前版本重新建立该记录")
        resolved, allowed = (base / raw).resolve(), root.resolve()
        if resolved != allowed and allowed not in resolved.parents:
            raise HTTPException(409, "data 中的文件路径超出允许目录")
        return resolved
    # Every account is a single execution lane. Different accounts may run in
    # parallel, but jobs sharing one account must wait until its owner releases it.
    locks: dict[str, asyncio.Lock] = {}
    restart_locks: dict[str, asyncio.Lock] = {}
    pending: dict[str, asyncio.Task] = {}
    # 每个任务从开始执行起就绑定自己的网页句柄。人工发送、异常复查和关联下载
    # 都优先复用该任务实际执行的标签页，避免按账号的最后一个页面猜测。
    prepared_pages: dict[str, object] = {}
    # Tabs retained from earlier attempts or replaced bindings still belong to their task.
    previous_attempt_pages: dict[str, list[tuple[str, object]]] = {}
    app.state.video_pending = pending
    app.state.video_prepared_pages = prepared_pages
    # Fire-and-forget tail work (H3 delivery, idle close) must outlive the worker
    # without pinning its account lane.
    background_tasks: set[asyncio.Task] = set()
    app.state.video_background_tasks = background_tasks
    # The processing limit controls how many machine-owned jobs may run at once.
    # The account lane below adds the stricter per-account limit of one task.
    processing_condition = asyncio.Condition()
    next_dispatch_lock = asyncio.Lock()
    timer_changed = asyncio.Event()
    active_processing = 0
    processing_job_ids: set[str] = set()
    active_confirmation_jobs: set[str] = set()
    processing_waiters: dict[str, tuple[str, str]] = {}
    opening_windows: dict[str, str] = {}
    # Only machine-owned phases occupy a processing slot. Waiting for a human
    # (manual send / review) is already a terminal hand-off: keeping the slot
    # there would let three abnormal jobs block every new task indefinitely.
    processing_statuses = frozenset(ACTIVE)
    account_condition = asyncio.Condition()
    account_owners: dict[str, set[str]] = {}
    account_holding_statuses = (*ACTIVE, MANUAL_WAIT, "needs_review")
    idle_close_tasks: dict[str, asyncio.Task] = {}
    app.state.video_idle_close_tasks = idle_close_tasks

    def persisted_account_is_busy(account_id: str, ignore_jobid: str = "") -> bool:
        """Return whether another non-terminal task still owns this account."""
        if not account_id:
            return False
        with db() as c:
            placeholders = ",".join("?" for _ in account_holding_statuses)
            row = c.execute(
                f"SELECT 1 FROM jobs WHERE account_id=? AND id!=? "
                f"AND status IN ({placeholders}) LIMIT 1",
                (account_id, ignore_jobid, *account_holding_statuses),
            ).fetchone()
        return row is not None

    def account_slot_is_busy(account_id: str, jobid: str) -> bool:
        return (bool(account_owners.get(account_id, set()) - {jobid})
                or persisted_account_is_busy(account_id, jobid))

    def account_is_busy(account_id: str, ignore_jobid: str = "") -> bool:
        """Protect other tasks and their tabs when closing the account window."""
        if account_slot_is_busy(account_id, ignore_jobid):
            return True
        for other_jobid, task in list(pending.items()):
            if other_jobid == ignore_jobid or task.done():
                continue
            try:
                if get_job(other_jobid)["account_id"] == account_id:
                    return True
            except Exception:
                continue
        return account_id in accounts_with_open_task_pages(ignore_jobid)

    def accounts_with_open_task_pages(ignore_jobid: str) -> set[str]:
        accounts = {account_id for account_id in list(previous_attempt_pages)
                    if has_previous_attempt_pages(account_id, ignore_jobid)}
        open_jobs = [jobid for jobid, page in prepared_pages.items()
                     if jobid != ignore_jobid and not page.is_closed()]
        if open_jobs:
            placeholders = ",".join("?" for _ in open_jobs)
            with db() as c:
                accounts.update(row["account_id"] for row in c.execute(
                    f"SELECT DISTINCT account_id FROM jobs WHERE id IN ({placeholders}) "
                    "AND account_id IS NOT NULL", open_jobs,
                ))
        return accounts

    app.state.video_account_is_busy = account_is_busy

    def has_previous_attempt_pages(account_id: str, ignore_jobid: str = "") -> bool:
        pages = [(jobid, page) for jobid, page in previous_attempt_pages.get(account_id, [])
                 if not page.is_closed()]
        if pages:
            previous_attempt_pages[account_id] = pages
        else:
            previous_attempt_pages.pop(account_id, None)
        return any(jobid != ignore_jobid for jobid, _ in pages)

    async def close_account_after_idle(account_id: str, ignore_jobid: str) -> None:
        try:
            try:
                delay = max(
                    0.0,
                    float(os.getenv("DOUBAO_BROWSER_IDLE_CLOSE_SECONDS", "30")),
                )
            except ValueError:
                delay = 30.0
            await asyncio.sleep(delay)
            if (
                close_browser is None
                or account_is_busy(account_id, ignore_jobid)
                or has_previous_attempt_pages(account_id)
            ):
                return
            try:
                await close_browser(account_id)
                message = "账号浏览器已空闲关闭"
            except Exception as exc:
                message = f"账号浏览器空闲关闭失败：{str(exc)[:160]}"
            with db() as c:
                current = c.execute(
                    "SELECT status FROM jobs WHERE id=?", (ignore_jobid,)
                ).fetchone()
                c.execute(
                    "INSERT INTO video_web_events(job_id,status,message,timestamp) "
                    "VALUES(?,?,?,?)",
                    (ignore_jobid, current["status"] if current else "",
                     message, ts()),
                )
        finally:
            idle_close_tasks.pop(account_id, None)

    def schedule_idle_close(account_id: str | None, jobid: str) -> None:
        if not account_id or close_browser is None or account_id in idle_close_tasks:
            return
        idle_close_tasks[account_id] = asyncio.create_task(
            close_account_after_idle(account_id, jobid)
        )

    def task_binding_token(jobid: str) -> str:
        ensure_web_schema(db)
        with db() as c:
            row = c.execute(
                "SELECT extension_binding_token FROM video_web_jobs WHERE job_id=?",
                (jobid,),
            ).fetchone()
            if not row:
                raise HTTPException(404, "不是网页视频任务")
            token = (row["extension_binding_token"] or "").strip()
            if not token:
                token = secrets.token_urlsafe(32)
                c.execute(
                    "UPDATE video_web_jobs SET extension_binding_token=? WHERE job_id=?",
                    (token, jobid),
                )
        return token

    async def bind_task_page(jobid: str, page) -> str:
        """Persist and inject an opaque task identity into one exact browser tab."""
        token = task_binding_token(jobid)
        encoded = json.dumps(token)
        script = f"""
            (() => {{
              const token = {encoded};
              const attach = () => {{
                if (!document.documentElement) return;
                let marker = document.querySelector('meta[name="doubao-manager-task-binding"]');
                if (!marker) {{
                  marker = document.createElement('meta');
                  marker.name = 'doubao-manager-task-binding';
                  document.documentElement.appendChild(marker);
                }}
                marker.content = token;
              }};
              attach();
              document.addEventListener('DOMContentLoaded', attach, {{once: true}});
            }})();
        """
        try:
            await page.add_init_script(script)
        except Exception:
            pass
        try:
            await page.evaluate(script)
        except Exception:
            pass
        previous = prepared_pages.get(jobid)
        if previous is not None and previous is not page and not previous.is_closed():
            account_id = get_job(jobid)["account_id"]
            if account_id:
                retained = previous_attempt_pages.setdefault(account_id, [])
                retained[:] = [(owner, tab) for owner, tab in retained if tab is not page and tab is not previous]
                retained.append((jobid, previous))
        prepared_pages[jobid] = page
        return token

    app.state.video_bind_task_page = bind_task_page

    async def cleanup_downloaded_browser(
        jobid: str, account_id: str | None, page=None
    ) -> str:
        """Close this task's page, or the account window when it is the last task."""
        if detail(jobid)["web"].get("operator_takeover"):
            return "page"
        bound_page = prepared_pages.pop(jobid, None)
        pages = []
        for candidate in (page, bound_page):
            if candidate is not None and all(candidate is not item for item in pages):
                pages.append(candidate)

        async def close_task_pages() -> None:
            for task_page in pages:
                try:
                    is_closed = getattr(task_page, "is_closed", None)
                    if is_closed is None or not is_closed():
                        await task_page.close()
                except Exception:
                    pass

        if not account_id:
            await close_task_pages()
            return "page"

        idle_close = idle_close_tasks.pop(account_id, None)
        if idle_close is not None and not idle_close.done():
            idle_close.cancel()

        message = ""
        result = "page"
        async with account_condition:
            if account_is_busy(account_id, ignore_jobid=jobid):
                await close_task_pages()
                message = "同账号仍有其他任务，仅关闭当前任务网页"
            elif has_previous_attempt_pages(account_id):
                await close_task_pages()
                message = "同账号仍有异常现场待检查，仅关闭当前任务网页"
            elif close_browser is None:
                await close_task_pages()
                message = "未配置浏览器窗口关闭功能，已关闭当前任务网页"
            else:
                try:
                    await close_browser(account_id)
                    result = "window"
                    message = "账号没有其他任务，已关闭浏览器窗口"
                except Exception as exc:
                    await close_task_pages()
                    message = f"关闭账号浏览器窗口失败，已关闭当前任务网页：{str(exc)[:160]}"

        with db() as c:
            current = c.execute(
                "SELECT status FROM jobs WHERE id=?", (jobid,)
            ).fetchone()
            c.execute(
                "INSERT INTO video_web_events(job_id,status,message,timestamp) "
                "VALUES(?,?,?,?)",
                (jobid, current["status"] if current else "downloaded", message, ts()),
            )
        return result

    def local_processing_limit() -> int:
        with db() as c:
            row = c.execute(
                "SELECT value FROM local_settings WHERE key='processing_limit'"
            ).fetchone()
        try:
            return max(0, int(row["value"])) if row else default_processing_limit()
        except (TypeError, ValueError):
            return default_processing_limit()

    def persisted_processing_job_ids() -> set[str]:
        """Return jobs that still occupy the processing queue after a restart."""
        try:
            with db() as c:
                placeholders = ",".join("?" for _ in processing_statuses)
                rows = c.execute(
                    f"SELECT id FROM jobs WHERE status IN ({placeholders})",
                    tuple(processing_statuses),
                ).fetchall()
            return {row["id"] for row in rows}
        except sqlite3.OperationalError:
            return set()

    def sync_processing_job_ids() -> None:
        """Rebuild the in-memory slot set from persisted state.

        Live workers are kept because an admitted job may still be ``queued`` in
        the database until it claims its phase. Everything terminal is pruned so
        a missed release cannot inflate the count forever.
        """
        nonlocal active_processing
        live = persisted_processing_job_ids()
        held = {jid for jid, task in pending.items() if not task.done()}
        stale: set[str] = set()
        for jid in list(processing_job_ids):
            if jid in live or jid in held or jid in active_confirmation_jobs:
                continue
            try:
                with db() as c:
                    row = c.execute(
                        "SELECT status FROM jobs WHERE id=?", (jid,)
                    ).fetchone()
            except sqlite3.OperationalError:
                row = None
            if row is None or row["status"] in ("downloaded", "stopped", "needs_review"):
                stale.add(jid)
        processing_job_ids.difference_update(stale)
        processing_job_ids.update(live)
        active_processing = len(processing_job_ids)

    def drop_processing_slot(jobid: str) -> None:
        nonlocal active_processing
        processing_job_ids.discard(jobid)
        active_processing = len(processing_job_ids)

    async def notify_processing_waiters() -> None:
        async with processing_condition:
            processing_condition.notify_all()

    async def release_processing_job(jobid: str) -> None:
        drop_processing_slot(jobid)
        await notify_processing_waiters()

    def processing_waiter_order(jobid: str) -> tuple[str, str]:
        with db() as c:
            row = c.execute(
                "SELECT created_at,id FROM jobs WHERE id=?", (jobid,)
            ).fetchone()
        if row is None:
            return ("9999-12-31T23:59:59+00:00", jobid)
        return (str(row["created_at"] or ""), str(row["id"] or jobid))

    def processing_slot_available() -> bool:
        limit = local_processing_limit()
        return limit == 0 or len(processing_job_ids) < limit

    def reusable_windows_only(operator_action: bool) -> set[str] | None:
        """At capacity a job may still use an existing account window."""
        if operator_action or browser_window_accounts is None:
            return None
        limit = local_processing_limit()
        if not limit:
            return None
        occupied = set(browser_window_accounts()) | set(opening_windows.values())
        return occupied if len(occupied) >= limit else None

    async def open_job_browser(key: str, account_id: str):
        # Reserve before the first await, including time spent waiting for an
        # account's closing context. Always return the reservation on cancellation.
        opening_windows[key] = account_id
        try:
            return await browser(account_id)
        finally:
            opening_windows.pop(key, None)

    def check_action_capacity(jobid: str, operator_action: bool) -> None:
        """Check before a direct action moves a previous hand-off back to generating."""
        sync_processing_job_ids()
        if not operator_action and jobid not in processing_job_ids and not processing_slot_available():
            raise HTTPException(409, "全局并发已满，请等待处理名额")

    def is_oldest_processing_waiter(jobid: str) -> bool:
        return bool(processing_waiters) and jobid == min(
            processing_waiters,
            key=lambda waiting_id: processing_waiters[waiting_id],
        )

    def processing_limit_bypassed(jobid: str) -> bool:
        with db() as c:
            row = c.execute(
                "SELECT bypass_processing_limit FROM video_web_jobs WHERE job_id=?",
                (jobid,),
            ).fetchone()
        return bool(row and row["bypass_processing_limit"])

    async def acquire_processing_job(jobid: str, *, operator_action: bool = False,
                                     queued_worker: bool = False) -> None:
        """Give the next global processing slot to the oldest waiting job."""
        nonlocal active_processing
        async with processing_condition:
            sync_processing_job_ids()
            processing_job_ids.update(persisted_processing_job_ids())
            if jobid not in processing_job_ids:
                processing_waiters[jobid] = processing_waiter_order(jobid)
                processing_condition.notify_all()
                try:
                    await processing_condition.wait_for(
                        lambda: operator_action
                        or (queued_worker and processing_limit_bypassed(jobid))
                        or (processing_slot_available() and is_oldest_processing_waiter(jobid))
                    )
                    processing_job_ids.add(jobid)
                finally:
                    processing_waiters.pop(jobid, None)
                    processing_condition.notify_all()
            active_processing = len(processing_job_ids)

    @asynccontextmanager
    async def browser_slot(jobid: str, *, operator_action: bool = False, queued_worker: bool = False):
        nonlocal active_processing
        # Reconcile stale in-memory IDs before enforcing the limit. This matters
        # after an application restart and in long-lived hosts that switch DBs;
        # otherwise three vanished jobs can occupy every slot forever.
        await acquire_processing_job(jobid, operator_action=operator_action, queued_worker=queued_worker)
        try:
            yield
        finally:
            # The slot is deliberately retained while the task waits for a generated
            # result or downloads it. Archiving, failing, or handing off to a human
            # releases it via emit().
            active_processing = len(processing_job_ids)

    app.state.video_release_processing_job = release_processing_job

    def schedule_processing_release(jobid: str) -> None:
        # A new attempt on this ID can acquire a slot before the notification runs.
        drop_processing_slot(jobid)
        try:
            asyncio.get_running_loop().create_task(notify_processing_waiters())
        except RuntimeError:
            pass

    async def acquire_queued_account_slot(jobid: str, account_id: str) -> bool:
        """Wait until the selected account is idle or the selection changes."""
        def selection_changed() -> bool:
            with db() as c:
                row = c.execute("SELECT status,account_id FROM jobs WHERE id=?", (jobid,)).fetchone()
            return not row or row["status"] != "queued" or row["account_id"] != account_id

        async with account_condition:
            while True:
                if selection_changed():
                    return False
                if account_slot_is_busy(account_id, jobid):
                    await account_condition.wait()
                    continue
                if account_id not in accounts_with_open_task_pages(jobid):
                    break
                # A tab can be closed directly in Chrome without a task status change.
                try:
                    await asyncio.wait_for(account_condition.wait(), queue_retry_interval_seconds())
                except asyncio.TimeoutError:
                    pass
            account_owners.setdefault(account_id, set()).add(jobid)
            return True

    async def try_acquire_account_slot(jobid: str, account_id: str) -> bool:
        """Claim an idle account without waiting while holding a processing slot."""
        async with account_condition:
            if account_slot_is_busy(account_id, jobid) or account_id in accounts_with_open_task_pages(jobid):
                return False
            account_owners.setdefault(account_id, set()).add(jobid)
            return True

    async def release_account_slot(jobid: str, account_id: str) -> None:
        async with account_condition:
            owners = account_owners.get(account_id)
            if owners and jobid in owners:
                owners.discard(jobid)
                if not owners:
                    account_owners.pop(account_id, None)
            account_condition.notify_all()

    async def release_account_slot_if_finished(
        jobid: str, account_id: str
    ) -> None:
        """Release the lane only after the task no longer needs this account.

        Manual-send, review, and takeover tasks remain visible in the processing
        section and keep their exact browser/account binding until resolved.
        """
        with db() as c:
            row = c.execute(
                "SELECT j.status,COALESCE(w.operator_takeover,0) AS operator_takeover "
                "FROM jobs j LEFT JOIN video_web_jobs w ON w.job_id=j.id WHERE j.id=?",
                (jobid,),
            ).fetchone()
        if not row or (
            row["status"] not in (MANUAL_WAIT, "needs_review")
            and not bool(row["operator_takeover"])
        ):
            await release_account_slot(jobid, account_id)

    async def release_account_slot_later(jobid: str, account_id: str) -> None:
        try:
            await release_account_slot(jobid, account_id)
        except Exception:
            pass

    def schedule_account_release(account_id: str, jobid: str) -> None:
        if not account_id:
            return
        try:
            asyncio.get_running_loop().create_task(
                release_account_slot_later(jobid, account_id)
            )
        except RuntimeError:
            owners = account_owners.get(account_id)
            if owners:
                owners.discard(jobid)
                if not owners:
                    account_owners.pop(account_id, None)

    # Exposed for the legacy job delete path, which lives outside this module.
    app.state.video_release_account_slot = release_account_slot

    def ensure_schema():
        ensure_web_schema(db)

    def auth(key):
        expected = os.environ.get("DOUBAO_LOCAL_API_KEY", "")
        if expected and key != expected: raise HTTPException(401, "API Key 无效")

    @app.get("/api/v1/doubao-capabilities")
    def doubao_capabilities(x_api_key: Optional[str] = Header(None)):
        auth(x_api_key)
        return {"keyless_callback": True}

    def local_submit_mode() -> str:
        with db() as c:
            row = c.execute(
                "SELECT value FROM local_settings WHERE key='video_submit_mode'"
            ).fetchone()
        value = (row["value"] if row else "manual").strip().lower()
        return value if value in ("auto", "manual") else "manual"

    def local_video_submit_entry() -> VideoSubmitEntry:
        with db() as c:
            row = c.execute(
                "SELECT value FROM local_settings WHERE key='video_submit_entry'"
            ).fetchone()
        if row and row["value"] in VIDEO_SUBMIT_PAGES:
            return row["value"]
        return DEFAULT_VIDEO_SUBMIT_ENTRY

    def local_confirmation_preset_id() -> str:
        with db() as c:
            row = c.execute(
                "SELECT value FROM local_settings WHERE key='confirmation_preset_id'"
            ).fetchone()
            preset_id = str(row["value"]).strip() if row else "preset_default"
            exists = c.execute(
                "SELECT 1 FROM confirmation_presets WHERE id=?", (preset_id,)
            ).fetchone()
        return preset_id if exists else "preset_default"

    def queue_retry_interval_seconds() -> int:
        try:
            return max(1, int(float(os.getenv("DOUBAO_QUEUE_TICK_SECONDS", "5"))))
        except ValueError:
            return 5

    def local_scheduled_dispatch_setting() -> dict:
        with db() as c:
            rows = {
                row["key"]: str(row["value"]).strip()
                for row in c.execute(
                    "SELECT key,value FROM local_settings WHERE key IN "
                    "('scheduled_dispatch_enabled','scheduled_dispatch_time',"
                    "'scheduled_dispatch_last_date')"
                ).fetchall()
            }
        scheduled_time = rows.get("scheduled_dispatch_time", "02:00")
        if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", scheduled_time):
            scheduled_time = "02:00"
        return {
            "scheduled_dispatch_enabled": rows.get(
                "scheduled_dispatch_enabled", "0"
            ).lower() in ("1", "true", "yes", "on"),
            "scheduled_dispatch_time": scheduled_time,
            "scheduled_dispatch_last_date": rows.get(
                "scheduled_dispatch_last_date", ""
            ),
        }

    def next_task_timer() -> dict:
        with db() as c:
            row = c.execute("SELECT value FROM local_settings WHERE key='next_task_timer'").fetchone()
        if row:
            return json.loads(row["value"])
        return {"enabled": False, "interval_seconds": 60, "deadline_ms": 0, "revision": 0}

    def restart_timer_period(timer: dict) -> None:
        timer["deadline_ms"] = (
            int(time.time() * 1000) + timer["interval_seconds"] * 1000 if timer["enabled"] else 0
        )
        timer["revision"] += 1
        with db() as c:
            c.execute(
                "INSERT INTO local_settings(key,value) VALUES('next_task_timer',?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (json.dumps(timer),),
            )

    @asynccontextmanager
    async def dispatch_and_refresh_timer():
        async with next_dispatch_lock:
            yield
            timer = next_task_timer()
            if timer["enabled"]:
                restart_timer_period(timer)
                timer_changed.set()

    @app.get("/api/settings/next-task-timer", tags=["Local Settings"])
    async def get_next_task_timer():
        ensure_schema()
        return next_task_timer()

    @app.patch("/api/settings/next-task-timer", tags=["Local Settings"])
    async def update_next_task_timer(payload: NextTaskTimerUpdate, x_api_key: Optional[str] = Header(None)):
        auth(x_api_key); ensure_schema()
        async with next_dispatch_lock:
            timer = next_task_timer()
            changes = payload.model_dump(exclude_none=True)
            if any(timer[key] != value for key, value in changes.items()):
                timer.update(changes)
                restart_timer_period(timer)
                timer_changed.set()
            return timer

    def local_accepting_tasks() -> bool:
        with db() as c:
            row = c.execute(
                "SELECT value FROM local_settings WHERE key='accepting_tasks'"
            ).fetchone()
        if row is None:
            return True
        return str(row["value"]).strip().lower() in ("1", "true", "yes", "on")

    def ensure_accepting_tasks() -> None:
        if not local_accepting_tasks():
            raise HTTPException(503, "本机当前已停止接受新任务")

    def local_video_model() -> str:
        with db() as c:
            row = c.execute(
                "SELECT value FROM local_settings WHERE key='video_model'"
            ).fetchone()
        model = str(row["value"]).strip() if row else DEFAULT_VIDEO_MODEL
        return model if model in VIDEO_MODELS else DEFAULT_VIDEO_MODEL

    def local_theme() -> str:
        with db() as c:
            row = c.execute(
                "SELECT value FROM local_settings WHERE key='theme'"
            ).fetchone()
        value = str(row["value"]).strip().lower() if row else "dark"
        return value if value in ("dark", "light") else "dark"

    def apply_local_model(req: VideoRequest) -> None:
        req.model = local_video_model()

    def local_ignore_quota_check() -> bool:
        with db() as c:
            row = c.execute(
                "SELECT value FROM local_settings WHERE key='ignore_quota_check'"
            ).fetchone()
        return bool(row) and str(row["value"]).strip().lower() in ("1", "true", "yes", "on")


    def account_switch_settings() -> dict:
        with db() as c:
            rows = c.execute(
                "SELECT key,value FROM local_settings WHERE key IN "
                "('account_switch_detection_pattern','account_switch_max_switches',"
                "'daily_quota_detection_pattern','rolling_quota_detection_pattern',"
                "'account_switch_rules')"
            ).fetchall()
        values = {row["key"]: row["value"] for row in rows}
        try:
            max_switches = max(0, int(values.get("account_switch_max_switches", "1")))
        except (TypeError, ValueError):
            max_switches = 1
        def valid_pattern(value, default):
            pattern = str(value or "").strip() or default
            try:
                re.compile(pattern)
            except re.error:
                return default
            return pattern

        rules = []
        try:
            raw_rules = json.loads(values.get("account_switch_rules", "[]"))
            if isinstance(raw_rules, list):
                for raw in raw_rules[:50]:
                    try:
                        rules.append(AccountSwitchRule.model_validate(raw).model_dump())
                    except ValidationError:
                        continue
        except (TypeError, ValueError, json.JSONDecodeError):
            rules = []

        return {
            "detection_pattern": valid_pattern(
                values.get("account_switch_detection_pattern"),
                DEFAULT_ACCOUNT_SWITCH_DETECTION_PATTERN,
            ),
            "max_switches": max_switches,
            "daily_quota_detection_pattern": valid_pattern(
                values.get("daily_quota_detection_pattern"),
                DEFAULT_DAILY_QUOTA_DETECTION_PATTERN,
            ),
            "rolling_quota_detection_pattern": valid_pattern(
                values.get("rolling_quota_detection_pattern"),
                DEFAULT_ROLLING_QUOTA_DETECTION_PATTERN,
            ),
            "rules": rules,
            # Keep a descriptive alias for clients that call these regex actions
            # "regex rules" instead of account-switch rules.
            "regex_rules": rules,
        }

    @app.get("/api/settings/video-submit-mode", tags=["Local Settings"])
    async def get_video_submit_mode():
        ensure_schema()
        return {"submit_mode": local_submit_mode()}

    @app.put("/api/settings/video-submit-mode", tags=["Local Settings"])
    async def update_video_submit_mode(payload: SubmitModeSetting):
        ensure_schema()
        with db() as c:
            c.execute(
                "INSERT INTO local_settings(key,value) VALUES('video_submit_mode',?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (payload.submit_mode,),
            )
        return {"submit_mode": payload.submit_mode}

    @app.get("/api/settings/video-submit-entry", tags=["Local Settings"])
    async def get_video_submit_entry():
        ensure_schema()
        return {"submit_entry": local_video_submit_entry()}

    @app.put("/api/settings/video-submit-entry", tags=["Local Settings"])
    async def update_video_submit_entry(payload: VideoSubmitEntrySetting):
        ensure_schema()
        with db() as c:
            c.execute(
                "INSERT INTO local_settings(key,value) VALUES('video_submit_entry',?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (payload.submit_entry,),
            )
        return {"submit_entry": payload.submit_entry}

    @app.get("/api/settings/confirmation-reply", tags=["Local Settings"])
    async def get_confirmation_reply_setting():
        ensure_schema()
        preset_id = local_confirmation_preset_id()
        with db() as c:
            row = c.execute(
                "SELECT name,text FROM confirmation_presets WHERE id=?", (preset_id,)
            ).fetchone()
        return {
            "preset_id": preset_id,
            "name": row["name"] if row else "默认确认语",
            "text": row["text"] if row else "",
        }

    @app.put("/api/settings/confirmation-reply", tags=["Local Settings"])
    async def update_confirmation_reply_setting(payload: ConfirmationReplySetting):
        ensure_schema()
        with db() as c:
            exists = c.execute(
                "SELECT 1 FROM confirmation_presets WHERE id=?", (payload.preset_id,)
            ).fetchone()
            if not exists:
                raise HTTPException(404, "确认语预设不存在")
            c.execute(
                "INSERT INTO local_settings(key,value) VALUES('confirmation_preset_id',?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (payload.preset_id,),
            )
        return await get_confirmation_reply_setting()

    @app.get("/api/settings/auto-dispatch", tags=["Local Settings"])
    async def get_auto_dispatch_setting():
        ensure_schema()
        return {"auto_dispatch_enabled": next_task_timer()["enabled"]}

    @app.put("/api/settings/auto-dispatch", tags=["Local Settings"])
    async def update_auto_dispatch_setting(payload: AutoDispatchSetting, x_api_key: Optional[str] = Header(None)):
        timer = await update_next_task_timer(NextTaskTimerUpdate(enabled=payload.auto_dispatch_enabled), x_api_key)
        return {"auto_dispatch_enabled": timer["enabled"]}

    @app.get("/api/settings/auto-dispatch-interval", tags=["Local Settings"])
    async def get_auto_dispatch_interval_setting():
        ensure_schema()
        return {
            "auto_dispatch_interval_seconds": next_task_timer()["interval_seconds"]
        }

    @app.put("/api/settings/auto-dispatch-interval", tags=["Local Settings"])
    async def update_auto_dispatch_interval_setting(
        payload: AutoDispatchIntervalSetting, x_api_key: Optional[str] = Header(None),
    ):
        timer = await update_next_task_timer(
            NextTaskTimerUpdate(interval_seconds=payload.auto_dispatch_interval_seconds), x_api_key
        )
        return {"auto_dispatch_interval_seconds": timer["interval_seconds"]}

    @app.get("/api/settings/scheduled-dispatch", tags=["Local Settings"])
    async def get_scheduled_dispatch_setting():
        ensure_schema()
        return local_scheduled_dispatch_setting()

    @app.put("/api/settings/scheduled-dispatch", tags=["Local Settings"])
    async def update_scheduled_dispatch_setting(
        payload: ScheduledDispatchSetting,
    ):
        ensure_schema()
        previous = local_scheduled_dispatch_setting()
        last_date = previous["scheduled_dispatch_last_date"]
        changed = (
            not previous["scheduled_dispatch_enabled"]
            or previous["scheduled_dispatch_time"] != payload.scheduled_dispatch_time
        )
        if payload.scheduled_dispatch_enabled and changed:
            local_now = datetime.now().astimezone()
            last_date = (
                local_now.strftime("%Y-%m-%d")
                if local_now.strftime("%H:%M") >= payload.scheduled_dispatch_time
                else ""
            )
        with db() as c:
            c.executemany(
                "INSERT INTO local_settings(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (
                    (
                        "scheduled_dispatch_enabled",
                        "1" if payload.scheduled_dispatch_enabled else "0",
                    ),
                    ("scheduled_dispatch_time", payload.scheduled_dispatch_time),
                    ("scheduled_dispatch_last_date", last_date),
                ),
            )
        return local_scheduled_dispatch_setting()

    @app.get("/api/settings/task-acceptance", tags=["Local Settings"])
    async def get_task_acceptance_setting():
        ensure_schema()
        return {"accepting_tasks": local_accepting_tasks()}

    @app.put("/api/settings/task-acceptance", tags=["Local Settings"])
    async def update_task_acceptance_setting(payload: TaskAcceptanceSetting):
        ensure_schema()
        with db() as c:
            c.execute(
                "INSERT INTO local_settings(key,value) VALUES('accepting_tasks',?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                ("1" if payload.accepting_tasks else "0",),
            )
        return {"accepting_tasks": payload.accepting_tasks}

    @app.get("/api/settings/video-models", tags=["Local Settings"])
    async def get_video_model_settings():
        ensure_schema()
        return {
            "model": local_video_model(),
            "available_models": list(VIDEO_MODELS),
        }

    @app.put("/api/settings/video-models", tags=["Local Settings"])
    async def update_video_model_settings(payload: VideoModelSetting):
        ensure_schema()
        with db() as c:
            c.execute(
                "INSERT INTO local_settings(key,value) VALUES('video_model',?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (payload.model,),
            )
        return {
            "model": payload.model,
            "available_models": list(VIDEO_MODELS),
        }

    @app.get("/api/settings/browser-zoom", tags=["Local Settings"])
    async def get_browser_zoom() -> BrowserZoomSetting:
        ensure_schema()
        return BrowserZoomSetting(zoom_percent=read_browser_zoom_percent(db))

    @app.put("/api/settings/browser-zoom", tags=["Local Settings"])
    async def update_browser_zoom(payload: BrowserZoomSetting) -> BrowserZoomSetting:
        ensure_schema()
        with db() as c:
            c.execute(
                "INSERT INTO local_settings(key,value) VALUES('browser_zoom_percent',?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(payload.zoom_percent),),
            )
        return payload

    @app.get("/api/settings/theme", tags=["Local Settings"])
    async def get_theme_setting() -> ThemeSetting:
        ensure_schema()
        return ThemeSetting(theme=local_theme())

    @app.put("/api/settings/theme", tags=["Local Settings"])
    async def update_theme_setting(payload: ThemeSetting) -> ThemeSetting:
        ensure_schema()
        with db() as c:
            c.execute(
                "INSERT INTO local_settings(key,value) VALUES('theme',?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (payload.theme,),
            )
        return ThemeSetting(theme=local_theme())

    @app.get("/api/settings/processing-limit", tags=["Local Settings"])
    async def get_processing_limit():
        ensure_schema()
        sync_processing_job_ids()
        return {"processing_limit": local_processing_limit(),
                "active_processing": active_processing}

    @app.put("/api/settings/processing-limit", tags=["Local Settings"])
    async def update_processing_limit(payload: ProcessingLimitSetting):
        ensure_schema()
        with db() as c:
            c.execute(
                "INSERT INTO local_settings(key,value) VALUES('processing_limit',?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(payload.processing_limit),),
            )
        async with processing_condition:
            processing_condition.notify_all()
        sync_processing_job_ids()
        return {"processing_limit": payload.processing_limit,
                "active_processing": active_processing}

    @app.get("/api/settings/ignore-quota-check", tags=["Local Settings"])
    async def get_ignore_quota_check():
        """Legacy preference retained for compatibility; local quota never blocks execution."""
        ensure_schema()
        return {"ignore_quota_check": local_ignore_quota_check()}

    @app.put("/api/settings/ignore-quota-check", tags=["Local Settings"])
    async def update_ignore_quota_check(payload: IgnoreQuotaSetting):
        """Persist the legacy preference without changing fixed account selection."""
        ensure_schema()
        with db() as c:
            c.execute(
                "INSERT INTO local_settings(key,value) VALUES('ignore_quota_check',?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                ("1" if payload.ignore_quota_check else "0",),
            )
        return {"ignore_quota_check": payload.ignore_quota_check}


    @app.get("/api/settings/account-switch", tags=["Local Settings"])
    async def get_account_switch_setting():
        ensure_schema()
        return account_switch_settings()

    @app.put("/api/settings/account-switch", tags=["Local Settings"])
    async def update_account_switch_setting(payload: AccountSwitchSetting):
        ensure_schema()
        with db() as c:
            c.executemany(
                "INSERT INTO local_settings(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                [
                    ("account_switch_detection_pattern", payload.detection_pattern),
                    ("account_switch_max_switches", str(payload.max_switches)),
                    ("daily_quota_detection_pattern", payload.daily_quota_detection_pattern),
                    ("rolling_quota_detection_pattern", payload.rolling_quota_detection_pattern),
                    ("account_switch_rules", json.dumps(
                        [rule.model_dump() for rule in payload.rules],
                        ensure_ascii=False,
                    )),
                ],
            )
        return account_switch_settings()

    @app.get("/api/settings/account-switch-rules", tags=["Local Settings"])
    async def get_account_switch_rules():
        ensure_schema()
        return {"rules": account_switch_settings()["rules"]}

    @app.put("/api/settings/account-switch-rules", tags=["Local Settings"])
    async def update_account_switch_rules(payload: list[AccountSwitchRule] | dict):
        ensure_schema()
        if isinstance(payload, dict):
            raw_rules = payload.get("rules", payload.get("regex_rules", []))
            try:
                rules = [AccountSwitchRule.model_validate(item) for item in raw_rules]
            except (TypeError, ValidationError) as exc:
                raise HTTPException(422, "正则动作规则格式无效") from exc
        else:
            rules = payload
        if len(rules) > 50:
            raise HTTPException(422, "最多只能设置 50 条正则动作规则")
        with db() as c:
            c.execute(
                "INSERT INTO local_settings(key,value) VALUES('account_switch_rules',?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (json.dumps([rule.model_dump() for rule in rules], ensure_ascii=False),),
            )
        return {"rules": account_switch_settings()["rules"]}

    def fingerprint(req):
        # Display naming is metadata, not generation input; changing it must not break
        # idempotent reuse of an already submitted H3 task.
        val = req.model_dump(exclude={"job_id", "idempotency_key", "auto_start", "task_name", "model", "result_push_url", "result_push_token"})
        return hashlib.sha256(json.dumps(val, sort_keys=True, ensure_ascii=False).encode()).hexdigest()

    def resolve_assets(req):
        ids = [x for x in [req.first_frame_asset_id, req.last_frame_asset_id] if x] + req.reference_asset_ids
        out = {}
        with db() as c:
            for aid in ids:
                r = c.execute("SELECT stored_path FROM video_web_assets WHERE id=?", (aid,)).fetchone()
                if not r: raise HTTPException(422, f"素材不存在: {aid}")
                p = resolved_path(r["stored_path"], asset_dir)
                if not p.is_file(): raise HTTPException(422, f"素材文件不存在: {aid}")
                out[aid] = p
        return out

    def emit(jobid, status, msg="", code="", result=None, url="", result_source="web_automated"):
        now = ts()
        retryable = {
            "RECALL_EXCEPTION", "RESULT_NOT_READY", "WAIT_TIMEOUT",
            "WEB_AUTOMATION_ERROR", "WORKER_EXCEPTION",
        }
        with db() as c:
            previous = c.execute(
                "SELECT status,account_id FROM jobs WHERE id=?", (jobid,)
            ).fetchone()
            web_previous = c.execute(
                "SELECT phase,phase_started_at,attempt FROM video_web_jobs WHERE job_id=?",
                (jobid,),
            ).fetchone()
            prior_status = previous["status"] if previous else ""
            c.execute("UPDATE jobs SET status=?,updated_at=?,error_message=? WHERE id=?",
                      (status, now, msg if status in ("needs_review", "stopped") else "", jobid))
            old_phase = web_previous["phase"] if web_previous else ""
            phase_started = now
            if (web_previous and old_phase == status
                    and (web_previous["phase_started_at"] or "")):
                phase_started = web_previous["phase_started_at"]
            c.execute(
                "UPDATE video_web_jobs SET phase=?,phase_started_at=?,"
                "last_heartbeat_at=? WHERE job_id=?",
                (status, phase_started, now, jobid),
            )
            if code:
                delay = 0
                if code in retryable:
                    attempt = int(web_previous["attempt"] or 0) if web_previous else 0
                    delay = min(300, 15 * (2 ** min(attempt, 4)))
                next_retry = (
                    (datetime.now(timezone.utc) + timedelta(seconds=delay))
                    .isoformat(timespec="seconds")
                    if delay else ""
                )
                c.execute(
                    "UPDATE video_web_jobs SET error_code=?,error_class=?,"
                    "next_retry_at=? WHERE job_id=?",
                    (code, code, next_retry, jobid),
                )
            elif status not in ("needs_review", "stopped"):
                c.execute(
                    "UPDATE video_web_jobs SET error_code='',error_class='',"
                    "next_retry_at='' WHERE job_id=?",
                    (jobid,),
                )
            if url:
                session_url, session_id = session_binding(url)
                c.execute(
                    "UPDATE video_web_jobs SET web_page_url=?,session_url=?,session_id=? "
                    "WHERE job_id=?",
                    (url, session_url, session_id, jobid),
                )
            if result:
                relative = stored_path(Path(result["output"]), downloads)
                c.execute("UPDATE jobs SET video_path=? WHERE id=?", (relative, jobid))
                result_url = result["web_page_url"]
                session_url, session_id = session_binding(result_url)
                c.execute(
                    "UPDATE video_web_jobs SET video_url=?,web_page_url=?,session_url=?,"
                    "session_id=?,error_code='',result_source=? WHERE job_id=?",
                    (result["video_url"], result_url, session_url, session_id,
                     result_source, jobid),
                )
            c.execute("INSERT INTO video_web_events(job_id,status,message,timestamp) VALUES(?,?,?,?)",
                      (jobid,status,msg,now))
            settle_quota(c, jobid, status, prior_status=prior_status, error_code=code)
        if status in ("downloaded", "stopped"):
            schedule_processing_release(jobid)
            schedule_account_release(previous["account_id"] if previous else "", jobid)
        elif status in ("needs_review", MANUAL_WAIT):
            # Hand-off to a human ends the machine phase. The account/page may
            # stay reserved for review, but the processing slot must be freed.
            schedule_processing_release(jobid)

    def detail(jobid):
        row = get_job(jobid)
        with db() as c:
            extra = c.execute("SELECT * FROM video_web_jobs WHERE job_id=?", (jobid,)).fetchone()
            quota = quota_summary(c, row["account_id"]) if row["account_id"] else None
        if not extra: raise HTTPException(404, "不是网页视频任务")
        val = serialize(row)
        val["web"] = dict(extra)
        val["web"]["assets"] = json.loads(val["web"].pop("assets_json") or "{}")
        val["web"].pop("request_fingerprint", None)
        val["web"].pop("quota_day", None)
        val["web"]["quota_state"] = val["web"].get("quota_state") or ""
        val["web"]["archived_at"] = val["web"].get("archived_at") or ""
        # 归档是用户手动动作：downloaded 只表示处理完，archived_at 非空才进入“已归档”。
        val["archived"] = bool(val["web"]["archived_at"])
        val["web"].pop("recall_token", None)
        val["web"].pop("result_push_token", None)
        val["web"].pop("extension_binding_token", None)
        val["task_name"] = val["web"].get("task_name") or ""
        val["video_file_url"] = f"/api/jobs/{jobid}/video" if row["video_path"] else None
        if quota: val["quota"] = quota
        return val


    async def record_action_failure(
        jobid: str,
        exc: BaseException,
        *,
        error_code: str = "",
        error_message: str = "",
        url: str = "",
    ) -> None:
        """Persist a failed manual action for human review."""
        code = error_code or error_code_from_exception(exc)
        detail = str(
            error_message
            or getattr(exc, "detail", "")
            or exc
            or type(exc).__name__
        )[:350]
        try:
            current = get_job(jobid)
        except Exception:
            current = None
        current_status = current["status"] if current else ""
        if current_status != "stopped":
            try:
                emit(jobid, "needs_review", detail, code=code, url=url)
            except Exception:
                logger.exception(
                    "Could not persist manual action failure for job %s", jobid
                )

    def assemble_req(jobid):
        with db() as c:
            r = c.execute("SELECT j.*, w.* FROM jobs j JOIN video_web_jobs w ON j.id=w.job_id WHERE j.id=?", (jobid,)).fetchone()
        if not r: raise HTTPException(404, "视频生成任务不存在")
        a = json.loads(r["assets_json"] or "{}")
        return VideoRequest(account_id=r["account_id"], project_id=r["project_id"], episode_id=r["episode_id"],
                            shot_id=r["shot_id"], prompt=r["prompt"], mode=r["mode"],
                            task_name=r["task_name"] or "", ratio=r["ratio"], duration=r["duration"],
                            model=(r["model"] or None), submit_mode=(r["submit_mode"] or "auto"),
                            result_push_url=(r["result_push_url"] or None),
                            result_push_token=(r["result_push_token"] or None), **a)

    def ensure_start_quota(jobid: str, account_id: str) -> None:
        """Record this job's quota reservation before its account Chrome opens."""
        with db() as c:
            w = c.execute(
                "SELECT duration,quota_day,quota_state FROM video_web_jobs WHERE job_id=?",
                (jobid,),
            ).fetchone()
            if not w:
                raise HTTPException(404, "视频生成任务不存在")
            if quota_held_today(w):
                return
            duration = int(w["duration"] or 0)
            day = local_day()
            previous_day = w["quota_day"] or ""
            state = w["quota_state"] or ""
            if previous_day and previous_day != day:
                if state in ("", "reserved"):
                    c.execute(
                        "UPDATE account_quota SET reserved_seconds=MAX(0,reserved_seconds-?) "
                        "WHERE account_id=? AND day=?",
                        (duration, account_id, previous_day),
                    )
                elif state == "unknown":
                    # 未成功下载的旧尝试不扣费；跨天启动前只释放旧预占。
                    c.execute(
                        "UPDATE account_quota SET reserved_seconds=MAX(0,reserved_seconds-?) "
                        "WHERE account_id=? AND day=?",
                        (duration, account_id, previous_day),
                    )
            reserve_quota(c, account_id, duration, day)
            c.execute(
                "UPDATE video_web_jobs SET quota_day=?,quota_state='reserved' WHERE job_id=?",
                (day, jobid),
            )

    def schedule_delivery(jobid: str) -> None:
        """Deliver to H3 after the worker is done, so a slow server cannot pin a job.

        The old code awaited push_result() inside the worker with a 600 s timeout:
        a hanging downstream held the account lane and the processing slot for up to
        ten minutes after the video was already archived.
        """

        async def deliver() -> None:
            try:
                await push_result(jobid)
            except HTTPException as exc:
                # Delivery failure never changes the generation's downloaded state.
                with db() as c:
                    c.execute(
                        "INSERT INTO video_web_events(job_id,status,message,timestamp) "
                        "VALUES(?,?,?,?)",
                        (jobid, "downloaded",
                         "视频已归档，但自动推送服务器失败：" + str(exc.detail)[:300],
                         ts()),
                    )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Background result delivery failed for %s", jobid)

        task = asyncio.create_task(deliver())
        background_tasks.add(task)
        task.add_done_callback(background_tasks.discard)

    async def notify_cancellation(jobid: str) -> bool:
        """Push a local operator cancellation back to its originating H3 task."""
        with db() as c:
            push = c.execute(
                "SELECT result_push_url,result_push_token,delivery_attempts "
                "FROM video_web_jobs WHERE job_id=?",
                (jobid,),
            ).fetchone()
        if not push or not push["result_push_url"]:
            return False

        target = authorized_callback_url(base, jobid, push["result_push_url"], push["result_push_token"])
        if not target:
            return False

        attempt = int(push["delivery_attempts"] or 0) + 1
        with db() as c:
            c.execute(
                "UPDATE video_web_jobs SET delivery_state='pending',"
                "delivery_attempts=?,delivery_error='',delivery_next_retry_at='' "
                "WHERE job_id=?",
                (attempt, jobid),
            )
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(15.0, connect=5.0), verify=service_tls(target)
            ) as client:
                response = await client.post(
                    target,
                    headers=callback_headers(push["result_push_token"]),
                    data={"status": "canceled", "error_code": USER_CANCELED},
                )
            if not response.is_success:
                raise RuntimeError(
                    f"H3 返回 HTTP {response.status_code}：{response.text[:300]}"
                )
        except Exception as exc:
            message = str(exc)[:500]
            with db() as c:
                c.execute(
                    "UPDATE video_web_jobs SET delivery_state='failed',"
                    "delivery_error=?,result_push_error=? WHERE job_id=?",
                    (message, message, jobid),
                )
                c.execute(
                    "INSERT INTO video_web_events(job_id,status,message,timestamp) "
                    "VALUES(?,?,?,?)",
                    (jobid, "stopped", f"任务已取消，但同步 H3 失败：{message}", ts()),
                )
            return False

        with db() as c:
            c.execute(
                "UPDATE video_web_jobs SET delivery_state='delivered',"
                "delivery_error='',delivery_next_retry_at='',result_push_error='' "
                "WHERE job_id=?",
                (jobid,),
            )
            c.execute(
                "INSERT INTO video_web_events(job_id,status,message,timestamp) "
                "VALUES(?,?,?,?)",
                (jobid, "stopped", "取消状态已同步到 H3", ts()),
            )
        return True

    async def finish_downloaded(jobid: str, message: str, result: dict,
                                result_source: str = "web_automated",
                                close_account_after: bool = False) -> None:
        """Archive the result, then run server delivery as an independent outbox."""
        emit(jobid, "downloaded", message, result=result, result_source=result_source)
        auto_push = False
        account_id = ""
        quota = None
        try:
            with db() as c:
                push = c.execute(
                    "SELECT submit_mode,result_push_url,result_push_token,"
                    "result_pushed_at,delivery_state,idempotency_key FROM video_web_jobs "
                    "WHERE job_id=?",
                    (jobid,),
                ).fetchone()
                job = c.execute(
                    "SELECT account_id FROM jobs WHERE id=?", (jobid,)
                ).fetchone()
                account_id = job["account_id"] if job and job["account_id"] else ""
                quota = quota_summary(c, account_id) if account_id else None
                if not push:
                    return
                configured = bool(push["result_push_url"])
                if push["result_pushed_at"]:
                    c.execute(
                        "UPDATE video_web_jobs SET delivery_state='delivered',"
                        "delivery_error='',delivery_next_retry_at='' WHERE job_id=?",
                        (jobid,),
                    )
                elif configured and not allow_auto_return(base, jobid, push["idempotency_key"], push["result_push_url"], push["result_push_token"]):
                    c.execute("UPDATE video_web_jobs SET delivery_state='held' WHERE job_id=?", (jobid,))
                elif configured and (push["submit_mode"] or "auto") == "auto":
                    c.execute(
                        "UPDATE video_web_jobs SET delivery_state='pending',"
                        "delivery_error='',delivery_next_retry_at='' WHERE job_id=?",
                        (jobid,),
                    )
                    auto_push = True
                elif not configured:
                    c.execute(
                        "UPDATE video_web_jobs SET delivery_state='not_requested' "
                        "WHERE job_id=?",
                        (jobid,),
                    )

            if auto_push:
                schedule_delivery(jobid)
            if quota:
                quota_note = (
                    f"额度已核对：剩余 {quota['remaining_seconds']} 秒 / "
                    f"{quota['daily_limit_seconds']} 秒"
                )
                with db() as c:
                    current = c.execute(
                        "SELECT status FROM jobs WHERE id=?", (jobid,)
                    ).fetchone()
                    c.execute(
                        "INSERT INTO video_web_events(job_id,status,message,timestamp) "
                        "VALUES(?,?,?,?)",
                        (jobid, current["status"] if current else "downloaded",
                         quota_note, ts()),
                    )
        finally:
            if close_account_after:
                schedule_idle_close(account_id, jobid)

    async def heartbeat_loop(jobid: str, stopped: asyncio.Event) -> None:
        try:
            interval = max(
                0.1, float(os.getenv("DOUBAO_HEARTBEAT_SECONDS", "15"))
            )
        except ValueError:
            interval = 15.0
        while not stopped.is_set():
            try:
                await asyncio.wait_for(stopped.wait(), timeout=interval)
            except asyncio.TimeoutError:
                with db() as c:
                    c.execute(
                        "UPDATE video_web_jobs SET last_heartbeat_at=? WHERE job_id=?",
                        (ts(), jobid),
                    )

    def retry_delay_seconds() -> float:
        try:
            return max(1.0, float(os.getenv("DOUBAO_RETRY_SECONDS", "60")))
        except ValueError:
            return 60.0

    def defer_job(jobid: str, message: str, extra_seconds: float = 0.0, *,
                  window_wait: bool = False) -> str:
        """Put a job back into the auto-retry queue without needing a human click.

        ``dispatched_at`` is deliberately kept: the queue tick will pick the job up
        again once ``next_retry_at`` passes. Repeated identical reasons do not spam
        the event log.
        """
        next_at = (
            datetime.now(timezone.utc)
            + timedelta(seconds=queue_retry_interval_seconds() if window_wait
                        else retry_delay_seconds() + extra_seconds)
        ).isoformat(timespec="seconds")
        now = ts()
        with db() as c:
            c.execute(
                "UPDATE jobs SET status='queued',updated_at=? WHERE id=?",
                (now, jobid),
            )
            c.execute(
                "UPDATE video_web_jobs SET phase='queued',next_retry_at=?,bypass_processing_limit=0 "
                "WHERE job_id=?",
                (next_at, jobid),
            )
            last = c.execute(
                "SELECT message FROM video_web_events WHERE job_id=? "
                "ORDER BY id DESC LIMIT 1",
                (jobid,),
            ).fetchone()
            if not last or last["message"] != message:
                c.execute(
                    "INSERT INTO video_web_events(job_id,status,message,timestamp) "
                    "VALUES(?,?,?,?)",
                    (jobid, "queued", message, now),
                )
        return next_at

    async def worker(
        jobid, req, avoid_account_id: str = "", *, operator_action: bool = False,
    ):
        heartbeat_stop = asyncio.Event()
        heartbeat_task = None
        account_claimed = False
        download_succeeded = False
        recovering_download = False
        ctx = None
        worker_error_code = ""
        worker_pause_until = ""
        worker_rule_action = ""
        worker_rule_pause_seconds = 0
        try:
            async with browser_slot(jobid, queued_worker=True):
                with db() as c:
                    row = c.execute(
                        "SELECT status,account_id FROM jobs WHERE id=?", (jobid,)
                    ).fetchone()
                if not row or row["status"] != "queued":
                    await release_processing_job(jobid)
                    return
                # The operator may choose or clear an account while this queued
                # worker waits for a processing slot. Always use the latest value.
                req.account_id = row["account_id"] or None
                # 已拿到处理名额：这是“进入处理前”分配账号的唯一位置。
                try:
                    if not req.account_id:
                        reusable = reusable_windows_only(processing_limit_bypassed(jobid))
                        req.account_id = allocate_account(jobid, reusable, avoid_account_id)
                        # Auto allocation must claim an idle account before binding
                        # it or reserving quota. Never queue behind a busy account.
                        if not await try_acquire_account_slot(jobid, req.account_id):
                            req.account_id = None
                            raise HTTPException(409, "账号已被其他任务占用，等待空闲账号")
                        account_claimed = True
                        current = get_job(jobid)
                        if not current or current["status"] != "queued" or current["account_id"]:
                            await release_processing_job(jobid)
                            return
                        ensure_start_quota(jobid, req.account_id)
                    else:
                        ensure_start_quota(jobid, req.account_id)
                except HTTPException as exc:
                    # 没有可用账号：留在自动重试队列里，由 queue tick 稍后
                    # 重派，不再把 dispatched_at 清掉等人来点第二次。
                    defer_job(
                        jobid,
                        f"暂无可用账号（{exc.detail}），后台自动重试",
                        window_wait=isinstance(exc, BrowserWindowsFull),
                    )
                    await release_processing_job(jobid)
                    return
                if not row["account_id"]:
                    with db() as c:
                        c.execute("UPDATE jobs SET account_id=?,updated_at=? WHERE id=?",
                                  (req.account_id, ts(), jobid))
                        c.execute("INSERT INTO video_web_events(job_id,status,message,timestamp) VALUES(?,?,?,?)",
                                  (jobid, "queued",
                                   f"进入处理前分配账号 {req.account_id}，并预占 {req.duration} 秒额度", ts()))
                account = get_account(req.account_id)
                idle_close = idle_close_tasks.pop(req.account_id, None)
                if idle_close is not None and not idle_close.done():
                    idle_close.cancel()
                apply_local_model(req)
                with db() as c:
                    c.execute(
                        "UPDATE video_web_jobs SET model=? WHERE job_id=?",
                        (req.model or "", jobid),
                    )
                # 同一账号只允许一个任务进入“正在处理”。如果账号正忙，先归还
                # 全局处理名额，在待处理状态等账号；拿到账号后再重新申请处理名额。
                if not account_claimed:
                    account_claimed = await try_acquire_account_slot(jobid, req.account_id)
                    if not account_claimed:
                        await release_processing_job(jobid)
                        account_claimed = await acquire_queued_account_slot(jobid, req.account_id)
                        if not account_claimed:
                            return
                        await acquire_processing_job(jobid, queued_worker=True)
                # The account can be paused while this worker waits for either slot.
                if account_value(get_account(req.account_id), "paused", 0):
                    current = get_job(jobid)
                    if current["status"] == "queued" and current["account_id"] == req.account_id:
                        defer_job(jobid, "账号已暂停使用，等待恢复后重新调度")
                    await release_processing_job(jobid)
                    return
                # Account ownership may have taken time. Recheck immediately before
                # claiming the job and reserving its browser, without yielding between.
                reusable = reusable_windows_only(processing_limit_bypassed(jobid))
                if reusable is not None and req.account_id not in reusable:
                    current = get_job(jobid)
                    if current and current["status"] == "queued" and current["account_id"] == req.account_id:
                        defer_job(jobid, "账号窗口已达并发上限，等待窗口关闭后自动重试", window_wait=True)
                    await release_processing_job(jobid)
                    return
                # Claim the persisted state last. If another action changed the job
                # while we waited, back out without starting.
                with db() as c:
                    # A queued worker may have been promoted to automatic execution
                    # by "next task" while waiting for processing/account ownership.
                    web_row = c.execute(
                        "SELECT submit_mode,bypass_processing_limit FROM video_web_jobs WHERE job_id=?",
                        (jobid,),
                    ).fetchone()
                    if not operator_action and web_row and web_row["bypass_processing_limit"]:
                        req.submit_mode = web_row["submit_mode"] or "auto"
                    claimed = c.execute(
                        "UPDATE jobs SET status='opening',updated_at=? "
                        "WHERE id=? AND status='queued' AND account_id=?",
                        (ts(), jobid, req.account_id))
                    if not claimed.rowcount:
                        await release_processing_job(jobid)
                        return
                    now = ts()
                    c.execute(
                        "UPDATE video_web_jobs SET "
                        "attempt=COALESCE(attempt,0)+1,phase='opening',"
                        "phase_started_at=?,last_heartbeat_at=?,"
                        "error_code='',error_class='',next_retry_at='' "
                        "WHERE job_id=?",
                        (now, now, jobid),
                    )
                    c.execute(
                        "INSERT INTO video_web_events(job_id,status,message,timestamp) "
                        "VALUES(?,?,?,?)",
                        (jobid, "opening",
                         "已登记账号任务，开始操作任务专属网页", now),
                    )
                heartbeat_task = asyncio.create_task(
                    heartbeat_loop(jobid, heartbeat_stop)
                )
                assets = resolve_assets(req)
                ctx = await open_job_browser(jobid, req.account_id)
                target = downloads / "library" / safe(req.project_id) / safe(req.episode_id) / safe(req.shot_id or jobid) / (jobid + ".mp4")

                async def status(s, msg):
                    emit(jobid, s, msg)

                async def page_url(url):
                    emit(jobid, "submitting", "任务页已记录", url=url)
                    with db() as c:
                        c.execute(
                            "UPDATE video_web_jobs SET submission_state='submitted' WHERE job_id=?",
                            (jobid,),
                        )

                async def binding(card_index):
                    with db() as c:
                        c.execute(
                            "UPDATE video_web_jobs SET result_card_index=? "
                            "WHERE job_id=?",
                            (card_index, jobid),
                        )

                async def manual_ready(page, state):
                    await bind_task_page(jobid, page)
                    url, session_id = session_binding(state.get("url") or "")
                    with db() as c:
                        c.execute(
                            "UPDATE video_web_jobs SET web_page_url=?,session_url=?,"
                            "session_id=?,result_card_index=? WHERE job_id=?",
                            (url, url, session_id,
                             int(state.get("videoCards") or 0), jobid),
                        )
                        c.execute(
                            "UPDATE video_web_jobs SET submission_state='prepared' WHERE job_id=?",
                            (jobid,),
                        )
                    emit(
                        jobid, MANUAL_WAIT,
                        "已把提示词和素材填入豆包输入框（未发送）；请在豆包网页亲自发送，"
                        "生成完成后回到管理台点击“关联下载”。",
                        url=url,
                    )

                async def task_page(page):
                    await bind_task_page(jobid, page)

                req._submit_entry = local_video_submit_entry()
                try:
                    switch_settings = account_switch_settings()
                    req._account_switch_detection_pattern = switch_settings["detection_pattern"]
                    req._daily_quota_detection_pattern = switch_settings["daily_quota_detection_pattern"]
                    req._rolling_quota_detection_pattern = switch_settings["rolling_quota_detection_pattern"]
                    req._account_switch_rules = switch_settings.get("rules", [])
                    result = await perform(
                        ctx, req, assets, target, status, page_url, binding,
                        on_manual_ready=manual_ready,
                        confirmation_text=default_confirmation_text(),
                        close_on_success=False, on_review_page=task_page,
                    )
                except ReviewNeeded as error:
                    if not can_resume_download(jobid, error):
                        raise
                    # The worker still owns this account and processing slot.
                    # Reuse the takeover resume path without submitting again.
                    recovering_download = True
                    token = claim_recall(jobid)
                    try:
                        await recall_bound_result(jobid, req.account_id, token, False, operator_action, error)
                        download_succeeded = True
                    finally:
                        release_recall(jobid, token)
                    return
                if result.get("manual"):
                    return
                await automatic_step_delay(req.submit_mode or "auto")
                await finish_downloaded(
                    jobid, "已下载并校验视频", result,
                    close_account_after=False,
                )
                download_succeeded = True
        except ReviewNeeded as e:
            emit(jobid, "needs_review", e.message, code=e.code)
            worker_error_code = e.code
            worker_pause_until = getattr(e, "pause_until", "") or ""
            worker_rule_action = getattr(e, "action", "") or ""
            worker_rule_pause_seconds = getattr(e, "pause_seconds", 0) or 0
        except Exception as e:
            emit(jobid, "needs_review", str(e)[:350], code="WORKER_EXCEPTION")
            worker_error_code = "WORKER_EXCEPTION"
        finally:
            heartbeat_stop.set()
            if heartbeat_task is not None:
                await asyncio.gather(heartbeat_task, return_exceptions=True)
            pending.pop(jobid, None)
            bound_page = prepared_pages.get(jobid)
            if bound_page is not None:
                try:
                    if bound_page.is_closed():
                        prepared_pages.pop(jobid, None)
                except Exception:
                    prepared_pages.pop(jobid, None)
            if account_claimed:
                await release_account_slot_if_finished(jobid, req.account_id)
            if worker_error_code == DAILY_QUOTA_EXHAUSTED and not recovering_download:
                await retry_after_daily_video_quota(jobid, req.account_id)
            elif worker_error_code == ROLLING_QUOTA_EXHAUSTED and not recovering_download:
                pause_account_until(req.account_id or "", worker_pause_until, jobid)
            elif (
                worker_error_code == ACCOUNT_SWITCH_RULE_MATCHED
                and not recovering_download
            ):
                if worker_rule_pause_seconds:
                    pause_account_for_seconds(
                        req.account_id or "", worker_rule_pause_seconds, jobid
                    )
                if worker_rule_action in ("switch", "pause_then_switch"):
                    await auto_switch_after_exception(
                        jobid, req.account_id or "", worker_error_code
                    )
            elif (
                worker_error_code
                and not recovering_download
                and worker_error_code == MODEL_SUBMISSION_UNSUPPORTED
            ):
                await auto_switch_after_exception(
                    jobid,
                    req.account_id or "",
                    worker_error_code,
                )
            if download_succeeded:
                await cleanup_downloaded_browser(jobid, req.account_id)

    def store_image_asset(blob: bytes, filename: str) -> str:
        """Validate an uploaded image blob and persist it under data/web_assets."""
        if not blob or len(blob) > MAX_IMAGE:
            raise HTTPException(413, "图片为空或超过15MB")
        try:
            with Image.open(io.BytesIO(blob)) as im:
                im.verify()
            with Image.open(io.BytesIO(blob)) as im:
                fmt = im.format
                if im.width < 128 or im.height < 128 or im.width > 8192 or im.height > 8192:
                    raise HTTPException(422, "图片尺寸要求为128～8192像素")
        except (UnidentifiedImageError, OSError, ValueError) as e:
            raise HTTPException(422, "不是有效图片") from e
        if fmt not in ("PNG", "JPEG", "WEBP"):
            raise HTTPException(422, "只接受 PNG/JPEG/WEBP 图片")
        ext = {"PNG": ".png", "JPEG": ".jpg", "WEBP": ".webp"}[fmt]
        sha = hashlib.sha256(blob).hexdigest()
        asset_id = "asset_" + uuid.uuid4().hex[:16]
        target = asset_dir / (asset_id + ext)
        target.write_bytes(blob)
        with db() as c:
            c.execute("INSERT INTO video_web_assets VALUES (?,?,?,?,?,?)",
                      (asset_id, sha, Path(filename or "upload").name,
                       stored_path(target, asset_dir), "image/" + fmt.lower(), ts()))
        return asset_id

    @app.post("/api/v1/videos/assets", status_code=201, tags=["Video Assets"])
    async def upload_asset(file: UploadFile = File(...), x_api_key: Optional[str] = Header(None)):
        auth(x_api_key); ensure_schema()
        blob = await file.read(MAX_IMAGE + 1)
        await file.close()
        asset_id = store_image_asset(blob, file.filename)
        return {"asset_id": asset_id, "filename": file.filename,
                "size": len(blob), "sha256": hashlib.sha256(blob).hexdigest()}

    def confirmation_presets():
        with db() as c:
            return [dict(row) for row in c.execute(
                "SELECT id,name,text,created_at,updated_at FROM confirmation_presets "
                "ORDER BY (id='preset_default') DESC,created_at,rowid")]

    def default_confirmation_text() -> str:
        with db() as c:
            preset_id = local_confirmation_preset_id()
            row = c.execute(
                "SELECT text FROM confirmation_presets WHERE id=?", (preset_id,)
            ).fetchone()
        text = (row["text"] if row else "").strip()
        if not text:
            raise RuntimeError("自动回复语预设不存在或内容为空")
        return text

    @app.get("/api/v1/videos/confirmation-presets", tags=["Doubao Web Video"])
    async def list_confirmation_presets(x_api_key: Optional[str] = Header(None)):
        auth(x_api_key); ensure_schema()
        return confirmation_presets()

    @app.post("/api/v1/videos/confirmation-presets", status_code=201, tags=["Doubao Web Video"])
    async def create_confirmation_preset(payload: ConfirmationPresetInput,
                                         x_api_key: Optional[str] = Header(None)):
        auth(x_api_key); ensure_schema()
        preset_id = "preset_" + uuid.uuid4().hex[:16]
        stamp = ts()
        with db() as c:
            c.execute("INSERT INTO confirmation_presets(id,name,text,created_at,updated_at) VALUES(?,?,?,?,?)",
                      (preset_id, payload.name.strip(), payload.text.strip(), stamp, stamp))
        return next(row for row in confirmation_presets() if row["id"] == preset_id)

    @app.put("/api/v1/videos/confirmation-presets/{preset_id}", tags=["Doubao Web Video"])
    async def update_confirmation_preset(preset_id: str, payload: ConfirmationPresetInput,
                                         x_api_key: Optional[str] = Header(None)):
        auth(x_api_key); ensure_schema()
        with db() as c:
            result = c.execute("UPDATE confirmation_presets SET name=?,text=?,updated_at=? WHERE id=?",
                               (payload.name.strip(), payload.text.strip(), ts(), preset_id))
            if not result.rowcount:
                raise HTTPException(404, "确认语预设不存在")
        return next(row for row in confirmation_presets() if row["id"] == preset_id)

    @app.delete("/api/v1/videos/confirmation-presets/{preset_id}", tags=["Doubao Web Video"])
    async def delete_confirmation_preset(preset_id: str,
                                         x_api_key: Optional[str] = Header(None)):
        auth(x_api_key); ensure_schema()
        if preset_id == "preset_default":
            raise HTTPException(409, "默认确认语可以编辑，但不能删除")
        with db() as c:
            count = c.execute("SELECT COUNT(*) FROM confirmation_presets").fetchone()[0]
            if count <= 1:
                raise HTTPException(409, "至少保留一个确认语预设")
            result = c.execute("DELETE FROM confirmation_presets WHERE id=?", (preset_id,))
            if not result.rowcount:
                raise HTTPException(404, "确认语预设不存在")
        return {"ok": True, "id": preset_id}

    def auto_select_account(jobid: str, excluded_account_id: str = "",
                            reusable_windows: set[str] | None = None,
                            excluded_account_ids: set[str] | None = None) -> str:
        """Choose the idle account with the greatest remaining quota, even if insufficient."""
        excluded = set(excluded_account_ids or ())
        if excluded_account_id:
            excluded.add(excluded_account_id)
        with db() as c:
            rows = c.execute("SELECT * FROM accounts WHERE archived=0 ORDER BY created_at ASC").fetchall()
        active_rows = [row for row in rows if not bool(account_value(row, "paused", 0))]
        if not rows:
            raise HTTPException(409, "没有可用账号，请先创建账号档案并登录豆包")
        if not active_rows:
            raise HTTPException(409, "所有账号均已暂停使用，请先恢复至少一个账号")
        # A queued account selection is not ownership. Count actual account locks
        # and persisted processing/review tasks, including after a service restart.
        busy = set(account_owners) | accounts_with_open_task_pages(jobid)
        with db() as c:
            placeholders = ",".join("?" for _ in account_holding_statuses)
            busy.update(row["account_id"] for row in c.execute(
                f"SELECT DISTINCT account_id FROM jobs WHERE status IN ({placeholders}) "
                "AND account_id IS NOT NULL",
                account_holding_statuses,
            ))
            candidates = []
            for r in active_rows:
                if (r["id"] in busy or r["id"] in excluded
                        or (reusable_windows is not None and r["id"] not in reusable_windows)):
                    continue
                quota = quota_summary(c, r["id"])
                if not quota["manually_exhausted"]:
                    candidates.append((r["id"], quota["remaining_seconds"]))
        if candidates:
            candidates.sort(key=lambda item: -item[1])
            return candidates[0][0]
        if reusable_windows is not None:
            raise BrowserWindowsFull()
        if excluded:
            raise HTTPException(409, "本任务已排除原账号，暂无其他可用的空闲账号")
        raise HTTPException(409, "暂无可用账号，正在处理、等待人工复查、留有其他任务标签页或已手动清理额度的账号不参与自动分配")

    # 供普通（非网页生成）任务在进入处理前分配账号：只需要时长即可挑账号并预占额度。
    def assign_account_for_job(jobid: str) -> Optional[str]:
        with db() as c:
            row = c.execute("SELECT account_id,status FROM jobs WHERE id=?", (jobid,)).fetchone()
            if not row:
                raise HTTPException(404, "分镜任务不存在")
            if row["account_id"]:
                if (account_slot_is_busy(row["account_id"], jobid)
                        or row["account_id"] in accounts_with_open_task_pages(jobid)):
                    raise HTTPException(409, "该账号仍被其他任务占用，请等待任务和标签页释放后再准备")
                return row["account_id"]
            if row["status"] not in ("queued", "ready"):
                return None
        account_id = auto_select_account(jobid)
        with db() as c:
            c.execute("UPDATE jobs SET account_id=?,updated_at=? WHERE id=?", (account_id, ts(), jobid))
            c.execute("INSERT INTO video_web_events(job_id,status,message,timestamp) VALUES(?,?,?,?)",
                      (jobid, "queued", f"进入处理前已分配账号 {account_id}", ts()))
        return account_id

    app.state.video_assign_account_for = assign_account_for_job

    def account_label(account_id: str) -> str:
        try:
            row = get_account(account_id)
        except HTTPException:
            return account_id
        return account_value(row, "name", "") or account_id

    def pause_account_until(
        account_id: str,
        pause_until: str,
        jobid: str = "",
        reason: str = "",
    ) -> bool:
        """Pause an account until an explicit expiry and persist its countdown."""
        if not account_id or not pause_until:
            return False
        try:
            expires = datetime.fromisoformat(pause_until.replace("Z", "+00:00"))
            if expires.tzinfo is None:
                expires = expires.replace(tzinfo=datetime.now().astimezone().tzinfo)
        except (TypeError, ValueError):
            return False
        if expires <= datetime.now(timezone.utc).astimezone(expires.tzinfo):
            return False
        message = reason or (
            f"账号 {account_label(account_id)} 近 7 天免费额度已用完，"
            f"暂停使用至 {pause_until}，到期后自动恢复"
        )
        with db() as c:
            changed = c.execute(
                "UPDATE accounts SET paused=1, paused_until=? WHERE id=?",
                (pause_until, account_id),
            )
            if not changed.rowcount:
                return False
            if jobid:
                row = c.execute("SELECT status FROM jobs WHERE id=?", (jobid,)).fetchone()
                if row:
                    c.execute(
                        "INSERT INTO video_web_events(job_id,status,message,timestamp) VALUES(?,?,?,?)",
                        (jobid, row["status"], message, ts()),
                    )
        return True

    def pause_account_for_seconds(account_id: str, seconds: int, jobid: str = "") -> bool:
        """Pause an account for a configured rule window and expose its expiry."""
        try:
            duration = max(0, int(seconds or 0))
        except (TypeError, ValueError):
            return False
        if duration <= 0:
            return False
        expires = datetime.now(timezone.utc).astimezone() + timedelta(seconds=duration)
        expires_text = expires.isoformat(timespec="seconds")
        return pause_account_until(
            account_id,
            expires_text,
            jobid,
            reason=(
                f"账号 {account_label(account_id)} 匹配正则动作，暂停使用 {duration} 秒，"
                f"至 {expires_text} 后自动恢复"
            ),
        )

    def pause_account_until_today_end(account_id: str, jobid: str = "") -> bool:
        """Pause a daily-quota account until the next local calendar day."""
        now = datetime.now().astimezone()
        tomorrow = (now + timedelta(days=1)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        expires_text = tomorrow.isoformat(timespec="seconds")
        return pause_account_until(
            account_id,
            expires_text,
            jobid,
            reason=(
                f"账号 {account_label(account_id)} 今日视频生成免费额度已用完，"
                f"暂停使用至 {expires_text}，到期后自动恢复"
            ),
        )

    def release_job_quota_hold(jobid: str) -> None:
        """Give back a reservation held by a job that never started executing."""
        with db() as c:
            row = c.execute(
                "SELECT j.account_id,w.duration,w.quota_day,w.quota_state "
                "FROM jobs j JOIN video_web_jobs w ON w.job_id=j.id WHERE j.id=?",
                (jobid,),
            ).fetchone()
            if not row or not row["account_id"]:
                return
            state = row["quota_state"] or ""
            duration = int(row["duration"] or 0)
            if duration <= 0 or state not in ("", "reserved"):
                return
            c.execute(
                "UPDATE account_quota SET reserved_seconds=MAX(0,reserved_seconds-?) "
                "WHERE account_id=? AND day=?",
                (duration, row["account_id"], row["quota_day"] or local_day()),
            )
            c.execute("UPDATE video_web_jobs SET quota_state='' WHERE job_id=?", (jobid,))

    def avoid_account_for(jobid: str) -> str:
        """For retry/copied jobs, the account used by the source job (to be avoided)."""
        with db() as c:
            web_row = c.execute(
                "SELECT avoid_account_id,retry_of_job_id FROM video_web_jobs WHERE job_id=?",
                (jobid,),
            ).fetchone()
            if not web_row:
                return ""
            if web_row["avoid_account_id"]:
                return web_row["avoid_account_id"]
            if not web_row["retry_of_job_id"]:
                return ""
            previous = c.execute(
                "SELECT account_id FROM jobs WHERE id=?", (web_row["retry_of_job_id"],)
            ).fetchone()
        return (previous["account_id"] or "") if previous else ""

    def release_queued_auto_account(jobid: str) -> None:
        """Undo old automatic queue bindings before resuming an orphaned worker.

        Existing events distinguish old auto-allocation from an operator's account
        selection. Explicit selections and unresolved quota states stay intact.
        """
        task = pending.get(jobid)
        if task is not None and not task.done():
            return
        with db() as c:
            row = c.execute(
                "SELECT j.status,j.account_id,w.quota_state FROM jobs j "
                "JOIN video_web_jobs w ON w.job_id=j.id WHERE j.id=?", (jobid,),
            ).fetchone()
            if (not row or row["status"] != "queued" or not row["account_id"]
                    or (row["quota_state"] or "") not in ("", "reserved", "released")):
                return
            event = c.execute(
                "SELECT message FROM video_web_events WHERE job_id=? AND ("
                "message LIKE '进入处理前分配账号 %' OR "
                "message LIKE '操作者把账号改为 %' OR "
                "message LIKE '操作者选择本号重新执行%' OR "
                "message LIKE '操作者取消账号%') ORDER BY id DESC LIMIT 1", (jobid,),
            ).fetchone()
        if not event or not event["message"].startswith(
            f"进入处理前分配账号 {row['account_id']}，"
        ):
            return
        release_job_quota_hold(jobid)
        with db() as c:
            c.execute("UPDATE jobs SET account_id=NULL,updated_at=? WHERE id=?", (ts(), jobid))
            c.execute(
                "UPDATE video_web_jobs SET quota_day='',quota_state='',model='' WHERE job_id=?",
                (jobid,),
            )
            c.execute(
                "INSERT INTO video_web_events(job_id,status,message,timestamp) VALUES(?,?,?,?)",
                (jobid, "queued", "已释放排队任务提前自动分配的账号和额度，等待空闲账号", ts()),
            )

    def parse_account_ids(raw: str | None) -> set[str]:
        if not raw:
            return set()
        try:
            value = json.loads(raw)
        except (TypeError, ValueError):
            return set()
        if not isinstance(value, list):
            return set()
        return {str(item).strip() for item in value if str(item).strip()}

    def record_excluded_accounts(c, jobid: str, *account_ids: str) -> set[str]:
        row = c.execute(
            "SELECT excluded_account_id,excluded_account_ids FROM video_web_jobs WHERE job_id=?",
            (jobid,),
        ).fetchone()
        excluded = parse_account_ids(row["excluded_account_ids"] if row else "")
        if row and row["excluded_account_id"]:
            excluded.add(row["excluded_account_id"])
        excluded.update(account_id for account_id in account_ids if account_id)
        latest = next((account_id for account_id in reversed(account_ids) if account_id),
                      row["excluded_account_id"] if row else "")
        c.execute(
            "UPDATE video_web_jobs SET excluded_account_id=?,excluded_account_ids=? WHERE job_id=?",
            (latest, json.dumps(sorted(excluded), ensure_ascii=False), jobid),
        )
        return excluded

    def allocate_account(jobid: str, reusable_windows: set[str] | None = None,
                         avoid_account_id: str = "") -> str:
        """Pick an idle account; the worker claims it before reserving quota."""
        with db() as c:
            row = c.execute(
                "SELECT excluded_account_id,excluded_account_ids FROM video_web_jobs WHERE job_id=?",
                (jobid,),
            ).fetchone()
        excluded_account_ids = parse_account_ids(row["excluded_account_ids"] if row else "")
        if avoid_account_id:
            excluded_account_ids.add(avoid_account_id)
        return auto_select_account(
            jobid,
            (row["excluded_account_id"] or "") if row else "",
            reusable_windows,
            excluded_account_ids,
        )

    # ---- 待处理任务的账号：建单不分配，进入处理前才分配 ----

    @app.get("/api/v1/videos/queue/status", tags=["Doubao Web Video"])
    async def queue_status(x_api_key: Optional[str] = Header(None)):
        """Queue overview: unassigned pending jobs wait for allocation; processing jobs hold accounts."""
        auth(x_api_key); ensure_schema()
        with db() as c:
            counts = {
                row["status"]: row["count"]
                for row in c.execute("SELECT status,COUNT(*) AS count FROM jobs GROUP BY status")
            }
            unassigned = c.execute(
                "SELECT COUNT(*) FROM jobs WHERE status IN ('queued','ready') AND account_id IS NULL"
            ).fetchone()[0]
            # 同为 queued，但含义不同：已放行的是在等名额/账号，未放行的在等人工点“进入调度”。
            dispatched = c.execute(
                "SELECT COUNT(*) FROM jobs j JOIN video_web_jobs w ON j.id=w.job_id "
                "WHERE j.status IN ('queued','ready') AND COALESCE(w.dispatched_at,'')!=''"
            ).fetchone()[0]
        processing = sum(counts.get(s, 0) for s in ACTIVE)
        pending = counts.get("queued", 0) + counts.get("ready", 0)
        return {"pending": pending,
                "pending_unassigned": unassigned,
                "pending_dispatched": dispatched,
                "pending_undispatched": pending - dispatched,
                "processing": processing,
                "processing_limit": local_processing_limit()}

    @app.post("/api/jobs/{jobid}/account", tags=["Doubao Web Video"])
    async def assign_queued_account(jobid: str, payload: QueueAccountRequest,
                                    x_api_key: Optional[str] = Header(None)):
        """Assign or clear the account of a job that has not started executing yet.

        Clearing the selection restores automatic allocation. A selected account is
        re-read and its quota is reserved only when the worker actually starts.
        """
        auth(x_api_key); ensure_schema()
        item = detail(jobid)
        if item["status"] not in ("queued", "ready"):
            raise HTTPException(409, "只有待处理任务可以更换账号；任务已开始执行")
        new_account = (payload.account_id or "").strip()
        changed_account = new_account != (item.get("account_id") or "")
        if new_account:
            account = get_account(new_account)
            if account["archived"]: raise HTTPException(409, "账号已归档")
            if bool(account_value(account, "paused", 0)):
                raise HTTPException(409, "账号已暂停使用，请先恢复账号")
        if changed_account:
            # 任务可能带着上一个账号的预占（显式指定账号建单的任务），换人时先归还。
            release_job_quota_hold(jobid)
        with db() as c:
            c.execute("UPDATE jobs SET account_id=?,updated_at=? WHERE id=?",
                      (new_account or None, ts(), jobid))
            if changed_account:
                c.execute("UPDATE video_web_jobs SET model='' WHERE job_id=?", (jobid,))
            c.execute("INSERT INTO video_web_events(job_id,status,message,timestamp) VALUES(?,?,?,?)",
                      (jobid, item["status"],
                       f"操作者把账号改为 {account_label(new_account)}" if new_account
                       else "操作者取消账号，任务将在进入处理前自动分配", ts()))
        if changed_account:
            async with account_condition:
                account_condition.notify_all()
        return detail(jobid)

    def job_video_path(jobid: str) -> Path | None:
        """Resolve a job's archived video on disk.

        ``video_path`` 历史上既可能相对 base 目录（自动下载写入），也可能相对
        downloads 目录（老数据/手工导入）。绝对路径直接使用；相对路径依次在
        base、downloads 下解析，都找不到再退回「当前工作目录」，避免因启动目录
        与挂载目录不一致而误判文件不存在。
        """
        row = get_job(jobid)
        raw = (row["video_path"] or "") if row else ""
        if not raw:
            return None
        path = Path(raw)
        if path.is_absolute():
            return path if path.is_file() else None
        for root in (base, downloads, Path.cwd()):
            candidate = root / raw
            try:
                candidate = candidate.resolve()
            except OSError:
                continue
            if candidate.is_file():
                return candidate
        return None

    @app.post("/api/jobs/{jobid}/archive", tags=["Doubao Web Video"])
    async def archive_finished_job(jobid: str, x_api_key: Optional[str] = Header(None)):
        """User action: move a finished job from 处理完 to 已归档."""
        auth(x_api_key); ensure_schema()
        item = detail(jobid)
        if item["web"].get("archived_at"):
            return item
        if item["status"] != "downloaded":
            raise HTTPException(409, "只有处理完（视频已下载校验）的任务可以归档")
        if jobid in pending and not pending[jobid].done():
            raise HTTPException(409, "任务仍在收尾（可能正在回推服务器），请稍后再归档")
        row = get_job(jobid)
        if not (row["video_path"] or ""):
            raise HTTPException(409, "任务还没有本地视频，不能归档")
        path = job_video_path(jobid)
        if path is None or path.stat().st_size <= 0:
            raise HTTPException(409, "本地视频文件不存在，请重新下载后再归档")
        with db() as c:
            now = ts()
            c.execute("UPDATE video_web_jobs SET archived_at=? WHERE job_id=?", (now, jobid))
            c.execute("INSERT INTO video_web_events(job_id,status,message,timestamp) VALUES(?,?,?,?)",
                      (jobid, "downloaded", "操作者手动归档", now))
        return detail(jobid)

    @app.delete("/api/jobs/{jobid}/archive", tags=["Doubao Web Video"])
    async def unarchive_job(jobid: str, x_api_key: Optional[str] = Header(None)):
        """User action: move a job back from 已归档 to 处理完 (files are kept)."""
        auth(x_api_key); ensure_schema()
        item = detail(jobid)
        if not item["web"].get("archived_at"):
            return item
        with db() as c:
            now = ts()
            c.execute("UPDATE video_web_jobs SET archived_at='' WHERE job_id=?", (jobid,))
            c.execute("INSERT INTO video_web_events(job_id,status,message,timestamp) VALUES(?,?,?,?)",
                      (jobid, item["status"], "操作者取消归档，任务回到处理完", now))
        return detail(jobid)

    def create_generation(req: VideoRequest, *, retry_of_job_id: str = "", avoid_account_id: str = "",
                          operator_action: bool = False):
        """Persist a generation request and optionally start it. Shared by the JSON and multipart entry points."""
        uses_local_defaults = req.submit_mode is None
        req.submit_mode = req.submit_mode or local_submit_mode()
        # 模型完全由本机设置决定，请求参数不参与选择。
        req.model = None
        # Explicit manual requests always wait for release, even with auto_start.
        if req.submit_mode == "manual" and not uses_local_defaults:
            req.auto_start = False
        # 建单阶段不分配账号：调用方显式给了账号就沿用，否则任务以“待分配账号”进入待处理，
        # 真正开始执行前（start_worker）才挑选账号并预占额度，避免账号和额度被排队任务提前占住。
        account = None
        if req.account_id:
            account = get_account(req.account_id)
            if account["archived"]: raise HTTPException(409, "账号已归档")
            if bool(account_value(account, "paused", 0)):
                raise HTTPException(409, "账号已暂停使用，请先恢复账号")
            apply_local_model(req)
        resolve_assets(req)
        fp = fingerprint(req)
        if req.idempotency_key:
            with db() as c:
                previous = c.execute("SELECT job_id,request_fingerprint FROM video_web_jobs WHERE idempotency_key=?",
                                     (req.idempotency_key,)).fetchone()
            if previous:
                if previous["request_fingerprint"] and previous["request_fingerprint"] != fp:
                    raise HTTPException(409, "幂等键已用于不同请求")
                if req.task_name.strip() or req.result_push_url:
                    with db() as c:
                        c.execute("""UPDATE video_web_jobs
                                     SET task_name=CASE WHEN task_name='' THEN ? ELSE task_name END,
                                         result_push_url=CASE WHEN ?!='' THEN ? ELSE result_push_url END,
                                         result_push_token=CASE WHEN ?!='' THEN ? ELSE result_push_token END
                                     WHERE job_id=?""",
                                  (req.task_name.strip(), req.result_push_url or "", req.result_push_url or "",
                                   req.result_push_token or "", req.result_push_token or "", previous["job_id"]))
                return detail(previous["job_id"])
        jobid = req.job_id or ("job_" + uuid.uuid4().hex[:12])
        stamp = ts()
        payload = req.model_dump(include={"first_frame_asset_id", "last_frame_asset_id", "reference_asset_ids"}, exclude_none=True)
        try:
            with db() as c:
                c.execute("INSERT INTO jobs(id,project_id,episode_id,shot_id,prompt,account_id,status,created_at,updated_at)"
                          " VALUES(?,?,?,?,?,?,'queued',?,?)",
                          (jobid, req.project_id, req.episode_id, req.shot_id, req.prompt, req.account_id, stamp, stamp))
                c.execute("INSERT INTO video_web_jobs(job_id,ratio,duration,idempotency_key,mode,assets_json,request_fingerprint,model,quota_day,quota_state,task_name,retry_of_job_id,submit_mode,result_push_url,result_push_token,avoid_account_id,excluded_account_ids)"
                          " VALUES(?,?,?,?,?,?,?,?,?,'',?,?,?,?,?,?,?)",
                          (jobid, req.ratio, req.duration, req.idempotency_key, req.mode, json.dumps(payload), fp,
                           req.model or "", "", req.task_name.strip(), retry_of_job_id, req.submit_mode,
                           req.result_push_url or "", req.result_push_token or "", avoid_account_id or "",
                           json.dumps([avoid_account_id], ensure_ascii=False) if avoid_account_id else "[]"))
                # 只有调用方显式指定账号时才在建单阶段预占额度；待分配任务等分配账号时再预占。
                if req.account_id:
                    reserve_quota(c, req.account_id, req.duration)
                    c.execute("UPDATE video_web_jobs SET quota_day=?, quota_state='reserved' WHERE job_id=?",
                              (local_day(), jobid))
        except sqlite3.IntegrityError:
            if req.idempotency_key:
                with db() as c:
                    existing = c.execute("SELECT job_id,request_fingerprint FROM video_web_jobs WHERE idempotency_key=?",
                                         (req.idempotency_key,)).fetchone()
                if existing:
                    if existing["request_fingerprint"] != fp: raise HTTPException(409, "幂等键冲突")
                    if req.task_name.strip() or req.result_push_url:
                        with db() as c:
                            c.execute("""UPDATE video_web_jobs
                                         SET task_name=CASE WHEN task_name='' THEN ? ELSE task_name END,
                                             result_push_url=CASE WHEN ?!='' THEN ? ELSE result_push_url END,
                                             result_push_token=CASE WHEN ?!='' THEN ? ELSE result_push_token END
                                         WHERE job_id=?""",
                                      (req.task_name.strip(), req.result_push_url or "", req.result_push_url or "",
                                       req.result_push_token or "", req.result_push_token or "", existing["job_id"]))
                    return detail(existing["job_id"])
            raise HTTPException(409, "任务冲突")
        emit(jobid, "queued",
             "手动任务已排队：点击“进入调度”后将自动准备并自动发送"
             if req.submit_mode == "manual" else "任务已写入持久化队列")
        # 保留旧版来源账号字段用于兼容，自动选号统一按剩余额度排序。
        if req.auto_start:
            start_worker(jobid, req, avoid_account_id, bypass_processing_limit=operator_action)
        return detail(jobid)

    @app.post("/api/v1/videos/generations", status_code=202, tags=["Doubao Web Video"])
    async def create(req: VideoRequest, x_api_key: Optional[str] = Header(None)):
        auth(x_api_key); ensure_schema(); ensure_accepting_tasks()
        return create_generation(req)

    def start_worker(
        jobid, req, avoid_account_id: str = "",
        *, force_automatic: bool = False, bypass_processing_limit: bool = False,
    ):
        """Admit a queued job to the processing queue.

        账号不在这里分配：任务先排队等处理名额，真正拿到名额、进入处理前那一刻
        才在 worker 里挑选账号并预占额度（见 worker 中的 allocate_account）。
        """
        # Keep persisted status queued until account and global processing slots are free.
        # 先挡住重复放行，避免重复请求写入额度预占或取消账号空闲关窗任务。
        task = pending.get(jobid)
        if task is not None and not task.done():
            raise HTTPException(409,"任务已经在等待或执行，拒绝重复提交")
        # 操作者在进入处理前手动指定过账号的，沿用那个账号；否则保持未分配。
        if not req.account_id:
            with db() as c:
                row = c.execute("SELECT account_id,status FROM jobs WHERE id=?", (jobid,)).fetchone()
            if not row:
                raise HTTPException(404, "分镜任务不存在")
            if row["status"] not in ("queued", "ready"):
                raise HTTPException(409, "任务当前状态不允许开始执行")
            if row["account_id"]:
                req.account_id = row["account_id"]
        if req.account_id:
            account = get_account(req.account_id)
            idle_close = idle_close_tasks.pop(req.account_id, None)
            if idle_close is not None and not idle_close.done():
                idle_close.cancel()
            if bool(account_value(account, "paused", 0)):
                raise HTTPException(409, "账号已暂停使用，请先恢复账号")
            apply_local_model(req)
        with db() as c:
            if req.account_id:
                c.execute(
                    "UPDATE video_web_jobs SET model=? WHERE job_id=?",
                    (req.model or "", jobid),
                )
            row = c.execute(
                "SELECT j.status,w.operator_takeover FROM jobs j JOIN video_web_jobs w ON w.job_id=j.id "
                "WHERE j.id=?", (jobid,),
            ).fetchone()
            if row and row["operator_takeover"]:
                raise HTTPException(409, "任务已由人工接管，请先恢复原任务流程")
            if not row or row["status"] != "queued":
                raise HTTPException(409,"任务可能已提交或处理中，拒绝重复提交")
        # 所有 409 都已发生，才落下“已交给调度器”的标记，避免留下无 worker 的放行记录。
        if req.account_id:
            ensure_start_quota(jobid, req.account_id)
        with db() as c:
            # 每次放行单独决定并发豁免，后台重派和重启恢复也要重新等名额。
            c.execute(
                "UPDATE video_web_jobs SET dispatched_at=?,dispatch_revoked=0,"
                "bypass_processing_limit=? WHERE job_id=?",
                (ts(), int(bypass_processing_limit), jobid),
            )
            if force_automatic:
                req.submit_mode = "auto"
                c.execute(
                    "UPDATE video_web_jobs SET submit_mode='auto' WHERE job_id=?",
                    (jobid,),
                )
        pending[jobid] = asyncio.create_task(
            worker(jobid, req, avoid_account_id, operator_action=bypass_processing_limit)
        )

    @app.get("/api/v1/videos/generations/{jobid}",tags=["Doubao Web Video"])
    async def query(jobid:str,x_api_key:Optional[str]=Header(None)):
        auth(x_api_key); ensure_schema(); return detail(jobid)

    @app.get("/api/v1/videos/generations/{jobid}/events",tags=["Doubao Web Video"])
    async def events(jobid:str,x_api_key:Optional[str]=Header(None)):
        auth(x_api_key); ensure_schema(); detail(jobid)
        with db() as c:
            return [dict(r) for r in c.execute("SELECT status,message,timestamp FROM video_web_events WHERE job_id=? ORDER BY id",(jobid,))]

    def extension_task_actions(item: dict) -> list[dict]:
        status = item.get("status") or ""
        web = item["web"]
        recalling = (web.get("recall_state") or "") == "recalling"
        takeover = bool(web.get("operator_takeover"))
        live_page = prepared_pages.get(item["id"])
        try:
            has_live_page = live_page is not None and not live_page.is_closed()
        except Exception:
            has_live_page = False
        has_page = bool(
            has_live_page
            or web.get("session_url")
            or web.get("web_page_url")
        )
        pending_status = status in ("queued", "ready")
        dispatched = pending_status and bool(web.get("dispatched_at"))
        can_prepare = status in (
            "queued", MANUAL_WAIT, "confirming", "generating", "needs_review", "stopped"
        )
        confirmation_ready = web.get("submission_state") == "submitted"
        first_key = "dispatch" if pending_status else "prepare"
        first_label = (
            "已放行 · 排队中" if dispatched
            else "进入调度" if pending_status
            else "提交素材"
        )
        return [
            {
                "key": first_key,
                "label": first_label,
                "enabled": takeover or (can_prepare and not dispatched),
                "reason": (
                    "任务已进入调度，无需重复点击" if dispatched else "当前状态不能提交素材"
                ),
                "confirm": "确认把当前任务交给调度器自动执行？" if pending_status
                else "确认按当前任务进度重新准备素材与提示词？",
            },
            {
                "key": "send",
                "label": "确认发送",
                "enabled": takeover or (status == MANUAL_WAIT and has_page),
                "reason": "仅已准备完成的任务可以确认发送",
                "confirm": "确认发送当前任务已经准备好的素材与提示词？",
            },
            {
                "key": "confirm",
                "label": "发送确认语",
                "enabled": takeover or (
                    has_page and (
                        status == MANUAL_WAIT
                        or (status in ("confirming", "needs_review") and confirmation_ready)
                    )
                ),
                "reason": "当前状态不能发送确认语",
                "confirm": "确认向当前任务网页发送所选确认语？此操作可能继续视频生成。",
            },
            {
                "key": "download",
                "label": "下载视频",
                "enabled": takeover or (
                    not recalling and status in (
                        "downloaded", "needs_review", "stopped", MANUAL_WAIT, "confirming", "generating"
                    ) and has_page
                ),
                "reason": (
                    "视频正在下载，请等待归档完成" if recalling else "当前任务还没有可关联的任务网页"
                ),
                "confirm": "",
            },
            {
                "key": "push",
                "label": "再次推送服务器" if web.get("result_pushed_at") else "推送服务器",
                "enabled": takeover or (
                    bool(item.get("video_path")) and bool(web.get("result_push_url"))
                ),
                "reason": "需要已归档视频和服务器推送配置",
                "confirm": "",
            },
        ]

    def next_pending_task(exclude_jobid: str = "", *, include_dispatched: bool = True) -> dict | None:
        """Return the earliest queued task eligible for this dispatch action."""
        with db() as c:
            row = c.execute(
                "SELECT j.id,j.account_id,j.project_id,j.episode_id,j.shot_id,"
                "COALESCE(w.task_name,'') AS task_name "
                "FROM jobs j JOIN video_web_jobs w ON w.job_id=j.id "
                "WHERE j.status='queued' AND j.id<>? "
                "AND COALESCE(w.operator_takeover,0)=0 AND COALESCE(w.bypass_processing_limit,0)=0 "
                "AND (? OR COALESCE(w.dispatched_at,'')='') "
                "ORDER BY j.created_at ASC,j.rowid ASC LIMIT 1",
                (exclude_jobid, include_dispatched),
            ).fetchone()
        return dict(row) if row else None

    def timer_has_window(task: dict) -> bool:
        reusable = reusable_windows_only(False)
        if reusable is None:
            return True
        if task["account_id"]:
            return task["account_id"] in reusable
        try:
            allocate_account(task["id"], reusable)
        except HTTPException:
            return False
        return True

    @app.get("/api/v1/extension/tasks/resolve", tags=["Chrome Extension"])
    async def resolve_extension_task(
        binding_token: str, x_api_key: Optional[str] = Header(None)
    ):
        """Resolve only an explicit tab binding; never infer a task from URL or title."""
        auth(x_api_key); ensure_schema()
        token = binding_token.strip()
        if len(token) < 32 or len(token) > 200:
            raise HTTPException(404, "当前网页没有有效的任务绑定")
        with db() as c:
            row = c.execute(
                "SELECT job_id FROM video_web_jobs WHERE extension_binding_token=?",
                (token,),
            ).fetchone()
            if not row:
                raise HTTPException(404, "当前网页没有绑定分镜任务")
            recent = c.execute(
                "SELECT status,message,timestamp FROM video_web_events "
                "WHERE job_id=? ORDER BY id DESC LIMIT 10",
                (row["job_id"],),
            ).fetchall()
        item = detail(row["job_id"])
        account_id = item.get("account_id") or ""
        account_name = account_id
        can_pause = False
        if account_id:
            try:
                account = get_account(account_id)
                account_name = account_value(account, "name", "") or account_id
                can_pause = not account_value(account, "paused", 0)
            except HTTPException:
                pass
        events_out = [dict(event) for event in reversed(recent)]
        last_event = events_out[-1] if events_out else {}
        next_task = next_pending_task(item["id"])
        takeover_active = bool(item["web"].get("operator_takeover"))
        manual_controls = []
        if takeover_active:
            manual_controls.append({
                "key": "resume_takeover",
                "label": "恢复原任务流程",
                "enabled": True,
                "reason": "",
                "confirm": "结束人工接管并恢复原任务流程？已提交的任务将继续等待原结果。",
            })
        else:
            manual_controls.append({
                "key": "takeover",
                "label": "人工接管",
                "enabled": True,
                "reason": "",
                "confirm": "确认暂停当前任务的自动网页操作并由人工接管？同账号其他任务不受影响。",
            })
        manual_controls.extend([{
            "key": "exhaust_quota",
            "label": "额度清理",
            "enabled": bool(account_id),
            "reason": "" if account_id else "当前任务尚未分配账号",
            "confirm": "将当前账号的今日剩余额度调整到比当前任务时长少 1 秒；不会自动换号或重启任务。",
        }, {
            "key": "pause_account",
            "label": "暂停使用",
            "enabled": can_pause,
            "reason": "" if can_pause else ("账号已暂停或不可用" if account_id else "当前任务尚未分配账号"),
            "confirm": "暂停当前账号接收新任务。可在账号管理中点击“恢复使用”。",
        }, {
            "key": "restart_auto",
            "label": "换号自动执行",
            "enabled": True,
            "reason": "",
            "confirm": "确认关闭原账号窗口后进入自动分配并执行？本任务将排除原账号，无其他可用账号时继续排队。运行中的任务会先停止；已归档任务除外。",
        }, {
            "key": "restart_same_account",
            "label": "本号重新执行",
            "enabled": bool(account_id) and item["status"] != "downloaded",
            "reason": "当前任务尚未分配账号" if not account_id else (
                "任务已下载完成" if item["status"] == "downloaded" else ""
            ),
            "confirm": "停止当前任务的旧执行，使用本账号按原参数重新提交。可超出全局并发上限，账号被其他任务占用时仍需等待。",
        }, {
            "key": "next_task",
            "label": "下一个任务",
            "enabled": next_task is not None,
            "reason": "" if next_task else "待处理队列中没有可手动放行的任务",
            "confirm": "确认自动执行下一个任务？不受并发数量限制，保留原有账号选择；同一账号仍需等待空闲。",
        }])
        return {
            "job_id": item["id"],
            "next_task_job_id": next_task["id"] if next_task else "",
            "next_task_timer": next_task_timer(),
            "processing_limit": local_processing_limit(),
            "account_id": item.get("account_id") or "",
            "account_name": account_name,
            "project_id": item.get("project_id") or "",
            "episode_id": item.get("episode_id") or "",
            "shot_id": item.get("shot_id") or "",
            "task_name": item.get("task_name") or "",
            "status": item.get("status") or "",
            "submit_mode": item["web"].get("submit_mode") or "auto",
            "recall_state": item["web"].get("recall_state") or "",
            "error_code": item["web"].get("error_code") or "",
            "error_message": item.get("error_message") or "",
            "updated_at": item.get("updated_at") or "",
            "last_action_at": last_event.get("timestamp") or item.get("updated_at") or "",
            "last_action": last_event.get("message") or "",
            "events": events_out,
            "actions": extension_task_actions(item),
            "confirmation_presets": confirmation_presets(),
            "takeover": {
                "active": bool(item["web"].get("operator_takeover")),
                "previous_status": item["web"].get("takeover_status") or "",
                "can_takeover": not takeover_active,
                "can_resume": bool(item["web"].get("operator_takeover")),
            },
            "manual_controls": manual_controls,
        }

    def clear_job_account_quota(jobid: str, *, clear_exhausted_mark: bool = True):
        """Keep the bound account just below the current task's required quota."""
        item = detail(jobid)
        account_id = item.get("account_id") or ""
        if not account_id:
            raise HTTPException(409, "当前任务尚未分配账号")
        get_account(account_id)
        day = local_day()
        duration = int(item["web"].get("duration") or 0)
        if duration <= 0:
            raise HTTPException(409, "当前任务时长无效，无法清理额度")
        target_remaining = max(0, duration - 1)
        with db() as c:
            c.execute("BEGIN IMMEDIATE")
            if clear_exhausted_mark:
                c.execute(
                    "DELETE FROM local_settings WHERE key=?",
                    (quota_exhausted_setting_key(account_id, day),),
                )
            web_quota = c.execute(
                "SELECT quota_day,quota_state FROM video_web_jobs WHERE job_id=?",
                (jobid,),
            ).fetchone()
            quota_row = c.execute(
                "SELECT reserved_seconds,consumed_seconds FROM account_quota "
                "WHERE account_id=? AND day=?",
                (account_id, day),
            ).fetchone()
            reserved = int(quota_row["reserved_seconds"] or 0) if quota_row else 0
            consumed = int(quota_row["consumed_seconds"] or 0) if quota_row else 0
            quota_state = (web_quota["quota_state"] or "") if web_quota else ""
            quota_day = (web_quota["quota_day"] or "") if web_quota else ""
            current_hold = (
                min(duration, reserved)
                if quota_day == day and quota_state in ("", "reserved", "unknown")
                else 0
            )
            reserved_after_current_task = max(0, reserved - current_hold)
            adjusted_consumed = max(
                consumed,
                account_daily_limit(c, account_id) - reserved_after_current_task - target_remaining,
            )
            c.execute(
                "INSERT INTO account_quota(account_id,day,reserved_seconds,consumed_seconds) "
                "VALUES(?,?,0,?) ON CONFLICT(account_id,day) DO UPDATE SET "
                "consumed_seconds=excluded.consumed_seconds",
                (account_id, day, adjusted_consumed),
            )
            c.execute(
                "INSERT INTO video_web_events(job_id,status,message,timestamp) VALUES(?,?,?,?)",
                (
                    jobid,
                    item["status"],
                    f"已清理账号 {account_label(account_id)} 今日额度："
                    f"换号释放当前任务占用后，剩余额度不高于 {target_remaining} 秒",
                    ts(),
                ),
            )
            quota = quota_summary(c, account_id, day)
        return {
            "ok": True,
            "account_id": account_id,
            "day": day,
            "quota": quota,
            "message": (
                f"额度已清理：换号后当前账号剩余额度不高于 {target_remaining} 秒，"
                f"比本任务 {duration} 秒少 1 秒"
            ),
        }

    @app.post("/api/v1/videos/generations/{jobid}/exhaust-account-quota", tags=["Chrome Extension"])
    async def exhaust_account_quota(jobid: str, x_api_key: Optional[str] = Header(None), zero: bool = False):
        if zero:
            return await pause_task_account(jobid, x_api_key)
        auth(x_api_key); ensure_schema()
        return clear_job_account_quota(jobid)

    @app.post("/api/v1/videos/generations/{jobid}/pause-account", tags=["Chrome Extension"])
    async def pause_task_account(jobid: str, x_api_key: Optional[str] = Header(None)):
        auth(x_api_key); ensure_schema()
        item = detail(jobid)
        account_id = item.get("account_id") or ""
        if not account_id:
            raise HTTPException(409, "当前任务尚未分配账号")
        message = f"账号 {account_label(account_id)} 已暂停使用，可在账号管理中恢复"
        with db() as c:
            if not c.execute("UPDATE accounts SET paused=1, paused_until='' WHERE id=?", (account_id,)).rowcount:
                raise HTTPException(404, "账号不存在")
            c.execute(
                "INSERT INTO video_web_events(job_id,status,message,timestamp) VALUES(?,?,?,?)",
                (jobid, item["status"], message, ts()),
            )
        return {"ok": True, "account_id": account_id, "paused": True, "message": message,
                "day": item["quota"]["day"], "quota": item["quota"]}

    @app.post("/api/v1/videos/generations/{jobid}/start",tags=["Doubao Web Video"])
    async def start(jobid: str, operator_action: OperatorAction = False,
                    x_api_key: Optional[str] = Header(None)):
        auth(x_api_key); ensure_schema()
        req = assemble_req(jobid)
        resolve_assets(req)
        if req.account_id and get_account(req.account_id)["archived"]: raise HTTPException(409,"账号已归档")
        start_worker(jobid, req, avoid_account_for(jobid), bypass_processing_limit=operator_action)
        return detail(jobid)

    # Cached extension workers can POST a dispatch action but cannot PATCH settings.
    @app.post("/api/v1/videos/generations/__next_task_timer__{patch}/dispatch", include_in_schema=False)
    async def update_timer_from_legacy_panel(patch: str, x_api_key: Optional[str] = Header(None)):
        try:
            payload = NextTaskTimerUpdate.model_validate_json(patch)
        except ValidationError:
            raise HTTPException(422, "全局定时设置无效")
        return await update_next_task_timer(payload, x_api_key)

    @app.post("/api/v1/videos/generations/__processing_limit__{limit}/dispatch", include_in_schema=False)
    async def update_limit_from_legacy_panel(limit: int, x_api_key: Optional[str] = Header(None)):
        auth(x_api_key)
        if limit < 0:
            raise HTTPException(422, "并发数必须是非负整数")
        return await update_processing_limit(ProcessingLimitSetting(processing_limit=limit))

    @app.post("/api/v1/videos/generations/{jobid}/dispatch", tags=["Doubao Web Video"])
    async def dispatch_job(jobid: str, operator_action: OperatorAction = False,
                           x_api_key: Optional[str] = Header(None)):
        """把待处理任务放行进入调度队列，保留任务既定的执行方式。"""
        quota_job_prefix = "__exhaust_quota__"
        if jobid.startswith(quota_job_prefix):
            return await exhaust_account_quota(
                jobid.removeprefix(quota_job_prefix), x_api_key
            )
        for prefix in ("__pause_account__", "__zero_quota__"):
            if jobid.startswith(prefix):
                return await pause_task_account(jobid.removeprefix(prefix), x_api_key)
        auth(x_api_key); ensure_schema()
        item = detail(jobid)
        if item["status"] not in ("queued", "ready"):
            raise HTTPException(409, "只有待处理任务可以进入调度")
        task = pending.get(jobid)
        if task is not None and not task.done():
            raise HTTPException(409, "任务已经在等待或执行，无需重复进入调度")
        req = assemble_req(jobid)
        resolve_assets(req)
        if req.account_id and get_account(req.account_id)["archived"]:
            raise HTTPException(409, "账号已归档")
        # 调度只负责放行，不覆盖建单时保存的自动/人工执行方式。
        start_worker(jobid, req, avoid_account_for(jobid), bypass_processing_limit=operator_action)
        return detail(jobid)

    @app.post("/api/v1/videos/generations/{jobid}/undispatch", tags=["Doubao Web Video"])
    async def undispatch_job(jobid: str, x_api_key: Optional[str] = Header(None)):
        """Withdraw a waiting task from dispatch without canceling the task itself."""
        auth(x_api_key); ensure_schema()
        item = detail(jobid)
        if item["status"] not in ("queued", "ready"):
            raise HTTPException(409, "任务已开始处理，不能取消放行；如需停止请使用取消任务")
        if not item["web"].get("dispatched_at"):
            return item
        # Persist before awaiting worker cleanup so a queue tick cannot re-admit it.
        with db() as c:
            c.execute(
                "UPDATE video_web_jobs SET dispatched_at='',dispatch_revoked=1,"
                "bypass_processing_limit=0,next_retry_at='' WHERE job_id=?", (jobid,),
            )
        task = pending.get(jobid)
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if pending.get(jobid) is task:
            pending.pop(jobid, None)
        await release_processing_job(jobid)
        account_id = item.get("account_id") or ""
        if account_id:
            await release_account_slot(jobid, account_id)
        release_queued_auto_account(jobid)
        release_job_quota_hold(jobid)
        with db() as c:
            # Empty state with today's quota_day is a legacy reservation marker.
            # Mark the release explicitly so a later dispatch reserves again.
            c.execute(
                "UPDATE video_web_jobs SET quota_state='released' "
                "WHERE job_id=? AND COALESCE(quota_state,'')=''", (jobid,),
            )
            now = ts()
            c.execute("UPDATE jobs SET updated_at=? WHERE id=?", (now, jobid))
            c.execute(
                "INSERT INTO video_web_events(job_id,status,message,timestamp) VALUES(?,?,?,?)",
                (jobid, item["status"], "已取消放行，任务回到待处理，等待再次进入调度", now),
            )
        return detail(jobid)

    @app.post("/api/v1/videos/generations/{jobid}/dispatch-next", tags=["Doubao Web Video"])
    async def dispatch_next_job(jobid: str, operator_action: OperatorAction = False,
                                x_api_key: Optional[str] = Header(None)):
        """Dispatch the oldest queued task. A click may also promote a waiting worker."""
        auth(x_api_key); ensure_schema(); detail(jobid)
        async with dispatch_and_refresh_timer():
            next_task = next_pending_task(jobid, include_dispatched=operator_action)
            if next_task is None:
                raise HTTPException(409, "待处理队列中没有可手动放行的任务")
            return await dispatch_selected_task(next_task, bypass_processing_limit=operator_action)

    async def dispatch_selected_task(next_task: dict, *, bypass_processing_limit: bool):
        next_jobid = next_task["id"]
        req = assemble_req(next_jobid)
        resolve_assets(req)
        if req.account_id and get_account(req.account_id)["archived"]:
            raise HTTPException(409, "账号已归档")
        task = pending.get(next_jobid)
        if bypass_processing_limit and task is not None and not task.done():
            async with processing_condition:
                with db() as c:
                    c.execute(
                        "UPDATE video_web_jobs SET bypass_processing_limit=1,submit_mode='auto',next_retry_at='' "
                        "WHERE job_id=?", (next_jobid,),
                    )
                processing_condition.notify_all()
        else:
            start_worker(
                next_jobid, req, avoid_account_for(next_jobid),
                force_automatic=True, bypass_processing_limit=bypass_processing_limit,
            )
        started = detail(next_jobid)
        task_name = (
            next_task.get("task_name")
            or " / ".join(filter(None, (
                next_task.get("project_id"), next_task.get("episode_id"),
                next_task.get("shot_id"),
            )))
            or next_task["id"]
        )
        limit_note = "（不受并发数量限制）" if bypass_processing_limit else ""
        return {
            "ok": True,
            "job_id": next_task["id"],
            "task_name": task_name,
            "account_id": started.get("account_id") or "",
            "message": f"已取出下一个任务并自动执行{limit_note}：{task_name}",
        }

    async def reset_generation(
        jobid: str, *, rematch_account: bool = False, allow_unfinished: bool = False,
        keep_previous_page: bool = False, restart_account_id: str = "",
    ):
        """Reset an existing generation to queued without opening or submitting a page."""
        item = detail(jobid)
        if item["status"] == "downloaded":
            raise HTTPException(409,"任务已归档，无需重新开始")
        resettable = ("queued", MANUAL_WAIT, "confirming", "generating", "needs_review", "stopped")
        if item["status"] not in resettable and not allow_unfinished:
            raise HTTPException(409,"任务正在执行；请等待当前浏览器操作结束后再重新开始")
        task = pending.get(jobid)
        if task is not None and not task.done():
            raise HTTPException(409,"该任务正在执行，请稍后再重新开始")
        req = assemble_req(jobid)
        resolve_assets(req)
        previous_account_id = req.account_id or ""
        if restart_account_id and previous_account_id != restart_account_id:
            raise HTTPException(409, "任务账号已变化，请刷新后再试")
        if rematch_account:
            req.account_id = None
        if req.account_id and get_account(req.account_id)["archived"]:
            raise HTTPException(409,"账号已归档")
        with db() as c:
            w = c.execute("SELECT duration, quota_day, quota_state FROM video_web_jobs WHERE job_id=?",
                          (jobid,)).fetchone()
            if not w:
                raise HTTPException(404,"视频生成任务不存在")
            dur = int(w["duration"] or 0)
            day = local_day()
            state = w["quota_state"] or ""
            if state == "consumed":
                raise HTTPException(409,"任务额度已结算为已消耗，不能原任务重发")
            new_attempt = item["status"] != "queued"
            if new_attempt:
                # 旧尝试没有成功下载，不转为已消费；先释放旧预占，再为新尝试预占。
                terminal_status = "stopped" if item["status"] == "stopped" else "needs_review"
                settle_quota(
                    c,
                    jobid,
                    terminal_status,
                    prior_status=item["status"],
                    error_code=item["web"].get("error_code") or "",
                )

            w = c.execute(
                "SELECT duration, quota_day, quota_state "
                "FROM video_web_jobs WHERE job_id=?",
                (jobid,),
            ).fetchone()
            state = w["quota_state"] or ""
            held_today = quota_held_today(w)
            # 未分配账号的待处理任务没有额度占用，等 start_worker 分配账号时再预占。
            if req.account_id and (new_attempt or not held_today):
                if (state in ("", "reserved") and w["quota_day"]
                        and w["quota_day"] != day):
                    c.execute(
                        "UPDATE account_quota SET reserved_seconds=MAX(0,reserved_seconds-?) "
                        "WHERE account_id=? AND day=?",
                        (dur, req.account_id, w["quota_day"]),
                    )
                reserve_quota(c, req.account_id, dur, day)
                c.execute("UPDATE video_web_jobs SET quota_day=?, quota_state='reserved' WHERE job_id=?",
                          (day, jobid))
            now = ts()
            claimed = c.execute(
                "UPDATE jobs SET status='queued', error_message='', account_id=?, updated_at=? "
                "WHERE id=? AND status=?",
                (req.account_id, now, jobid, item["status"]))
            if not claimed.rowcount:
                raise HTTPException(409,"任务状态已变化，请刷新后再试")
            quota_reset = ",quota_day='',quota_state=''" if rematch_account else ""
            c.execute(f"""UPDATE video_web_jobs
                         SET web_page_url='', session_url='', session_id='',
                             result_card_index=NULL, video_url='', result_source='',
                             error_code='', error_class='', next_retry_at='',
                             recall_state='', recall_token='', recall_started_at='',
                             dispatched_at='', bypass_processing_limit=0,
                             manual_confirmation_pending=0,operator_takeover=0,takeover_status='',
                             submission_state='not_submitted',
                             phase='queued', phase_started_at=?, last_heartbeat_at=?{quota_reset}
                         WHERE job_id=?""", (now, now, jobid))
            if keep_previous_page:
                c.execute(
                    "UPDATE video_web_jobs SET extension_binding_token='' WHERE job_id=?",
                    (jobid,),
                )
            message = (
                f"任务已重置为待执行，解除原账号 {previous_account_id}，将重新匹配可用账号"
                if rematch_account
                else "任务已重置为待执行，旧会话与旧结果不再关联"
            )
            if restart_account_id:
                c.execute(
                    "UPDATE video_web_jobs SET extension_binding_token='' WHERE job_id=?", (jobid,),
                )
                message = f"操作者选择本号重新执行，使用账号 {restart_account_id} 重新提交任务"
            c.execute("INSERT INTO video_web_events(job_id,status,message,timestamp) VALUES(?,?,?,?)",
                      (jobid,"queued",message,ts()))
        await release_processing_job(jobid)
        if previous_account_id:
            await release_account_slot(jobid, previous_account_id)
        old = prepared_pages.pop(jobid, None)
        if keep_previous_page:
            if previous_account_id:
                context = existing_browser(previous_account_id) if existing_browser else None
                pages = [old] if old is not None else list(getattr(context, "pages", ()))
                if pages:
                    previous_attempt_pages.setdefault(previous_account_id, []).extend(
                        (jobid, page) for page in pages
                    )
            return req
        if old is not None:
            try:
                await old.close()
            except Exception:
                pass
        return req

    async def close_previous_browser_before_restart(
        jobid: str, account_id: str
    ) -> None:
        """Close the old account window before a restarted worker can open a new one."""
        if not account_id or close_browser is None:
            return
        if account_is_busy(account_id, ignore_jobid=jobid):
            raise HTTPException(
                409,
                "原账号窗口正被其他任务使用，暂不能关闭并换号自动执行",
            )
        idle_close = idle_close_tasks.pop(account_id, None)
        if idle_close is not None and not idle_close.done():
            idle_close.cancel()
        try:
            await close_browser(account_id)
        except Exception as exc:
            raise HTTPException(
                502,
                f"关闭原账号浏览器窗口失败，任务尚未重新启动：{str(exc)[:160]}",
            ) from exc
        prepared_pages.pop(jobid, None)

    def claim_auto_switch(jobid: str, error_code: str) -> bool:
        """Consume one task-level automatic account-switch attempt."""
        limit = account_switch_settings()["max_switches"]
        now = ts()
        with db() as c:
            row = c.execute(
                "SELECT status,auto_switch_count FROM jobs j "
                "JOIN video_web_jobs w ON w.job_id=j.id WHERE j.id=?",
                (jobid,),
            ).fetchone()
            if not row:
                return False
            count = int(row["auto_switch_count"] or 0)
            if count >= limit:
                c.execute(
                    "INSERT INTO video_web_events(job_id,status,message,timestamp) VALUES(?,?,?,?)",
                    (jobid, row["status"],
                     f"自动换号已达到上限（{limit} 次），异常 {error_code} 转人工处理", now),
                )
                return False
            c.execute(
                "UPDATE video_web_jobs SET auto_switch_count=COALESCE(auto_switch_count,0)+1 "
                "WHERE job_id=?",
                (jobid,),
            )
        return True

    async def retry_after_daily_video_quota(jobid: str, account_id: str) -> None:
        lock = restart_locks.setdefault(jobid, asyncio.Lock())
        if lock.locked():
            return
        async with lock:
            item = detail(jobid)
            if (
                item["status"] == "needs_review"
                and item.get("account_id") == account_id
                and item["web"]["error_code"] == DAILY_QUOTA_EXHAUSTED
                and not item["web"]["operator_takeover"]
            ):
                try:
                    clear_job_account_quota(jobid, clear_exhausted_mark=False)
                    pause_account_until_today_end(account_id, jobid)
                    if not claim_auto_switch(jobid, DAILY_QUOTA_EXHAUSTED):
                        return
                    async with dispatch_and_refresh_timer():
                        await restart_with_new_account(jobid, account_id)
                except Exception as exc:
                    logger.exception("Could not clear quota and restart job %s", jobid)
                    with db() as c:
                        c.execute(
                            "INSERT INTO video_web_events(job_id,status,message,timestamp) "
                            "SELECT id,status,?,? FROM jobs WHERE id=?",
                            (f"额度提示后的自动操作失败：{getattr(exc, 'detail', str(exc))}"[:350],
                             ts(), jobid),
                        )

    async def auto_switch_after_exception(
        jobid: str, previous_account_id: str, error_code: str
    ) -> None:
        """Best-effort one-shot account rotation for an automatic worker failure."""
        lock = restart_locks.setdefault(jobid, asyncio.Lock())
        if lock.locked():
            return
        try:
            idle_close = idle_close_tasks.pop(previous_account_id, None)
            if idle_close is not None and not idle_close.done():
                idle_close.cancel()
            async with lock, dispatch_and_refresh_timer():
                if detail(jobid)["web"].get("operator_takeover"):
                    return
                if not claim_auto_switch(jobid, error_code):
                    return
                close_original_window = error_code == MODEL_SUBMISSION_UNSUPPORTED
                if close_original_window:
                    await close_previous_browser_before_restart(jobid, previous_account_id)
                req = await reset_generation(
                    jobid,
                    rematch_account=True,
                    keep_previous_page=not close_original_window,
                )
                req.submit_mode = "auto"
                with db() as c:
                    record_excluded_accounts(c, jobid, previous_account_id)
                    c.execute(
                        "UPDATE video_web_jobs SET submit_mode='auto' WHERE job_id=?",
                        (jobid,),
                    )
                    c.execute(
                        "INSERT INTO video_web_events(job_id,status,message,timestamp) "
                        "VALUES(?,?,?,?)",
                        (
                            jobid, "queued",
                            f"遇到可识别异常 {error_code}，已自动换号并重新执行",
                            ts(),
                        ),
                    )
                start_worker(
                    jobid,
                    req,
                    previous_account_id or avoid_account_for(jobid),
                )
        except Exception as exc:
            logger.exception("Automatic account switch failed for job %s", jobid)
            with db() as c:
                current = c.execute(
                    "SELECT status FROM jobs WHERE id=?", (jobid,)
                ).fetchone()
                if current is not None:
                    c.execute(
                        "INSERT INTO video_web_events(job_id,status,message,timestamp) "
                        "VALUES(?,?,?,?)",
                        (
                            jobid,
                            current["status"],
                            "异常后自动换号失败：" + str(exc)[:240],
                            ts(),
                        ),
                    )

    @app.post("/api/v1/videos/generations/{jobid}/prepare-manual", tags=["Doubao Web Video"])
    async def prepare_manual(jobid: str, operator_action: OperatorAction = False,
                             x_api_key: Optional[str] = Header(None)):
        """Prepare the task page without sending, regardless of its saved submit mode."""
        auth(x_api_key); ensure_schema()
        item = detail(jobid)
        if item.get("account_id") and bool(account_value(get_account(item["account_id"]), "paused", 0)):
            raise HTTPException(409, "账号已暂停使用，请先恢复账号")
        if item["status"] == "queued":
            req = assemble_req(jobid)
            resolve_assets(req)
            if req.account_id and get_account(req.account_id)["archived"]:
                raise HTTPException(409, "账号已归档")
        else:
            req = await reset_generation(jobid)
        req.submit_mode = "manual"
        start_worker(jobid, req, avoid_account_for(jobid), bypass_processing_limit=operator_action)
        return detail(jobid)

    async def restart_with_new_account(jobid: str, previous_account_id: str, *,
                                       operator_action: bool = False) -> None:
        item = detail(jobid)
        await close_previous_browser_before_restart(jobid, previous_account_id)
        if item["status"] == "queued":
            release_job_quota_hold(jobid)
        req = await reset_generation(
            jobid, rematch_account=True, allow_unfinished=True
        )
        req.submit_mode = "auto"
        avoid_account_id = previous_account_id or avoid_account_for(jobid)
        with db() as c:
            record_excluded_accounts(c, jobid, previous_account_id)
            c.execute(
                "UPDATE video_web_jobs SET submit_mode='auto',avoid_account_id=? "
                "WHERE job_id=?",
                (avoid_account_id, jobid),
            )
        start_worker(jobid, req, avoid_account_id, bypass_processing_limit=operator_action)

    @app.post("/api/v1/videos/generations/{jobid}/restart-auto", tags=["Doubao Web Video"])
    async def restart_auto(
        jobid: str, keep_account: bool = False, operator_action: OperatorAction = False,
        x_api_key: Optional[str] = Header(None),
    ):
        """Restart automatically on a new account or the explicitly retained account."""
        auth(x_api_key); ensure_schema()
        async with restart_locks.setdefault(jobid, asyncio.Lock()):
            item = detail(jobid)
            previous_account_id = item.get("account_id") or ""
            if item["status"] == "downloaded":
                raise HTTPException(409, "任务已归档，无需重新开始")
            if keep_account:
                if not previous_account_id:
                    raise HTTPException(409, "当前任务尚未分配账号")
                account = get_account(previous_account_id)
                if account["archived"]:
                    raise HTTPException(409, "账号已归档")
                if account_value(account, "paused", 0):
                    raise HTTPException(409, "账号已暂停使用，请先恢复账号")
                if item["web"].get("quota_state") == "consumed":
                    raise HTTPException(409, "任务额度已结算为已消耗，不能原任务重发")

            task = pending.get(jobid)
            if task is not None and not task.done():
                if keep_account:
                    resolve_assets(assemble_req(jobid))
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                if pending.get(jobid) is task:
                    pending.pop(jobid, None)

            async with dispatch_and_refresh_timer():
                if keep_account:
                    req = await reset_generation(
                        jobid, allow_unfinished=True, restart_account_id=previous_account_id,
                    )
                    start_worker(jobid, req, force_automatic=True, bypass_processing_limit=operator_action)
                else:
                    await restart_with_new_account(jobid, previous_account_id, operator_action=operator_action)
            return detail(jobid)

    @app.post("/api/v1/videos/generations/{jobid}/reset",tags=["Doubao Web Video"])
    async def reset(jobid:str,confirm_reset:bool=False,x_api_key:Optional[str]=Header(None)):
        """Reset status and old result binding only; never opens a page or submits."""
        auth(x_api_key); ensure_schema()
        if not confirm_reset:
            raise HTTPException(422,"必须明确确认任务重新开始")
        await reset_generation(jobid)
        return detail(jobid)

    @app.post("/api/v1/videos/generations/{jobid}/resend",tags=["Doubao Web Video"])
    async def resend(jobid: str, confirm_resend: bool = False, operator_action: OperatorAction = False,
                     x_api_key: Optional[str] = Header(None)):
        """Backward-compatible reset-and-start operation, keeping the original job ID."""
        auth(x_api_key); ensure_schema()
        if not confirm_resend:
            raise HTTPException(422,"必须明确确认重新执行（可能再次消耗视频额度）")
        item = detail(jobid)
        if item.get("account_id") and bool(account_value(get_account(item["account_id"]), "paused", 0)):
            raise HTTPException(409, "账号已暂停使用，请先恢复账号")
        req = await reset_generation(jobid)
        start_worker(jobid, req, avoid_account_for(jobid), bypass_processing_limit=operator_action)
        return detail(jobid)

    @app.post("/api/v1/videos/generations/{jobid}/mark-failed",tags=["Doubao Web Video"])
    async def mark_failed(jobid:str,confirm_failed:bool=False,x_api_key:Optional[str]=Header(None)):
        """操作者人工判定失败：H3/外部调度可按 MANUAL_CONFIRMED_FAILED 识别人工判定结果，停止继续等待该任务。"""
        auth(x_api_key); ensure_schema()
        if not confirm_failed:
            raise HTTPException(422,"必须明确确认人工判定失败")
        item = detail(jobid)
        if (item["web"].get("submit_mode") or "auto") != "manual":
            raise HTTPException(409,"仅人工发送任务支持人工判定失败")
        if item["status"] == "downloaded":
            raise HTTPException(409,"任务已归档，不能判定失败")
        if item["status"] not in ("queued", MANUAL_WAIT, "needs_review", "stopped"):
            raise HTTPException(409,"任务正在执行，请等待当前步骤结束再判定失败")
        task = pending.get(jobid)
        if task is not None and not task.done():
            raise HTTPException(409,"该任务正在执行，请稍后再判定")
        if item["status"] == "stopped" and item["web"].get("error_code") == MANUAL_FAILED:
            return item
        emit(jobid,"stopped","人工判定失败：任务已停止，已记录人工判定结果",code=MANUAL_FAILED)
        return detail(jobid)

    @app.post("/api/v1/videos/generations/{jobid}/cancel", tags=["Doubao Web Video"])
    async def cancel_generation(jobid: str, confirm_cancel: bool = False,
                                x_api_key: Optional[str] = Header(None)):
        """Cancel one queued/running web task and release all of its local resources."""
        auth(x_api_key); ensure_schema()
        if not confirm_cancel:
            raise HTTPException(422, "必须明确确认取消任务")
        item = detail(jobid)
        if item["status"] == "downloaded":
            raise HTTPException(409, "任务已处理完成，不能取消")
        if item["status"] == "stopped":
            if item["web"].get("error_code") == USER_CANCELED:
                if item["web"].get("delivery_state") != "delivered":
                    await notify_cancellation(jobid)
                return detail(jobid)
            raise HTTPException(409, "任务已经结束，无需取消")


        task = pending.get(jobid)
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            if pending.get(jobid) is task:
                pending.pop(jobid, None)

        emit(jobid, "stopped", "任务已由操作者取消", code=USER_CANCELED)
        await release_processing_job(jobid)
        account_id = item.get("account_id") or ""
        if account_id:
            await release_account_slot(jobid, account_id)
            schedule_idle_close(account_id, jobid)
        page = prepared_pages.pop(jobid, None)
        if page is not None:
            try:
                if not page.is_closed():
                    await page.close()
            except Exception:
                pass
        with db() as c:
            c.execute(
                "UPDATE video_web_jobs SET operator_takeover=0,takeover_status='' "
                "WHERE job_id=?",
                (jobid,),
            )
        await notify_cancellation(jobid)
        return detail(jobid)

    @app.post("/api/v1/videos/generations/{jobid}/copy", status_code=202,
              tags=["Doubao Web Video"])
    async def copy_generation(jobid: str, confirm_copy: bool = False,
                              x_api_key: Optional[str] = Header(None)):
        """Create a queued job from the original server-submitted request parameters."""
        auth(x_api_key); ensure_schema()
        if not confirm_copy:
            raise HTTPException(422, "必须明确确认复制为新任务（可能再次消耗视频额度）")
        req = assemble_req(jobid)
        original_account_id = req.account_id or ""
        # 复制的任务同样先进入待处理、不绑定账号；分配时按剩余额度选择。
        req.account_id = None
        req.idempotency_key = None
        req.auto_start = False
        child = create_generation(req, avoid_account_id=original_account_id)
        inherit_callback(base,jobid,child["id"],req.result_push_url,req.result_push_token)
        return child

    @app.post("/api/v1/videos/generations/{jobid}/retry", status_code=202,
              tags=["Doubao Web Video"])
    async def retry_generation(jobid: str, confirm_retry: bool = False, operator_action: OperatorAction = False,
                               x_api_key: Optional[str] = Header(None)):
        """Clone a terminal unfinished task and enqueue it with a newly selected account."""
        auth(x_api_key); ensure_schema()
        if not confirm_retry:
            raise HTTPException(422, "必须明确确认重新生成（可能再次消耗视频额度）")
        original = detail(jobid)
        if original["status"] not in ("needs_review", "stopped"):
            raise HTTPException(409, "仅需人工处理或已停止的任务可以重新生成")
        with db() as c:
            existing = c.execute(
                """SELECT j.id,j.status FROM jobs j JOIN video_web_jobs w ON w.job_id=j.id
                   WHERE w.retry_of_job_id=? AND j.status NOT IN ('needs_review','stopped')
                   ORDER BY j.created_at DESC LIMIT 1""", (jobid,)).fetchone()
        if existing:
            raise HTTPException(409, f"该任务已有重试任务 {existing['id']}（{existing['status']}），不会重复提交")
        req = assemble_req(jobid)
        previous_account_id = req.account_id or ""
        req.account_id = None
        req.idempotency_key = None
        req.auto_start = True
        base_name = (req.task_name or original.get("task_name") or jobid).strip()
        req.task_name = (base_name + " · 重试")[:160]
        child = create_generation(req, retry_of_job_id=jobid,
                                  avoid_account_id=previous_account_id, operator_action=operator_action)
        inherit_callback(base,jobid,child["id"],req.result_push_url,req.result_push_token)
        return child

    @app.post("/api/v1/videos/generations/from-job/{jobid}",status_code=202,tags=["Doubao Web Video"])
    async def from_job(jobid: str, submit_mode: str = "auto", operator_action: OperatorAction = False,
                       x_api_key: Optional[str] = Header(None)):
        auth(x_api_key); ensure_schema()
        if submit_mode not in ("auto", "manual"):
            raise HTTPException(422, "submit_mode 必须是 auto 或 manual")
        row = get_job(jobid)
        if row["status"] != "queued":
            raise HTTPException(409, "分镜必须是 queued（待处理）状态")
        if row["account_id"] and bool(account_value(get_account(row["account_id"]), "paused", 0)):
            raise HTTPException(409, "账号已暂停使用，请先恢复账号")
        req = VideoRequest(account_id=row["account_id"],project_id=row["project_id"],
                           episode_id=row["episode_id"],shot_id=row["shot_id"],prompt=row["prompt"],
                           submit_mode=submit_mode)
        with db() as c:
            if c.execute("SELECT 1 FROM video_web_jobs WHERE job_id=?",(jobid,)).fetchone():
                raise HTTPException(409,"分镜已经是网页视频任务")
            # 转网页任务也不分配账号：额度在进入处理前分配账号时再预占。
            c.execute("INSERT INTO video_web_jobs(job_id,ratio,duration,mode,assets_json,quota_day,quota_state,submit_mode) VALUES(?,?,?,?,?,?,'',?)",
                      (jobid,req.ratio,req.duration,req.mode,"{}","",submit_mode))
            if req.account_id:
                reserve_quota(c, req.account_id, req.duration)
                c.execute("UPDATE video_web_jobs SET quota_day=?, quota_state='reserved' WHERE job_id=?",
                          (local_day(), jobid))
        if submit_mode == "manual":
            emit(jobid, "queued", "人工发送任务已排队；请在任务列表点击“发送到豆包”")
        else:
            start_worker(jobid, req, avoid_account_for(jobid), bypass_processing_limit=operator_action)
        return detail(jobid)

    @app.post("/api/v1/videos/generations/{jobid}/reconcile",tags=["Doubao Web Video"])
    async def reconcile(jobid:str,x_api_key:Optional[str]=Header(None)):
        """Re-read a saved result URL without re-submitting anything."""
        auth(x_api_key); ensure_schema()
        item = detail(jobid)
        if item["status"]!="needs_review": raise HTTPException(409,"仅允许核对需人工复查的任务")
        url = item["web"]["web_page_url"]
        if not url: raise HTTPException(409,"无已保存的任务页，请人工检查豆包历史记录")
        # Generic creation pages can show somebody else's completed video. In
        # that case we cannot attribute the result to this job after a crash.
        verified_video_url = item["web"]["video_url"]
        if not verified_video_url:
            raise HTTPException(409,"缺少与当前任务绑定的结果视频URL，禁止把历史视频当成当前结果；请人工核实并使用人工归档接口")
        p=urlparse(url)
        if p.scheme!="https" or p.hostname not in ("doubao.com","www.doubao.com"):
            if not (os.getenv("DOUBAO_TEST_MODE")=="1" and p.scheme=="http" and p.hostname in ("127.0.0.1","localhost")):
                raise HTTPException(422,"页面 URL 非受信任域")
        if jobid in pending: raise HTTPException(409,"任务正在执行")
        ctx = await browser(item["account_id"])
        page = await ctx.new_page()
        await bind_task_page(jobid, page)
        await page.goto(url,wait_until="domcontentloaded",timeout=60000)
        await page.wait_for_timeout(1500)
        state = await read_state(page)
        if not (state["done"] and not state["running"]):
            return {"ok":False,"status":"needs_review","message":"未确认完成，未重复发送生成请求"}
        # 卡片序号就是本任务结果的绑定关系；不凭“页面上最后一个视频”猜测。
        cards = int(state.get("videoCards") or 0)
        raw_index = item["web"].get("result_card_index")
        card_index = int(raw_index) if raw_index is not None else (0 if cards == 1 else None)
        if card_index is None or card_index >= cards:
            return {"ok":False,"status":"needs_review",
                    "message":"无法确认任务绑定的视频卡片，未下载（禁止把历史视频当成当前结果）"}
        target = downloads / "library" / safe(item["project_id"]) / safe(item["episode_id"]) / safe(item["shot_id"] or jobid) / (jobid+".mp4")
        result = await download_result_video(page, set(state.get("videoUrls") or []), target,
                                             card_index=card_index, allow_known=True)
        await finish_downloaded(
            jobid, "人工复查成功：从详情面板下载无水印成片，无重复生成",
            {"video_url": result["video_url"], "web_page_url": url, "output": result["output"]},
            close_account_after=False)
        await cleanup_downloaded_browser(jobid, item["account_id"], page=page)
        return detail(jobid)

    @app.post("/api/v1/videos/generations/{jobid}/manual-result",tags=["Doubao Web Video"])
    async def manual_result(jobid: str, file: UploadFile = File(...),
                            confirm_review: bool = Form(False), x_api_key: Optional[str] = Header(None)):
        """Explicit human-reviewed result attachment. Never resends a generation request."""
        auth(x_api_key); ensure_schema()
        item = detail(jobid)
        if item["status"] != "needs_review":
            raise HTTPException(409, "仅允许复查状态下上传经人工核对的结果")
        if not confirm_review:
            raise HTTPException(422, "必须明确确认已在豆包网页核对视频与分镜归属")
        if jobid in pending:
            raise HTTPException(409, "任务正在运行，不能导入结果")
        name = (file.filename or "").lower()
        if not name.endswith((".mp4", ".webm")):
            raise HTTPException(415, "仅接受 MP4 或 WEBM 视频")
        folder = downloads / "library" / safe(item["project_id"]) / safe(item["episode_id"]) / safe(item["shot_id"] or jobid)
        folder.mkdir(parents=True, exist_ok=True)
        tmp = folder / (jobid + ".uploading")
        digest = hashlib.sha256()
        total = 0
        try:
            with tmp.open("wb") as dest:
                while True:
                    piece = await file.read(1024 * 1024)
                    if not piece: break
                    total += len(piece)
                    if total > MAX_VIDEO: raise HTTPException(413, "视频不得超过600MB")
                    digest.update(piece)
                    dest.write(piece)
            with tmp.open("rb") as source: magic = source.read(16)
            is_mp4 = magic[4:8] == b"ftyp"
            is_webm = magic[:4] == b"\x1aE\xdf\xa3"
            if total < 256 or not (is_mp4 or is_webm):
                raise HTTPException(422,"视频文件头验证失败")
            target = folder / (jobid + (".mp4" if is_mp4 else ".webm"))
            tmp.replace(target)
            await finish_downloaded(
                jobid, "人工复查归档 sha256=" + digest.hexdigest(),
                {"video_url": "", "web_page_url": item["web"]["web_page_url"], "output": str(target)},
                result_source="human_verified_upload")
            return detail(jobid)
        finally:
            await file.close()
            tmp.unlink(missing_ok=True)

    @app.post("/api/v1/videos/generations/{jobid}/open-page", tags=["Doubao Web Video"])
    async def open_page(jobid: str, x_api_key: Optional[str] = Header(None)):
        """Open the saved Doubao conversation in the account's managed Chrome profile.

        Opening the URL in the user's default browser would miss the managed login
        profile, so the persistent context is reused (or launched) here instead.
        """
        auth(x_api_key); ensure_schema()
        item = detail(jobid)
        account_id = item.get("account_id")
        if not account_id:
            raise HTTPException(409, "任务所属账号已删除，无法用登录态打开网页")
        page_title = concise_job_title(
            item.get("project_id", ""),
            item.get("episode_id", ""),
            item.get("shot_id", ""),
            fallback=item.get("task_name") or jobid,
        )
        # 人工发送任务的标签页可能还没有真实会话 URL，但它本身就是任务页面。
        prepared = prepared_pages.get(jobid)
        if prepared is not None and not prepared.is_closed():
            await bind_task_page(jobid, prepared)
            await set_job_page_title(prepared, page_title)
            await prepared.bring_to_front()
            return {"ok": True, "job_id": jobid, "url": prepared.url,
                    "reused": True, "message": "已打开该任务绑定的网页"}
        url = (item["web"].get("web_page_url") or "").strip()
        if not url:
            raise HTTPException(409, "该任务还没有记录网页地址")
        p = urlparse(url)
        is_test_page = (os.getenv("DOUBAO_TEST_MODE") == "1" and p.scheme == "http"
                        and p.hostname in ("127.0.0.1", "localhost"))
        if not is_test_page:
            if p.scheme != "https" or p.hostname not in ("doubao.com", "www.doubao.com"):
                raise HTTPException(422, "任务网页不是受信任的豆包地址")
            if not CHAT_PAGE_URL.search(url):
                raise HTTPException(409, "该任务只记录了通用对话页，请从豆包历史记录中人工查找具体会话")
        ctx = await browser(account_id)
        key = url.split("?")[0]
        for existing in ctx.pages:
            try:
                if (existing.url or "").split("?")[0] == key:
                    await bind_task_page(jobid, existing)
                    await set_job_page_title(existing, page_title)
                    await existing.bring_to_front()
                    return {"ok": True, "job_id": jobid, "url": url,
                            "reused": True, "message": "已打开该任务绑定的网页"}
            except Exception:
                continue
        page = await ctx.new_page()
        await bind_task_page(jobid, page)
        await page.goto(url, wait_until="domcontentloaded", timeout=60000)
        await set_job_page_title(page, page_title)
        await page.bring_to_front()
        return {"ok": True, "job_id": jobid, "url": url,
                "reused": False, "message": "已打开该任务绑定的网页"}

    @app.post("/api/v1/videos/generations/{jobid}/open-window", tags=["Doubao Web Video"])
    async def open_window(jobid: str, x_api_key: Optional[str] = Header(None)):
        """Open the task in its account's managed browser window.

        The browser context is the window boundary. Within that window this endpoint
        reuses or creates only the task's conversation tab and clicks the persisted
        video-card index; it never falls back to another task or the latest video.
        """
        auth(x_api_key); ensure_schema()
        item = detail(jobid)
        account_id = item.get("account_id")
        if not account_id:
            raise HTTPException(409, "任务所属账号已删除，无法打开该账号的独立浏览器窗口")

        previous_context = existing_browser(account_id) if existing_browser is not None else None
        ctx = await browser(account_id)
        prepared = prepared_pages.get(jobid)
        if prepared is not None and not prepared.is_closed():
            page = prepared
            page_reused = True
        else:
            prepared_pages.pop(jobid, None)
            url = (item["web"].get("session_url")
                   or item["web"].get("web_page_url") or "").strip()
            if not url:
                raise HTTPException(
                    409,
                    "已打开该账号的浏览器窗口，但任务尚未记录具体豆包会话页；"
                    "请从豆包历史记录中人工查找，系统不会重新生成",
                )
            p = urlparse(url)
            is_test_page = (os.getenv("DOUBAO_TEST_MODE") == "1"
                            and p.scheme == "http"
                            and p.hostname in ("127.0.0.1", "localhost"))
            if not is_test_page:
                if p.scheme != "https" or p.hostname not in ("doubao.com", "www.doubao.com"):
                    raise HTTPException(422, "任务会话地址不是受信任的豆包地址")
                if not CHAT_PAGE_URL.search(url):
                    raise HTTPException(
                        409,
                        "任务只记录了通用对话页，无法定位具体分镜；"
                        "请从豆包历史记录中人工查找，系统不会重新生成",
                    )
            key = url.split("?")[0]
            page = None
            page_reused = False
            for existing in ctx.pages:
                try:
                    if (existing.url or "").split("?")[0] == key:
                        page = existing
                        page_reused = True
                        break
                except Exception:
                    continue
            if page is None:
                page = await ctx.new_page()
                await page.goto(url, wait_until="domcontentloaded", timeout=60000)
                await page.wait_for_timeout(1200)

        await bind_task_page(jobid, page)

        page_title = concise_job_title(
            item.get("project_id", ""),
            item.get("episode_id", ""),
            item.get("shot_id", ""),
            fallback=item.get("task_name") or jobid,
        )
        await set_job_page_title(page, page_title)
        await page.bring_to_front()

        state = await read_state(page)
        live_url = (state.get("url") or getattr(page, "url", "") or "").strip()
        if live_url and CHAT_PAGE_URL.search(live_url):
            session_url, session_id = session_binding(live_url)
            with db() as c:
                c.execute(
                    "UPDATE video_web_jobs SET web_page_url=?,session_url=?,session_id=? "
                    "WHERE job_id=?",
                    (session_url, session_url, session_id, jobid),
                )
        else:
            session_url = item["web"].get("session_url") or ""
            session_id = item["web"].get("session_id") or ""

        raw_index = item["web"].get("result_card_index")
        card_index = int(raw_index) if raw_index is not None else None
        try:
            locate_timeout = max(
                0.0, float(os.getenv("DOUBAO_TASK_LOCATE_TIMEOUT", "15"))
            )
        except ValueError:
            locate_timeout = 15.0
        deadline = asyncio.get_running_loop().time() + locate_timeout
        while True:
            cards = int(state.get("videoCards") or 0)
            if card_index is None and cards == 1:
                card_index = 0
                with db() as c:
                    c.execute(
                        "UPDATE video_web_jobs SET result_card_index=0 WHERE job_id=?",
                        (jobid,),
                    )
            if card_index is not None and 0 <= card_index < cards:
                break
            if asyncio.get_running_loop().time() >= deadline:
                if card_index is None and cards > 1:
                    raise HTTPException(
                        409,
                        f"会话中有 {cards} 个视频，但任务缺少视频卡片绑定；"
                        "为避免打开其他分镜的视频，系统没有猜测，也不会重新生成",
                    )
                if card_index is not None and card_index >= cards:
                    raise HTTPException(
                        409,
                        f"任务绑定的第 {card_index + 1} 个视频卡片未在当前会话出现"
                        f"（当前 {cards} 个）；系统不会改选其他视频，也不会重新生成",
                    )
                raise HTTPException(
                    409,
                    "任务会话已打开，但尚未找到可定位的视频卡片；"
                    "请确认登录状态和生成结果，系统不会重新生成",
                )
            await page.wait_for_timeout(400)
            state = await read_state(page)

        card_clicked = await click_result_card(page, card_index)
        message = (
            "已激活该账号的浏览器窗口，并定位到任务绑定的视频卡片"
            if card_clicked
            else "已激活该账号的浏览器窗口并找到任务视频卡片，但未能打开视频详情"
        )
        return {
            "ok": True,
            "job_id": jobid,
            "account_id": account_id,
            "browser_open": True,
            "window_reused": previous_context is not None,
            "page_reused": page_reused,
            "url": live_url,
            "session_url": session_url,
            "session_id": session_id,
            "video_card_index": card_index,
            "card_clicked": card_clicked,
            "message": message,
        }

    @app.post("/api/v1/videos/generations/{jobid}/close-window", tags=["Doubao Web Video"])
    async def close_window(jobid: str, x_api_key: Optional[str] = Header(None)):
        """Close only this task's account browser window without touching the job."""
        auth(x_api_key); ensure_schema()
        item = detail(jobid)
        account_id = item.get("account_id")
        if not account_id:
            raise HTTPException(409, "任务所属账号已删除，无法定位要关闭的浏览器窗口")
        if close_browser is None:
            raise HTTPException(503, "浏览器窗口管理服务尚未配置")

        for other_jobid, task in list(pending.items()):
            if task.done():
                continue
            try:
                if get_job(other_jobid)["account_id"] == account_id:
                    raise HTTPException(
                        409,
                        "该账号仍有生成任务在执行。关闭窗口不会取消任务，"
                        "请等待当前步骤结束后再关闭",
                    )
            except HTTPException:
                raise
            except Exception:
                continue

        was_open = (existing_browser(account_id) if existing_browser is not None else None) is not None
        await close_browser(account_id)
        previous_attempt_pages.pop(account_id, None)
        for other_jobid, page in list(prepared_pages.items()):
            try:
                if get_job(other_jobid)["account_id"] != account_id:
                    continue
            except Exception:
                continue
            prepared_pages.pop(other_jobid, None)
        with db() as c:
            current = c.execute("SELECT status FROM jobs WHERE id=?", (jobid,)).fetchone()
        return {
            "ok": True,
            "job_id": jobid,
            "account_id": account_id,
            "browser_open": False,
            "closed": was_open,
            "already_closed": not was_open,
            "status": current["status"] if current else item.get("status"),
            "message": (
                "已关闭该账号的浏览器窗口；其他账号不受影响，登录状态和任务记录均已保留"
                if was_open
                else "该账号的浏览器窗口已经关闭；登录状态和任务记录均已保留"
            ),
        }

    @app.post("/api/v1/videos/generations/{jobid}/close-page", tags=["Doubao Web Video"])
    async def close_page(jobid: str, x_api_key: Optional[str] = Header(None)):
        """Close only this job's tab without closing the account's Chrome context."""
        auth(x_api_key); ensure_schema()
        item = detail(jobid)
        account_id = item.get("account_id")
        if not account_id:
            raise HTTPException(409, "任务所属账号已删除，无法定位任务网页")
        task = pending.get(jobid)
        if task is not None and not task.done():
            raise HTTPException(409, "任务正在执行，暂不能关闭任务网页")

        prepared = prepared_pages.get(jobid)
        if prepared is not None and not prepared.is_closed():
            try:
                await prepared.close()
            except Exception as exc:
                raise HTTPException(500, f"关闭任务网页失败：{str(exc)[:300]}") from exc
            if not prepared.is_closed():
                raise HTTPException(500, "浏览器未能关闭任务网页，请稍后重试")
            prepared_pages.pop(jobid, None)
            return {"ok": True, "job_id": jobid, "closed": True, "already_closed": False}
        if prepared is not None:
            prepared_pages.pop(jobid, None)

        url = (item["web"].get("web_page_url") or "").strip()
        if not url:
            if prepared is not None:
                return {"ok": True, "job_id": jobid, "closed": False, "already_closed": True}
            raise HTTPException(409, "该任务还没有记录网页地址")
        parsed = urlparse(url)
        is_test_page = (
            os.getenv("DOUBAO_TEST_MODE") == "1"
            and parsed.scheme == "http"
            and parsed.hostname in ("127.0.0.1", "localhost")
        )
        if not is_test_page:
            if parsed.scheme != "https" or parsed.hostname not in (
                "doubao.com", "www.doubao.com"
            ):
                raise HTTPException(422, "任务网页不是受信任的豆包地址")
            if not CHAT_PAGE_URL.search(url):
                raise HTTPException(
                    409,
                    "任务没有绑定具体会话网页；为避免关闭同账号其他任务网页，系统未执行关闭",
                )

        ctx = existing_browser(account_id) if existing_browser is not None else None
        if ctx is None:
            return {"ok": True, "job_id": jobid, "closed": False, "already_closed": True}
        key = url.split("?")[0]
        for existing in list(getattr(ctx, "pages", []) or []):
            try:
                if (existing.url or "").split("?")[0] != key:
                    continue
                if existing.is_closed():
                    continue
                await existing.close()
                if not existing.is_closed():
                    raise HTTPException(500, "浏览器未能关闭任务网页，请稍后重试")
                return {"ok": True, "job_id": jobid, "closed": True, "already_closed": False}
            except HTTPException:
                raise
            except Exception as exc:
                raise HTTPException(500, f"关闭任务网页失败：{str(exc)[:300]}") from exc
        return {"ok": True, "job_id": jobid, "closed": False, "already_closed": True}

    @app.post("/api/v1/videos/generations/{jobid}/send", tags=["Doubao Web Video"])
    async def send_prepared_job(jobid: str, confirm_send: bool = False, operator_action: OperatorAction = False,
                                x_api_key: Optional[str] = Header(None)):
        """Click send for a task prepared through the manual workflow."""
        auth(x_api_key); ensure_schema()
        if not confirm_send:
            raise HTTPException(422, "必须明确确认发送已准备的任务")
        item = detail(jobid)
        task = pending.get(jobid)
        if task is not None and not task.done():
            raise HTTPException(409, "任务正在执行，请稍后再发送")
        page = prepared_pages.get(jobid)
        if page is None or page.is_closed():
            prepared_pages.pop(jobid, None)
            raise HTTPException(409, "已准备的任务页面已关闭，请重新准备豆包网页")
        account_id = item.get("account_id")
        if not account_id:
            raise HTTPException(409, "任务所属账号已删除")
        if bool(account_value(get_account(account_id), "paused", 0)):
            raise HTTPException(409, "账号已暂停使用，请先恢复账号")
        failure_recorded = False
        try:
            async with locks.setdefault(account_id, asyncio.Lock()):
                async with browser_slot(jobid, operator_action=operator_action):
                    await page.bring_to_front()
                    await dismiss_blocking_dialogs(page)
                    before = await read_state(page)
                    composer_before = await read_composer_state(page)
                    expected = normalize_prompt_newlines(translate_mention_markers(item.get("prompt") or ""))
                    if not prompts_equivalent(composer_before["prompt"], expected):
                        raise HTTPException(409, "任务提示词不在输入框中，请重新准备豆包网页")
                    submit = await first_visible(page, SUBMIT_SELECTORS)
                    if submit is None or not await submit.is_enabled():
                        raise HTTPException(409, "豆包发送按钮不可用，请打开任务页面人工检查")
                    await submit.click()
                    after = before
                    sent = False
                    for _ in range(20):
                        await page.wait_for_timeout(250)
                        after = await read_state(page)
                        composer_after = await read_composer_state(page)
                        prompt_cleared = bool(composer_before["prompt"]) and not composer_after["prompt"]
                        attachments_consumed = (composer_before["attachmentCount"] == 0 or
                                                composer_after["attachmentCount"] < composer_before["attachmentCount"])
                        assistant_replied = int(after.get("messageCount") or 0) > int(before.get("messageCount") or 0)
                        sent = (after.get("url") != before.get("url") or after.get("running") or after.get("done") or
                                after.get("awaitingConfirm") or after.get("generationStarted") or assistant_replied or
                                (prompt_cleared and attachments_consumed))
                        if sent:
                            break
                    if not sent:
                        emit(jobid, "needs_review", "点击发送后无法证明任务已发出，请人工检查页面",
                             code="SUBMISSION_UNCONFIRMED", url=after.get("url") or "")
                        failure_recorded = True
                        raise HTTPException(409, "点击后无法确认是否发送成功；任务已转为需人工处理，禁止重复发送")
                    live = await persisted_url(page, after.get("url") or "")
                    emit(jobid, "confirming", "已发送任务提示词，等待发送确认语", url=live)
                    with db() as c:
                        c.execute(
                            "UPDATE video_web_jobs SET manual_confirmation_pending=1,"
                            "submission_state='submitted' WHERE job_id=?",
                            (jobid,),
                        )
                    return detail(jobid)
        except Exception as exc:
            if not failure_recorded:
                await record_action_failure(
                    jobid,
                    exc,
                )
            raise

    @app.post("/api/v1/videos/generations/{jobid}/send-confirmation", tags=["Doubao Web Video"])
    async def send_confirmation(jobid: str, payload: Optional[ConfirmationSendRequest] = None,
                                confirm_send: bool = False, operator_action: OperatorAction = False,
                                x_api_key: Optional[str] = Header(None)):
        """Send a selected confirmation preset on the job's saved conversation page."""
        auth(x_api_key); ensure_schema()
        if not confirm_send:
            raise HTTPException(422, "必须明确确认发送确认消息（会消耗视频额度）")
        item = detail(jobid)
        preset_id = payload.preset_id if payload else "preset_default"
        with db() as c:
            preset = c.execute("SELECT id,name,text FROM confirmation_presets WHERE id=?",
                               (preset_id,)).fetchone()
        if not preset:
            raise HTTPException(404, "确认语预设不存在")
        confirmation_text = preset["text"]
        account_id = item.get("account_id")
        if not account_id:
            raise HTTPException(409, "任务所属账号已删除")
        # 人工确认后仍要在当前会话观察生成进度，取消已有的空闲关窗任务。
        idle_close = idle_close_tasks.pop(account_id, None)
        if idle_close is not None and not idle_close.done():
            idle_close.cancel()
        if item["status"] not in (MANUAL_WAIT, "confirming", "needs_review"):
            raise HTTPException(409, "当前任务状态不允许补发确认语，禁止重复确认或重复生成")
        if bool(account_value(get_account(account_id), "paused", 0)):
            raise HTTPException(409, "账号已暂停使用，请先恢复账号")
        task = pending.get(jobid)
        if task is not None and not task.done():
            raise HTTPException(409, "任务正在执行，请稍后再发送确认语")
        if account_slot_is_busy(account_id, jobid):
            raise HTTPException(409, "该账号正在处理另一个任务，请等待账号空闲后再发送确认语")
        # 人工发送任务常停留在还没有真实会话 URL 的标签页上；有活动准备页就直接复用。
        prepared = prepared_pages.get(jobid)
        reusable = prepared is not None and not prepared.is_closed()
        if prepared is not None and not reusable:
            prepared_pages.pop(jobid, None)
        url = (item["web"].get("web_page_url") or "").strip()
        if not reusable:
            if not url or not CHAT_PAGE_URL.search(url):
                raise HTTPException(409, "该任务没有记录具体会话页，无法补发确认")
            p = urlparse(url)
            is_test_page = (os.getenv("DOUBAO_TEST_MODE") == "1" and p.scheme == "http"
                            and p.hostname in ("127.0.0.1", "localhost"))
            if not is_test_page and (p.scheme != "https" or p.hostname not in ("doubao.com", "www.doubao.com")):
                raise HTTPException(422, "任务网页不是受信任的豆包地址")
        needs_new_attempt = item["status"] == "needs_review"
        page = None
        created_page = False
        if jobid in active_confirmation_jobs:
            raise HTTPException(409, "任务正在发送确认语")
        check_action_capacity(jobid, operator_action)
        reusable_windows = reusable_windows_only(operator_action)
        if reusable_windows is not None and account_id not in reusable_windows:
            raise BrowserWindowsFull()
        active_confirmation_jobs.add(jobid)
        processing_job_ids.add(jobid)
        try:
            ctx = await open_job_browser(jobid, account_id)
            if reusable:
                page = prepared
            key = url.split("?")[0] if url else ""
            if page is None:
                for existing in getattr(ctx, "pages", []):
                    try:
                        if key and (existing.url or "").split("?")[0] == key:
                            page = existing
                            break
                    except Exception:
                        continue
            if page is None:
                page = await ctx.new_page()
                created_page = True
            await bind_task_page(jobid, page)
            if created_page:
                await page.goto(url, wait_until="domcontentloaded", timeout=60000)
            await page.bring_to_front()
            await page.wait_for_timeout(1500)
            state = await read_state(page)
            text = state.get("text") or ""
            if state.get("rollingQuotaExhausted"):
                pause_until = quota_resume_at_from_text(
                    state.get("quotaResumeText") or state.get("lastMessageText") or text
                )
                pause_account_until(account_id, pause_until, jobid)
                raise HTTPException(409, "账号近 7 天免费额度已用完，已暂停至恢复时间")
            if re.search(r"登录后才能|请先登录|扫码登录", text):
                raise HTTPException(409, "需要先在该账号浏览器登录豆包")
            if re.search(r"人机验证|安全验证|验证码|captcha", text, re.I):
                raise HTTPException(409, "页面要求人工验证，未发送")
            if re.search(r"额度不足|次数已用完|已达上限|请开通会员", text):
                raise HTTPException(409, "账号额度不足，未发送")
            if await dismiss_blocking_dialogs(page):
                state = await read_state(page)
            # A setup failure can leave a live tab bound to a needs_review task.
            # Sending a confirmation message in that tab may start a generation
            # even though this task's prompt never left the composer. Only trust
            # the persisted submitted marker, or a manual task whose page itself
            # proves that its prompt was already sent.
            if item["web"].get("submission_state") != "submitted":
                bound_index = item["web"].get("result_card_index")
                bound_index = int(bound_index) if bound_index is not None else -1
                manually_sent = bool(
                    item["status"] in (MANUAL_WAIT, "needs_review")
                    and (
                        state.get("awaitingConfirm")
                        or state.get("generationStarted")
                        or state.get("running")
                        or (state.get("done") and int(state.get("videoCards") or 0) > bound_index)
                    )
                )
                if not manually_sent:
                    raise HTTPException(
                        409,
                        "任务提示词尚未确认提交，禁止发送确认语；请重新准备页面",
                    )
            await send_composer_text(page, confirmation_text)
            how = f"composer:{confirmation_text}"
            verdict, _ = await wait_confirm_send(
                page, state, int(state.get("videoCards") or 0),
                float(os.getenv("DOUBAO_CONFIRM_SEND_GRACE", "10")))
            if verdict == "not_sent":
                raise HTTPException(409, "确认语没有发出去，请在豆包页面核对")
            live = (await read_state(page)).get("url") or url
            with db() as c:
                w = c.execute(
                    "SELECT duration, quota_day, quota_state "
                    "FROM video_web_jobs WHERE job_id=?",
                    (jobid,),
                ).fetchone()
                dur = int(w["duration"] or 0) if w else 0
                day = local_day()
                state = (w["quota_state"] or "") if w else ""
                if needs_new_attempt:
                    # 补发确认语前，旧尝试未下载成功，只释放旧预占。
                    settle_quota(
                        c,
                        jobid,
                        "needs_review",
                        prior_status=item["status"],
                        error_code=item["web"].get("error_code") or "",
                    )
                w = c.execute(
                    "SELECT duration, quota_day, quota_state "
                    "FROM video_web_jobs WHERE job_id=?",
                    (jobid,),
                ).fetchone()
                state = (w["quota_state"] or "") if w else ""
                next_status = "generating" if item["status"] in (MANUAL_WAIT, "confirming", "needs_review") else item["status"]
                now = ts()
                c.execute("UPDATE jobs SET status=?, updated_at=?, error_message='' WHERE id=?",
                          (next_status, now, jobid))
                c.execute(
                    "UPDATE video_web_jobs SET phase=?,phase_started_at=?,"
                    "last_heartbeat_at=?,manual_confirmation_pending=0 WHERE job_id=?",
                    (next_status, now, now, jobid),
                )
                if live and CHAT_PAGE_URL.search(live):
                    session_url, session_id = session_binding(live)
                    c.execute(
                        "UPDATE video_web_jobs SET web_page_url=?,session_url=?,session_id=? "
                        "WHERE job_id=?",
                        (live, session_url, session_id, jobid),
                    )
                c.execute("INSERT INTO video_web_events(job_id,status,message,timestamp) VALUES(?,?,?,?)",
                          (jobid, next_status, f"人工发送确认语预设“{preset['name']}”：{how}", ts()))
                if w and (needs_new_attempt or not quota_held_today(w)):
                    if (state in ("", "reserved") and w["quota_day"]
                            and w["quota_day"] != day):
                        c.execute(
                            "UPDATE account_quota SET reserved_seconds=MAX(0,reserved_seconds-?) "
                            "WHERE account_id=? AND day=?",
                            (dur, account_id, w["quota_day"]),
                        )
                    c.execute("UPDATE video_web_jobs SET quota_day=?, quota_state='reserved', error_code='' WHERE job_id=?",
                              (day, jobid))
                    reserve_quota(c, account_id, dur, day)
                else:
                    c.execute("UPDATE video_web_jobs SET error_code='' WHERE job_id=?", (jobid,))
            if not item["web"].get("operator_takeover"):
                await begin_recall(jobid, operator_action=operator_action)
            return {"ok": True, "job_id": jobid, "preset_id": preset["id"],
                    "preset_name": preset["name"], "how": how,
                    "message": "确认语已发送"}
        except Exception as exc:
            await record_action_failure(
                jobid,
                exc,
            )
            raise
        finally:
            active_confirmation_jobs.discard(jobid)
            if jobid not in persisted_processing_job_ids():
                await release_processing_job(jobid)

    def claim_recall(jobid: str, preserve_downloaded: bool = False) -> str:
        """Atomically claim a persisted recall lease; stale leases may be reclaimed.

        A forced re-download of an archived task is an artifact maintenance
        operation: it must not move the task out of the archived bucket.
        """
        token = uuid.uuid4().hex
        cutoff = (datetime.now(timezone.utc) - timedelta(minutes=15)).isoformat(timespec="seconds")
        with db() as c:
            c.execute("BEGIN IMMEDIATE")
            claimed = c.execute(
                """UPDATE video_web_jobs
                   SET recall_state='recalling', recall_token=?, recall_started_at=?
                   WHERE job_id=? AND (recall_state!='recalling' OR recall_started_at='' OR recall_started_at<?)""",
                (token, ts(), jobid, cutoff))
            if not claimed.rowcount:
                raise HTTPException(409, "该任务已有召回操作正在执行")
            now = ts()
            if preserve_downloaded:
                c.execute(
                    "UPDATE video_web_jobs SET error_code='',error_class='' WHERE job_id=?",
                    (jobid,),
                )
                c.execute(
                    "INSERT INTO video_web_events(job_id,status,message,timestamp) "
                    "VALUES(?,?,?,?)",
                    (jobid, "downloaded",
                     "已取得数据库召回锁，重新下载并校验原归档结果（任务保持已归档）", now),
                )
            else:
                c.execute(
                    "UPDATE jobs SET status='generating', error_message='', updated_at=? "
                    "WHERE id=?",
                    (now, jobid),
                )
                c.execute(
                    "UPDATE video_web_jobs SET phase='generating',phase_started_at=?,"
                    "last_heartbeat_at=?,manual_confirmation_pending=0,"
                    "error_code='',error_class='' WHERE job_id=?",
                    (now, now, jobid),
                )
                c.execute(
                    "INSERT INTO video_web_events(job_id,status,message,timestamp) "
                    "VALUES(?,?,?,?)",
                    (jobid, "generating",
                     "已取得数据库召回锁，使用原会话等待结果（不会重新提交）", now),
                )
        return token

    def release_recall(jobid: str, token: str) -> None:
        with db() as c:
            c.execute("""UPDATE video_web_jobs SET recall_state='', recall_token='', recall_started_at=''
                         WHERE job_id=? AND recall_token=?""", (jobid, token))

    def validate_recall_url(item, url):
        if not url or not CHAT_PAGE_URL.search(url):
            if item["status"] == MANUAL_WAIT:
                raise HTTPException(409, "准备页面已关闭，且未记录具体会话；请在豆包历史记录中人工核对，"
                                         "并用“复查归档”导入视频")
            raise HTTPException(409, "该任务没有记录具体会话页，无法召回")
        p = urlparse(url)
        is_test_page = (os.getenv("DOUBAO_TEST_MODE") == "1" and p.scheme == "http"
                        and p.hostname in ("127.0.0.1", "localhost"))
        if not is_test_page and (p.scheme != "https" or p.hostname not in ("doubao.com", "www.doubao.com")):
            raise HTTPException(422, "任务网页不是受信任的豆包地址")

    def can_resume_download(jobid, error):
        if error.code not in RESULT_RECOVERY_ERRORS:
            return False
        item = detail(jobid)
        web = item["web"]
        return (item["status"] in ("generating", "downloading", "confirming")
                and web["result_card_index"] is not None and not web["operator_takeover"])

    async def recall_bound_result(jobid: str, account_id: str, token: str, preserve_downloaded: bool,
                                  operator_action: bool, recovery_error: ReviewNeeded | None = None,
                                  detection_pattern: str = DEFAULT_ACCOUNT_SWITCH_DETECTION_PATTERN,
                                  daily_quota_detection_pattern: str = DEFAULT_DAILY_QUOTA_DETECTION_PATTERN,
                                  rolling_quota_detection_pattern: str = DEFAULT_ROLLING_QUOTA_DETECTION_PATTERN):
        if recovery_error:
            now = ts()
            with db() as c:
                c.execute(
                    "UPDATE video_web_jobs SET phase_started_at=?,recall_started_at=?,last_heartbeat_at=? "
                    "WHERE job_id=? AND recall_token=?", (now, now, now, jobid, token),
                )
                c.execute(
                    "INSERT INTO video_web_events(job_id,status,message,timestamp) VALUES(?,?,?,?)",
                    (jobid, "generating", f"{recovery_error.message}。自动恢复原任务流程，再次等待并下载原视频（限一次）", now),
                )
        item = detail(jobid)
        idle_close = idle_close_tasks.pop(account_id, None)
        if idle_close is not None and not idle_close.done():
            idle_close.cancel()
        url = (item["web"].get("web_page_url") or "").strip()
        expected_session = (item["web"].get("session_id") or session_binding(url)[1]) if recovery_error else ""
        prepared = prepared_pages.get(jobid)
        is_manual = ((item["web"].get("submit_mode") or "auto") == "manual"
                     or (prepared is not None and not prepared.is_closed()))
        manual_result = is_manual if recovery_error is None else item["web"].get("submit_mode") == "manual"
        async with locks.setdefault(account_id, asyncio.Lock()):
            async with browser_slot(jobid, operator_action=operator_action):
                ctx = await open_job_browser(token, account_id)
                # 人工发送任务的页面可能还停在还没发消息的临时会话上；优先复用它，
                # 这样用户在网页发送后 URL 已转成真实 /chat/<id> 时能一并记录下来。
                if prepared is not None and not prepared.is_closed():
                    page = prepared
                    await bind_task_page(jobid, page)
                    try:
                        await page.bring_to_front()
                    except Exception:
                        pass
                    await page.wait_for_timeout(800)
                    try:
                        live = (await read_state(page)).get("url") or ""
                    except Exception:
                        live = ""
                    p = urlparse(live)
                    trusted = (p.hostname in ("doubao.com", "www.doubao.com")
                               or (os.getenv("DOUBAO_TEST_MODE") == "1"
                                   and p.hostname in ("127.0.0.1", "localhost")))
                    if live and trusted and CHAT_PAGE_URL.search(live) and not expected_session:
                        url = live
                        session_url, session_id = session_binding(url)
                        with db() as c:
                            c.execute(
                                "UPDATE video_web_jobs SET web_page_url=?,session_url=?,"
                                "session_id=? WHERE job_id=?",
                                (url, session_url, session_id, jobid),
                            )
                else:
                    validate_recall_url(item, url)
                    prepared_pages.pop(jobid, None)
                    page = await ctx.new_page()
                    await bind_task_page(jobid, page)
                    await page.goto(url, wait_until="domcontentloaded", timeout=60000)
                    await page.wait_for_timeout(1500)
                opened_at = asyncio.get_running_loop().time()
                load_grace = float(os.getenv("DOUBAO_RECALL_LOAD_GRACE", "20"))
                deadline = (asyncio.get_running_loop().time()
                            + float(os.getenv("DOUBAO_RECALL_TIMEOUT", "900")))
                raw_index = item["web"].get("result_card_index")
                while asyncio.get_running_loop().time() < deadline:
                    with db() as c:
                        c.execute(
                            "UPDATE video_web_jobs SET last_heartbeat_at=? "
                            "WHERE job_id=?",
                            (ts(), jobid),
                        )
                    state = await read_state_for_detection(
                        page, detection_pattern, daily_quota_detection_pattern,
                        rolling_quota_detection_pattern,
                    )
                    text = state.get("text") or ""
                    if re.search(r"登录后才能|请先登录|扫码登录", text):
                        raise ReviewNeeded("LOGIN_REQUIRED", "召回时发现账号需要重新登录")
                    if re.search(r"人机验证|安全验证|验证码|captcha", text, re.I):
                        raise ReviewNeeded("VERIFICATION_REQUIRED", "召回页面要求人工验证")
                    if (
                        not preserve_downloaded
                        and int(state.get("videoCards") or 0) <= int(raw_index or 0)
                    ):
                        check_daily_video_quota(
                            state, daily_quota_detection_pattern,
                            rolling_quota_detection_pattern,
                        )
                        check_unsupported_model_submission(state)
                    if await dismiss_blocking_dialogs(page):
                        state = await read_state_for_detection(
                            page, detection_pattern, daily_quota_detection_pattern,
                            rolling_quota_detection_pattern,
                        )
                    if expected_session and session_binding(state.get("url"))[1] != expected_session:
                        raise ReviewNeeded("RESULT_BINDING_MISSING", "当前网页与原任务会话不一致，请人工核对")
                    if state["failed"]:
                        raise ReviewNeeded("GENERATION_FAILED", "豆包页面明确显示生成失败")
                    if state["awaitingConfirm"]:
                        # 刚打开持久化会话时消息列表尚未水合，最后一条仍是历史的
                        # “确认后开始生成”文案；不能在加载宽限期内据此判死。
                        if asyncio.get_running_loop().time() - opened_at < load_grace:
                            await adaptive_poll(page, opened_at)
                            continue
                        raise ReviewNeeded("CONFIRM_REQUIRED", "页面仍等待确认；召回不会自动补发确认消息")

                    card_count = int(state.get("videoCards") or 0)
                    card_index = int(raw_index) if raw_index is not None else None
                    if card_index is None and card_count == 1:
                        card_index = 0
                        with db() as c:
                            c.execute("UPDATE video_web_jobs SET result_card_index=0 WHERE job_id=?", (jobid,))
                    if card_index is None and card_count > 1:
                        raise ReviewNeeded("RESULT_BINDING_MISSING",
                                           "旧任务缺少提交前卡片序号，且会话有多个视频，禁止猜测最后一个结果")
                    if card_index is not None and card_count > card_index and not state["runningLast"]:
                        target = (downloads / "library" / safe(item["project_id"]) / safe(item["episode_id"])
                                  / safe(item["shot_id"] or jobid) / (jobid + ".mp4"))
                        result = await download_result_video(
                            page, set(state.get("videoUrls") or []), target,
                            card_index=card_index, allow_known=True)
                        path = result["output"]
                        await finish_downloaded(
                            jobid,
                            "已关联人工发送后生成的视频并归档（无水印成片）" if manual_result
                            else "按任务绑定的视频卡片召回并归档（无水印成片）",
                            {"video_url": result["video_url"],
                             "web_page_url": state.get("url") or url,
                             "output": path},
                            result_source="manual_web_link" if manual_result else "bound_web_recall",
                            close_account_after=False)
                        return page
                    if not state["runningLast"] and card_count == 0:
                        # 人工发送时操作者可能刚点过发送：最后一条助手消息会先说
                        # “本次使用…生成”，此时应继续等卡片，而不是立即判失败。
                        if is_manual and state.get("generationStarted"):
                            await adaptive_poll(page, opened_at)
                            continue
                        # 刚打开会话时消息列表还在水合，卡片尚未挂载不能当成“没有结果”。
                        if asyncio.get_running_loop().time() - opened_at < load_grace:
                            await adaptive_poll(page, opened_at)
                            continue
                        hint = "；请先在豆包网页点击发送并等待生成" if is_manual else ""
                        raise ReviewNeeded("RESULT_NOT_READY", "原会话尚未出现与任务绑定的视频结果" + hint)
                    await adaptive_poll(page, opened_at)
                raise ReviewNeeded("WAIT_TIMEOUT", "召回等待超时；保留额度未知状态，可稍后再次召回")

    async def recall_worker(jobid: str, account_id: str, token: str, preserve_downloaded: bool,
                            operator_action: bool):
        page = None
        download_succeeded = False
        recovering_download = False
        daily_quota_exhausted = False
        unsupported_model_submission = False
        rolling_quota_pause_until = ""
        try:
            switch_settings = account_switch_settings()
            detection_pattern = switch_settings["detection_pattern"]
            daily_quota_detection_pattern = switch_settings["daily_quota_detection_pattern"]
            rolling_quota_detection_pattern = switch_settings["rolling_quota_detection_pattern"]
            try:
                page = await recall_bound_result(
                    jobid, account_id, token, preserve_downloaded, operator_action,
                    detection_pattern=detection_pattern,
                    daily_quota_detection_pattern=daily_quota_detection_pattern,
                    rolling_quota_detection_pattern=rolling_quota_detection_pattern,
                )
            except ReviewNeeded as error:
                if preserve_downloaded or not can_resume_download(jobid, error):
                    raise
                recovering_download = True
                page = await recall_bound_result(
                    jobid, account_id, token, False, operator_action, error,
                    detection_pattern=detection_pattern,
                    daily_quota_detection_pattern=daily_quota_detection_pattern,
                    rolling_quota_detection_pattern=rolling_quota_detection_pattern,
                )
            download_succeeded = True
        except ReviewNeeded as e:
            if preserve_downloaded:
                emit(jobid, "downloaded", "重新下载失败，已保留原归档视频：" + e.message, code=e.code)
            else:
                emit(jobid, "needs_review", e.message, code=e.code)
                daily_quota_exhausted = e.code == DAILY_QUOTA_EXHAUSTED
                unsupported_model_submission = e.code == MODEL_SUBMISSION_UNSUPPORTED
                if e.code == ROLLING_QUOTA_EXHAUSTED:
                    rolling_quota_pause_until = getattr(e, "pause_until", "") or ""
        except Exception as e:
            if preserve_downloaded:
                emit(jobid, "downloaded", "重新下载失败，已保留原归档视频：" + str(e)[:300], code="RECALL_EXCEPTION")
            else:
                emit(jobid, "needs_review", str(e)[:350], code="RECALL_EXCEPTION")
        finally:
            opening_windows.pop(token, None)
            release_recall(jobid, token)
            pending.pop(jobid, None)
            await release_account_slot_if_finished(jobid, account_id)
            if unsupported_model_submission and not recovering_download:
                await auto_switch_after_exception(
                    jobid, account_id, MODEL_SUBMISSION_UNSUPPORTED
                )
            elif daily_quota_exhausted and not recovering_download:
                await retry_after_daily_video_quota(jobid, account_id)
            elif rolling_quota_pause_until and not recovering_download:
                pause_account_until(account_id, rolling_quota_pause_until, jobid)
            if download_succeeded:
                await cleanup_downloaded_browser(jobid, account_id, page=page)

    async def begin_recall(jobid: str, wait: bool = False, force_redownload: bool = False, *,
                           operator_action: bool = False):
        async with account_condition:
            item = detail(jobid)
            preserve_downloaded = item["status"] == "downloaded"
            if preserve_downloaded and not force_redownload:
                return item
            allowed = ("downloaded", "needs_review", "stopped", MANUAL_WAIT, "confirming", "generating")
            if item["status"] not in allowed:
                raise HTTPException(409, "当前任务状态不支持关联原结果")
            prepared = prepared_pages.get(jobid)
            reusable = prepared is not None and not prepared.is_closed()
            if prepared is not None and not reusable:
                prepared_pages.pop(jobid, None)
            url = (item["web"].get("web_page_url") or "").strip()
            if not reusable:
                validate_recall_url(item, url)
            account_id = item.get("account_id")
            if not account_id:
                raise HTTPException(409, "任务所属账号已删除")
            task = pending.get(jobid)
            replacing = task is not None and not task.done()
            # Only a generation with a bound card can hand off to recall.
            if replacing and (item["status"] != "generating"
                              or item["web"].get("result_card_index") is None
                              or item["web"].get("recall_state") == "recalling"):
                return item
            if account_slot_is_busy(account_id, jobid):
                raise HTTPException(
                    409,
                    "该账号正在处理另一个任务；当前任务保留原状态，待账号空闲后再操作",
                )
            if replacing:
                task.cancel()
            else:
                if not preserve_downloaded:
                    check_action_capacity(jobid, operator_action)
                reusable_windows = reusable_windows_only(operator_action)
                if reusable_windows is not None and account_id not in reusable_windows:
                    raise BrowserWindowsFull()
                token = claim_recall(jobid, preserve_downloaded=preserve_downloaded)
                opening_windows[token] = account_id
                if not preserve_downloaded:
                    processing_job_ids.add(jobid)
                account_owners.setdefault(account_id, set()).add(jobid)
                if not wait:
                    pending[jobid] = asyncio.create_task(
                        recall_worker(jobid, account_id, token, preserve_downloaded, operator_action))
                    pending[jobid].add_done_callback(lambda _: opening_windows.pop(token, None))
                    return detail(jobid)
        if replacing:
            await asyncio.gather(task, return_exceptions=True)
            return await begin_recall(jobid, wait=wait, force_redownload=force_redownload, operator_action=operator_action)
        await recall_worker(jobid, account_id, token, preserve_downloaded, operator_action)
        return detail(jobid)

    @app.post("/api/v1/videos/generations/{jobid}/recall", tags=["Doubao Web Video"])
    async def recall(jobid: str, force_redownload: bool = False, operator_action: OperatorAction = False,
                     x_api_key: Optional[str] = Header(None)):
        """Idempotently resume/download an existing result; never submits generation."""
        auth(x_api_key); ensure_schema()
        return await begin_recall(jobid, force_redownload=force_redownload, operator_action=operator_action)

    @app.post("/api/v1/videos/generations/{jobid}/takeover", tags=["Chrome Extension"])
    async def takeover_task(jobid: str, x_api_key: Optional[str] = Header(None)):
        """Stop automation for one exact task while preserving its page and progress."""
        auth(x_api_key); ensure_schema()
        async with restart_locks.setdefault(jobid, asyncio.Lock()):
            item = detail(jobid)
            if item["web"].get("operator_takeover"):
                return item
            previous_status = item["status"]
            idle_close = idle_close_tasks.pop(item.get("account_id"), None)
            if idle_close is not None:
                idle_close.cancel()
            with db() as c:
                c.execute(
                    "UPDATE video_web_jobs SET operator_takeover=1,takeover_status=? WHERE job_id=?",
                    (previous_status, jobid),
                )
                c.execute(
                    "INSERT INTO video_web_events(job_id,status,message,timestamp) VALUES(?,?,?,?)",
                    (jobid, previous_status, "操作者已接管当前任务网页，自动化操作已暂停", ts()),
                )
            task = pending.get(jobid)
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                if pending.get(jobid) is task:
                    pending.pop(jobid, None)
            if previous_status in ACTIVE:
                emit(
                    jobid,
                    "needs_review",
                    "人工接管已暂停当前任务自动化；页面与原任务进度均已保留",
                    code="MANUAL_TAKEOVER",
                )
            return detail(jobid)

    @app.post("/api/v1/videos/generations/{jobid}/resume-takeover", tags=["Chrome Extension"])
    async def resume_takeover(jobid: str, operator_action: OperatorAction = False,
                              x_api_key: Optional[str] = Header(None)):
        """Release queued or completed jobs, or resume watching an existing result."""
        auth(x_api_key); ensure_schema()
        async with restart_locks.setdefault(jobid, asyncio.Lock()):
            item = detail(jobid)
            if not item["web"].get("operator_takeover"):
                raise HTTPException(409, "当前任务没有处于人工接管状态")
            status = item["status"]
            if status in ("queued", "ready"):
                message = "人工接管已结束，任务恢复原排队安排"
            elif status == "downloaded":
                message = "人工接管已结束，视频已下载"
            else:
                resumed = await begin_recall(jobid, operator_action=operator_action)
                status = resumed["status"]
                message = "人工接管已结束，恢复生成中并继续等待原结果"
            with db() as c:
                c.execute(
                    "UPDATE video_web_jobs SET operator_takeover=0 WHERE job_id=?",
                    (jobid,),
                )
                c.execute(
                    "INSERT INTO video_web_events(job_id,status,message,timestamp) VALUES(?,?,?,?)",
                    (jobid, status, message, ts()),
                )
            if status in ("downloaded", "queued", "ready") and item.get("account_id"):
                await release_account_slot(jobid, item["account_id"])
            return detail(jobid)

    @app.post("/api/v1/videos/generations/{jobid}/download-result", tags=["Doubao Web Video"])
    async def download_result(jobid: str, confirm_review: bool = False, operator_action: OperatorAction = False,
                              x_api_key: Optional[str] = Header(None)):
        """Backward-compatible alias for the unified recall endpoint."""
        auth(x_api_key); ensure_schema()
        if not confirm_review:
            raise HTTPException(422, "必须明确确认已在豆包网页核对视频与分镜归属")
        return await begin_recall(jobid, wait=True, operator_action=operator_action)

    @app.post("/api/v1/videos/generations/{jobid}/push-result", tags=["Doubao Web Video"])
    async def push_result(jobid: str):
        """Deliver an archived video through the outbox, independently of generation."""
        ensure_schema()
        row = get_job(jobid)
        if not row["video_path"]:
            raise HTTPException(409, "请先下载并归档视频，再推送服务器")
        with db() as c:
            push = c.execute(
                "SELECT result_push_url,result_push_token,duration,error_code,"
                "delivery_attempts FROM video_web_jobs WHERE job_id=?",
                (jobid,),
            ).fetchone()
        if not push or not push["result_push_url"]:
            raise HTTPException(409, "该任务不是由支持回推的 H3 服务提交，无法推送")

        target = authorized_callback_url(base, jobid, push["result_push_url"], push["result_push_token"])
        if not target:
            raise HTTPException(422, "请检查该任务的回传授权和当前调度中心地址")
        video_path = resolved_path(row["video_path"], base)
        if not video_path.is_file():
            raise HTTPException(404, "本地归档视频不存在，请重新下载")

        attempt = int(push["delivery_attempts"] or 0) + 1
        with db() as c:
            c.execute(
                "UPDATE video_web_jobs SET delivery_state='pending',"
                "delivery_attempts=?,delivery_error='',delivery_next_retry_at='' "
                "WHERE job_id=?",
                (attempt, jobid),
            )
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(600.0, connect=15.0), verify=service_tls(target)
            ) as client:
                with video_path.open("rb") as video:
                    response = await client.post(
                        target,
                        headers=callback_headers(push["result_push_token"]),
                        data={"duration": str(push["duration"] or "")},
                        files={"file": (video_path.name, video, "video/mp4")},
                    )
            if not response.is_success:
                try:
                    payload = response.json()
                    detail_msg = (
                        payload.get("message")
                        or payload.get("detail")
                        or response.text
                    )
                except Exception:
                    detail_msg = response.text
                raise RuntimeError(
                    f"H3 返回 HTTP {response.status_code}：{str(detail_msg)[:300]}"
                )
        except Exception as exc:
            message = str(exc)[:500]
            retry_after = min(900, 30 * (2 ** min(attempt - 1, 5)))
            retry_at = (
                datetime.now(timezone.utc) + timedelta(seconds=retry_after)
            ).isoformat(timespec="seconds")
            with db() as c:
                c.execute(
                    "UPDATE video_web_jobs SET delivery_state='failed',"
                    "delivery_error=?,delivery_next_retry_at=?,"
                    "result_push_error=?,error_code='',error_class='' "
                    "WHERE job_id=?",
                    (message, retry_at, message, jobid),
                )
                current = c.execute(
                    "SELECT status FROM jobs WHERE id=?", (jobid,)
                ).fetchone()
                c.execute(
                    "INSERT INTO video_web_events(job_id,status,message,timestamp) "
                    "VALUES(?,?,?,?)",
                    (jobid, current["status"] if current else "downloaded",
                     f"服务器推送失败（第 {attempt} 次）：{message}", ts()),
                )
            raise HTTPException(502, f"推送 H3 失败：{message}") from exc

        pushed_at = ts()
        with db() as c:
            recovered = (
                row["status"] == "needs_review"
                and push["error_code"] == "RESULT_PUSH_FAILED"
            )
            c.execute(
                "UPDATE video_web_jobs SET result_pushed_at=?,result_push_error='',"
                "delivery_state='delivered',delivery_error='',"
                "delivery_next_retry_at='',error_code='',error_class='' "
                "WHERE job_id=?",
                (pushed_at, jobid),
            )
            if recovered:
                c.execute(
                    "UPDATE jobs SET status='downloaded',error_message='',"
                    "updated_at=? WHERE id=?",
                    (pushed_at, jobid),
                )
                c.execute(
                    "UPDATE video_web_jobs SET phase='downloaded',"
                    "phase_started_at=?,last_heartbeat_at=? WHERE job_id=?",
                    (pushed_at, pushed_at, jobid),
                )
            c.execute(
                "INSERT INTO video_web_events(job_id,status,message,timestamp) "
                "VALUES(?,?,?,?)",
                (jobid, "downloaded" if recovered else row["status"],
                 f"已将归档视频推送到 H3（第 {attempt} 次）", pushed_at),
            )
        if recovered:
            # A push-only recovery turns a human-review hand-off into an archived
            # task. Drop any stale slot reservation and release the account lock.
            await release_processing_job(jobid)
            if row["account_id"]:
                await release_account_slot_if_finished(jobid, row["account_id"])
        return {
            "ok": True,
            "job_id": jobid,
            "pushed_at": pushed_at,
            "delivery_state": "delivered",
            "delivery_attempts": attempt,
        }

    def redispatch_queued_jobs() -> int:
        """Re-admit auto jobs that are queued but have no live worker.

        A worker can disappear after a quota/allocation failure, after an account
        wait timeout, or after an unexpected cancel. Without this tick those jobs
        sit in ``queued`` until a human clicks again or the service restarts.
        """
        now = ts()
        with db() as c:
            rows = c.execute(
                "SELECT j.id FROM jobs j JOIN video_web_jobs w ON j.id=w.job_id "
                "WHERE j.status='queued' "
                "AND COALESCE(w.operator_takeover,0)=0 AND COALESCE(w.dispatch_revoked,0)=0 "
                "AND COALESCE(w.dispatched_at,'')!='' "
                "AND COALESCE(w.next_retry_at,'') <= ? "
                "ORDER BY j.created_at ASC, j.id ASC LIMIT 50",
                (now,),
            ).fetchall()
        started = 0
        for row in rows:
            jobid = row["id"]
            task = pending.get(jobid)
            if task is not None and not task.done():
                continue
            try:
                release_queued_auto_account(jobid)
                req = assemble_req(jobid)
                start_worker(jobid, req, avoid_account_for(jobid))
                started += 1
            except HTTPException as exc:
                # Keep the job from being rescanned every tick when the dispatch is
                # not viable yet (quota short, account archived/paused, ...).
                with db() as c:
                    state = c.execute(
                        "SELECT status FROM jobs WHERE id=?", (jobid,)
                    ).fetchone()
                if state is not None and state["status"] == "queued":
                    defer_job(
                        jobid,
                        f"自动重派暂不可执行（{exc.detail}），稍后重试",
                        extra_seconds=240.0,
                    )
                continue
            except Exception:
                logger.exception("Could not redispatch queued job %s", jobid)
        return started

    def run_scheduled_dispatch(now: Optional[datetime] = None) -> int:
        """Release all untouched queued jobs once after the configured local time."""
        setting = local_scheduled_dispatch_setting()
        if not setting["scheduled_dispatch_enabled"]:
            return 0
        local_now = now or datetime.now().astimezone()
        if local_now.tzinfo is None:
            local_now = local_now.astimezone()
        today = local_now.strftime("%Y-%m-%d")
        if (
            local_now.strftime("%H:%M") < setting["scheduled_dispatch_time"]
            or setting["scheduled_dispatch_last_date"] == today
        ):
            return 0
        with db() as c:
            rows = c.execute(
                "SELECT j.id FROM jobs j JOIN video_web_jobs w ON j.id=w.job_id "
                "WHERE j.status='queued' AND COALESCE(w.operator_takeover,0)=0 AND COALESCE(w.dispatched_at,'')='' "
                "ORDER BY j.created_at ASC, j.id ASC"
            ).fetchall()
        released = 0
        for row in rows:
            jobid = row["id"]
            try:
                req = assemble_req(jobid)
                resolve_assets(req)
                if req.account_id and get_account(req.account_id)["archived"]:
                    raise HTTPException(409, "账号已归档")
                start_worker(jobid, req, avoid_account_for(jobid))
                released += 1
            except HTTPException as exc:
                logger.warning(
                    "Scheduled dispatch skipped job %s: %s", jobid, exc.detail
                )
            except Exception:
                logger.exception("Scheduled dispatch failed for job %s", jobid)
        with db() as c:
            c.execute(
                "INSERT INTO local_settings(key,value) "
                "VALUES('scheduled_dispatch_last_date',?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (today,),
            )
        logger.info(
            "Scheduled dispatch released %s of %s queued jobs for %s",
            released,
            len(rows),
            today,
        )
        return released

    async def scheduled_dispatch_loop() -> None:
        while True:
            try:
                run_scheduled_dispatch()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Daily scheduled dispatch failed")
            await asyncio.sleep(30)

    async def next_task_timer_loop() -> None:
        while True:
            try:
                async with next_dispatch_lock:
                    timer_changed.clear()
                    timer = next_task_timer()
                    if timer["enabled"] and timer["deadline_ms"] <= time.time() * 1000:
                        # Claim one period before dispatch. Missed periods never accumulate.
                        restart_timer_period(timer)
                        sync_processing_job_ids()
                        if processing_slot_available():
                            task = next_pending_task(include_dispatched=False)
                            if task and timer_has_window(task):
                                await dispatch_selected_task(task, bypass_processing_limit=False)
                    delay = max(0, timer["deadline_ms"] / 1000 - time.time()) if timer["enabled"] else None
                await asyncio.wait_for(timer_changed.wait(), timeout=delay)
            except asyncio.TimeoutError:
                continue
            except Exception:
                logger.exception("Global next-task timer failed")
                await asyncio.sleep(1)

    async def queue_tick_loop() -> None:
        while True:
            await asyncio.sleep(queue_retry_interval_seconds())
            try:
                redispatch_queued_jobs()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Automatic queue tick failed")

    def _phase_age_seconds(value: str) -> Optional[float]:
        if not value:
            return None
        try:
            started = datetime.fromisoformat(value)
        except (TypeError, ValueError):
            return None
        if started.tzinfo is None:
            started = started.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - started).total_seconds()

    def _stall_limit(status: str) -> float:
        try:
            if status == "generating":
                return float(os.getenv("DOUBAO_STALL_GENERATING_SECONDS", "1080"))
            if status == "downloading":
                return float(os.getenv("DOUBAO_STALL_DOWNLOADING_SECONDS", "600"))
            return float(os.getenv("DOUBAO_STALL_PREPARE_SECONDS", "300"))
        except ValueError:
            return 300.0

    async def stall_watchdog_once() -> int:
        """Kill workers that stopped making progress and release their resources.

        This is the last line of defence for “绝对不能卡”: even an unforeseen
        Playwright/browser hang only costs one phase timeout, never the queue.
        """
        with db() as c:
            rows = c.execute(
                "SELECT j.id,j.status,j.updated_at,w.phase_started_at,"
                "w.manual_confirmation_pending,w.operator_takeover "
                "FROM jobs j JOIN video_web_jobs w ON j.id=w.job_id "
                f"WHERE j.status IN ({','.join('?' * len(ACTIVE))})",
                tuple(ACTIVE),
            ).fetchall()
        interrupted = 0
        for row in rows:
            jobid = row["id"]
            if row["operator_takeover"]:
                continue
            task = pending.get(jobid)
            if task is None or task.done():
                # An explicit human hand-off has no worker by design, regardless
                # of the task's original submit_mode.
                if row["status"] == "confirming" and row["manual_confirmation_pending"]:
                    continue
                # Orphaned running row (worker vanished without a terminal emit).
                age = _phase_age_seconds(row["phase_started_at"] or row["updated_at"])
                if age is None or age < 120:
                    continue
                if row["status"] == "generating":
                    try:
                        # Reattach to the original result; recall never resubmits.
                        await begin_recall(jobid)
                    except BrowserWindowsFull:
                        continue  # Retry the original result watcher on the next watchdog tick.
                    except Exception:
                        logger.exception("Could not restore result watcher for %s", jobid)
                    else:
                        continue
                emit(
                    jobid,
                    "needs_review",
                    "执行器已退出但任务未收尾，已自动释放资源",
                    code="STALL_TIMEOUT",
                )
                interrupted += 1
                continue
            limit = _stall_limit(row["status"])
            age = _phase_age_seconds(row["phase_started_at"])
            if age is None or age <= limit:
                continue
            emit(
                jobid,
                "needs_review",
                f"阶段 {row['status']} 超过 {int(limit)} 秒无进展，已自动中断并释放资源",
                code="STALL_TIMEOUT",
            )
            task.cancel()
            interrupted += 1
        return interrupted

    async def stall_watchdog_loop() -> None:
        try:
            interval = max(1.0, float(os.getenv("DOUBAO_STALL_CHECK_SECONDS", "15")))
        except ValueError:
            interval = 15.0
        while True:
            await asyncio.sleep(interval)
            try:
                await stall_watchdog_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Stall watchdog failed")

    app.state.video_queue_tick = queue_tick_loop
    app.state.video_scheduled_dispatch = scheduled_dispatch_loop
    app.state.video_next_task_timer = next_task_timer_loop
    app.state.video_run_scheduled_dispatch = run_scheduled_dispatch
    app.state.video_stall_watchdog = stall_watchdog_loop
    app.state.video_redispatch = redispatch_queued_jobs
    app.state.video_stall_watchdog_once = stall_watchdog_once

    def resume_queued_jobs() -> int:
        """Restart only jobs that were already released."""
        with db() as c:
            rows = c.execute(
                "SELECT j.id,j.account_id FROM jobs j "
                "JOIN video_web_jobs w ON j.id=w.job_id "
                "WHERE j.status='queued' "
                "AND COALESCE(w.operator_takeover,0)=0 AND COALESCE(w.dispatch_revoked,0)=0 "
                "AND COALESCE(w.dispatched_at,'')!='' "
                "ORDER BY j.created_at ASC"
            ).fetchall()

        started = 0
        for row in rows:
            # 未绑账号是自动任务的常态（账号在进入处理前才分配），不能因此跳过：
            # 否则重启后这类排队任务再无人认领，自动队列静默停摆。worker 会在拿到
            # 名额后自行分配账号，分配不到就退回待处理并记录原因。
            try:
                release_queued_auto_account(row["id"])
                req = assemble_req(row["id"])
                if req.account_id:
                    # 已绑定账号的要先确认可用；未绑定的交给 worker 分配。
                    account = get_account(req.account_id)
                    if bool(account["archived"]) or bool(
                        account_value(account, "paused", 0)
                    ):
                        continue
                start_worker(row["id"], req, avoid_account_for(row["id"]))
                started += 1
            except Exception:
                logger.exception(
                    "Could not resume queued job %s after startup",
                    row["id"],
                )
        if started:
            logger.info("Resumed %s persisted automatic jobs", started)
        return started

    app.state.video_resume_queue = resume_queued_jobs

    @app.get("/api/v1/videos/capabilities",tags=["Doubao Web Video"])
    async def capabilities():
        return {"provider":"doubao_web","modes":list(MODES),
                "ratios":"doubao_ui_defined","durations":"doubao_ui_defined",
                "state":"implemented_live_verified","precise_ui_controls_required":True,
                "assets":"local_upload_with_explicit_slots","automatic_account_rotation":True,
                "submit_modes":["auto","manual"],
                "manual_flow":"manual 任务创建后先排队；在本机点击开始后只填提示词和素材，不点发送；"
                              "操作者在豆包网页发送，出片后点关联下载（recall）归档；"
                              "需要重发时用 resend，job_id 不变，关联下载只认新页面",
                "manual_resend":True,"manual_resend_keeps_job_id":True,
                "manual_fail_verdict":True,
                "manual_review_upload":True,"reconcile_requires_exact_video_url":True,
                "safe_restart":"no_resubmit_if_interrupted",
                "daily_video_seconds":DAILY_VIDEO_SECONDS,
                "account_auto_select":"quota_aware",
                "note":"duration/ratio 以豆包网页实际提供的选项为准（常见 16:9/9:16/1:1、4/10/15 秒），适配器不再硬编码限制；账号每天额度上限可经 DOUBAO_DAILY_VIDEO_SECONDS 覆盖"}

    @app.get("/api/v1/videos/confirm-answer", tags=["Doubao Web Video"])
    async def confirm_answer(x_api_key: Optional[str] = Header(None)):
        """The exact text the adapter sends when Doubao asks to confirm generation."""
        auth(x_api_key); ensure_schema()
        return {"text": default_confirmation_text()}

    # ---- 单入口接口（供外部系统集成，拉取式）----
    # 一个 multipart 请求带上所有图片与参数即可提交；之后轮询状态、下载视频。

    def external_video_status(status: str) -> str:
        # Existing H3 clients use failed + error_code to recognize an explicit stop.
        return "failed" if status == "stopped" else status

    @app.post("/api/v1/videos", status_code=202, tags=["Doubao Web Video"])
    async def create_video_v1(
        job_id: Optional[str] = Form(default=None),
        account_id: Optional[str] = Form(default=None),
        prompt: str = Form(...),
        mode: str = Form("text2video"),
        ratio: str = Form("16:9"),
        duration: int = Form(4),
        model: Optional[str] = Form(default=None),
        project_name: str = Form(""),
        episode_name: str = Form(""),
        shot_name: str = Form(""),
        task_name: str = Form(""),
        # Compatibility for existing callers. New integrations should send the *_name fields above.
        project_id: str = Form(""),
        episode_id: str = Form(""),
        shot_id: str = Form(""),
        idempotency_key: Optional[str] = Form(default=None),
        result_push_url: Optional[str] = Form(default=None),
        result_push_token: Optional[str] = Form(default=None),
        auto_start: Optional[bool] = Form(default=None, description="兼容旧调用，表单提交的新任务统一进入待处理"),
        submit_mode: Optional[str] = Form(default=None),
        reference: Optional[List[UploadFile]] = File(default=None),
        first_frame: Optional[UploadFile] = File(default=None),
        last_frame: Optional[UploadFile] = File(default=None),
        x_api_key: Optional[str] = Header(default=None),
    ):
        """单入口提交：图片作为文件字段直接上传，无需先调用 /assets。"""
        auth(x_api_key); ensure_schema(); ensure_accepting_tasks()
        if mode not in MODES:
            raise HTTPException(422, f"mode 必须是 {list(MODES)} 之一")
        if submit_mode is not None and submit_mode not in ("auto", "manual"):
            raise HTTPException(422, "submit_mode 必须是 auto（自动提交）或 manual（人工发送）")

        async def read_blob(f: UploadFile):
            b = await f.read(MAX_IMAGE + 1)
            await f.close()
            return b

        ref_ids = [store_image_asset(await read_blob(f), f.filename) for f in (reference or [])]
        first_id = store_image_asset(await read_blob(first_frame), first_frame.filename) if first_frame else None
        last_id = store_image_asset(await read_blob(last_frame), last_frame.filename) if last_frame else None

        has_ref, has_first, has_last = bool(ref_ids), bool(first_id), bool(last_id)
        if mode == "text2video" and (has_first or has_last or has_ref):
            raise HTTPException(422, "文生视频不能附带图片")
        if mode == "image2video" and (not has_first or has_last or has_ref):
            raise HTTPException(422, "首帧图生视频需要且只允许 first_frame")
        if mode == "first_last_frame" and (not has_first or not has_last or has_ref):
            raise HTTPException(422, "首尾帧模式需要 first_frame 和 last_frame")
        if mode == "reference_images" and (not has_ref or has_first or has_last or not (1 <= len(ref_ids) <= 9)):
            raise HTTPException(422, "参考图模式需要 1～9 个 reference 文件")

        try:
            req = VideoRequest(job_id=job_id, account_id=account_id, prompt=prompt, mode=mode, ratio=ratio, duration=duration,
                               model=model, project_id=project_name.strip() or project_id,
                               episode_id=episode_name.strip() or episode_id,
                               shot_id=shot_name.strip() or shot_id, task_name=task_name,
                               first_frame_asset_id=first_id, last_frame_asset_id=last_id,
                               reference_asset_ids=ref_ids, idempotency_key=idempotency_key,
                               auto_start=False,
                               submit_mode=submit_mode, result_push_url=result_push_url,
                               result_push_token=result_push_token)
        except ValidationError as e:
            raise HTTPException(422, f"参数校验失败：{e.errors()[0].get('msg', '')}")
        item = create_generation(req)
        return {"job_id": item["id"], "status": external_video_status(item["status"]),
                "account_id": item["account_id"], "submit_mode": item["web"].get("submit_mode", "auto"),
                "status_url": f"/api/v1/videos/{item['id']}",
                "video_url": f"/api/v1/videos/{item['id']}/video"}

    @app.get("/api/v1/videos/{job_id}", tags=["Doubao Web Video"])
    async def video_status_v1(job_id: str, x_api_key: Optional[str] = Header(default=None)):
        auth(x_api_key); ensure_schema()
        item = detail(job_id)
        return {"job_id": job_id, "status": external_video_status(item["status"]),
                "mode": item["web"].get("mode"), "ratio": item["web"].get("ratio"),
                "duration": item["web"].get("duration"),
                "submit_mode": item["web"].get("submit_mode", "auto"),
                "error_code": item["web"].get("error_code"), "error_message": item.get("error_message"),
                "result_source": item["web"].get("result_source"),
                "quota": item.get("quota"),
                "video_url": f"/api/v1/videos/{job_id}/video" if item.get("video_path") else None,
                "web_video_url": item["web"].get("video_url")}

    @app.get("/api/v1/videos/{job_id}/video", tags=["Doubao Web Video"])
    async def video_file_v1(job_id: str, x_api_key: Optional[str] = Header(default=None)):
        auth(x_api_key); ensure_schema()
        row = get_job(job_id)
        if not row["video_path"]:
            raise HTTPException(404, "该任务还没有归档视频")
        path = resolved_path(row["video_path"], downloads)
        if not path.is_file():
            raise HTTPException(404, "视频文件不存在")
        return FileResponse(path, filename=path.name)
