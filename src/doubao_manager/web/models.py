from __future__ import annotations

from typing import Literal, Optional

from pydantic import AliasChoices, BaseModel, Field, PrivateAttr, model_validator

from .config import (
    DEFAULT_DAILY_QUOTA_DETECTION_PATTERN,
    DEFAULT_ROLLING_QUOTA_DETECTION_PATTERN,
    DEFAULT_VIDEO_SUBMIT_ENTRY,
)

VideoSubmitEntry = Literal["home", "ai_creation"]


class VideoRequest(BaseModel):
    # 本机执行时选择的网页入口，与外部请求及其幂等指纹无关。
    _submit_entry: VideoSubmitEntry = PrivateAttr(default=DEFAULT_VIDEO_SUBMIT_ENTRY)
    _account_switch_detection_pattern: str = PrivateAttr(default="")
    _daily_quota_detection_pattern: str = PrivateAttr(default="")
    _rolling_quota_detection_pattern: str = PrivateAttr(default="")
    _account_switch_rules: list[dict] = PrivateAttr(default_factory=list)

    # 外部 H3 任务可指定稳定 ID（例如 H3 8758 对应 job_8758）。
    job_id: Optional[str] = Field(default=None, pattern=r"^job_[1-9]\d*$", max_length=64)
    # 留空 = 进入“待处理”后不绑定账号；任务进入“正在处理”前才分配账号。
    account_id: Optional[str] = Field(default=None)
    project_id: str = Field(default="", max_length=120)
    episode_id: str = Field(default="", max_length=120)
    shot_id: str = Field(default="", max_length=120)
    task_name: str = Field(default="", max_length=160)
    prompt: str = Field(min_length=1, max_length=10000)
    mode: Literal["text2video", "image2video", "first_last_frame", "reference_images"] = "text2video"
    # 时长/画幅以豆包网页实际提供的选项为准，适配器不硬编码具体取值；仅做宽松的合理性约束。
    duration: int = Field(default=4, ge=1, le=60)
    ratio: str = Field(default="16:9", min_length=1, max_length=16)
    model: Optional[str] = Field(default=None, max_length=64)
    first_frame_asset_id: Optional[str] = None
    last_frame_asset_id: Optional[str] = None
    reference_asset_ids: list[str] = Field(default_factory=list, max_length=9)
    idempotency_key: Optional[str] = Field(default=None, min_length=1, max_length=128)
    result_push_url: Optional[str] = Field(default=None, max_length=2048)
    result_push_token: Optional[str] = Field(default=None, min_length=16, max_length=256)
    auto_start: bool = False
    # auto   = 当前全自动：脚本点击发送并自动确认。
    # manual = 只配置网页、上传素材、填入提示词，停在输入框里等操作者亲自发送；
    #          生成完成后由操作者点“关联下载”再归档。manual 任务创建时始终先排队，
    #          必须由本机操作者显式启动，避免 H3 调度器替人按下发送键。
    submit_mode: Optional[Literal["auto", "manual"]] = None

    @model_validator(mode="after")
    def modes_match_assets(self):
        first, last, refs = self.first_frame_asset_id, self.last_frame_asset_id, self.reference_asset_ids
        if self.mode == "text2video" and (first or last or refs):
            raise ValueError("文生视频不能附带图片素材")
        if self.mode == "image2video" and (not first or last or refs):
            raise ValueError("首帧图生视频需要且只允许 first_frame_asset_id")
        if self.mode == "first_last_frame" and (not first or not last or refs):
            raise ValueError("首尾帧模式必须提供两个素材 ID")
        if self.mode == "reference_images" and (not refs or first or last or len(refs) != len(set(refs))):
            raise ValueError("参考图模式需要 1～9 个不重复的素材 ID")
        return self


