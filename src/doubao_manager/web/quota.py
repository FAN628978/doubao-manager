from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from .config import (
    ACTIVE,
    DAILY_VIDEO_SECONDS,
    MANUAL_WAIT,
    MANUAL_FAILED,
    USER_CANCELED,
    TERMINAL,
)
from .utils import ts

def account_value(account, key: str, default=None):
    if key not in account.keys():
        return default
    value = account[key]
    if key == "paused" and value and "paused_until" in account.keys():
        paused_until = account["paused_until"] or ""
        if paused_until:
            try:
                expires = datetime.fromisoformat(paused_until.replace("Z", "+00:00"))
                if expires.tzinfo is None:
                    expires = expires.replace(tzinfo=datetime.now().astimezone().tzinfo)
                now = datetime.now(timezone.utc).astimezone(expires.tzinfo)
                if expires <= now:
                    return 0
            except (TypeError, ValueError):
                pass
    return value


def local_day() -> str:
    """本地日历日，作为额度归零边界（每天 30 秒按本地自然日计算）。"""
    return datetime.now().astimezone().strftime("%Y-%m-%d")


def quota_exhausted_setting_key(account_id: str, day: str | None = None) -> str:
    return f"account_quota_exhausted:{account_id}:{day or local_day()}"


def manually_exhausted(c: sqlite3.Connection, account_id: str, day: str | None = None) -> bool:
    if not c.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='local_settings'"
    ).fetchone():
        return False
    row = c.execute(
        "SELECT value FROM local_settings WHERE key=?",
        (quota_exhausted_setting_key(account_id, day),),
    ).fetchone()
    return bool(row) and str(row["value"]).strip().lower() in ("1", "true", "yes", "on")


def account_daily_limit(c: sqlite3.Connection, account_id: str) -> int:
    """Return the configured daily quota for one account."""
    try:
        row = c.execute(
            "SELECT daily_quota_seconds FROM accounts WHERE id=?", (account_id,)
        ).fetchone()
    except sqlite3.OperationalError:
        row = None
    if row is None or row["daily_quota_seconds"] is None:
        return DAILY_VIDEO_SECONDS
    try:
        return max(0, int(row["daily_quota_seconds"]))
    except (TypeError, ValueError):
        return DAILY_VIDEO_SECONDS


def quota_summary(c: sqlite3.Connection, account_id: str, day: str | None = None) -> dict:
    """读取某账号某天的额度记录：已消耗 / 排队占用 / 剩余 / 上限。"""
    day = day or local_day()
    row = c.execute(
        "SELECT reserved_seconds, consumed_seconds "
        "FROM account_quota WHERE account_id=? AND day=?",
        (account_id, day),
    ).fetchone() if c.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='account_quota'"
    ).fetchone() else None
    reserved = row["reserved_seconds"] if row else 0
    consumed = row["consumed_seconds"] if row else 0
    exhausted = manually_exhausted(c, account_id, day)
    daily_limit = account_daily_limit(c, account_id)
    unknown = 0
    if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='video_web_jobs'").fetchone():
        unknown_row = c.execute(
            """SELECT COALESCE(SUM(w.duration), 0) AS seconds
               FROM video_web_jobs w JOIN jobs j ON j.id=w.job_id
               WHERE j.account_id=? AND w.quota_day=? AND w.quota_state='unknown'""",
            (account_id, day)).fetchone()
        unknown = int(unknown_row["seconds"] or 0) if unknown_row else 0
    return {"account_id": account_id, "day": day,
            "daily_limit_seconds": daily_limit,
            "consumed_seconds": consumed,
            "reserved_seconds": reserved,
            "unknown_seconds": unknown,
            "queued_reserved_seconds": max(0, reserved - unknown),
            "manually_exhausted": exhausted,
            "remaining_seconds": 0 if exhausted else max(0, daily_limit - consumed - reserved)}


def reserve_quota(c: sqlite3.Connection, account_id: str, seconds: int, day: str | None = None) -> None:
    """任务创建时占用额度，避免同一账号被排队任务超额分配。"""
    if not account_id or seconds <= 0:
        return
    day = day or local_day()
    c.execute("""INSERT INTO account_quota(account_id, day, reserved_seconds, consumed_seconds)
                 VALUES(?,?,?,0)
                 ON CONFLICT(account_id, day) DO UPDATE SET reserved_seconds = reserved_seconds + excluded.reserved_seconds""",
              (account_id, day, seconds))


