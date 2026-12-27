"""Offline regression for the real Doubao conversation flow (observed 2026-10-28).

Two behaviours the adapter used to get wrong and must never regress:
  1. Doubao echoes the parsed parameters and waits for a confirmation before it spends
     quota - one confirmation answer, never a blind resend.
  2. The finished result is a cover-image card with no <video> in the DOM; the playable
     URL only exists after the card is opened.
Real Chromium on a local synthetic page; the video download is mocked. Never Doubao.
"""
import asyncio
import io
import os
import sys
from pathlib import Path

import pytest
from PIL import Image
from playwright.async_api import async_playwright, Page, APIRequestContext

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import web_api
from web_api import CONFIRM_ANSWER, ReviewNeeded, VideoRequest, perform, persisted_url
from doubao_manager.web import automation
from doubao_manager.web.utils import (
    CONFIRMATION_RESULT_POLL_DELAYS,
    confirmation_result_poll_interval,
)

VIDEO_URL = "https://v26-vdl.doubao.com/abc123/video/tos/cn/mock.mp4?mime_type=video_mp4&lr=video_gen_watermark_dyn"
CLEAN_URL = "https://v26-vdl.doubao.com/abc123/video/tos/cn/mock.mp4?mime_type=video_mp4&lr=unwatermarked"

HTML = r'''<!doctype html><html lang="zh"><head><meta charset="utf-8"/></head><body>
<script>window.__MODE='__MODE__';window.__sends=[];</script>
<select data-testid="video-mode" aria-label="生成模式"><option value="text2video">文生视频</option><option value="image2video">首帧图生视频</option></select>
<select data-testid="video-ratio" aria-label="画幅比例"><option>16:9</option><option>9:16</option></select>
<select data-testid="video-duration" aria-label="时长"><option value="4">4秒</option><option value="10">10秒</option></select>
<div data-testid="chat_input"><textarea id="prompt"></textarea><button type="submit">发送</button></div>
<div id="thread"><div data-testid="receive_message">你好，我是豆包。</div></div>
<!-- Real Doubao marks the sent-message ROW with data-testid="send_message"; it is not a
     control. Kept here so any code that treats it as the send button fails this test. -->
<div data-testid="send_message" style="position:fixed;left:700px;bottom:160px">已发送的消息</div>
<script>
const thread=document.getElementById('thread');
const editor=document.getElementById('prompt'), send=document.querySelector('[data-testid="chat_input"] button');
function say(html){const m=document.createElement('div');m.setAttribute('data-testid','receive_message');
  m.innerHTML=html;thread.appendChild(m);return m;}
let asked=false, confirmMsg=null;
window.stepTimes = [];
editor.addEventListener('input', () => { if (!window.stepTimes.length) window.stepTimes.push(performance.now()); });
send.addEventListener('click', () => window.stepTimes.push(performance.now()));
function openDetail(){
  if(document.getElementById('detail-panel')) return;
  const aside=document.createElement('aside');
  aside.id='detail-panel';
  aside.setAttribute('data-testid','samantha_layout_right_side');
  aside.innerHTML='<div data-testid="canvas_panel_container">'
    + '<video src="''' + CLEAN_URL + r'''"></video>'
    + '<div data-testid="control_bar_action_list">'
    + '<button data-testid="edit_image_download_button">保存</button></div></div>';
  document.body.appendChild(aside);
  aside.querySelector('button').onclick=()=>{
    const bytes=new Uint8Array(4096);
    new DataView(bytes.buffer).setUint32(0,32);
    bytes.set([0x66,0x74,0x79,0x70,0x69,0x73,0x6f,0x6d],4);
    const a=document.createElement('a');
    a.href=URL.createObjectURL(new Blob([bytes],{type:'video/mp4'}));
    a.download='clean.mp4';
    document.body.appendChild(a);a.click();a.remove();
  };
}
function showCard(withPlayer){
  const m=say('你的视频生成好了。<div class="block-video-x"><img class="cover-x" src="https://p3.byteimg.com/cover.png"></div>');
  const card=m.querySelector('.block-video-x');
  if(window.__MODE==='detail_panel') card.onclick=openDetail;
  else if(withPlayer) card.onclick=()=>card.innerHTML='<video src="''' + VIDEO_URL + r'''"></video>';
}
send.addEventListener('click',()=>{
  const text=editor.value; window.__sends.push(text);
  const mode=window.__MODE;
  // Real Doubao may leave the contenteditable text in place until the send is acked.
  if(mode==='slowclear'&&asked) setTimeout(()=>{editor.value='';},900);
  else editor.value='';
  if(mode!=='needconfirm'&&mode!=='card_no_player'&&mode!=='slowclear'&&mode!=='mutateconfirm'&&mode!=='detail_panel') return;
  if(mode==='detail_panel'){setTimeout(()=>showCard(true),200);return;}
  if(!asked){asked=true;
    confirmMsg=say('视频生成参数确认<br>模型： Seedance 2.0 Mini<br>时长： 4 秒<br>确认后我再开始生成视频。');return;}
  if(mode==='mutateconfirm'){
    // The confirmation message is updated in place (timestamp/action bar) while it
    // still contains the old "确认后..." text; a text comparison would answer twice.
    let n=0;
    const timer=setInterval(()=>{
      confirmMsg.innerText='视频生成参数确认\n模型： Seedance 2.0 Mini\n时长： 4 秒\n确认后我再开始生成视频。\n今天 10:5'+(n++);
    },150);
    setTimeout(()=>{clearInterval(timer);
      say('本次使用 Seedance 2.0 Mini 生成，预计等待 5 分钟。视频生成好后我会发送给你。');
      setTimeout(()=>showCard(true),200);},1600);
    return;
  }
  say('本次使用 Seedance 2.0 Mini 生成，预计等待 5 分钟。视频生成好后我会发送给你。');
  setTimeout(()=>showCard(mode!=='card_no_player'),200);
});
</script></body></html>'''


