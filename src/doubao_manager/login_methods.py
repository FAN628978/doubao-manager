"""Read the public Doubao ID and login bindings shown in account settings."""
from __future__ import annotations

import asyncio
import re

from playwright.async_api import Error as BrowserError, Page, TimeoutError as BrowserTimeout


LOGIN_METHODS = ("手机号", "抖音", "Apple ID")
LOGIN_BUTTON_SELECTOR = '[data-testid="to_login_button"]:visible'
SIGNED_IN_SELECTOR = (
    'button[data-testid="chat_header_avatar_button"]:visible, '
    'button:visible:has([data-testid="chat_header_avatar_button"]), '
    '[aria-haspopup="menu"]:visible:has([data-testid="chat_header_avatar_button"]), '
    '[data-testid="sidebar_footer_setting_entry"]:visible, '
    '[data-testid="chat_header_setting_button"]:visible'
)
VISITOR_ACCOUNT_SCRIPT = (
    "() => window._ROUTER_DATA?.loaderData?.chat_layout?.chat_layout"
    "?.accountInfo?.data?.is_visitor_account === true"
)


class LoginRequired(Exception):
    pass


async def detect_login_state(page: Page, *, timeout_ms: int = 12000) -> str:
    """Return logged_in, logged_out, or unknown from explicit page evidence."""
    login = page.locator(LOGIN_BUTTON_SELECTOR)
    signed_in = page.locator(SIGNED_IN_SELECTOR)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(1, timeout_ms) / 1000
    while True:
        if await page.evaluate(VISITOR_ACCOUNT_SCRIPT):
            return "logged_out"
        if await login.count():
            return "logged_out"
        if await signed_in.count():
            return "logged_in"
        if loop.time() >= deadline:
            return "unknown"
        await page.wait_for_timeout(250)


async def configure_creation_output(page: Page) -> None:
    def visible_setting(test_id: str):
        # Doubao keeps previous settings panels mounted, including duplicate IDs.
        return page.locator(f'[data-testid="{test_id}"]:visible')

    async def open_output_settings():
        await visible_setting("settings-category-general").click()
        await visible_setting("setup_creation_output").click()

    await open_output_settings()
    await visible_setting("setup_watermark_control").click()
    media = visible_setting("watermark-image-video-setting")
    await media.get_by_text(re.compile(r"^(有水印|无水印)$")).wait_for()
    if await media.get_by_text("有水印", exact=True).is_visible():
        await media.click()
        popover = visible_setting("watermark-image-video-popover")
        await popover.locator('button[aria-checked="false"]:enabled').click()
        # The row updates optimistically. Wait for the save to finish as well.
        await popover.locator('button[aria-checked="true"]:enabled').wait_for()
        await media.get_by_text("无水印", exact=True).wait_for()
        await media.click()

    await open_output_settings()
    compliance = visible_setting("setup_material_compliance")
    await compliance.get_by_text(re.compile(r"^(去确认|已确认)$")).wait_for()
    if await compliance.get_by_text("去确认", exact=True).is_visible():
        await compliance.click()
        row = visible_setting("material-compliance-confirm-switch")
        await row.locator('button[aria-checked="false"]:enabled').click()
        await row.locator('button[aria-checked="true"]:enabled').wait_for()
        await open_output_settings()
        await compliance.get_by_text("已确认", exact=True).wait_for()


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


async def read_account_details(page: Page) -> tuple[str | None, list[dict[str, str]]]:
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
    account_tab = page.get_by_test_id("settings-category-account")
    await account_tab.wait_for()
    profile = page.get_by_test_id("settings-category-user-profile")
    id_label = re.compile(r"^\s*豆包号\s*[：:]\s*(\S+)\s*$")
    doubao_id = None
    try:
        field = profile.locator("small:visible").filter(has_text=id_label)
        match = id_label.fullmatch(await field.inner_text(timeout=3000))
        if match:
            doubao_id = match[1]
    except BrowserTimeout:
        # Some profiles have no public ID in settings. Still refresh their bindings.
        pass
    await account_tab.click()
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
        return doubao_id, await asyncio.wait_for(read_settled_rows(), timeout=12)
    except asyncio.TimeoutError as exc:
        raise BrowserError("账号管理页未显示可确认的绑定信息") from exc