def quota_held_today(w) -> bool:
    """该任务今天是否已占用额度。

    新任务创建时 quota_state='reserved'；早期版本的任务 state 为空但 quota_day
    已写入且已调用 reserve_quota，同样视为已占用，避免重复占用。
    """
    state = (w["quota_state"] or "") if w else ""
    return (w["quota_day"] or "") == local_day() and state in ("", "reserved", "unknown", "consumed")


def settle_quota(c: sqlite3.Connection, jobid: str, new_status: str,
                 prior_status: str = "", error_code: str = "") -> None:
    """结算任务额度：只有视频成功下载并写入 video_path 才转为已消费。

    needs_review / stopped 都只释放预占，不因网页可能已经提交而扣费；用户是否手动
    归档不参与额度结算。人工复查下载成功后状态进入 downloaded，届时才扣费。
    """
    if new_status not in TERMINAL:
        return
    w = c.execute("SELECT duration, quota_day, quota_state FROM video_web_jobs WHERE job_id=?", (jobid,)).fetchone()
    if not w:
        return
    dur = w["duration"] or 0
    j = c.execute("SELECT account_id, video_path FROM jobs WHERE id=?", (jobid,)).fetchone()
    account_id = j["account_id"] if j else None
    if not account_id or dur <= 0:
        return
    day = w["quota_day"] or local_day()
    c.execute("INSERT OR IGNORE INTO account_quota(account_id, day, reserved_seconds, consumed_seconds) VALUES(?,?,0,0)",
              (account_id, day))
    state = w["quota_state"] or ""
    if new_status == "downloaded":
        # 单纯把状态改为 downloaded 不能扣费，必须已有成功写入的本地视频路径。
        if not (j["video_path"] or "").strip():
            return
        if state != "consumed":
            if state == "released":
                c.execute("UPDATE account_quota SET consumed_seconds = consumed_seconds + ? WHERE account_id=? AND day=?",
                          (dur, account_id, day))
            else:
                c.execute("""UPDATE account_quota
                             SET reserved_seconds = MAX(0, reserved_seconds - ?),
                                 consumed_seconds = consumed_seconds + ?
                             WHERE account_id=? AND day=?""", (dur, dur, account_id, day))
            c.execute("UPDATE video_web_jobs SET quota_state='consumed' WHERE job_id=?", (jobid,))
    elif new_status in ("needs_review", "stopped") and state in ("", "reserved", "unknown"):
        c.execute("UPDATE account_quota SET reserved_seconds = MAX(0, reserved_seconds - ?) WHERE account_id=? AND day=?",
                  (dur, account_id, day))
        c.execute("UPDATE video_web_jobs SET quota_state='released' WHERE job_id=?", (jobid,))


def local_day_from_iso(s: str) -> str:
    """把任务的 created_at（带时区 ISO）转成本地日历日，用于历史额度回填。"""
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone().strftime("%Y-%m-%d")
    except Exception:
        return local_day()


def backfill_existing_quota(c: sqlite3.Connection) -> None:
    """一次性回填历史任务：downloaded 视为当天已消耗；旧 queued/进行中任务不回溯占用。幂等。"""
    rows = c.execute("""SELECT j.account_id, j.created_at, w.job_id, w.duration, w.quota_state
                        FROM jobs j JOIN video_web_jobs w ON j.id = w.job_id
                        WHERE j.status = 'downloaded' AND w.quota_state = ''
                          AND j.video_path IS NOT NULL AND j.video_path != ''""").fetchall()
    for r in rows:
        if not r["account_id"] or (r["duration"] or 0) <= 0:
            continue
        day = local_day_from_iso(r["created_at"])
        c.execute("INSERT OR IGNORE INTO account_quota(account_id, day, reserved_seconds, consumed_seconds) VALUES(?,?,0,0)",
                  (r["account_id"], day))
        c.execute("UPDATE account_quota SET consumed_seconds = consumed_seconds + ? WHERE account_id=? AND day=?",
                  (r["duration"], r["account_id"], day))
        c.execute("UPDATE video_web_jobs SET quota_day=?, quota_state='consumed' WHERE job_id=?",
                  (day, r["job_id"]))