async def launch_chromium(pw):
    exe = os.getenv('DOUBAO_TEST_CHROMIUM_EXE')
    if not exe and Path('/usr/bin/chromium').is_file():
        exe = '/usr/bin/chromium'
    options = dict(headless=True, args=['--no-sandbox'])
    if exe:
        options['executable_path'] = exe
    else:
        options['channel'] = 'chrome'
    return await pw.chromium.launch(**options)


class Downloaded:
    ok = True
    status = 200
    headers = {'content-length': '4096'}

    def __init__(self, blob, url):
        self.blob = blob

    async def body(self):
        return self.blob


def mp4_bytes():
    # Minimal container: padding + ftyp box, enough for the adapter's header check.
    return b'\x00\x00\x00\x20' + b'ftyp' + b'isom' + b'\x00' * 4 + b'\x00' * 4064


def prepare(monkeypatch, mode):
    monkeypatch.setenv('DOUBAO_TEST_MODE', '1')
    monkeypatch.setenv('DOUBAO_POLL_SECONDS', '0.12')
    monkeypatch.setenv('DOUBAO_RESULT_TIMEOUT', '25')
    html = HTML.replace('__MODE__', mode)

    async def goto_fixture(self, *args, **kwargs):
        await self.set_content(html)
        return None
    monkeypatch.setattr(Page, 'goto', goto_fixture)
    seen = []

    class Response:
        ok = True
        status = 200
        headers = {'content-length': str(len(mp4_bytes()))}

        async def body(self):
            return mp4_bytes()

    async def get_video(self, url, *args, **kwargs):
        seen.append(url)
        return Response()
    monkeypatch.setattr(APIRequestContext, 'get', get_video)
    return seen


async def drive(ctx, req, target, log):
    async def on_status(state, message):
        log.append(state)

    async def on_page(url):
        log.append(f"url:{url}")
    return await perform(ctx, req, {}, target, on_status, on_page,
                         confirmation_text=CONFIRM_ANSWER)


REQUEST = VideoRequest(account_id='acc_fixture', mode='text2video', ratio='16:9',
                       duration=4, prompt='电影级3D半写实国漫，雨后城楼远景')


