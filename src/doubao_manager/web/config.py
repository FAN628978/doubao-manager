from __future__ import annotations

import os
import re

VIDEO_PAGE = "https://www.doubao.com/"
CREATION_VIDEO_PAGE = "https://www.doubao.com/chat/create-image"
DEFAULT_VIDEO_SUBMIT_ENTRY = "home"
VIDEO_SUBMIT_PAGES = {
    DEFAULT_VIDEO_SUBMIT_ENTRY: VIDEO_PAGE,
    "ai_creation": CREATION_VIDEO_PAGE,
}
TRUSTED_CDNS = (
    "douyinvod.com", "doubao.com", "douyin.com", "byteimg.com",
    "volces.com", "volccdn.com", "bytecdn.cn",
)
ACTIVE = ("opening", "configuring", "uploading", "submitting", "generating", "confirming", "downloading")
# 人工发送模式：页面已经填好提示词和素材，但发送按钮由操作者在豆包网页亲自点击。
# 它不持有账号锁（worker 已结束），但仍占用处理队列名额；服务重启时单独转为需人工复查。
MANUAL_WAIT = "awaiting_manual_send"
SUBMISSION_STEP_SECONDS = 10
CONFIRMATION_DELAY_SECONDS = 20
# 操作者在管理台明确判定失败：记录人工终止原因，H3 收到该错误码后不再把
# manual 任务当成“还能重新发送”而继续等待。
MANUAL_FAILED = "MANUAL_CONFIRMED_FAILED"
# 操作者主动取消：任务停止、释放资源，并进入可删除的 stopped 终态。
USER_CANCELED = "USER_CANCELED"
DAILY_QUOTA_EXHAUSTED = "DAILY_VIDEO_QUOTA_EXHAUSTED"
DAILY_QUOTA_NOTICE = "今日视频生成免费额度已用完"
DEFAULT_DAILY_QUOTA_DETECTION_PATTERN = r"今日视频生成免费额度已用完"
ROLLING_QUOTA_EXHAUSTED = "ROLLING_VIDEO_QUOTA_EXHAUSTED"
# The rolling free quota notice includes a concrete recovery time, for example
# “当前近 7 天免费额度已用完，预计 12 月 30 日 10:27 恢复”。
ROLLING_QUOTA_NOTICE = "当前近 7 天免费额度已用完"
DEFAULT_ROLLING_QUOTA_DETECTION_PATTERN = r"当前近\s*7\s*天免费额度已用完"
MODEL_SUBMISSION_UNSUPPORTED = "MODEL_SUBMISSION_UNSUPPORTED"
ACCOUNT_SWITCH_RULE_MATCHED = "ACCOUNT_SWITCH_RULE_MATCHED"
# The default keeps the existing model-rejection detection behavior while allowing
# operators to replace it from the task settings panel.
DEFAULT_ACCOUNT_SWITCH_DETECTION_PATTERN = (
    r"(?=.*seedance\s*2\s*\.\s*0\s*fast)"
    r"(?=.*(?:没办法|无法|不能|不支持|不可)[\s\S]{0,40}(?:直接)?(?:调用|执行|提交))"
    r"(?=.*(?:视频生成|生成视频|模型|提交操作))"
)

# Doubao web drives video generation as a chat conversation. Observed on 2026-10-28:
# the assistant echoes the parsed parameters and waits for the user to confirm before
# any quota is spent, the finished result is a cover-image card (no <video> in the DOM
# until it is opened), and the player then mounts a signed https://v*.vdl.doubao.com URL.
ASSISTANT_MESSAGE = '[data-testid="receive_message"], [data-testid="message_content"]'
VIDEO_CARD = '[class*="block-video"], [data-testid="video-result-card"]'
SETTINGS_PANEL = '[data-input-engine-actionbar-render-entry-key="video-generation-params-panel"]'
CREATION_VIDEO_TAB = '[data-testid="creation-skill-switch-tab-video"]'
CREATION_VIDEO_SETTINGS = '[data-input-engine-actionbar-render-entry-key="creation-video-generation-params-panel"]'
# AI 创作页面在不同账号的灰度版本中使用过不同的稳定属性。保留旧选择器，
# 同时允许按可访问名称或 tab 角色定位，避免把页面结构差异误判成未就绪。
CREATION_VIDEO_TAB_CANDIDATES = (
    CREATION_VIDEO_TAB,
    '[data-testid*="creation-skill-switch-tab"][data-testid*="video" i]',
    '[role="tab"][aria-label*="视频"]',
    'button[aria-label*="视频"]',
    '[role="button"][aria-label*="视频"]',
)
CREATION_VIDEO_SETTINGS_CANDIDATES = (
    CREATION_VIDEO_SETTINGS,
    '[data-input-engine-actionbar-render-entry-key*="video-generation-params-panel"]',
)
SETTINGS_TEXT = re.compile(r"(?:自动|16:9|9:16|1:1).*?\d+\s*(?:s|秒)", re.I)
HOME_MODE_SWITCH = '[data-testid="conversation-mode-switch"]'
WORK_HOME_TEXT = re.compile(r"今天有什么工作要处理|下载豆包工作电脑版")
MENTION_RE = re.compile(r"@图(\d+)")
# 点开结果卡片后，右侧详情面板的“保存”导出的才是无水分片（源地址带 lr=unwatermarked）；
# 聊天卡片里的 <video> 是 lr=video_gen_watermark_dyn 的带水印播放流，不能直接归档。
DETAIL_PANEL = ('[data-testid="samantha_layout_right_side"]',
                '[data-testid="canvas_panel_container"]')
