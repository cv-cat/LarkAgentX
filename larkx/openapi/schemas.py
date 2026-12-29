"""用户态 OpenAPI 卡片与接口的 Pydantic v2 契约模型与 URL 严格校验。"""
from __future__ import annotations

from typing import Annotated, Any, Literal, Optional, Union
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .config import USER_OPEN_API_TOKEN_MAX_LENGTH

CARD_HTTP_URL_ERROR_MESSAGE = (
    "URL must be a plain http:// or https:// address "
    "(not a Markdown link like [label](url))"
)

USER_OPEN_API_UUID_MAX_LENGTH = 50
ELEMENT_ID_PATTERN = r"^[a-zA-Z][a-zA-Z0-9_]{0,19}$"

USER_OPEN_API_DEFAULT_OAUTH_SCOPES = (
    "im:message",
    "im:message.send_as_user",
    "im:resource",
    "offline_access",
)

ReceiveIdType = Literal["chat_id", "open_id", "union_id", "user_id", "email", "self"]
MsgType = Literal[
    "interactive", "text", "post", "image", "file", "audio", "media", "share_chat", "share_user"
]
ProbeKind = Literal["self_card", "group_without_bot", "callback_route", "cardkit_stream"]
FileType = Literal["opus", "mp4", "pdf", "doc", "xls", "ppt", "stream"]
HarnessMode = Literal["general", "stand-in"]
CardLayout = Literal["result", "progress", "risk", "blocked", "handoff"]


def is_valid_card_http_url(value: Any) -> bool:
    """严格校验纯 http(s) URL，拒绝 Markdown [label](url)、伪协议、空白与空 host。"""
    if not isinstance(value, str):
        return False
    trimmed = value.strip()
    if not trimmed or trimmed != value:
        return False
    if any(ch.isspace() for ch in trimmed):
        return False
    try:
        parsed = urlparse(trimmed)
    except ValueError:
        return False
    return parsed.scheme.lower() in ("http", "https") and bool(parsed.hostname)