@pytest.mark.parametrize('mode,ignored_video_clicks', [('manual', 1), ('auto', 0)])
def test_ai_creation_opens_video_editor_before_submission(
    monkeypatch, tmp_path, mode, ignored_video_clicks
):
    monkeypatch.setenv('DOUBAO_TEST_MODE', '1')
    monkeypatch.delenv('DOUBAO_TEST_PAGE', raising=False)
    monkeypatch.setenv('DOUBAO_POLL_SECONDS', '0.12')
    entry_url = 'https://www.doubao.com/chat/create-image'
    target = tmp_path / 'result.mp4'
    creation_controls = '''<button role="tab" aria-selected="false"
      data-testid="creation-skill-switch-tab-video"
      onclick="window.videoClicks = (window.videoClicks || 0) + 1;
        if (window.videoClicks > __IGNORED_CLICKS__) {
          this.setAttribute('aria-selected', 'true');
          document.getElementById('video-settings').hidden = false;
        }">视频</button>
    <div id="video-settings" hidden>
      <button data-input-engine-actionbar-render-entry-key="creation-video-generation-params-panel"
              onclick="this.nextElementSibling.hidden = false">自动 · 4s</button>
      <button hidden onclick="this.previousElementSibling.textContent = '16:9 · 4s'">16:9</button>
      <button data-input-engine-actionbar-control-key="video-model">Seedance 2.0 Fast</button>
    </div>'''.replace('__IGNORED_CLICKS__', str(ignored_video_clicks))
    html = HTML.replace('__MODE__', 'detail_panel').replace(
        '<select data-testid="video-ratio" aria-label="画幅比例"><option>16:9</option><option>9:16</option></select>',
        creation_controls,
    ).replace(
        "const text=editor.value; window.__sends.push(text);",
        "const text=editor.value; window.__sends.push(text);"
        "history.replaceState(null, '', '/chat/creation-session');",
    )

    async def run():
        async with async_playwright() as pw:
            browser = await launch_chromium(pw)
            try:
                ctx = await browser.new_context()

                async def route_request(route):
                    if route.request.url == entry_url:
                        await route.fulfill(body=html, content_type='text/html; charset=utf-8')
                    else:
                        await route.abort()

                async def on_status(*_):
                    pass

                bound_urls = []

                async def on_page(url):
                    bound_urls.append(url)

                async def manual_ready(page, _):
                    assert (await automation.read_composer_state(page))['prompt'] == REQUEST.prompt

                await ctx.route('**/*', route_request)
                req = REQUEST.model_copy(update={'submit_mode': mode, 'model': 'Seedance 2.0 Fast'})
                req._submit_entry = 'ai_creation'
                result = await perform(ctx, req, {}, target, on_status, on_page,
                                       on_manual_ready=manual_ready)
                page = ctx.pages[-1]
                assert await page.get_by_role('tab', name='视频').get_attribute('aria-selected') == 'true'
                assert await page.get_by_role('button', name='16:9 · 4s').is_visible()
                assert await page.evaluate('window.videoClicks') == ignored_video_clicks + 1
                return result, bound_urls, await page.evaluate('window.__sends')
            finally:
                await browser.close()

    result, bound_urls, sends = asyncio.run(run())
    assert not web_api.CHAT_PAGE_URL.search(entry_url)
    assert not web_api.REAL_CHAT_URL.search(entry_url)
    if mode == 'manual':
        assert result['manual'] and result['web_page_url'] == entry_url
        assert bound_urls == sends == []
    else:
        assert bound_urls == ['https://www.doubao.com/chat/creation-session']
        assert sends == [REQUEST.prompt]
        assert target.is_file()


def test_confirmation_answer_is_operator_specified_text():
    assert CONFIRM_ANSWER == ("以上严格执行我的要求，不许乱换模型，好好给我出视频，"
                              "不然就投诉你，请使用 Seedance 2.0 模型")


