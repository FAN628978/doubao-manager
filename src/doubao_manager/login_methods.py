"""Read the three binding rows from Doubao's account settings."""
from __future__ import annotations

import asyncio

from playwright.async_api import Error as BrowserError, Page


LOGIN_METHODS = ("手机号", "抖音", "Apple ID")


class LoginRequired(Exception):
    pass


# Doubao renders the binding label and its displayed account value in separate spans.
READ_ROWS = r"""labels => {
    const root = document.querySelector('[data-testid="setup_account_app"]');
    if (!root) return null;
    const visible = el => el.getClientRects().length > 0;
    const spans = [...root.querySelectorAll('span')].filter(visible);
    const rows = [];
    for (const method of labels) {
        const labelsFound = spans.filter(el => el.textContent.trim() === method &&
            el.parentElement.matches('.justify-between'));
        if (!labelsFound.length) continue;
        if (labelsFound.length !== 1) return null;
        const label = labelsFound[0];
        const values = [...(label.nextElementSibling?.querySelectorAll('span') || [])].filter(visible);
        const value = values.length === 1 ? values[0].textContent.trim() : '';
        if (!value || label.closest('[aria-busy="true"]') ||
            /^(?:[-—.…]+|加载中[.。…]*|加载失败|请重试)$/.test(value)) return null;
        const unbound = ['去绑定', '未绑定', '尚未绑定', '绑定'].includes(value);
        rows.push({method, value: unbound ? null : value});
    }
    return rows.length ? rows : null;
}"""


async def read_login_methods(page: Page) -> list[dict[str, str]]:
    page.set_default_timeout(12000)
    settings = page.locator('[data-testid="sidebar_footer_setting_entry"]:visible, '
                            '[data-testid="chat_header_setting_button"]:visible')
    avatar = page.locator('button[data-testid="chat_header_avatar_button"]:visible, '
                          'button:visible:has([data-testid="chat_header_avatar_button"]), '
                          '[aria-haspopup="menu"]:visible:has([data-testid="chat_header_avatar_button"])').first
    login = page.locator('[data-testid="to_login_button"]:visible')
    if await page.evaluate("() => window._ROUTER_DATA?.loaderData?.chat_layout?.chat_layout"
                           "?.accountInfo?.data?.is_visitor_account === true"):
        raise LoginRequired
    await settings.or_(avatar).or_(login).first.wait_for()
    if await login.count():
        raise LoginRequired
    if not await settings.count():
        await avatar.click()
    await settings.first.click()
    await page.get_by_test_id("settings-category-account").click()
    iframe = await page.locator('iframe[src*="/flow-account/setting-"]:visible').element_handle()
    account_frame = await iframe.content_frame() if iframe else None
    if account_frame is None:
        raise BrowserError("账号管理页面已关闭")
    # Some accounts only offer a subset of the providers. Give asynchronously
    # rendered rows time to settle before accepting a shorter list.
    async def read_settled_rows():
        previous = None
        while True:
            rows = await account_frame.evaluate(READ_ROWS, list(LOGIN_METHODS))
            if rows and (len(rows) == len(LOGIN_METHODS) or rows == previous):
                return [row for row in rows if row["value"] is not None]
            previous = rows
            await asyncio.sleep(0.8)

    try:
        return await asyncio.wait_for(read_settled_rows(), timeout=12)
    except asyncio.TimeoutError as exc:
        raise BrowserError("账号管理页未显示可确认的绑定信息") from exc