def _check_http_url(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    if not is_valid_card_http_url(value):
        raise ValueError(CARD_HTTP_URL_ERROR_MESSAGE)
    return value


def _to_camel(s: str) -> str:
    parts = s.split("_")
    return parts[0] + "".join(p.capitalize() for p in parts[1:])


class _FlexibleModel(BaseModel):
    """同时接受 snake_case 与 camelCase 字段名，方便 Python 与 Web/CLI JSON 调用。"""

    model_config = ConfigDict(populate_by_name=True, alias_generator=_to_camel)


class _StrictRequestModel(_FlexibleModel):
    """REST 请求顶层契约模型：接受 snake_case / camelCase，并严格禁止未知/拼写错误字段（extra='forbid'）。"""

    model_config = ConfigDict(
        populate_by_name=True,
        alias_generator=_to_camel,
        extra="forbid",
    )


class CardMultiUrl(_FlexibleModel):
    url: str
    pc_url: Optional[str] = None
    ios_url: Optional[str] = None
    android_url: Optional[str] = None

    @field_validator("url", "pc_url", "ios_url", "android_url")
    @classmethod
    def _validate_urls(cls, v: Optional[str]) -> Optional[str]:
        return _check_http_url(v)


class CardThemeColor(_FlexibleModel):
    light_color: str = Field(..., min_length=1, max_length=64)
    dark_color: str = Field(..., min_length=1, max_length=64)


class CardCustomTheme(_FlexibleModel):
    background: Optional[CardThemeColor] = None
    title: Optional[CardThemeColor] = None


class CardTextTag(_FlexibleModel):
    text: str = Field(..., min_length=1, max_length=64)
    color: Optional[
        Literal[
            "neutral", "blue", "turquoise", "lime", "orange", "violet",
            "indigo", "wathet", "green", "yellow", "red", "purple", "carmine",
        ]
    ] = None


class CardHeaderStyle(_FlexibleModel):
    title: str = Field(..., min_length=1, max_length=500)
    subtitle: Optional[str] = Field(None, max_length=500)
    template: Optional[
        Literal[
            "blue", "wathet", "turquoise", "green", "yellow", "orange",
            "red", "carmine", "violet", "purple", "indigo", "grey", "default",
        ]
    ] = None
    custom_theme: Optional[CardCustomTheme] = None
    text_tags: Optional[list[CardTextTag]] = Field(None, max_length=3)


class CardButtonConfirm(_FlexibleModel):
    title: str = Field(..., min_length=1, max_length=200)
    text: str = Field(..., min_length=1, max_length=500)


class CardLinkButton(_FlexibleModel):
    label: str = Field(..., min_length=1, max_length=120)
    url: Optional[str] = None
    multi_url: Optional[CardMultiUrl] = None
    type: Optional[
        Literal["default", "primary", "primary_filled", "danger", "danger_filled", "text", "laser"]
    ] = None
    size: Optional[Literal["tiny", "small", "medium", "large"]] = None
    callback_value: Optional[dict[str, Any]] = None
    confirm: Optional[CardButtonConfirm] = None

    @field_validator("url")
    @classmethod
    def _validate_url(cls, v: Optional[str]) -> Optional[str]:
        return _check_http_url(v)


class CardOverflowOption(_FlexibleModel):
    label: str = Field(..., min_length=1, max_length=120)
    value: Optional[str] = Field(None, max_length=200)
    url: Optional[str] = None
    multi_url: Optional[CardMultiUrl] = None

    @field_validator("url")
    @classmethod
    def _validate_url(cls, v: Optional[str]) -> Optional[str]:
        return _check_http_url(v)


class CollapsiblePanelInput(_FlexibleModel):
    title: str = Field(..., min_length=1, max_length=200)
    markdown: str = Field(..., min_length=1)
    expanded: Optional[bool] = None
    bordered: Optional[bool] = None


class ReportColumn(_FlexibleModel):
    markdown: str = Field(..., min_length=1)
    weight: Optional[int] = Field(None, ge=1, le=6)
    width: Optional[Literal["auto", "weighted"]] = None
    vertical_align: Optional[Literal["top", "center", "bottom"]] = None


class ReportPerson(_FlexibleModel):
    user_id: str = Field(..., min_length=1, max_length=128)
    show_avatar: Optional[bool] = None
    show_name: Optional[bool] = None
    size: Optional[Literal["extra_small", "small", "medium", "large"]] = None


class ReportPersonList(_FlexibleModel):
    user_ids: list[str] = Field(..., min_length=1, max_length=50)
    max_num: Optional[int] = Field(None, ge=1, le=50)
    show_avatar: Optional[bool] = None
    show_name: Optional[bool] = None
    size: Optional[Literal["extra_small", "small", "medium", "large"]] = None


class ReportImageCombination(_FlexibleModel):
    mode: Literal["double", "triple", "bisect", "trisect"]
    img_keys: list[str] = Field(..., min_length=1, max_length=9)
    corner_radius: Optional[str] = Field(None, max_length=32)


class ReportAudio(_FlexibleModel):
    file_key: str = Field(..., min_length=1, max_length=256)
    audio_id: Optional[str] = Field(None, pattern=ELEMENT_ID_PATTERN)
    show_time: Optional[bool] = None
    style: Optional[Literal["normal", "speak"]] = None


class ReportCardPreset(_FlexibleModel):
    kind: Literal["report"]
    header: Optional[CardHeaderStyle] = None
    summary: Optional[str] = None
    sections: Optional[list[str]] = None
    columns: Optional[list[ReportColumn]] = Field(None, max_length=6)
    persons: Optional[list[ReportPerson]] = Field(None, max_length=20)
    person_list: Optional[ReportPersonList] = None
    image_combination: Optional[ReportImageCombination] = None
    audio: Optional[ReportAudio] = None
    buttons: Optional[list[CardLinkButton]] = Field(None, max_length=12)
    card_link: Optional[CardMultiUrl] = None
    footer: Optional[str] = Field(None, max_length=500)


class ChartCardPreset(_FlexibleModel):
    kind: Literal["chart"]
    header: Optional[CardHeaderStyle] = None
    summary: Optional[str] = None
    chart_spec: dict[str, Any]
    aspect_ratio: Optional[Literal["1:1", "2:1", "4:3", "16:9"]] = None
    color_theme: Optional[Literal["brand", "rainbow", "complementary", "converse", "primary"]] = None
    preview: Optional[bool] = None
    height: Optional[str] = Field(None, max_length=32)
    buttons: Optional[list[CardLinkButton]] = Field(None, max_length=12)
    footer: Optional[str] = Field(None, max_length=500)


class TableColumnInput(_FlexibleModel):
    name: str = Field(..., min_length=1, max_length=100)
    display_name: str = Field(..., min_length=1, max_length=200)
    data_type: Optional[
        Literal["text", "lark_md", "number", "options", "persons", "date", "markdown"]
    ] = None
    width: Optional[str] = Field(None, max_length=32)
    horizontal_align: Optional[Literal["left", "center", "right"]] = None
    vertical_align: Optional[Literal["top", "center", "bottom"]] = None


class TableHeaderStyle(_FlexibleModel):
    bold: Optional[bool] = None
    background_style: Optional[Literal["none", "grey"]] = None
    text_align: Optional[Literal["left", "center", "right"]] = None


class TableCardPreset(_FlexibleModel):
    kind: Literal["table"]
    header: Optional[CardHeaderStyle] = None
    summary: Optional[str] = None
    columns: list[TableColumnInput] = Field(..., min_length=1, max_length=20)
    rows: list[dict[str, Any]] = Field(..., max_length=100)
    page_size: Optional[int] = Field(None, ge=1, le=100)
    row_height: Optional[Literal["low", "middle", "medium", "high", "auto"]] = None
    header_style: Optional[TableHeaderStyle] = None
    buttons: Optional[list[CardLinkButton]] = Field(None, max_length=12)
    footer: Optional[str] = Field(None, max_length=500)


class CollapsibleCardPreset(_FlexibleModel):
    kind: Literal["collapsible"]
    header: Optional[CardHeaderStyle] = None
    summary: str = Field(..., min_length=1)
    panels: list[CollapsiblePanelInput] = Field(..., min_length=1, max_length=12)
    buttons: Optional[list[CardLinkButton]] = Field(None, max_length=12)
    overflow: Optional[list[CardOverflowOption]] = Field(None, max_length=12)
    card_link: Optional[CardMultiUrl] = None
    footer: Optional[str] = Field(None, max_length=500)


class ActionCardPreset(_FlexibleModel):
    kind: Literal["action"]
    header: Optional[CardHeaderStyle] = None
    markdown: str = Field(..., min_length=1)
    buttons: list[CardLinkButton] = Field(..., min_length=1, max_length=12)
    overflow: Optional[list[CardOverflowOption]] = Field(None, max_length=12)
    card_link: Optional[CardMultiUrl] = None
    footer: Optional[str] = Field(None, max_length=500)


class FormInputField(_FlexibleModel):
    type: Literal["input"]
    name: str = Field(..., min_length=1, max_length=100)
    label: Optional[str] = Field(None, max_length=200)
    placeholder: Optional[str] = Field(None, max_length=200)
    default_value: Optional[str] = Field(None, max_length=2000)
    required: Optional[bool] = None
    max_length: Optional[int] = Field(None, ge=1, le=10000)
    rows: Optional[int] = Field(None, ge=1, le=20)


class FormSelectOption(_FlexibleModel):
    text: str = Field(..., min_length=1, max_length=200)
    value: str = Field(..., min_length=1, max_length=200)


class FormSelectStaticField(_FlexibleModel):
    type: Literal["select_static", "multi_select_static"]
    name: str = Field(..., min_length=1, max_length=100)
    placeholder: Optional[str] = Field(None, max_length=200)
    required: Optional[bool] = None
    initial_option: Optional[str] = None
    initial_options: Optional[list[str]] = None
    options: list[FormSelectOption] = Field(..., min_length=1, max_length=100)


class FormPersonOption(_FlexibleModel):
    value: str = Field(..., min_length=1)


class FormSelectPersonField(_FlexibleModel):
    type: Literal["select_person", "multi_select_person"]
    name: str = Field(..., min_length=1, max_length=100)
    placeholder: Optional[str] = Field(None, max_length=200)
    required: Optional[bool] = None
    options: Optional[list[FormPersonOption]] = None


class FormDateTimeField(_FlexibleModel):
    type: Literal["date_picker", "picker_time", "picker_datetime"]
    name: str = Field(..., min_length=1, max_length=100)
    placeholder: Optional[str] = Field(None, max_length=200)
    required: Optional[bool] = None
    initial_value: Optional[str] = Field(None, max_length=64)


class FormCheckerField(_FlexibleModel):
    type: Literal["checker"]
    name: str = Field(..., min_length=1, max_length=100)
    label: str = Field(..., min_length=1, max_length=200)
    checked: Optional[bool] = None
    required: Optional[bool] = None


FormFieldInput = Annotated[
    Union[
        FormInputField,
        FormSelectStaticField,
        FormSelectPersonField,
        FormDateTimeField,
        FormCheckerField,
    ],
    Field(discriminator="type"),
]


class FormCardPreset(_FlexibleModel):
    kind: Literal["form"]
    header: Optional[CardHeaderStyle] = None
    summary: Optional[str] = None
    form_name: str = Field(..., min_length=1, max_length=100)
    fields: list[FormFieldInput] = Field(..., min_length=1, max_length=30)
    submit_label: Optional[str] = Field(None, min_length=1, max_length=64)
    submit_value: Optional[dict[str, Any]] = None
    cancel_label: Optional[str] = Field(None, min_length=1, max_length=64)
    cancel_value: Optional[dict[str, Any]] = None
    extra_buttons: Optional[list[CardLinkButton]] = Field(None, max_length=8)
    footer: Optional[str] = Field(None, max_length=500)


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


SendAsUserCardPreset = Annotated[
    Union[
        ReportCardPreset,
        ChartCardPreset,
        TableCardPreset,
        CollapsibleCardPreset,
        ActionCardPreset,
        FormCardPreset,
        ProgressCardPreset,
    ],
    Field(discriminator="kind"),
]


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
    allow_structured_card_block: Optional[bool] = None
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
    callback_listener_enabled: Optional[bool] = None
    oauth_redirect_uri: Optional[str] = Field(None, max_length=512)

    @field_validator(
        "domain", "app_id", "app_secret", "user_access_token", "refresh_token", "oauth_redirect_uri",
        mode="before",
    )
    @classmethod
    def _strip_strings(cls, v: Any) -> Any:
        if isinstance(v, str):
            return v.strip()
        return v

    @field_validator("oauth_redirect_uri")
    @classmethod
    def _validate_oauth_redirect_uri(cls, v: Optional[str]) -> Optional[str]:
        if v is None or v == "":
            return v
        return _check_http_url(v)


class UserOpenApiOAuthUrlIn(_StrictRequestModel):
    redirect_uri: Optional[str] = Field(None, max_length=512)
    state: Optional[str] = Field(None, min_length=1, max_length=256)
    scopes: Optional[list[str]] = Field(None, max_length=32)

    @field_validator("redirect_uri")
    @classmethod
    def _validate_redirect(cls, v: Optional[str]) -> Optional[str]:
        return _check_http_url(v)


class UserOpenApiOAuthExchangeIn(_StrictRequestModel):
    code: str = Field(..., min_length=1, max_length=4096)
    redirect_uri: Optional[str] = Field(None, max_length=512)

    @field_validator("redirect_uri")
    @classmethod
    def _validate_redirect(cls, v: Optional[str]) -> Optional[str]:
        return _check_http_url(v)


class UserOpenApiSendIn(_StrictRequestModel):
    receive_id_type: ReceiveIdType = "self"
    receive_id: Optional[str] = Field(None, min_length=1, max_length=256)
    msg_type: Optional[MsgType] = None
    card: Optional[UserOpenApiCardPayload] = None
    preset: Optional[SendAsUserCardPreset] = None
    content: Optional[Union[str, dict[str, Any]]] = None
    uuid: Optional[str] = Field(None, min_length=1, max_length=USER_OPEN_API_UUID_MAX_LENGTH)
    ensure_update_multi: Optional[bool] = None

    @model_validator(mode="after")
    def _validate_send(self) -> "UserOpenApiSendIn":
        if self.receive_id_type != "self" and not self.receive_id:
            raise ValueError("receive_id is required unless receive_id_type is 'self'")
        effective_msg_type = self.msg_type or ("interactive" if (self.card or self.preset) else None)
        if not effective_msg_type:
            raise ValueError("specify card, preset, or msg_type + content")
        if effective_msg_type == "interactive" and not (self.card or self.preset or self.content is not None):
            raise ValueError("interactive message requires card, preset, or content")
        if effective_msg_type != "interactive" and self.content is None:
            raise ValueError(f"msg_type '{effective_msg_type}' requires content")
        return self


class UserOpenApiReplyIn(_StrictRequestModel):
    msg_type: Optional[MsgType] = None
    card: Optional[UserOpenApiCardPayload] = None
    preset: Optional[SendAsUserCardPreset] = None
    content: Optional[Union[str, dict[str, Any]]] = None
    reply_in_thread: Optional[bool] = None
    uuid: Optional[str] = Field(None, min_length=1, max_length=USER_OPEN_API_UUID_MAX_LENGTH)
    ensure_update_multi: Optional[bool] = None

    @model_validator(mode="after")
    def _validate_reply(self) -> "UserOpenApiReplyIn":
        effective_msg_type = self.msg_type or ("interactive" if (self.card or self.preset) else None)
        if not effective_msg_type:
            raise ValueError("specify card, preset, or msg_type + content")
        if effective_msg_type == "interactive" and not (self.card or self.preset or self.content is not None):
            raise ValueError("interactive reply requires card, preset, or content")
        if effective_msg_type != "interactive" and self.content is None:
            raise ValueError(f"msg_type '{effective_msg_type}' requires content")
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
    mode: Literal["auto", "cardkit", "patch"] = "auto"
    title: str = Field("实时输出", min_length=1, max_length=200)
    header_template: Optional[
        Literal["blue", "green", "orange", "red", "purple", "indigo", "grey", "default"]
    ] = None
    initial_content: str = "正在生成..."
    element_id: str = Field("stream_markdown", pattern=ELEMENT_ID_PATTERN)
    uuid: Optional[str] = Field(None, min_length=1, max_length=USER_OPEN_API_UUID_MAX_LENGTH)
    fallback_on_cardkit_error: bool = True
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


class UserOpenApiUploadImageIn(_StrictRequestModel):
    data: str = Field(..., min_length=1)
    image_type: Literal["message", "avatar"] = "message"
    file_name: str = Field("image.png", min_length=1, max_length=256)
    content_type: Optional[str] = Field(None, min_length=1, max_length=128)


class UserOpenApiUploadFileIn(_StrictRequestModel):
    data: str = Field(..., min_length=1)
    file_type: FileType
    file_name: str = Field(..., min_length=1, max_length=256)
    duration: Optional[int] = Field(None, ge=0)
    content_type: Optional[str] = Field(None, min_length=1, max_length=128)


class UserOpenApiCallbackReplyIn(_StrictRequestModel):
    message_id: Optional[str] = Field(None, min_length=1, max_length=256)
    token: Optional[str] = Field(None, min_length=1, max_length=4096)
    card: Optional[UserOpenApiCardPayload] = None
    preset: Optional[SendAsUserCardPreset] = None
    content: Optional[Union[str, dict[str, Any]]] = None
    ensure_update_multi: Optional[bool] = None

    @model_validator(mode="after")
    def _validate_cb_reply(self) -> "UserOpenApiCallbackReplyIn":
        if not self.token and not self.message_id:
            raise ValueError("either token or message_id is required")
        if not (self.card or self.preset or self.content is not None):
            raise ValueError("callback reply requires card, preset, or content")
        return self


class UserOpenApiProbeIn(_StrictRequestModel):
    probes: list[ProbeKind] = Field(default_factory=lambda: ["self_card"], min_length=1, max_length=8)
    chat_id: Optional[str] = Field(None, min_length=1, max_length=256)
    receive_id_type: Optional[ReceiveIdType] = None
    receive_id: Optional[str] = Field(None, min_length=1, max_length=256)
    cleanup: bool = False
    stream_chunks: Optional[list[str]] = Field(None, max_length=20)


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
    allow_structured_card_block: bool = False
    forbid_interactive_controls: bool = False
    reserve_bytes: Optional[int] = Field(None, ge=0, le=20_000)

    @model_validator(mode="after")
    def _validate_any(self) -> "UserOpenApiValidateIn":
        if self.markdown is None and self.card is None and self.preset is None and self.raw is None:
            raise ValueError("specify markdown, card, preset, or raw")
        return self