@pytest.mark.parametrize("asks_to_start", [False, True])
def test_auto_followup_requires_explicit_confirmation(monkeypatch, tmp_path, asks_to_start):
    prepare(monkeypatch, "detail_panel")
    preset = "按本任务的参数生成"

    async def run():
        async with async_playwright() as pw:
            browser = await launch_chromium(pw)
            try:
                page = await browser.new_page()
                await page.route("https://**/*", lambda route: route.abort())
                await page.set_content(HTML.replace("__MODE__", "detail_panel"))
                await page.evaluate("say('历史消息：确认后我再开始生成视频')")
                initial = await automation.read_state(page)
                await page.evaluate("""asks => {
                    say('视频生成参数确认：你想先做什么？');
                    thread.insertAdjacentHTML('beforeend', '<div data-testid="send_message">' +
                        '<div data-testid="message_content">确认后我再开始生成视频</div></div>');
                    setTimeout(() => {
                        if (asks) say('确认后我再开始生成视频。<button>确认生成</button>');
                        else showCard(true);
                    }, 600);
                }""", asks_to_start)

                async def on_status(*_):
                    pass

                result = await automation.wait_for_result(page, initial, tmp_path / "result.mp4",
                                                          on_status, preset, timeout_seconds=12)
                assert Path(result["output"]).is_file()
                return await page.evaluate("window.__sends")
            finally:
                await browser.close()

    assert asyncio.run(run()) == ([preset] if asks_to_start else [])


def test_automatic_followup_waits_for_reply_and_skips_started_video(monkeypatch, tmp_path):
    prepare(monkeypatch, "detail_panel")

    async def run():
        async with async_playwright() as pw:
            browser = await launch_chromium(pw)
            try:
                page = await browser.new_page()
                await page.route("https://**/*", lambda route: route.abort())
                await page.set_content(HTML.replace("__MODE__", "detail_panel"))
                initial = await automation.read_state(page)
                await page.evaluate("""() => {
                    const reply = say('视频生成参数');
                    const stop = document.createElement('button');
                    stop.setAttribute('aria-label', '停止回答');
                    document.body.appendChild(stop);
                    setTimeout(() => { reply.textContent = '预计等待 5 分钟'; stop.remove(); }, 300);
                    setTimeout(() => showCard(true), 600);
                }""")

                async def on_status(*_):
                    pass

                await automation.wait_for_result(page, initial, tmp_path / "result.mp4",
                                                 on_status, CONFIRM_ANSWER, timeout_seconds=10)
                assert await page.evaluate("window.__sends") == []
            finally:
                await browser.close()

    asyncio.run(run())


def test_daily_quota_notice_uses_the_current_reply_or_visible_notice():
    notice = "今日视频生成<br>免费额度已用完。开通订阅畅享更多额度。"

    async def run():
        async with async_playwright() as pw:
            browser = await launch_chromium(pw)
            try:
                page = await browser.new_page()
                history = f'<div data-testid="receive_message">{notice}</div>'
                current = '<div data-testid="receive_message">正在生成视频</div>'
                await page.set_content(history)
                with pytest.raises(ReviewNeeded) as err:
                    automation.check_daily_video_quota(await automation.read_state(page))
                assert err.value.code == web_api.DAILY_QUOTA_EXHAUSTED

                await page.set_content(history + current)
                assert not (await automation.read_state(page))["dailyQuotaExhausted"]

                sent = f'<div data-testid="send_message"><div data-testid="message_content">{notice}</div></div>'
                await page.set_content(current + sent)
                assert not (await automation.read_state(page))["dailyQuotaExhausted"]

                await page.set_content(
                    history + current + f'<div role="dialog">{notice}<button aria-label="关闭">×</button></div>'
                )
                assert (await automation.read_state(page))["dailyQuotaExhausted"]
                assert await automation.dismiss_blocking_dialogs(page) == 0
            finally:
                await browser.close()

    asyncio.run(run())


def test_quota_detection_patterns_can_be_overridden():
    async def run():
        async with async_playwright() as pw:
            browser = await launch_chromium(pw)
            try:
                page = await browser.new_page()
                await page.set_content(
                    '<div data-testid="receive_message">CUSTOM_DAILY_LIMIT</div>'
                )
                daily = await automation.read_state(
                    page,
                    daily_quota_detection_pattern=r"CUSTOM_DAILY_LIMIT",
                )
                assert daily["dailyQuotaExhausted"] is True

                await page.set_content(
                    '<div data-testid="receive_message">CUSTOM_ROLLING_LIMIT</div>'
                )
                rolling = await automation.read_state(
                    page,
                    rolling_quota_detection_pattern=r"CUSTOM_ROLLING_LIMIT",
                )
                assert rolling["rollingQuotaExhausted"] is True
            finally:
                await browser.close()

    asyncio.run(run())


