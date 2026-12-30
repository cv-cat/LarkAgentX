"""用户态 OpenAPI 卡片与接口的 Pydantic v2 契约模型与 URL 严格校验。"""
from __future__ import annotations

from typing import Annotated, Any, Literal, Optional, Union
from urllib.parse import urlparse

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator, model_validator

from .config import USER_OPEN_API_TOKEN_MAX_LENGTH

CARD_HTTP_URL_ERROR_MESSAGE = (
    "URL must be a plain http:// or https:// address "
    "(not a Markdown link like [label](url))"
)

USER_OPEN_API_UUID_MAX_LENGTH = 50

ReceiveIdType = Literal["chat_id", "open_id", "union_id", "user_id", "email", "self"]
MsgType = Literal[
    "interactive", "text", "post", "image", "file", "audio", "media", "share_chat", "share_user"
]
ProbeKind = Literal["self_card"]
HarnessMode = Literal["general", "stand-in"]
CardLayout = Literal["result", "progress", "risk", "blocked", "handoff"]


def is_valid_card_http_url(value: Any) -> bool:
    """严格校验纯 http(s) URL，拒绝 Markdown [label](url)、伪协议、空白与空 host。"""
    if not isinstance(value, str):
        return False
    trimmed = value.strip()
    if not trimmed or trimmed != value or any(ch.isspace() for ch in trimmed):
        return False
    try:
        parsed = urlparse(trimmed)
    except ValueError:
        return False
    return parsed.scheme.lower() in ("http", "https") and bool(parsed.hostname)


def _check_http_url(value: str) -> str:
    if not is_valid_card_http_url(value):
        raise ValueError(CARD_HTTP_URL_ERROR_MESSAGE)
    return value


HttpUrlStr = Annotated[str, AfterValidator(_check_http_url)]


def _to_camel(s: str) -> str:
    parts = s.split("_")
    return parts[0] + "".join(p.capitalize() for p in parts[1:])


class _FlexibleModel(BaseModel):
    """同时接受 snake_case 与 camelCase 字段名，方便 Python 与 Web/CLI JSON 调用。"""

    model_config = ConfigDict(populate_by_name=True, alias_generator=_to_camel)


class _StrictRequestModel(_FlexibleModel):
    """请求顶层契约模型：接受 snake_case / camelCase，并严格禁止未知/拼写错误字段（extra='forbid'）。"""

    model_config = ConfigDict(
        populate_by_name=True,
        alias_generator=_to_camel,
        extra="forbid",
    )


class CardMultiUrl(_FlexibleModel):
    url: HttpUrlStr
    pc_url: Optional[HttpUrlStr] = None
    ios_url: Optional[HttpUrlStr] = None
    android_url: Optional[HttpUrlStr] = None


class CardButtonConfirm(_FlexibleModel):
    title: str = Field(..., min_length=1, max_length=200)
    text: str = Field(..., min_length=1, max_length=500)


class CardLinkButton(_FlexibleModel):
    label: str = Field(..., min_length=1, max_length=120)
    url: Optional[HttpUrlStr] = None
    multi_url: Optional[CardMultiUrl] = None
    type: Optional[
        Literal["default", "primary", "primary_filled", "danger", "danger_filled", "text", "laser"]
    ] = None
    size: Optional[Literal["tiny", "small", "medium", "large"]] = None
    confirm: Optional[CardButtonConfirm] = None


class CollapsiblePanelInput(_FlexibleModel):
    title: str = Field(..., min_length=1, max_length=200)
    markdown: str = Field(..., min_length=1)
    expanded: Optional[bool] = None
    bordered: Optional[bool] = None


class ProgressStepInput(_FlexibleModel):
    label: str = Field(..., min_length=1, max_length=200)
    status: Literal["pending", "running", "done", "failed"]
    detail: Optional[str] = Field(None, max_length=500)


