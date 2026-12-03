import asyncio
import json

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from playwright.async_api import async_playwright

import app as application
from test_v3 import launch_chromium


def test_read_login_methods_in_selected_profile(tmp_path, monkeypatch):
    monkeypatch.setattr(application, "BASE_DIR", tmp_path)
    monkeypatch.setattr(application, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(application, "DB_PATH", tmp_path / "accounts.sqlite3")
    monkeypatch.setattr(application, "open_contexts", {})
    application.init_db()
    client = TestClient(application.app)
    account = client.post("/api/accounts", json={}).json()
    other = client.post("/api/accounts", json={"login_methods": ["抖音"]}).json()
    assert account["login_bindings"] is None
    assert account["doubao_id"] is None
    assert other["login_bindings"] is None
    # A previous version stored the methods without their displayed values.
    with application.db() as conn:
        conn.execute("UPDATE accounts SET login_methods=? WHERE id=?", (json.dumps(["抖音"]), other["id"]))
    url = f"/api/accounts/{account['id']}"
    expected = [
        {"method": "手机号", "value": "139****1234"},
        {"method": "抖音", "value": "示例昵称"},
        {"method": "Apple ID", "value": "a***@example.com"},
    ]

    async def run():
        async with async_playwright() as pw:
            browser = await launch_chromium(pw)
            state = "complete"
            original = None

            async def open_profile(account_id, *, focus_existing):
                nonlocal original
                assert account_id == account["id"]
                assert not focus_existing
                if account_id in application.open_contexts:
                    return application.open_contexts[account_id]
                context = await browser.new_context()
                original = await context.new_page()
                await context.route("**/*", serve)
                application.open_contexts[account_id] = context
                return context

            async def serve(route):
                if "/flow-account/" in route.request.url:
                    rows = [(item["method"], item["value"]) for item in expected]
                    if state == "missing":
                        rows.pop()
                    elif state == "loading":
                        rows[0] = ("手机号", "加载中…")
                    elif state == "partial_binding":
                        rows[1:] = [("抖音", "去绑定"), ("Apple ID", "已绑定")]
                    body = '<div data-testid="setup_account_app">' + "".join(
                        f'<div class="justify-between"><span>{label}</span><div><span>'
                        f'{value if state != "none" else "去绑定"}</span></div></div>'
                        for label, value in rows
                    ) + "</div>"
                    if state == "complete":
                        body = body.replace("示例昵称", "加载中…") + """<script>
                            setTimeout(() => {
                                document.querySelectorAll('.justify-between')[1]
                                    .querySelector(':scope > div > span').textContent = '示例昵称';
                            }, 250);
                        </script>"""
                    if state == "late_apple":
                        body += """<script>
                            const row = document.querySelector('.justify-between:last-child');
                            row.hidden = true;
                            setTimeout(() => { row.hidden = false; }, 250);
                        </script>"""
                elif state == "visitor":
                    body = '<button data-testid="to_login_button">登录</button>'
                else:
                    body = """<button data-testid="chat_header_avatar_button"
                        onclick="this.nextElementSibling.hidden=false">头像</button>
                        <button hidden data-testid="chat_header_setting_button"
                        onclick="this.nextElementSibling.hidden=false;document.querySelector('aside').hidden=false">设置</button>
                        <button hidden data-testid="settings-category-account"
                        onclick="document.querySelector('iframe').src='/flow-account/setting-flow-web'">账号管理</button>
                        <aside hidden data-testid="settings-category-user-profile">
                          <span>账号昵称</span><small>豆包号：user_Example01</small>
                        </aside><iframe></iframe>"""
                    if state == "loading":
                        body = body.replace("user_Example01", "user_Other")
                    if state == "no_id":
                        body = body.replace("豆包号：user_Example01", "团队账号")
                    if state == "none":
                        body = body.replace('hidden data-testid="chat_header_setting_button"',
                                            'data-testid="sidebar_footer_setting_entry"')
                await route.fulfill(content_type="text/html; charset=utf-8", body=body)

            monkeypatch.setattr(application, "open_account_browser", open_profile)
            try:
                result = await application.read_account_login_methods(account["id"])
                assert result["login_bindings"] == expected
                assert result["doubao_id"] == "user_Example01"
                assert result["doubao_id_read"] is True
                assert result["browser_open"] is False and original.is_closed()
                assert result["login_methods"] == [item["method"] for item in expected]
                for state in ("visitor", "loading"):
                    with pytest.raises(HTTPException) as caught:
                        await application.read_account_login_methods(account["id"])
                    assert caught.value.status_code == 409
                    assert json.loads(application.get_account(account["id"])["login_methods"]) == expected
                    assert application.get_account(account["id"])["doubao_id"] == "user_Example01"
                    assert application.open_contexts[account["id"]].pages == [original]
                state = "no_id"
                result = await application.read_account_login_methods(account["id"])
                assert result["doubao_id_read"] is False
                assert result["browser_open"] is True and not original.is_closed()
                assert result["doubao_id"] == "user_Example01"
                assert result["login_bindings"] == expected
                saved = client.patch(url, json={"login_methods": [], "login_bindings": []}).json()
                assert saved["login_bindings"] == expected
                state = "missing"
                assert (await application.read_account_login_methods(account["id"]))["login_bindings"] == expected[:2]
                state = "late_apple"
                assert (await application.read_account_login_methods(account["id"]))["login_bindings"] == expected
                state = "partial_binding"
                assert (await application.read_account_login_methods(account["id"]))["login_bindings"] == [
                    expected[0], {"method": "Apple ID", "value": "已绑定"},
                ]
                state = "none"
                assert (await application.read_account_login_methods(account["id"]))["login_bindings"] == []
                assert original.is_closed()
                with application.db() as conn:
                    conn.execute(
                        "INSERT INTO jobs(id,prompt,account_id,status,created_at,updated_at) "
                        "VALUES('manual','测试',?,'awaiting_manual_send','','')", (account["id"],)
                    )
                result = await application.read_account_login_methods(account["id"])
                assert result["doubao_id_read"] is True and result["browser_open"] is True
                assert application.open_contexts[account["id"]].pages == [original]
                legacy = application.account_row(application.get_account(other["id"]))
                assert legacy["login_bindings"] == [{"method": "抖音", "value": None}]
            finally:
                await browser.close()
    asyncio.run(run())