def test_account_switch_detection_allows_multiline_reply():
    async def run():
        async with async_playwright() as pw:
            browser = await launch_chromium(pw)
            try:
                page = await browser.new_page()
                await page.set_content(
                    '<div data-testid="receive_message">'
                    'Seedance 2.0 Fast<br>无法<br>直接提交视频生成'
                    '</div>'
                )
                state = await automation.read_state(page)
                assert state["unsupportedModelSubmission"] is True
            finally:
                await browser.close()

    asyncio.run(run())


def test_confirm_gate_answered_once_then_archived(monkeypatch, tmp_path):
    seen = prepare(monkeypatch, 'needconfirm')
    original_delay = automation.automatic_step_delay

    async def production_delay(*args, **kwargs):
        with monkeypatch.context() as settings:
            settings.delenv('DOUBAO_TEST_MODE', raising=False)
            return await original_delay(*args, **kwargs)

    monkeypatch.setattr(automation, 'automatic_step_delay', production_delay)
    target = tmp_path / 'result.mp4'
    statuses = []

    async def run():
        async with async_playwright() as pw:
            browser = await launch_chromium(pw)
            ctx = await browser.new_context()
            try:
                out = await drive(ctx, REQUEST, target, statuses)
                sends = await ctx.pages[-1].evaluate('window.__sends')
                prepared, sent, confirmed = await ctx.pages[-1].evaluate('window.stepTimes')
                assert sent - prepared >= 10_000
                assert confirmed - sent >= 20_000
            finally:
                await browser.close()
            return out, sends
    out, sends = asyncio.run(run())

    assert 'confirming' in statuses, statuses
    confirm_index = statuses.index('confirming')
    assert statuses[confirm_index + 1] == 'generating', statuses
    # The gate is answered exactly once, with our own confirmation text - never a resend
    # of the original prompt (that would double-charge the account).
    assert sends == [REQUEST.prompt, CONFIRM_ANSWER], sends
    assert out['video_url'].startswith('https://v26-vdl.doubao.com/'), out['video_url']
    assert seen == [out['video_url']]
    assert target.stat().st_size > 256


def test_confirm_send_survives_delayed_composer_clear(monkeypatch, tmp_path):
    seen = prepare(monkeypatch, 'slowclear')
    target = tmp_path / 'result.mp4'
    statuses = []

    async def run():
        async with async_playwright() as pw:
            browser = await launch_chromium(pw)
            ctx = await browser.new_context()
            try:
                out = await drive(ctx, REQUEST, target, statuses)
                sends = await ctx.pages[-1].evaluate('window.__sends')
            finally:
                await browser.close()
            return out, sends
    out, sends = asyncio.run(run())

    assert 'confirming' in statuses, statuses
    confirm_index = statuses.index('confirming')
    assert statuses[confirm_index + 1] == 'generating', statuses
    # The contenteditable still shows 确认生成 right after the click on the real page.
    # A single immediate read would wrongly report CONFIRM_NOT_SENT and abandon a video
    # that Doubao actually started generating.
    assert sends == [REQUEST.prompt, CONFIRM_ANSWER], sends
    assert out['video_url'].startswith('https://v26-vdl.doubao.com/'), out['video_url']
    assert seen == [out['video_url']]
    assert target.stat().st_size > 256


def test_confirmation_never_resent_when_message_mutates(monkeypatch, tmp_path):
    seen = prepare(monkeypatch, 'mutateconfirm')
    target = tmp_path / 'result.mp4'
    statuses = []

    async def run():
        async with async_playwright() as pw:
            browser = await launch_chromium(pw)
            ctx = await browser.new_context()
            try:
                out = await drive(ctx, REQUEST, target, statuses)
                sends = await ctx.pages[-1].evaluate('window.__sends')
            finally:
                await browser.close()
            return out, sends
    out, sends = asyncio.run(run())

    # Doubao updates the trailing confirmation message in place (timestamp/action bar)
    # while it starts generating. The old text comparison treated that as a new gate and
    # sent a second confirmation - two paid requests for one video.
    assert sends == [REQUEST.prompt, CONFIRM_ANSWER], sends
    assert out['video_url'].startswith('https://v26-vdl.doubao.com/'), out['video_url']
    assert seen == [out['video_url']]
    assert target.stat().st_size > 256