class ProgressCardPreset(_FlexibleModel):
    kind: Literal["progress"]
    status: Literal["running", "done", "failed"]
    title: str = Field(..., min_length=1, max_length=200)
    subtitle: Optional[str] = Field(None, max_length=300)
    summary: Optional[str] = None
    steps: Optional[list[ProgressStepInput]] = Field(None, max_length=30)
    details: Optional[list[CollapsiblePanelInput]] = Field(None, max_length=10)
    buttons: Optional[list[CardLinkButton]] = Field(None, max_length=12)
    footer: Optional[str] = Field(None, max_length=500)


SendAsUserCardPreset = ProgressCardPreset


class RawCardPayload(_FlexibleModel):
    kind: Literal["raw"]
    card: dict[str, Any]


class TemplateCardPayload(_FlexibleModel):
    kind: Literal["template"]
    template_id: str = Field(..., min_length=1, max_length=200)
    template_version_name: Optional[str] = Field(None, max_length=100)
    template_variable: Optional[dict[str, Any]] = None

    @field_validator("template_id")
    @classmethod
    def _non_blank_template_id(cls, v: str) -> str:
        s = v.strip()
        if not s:
            raise ValueError("template_id must not be blank")
        return s


class CardIdPayload(_FlexibleModel):
    kind: Literal["card_id"]
    card_id: str = Field(..., min_length=1, max_length=200)

    @field_validator("card_id")
    @classmethod
    def _non_blank_card_id(cls, v: str) -> str:
        s = v.strip()
        if not s:
            raise ValueError("card_id must not be blank")
        return s


class PresetCardPayload(_FlexibleModel):
    kind: Literal["preset"]
    preset: SendAsUserCardPreset