DETAIL_SAVE = (
    '[data-testid="edit_image_download_button"]',
    '[data-testid*="download" i]',
    '[data-testid*="save" i]',
    'button[aria-label="保存"]',
    '[role="button"][aria-label="保存"]',
    'button[aria-label*="下载"]',
    '[role="button"][aria-label*="下载"]',
    'button[title*="下载"]',
    '[role="button"][title*="下载"]',
    'button:has-text("保存")',
    '[role="button"]:has-text("保存")',
)
CLEAN_MEDIA_MARK = "lr=unwatermarked"
# Newer Doubao video responses use this equivalent no-watermark marker.
CLEAN_MEDIA_MARKS = (CLEAN_MEDIA_MARK, "lr=video_gen_no_watermark")
# Sidebar rows carry this marker for ANY conversation, so it cannot gate this job -
# failure is read from the trailing assistant message instead.
SIDEBAR_FAILED = '[data-testid="conversation-list-v2-status-failed"]'
EDITOR_SELECTORS = ['[data-testid="chat_input_input"] [contenteditable="true"]',
                    '[contenteditable="true"][class*="editor"]',
                    '[role="textbox"][contenteditable="true"]',
                    'div[contenteditable="true"]', 'textarea']
# NOTE: [data-testid="send_message"] is the *sent message row*, not a control - clicking it
# does nothing, and once the conversation has any message it would shadow the real button.
SUBMIT_SELECTORS = ['[data-testid="chat_input"] [data-testid="chat_input_send_button"]',
                    '[data-testid="chat_input"] button[aria-label*="发送"]',
                    '[data-testid="chat_input"] button[type="submit"]',
                    '[data-testid="chat_input_send_button"]',
                    'button[type="submit"]', 'button[aria-label*="生成"]', 'button[aria-label*="发送"]']
CONFIRM_ASK = r"视频生成参数确认|确认后.{0,16}开始生成|是否.{0,10}开始生成|请确认.{0,12}参数"
GENERATION_STARTED = r"本次使用.{0,40}生成|预计等待|视频正在生成|正在为你生成|生成好后"
CONFIRM_ANSWER = ("以上严格执行我的要求，不许乱换模型，好好给我出视频，"
                  "不然就投诉你，请使用 Seedance 2.0 模型")
MODES = {"text2video": "文生视频", "image2video": "首帧图生视频", "first_last_frame": "首尾帧生视频", "reference_images": "参考生视频"}
VIDEO_MODELS = ("Seedance 2.0 Fast",)
DEFAULT_VIDEO_MODEL = "Seedance 2.0 Fast"
MAX_IMAGE = 15 * 1024 * 1024
MAX_VIDEO = 600 * 1024 * 1024
# 每个账号每天的视频生成额度（秒）。按本地日期归零；可用环境变量覆盖，便于灰度或调整额度。
DAILY_VIDEO_SECONDS = int(os.getenv("DOUBAO_DAILY_VIDEO_SECONDS", "30") or "30")
TERMINAL = ("downloaded", "needs_review", "stopped")
REAL_CHAT_URL = re.compile(r"/chat/(?!local_|create-image(?:[/?#]|$))[0-9A-Za-z_-]+(?:[/?#]|$)")
CHAT_PAGE_URL = re.compile(r"/chat/(?!create-image(?:[/?#]|$))([0-9A-Za-z_-]+)(?:[/?#]|$)")