def test_result_is_downloaded_from_detail_panel_clean_source(monkeypatch, tmp_path):
    """The chat card's <video> is the watermarked stream; only the panel's 保存 is archived."""
    seen = prepare(monkeypatch, 'detail_panel')
    target = tmp_path / 'result.mp4'
    statuses = []

    async def run():
        async with async_playwright() as pw:
            browser = await launch_chromium(pw)
            ctx = await browser.new_context()
            try:
                out = await drive(ctx, REQUEST, target, statuses)
                sends = await ctx.pages[-1].evaluate('window.__sends')
            finally:
                await browser.close()
            return out, sends
    out, sends = asyncio.run(run())

    assert sends == [REQUEST.prompt], sends
    assert out['video_url'] == CLEAN_URL, out['video_url']
    assert target.is_file() and target.stat().st_size == 4096
    # The watermark-flagged chat-player URL must never be fetched or archived.
    assert seen == []
    assert 'downloading' in statuses


@pytest.mark.parametrize('opens_on_retry', [True, False])
def test_result_card_without_playable_url_is_retried(monkeypatch, tmp_path, opens_on_retry):
    seen = prepare(monkeypatch, 'card_no_player')
    monkeypatch.setenv('DOUBAO_DETAIL_TIMEOUT', '3')
    target = tmp_path / 'result.mp4'
    statuses = []
    retry_waits = []
    wait_for_timeout = Page.wait_for_timeout

    async def advance_retry_wait(self, timeout):
        if timeout != 30_000:
            return await wait_for_timeout(self, timeout)
        retry_waits.append(timeout)
        if opens_on_retry:
            await self.evaluate("document.querySelector('.block-video-x').onclick = openDetail")

    monkeypatch.setattr(Page, 'wait_for_timeout', advance_retry_wait)

    async def run():
        async with async_playwright() as pw:
            browser = await launch_chromium(pw)
            ctx = await browser.new_context()
            try:
                if opens_on_retry:
                    return await drive(ctx, REQUEST, target, statuses)
                with pytest.raises(ReviewNeeded) as err:
                    await drive(ctx, REQUEST, target, statuses)
                return err.value
            finally:
                await browser.close()
    result = asyncio.run(run())

    assert retry_waits == [30_000] * (1 if opens_on_retry else 2)
    assert seen == []
    if opens_on_retry:
        assert result['video_url'] == CLEAN_URL
        assert target.is_file() and target.stat().st_size == 4096
        assert statuses.count('downloading') == 1
    else:
        assert result.code == 'RESULT_URL_NOT_FOUND'
        assert not target.exists()
        assert 'downloading' not in statuses


@pytest.mark.parametrize("save_appears", [True, False])
def test_playback_only_and_missing_save_retry_bound_card(monkeypatch, tmp_path, save_appears):
    monkeypatch.delenv("DOUBAO_TEST_MODE", raising=False)
    monkeypatch.setenv("DOUBAO_DETAIL_TIMEOUT", "3")
    target = tmp_path / "result.mp4"
    waits = []
    wait_for_timeout = Page.wait_for_timeout

    async def advance_retry_wait(page, ms):
        if ms != 30_000:
            return await wait_for_timeout(page, ms)
        waits.append(ms)
        if len(waits) == 1:
            await page.evaluate("""() => {
                const panel = document.createElement('aside');
                panel.dataset.testid = 'canvas_panel_container';
                panel.textContent = '加载中';
                document.body.appendChild(panel);
            }""")
        elif save_appears:
            await page.locator(".block-video-x").first.evaluate("card => card.onclick = openDetail")

    monkeypatch.setattr(Page, "wait_for_timeout", advance_retry_wait)

    async def run():
        async with async_playwright() as pw:
            browser = await launch_chromium(pw)
            try:
                page = await browser.new_page()
                await page.route("https://**/*", lambda route: route.abort())
                await page.set_content(HTML)
                await page.evaluate("() => { showCard(true); showCard(false); }")
                if save_appears:
                    result = await automation.download_result_video(page, set(), target, card_index=0)
                    assert result["video_url"] == CLEAN_URL
                else:
                    with pytest.raises(ReviewNeeded) as err:
                        await automation.download_result_video(page, set(), target, card_index=0)
                    assert err.value.code == "DETAIL_SAVE_NOT_FOUND"
                assert await page.evaluate("window.__sends") == []
            finally:
                await browser.close()

    asyncio.run(run())
    assert waits == [30_000, 30_000]
    assert target.exists() == save_appears