class MarkdownCardPayload(_FlexibleModel):
    kind: Literal["markdown"]
    markdown: str = Field(..., min_length=1)
    mode: Optional[HarnessMode] = None
    layout: Optional[CardLayout] = None
    title: Optional[str] = Field(None, min_length=1, max_length=200)
    subtitle: Optional[str] = Field(None, max_length=500)
    footer: Optional[str] = Field(None, max_length=500)
    forbid_interactive_controls: Optional[bool] = None

    @field_validator("markdown")
    @classmethod
    def _non_blank_markdown(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("markdown must not be blank")
        return v


UserOpenApiCardPayload = Annotated[
    Union[
        RawCardPayload,
        TemplateCardPayload,
        CardIdPayload,
        PresetCardPayload,
        MarkdownCardPayload,
    ],
    Field(discriminator="kind"),
]


class UserOpenApiConfigUpdateIn(_StrictRequestModel):
    """严格禁止未知字段（包含 token_file / tokenFile），防止 HTTP 探测本机文件。"""

    enabled: Optional[bool] = None
    domain: Optional[str] = Field(None, min_length=1, max_length=256)
    app_id: Optional[str] = Field(None, max_length=128)
    app_secret: Optional[str] = Field(None, max_length=256)
    user_access_token: Optional[str] = Field(None, max_length=USER_OPEN_API_TOKEN_MAX_LENGTH)
    refresh_token: Optional[str] = Field(None, max_length=USER_OPEN_API_TOKEN_MAX_LENGTH)

    @field_validator("domain", "app_id", "app_secret", "user_access_token", "refresh_token", mode="before")
    @classmethod
    def _strip_strings(cls, v: Any) -> Any:
        return v.strip() if isinstance(v, str) else v


class _MessagePayloadIn(_StrictRequestModel):
    msg_type: Optional[MsgType] = None
    card: Optional[UserOpenApiCardPayload] = None
    preset: Optional[SendAsUserCardPreset] = None
    content: Optional[Union[str, dict[str, Any]]] = None
    uuid: Optional[str] = Field(None, min_length=1, max_length=USER_OPEN_API_UUID_MAX_LENGTH)
    ensure_update_multi: Optional[bool] = None

    def _validate_message_body(self) -> None:
        effective = self.msg_type or ("interactive" if (self.card or self.preset) else None)
        if not effective:
            raise ValueError("specify card, preset, or msg_type + content")
        if effective == "interactive" and not (self.card or self.preset or self.content is not None):
            raise ValueError("interactive message requires card, preset, or content")
        if effective != "interactive" and self.content is None:
            raise ValueError(f"msg_type '{effective}' requires content")


class UserOpenApiSendIn(_MessagePayloadIn):
    receive_id_type: ReceiveIdType = "self"
    receive_id: Optional[str] = Field(None, min_length=1, max_length=256)

    @model_validator(mode="after")
    def _validate_send(self) -> "UserOpenApiSendIn":
        if self.receive_id_type != "self" and not self.receive_id:
            raise ValueError("receive_id is required unless receive_id_type is 'self'")
        self._validate_message_body()
        return self


class UserOpenApiReplyIn(_MessagePayloadIn):
    reply_in_thread: Optional[bool] = None

    @model_validator(mode="after")
    def _validate_reply(self) -> "UserOpenApiReplyIn":
        self._validate_message_body()
        return self


class UserOpenApiPatchIn(_StrictRequestModel):
    card: Optional[UserOpenApiCardPayload] = None
    preset: Optional[SendAsUserCardPreset] = None
    content: Optional[Union[str, dict[str, Any]]] = None
    ensure_update_multi: Optional[bool] = None

    @model_validator(mode="after")
    def _validate_patch(self) -> "UserOpenApiPatchIn":
        if not (self.card or self.preset or self.content is not None):
            raise ValueError("patch requires card, preset, or content")
        return self


class UserOpenApiStreamStartIn(_StrictRequestModel):
    receive_id_type: ReceiveIdType = "self"
    receive_id: Optional[str] = Field(None, min_length=1, max_length=256)
    reply_to_message_id: Optional[str] = Field(None, min_length=1, max_length=256)
    reply_in_thread: Optional[bool] = None
    title: str = Field("实时输出", min_length=1, max_length=200)
    initial_content: str = "正在生成..."
    uuid: Optional[str] = Field(None, min_length=1, max_length=USER_OPEN_API_UUID_MAX_LENGTH)
    chunks: Optional[list[str]] = Field(None, max_length=50)
    finalize: Optional[bool] = None
    chunk_delay_ms: Optional[int] = Field(None, ge=0, le=5000)

    @model_validator(mode="after")
    def _validate_target(self) -> "UserOpenApiStreamStartIn":
        if not self.reply_to_message_id and self.receive_id_type != "self" and not self.receive_id:
            raise ValueError("receive_id is required unless receive_id_type is 'self' or reply_to_message_id is set")
        return self


class UserOpenApiStreamUpdateIn(_StrictRequestModel):
    content: str
    finalize: Optional[bool] = None
    status: Optional[Literal["running", "done", "failed"]] = None
    title: Optional[str] = Field(None, min_length=1, max_length=200)


class UserOpenApiProbeIn(_StrictRequestModel):
    probes: list[ProbeKind] = Field(default_factory=lambda: ["self_card"], min_length=1, max_length=1)
    cleanup: bool = False


class UserOpenApiValidateIn(_StrictRequestModel):
    markdown: Optional[str] = None
    card: Optional[Union[UserOpenApiCardPayload, dict[str, Any]]] = None
    preset: Optional[dict[str, Any]] = None
    raw: Optional[dict[str, Any]] = None
    mode: HarnessMode = "general"
    layout: Optional[CardLayout] = None
    title: Optional[str] = Field(None, max_length=200)
    subtitle: Optional[str] = Field(None, max_length=500)
    footer: Optional[str] = Field(None, max_length=500)
    forbid_interactive_controls: bool = False
    reserve_bytes: Optional[int] = Field(None, ge=0, le=20_000)

    @model_validator(mode="after")
    def _validate_any(self) -> "UserOpenApiValidateIn":
        if self.markdown is None and self.card is None and self.preset is None and self.raw is None:
            raise ValueError("specify markdown, card, preset, or raw")
        return self
