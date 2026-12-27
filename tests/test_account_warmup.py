import asyncio

import app as application
import pytest


def test_warm_up_account_sends_one_prompt_and_closes_context_after_reply(tmp_path, monkeypatch):
    monkeypatch.setattr(application, "BASE_DIR", tmp_path)
    monkeypatch.setattr(application, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(application, "DB_PATH", tmp_path / "accounts.sqlite3")
    monkeypatch.setattr(application, "open_contexts", {})
    monkeypatch.setattr(application, "context_locks", {})
    monkeypatch.setattr(application.app.state, "video_pending", {})
    application.init_db()
    with application.db() as conn:
        conn.execute(
            "INSERT INTO accounts(id,name,profile_dir,created_at) VALUES(?,?,?,?)",
            ("acc_warm", "养号测试", "data/profiles/acc_warm", application.now_iso()),
        )

    sent = []

    class FakeLocator:
        def __init__(self, count=0):
            self._count = count

        async def count(self):
            return self._count

    class FakePage:
        def __init__(self):
            self.closed = False

        async def goto(self, *_args, **_kwargs):
            return None

        async def evaluate(self, _script):
            return False

        def locator(self, selector):
            return FakeLocator(1 if "chat_header_avatar_button" in selector else 0)

        async def wait_for_timeout(self, _milliseconds):
            return None

        async def close(self):
            self.closed = True

    class FakeContext:
        def __init__(self):
            self.page = FakePage()
            self.closed = False

        async def new_page(self):
            return self.page

        async def close(self):
            self.closed = True

    context = FakeContext()

    async def open_browser(account_id, *, focus_existing=True):
        assert account_id == "acc_warm"
        assert focus_existing is False
        application.open_contexts[account_id] = context
        return context

    async def send_text(_page, prompt):
        sent.append(prompt)

    monkeypatch.setattr(application, "open_account_browser", open_browser)
    monkeypatch.setattr(application, "_send_warmup_prompt", send_text)
    async def wait_for_reply(_page, _baseline_count):
        return None

    monkeypatch.setattr(application, "_wait_for_warmup_reply", wait_for_reply)
    asyncio.run(
        application.update_account_warmup_settings(
            application.AccountWarmupSettings(text="自定义养号对话\n第二条对话")
        )
    )
    monkeypatch.setattr(application.random, "choice", lambda prompts: prompts[0])

    result = asyncio.run(application.warm_up_account("acc_warm"))

    assert result["ok"] is True
    assert sent == ["自定义养号对话"]
    assert application.account_row(application.get_account("acc_warm"))["login_status"] == "logged_in"
    assert not context.page.closed
    assert context.closed
    assert "acc_warm" not in application.open_contexts


def test_send_warmup_prompt_waits_before_clicking_send():
    events = []

    class Locator:
        async def count(self):
            return 1

        def nth(self, _index):
            return self

        async def is_visible(self):
            return True

        async def is_editable(self):
            return True

        async def get_attribute(self, _name):
            return None

        async def fill(self, _prompt, **_kwargs):
            events.append("fill")

        async def is_enabled(self):
            return True

        async def click(self, **_kwargs):
            events.append("click")

    class Page:
        def locator(self, _selector):
            return Locator()

        async def wait_for_timeout(self, milliseconds):
            events.append(milliseconds)

    asyncio.run(application._send_warmup_prompt(Page(), "test prompt"))

    assert events == ["fill", 5000, "click"]


def test_warm_up_marks_account_logged_out(tmp_path, monkeypatch):
    monkeypatch.setattr(application, "BASE_DIR", tmp_path)
    monkeypatch.setattr(application, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(application, "DB_PATH", tmp_path / "accounts.sqlite3")
    monkeypatch.setattr(application, "open_contexts", {})
    monkeypatch.setattr(application, "context_locks", {})
    monkeypatch.setattr(application.app.state, "video_pending", {}, raising=False)
    application.init_db()
    with application.db() as conn:
        conn.execute(
            "INSERT INTO accounts(id,name,profile_dir,created_at) VALUES(?,?,?,?)",
            ("acc_logged_out", "未登录测试", "data/profiles/acc_logged_out", application.now_iso()),
        )

    class LoginLocator:
        async def count(self):
            return 1

    class Page:
        async def goto(self, *_args, **_kwargs):
            return None

        async def evaluate(self, _script):
            return False

        async def wait_for_timeout(self, _milliseconds):
            return None

        def locator(self, _selector):
            return LoginLocator()

    class Context:
        async def new_page(self):
            return Page()

    async def open_browser(account_id, *, focus_existing=True):
        assert account_id == "acc_logged_out"
        assert focus_existing is False
        return Context()

    monkeypatch.setattr(application, "open_account_browser", open_browser)

    with pytest.raises(application.HTTPException, match="请先在该账号的豆包窗口登录"):
        asyncio.run(application.warm_up_account("acc_logged_out"))

    assert application.account_row(application.get_account("acc_logged_out"))["login_status"] == "logged_out"


def test_login_state_without_positive_evidence_is_unknown():
    class Locator:
        async def count(self):
            return 0

    class Page:
        def locator(self, _selector):
            return Locator()

        async def evaluate(self, _script):
            return False

        async def wait_for_timeout(self, _milliseconds):
            return None

    async def run():
        return await application.detect_login_state(Page(), timeout_ms=1)

    assert asyncio.run(run()) == "unknown"