def test_persisted_url_waits_past_generic_and_local_routes(monkeypatch):
    urls = ['https://www.doubao.com/chat/',
            'https://www.doubao.com/chat/local_2421202142124240',
            'https://www.doubao.com/chat/38449987205058306']

    class FakePage:
        calls = 0

        async def wait_for_timeout(self, _ms):
            return None

    async def fake_read_state(page):
        page.calls += 1
        return {'url': urls[min(page.calls, len(urls) - 1)]}

    monkeypatch.setattr(web_api, 'read_state', fake_read_state)
    page = FakePage()
    assert asyncio.run(persisted_url(page, urls[0])) == urls[-1]
    assert page.calls == 2

    # Off-site fixtures must never be delayed by the Doubao URL heuristic.
    assert asyncio.run(persisted_url(FakePage(), 'http://localhost:8001/test')) == 'http://localhost:8001/test'


def test_confirmation_result_poll_schedule(monkeypatch):
    monkeypatch.delenv("DOUBAO_POLL_SECONDS", raising=False)
    delays = [confirmation_result_poll_interval(index) for index in range(8)]
    assert delays == [120.0, 60.0, 30.0, 15.0, 10.0, 10.0, 10.0, 10.0]
    assert CONFIRMATION_RESULT_POLL_DELAYS == (120.0, 60.0, 30.0, 15.0, 10.0)


def test_result_probes_start_after_confirmation_schedule(monkeypatch):
    monkeypatch.setenv("DOUBAO_TEST_MODE", "1")
    monkeypatch.delenv("DOUBAO_POLL_SECONDS", raising=False)
    waits = []

    class FakePage:
        async def wait_for_timeout(self, milliseconds):
            waits.append(milliseconds)

    states = [
        {"text": "", "failed": False, "awaitingConfirm": True,
         "lastMessageText": "确认后我再开始生成视频", "asksToStartVideo": True,
         "videoCards": 0, "runningLast": False, "url": "https://www.doubao.com/chat/1"},
        {"text": "", "failed": False, "awaitingConfirm": False,
         "videoCards": 0, "runningLast": False, "url": "https://www.doubao.com/chat/1"},
        {"text": "", "failed": False, "awaitingConfirm": False,
         "videoCards": 1, "runningLast": False, "url": "https://www.doubao.com/chat/1"},
        {"text": "", "failed": False, "awaitingConfirm": False,
         "videoCards": 1, "runningLast": False, "url": "https://www.doubao.com/chat/1"},
    ]

    async def fake_read_state(_page):
        return states.pop(0)

    async def fake_dismiss(_page):
        return False

    async def fake_confirm(_page, _text):
        return "composer:test"

    async def fake_confirm_wait(_page, _state, _baseline, _timeout):
        return "sent", states[0]

    async def fake_download(_page, _known_urls, _target, **_kwargs):
        return {"video_url": "https://www.doubao.com/result.mp4",
                "output": "/tmp/result.mp4"}

    async def no_status(_state, _message):
        return None

    monkeypatch.setattr(automation, "read_state", fake_read_state)
    monkeypatch.setattr(automation, "dismiss_blocking_dialogs", fake_dismiss)
    monkeypatch.setattr(automation, "send_composer_text", fake_confirm)
    monkeypatch.setattr(automation, "wait_confirm_send", fake_confirm_wait)
    monkeypatch.setattr(automation, "download_result_video", fake_download)

    initial = {"videoCards": 0, "videoUrls": [], "videoUrl": None}
    result = asyncio.run(automation.wait_for_result(
        FakePage(), initial, Path("result.mp4"), no_status, "confirm"
    ))

    assert result["video_url"] == "https://www.doubao.com/result.mp4"
    assert waits == [120000, 60000, 30000]