def recover_interrupted_jobs(db, base_dir=None):
    """Recover persisted work without ever resubmitting an uncertain generation."""
    from .schema import ensure_schema

    ensure_schema(db)
    base = Path(base_dir or os.getcwd())
    stamp = ts()
    with db() as c:
        # Keep the original session and diagnostic details when migrating older failures.
        legacy_failures = c.execute(
            "SELECT j.id,w.error_code FROM jobs j LEFT JOIN video_web_jobs w ON w.job_id=j.id "
            "WHERE j.status='failed'"
        ).fetchall()
        for row in legacy_failures:
            status = "stopped" if row["error_code"] in (USER_CANCELED, MANUAL_FAILED) else "needs_review"
            c.execute("UPDATE jobs SET status=? WHERE id=?", (status, row["id"]))
            c.execute("UPDATE video_web_jobs SET phase=? WHERE job_id=?", (status, row["id"]))

        unfinished = c.execute(
            "SELECT j.id,j.status,j.video_path,w.submit_mode,w.result_push_url,"
            "w.result_push_token,w.result_pushed_at,w.delivery_state "
            "FROM jobs j JOIN video_web_jobs w ON j.id=w.job_id "
            "WHERE j.status IN (" + ",".join("?" * len(ACTIVE)) + ")",
            ACTIVE,
        ).fetchall()
        for row in unfinished:
            raw_path = row["video_path"] or ""
            archived = Path(raw_path)
            if not archived.is_absolute():
                archived = base / archived
            has_archive = bool(raw_path) and archived.is_file() and archived.stat().st_size > 0
            if has_archive:
                c.execute(
                    "UPDATE jobs SET status='downloaded',error_message='',updated_at=? "
                    "WHERE id=?",
                    (stamp, row["id"]),
                )
                c.execute(
                    "UPDATE video_web_jobs SET error_code='',error_class='',"
                    "phase='downloaded',phase_started_at=?,last_heartbeat_at=?,"
                    "next_retry_at='' WHERE job_id=?",
                    (stamp, stamp, row["id"]),
                )
                if (row["submit_mode"] == "auto" and row["result_push_url"]
                        and not row["result_pushed_at"]
                        and row["delivery_state"] in ("", "not_requested")):
                    c.execute(
                        "UPDATE video_web_jobs SET delivery_state='pending',"
                        "delivery_next_retry_at='' WHERE job_id=?",
                        (row["id"],),
                    )
                c.execute(
                    "INSERT INTO video_web_events(job_id,status,message,timestamp) "
                    "VALUES(?,?,?,?)",
                    (row["id"], "downloaded",
                     "重启恢复：归档文件有效，已恢复为已下载", stamp),
                )
                settle_quota(c, row["id"], "downloaded", prior_status=row["status"])
                continue

            c.execute(
                "UPDATE jobs SET status='needs_review',"
                "error_message='服务重启中断：需核对网页，禁止自动重复提交',"
                "updated_at=? WHERE id=?",
                (stamp, row["id"]),
            )
            c.execute(
                "UPDATE video_web_jobs SET error_code='INTERRUPTED_REVIEW_REQUIRED',"
                "error_class='interrupted',phase='needs_review',phase_started_at=?,"
                "last_heartbeat_at=?,next_retry_at='' WHERE job_id=?",
                (stamp, stamp, row["id"]),
            )
            c.execute(
                "INSERT INTO video_web_events(job_id,status,message,timestamp) "
                "VALUES(?,?,?,?)",
                (row["id"], "needs_review",
                     "重启恢复：未找到有效归档，停止自动提交，等待人工复查", stamp),
            )
            settle_quota(c, row["id"], "needs_review", prior_status=row["status"],
                         error_code="INTERRUPTED_REVIEW_REQUIRED")

        waiting = c.execute(
            "SELECT id FROM jobs WHERE status=? "
            "AND id IN (SELECT job_id FROM video_web_jobs)",
            (MANUAL_WAIT,),
        ).fetchall()
        for row in waiting:
            c.execute(
                "UPDATE jobs SET status='needs_review',"
                "error_message='服务重启：任务停在人工发送阶段，请在豆包网页核对是否已发送',"
                "updated_at=? WHERE id=?",
                (stamp, row["id"]),
            )
            c.execute(
                "UPDATE video_web_jobs SET error_code='MANUAL_SEND_INTERRUPTED',"
                "error_class='interrupted',phase='needs_review',phase_started_at=?,"
                "last_heartbeat_at=? WHERE job_id=?",
                (stamp, stamp, row["id"]),
            )
            c.execute(
                "INSERT INTO video_web_events(job_id,status,message,timestamp) "
                "VALUES(?,?,?,?)",
                (row["id"], "needs_review",
                     "重启恢复：人工发送阶段中断，等待人工核对", stamp),
            )
            settle_quota(c, row["id"], "needs_review", prior_status=MANUAL_WAIT,
                         error_code="MANUAL_SEND_INTERRUPTED")

        # A valid archived video plus a push-only failure is not a generation failure.
        push_only = c.execute(
            "SELECT j.id,j.video_path,w.result_push_error,w.delivery_error "
            "FROM jobs j JOIN video_web_jobs w ON j.id=w.job_id "
            "WHERE j.status='needs_review' AND w.error_code='RESULT_PUSH_FAILED' "
            "AND j.video_path IS NOT NULL AND j.video_path!=''"
        ).fetchall()
        for row in push_only:
            archived = Path(row["video_path"])
            if not archived.is_absolute():
                archived = base / archived
            if not archived.is_file() or archived.stat().st_size <= 0:
                continue
            c.execute(
                "UPDATE jobs SET status='downloaded',error_message='',updated_at=? "
                "WHERE id=?",
                (stamp, row["id"]),
            )
            c.execute(
                "UPDATE video_web_jobs SET error_code='',error_class='',"
                "phase='downloaded',phase_started_at=?,last_heartbeat_at=?,"
                "delivery_state='failed',delivery_error=? WHERE job_id=?",
                (stamp, stamp, row["delivery_error"] or row["result_push_error"],
                 row["id"]),
            )
            c.execute(
                "INSERT INTO video_web_events(job_id,status,message,timestamp) "
                "VALUES(?,?,?,?)",
                (row["id"], "downloaded",
                     "启动修复：视频已归档，仅服务器推送失败，保留为已下载", stamp),
            )
            settle_quota(c, row["id"], "downloaded", prior_status="needs_review")

        stranded = c.execute(
            "SELECT id FROM jobs WHERE status='ready' "
            "AND id IN (SELECT job_id FROM video_web_jobs)"
        ).fetchall()
        for row in stranded:
            c.execute(
                "UPDATE jobs SET status='needs_review',updated_at=? WHERE id=?",
                (stamp, row["id"]),
            )
            c.execute(
                "UPDATE video_web_jobs SET phase='needs_review',"
                "phase_started_at=?,last_heartbeat_at=? WHERE job_id=?",
                (stamp, stamp, row["id"]),
            )
            c.execute(
                "INSERT INTO video_web_events(job_id,status,message,timestamp) "
                "VALUES(?,?,?,?)",
                (row["id"], "needs_review",
                     "启动修复：网页任务曾被人工准备覆盖状态，已恢复为需人工复查", stamp),
            )
            settle_quota(c, row["id"], "needs_review", prior_status="ready")

        # 兼容升级前遗留的 unknown/reserved：失败或待复查且没有成功下载的任务
        # 在新规则下都不扣费，服务启动时幂等释放旧预占。
        legacy_unfinished = c.execute(
            "SELECT j.id,j.status,w.error_code FROM jobs j "
            "JOIN video_web_jobs w ON w.job_id=j.id "
            "WHERE j.status IN ('needs_review','stopped') "
            "AND COALESCE(w.quota_state,'') IN ('','reserved','unknown')"
        ).fetchall()
        for row in legacy_unfinished:
            settle_quota(
                c,
                row["id"],
                row["status"],
                prior_status=row["status"],
                error_code=row["error_code"] or "",
            )
        backfill_existing_quota(c)