class ConfirmationPresetInput(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    text: str = Field(min_length=1, max_length=2000)

    @model_validator(mode="after")
    def trim_values(self):
        self.name = self.name.strip()
        self.text = self.text.strip()
        if not self.name or not self.text:
            raise ValueError("预设名称和确认语不能为空")
        return self


class ConfirmationReplySetting(BaseModel):
    preset_id: str = Field(min_length=1, max_length=80)


class SubmitModeSetting(BaseModel):
    submit_mode: Literal["auto", "manual"]


class VideoSubmitEntrySetting(BaseModel):
    submit_entry: VideoSubmitEntry


class AutoDispatchSetting(BaseModel):
    auto_dispatch_enabled: bool


class AutoDispatchIntervalSetting(BaseModel):
    auto_dispatch_interval_seconds: int = Field(ge=1, le=3600)


class NextTaskTimerUpdate(BaseModel):
    enabled: Optional[bool] = None
    interval_seconds: Optional[int] = Field(default=None, ge=1, le=86400)


class ScheduledDispatchSetting(BaseModel):
    scheduled_dispatch_enabled: bool
    scheduled_dispatch_time: str = Field(
        pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$"
    )


class TaskAcceptanceSetting(BaseModel):
    accepting_tasks: bool


class VideoModelSetting(BaseModel):
    model: Literal["Seedance 2.0 Fast"]


class BrowserZoomSetting(BaseModel):
    zoom_percent: int = Field(strict=True, ge=25, le=500)


class ThemeSetting(BaseModel):
    theme: Literal["dark", "light"]


class ProcessingLimitSetting(BaseModel):
    processing_limit: int = Field(ge=0)


class IgnoreQuotaSetting(BaseModel):
    ignore_quota_check: bool


class AccountSwitchSetting(BaseModel):
    detection_pattern: str = Field(min_length=1, max_length=2000)
    max_switches: int = Field(ge=0)
    rules: list["AccountSwitchRule"] = Field(
        default_factory=list,
        max_length=50,
        validation_alias=AliasChoices("rules", "regex_rules"),
    )
    daily_quota_detection_pattern: str = Field(
        default=DEFAULT_DAILY_QUOTA_DETECTION_PATTERN, min_length=1, max_length=2000
    )
    rolling_quota_detection_pattern: str = Field(
        default=DEFAULT_ROLLING_QUOTA_DETECTION_PATTERN, min_length=1, max_length=2000
    )

    @model_validator(mode="after")
    def validate_detection_pattern(self):
        import re

        for name in (
            "detection_pattern",
            "daily_quota_detection_pattern",
            "rolling_quota_detection_pattern",
        ):
            try:
                re.compile(getattr(self, name))
            except re.error as exc:
                raise ValueError(f"{name} 不是有效的正则表达式: {exc}") from exc
        return self


class AccountSwitchRule(BaseModel):
    """A configurable assistant-reply regex and ordered actions to take on a match."""

    pattern: str = Field(min_length=1, max_length=2000)
    steps: list["AccountSwitchStep"] = Field(default_factory=list, max_length=20)
    action: Literal["switch", "pause_then_switch", "pause"] = Field(
        default="pause_then_switch",
        validation_alias=AliasChoices("action", "operation"),
    )
    pause_seconds: int = Field(
        default=60,
        ge=0,
        le=2_592_000,
        validation_alias=AliasChoices(
            "pause_seconds", "pause_duration_seconds", "pause_duration"
        ),
    )

    @model_validator(mode="after")
    def validate_rule(self):
        import re

        self.pattern = self.pattern.strip()
        if not self.pattern:
            raise ValueError("正则表达式不能为空")
        try:
            re.compile(self.pattern)
        except re.error as exc:
            raise ValueError(f"正则表达式不是有效的正则表达式: {exc}") from exc
        if self.steps:
            normalized = [AccountSwitchStep.model_validate(step) for step in self.steps]
            self.steps = normalized
        else:
            if self.action == "pause":
                self.steps = [
                    AccountSwitchStep(operation="pause", pause_seconds=self.pause_seconds)
                ]
            elif self.action == "switch":
                self.steps = [AccountSwitchStep(operation="switch")]
            else:
                self.steps = [
                    AccountSwitchStep(operation="pause", pause_seconds=self.pause_seconds),
                    AccountSwitchStep(operation="switch"),
                ]
        if not self.steps:
            raise ValueError("至少需要设置一个操作步骤")
        pause_total = sum(
            step.pause_seconds for step in self.steps if step.operation == "pause"
        )
        has_pause = pause_total > 0
        has_switch = any(step.operation == "switch" for step in self.steps)
        if not has_pause and not has_switch:
            raise ValueError("至少需要设置一个有效的操作步骤")
        self.pause_seconds = pause_total
        self.action = (
            "pause_then_switch" if has_pause and has_switch
            else "pause" if has_pause else "switch"
        )
        return self


class AccountSwitchStep(BaseModel):
    operation: Literal["pause", "switch"] = Field(
        default="switch",
        validation_alias=AliasChoices("operation", "action"),
    )
    pause_seconds: int = Field(
        default=0,
        ge=0,
        le=2_592_000,
        validation_alias=AliasChoices(
            "pause_seconds", "pause_duration_seconds", "pause_duration"
        ),
    )

    @model_validator(mode="after")
    def validate_step(self):
        if self.operation == "pause" and self.pause_seconds <= 0:
            raise ValueError("暂停步骤必须设置大于 0 秒的暂停时长")
        if self.operation == "switch":
            self.pause_seconds = 0
        return self


class ConfirmationSendRequest(BaseModel):
    preset_id: str = Field(min_length=1, max_length=80)


class QueueAccountRequest(BaseModel):
    """Assign (or clear with null) the account of a not-yet-started job."""
    account_id: Optional[str] = Field(default=None, max_length=120)


class ReviewNeeded(Exception):
    def __init__(
        self,
        code: str,
        message: str,
        pause_until: str = "",
        pause_seconds: int = 0,
        action: str = "",
    ):
        self.code, self.message, self.pause_until = code, message, pause_until
        self.pause_seconds, self.action = max(0, int(pause_seconds or 0)), action
        super().__init__(message)
