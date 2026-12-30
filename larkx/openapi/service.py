"""用户态 OpenAPI（send_as_user）核心业务服务。

覆盖全部 16 项能力与 6 大飞书协议坑：
- fail-closed 默认关闭 + 热关闭立即断连回调 WS 并让写接口返回 USER_OPEN_API_DISABLED
- UAT 刷新单飞锁 + 跨进程 FileLock + 二次核对 stale_token 防 refresh_token 竞态轮换
- resolve_open_message_id: UAT 230027 -> TAT 回退 + 按 (account, open_chat_id) 独立 230002 负缓存
  + token_file 哈希热变更清负缓存 + ±1000ms 单候选强制文本核验 + 并发合流 + 读错不污染写 last_error
- 单消息 <= 5 QPS (220ms) PATCH 节流 + 230099/200570 无效图不动点剥离同 uuid 单次重试
- 双轨流式 CardKit + 失败自动撤回残卡降级 UAT PATCH + previous_recall + 同流串行终态锁 409
- 回调 event_id 持久化 LRU 去重 + <= 2.5s ACK 保护 + 4 项飞书边界探针 + 离线无副作用 validate
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence
from urllib.parse import urlencode

from loguru import logger
from pydantic import TypeAdapter, ValidationError
import requests

from ..locks import FileLock
from .builders import (
    CardJsonObject,
    CardValidationError,
    build_action_card,
    build_progress_card,
    build_send_as_user_card_preset,
    serialize_and_validate_card,
)
from .config import (
    ResolvedUserOpenApiConfig,
    UserOpenApiConfigStore,
    UserOpenApiEnvConfig,
    build_status_view,
    redact_secrets,
    resolve_user_openapi_config,
)
from .harness import (
    CARD_OUTER_REQUEST_MAX_BYTES,
    compile_markdown_to_card,
    compute_stand_in_card_fingerprint,
    lint_send_as_user_card,
    omit_all_card_images_to_fixed_point,
    validate_send_as_user_card,
)
from .schemas import (
    USER_OPEN_API_DEFAULT_OAUTH_SCOPES,
    SendAsUserCardPreset,
    UserOpenApiCallbackReplyIn,
    UserOpenApiConfigUpdateIn,
    UserOpenApiOAuthExchangeIn,
    UserOpenApiOAuthUrlIn,
    UserOpenApiPatchIn,
    UserOpenApiProbeIn,
    UserOpenApiReplyIn,
    UserOpenApiSendIn,
    UserOpenApiStreamStartIn,
    UserOpenApiStreamUpdateIn,
    UserOpenApiUploadFileIn,
    UserOpenApiUploadImageIn,
    UserOpenApiValidateIn,
    is_valid_card_http_url,
)
from .transport import UserOpenApiError, UserOpenApiTransport
from .ws_callback import CallbackWSClient

UAT_EXPIRED_CODES = frozenset({99991663, 99991668, 99991677})
READ_PERM_DENIED_CODES = frozenset({230027, 99991672, 99991679})

TOKEN_REFRESH_BUFFER_MS = 120_000
PATCH_MIN_INTERVAL_S = 0.22
PATCH_LAST_SENT_TTL_S = 60.0
OM_ID_CACHE_MAX_ENTRIES = 2_000
READ_PERM_NEG_CACHE_TTL_MS = 5 * 60 * 1000
NEG_CACHE_MAX_ENTRIES = 2_000
MAX_ACTIVE_STREAMS = 256
MAX_FINALIZED_STREAMS = 512
STREAM_TTL_MS = 60 * 60 * 1000
CALLBACK_EVENT_LIMIT = 200
CALLBACK_SEEN_ID_LIMIT = 2_000

_PRESET_ADAPTER = TypeAdapter(SendAsUserCardPreset)


class UserOpenApiServiceError(Exception):
    def __init__(
        self,
        *,
        code: str,
        message: str,
        status_code: int = 400,
        recoverable: bool = False,
        upstream_code: Optional[int] = None,
        upstream_http_status: Optional[int] = None,
        uncertain: bool = False,
        log_id: Optional[str] = None,
        details: Optional[dict[str, Any]] = None,
    ):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.recoverable = recoverable
        self.upstream_code = upstream_code
        self.upstream_http_status = upstream_http_status
        self.uncertain = uncertain
        self.log_id = log_id
        self.details = details

    def to_dict(self) -> dict[str, Any]:
        err: dict[str, Any] = {
            "code": self.code,
            "message": self.message,
            "recoverable": self.recoverable,
        }
        if self.upstream_code is not None:
            err["upstream_code"] = self.upstream_code
        if self.log_id:
            err["log_id"] = self.log_id
        if self.details:
            err["details"] = self.details
        return {"error": err}


class _StreamSwitchedToPatch(Exception):
    """内部哨兵异常：跨进程同步发现流已降级为 PATCH，直接切换至 PATCH 轨道。"""


@dataclass
class _StreamState:
    stream_id: str
    mode: str  # "cardkit" | "patch"
    message_id: str
    element_id: str
    title: str
    target: dict[str, Any]
    fallback_on_cardkit_error: bool
    created_at: int
    card_id: Optional[str] = None
    sequence: int = 1
    last_content: str = ""
    finalizing: bool = False
    finalized: bool = False
    lock: threading.Lock = field(default_factory=threading.Lock)


def _is_invalid_card_image_key_error(err: BaseException) -> bool:
    return (
        isinstance(err, UserOpenApiError)
        and err.code == 230099
        and bool(re.search(r"(?:200570|invalid image)", err.msg, re.IGNORECASE))
    )


def _strip_images_from_card_node(node: Any) -> tuple[Any, bool]:
    if isinstance(node, str):
        fixed, count = omit_all_card_images_to_fixed_point(node)
        return fixed, count > 0 or fixed != node
    if isinstance(node, list):
        changed = False
        out_list: list[Any] = []
        for item in node:
            if isinstance(item, Mapping) and item.get("tag") in ("img", "img_combination"):
                changed = True
                out_list.append({"tag": "markdown", "content": "[Image omitted]"})
                continue
            nxt, chg = _strip_images_from_card_node(item)
            if chg:
                changed = True
            out_list.append(nxt)
        return out_list, changed
    if isinstance(node, Mapping):
        changed = False
        out_dict: dict[str, Any] = {}
        for k, v in node.items():
            nxt, chg = _strip_images_from_card_node(v)
            if chg:
                changed = True
            out_dict[k] = nxt
        return out_dict, changed
    return node, False


def _strip_images_from_serialized_card(content: str) -> Optional[str]:
    try:
        parsed = json.loads(content)
    except Exception:
        return None
    stripped, changed = _strip_images_from_card_node(parsed)
    if not changed:
        return None
    return json.dumps(stripped, ensure_ascii=False, separators=(",", ":"))


def _extract_upstream_code(err: BaseException) -> Optional[int]:
    if isinstance(err, UserOpenApiServiceError):
        return err.upstream_code
    if isinstance(err, UserOpenApiError):
        return err.code
    return None


def _is_read_permission_denied_error(err: BaseException) -> bool:
    if isinstance(err, UserOpenApiServiceError):
        if err.upstream_code in READ_PERM_DENIED_CODES or err.status_code == 403:
            return True
        return bool(re.search(r"(?:230027|99991672|99991679|get_as_user|no permission|scope)", err.message, re.I))
    if isinstance(err, UserOpenApiError):
        if err.code in READ_PERM_DENIED_CODES or err.http_status == 403:
            return True
        return bool(re.search(r"(?:230027|99991672|99991679|get_as_user|no permission|scope)", err.msg, re.I))
    return False


def _extract_openapi_item_text(item: Mapping[str, Any]) -> str:
    body = item.get("body")
    raw = body.get("content") if isinstance(body, Mapping) else None
    if not isinstance(raw, str) or not raw.strip():
        return ""
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            if isinstance(parsed.get("text"), str):
                return parsed["text"]
            chunks: list[str] = []

            def walk_post(node: Any) -> None:
                if isinstance(node, list):
                    for el in node:
                        walk_post(el)
                elif isinstance(node, dict):
                    if isinstance(node.get("title"), str) and node["title"].strip():
                        chunks.append(node["title"])
                    if isinstance(node.get("text"), str) and node["text"].strip():
                        chunks.append(node["text"])
                    if node.get("content") is not None:
                        walk_post(node["content"])
                    for loc in ("zh_cn", "en_us", "ja_jp"):
                        if node.get(loc) is not None:
                            walk_post(node[loc])

            walk_post(parsed)
            if chunks:
                return " ".join(chunks)
    except Exception:
        pass
    return raw


def _normalize_disambiguation_text(raw: str) -> str:
    s = re.sub(r"@_user_\d+", " ", raw)
    s = re.sub(r"(?:^|\s)@[^\s@]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip().lower()
    return s


def _decode_base64(raw: str, label: str) -> bytes:
    cleaned = re.sub(r"^data:[^;]+;base64,", "", raw, flags=re.IGNORECASE).strip()
    if not cleaned or not re.fullmatch(r"[A-Za-z0-9+/=\s]+", cleaned):
        raise UserOpenApiServiceError(
            code="USER_OPEN_API_INVALID_BASE64",
            message=f"{label} must be valid base64",
            status_code=400,
        )
    try:
        data = base64.b64decode(cleaned, validate=True)
    except Exception as exc:
        raise UserOpenApiServiceError(
            code="USER_OPEN_API_INVALID_BASE64",
            message=f"{label} must be valid base64",
            status_code=400,
        ) from exc
    if not data:
        raise UserOpenApiServiceError(
            code="USER_OPEN_API_INVALID_BASE64",
            message=f"{label} decoded to empty buffer",
            status_code=400,
        )
    return data


def _validate_preset_dict(raw: Any) -> Optional[dict[str, Any]]:
    try:
        model = _PRESET_ADAPTER.validate_python(raw)
        return model.model_dump(exclude_none=True)
    except Exception:
        return None


class UserOpenApiService:
    """账号级用户态 OpenAPI 服务（线程安全，支持跨进程刷新锁与热更新）。"""

    def __init__(
        self,
        *,
        account_id: str,
        data_dir: Path | str,
        env_config: Optional[UserOpenApiEnvConfig] = None,
        transport: Optional[UserOpenApiTransport] = None,
        ws_client_factory: Optional[Callable[..., Any]] = None,
        now_ms_fn: Optional[Callable[[], int]] = None,
        sleep_fn: Optional[Callable[[float], None]] = None,
        resolve_self_open_id_hook: Optional[Callable[[], Optional[str]]] = None,
        on_callback_event: Optional[Callable[[dict[str, Any]], None]] = None,
        callback_ack_timeout_s: float = 2.5,
        echo_hooks: Optional[tuple[Callable[..., Optional[int]], Callable[..., None]]] = None,
    ):
        self.account_id = account_id
        self.data_dir = Path(data_dir)
        self.store = UserOpenApiConfigStore(self.data_dir)
        self.env_config = env_config or UserOpenApiEnvConfig()
        self.transport = transport or UserOpenApiTransport()
        self._ws_client_factory = ws_client_factory or (lambda **kw: CallbackWSClient(**kw))
        self._now_ms = now_ms_fn or (lambda: int(time.time() * 1000))
        self._sleep = sleep_fn or time.sleep
        self._resolve_self_open_id_hook = resolve_self_open_id_hook
        self._on_callback_event = on_callback_event
        self._callback_ack_timeout_s = callback_ack_timeout_s
        self._echo_hooks = echo_hooks
        self.log = logger.bind(account=account_id)

        self._started = False
        self._last_error: Optional[str] = None
        self._last_seen_uat_hash: Optional[str] = None
        self._self_open_id_cache: Optional[tuple[str, str]] = None  # (uat_hash, open_id)
        self._tat_cache: Optional[tuple[str, str, int]] = None  # (key, token, expires_at_ms)
        self._refresh_lock = threading.Lock()

        # PATCH per-message throttling
        self._patch_meta_lock = threading.Lock()
        self._patch_locks: dict[str, threading.Lock] = {}
        self._patch_last_sent: dict[str, float] = {}

        # Streams (persisted to disk for cross-process CLI stream-update)
        self._streams_path = self.data_dir / "user_openapi_streams.json"
        self._streams_lock_path = self.data_dir / "user_openapi_streams.lock"
        self._streams_lock = threading.Lock()
        self._streams: OrderedDict[str, _StreamState] = OrderedDict()
        self._finalized_streams: OrderedDict[str, int] = OrderedDict()

        # om_... lookup caches & coalescing
        self._om_lock = threading.Lock()
        self._open_message_id_cache: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._open_message_id_in_flight: dict[str, tuple[threading.Event, list[Any]]] = {}
        self._read_perm_denied_cache: OrderedDict[str, int] = OrderedDict()
        self._tat_read_perm_denied_cache: OrderedDict[str, int] = OrderedDict()
        self._tat_group_not_in_chat_cache: OrderedDict[str, int] = OrderedDict()
        self._group_message_lookup_state: Optional[dict[str, Any]] = None

        # Callbacks & WS listener
        self._callbacks_path = self.data_dir / "user_openapi_callbacks.json"
        self._callbacks_lock_path = self.data_dir / "user_openapi_callbacks.lock"
        self._callbacks_mem_lock = threading.Lock()
        self._callbacks_persist_lock = threading.Lock()
        self._callbacks_loaded = False
        self._callback_events: list[dict[str, Any]] = []
        self._seen_callback_event_ids: OrderedDict[str, None] = OrderedDict()
        self._callback_in_flight: set[str] = set()
        self._callback_last_error: Optional[str] = None
        self._ws_sync_lock = threading.Lock()
        self._sync_generation = 0
        self._socket: Any = None
        self._socket_key: Optional[str] = None
        self._connecting_sockets: set[Any] = set()

        # Delivery listeners
        self._delivery_listeners: list[Callable[[dict[str, Any]], None]] = []

    # ---- Lifecycle ----

    def start(self) -> None:
        self._started = True
        self.sync_callback_listener()

    def stop(self) -> None:
        self._started = False
        with self._ws_sync_lock:
            self._sync_generation += 1
            self._close_socket_unlocked()
        with self._patch_meta_lock:
            self._patch_last_sent.clear()
            self._patch_locks.clear()
        with self._om_lock:
            self._open_message_id_in_flight.clear()

    def add_delivery_listener(self, fn: Callable[[dict[str, Any]], None]) -> Callable[[], None]:
        self._delivery_listeners.append(fn)

        def remove() -> None:
            try:
                self._delivery_listeners.remove(fn)
            except ValueError:
                pass

        return remove

    def _emit_delivery(self, event: dict[str, Any]) -> None:
        for fn in list(self._delivery_listeners):
            try:
                fn(event)
            except Exception:
                pass

    # ---- Config & Status ----

    def resolved_config(self) -> ResolvedUserOpenApiConfig:
        stored = self.store.load()
        resolved = resolve_user_openapi_config(self.env_config, stored)
        current_hash = (
            hashlib.sha256(resolved.user_access_token.encode("utf-8")).hexdigest()
            if resolved.user_access_token
            else None
        )
        if self._last_seen_uat_hash is not None and current_hash != self._last_seen_uat_hash:
            with self._om_lock:
                self._read_perm_denied_cache.clear()
                if self._group_message_lookup_state and self._group_message_lookup_state.get("uat_missing_read_scope"):
                    self._group_message_lookup_state = {
                        **self._group_message_lookup_state,
                        "uat_missing_read_scope": False,
                    }
        if current_hash is not None:
            self._last_seen_uat_hash = current_hash
        return resolved

    def _require_enabled_config(self) -> ResolvedUserOpenApiConfig:
        resolved = self.resolved_config()
        if not resolved.enabled:
            raise UserOpenApiServiceError(
                code="USER_OPEN_API_DISABLED",
                message=(
                    "User OpenAPI (send_as_user) is disabled; enable it in settings "
                    "or set LARKX_USER_OPENAPI_ENABLED=true"
                ),
                status_code=400,
            )
        return resolved

    def is_ready(self) -> bool:
        resolved = self.resolved_config()
        if not resolved.enabled:
            return False
        can_refresh = bool(resolved.refresh_token and resolved.app_id and resolved.app_secret)
        return bool(resolved.user_access_token) or can_refresh

    def status(self) -> dict[str, Any]:
        resolved = self.resolved_config()
        self._load_callbacks()
        return build_status_view(
            resolved,
            {
                "callback_connected": bool(self._socket and self._socket.connected()),
                "callback_event_count": len(self._callback_events),
                "callback_last_error": self._callback_last_error,
                "last_error": self._last_error,
                "group_message_lookup": self._group_message_lookup_state,
            },
        )

    def update_config(self, raw_update: Mapping[str, Any]) -> dict[str, Any]:
        if "token_file" in raw_update or "tokenFile" in raw_update:
            raise UserOpenApiServiceError(
                code="USER_OPEN_API_TOKEN_FILE_ENV_ONLY",
                message=(
                    "token_file cannot be modified via API/CLI; configure "
                    "LARKX_USER_OPENAPI_TOKEN_FILE in the server environment"
                ),
                status_code=400,
            )
        try:
            model = UserOpenApiConfigUpdateIn.model_validate(raw_update)
        except ValidationError as exc:
            raise UserOpenApiServiceError(
                code="USER_OPEN_API_INVALID_INPUT",
                message=str(exc.errors()[0].get("msg") or "invalid config update"),
                status_code=400,
            ) from exc
        data = model.model_dump(exclude_none=True)
        try:
            self.store.patch(
                data,
                allowed_custom_domains=self.env_config.allowed_domains,
                env_domain=self.env_config.domain,
            )
        except ValueError as exc:
            raise UserOpenApiServiceError(
                code="USER_OPEN_API_INVALID_DOMAIN",
                message=str(exc),
                status_code=400,
            ) from exc
        self._self_open_id_cache = None
        self._tat_cache = None
        self.clear_open_message_id_caches()
        self.sync_callback_listener()
        return self.status()

    # ---- OAuth Helpers ----

    def oauth_authorize_url(self, raw_input: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
        model = UserOpenApiOAuthUrlIn.model_validate(raw_input or {})
        resolved = self.resolved_config()
        if not resolved.app_id:
            raise UserOpenApiServiceError(
                code="USER_OPEN_API_MISSING_APP_CREDENTIALS",
                message="app_id is required to generate OAuth authorize URL",
                status_code=400,
            )
        redirect_uri = model.redirect_uri or resolved.oauth_redirect_uri
        if not redirect_uri:
            raise UserOpenApiServiceError(
                code="USER_OPEN_API_MISSING_REDIRECT_URI",
                message="redirect_uri is required (pass redirect_uri or configure oauth_redirect_uri)",
                status_code=400,
            )
        if not is_valid_card_http_url(redirect_uri):
            raise UserOpenApiServiceError(
                code="USER_OPEN_API_INVALID_REDIRECT_URI",
                message="redirect_uri must be a valid http(s) URL",
                status_code=400,
            )
        scopes = model.scopes if model.scopes else list(USER_OPEN_API_DEFAULT_OAUTH_SCOPES)
        state = model.state or uuid.uuid4().hex
        if resolved.domain == "feishu" or "feishu.cn" in resolved.base_url:
            auth_origin = "https://accounts.feishu.cn"
        elif resolved.domain == "lark" or "larksuite.com" in resolved.base_url:
            auth_origin = "https://accounts.larksuite.com"
        else:
            auth_origin = resolved.base_url
        params = {
            "client_id": resolved.app_id,
            "redirect_uri": redirect_uri,
            "scope": " ".join(scopes),
            "state": state,
        }
        return {
            "url": f"{auth_origin}/open-apis/authen/v1/authorize?{urlencode(params)}",
            "state": state,
            "scopes": scopes,
            "redirect_uri": redirect_uri,
        }

    def exchange_oauth_code(self, raw_input: Mapping[str, Any]) -> dict[str, Any]:
        model = UserOpenApiOAuthExchangeIn.model_validate(raw_input)
        resolved = self.resolved_config()
        if not resolved.app_id or not resolved.app_secret:
            raise UserOpenApiServiceError(
                code="USER_OPEN_API_MISSING_APP_CREDENTIALS",
                message="app_id and app_secret are required to exchange OAuth code",
                status_code=400,
            )
        redirect_uri = model.redirect_uri or resolved.oauth_redirect_uri
        if redirect_uri and not is_valid_card_http_url(redirect_uri):
            raise UserOpenApiServiceError(
                code="USER_OPEN_API_INVALID_REDIRECT_URI",
                message="redirect_uri must be a valid http(s) URL",
                status_code=400,
            )
        try:
            exchanged = self.transport.exchange_oauth_code(
                resolved.base_url,
                app_id=resolved.app_id,
                app_secret=resolved.app_secret,
                code=model.code,
                redirect_uri=redirect_uri,
                secrets=resolved.secrets,
            )
        except Exception as exc:
            raise self._map_error(exc, resolved.secrets) from exc
        expires_at = (
            self._now_ms() + exchanged["expires_in"] * 1000
            if exchanged.get("expires_in") is not None
            else None
        )
        self.store.save_tokens(
            user_access_token=exchanged["access_token"],
            refresh_token=exchanged.get("refresh_token"),
            expires_at=expires_at,
            source="oauth",
        )
        self._self_open_id_cache = None
        self.clear_open_message_id_caches()
        return self.status()

    def refresh_token(self) -> dict[str, Any]:
        resolved = self._require_enabled_config()
        self._perform_refresh(resolved)
        return self.status()

    # ---- Offline Validate (zero network side effects, works when disabled) ----

    def validate(self, raw_input: Mapping[str, Any]) -> dict[str, Any]:
        try:
            model = UserOpenApiValidateIn.model_validate(raw_input)
        except ValidationError as exc:
            return {
                "valid": False,
                "mode": "general",
                "fits": False,
                "bytes": 0,
                "max_bytes": CARD_OUTER_REQUEST_MAX_BYTES,
                "diagnostics": [
                    {"severity": "error", "code": "USER_OPEN_API_INVALID_INPUT", "message": str(exc.errors()[0].get("msg"))}
                ],
            }
        reserve = model.reserve_bytes if model.reserve_bytes is not None else 0
        try:
            if model.markdown is not None:
                return compile_markdown_to_card(
                    model.markdown,
                    mode=model.mode,
                    layout=model.layout,
                    title=model.title,
                    subtitle=model.subtitle,
                    footer=model.footer,
                    allow_structured_card_block=model.allow_structured_card_block,
                    structured_card_validator=_validate_preset_dict,
                    forbid_interactive_controls=model.forbid_interactive_controls,
                    max_bytes=CARD_OUTER_REQUEST_MAX_BYTES,
                    reserve_bytes=reserve,
                )
            if model.preset is not None:
                valid_preset = _PRESET_ADAPTER.validate_python(model.preset).model_dump(exclude_none=True)
                card = build_send_as_user_card_preset(valid_preset)
                return validate_send_as_user_card(
                    card,
                    mode=model.mode,
                    forbid_interactive_controls=model.forbid_interactive_controls,
                    max_bytes=CARD_OUTER_REQUEST_MAX_BYTES,
                    reserve_bytes=reserve,
                )
            if model.raw is not None:
                return validate_send_as_user_card(
                    model.raw,
                    mode=model.mode,
                    forbid_interactive_controls=model.forbid_interactive_controls,
                    max_bytes=CARD_OUTER_REQUEST_MAX_BYTES,
                    reserve_bytes=reserve,
                )
            if isinstance(model.card, dict):
                if "kind" in model.card:
                    kind = model.card.get("kind")
                    if kind == "preset":
                        if not isinstance(model.card.get("preset"), dict):
                            raise CardValidationError("USER_OPEN_API_INVALID_CARD", "card.preset must be a JSON object")
                        valid_preset = _PRESET_ADAPTER.validate_python(model.card["preset"]).model_dump(exclude_none=True)
                        card = build_send_as_user_card_preset(valid_preset)
                    elif kind == "raw":
                        if not isinstance(model.card.get("card"), dict):
                            raise CardValidationError("USER_OPEN_API_INVALID_CARD", "card.card must be a JSON object")
                        card = model.card["card"]
                    elif kind == "markdown":
                        if not isinstance(model.card.get("markdown"), str) or not model.card["markdown"].strip():
                            raise CardValidationError("USER_OPEN_API_INVALID_CARD", "card.markdown must be a non-empty string")
                        return compile_markdown_to_card(
                            model.card["markdown"],
                            mode=model.card.get("mode") or model.mode,
                            layout=model.card.get("layout") or model.layout,
                            title=model.card.get("title") or model.title,
                            subtitle=model.card.get("subtitle") or model.subtitle,
                            footer=model.card.get("footer") or model.footer,
                            allow_structured_card_block=bool(model.card.get("allow_structured_card_block", model.allow_structured_card_block)),
                            structured_card_validator=_validate_preset_dict,
                            forbid_interactive_controls=bool(model.card.get("forbid_interactive_controls", model.forbid_interactive_controls)),
                            max_bytes=CARD_OUTER_REQUEST_MAX_BYTES,
                            reserve_bytes=reserve,
                        )
                    elif kind == "template":
                        tid = model.card.get("template_id")
                        if not isinstance(tid, str) or not tid.strip():
                            raise CardValidationError("USER_OPEN_API_INVALID_CARD", "card.template_id must be a non-empty string")
                        return {
                            "valid": True,
                            "mode": model.mode,
                            "fits": True,
                            "bytes": len(json.dumps(model.card, ensure_ascii=False).encode("utf-8")),
                            "max_bytes": CARD_OUTER_REQUEST_MAX_BYTES,
                            "diagnostics": [],
                        }
                    elif kind == "card_id":
                        cid_val = model.card.get("card_id")
                        if not isinstance(cid_val, str) or not cid_val.strip():
                            raise CardValidationError("USER_OPEN_API_INVALID_CARD", "card.card_id must be a non-empty string")
                        return {
                            "valid": True,
                            "mode": model.mode,
                            "fits": True,
                            "bytes": len(json.dumps(model.card, ensure_ascii=False).encode("utf-8")),
                            "max_bytes": CARD_OUTER_REQUEST_MAX_BYTES,
                            "diagnostics": [],
                        }
                    else:
                        raise CardValidationError("USER_OPEN_API_INVALID_CARD", f"unsupported card kind: {kind!r}")
                else:
                    card = model.card
                return validate_send_as_user_card(
                    card,
                    mode=model.mode,
                    forbid_interactive_controls=model.forbid_interactive_controls,
                    max_bytes=CARD_OUTER_REQUEST_MAX_BYTES,
                    reserve_bytes=reserve,
                )
            if model.card is not None:
                c_dump = model.card.model_dump(exclude_none=True)
                if c_dump["kind"] == "preset":
                    card = build_send_as_user_card_preset(c_dump["preset"])
                elif c_dump["kind"] == "raw":
                    card = c_dump["card"]
                elif c_dump["kind"] == "markdown":
                    return compile_markdown_to_card(
                        c_dump["markdown"],
                        mode=c_dump.get("mode") or model.mode,
                        layout=c_dump.get("layout") or model.layout,
                        title=c_dump.get("title") or model.title,
                        subtitle=c_dump.get("subtitle") or model.subtitle,
                        footer=c_dump.get("footer") or model.footer,
                        allow_structured_card_block=bool(c_dump.get("allow_structured_card_block", model.allow_structured_card_block)),
                        structured_card_validator=_validate_preset_dict,
                        forbid_interactive_controls=bool(c_dump.get("forbid_interactive_controls", model.forbid_interactive_controls)),
                        max_bytes=CARD_OUTER_REQUEST_MAX_BYTES,
                        reserve_bytes=reserve,
                    )
                else:
                    return {
                        "valid": True,
                        "mode": model.mode,
                        "fits": True,
                        "bytes": len(json.dumps(c_dump).encode("utf-8")),
                        "max_bytes": CARD_OUTER_REQUEST_MAX_BYTES,
                        "diagnostics": [],
                    }
                return validate_send_as_user_card(
                    card,
                    mode=model.mode,
                    forbid_interactive_controls=model.forbid_interactive_controls,
                    max_bytes=CARD_OUTER_REQUEST_MAX_BYTES,
                    reserve_bytes=reserve,
                )
        except (CardValidationError, ValidationError) as exc:
            code = exc.code if isinstance(exc, CardValidationError) else "USER_OPEN_API_INVALID_CARD"
            msg = exc.message if isinstance(exc, CardValidationError) else str(exc.errors()[0].get("msg"))
            return {
                "valid": False,
                "mode": model.mode,
                "fits": False,
                "bytes": 0,
                "max_bytes": CARD_OUTER_REQUEST_MAX_BYTES,
                "diagnostics": [{"severity": "error", "code": code, "message": msg}],
            }
        return {
            "valid": False,
            "mode": model.mode,
            "fits": False,
            "bytes": 0,
            "max_bytes": CARD_OUTER_REQUEST_MAX_BYTES,
            "diagnostics": [{"severity": "error", "code": "USER_OPEN_API_INVALID_CARD", "message": "unsupported validate payload"}],
        }

    # ---- om_... Message ID Resolution (UAT 230027 -> TAT fallback) ----

    def clear_open_message_id_caches(self) -> None:
        with self._om_lock:
            self._open_message_id_cache.clear()
            self._read_perm_denied_cache.clear()
            self._tat_read_perm_denied_cache.clear()
            self._tat_group_not_in_chat_cache.clear()

    @staticmethod
    def _set_bounded_cache(cache: OrderedDict[str, Any], key: str, value: Any, max_entries: int) -> None:
        cache.pop(key, None)
        cache[key] = value
        while len(cache) > max_entries:
            cache.popitem(last=False)

    def resolve_open_message_id(
        self,
        *,
        numeric_message_id: str,
        open_chat_id: str,
        create_time: int | float,
        chat_type: str = "group",
        text_hint: Optional[str] = None,
        sender_open_id: Optional[str] = None,
        account_id: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        """将本地数字消息 ID 唯一映射为 OpenAPI om_... ID。

        协议细节：
        - UAT 遇 230027/99991672/99991679/403 写入 5 分钟负缓存并自动回退应用态 TAT；
        - TAT 遇 230002 按 (account_id, open_chat_id) 独立 5 分钟负缓存；
        - 读权限报错仅记录 group_message_lookup，绝不污染也不清空写接口 last_error；
        - 仅 exact ms 单候选允许免文本直出；落入 ±1000ms 模糊窗且 len(hint_norm) >= 2 时，
          即使单候选也必须核验文本匹配，不匹配返回 None 绝不误绑邻近消息。
        """
        acct = account_id or self.account_id
        num_id = (numeric_message_id or "").strip()
        if not num_id:
            return None
        if num_id.startswith("om_"):
            return {"om_id": num_id}

        cache_key = f"{acct}:{num_id}"
        owner = False
        wait_event: Optional[threading.Event] = None
        holder: Optional[list[Any]] = None

        with self._om_lock:
            cached = self._open_message_id_cache.get(cache_key)
            if cached is not None:
                self._open_message_id_cache.move_to_end(cache_key)
                return dict(cached)
            existing = self._open_message_id_in_flight.get(cache_key)
            if existing is not None:
                wait_event, holder = existing
            else:
                wait_event = threading.Event()
                holder = []
                self._open_message_id_in_flight[cache_key] = (wait_event, holder)
                owner = True

        if not owner:
            wait_event.wait(timeout=35.0)
            return dict(holder[0]) if holder and holder[0] is not None else None

        result: Optional[dict[str, Any]] = None
        try:
            result = self._resolve_open_message_id_uncached(
                acct=acct,
                numeric_id=num_id,
                open_chat_id=open_chat_id,
                create_time=create_time,
                chat_type=chat_type,
                text_hint=text_hint,
                sender_open_id=sender_open_id,
            )
            if result is not None:
                with self._om_lock:
                    self._set_bounded_cache(self._open_message_id_cache, cache_key, dict(result), OM_ID_CACHE_MAX_ENTRIES)
            holder.append(result)
            return dict(result) if result is not None else None
        finally:
            with self._om_lock:
                if self._open_message_id_in_flight.get(cache_key) == (wait_event, holder):
                    self._open_message_id_in_flight.pop(cache_key, None)
            wait_event.set()

    def _resolve_open_message_id_uncached(
        self,
        *,
        acct: str,
        numeric_id: str,
        open_chat_id: str,
        create_time: int | float,
        chat_type: str,
        text_hint: Optional[str],
        sender_open_id: Optional[str],
    ) -> Optional[dict[str, Any]]:
        oc_id = (open_chat_id or "").strip()
        if not oc_id.startswith("oc_") or not isinstance(create_time, (int, float)) or create_time <= 0:
            return None

        # 先加载配置以触发 UAT 哈希变更检测（热换 token_file 立即失效旧读权限负缓存）
        try:
            resolved = self._require_enabled_config()
        except UserOpenApiServiceError:
            return None

        target_ms = int(create_time * 1000) if create_time < 1e11 else int(create_time)
        perm_scope = "p2p" if chat_type == "p2p" else "group"
        neg_key = f"{acct}:{perm_scope}"
        now_ms = self._now_ms()

        uat_denied = False
        with self._om_lock:
            neg_until = self._read_perm_denied_cache.get(neg_key)
            if neg_until is not None:
                if neg_until > now_ms:
                    uat_denied = True
                else:
                    self._read_perm_denied_cache.pop(neg_key, None)

        start_sec = str(max(0, target_ms // 1000 - 2))
        end_sec = str((target_ms + 999) // 1000 + 2)
        items: Optional[list[dict[str, Any]]] = None

        # 1. 主路径：UAT 查群消息（支持无机器人群）
        if not uat_denied:
            try:
                resp = self._with_valid_uat(
                    resolved,
                    lambda uat, secrets: self.transport.list_messages(
                        resolved.base_url,
                        uat,
                        container_id_type="chat",
                        container_id=oc_id,
                        start_time=start_sec,
                        end_time=end_sec,
                        page_size=50,
                        secrets=secrets,
                    ),
                    record_last_error=False,
                )
                raw_items = resp.data.get("items")
                items = list(raw_items) if isinstance(raw_items, list) else []
                if perm_scope == "group":
                    self._group_message_lookup_state = {
                        "uat_missing_read_scope": False,
                        "last_source": "uat",
                        "updated_at": self._now_ms(),
                    }
            except Exception as err:
                if _is_read_permission_denied_error(err):
                    uat_denied = True
                    with self._om_lock:
                        self._set_bounded_cache(
                            self._read_perm_denied_cache,
                            neg_key,
                            self._now_ms() + READ_PERM_NEG_CACHE_TTL_MS,
                            NEG_CACHE_MAX_ENTRIES,
                        )
                    if perm_scope == "group":
                        code = _extract_upstream_code(err)
                        self._group_message_lookup_state = {
                            "uat_missing_read_scope": True,
                            "last_source": "none",
                            **({"last_error_code": code} if code is not None else {}),
                            "last_error": redact_secrets(str(err), resolved.secrets)[:300],
                            "updated_at": self._now_ms(),
                        }
                else:
                    self.log.warning(
                        f"resolve_open_message_id UAT failed: {redact_secrets(str(err), resolved.secrets)}"
                    )
                    return None

        # 2. UAT 缺读权限时，若配了 app_id + app_secret，自动回退应用态 TAT
        if items is None and uat_denied and resolved.app_id and resolved.app_secret:
            tat_scope_key = f"{acct}:tat:{perm_scope}"
            tat_chat_key = f"{acct}:{oc_id}"
            now_ms = self._now_ms()
            with self._om_lock:
                ts_until = self._tat_read_perm_denied_cache.get(tat_scope_key)
                tat_scope_denied = ts_until is not None and ts_until > now_ms
                if ts_until is not None and not tat_scope_denied:
                    self._tat_read_perm_denied_cache.pop(tat_scope_key, None)

                tc_until = self._tat_group_not_in_chat_cache.get(tat_chat_key)
                tat_chat_denied = tc_until is not None and tc_until > now_ms
                if tc_until is not None and not tat_chat_denied:
                    self._tat_group_not_in_chat_cache.pop(tat_chat_key, None)

            if not tat_scope_denied and not tat_chat_denied:
                tat = ""
                try:
                    tat = self._get_tenant_access_token(resolved, record_last_error=False)
                    tat_secrets = (*resolved.secrets, tat)
                    resp = self.transport.list_messages(
                        resolved.base_url,
                        tat,
                        container_id_type="chat",
                        container_id=oc_id,
                        start_time=start_sec,
                        end_time=end_sec,
                        page_size=50,
                        secrets=tat_secrets,
                    )
                    raw_items = resp.data.get("items")
                    items = list(raw_items) if isinstance(raw_items, list) else []
                    if perm_scope == "group":
                        self._group_message_lookup_state = {
                            "uat_missing_read_scope": True,
                            "last_source": "tat",
                            "updated_at": self._now_ms(),
                        }
                except Exception as err:
                    tat_secrets = (*resolved.secrets, tat) if tat else resolved.secrets
                    code = _extract_upstream_code(err)
                    with self._om_lock:
                        if code == 230002:
                            self._set_bounded_cache(
                                self._tat_group_not_in_chat_cache,
                                tat_chat_key,
                                self._now_ms() + READ_PERM_NEG_CACHE_TTL_MS,
                                NEG_CACHE_MAX_ENTRIES,
                            )
                        elif _is_read_permission_denied_error(err):
                            self._set_bounded_cache(
                                self._tat_read_perm_denied_cache,
                                tat_scope_key,
                                self._now_ms() + READ_PERM_NEG_CACHE_TTL_MS,
                                NEG_CACHE_MAX_ENTRIES,
                            )
                    if perm_scope == "group":
                        self._group_message_lookup_state = {
                            "uat_missing_read_scope": True,
                            "last_source": "none",
                            **({"last_error_code": code} if code is not None else {}),
                            "last_error": redact_secrets(str(err), tat_secrets)[:300],
                            "updated_at": self._now_ms(),
                        }
                    self.log.warning(
                        f"resolve_open_message_id TAT fallback failed: {redact_secrets(str(err), tat_secrets)}"
                    )
                    return None

        if items is None:
            return None

        valid_items = [
            it
            for it in items
            if isinstance(it, Mapping)
            and not it.get("deleted")
            and isinstance(it.get("message_id"), str)
            and it["message_id"].startswith("om_")
        ]
        if not valid_items:
            return None

        def _item_ms(it: Mapping[str, Any]) -> Optional[int]:
            raw_ct = it.get("create_time")
            try:
                val = int(str(raw_ct))
                return val * 1000 if val < 1e11 else val
            except (TypeError, ValueError):
                return None

        exact_ms = [it for it in valid_items if _item_ms(it) == target_ms]
        matched_exact = len(exact_ms) > 0
        candidates = (
            exact_ms
            if matched_exact
            else [it for it in valid_items if (ms := _item_ms(it)) is not None and abs(ms - target_ms) <= 1_000]
        )
        if not candidates:
            return None

        hint_norm = _normalize_disambiguation_text(text_hint) if text_hint else ""

        def _match_text(pool: list[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
            exact_t = [
                it for it in pool if _normalize_disambiguation_text(_extract_openapi_item_text(it)) == hint_norm
            ]
            if exact_t:
                return exact_t
            return [
                it
                for it in pool
                if (item_t := _normalize_disambiguation_text(_extract_openapi_item_text(it)))
                and (hint_norm in item_t or item_t in hint_norm)
            ]

        # 关键护栏：落入 ±1000ms 模糊窗时，即便只有 1 条候选也强制核验文本（跳过 @mention；单字消息要求精确相等）！
        if not matched_exact and len(hint_norm) >= 2:
            candidates = _match_text(candidates)
            if not candidates:
                return None
        elif not matched_exact and len(hint_norm) == 1:
            candidates = [
                it for it in candidates
                if _normalize_disambiguation_text(_extract_openapi_item_text(it)) == hint_norm
            ]
            if not candidates:
                return None
        elif len(candidates) > 1 and len(hint_norm) >= 2:
            narrowed = _match_text(candidates)
            if narrowed:
                candidates = narrowed
        elif len(candidates) > 1 and len(hint_norm) == 1:
            narrowed = [
                it for it in candidates
                if _normalize_disambiguation_text(_extract_openapi_item_text(it)) == hint_norm
            ]
            if narrowed:
                candidates = narrowed

        if len(candidates) > 1 and sender_open_id:
            by_sender = [
                it
                for it in candidates
                if isinstance(it.get("sender"), Mapping) and it["sender"].get("id") == sender_open_id
            ]
            if by_sender:
                candidates = by_sender

        if len(candidates) != 1:
            return None

        chosen = candidates[0]
        out: dict[str, Any] = {"om_id": str(chosen["message_id"])}
        if isinstance(chosen.get("thread_id"), str) and chosen["thread_id"]:
            out["thread_id"] = chosen["thread_id"]
        return out

    # ---- Message Body Preparation ----

    def _prepare_message_body(
        self,
        *,
        msg_type: Optional[str] = None,
        card: Optional[Any] = None,
        preset: Optional[Any] = None,
        content: Optional[Any] = None,
        ensure_update_multi: bool = True,
    ) -> tuple[str, str, int]:
        card_payload = card
        if card_payload is None and preset is not None:
            preset_dict = preset.model_dump(exclude_none=True) if hasattr(preset, "model_dump") else dict(preset)
            card_payload = {"kind": "preset", "preset": preset_dict}
        elif card_payload is not None and hasattr(card_payload, "model_dump"):
            card_payload = card_payload.model_dump(exclude_none=True)

        eff_type = msg_type or ("interactive" if card_payload is not None else "text")
        if eff_type == "interactive":
            try:
                if isinstance(card_payload, Mapping):
                    kind = card_payload.get("kind")
                    if kind == "raw":
                        raw_card_obj = card_payload["card"]
                        url_diags = [
                            d for d in lint_send_as_user_card(raw_card_obj) if d.get("code") == "INVALID_CARD_URL"
                        ]
                        if url_diags:
                            raise CardValidationError("USER_OPEN_API_INVALID_CARD_URL", str(url_diags[0]["message"]))
                        serialized, nbytes = serialize_and_validate_card(
                            raw_card_obj, ensure_update_multi=ensure_update_multi
                        )
                        return eff_type, serialized, nbytes
                    if kind == "preset":
                        built = build_send_as_user_card_preset(card_payload["preset"])
                        serialized, nbytes = serialize_and_validate_card(
                            built, ensure_update_multi=ensure_update_multi
                        )
                        return eff_type, serialized, nbytes
                    if kind == "markdown":
                        compiled = compile_markdown_to_card(
                            str(card_payload["markdown"]),
                            mode=str(card_payload.get("mode") or "general"),
                            layout=card_payload.get("layout"),
                            title=card_payload.get("title"),
                            subtitle=card_payload.get("subtitle"),
                            footer=card_payload.get("footer"),
                            allow_structured_card_block=bool(card_payload.get("allow_structured_card_block", False)),
                            structured_card_validator=_validate_preset_dict,
                            forbid_interactive_controls=bool(card_payload.get("forbid_interactive_controls", False)),
                        )
                        if not compiled["valid"] or not compiled.get("card"):
                            first_err = next(
                                (d for d in compiled["diagnostics"] if d.get("severity") == "error"),
                                None,
                            )
                            code = (
                                "USER_OPEN_API_CARD_TOO_LARGE"
                                if first_err and first_err.get("code") == "CARD_EXCEEDS_BYTE_BUDGET"
                                else "USER_OPEN_API_INVALID_CARD"
                            )
                            raise CardValidationError(
                                code,
                                str(first_err.get("message")) if first_err else "markdown card failed validation",
                            )
                        serialized, nbytes = serialize_and_validate_card(
                            compiled["card"], ensure_update_multi=ensure_update_multi
                        )
                        return eff_type, serialized, nbytes
                    if kind == "template":
                        tpl_data: dict[str, Any] = {"template_id": card_payload["template_id"]}
                        if card_payload.get("template_version_name"):
                            tpl_data["template_version_name"] = card_payload["template_version_name"]
                        if card_payload.get("template_variable") is not None:
                            tpl_data["template_variable"] = card_payload["template_variable"]
                        serialized = json.dumps({"type": "template", "data": tpl_data}, ensure_ascii=False, separators=(",", ":"))
                        return eff_type, serialized, len(serialized.encode("utf-8"))
                    if kind == "card_id":
                        serialized = json.dumps(
                            {"type": "card", "data": {"card_id": card_payload["card_id"]}},
                            ensure_ascii=False,
                            separators=(",", ":"),
                        )
                        return eff_type, serialized, len(serialized.encode("utf-8"))
                if content is not None:
                    parsed = json.loads(content) if isinstance(content, str) else dict(content)
                    if not isinstance(parsed, Mapping):
                        raise CardValidationError("USER_OPEN_API_INVALID_CARD", "card content must be a JSON object")
                    if parsed.get("type") in ("template", "card"):
                        serialized = json.dumps(parsed, ensure_ascii=False, separators=(",", ":"))
                        return eff_type, serialized, len(serialized.encode("utf-8"))
                    url_diags = [
                        d for d in lint_send_as_user_card(parsed) if d.get("code") == "INVALID_CARD_URL"
                    ]
                    if url_diags:
                        raise CardValidationError("USER_OPEN_API_INVALID_CARD_URL", str(url_diags[0]["message"]))
                    serialized, nbytes = serialize_and_validate_card(parsed, ensure_update_multi=ensure_update_multi)
                    return eff_type, serialized, nbytes
            except CardValidationError as exc:
                raise UserOpenApiServiceError(code=exc.code, message=exc.message, status_code=400) from exc
            except Exception as exc:
                raise UserOpenApiServiceError(
                    code="USER_OPEN_API_INVALID_CARD",
                    message=f"invalid interactive card JSON: {exc}",
                    status_code=400,
                ) from exc
            raise UserOpenApiServiceError(
                code="USER_OPEN_API_INVALID_CARD",
                message="interactive message requires card, preset, or content",
                status_code=400,
            )

        serialized = content if isinstance(content, str) else json.dumps(content or {}, ensure_ascii=False, separators=(",", ":"))
        return eff_type, serialized, len(serialized.encode("utf-8"))

    # ---- Send / Reply / Patch / Recall ----

    def _resolve_receive_target(
        self,
        base_url: str,
        uat: str,
        receive_id_type: str,
        receive_id: Optional[str],
        secrets: Sequence[str],
    ) -> tuple[str, str]:
        if receive_id_type != "self":
            if not receive_id:
                raise UserOpenApiServiceError(
                    code="USER_OPEN_API_MISSING_TARGET",
                    message=f"receive_id is required for receive_id_type '{receive_id_type}'",
                    status_code=400,
                )
            return receive_id_type, receive_id
        return "open_id", self._resolve_self_open_id(base_url, uat, secrets)

    def _resolve_self_open_id(self, base_url: str, uat: str, secrets: Sequence[str]) -> str:
        uat_hash = hashlib.sha256(uat.encode("utf-8")).hexdigest()
        if self._self_open_id_cache and self._self_open_id_cache[0] == uat_hash:
            return self._self_open_id_cache[1]
        if self._resolve_self_open_id_hook:
            try:
                hooked = self._resolve_self_open_id_hook()
                if isinstance(hooked, str) and re.fullmatch(r"ou_[\w-]+", hooked):
                    self._self_open_id_cache = (uat_hash, hooked)
                    return hooked
            except Exception:
                pass
        info = self.transport.get_user_info(base_url, uat, secrets)
        open_id = info.data.get("open_id")
        if not isinstance(open_id, str) or not open_id.strip():
            raise UserOpenApiServiceError(
                code="USER_OPEN_API_SELF_OPEN_ID_UNAVAILABLE",
                message=(
                    "Could not resolve self open_id from /open-apis/authen/v1/user_info; "
                    "pass receive_id_type='open_id' and receive_id='ou_...' explicitly"
                ),
                status_code=400,
                log_id=info.log_id,
            )
        self._self_open_id_cache = (uat_hash, open_id.strip())
        return open_id.strip()

    def send(
        self,
        raw_input: Mapping[str, Any],
        *,
        call_context: Optional[Mapping[str, Any]] = None,
    ) -> dict[str, Any]:
        resolved = self._require_enabled_config()
        model = UserOpenApiSendIn.model_validate(raw_input)
        msg_type, content, nbytes = self._prepare_message_body(
            msg_type=model.msg_type,
            card=model.card,
            preset=model.preset,
            content=model.content,
            ensure_update_multi=True if model.ensure_update_multi is None else model.ensure_update_multi,
        )

        def _extract_echo_fp(raw_content: str) -> str:
            try:
                parsed_c = json.loads(raw_content)
                if isinstance(parsed_c, Mapping):
                    return compute_stand_in_card_fingerprint(card=parsed_c) or ""
            except Exception:
                pass
            return ""

        def _is_uncertain_err(err: BaseException) -> bool:
            if isinstance(err, UserOpenApiServiceError):
                return bool(
                    err.uncertain
                    or err.code in ("USER_OPEN_API_INVALID_RESPONSE", "USER_OPEN_API_ERROR")
                    or (err.upstream_http_status is not None and (err.upstream_http_status >= 500 or err.upstream_http_status == 408))
                )
            if isinstance(err, UserOpenApiError):
                return bool(
                    err.error_code == "USER_OPEN_API_INVALID_RESPONSE"
                    or err.code in (-1, 2200, 230049, 500, 502, 503, 504)
                    or (err.http_status is not None and (err.http_status >= 500 or err.http_status == 408))
                )
            return isinstance(err, (TimeoutError, OSError, requests.RequestException))

        auto_echo = (
            msg_type == "interactive"
            and self._echo_hooks is not None
            and not bool((call_context or {}).get("echo_registered"))
        )
        eff_uuid = model.uuid or (f"uoa_{uuid.uuid4().hex[:24]}" if auto_echo else None)

        def _do(uat: str, secrets: Sequence[str]) -> dict[str, Any]:
            rid_type, rid = self._resolve_receive_target(
                resolved.base_url, uat, model.receive_id_type, model.receive_id, secrets
            )
            echo_id: Optional[int] = None
            if auto_echo and self._echo_hooks is not None:
                echo_chat = str((call_context or {}).get("numeric_chat_id") or "").strip() or "*"
                override_fp = str((call_context or {}).get("echo_fingerprint") or "").strip()
                echo_fp = override_fp or _extract_echo_fp(content)
                echo_id = self._echo_hooks[0](echo_chat, eff_uuid or "", echo_fp, True)
            try:
                try:
                    resp = self.transport.send_message(
                        resolved.base_url,
                        uat,
                        receive_id_type=rid_type,
                        receive_id=rid,
                        msg_type=msg_type,
                        content=content,
                        uuid_str=eff_uuid,
                        secrets=secrets,
                    )
                except Exception as err:
                    if msg_type == "interactive" and _is_invalid_card_image_key_error(err):
                        stripped = _strip_images_from_serialized_card(content)
                        if stripped:
                            resp = self.transport.send_message(
                                resolved.base_url,
                                uat,
                                receive_id_type=rid_type,
                                receive_id=rid,
                                msg_type=msg_type,
                                content=stripped,
                                uuid_str=eff_uuid,
                                secrets=secrets,
                            )
                        else:
                            raise
                    else:
                        raise

                msg_id = str(resp.data.get("message_id") or "").strip()
                if not msg_id:
                    raise UserOpenApiServiceError(
                        code="USER_OPEN_API_INVALID_RESPONSE",
                        message="Feishu returned no message_id",
                        status_code=502,
                        uncertain=True,
                        log_id=resp.log_id,
                    )
                if echo_id is not None and self._echo_hooks is not None:
                    self._echo_hooks[1](echo_id, om_id=msg_id, in_flight=False)
            except Exception as exc:
                if echo_id is not None and self._echo_hooks is not None:
                    if _is_uncertain_err(exc):
                        self._echo_hooks[1](echo_id, in_flight=False)
                    else:
                        self._echo_hooks[1](echo_id, remove=True)
                raise

            out: dict[str, Any] = {
                "ok": True,
                "message_id": msg_id,
                "msg_type": msg_type,
                "code": resp.code,
                "msg": resp.msg,
                "bytes": nbytes,
            }
            if resp.data.get("chat_id"):
                out["chat_id"] = resp.data["chat_id"]
            if resp.data.get("thread_id"):
                out["thread_id"] = resp.data["thread_id"]
            if resp.log_id:
                out["log_id"] = resp.log_id
            self._emit_delivery({
                "action": "send",
                "receive_id_type": rid_type,
                "receive_id": rid,
                "message_id": msg_id,
                "chat_id": resp.data.get("chat_id"),
                "thread_id": resp.data.get("thread_id"),
                "context": dict(call_context or {}),
            })
            return out

        return self._with_valid_uat(resolved, _do)

    def reply(
        self,
        message_id: str,
        raw_input: Mapping[str, Any],
        *,
        call_context: Optional[Mapping[str, Any]] = None,
    ) -> dict[str, Any]:
        resolved = self._require_enabled_config()
        model = UserOpenApiReplyIn.model_validate(raw_input)
        msg_type, content, nbytes = self._prepare_message_body(
            msg_type=model.msg_type,
            card=model.card,
            preset=model.preset,
            content=model.content,
            ensure_update_multi=True if model.ensure_update_multi is None else model.ensure_update_multi,
        )

        auto_echo = (
            msg_type == "interactive"
            and self._echo_hooks is not None
            and not bool((call_context or {}).get("echo_registered"))
        )
        eff_uuid = model.uuid or (f"uoa_{uuid.uuid4().hex[:24]}" if auto_echo else None)

        def _extract_echo_fp(raw_content: str) -> str:
            try:
                parsed_c = json.loads(raw_content)
                if isinstance(parsed_c, Mapping):
                    return compute_stand_in_card_fingerprint(card=parsed_c) or ""
            except Exception:
                pass
            return ""

        def _is_uncertain_err(err: BaseException) -> bool:
            if isinstance(err, UserOpenApiServiceError):
                return bool(
                    err.uncertain
                    or err.code in ("USER_OPEN_API_INVALID_RESPONSE", "USER_OPEN_API_ERROR")
                    or (err.upstream_http_status is not None and (err.upstream_http_status >= 500 or err.upstream_http_status == 408))
                )
            if isinstance(err, UserOpenApiError):
                return bool(
                    err.error_code == "USER_OPEN_API_INVALID_RESPONSE"
                    or err.code in (-1, 2200, 230049, 500, 502, 503, 504)
                    or (err.http_status is not None and (err.http_status >= 500 or err.http_status == 408))
                )
            return isinstance(err, (TimeoutError, OSError, requests.RequestException))

        def _do(uat: str, secrets: Sequence[str]) -> dict[str, Any]:
            echo_id: Optional[int] = None
            if auto_echo and self._echo_hooks is not None:
                echo_chat = str((call_context or {}).get("numeric_chat_id") or "").strip() or "*"
                override_fp = str((call_context or {}).get("echo_fingerprint") or "").strip()
                echo_fp = override_fp or _extract_echo_fp(content)
                echo_id = self._echo_hooks[0](echo_chat, eff_uuid or "", echo_fp, True)
            try:
                try:
                    resp = self.transport.reply_message(
                        resolved.base_url,
                        uat,
                        message_id,
                        msg_type=msg_type,
                        content=content,
                        reply_in_thread=model.reply_in_thread,
                        uuid_str=eff_uuid,
                        secrets=secrets,
                    )
                except Exception as err:
                    if msg_type == "interactive" and _is_invalid_card_image_key_error(err):
                        stripped = _strip_images_from_serialized_card(content)
                        if stripped:
                            resp = self.transport.reply_message(
                                resolved.base_url,
                                uat,
                                message_id,
                                msg_type=msg_type,
                                content=stripped,
                                reply_in_thread=model.reply_in_thread,
                                uuid_str=eff_uuid,
                                secrets=secrets,
                            )
                        else:
                            raise
                    else:
                        raise

                reply_msg_id = str(resp.data.get("message_id") or "").strip()
                if not reply_msg_id:
                    raise UserOpenApiServiceError(
                        code="USER_OPEN_API_INVALID_RESPONSE",
                        message="Feishu returned no message_id for reply",
                        status_code=502,
                        uncertain=True,
                        log_id=resp.log_id,
                    )
                if echo_id is not None and self._echo_hooks is not None:
                    self._echo_hooks[1](echo_id, om_id=reply_msg_id, in_flight=False)
            except Exception as exc:
                if echo_id is not None and self._echo_hooks is not None:
                    if _is_uncertain_err(exc):
                        self._echo_hooks[1](echo_id, in_flight=False)
                    else:
                        self._echo_hooks[1](echo_id, remove=True)
                raise

            out: dict[str, Any] = {
                "ok": True,
                "message_id": reply_msg_id,
                "msg_type": msg_type,
                "code": resp.code,
                "msg": resp.msg,
                "bytes": nbytes,
            }
            if resp.data.get("chat_id"):
                out["chat_id"] = resp.data["chat_id"]
            if resp.data.get("thread_id"):
                out["thread_id"] = resp.data["thread_id"]
            if resp.log_id:
                out["log_id"] = resp.log_id
            self._emit_delivery({
                "action": "reply",
                "target_message_id": message_id,
                "reply_in_thread": model.reply_in_thread,
                "message_id": reply_msg_id,
                "chat_id": resp.data.get("chat_id"),
                "thread_id": resp.data.get("thread_id"),
                "context": dict(call_context or {}),
            })
            return out

        return self._with_valid_uat(resolved, _do)

    def patch(
        self,
        message_id: str,
        raw_input: Mapping[str, Any],
        *,
        call_context: Optional[Mapping[str, Any]] = None,
    ) -> dict[str, Any]:
        resolved = self._require_enabled_config()
        model = UserOpenApiPatchIn.model_validate(raw_input)
        _, content, nbytes = self._prepare_message_body(
            msg_type="interactive",
            card=model.card,
            preset=model.preset,
            content=model.content,
            ensure_update_multi=True if model.ensure_update_multi is None else model.ensure_update_multi,
        )

        def _throttled() -> dict[str, Any]:
            def _do(uat: str, secrets: Sequence[str]) -> dict[str, Any]:
                try:
                    resp = self.transport.patch_message(resolved.base_url, uat, message_id, content, secrets)
                except Exception as err:
                    if _is_invalid_card_image_key_error(err):
                        stripped = _strip_images_from_serialized_card(content)
                        if stripped:
                            resp = self.transport.patch_message(resolved.base_url, uat, message_id, stripped, secrets)
                        else:
                            raise
                    else:
                        raise
                out: dict[str, Any] = {
                    "ok": True,
                    "message_id": message_id,
                    "msg_type": "interactive",
                    "code": resp.code,
                    "msg": resp.msg,
                    "bytes": nbytes,
                }
                if resp.log_id:
                    out["log_id"] = resp.log_id
                self._emit_delivery({
                    "action": "patch",
                    "message_id": message_id,
                    "context": dict(call_context or {}),
                })
                return out

            return self._with_valid_uat(resolved, _do)

        return self._enqueue_patch(message_id, _throttled)

    def recall(self, message_id: str) -> dict[str, Any]:
        resolved = self._require_enabled_config()

        def _do(uat: str, secrets: Sequence[str]) -> dict[str, Any]:
            resp = self.transport.delete_message(resolved.base_url, uat, message_id, secrets)
            out: dict[str, Any] = {
                "ok": True,
                "message_id": message_id,
                "code": resp.code,
                "msg": resp.msg,
            }
            if resp.log_id:
                out["log_id"] = resp.log_id
            return out

        return self._with_valid_uat(resolved, _do)

    # ---- Dual-Track Streaming (CardKit + UAT PATCH Fallback) ----

    def start_stream(
        self,
        raw_input: Mapping[str, Any],
        *,
        call_context: Optional[Mapping[str, Any]] = None,
    ) -> dict[str, Any]:
        resolved = self._require_enabled_config()
        model = UserOpenApiStreamStartIn.model_validate(raw_input)
        stream_id = f"uos_{uuid.uuid4().hex[:24]}"
        has_app_creds = bool(resolved.app_id and resolved.app_secret)
        want_cardkit = model.mode == "cardkit" or (model.mode == "auto" and has_app_creds)

        target = {
            "receive_id_type": model.receive_id_type,
            "receive_id": model.receive_id,
            "reply_to_message_id": model.reply_to_message_id,
            "reply_in_thread": model.reply_in_thread,
        }

        has_inline_chunks = bool(model.chunks and len(model.chunks) > 0)
        finalize_immediately = (not has_inline_chunks) and bool(model.finalize)

        fallback_used = False
        fallback_reason: Optional[str] = None
        previous_message_id: Optional[str] = None
        previous_card_id: Optional[str] = None
        previous_recall: Optional[dict[str, Any]] = None
        log_id: Optional[str] = None
        state: Optional[_StreamState] = None

        if want_cardkit:
            try:
                tat = self._get_tenant_access_token(resolved)
                cardkit_json = json.dumps(
                    {
                        "schema": "2.0",
                        "config": {"streaming_mode": True, "update_multi": True, "width_mode": "fill"},
                        "header": {
                            "title": {"tag": "plain_text", "content": model.title},
                            "template": model.header_template or "blue",
                        },
                        "body": {
                            "direction": "vertical",
                            "elements": [
                                {"tag": "markdown", "element_id": model.element_id, "content": model.initial_content}
                            ],
                        },
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                tat_secrets = (*resolved.secrets, tat)
                created = self.transport.create_cardkit_card(
                    resolved.base_url, tat, cardkit_json, tat_secrets
                )
                card_id = str(created.data.get("card_id") or "").strip()
                if not card_id:
                    raise UserOpenApiServiceError(
                        code="USER_OPEN_API_INVALID_RESPONSE",
                        message="Feishu returned no card_id",
                        status_code=502,
                        uncertain=True,
                        log_id=created.log_id,
                    )
                cardkit_fp = compute_stand_in_card_fingerprint(card=json.loads(cardkit_json)) or ""
                ck_ctx = dict(call_context or {})
                if cardkit_fp and not ck_ctx.get("echo_fingerprint"):
                    ck_ctx["echo_fingerprint"] = cardkit_fp
                sent = self._send_stream_card_envelope(
                    target, {"kind": "card_id", "card_id": card_id}, model.uuid, ck_ctx
                )
                log_id = sent.get("log_id") or created.log_id
                state = _StreamState(
                    stream_id=stream_id,
                    mode="cardkit",
                    message_id=sent["message_id"],
                    card_id=card_id,
                    element_id=model.element_id,
                    title=model.title,
                    target=target,
                    fallback_on_cardkit_error=model.fallback_on_cardkit_error,
                    created_at=self._now_ms(),
                    sequence=1,
                    last_content=model.initial_content,
                )
                self._register_stream(state)
            except Exception as err:
                err_secrets = (*resolved.secrets, tat) if "tat" in locals() and tat else resolved.secrets
                if not model.fallback_on_cardkit_error:
                    raise self._map_error(err, err_secrets) from err
                fallback_used = True
                fallback_reason = redact_secrets(str(err), err_secrets)

        if state is None:
            init_card = build_progress_card({
                "kind": "progress",
                "status": "done" if finalize_immediately else "running",
                "title": model.title,
                "summary": model.initial_content,
            })
            sent = self._send_stream_card_envelope(
                target, {"kind": "raw", "card": init_card}, model.uuid, call_context
            )
            log_id = sent.get("log_id")
            state = _StreamState(
                stream_id=stream_id,
                mode="patch",
                message_id=sent["message_id"],
                element_id=model.element_id,
                title=model.title,
                target=target,
                fallback_on_cardkit_error=model.fallback_on_cardkit_error,
                created_at=self._now_ms(),
                sequence=1,
                last_content=model.initial_content,
                finalized=finalize_immediately,
            )
            if finalize_immediately:
                self._mark_stream_finalized(stream_id)
            else:
                self._register_stream(state)

        if finalize_immediately and state.mode == "cardkit" and state.card_id:
            state.finalizing = True
            tat = ""
            try:
                tat = self._get_tenant_access_token(resolved)
                tat_secrets = (*resolved.secrets, tat)
                state.sequence += 1
                closed = self.transport.update_cardkit_settings(
                    resolved.base_url,
                    tat,
                    card_id=state.card_id,
                    settings={"config": {"streaming_mode": False}},
                    sequence=state.sequence,
                    secrets=tat_secrets,
                )
                log_id = closed.log_id or log_id
                state.finalized = True
                self._mark_stream_finalized(stream_id)
            except Exception as err:
                err_secrets = (*resolved.secrets, tat) if tat else resolved.secrets
                if model.fallback_on_cardkit_error:
                    try:
                        fb = self._fallback_stream_to_patch(
                            state,
                            content=model.initial_content,
                            finalize=True,
                            status="done",
                            reason=redact_secrets(str(err), err_secrets),
                        )
                        fallback_used = True
                        fallback_reason = fb.get("fallback_reason")
                        previous_message_id = fb.get("previous_message_id")
                        previous_card_id = fb.get("previous_card_id")
                        previous_recall = fb.get("previous_recall")
                        log_id = fb.get("log_id") or log_id
                    except Exception as fb_err:
                        raise self._wrap_start_stream_failure(
                            fb_err, err_secrets, state, previous_message_id, previous_card_id, previous_recall
                        ) from fb_err
                else:
                    state.finalizing = False
                    raise self._wrap_start_stream_failure(
                        err, err_secrets, state, previous_message_id, previous_card_id, previous_recall
                    ) from err

        if has_inline_chunks:
            try:
                accumulated = ""
                chunks = model.chunks or []
                for idx, chunk in enumerate(chunks):
                    accumulated = f"{accumulated}{chunk}" if accumulated else chunk
                    is_last = idx == len(chunks) - 1
                    if idx > 0 and model.chunk_delay_ms:
                        self._sleep(model.chunk_delay_ms / 1000.0)
                    updated = self.update_stream(
                        stream_id,
                        {
                            "content": accumulated,
                            "finalize": (True if model.finalize is None else model.finalize) if is_last else False,
                        },
                    )
                    log_id = updated.get("log_id") or log_id
                    if updated.get("fallback_used"):
                        fallback_used = True
                        fallback_reason = updated.get("fallback_reason") or fallback_reason
                        previous_message_id = updated.get("previous_message_id") or previous_message_id
                        previous_card_id = updated.get("previous_card_id") or previous_card_id
                        previous_recall = updated.get("previous_recall") or previous_recall
            except Exception as err:
                raise self._wrap_start_stream_failure(
                    err, resolved.secrets, state, previous_message_id, previous_card_id, previous_recall
                ) from err

        out: dict[str, Any] = {
            "ok": True,
            "stream_id": stream_id,
            "mode": state.mode,
            "fallback_used": fallback_used,
            "message_id": state.message_id,
            "element_id": state.element_id,
            "sequence": state.sequence,
            "finalized": state.finalized,
        }
        if fallback_reason:
            out["fallback_reason"] = fallback_reason
        if previous_message_id:
            out["previous_message_id"] = previous_message_id
        if previous_card_id:
            out["previous_card_id"] = previous_card_id
        if previous_recall:
            out["previous_recall"] = previous_recall
        if state.card_id:
            out["card_id"] = state.card_id
        if log_id:
            out["log_id"] = log_id
        return out

    def update_stream(self, stream_id: str, raw_input: Mapping[str, Any]) -> dict[str, Any]:
        model = UserOpenApiStreamUpdateIn.model_validate(raw_input)
        should_finalize = bool(model.finalize)

        # 在获取 state.lock 之前，在 _streams_lock + 同一把 FileLock 内原子完成读盘同步、终态校验、
        # 置 finalizing=True 与落盘，消除跨进程竞态与非 FIFO 线程锁抢跑！
        self.data_dir.mkdir(parents=True, exist_ok=True)
        with self._streams_lock:
            with FileLock(self._streams_lock_path):
                self._sync_streams_from_disk_unlocked(already_locked=True)
                state = self._streams.get(stream_id)
                if state is None:
                    already_finalized = stream_id in self._finalized_streams
                else:
                    if state.finalizing or state.finalized:
                        raise UserOpenApiServiceError(
                            code="USER_OPEN_API_STREAM_FINALIZED",
                            message=f'stream "{stream_id}" is already finalizing or finalized',
                            status_code=409,
                        )
                    if should_finalize:
                        state.finalizing = True
                        self._persist_streams_unlocked(already_locked=True)
                    already_finalized = False

        if state is None:
            self._require_enabled_config()
            if already_finalized:
                raise UserOpenApiServiceError(
                    code="USER_OPEN_API_STREAM_FINALIZED",
                    message=f'stream "{stream_id}" is already finalized',
                    status_code=409,
                )
            raise UserOpenApiServiceError(
                code="USER_OPEN_API_STREAM_NOT_FOUND",
                message=f'stream "{stream_id}" not found or expired',
                status_code=404,
            )

        with state.lock:
            if state.finalized:
                raise UserOpenApiServiceError(
                    code="USER_OPEN_API_STREAM_FINALIZED",
                    message=f'stream "{stream_id}" is already finalized',
                    status_code=409,
                )
            try:
                resolved = self._require_enabled_config()
                if model.title:
                    state.title = model.title

                if state.mode == "cardkit" and state.card_id:
                    tat = ""
                    try:
                        tat = self._get_tenant_access_token(resolved)
                        tat_secrets = (*resolved.secrets, tat)
                        seq = self._allocate_stream_sequence(state)
                        if state.mode == "patch":
                            # 另一进程已将流降级为 PATCH，直接切换至下方 PATCH 轨道继续更新！
                            raise _StreamSwitchedToPatch()
                        streamed = self.transport.stream_cardkit_content(
                            resolved.base_url,
                            tat,
                            card_id=state.card_id,
                            element_id=state.element_id,
                            content=model.content,
                            sequence=seq,
                            secrets=tat_secrets,
                        )
                        state.last_content = model.content
                        log_id = streamed.log_id
                        if should_finalize:
                            close_seq = self._allocate_stream_sequence(state)
                            closed = self.transport.update_cardkit_settings(
                                resolved.base_url,
                                tat,
                                card_id=state.card_id,
                                settings={"config": {"streaming_mode": False}},
                                sequence=close_seq,
                                secrets=tat_secrets,
                            )
                            log_id = closed.log_id or log_id
                            state.finalized = True
                            self._mark_stream_finalized(stream_id)
                        else:
                            self._save_stream_state(state)
                        out: dict[str, Any] = {
                            "ok": True,
                            "stream_id": state.stream_id,
                            "mode": state.mode,
                            "fallback_used": False,
                            "message_id": state.message_id,
                            "card_id": state.card_id,
                            "element_id": state.element_id,
                            "sequence": state.sequence,
                            "finalized": should_finalize,
                        }
                        if log_id:
                            out["log_id"] = log_id
                        return out
                    except _StreamSwitchedToPatch:
                        pass
                    except Exception as err:
                        err_secrets = (*resolved.secrets, tat) if tat else resolved.secrets
                        if not state.fallback_on_cardkit_error:
                            raise self._map_error(err, err_secrets) from err
                        return self._fallback_stream_to_patch(
                            state,
                            content=model.content,
                            finalize=should_finalize,
                            status=model.status,
                            reason=redact_secrets(str(err), err_secrets),
                        )

                self._allocate_stream_sequence(state)
                status = model.status or ("done" if should_finalize else "running")
                card = build_progress_card({
                    "kind": "progress",
                    "status": status,
                    "title": state.title,
                    "summary": model.content,
                })
                patched = self.patch(state.message_id, {"card": {"kind": "raw", "card": card}})
                state.last_content = model.content
                if should_finalize:
                    state.finalized = True
                    self._mark_stream_finalized(stream_id)
                else:
                    self._save_stream_state(state)
                out = {
                    "ok": True,
                    "stream_id": state.stream_id,
                    "mode": state.mode,
                    "fallback_used": False,
                    "message_id": state.message_id,
                    "element_id": state.element_id,
                    "sequence": state.sequence,
                    "finalized": should_finalize,
                }
                if patched.get("log_id"):
                    out["log_id"] = patched["log_id"]
                return out
            except Exception:
                if should_finalize and not state.finalized:
                    with self._streams_lock:
                        state.finalizing = False
                        self._persist_streams_unlocked()
                raise

    def _send_stream_card_envelope(
        self,
        target: Mapping[str, Any],
        card_payload: dict[str, Any],
        uuid_str: Optional[str],
        call_context: Optional[Mapping[str, Any]],
    ) -> dict[str, Any]:
        if target.get("reply_to_message_id"):
            body: dict[str, Any] = {"card": card_payload}
            if target.get("reply_in_thread") is not None:
                body["reply_in_thread"] = target["reply_in_thread"]
            if uuid_str:
                body["uuid"] = uuid_str
            return self.reply(str(target["reply_to_message_id"]), body, call_context=call_context)
        body = {"receive_id_type": target.get("receive_id_type", "self"), "card": card_payload}
        if target.get("receive_id"):
            body["receive_id"] = target["receive_id"]
        if uuid_str:
            body["uuid"] = uuid_str
        return self.send(body, call_context=call_context)

    def _attempt_recall(self, message_id: str) -> dict[str, Any]:
        try:
            res = self.recall(message_id)
            out: dict[str, Any] = {"attempted": True, "ok": True, "code": res["code"], "msg": res["msg"]}
            if res.get("log_id"):
                out["log_id"] = res["log_id"]
            return out
        except Exception as err:
            diag = self._error_diagnostics(err)
            out = {"attempted": True, "ok": False, "msg": diag["msg"]}
            if diag.get("code") is not None:
                out["code"] = diag["code"]
            if diag.get("log_id"):
                out["log_id"] = diag["log_id"]
            return out

    def _fallback_stream_to_patch(
        self,
        state: _StreamState,
        *,
        content: str,
        finalize: bool,
        status: Optional[str],
        reason: str,
    ) -> dict[str, Any]:
        prev_msg_id = state.message_id
        prev_card_id = state.card_id
        prev_recall = self._attempt_recall(prev_msg_id) if prev_msg_id else None

        card = build_progress_card({
            "kind": "progress",
            "status": status or ("done" if finalize else "running"),
            "title": state.title,
            "summary": content,
        })
        try:
            resent = self._send_stream_card_envelope(state.target, {"kind": "raw", "card": card}, None, None)
        except Exception as send_err:
            mapped = self._map_error(send_err, self.resolved_config().secrets)
            fb_details: dict[str, Any] = dict(mapped.details or {})
            if prev_msg_id:
                fb_details["previous_message_id"] = prev_msg_id
            if prev_card_id:
                fb_details["previous_card_id"] = prev_card_id
            if prev_recall:
                fb_details["previous_recall"] = prev_recall
            raise UserOpenApiServiceError(
                code=mapped.code,
                message=mapped.message,
                status_code=mapped.status_code,
                recoverable=mapped.recoverable,
                upstream_code=mapped.upstream_code,
                upstream_http_status=mapped.upstream_http_status,
                uncertain=mapped.uncertain,
                log_id=mapped.log_id,
                details=fb_details,
            ) from send_err
        state.mode = "patch"
        state.message_id = resent["message_id"]
        state.card_id = None
        state.sequence += 1
        state.last_content = content
        state.finalized = finalize
        if finalize:
            self._mark_stream_finalized(state.stream_id)
        else:
            self._save_stream_state(state)
        out: dict[str, Any] = {
            "ok": True,
            "stream_id": state.stream_id,
            "mode": "patch",
            "fallback_used": True,
            "fallback_reason": reason,
            "message_id": state.message_id,
            "element_id": state.element_id,
            "sequence": state.sequence,
            "finalized": finalize,
        }
        if prev_msg_id:
            out["previous_message_id"] = prev_msg_id
        if prev_card_id:
            out["previous_card_id"] = prev_card_id
        if prev_recall:
            out["previous_recall"] = prev_recall
        if resent.get("log_id"):
            out["log_id"] = resent["log_id"]
        return out

    def _wrap_start_stream_failure(
        self,
        err: BaseException,
        secrets: Sequence[str],
        state: _StreamState,
        prev_msg_id: Optional[str],
        prev_card_id: Optional[str],
        prev_recall: Optional[dict[str, Any]],
    ) -> UserOpenApiServiceError:
        mapped = self._map_error(err, secrets)
        details: dict[str, Any] = dict(mapped.details or {})
        eff_prev_msg_id = prev_msg_id or details.get("previous_message_id")
        eff_prev_card_id = prev_card_id or details.get("previous_card_id")
        eff_prev_recall = prev_recall or details.get("previous_recall")
        cur_msg_id = state.message_id or None
        already_recalled_cur = bool(cur_msg_id and eff_prev_msg_id == cur_msg_id and eff_prev_recall)
        cleanup = None if already_recalled_cur else (self._attempt_recall(cur_msg_id) if cur_msg_id else None)
        if (cleanup and cleanup.get("ok")) or (already_recalled_cur and isinstance(eff_prev_recall, Mapping) and eff_prev_recall.get("ok")):
            with self._streams_lock:
                self._streams.pop(state.stream_id, None)
                self._persist_streams_unlocked()
        details["stream_id"] = state.stream_id
        if cur_msg_id:
            details["message_id"] = cur_msg_id
        if state.card_id:
            details["card_id"] = state.card_id
        if cleanup:
            details["cleanup"] = cleanup
        if eff_prev_msg_id:
            details["previous_message_id"] = eff_prev_msg_id
        if eff_prev_card_id:
            details["previous_card_id"] = eff_prev_card_id
        if eff_prev_recall:
            details["previous_recall"] = eff_prev_recall
        return UserOpenApiServiceError(
            code=mapped.code,
            message=mapped.message,
            status_code=mapped.status_code,
            recoverable=mapped.recoverable,
            upstream_code=mapped.upstream_code,
            upstream_http_status=mapped.upstream_http_status,
            uncertain=mapped.uncertain,
            log_id=mapped.log_id,
            details=details,
        )

    def _serialize_stream_state(self, st: _StreamState) -> dict[str, Any]:
        return {
            "stream_id": st.stream_id,
            "mode": st.mode,
            "message_id": st.message_id,
            "card_id": st.card_id,
            "element_id": st.element_id,
            "title": st.title,
            "target": st.target,
            "fallback_on_cardkit_error": st.fallback_on_cardkit_error,
            "created_at": st.created_at,
            "sequence": st.sequence,
            "last_content": st.last_content,
            "finalizing": st.finalizing,
            "finalized": st.finalized,
        }

    def _sync_streams_from_disk_unlocked(self, *, already_locked: bool = False) -> None:
        if not self._streams_path.exists():
            return
        try:
            if already_locked:
                parsed = json.loads(self._streams_path.read_text(encoding="utf-8"))
            else:
                self.data_dir.mkdir(parents=True, exist_ok=True)
                with FileLock(self._streams_lock_path):
                    if not self._streams_path.exists():
                        return
                    parsed = json.loads(self._streams_path.read_text(encoding="utf-8"))
        except Exception:
            return
        if not isinstance(parsed, dict):
            return
        cutoff = self._now_ms() - STREAM_TTL_MS
        raw_fin = parsed.get("finalized")
        if isinstance(raw_fin, dict):
            for sid, ts in raw_fin.items():
                if isinstance(sid, str) and isinstance(ts, int):
                    self._finalized_streams[sid] = ts
                    self._streams.pop(sid, None)
            while len(self._finalized_streams) > MAX_FINALIZED_STREAMS:
                self._finalized_streams.popitem(last=False)
        raw_active = parsed.get("active")
        if isinstance(raw_active, dict):
            for sid, item in raw_active.items():
                if not isinstance(sid, str) or not isinstance(item, dict):
                    continue
                if sid in self._finalized_streams:
                    continue
                created_at = int(item.get("created_at") or 0)
                if created_at and created_at < cutoff:
                    continue
                existing = self._streams.get(sid)
                if existing is not None:
                    disk_seq = int(item.get("sequence") or existing.sequence)
                    disk_mode = str(item.get("mode") or existing.mode)
                    downgraded_to_patch = existing.mode == "cardkit" and disk_mode == "patch"
                    if downgraded_to_patch or disk_seq > existing.sequence:
                        existing.sequence = max(existing.sequence, disk_seq)
                        existing.mode = disk_mode
                        existing.message_id = str(item.get("message_id") or existing.message_id)
                        existing.card_id = None if disk_mode == "patch" else item.get("card_id")
                        existing.title = str(item.get("title") or existing.title)
                        existing.last_content = str(item.get("last_content") or existing.last_content)
                    if not existing.lock.locked() and disk_seq >= existing.sequence:
                        existing.finalizing = bool(item.get("finalizing"))
                    elif item.get("finalizing"):
                        existing.finalizing = True
                    if item.get("finalized"):
                        existing.finalized = True
                else:
                    self._streams[sid] = _StreamState(
                        stream_id=sid,
                        mode=str(item.get("mode") or "patch"),
                        message_id=str(item.get("message_id") or ""),
                        card_id=item.get("card_id"),
                        element_id=str(item.get("element_id") or "stream_markdown"),
                        title=str(item.get("title") or "实时输出"),
                        target=dict(item.get("target") or {}),
                        fallback_on_cardkit_error=bool(item.get("fallback_on_cardkit_error", True)),
                        created_at=created_at or self._now_ms(),
                        sequence=int(item.get("sequence") or 1),
                        last_content=str(item.get("last_content") or ""),
                        finalizing=bool(item.get("finalizing", False)),
                        finalized=bool(item.get("finalized", False)),
                    )

    def _persist_streams_unlocked(self, *, already_locked: bool = False) -> None:
        def _write() -> None:
            disk_active: dict[str, Any] = {}
            disk_fin: dict[str, int] = {}
            if self._streams_path.exists():
                try:
                    old = json.loads(self._streams_path.read_text(encoding="utf-8"))
                    if isinstance(old, dict):
                        if isinstance(old.get("active"), dict):
                            disk_active.update(old["active"])
                        if isinstance(old.get("finalized"), dict):
                            for k, v in old["finalized"].items():
                                if isinstance(k, str) and isinstance(v, int):
                                    disk_fin[k] = v
                except Exception:
                    pass
            cutoff = self._now_ms() - STREAM_TTL_MS
            for sid, ts in self._finalized_streams.items():
                disk_fin[sid] = ts
                disk_active.pop(sid, None)
            for sid, st in self._streams.items():
                if sid in disk_fin:
                    continue
                disk_item = disk_active.get(sid)
                if isinstance(disk_item, dict):
                    disk_seq = int(disk_item.get("sequence") or 0)
                    disk_mode = str(disk_item.get("mode") or st.mode)
                    disk_is_newer = (
                        (st.mode == "cardkit" and disk_mode == "patch")
                        or disk_seq > st.sequence
                    )
                    if disk_is_newer:
                        # 保留磁盘较新状态并回写同步本地内存，避免无关流落盘回滚另一进程已推进/降级的流
                        st.sequence = max(st.sequence, disk_seq)
                        st.mode = disk_mode
                        st.message_id = str(disk_item.get("message_id") or st.message_id)
                        st.card_id = None if disk_mode == "patch" else disk_item.get("card_id")
                        st.title = str(disk_item.get("title") or st.title)
                        st.last_content = str(disk_item.get("last_content") or st.last_content)
                        if not st.lock.locked():
                            st.finalizing = bool(disk_item.get("finalizing"))
                        if disk_item.get("finalized"):
                            st.finalized = True
                        continue
                disk_active[sid] = self._serialize_stream_state(st)
            # prune expired active entries
            disk_active = {
                k: v
                for k, v in disk_active.items()
                if isinstance(v, dict) and int(v.get("created_at") or 0) >= cutoff
            }
            while len(disk_active) > MAX_ACTIVE_STREAMS:
                oldest_k = next(iter(disk_active))
                disk_active.pop(oldest_k, None)
            while len(disk_fin) > MAX_FINALIZED_STREAMS:
                oldest_f = next(iter(disk_fin))
                disk_fin.pop(oldest_f, None)
            tmp = self.data_dir / f"user_openapi_streams.{os.getpid()}.{uuid.uuid4().hex}.tmp"
            fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(
                    json.dumps({"active": disk_active, "finalized": disk_fin}, ensure_ascii=False, indent=2) + "\n"
                )
            os.replace(str(tmp), str(self._streams_path))
            try:
                os.chmod(str(self._streams_path), 0o600)
            except OSError:
                pass

        try:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            if already_locked:
                _write()
            else:
                with FileLock(self._streams_lock_path):
                    _write()
        except Exception:
            pass

    def _allocate_stream_sequence(self, state: _StreamState) -> int:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        with self._streams_lock:
            with FileLock(self._streams_lock_path):
                self._sync_streams_from_disk_unlocked(already_locked=True)
                state.sequence += 1
                self._streams[state.stream_id] = state
                self._persist_streams_unlocked(already_locked=True)
                return state.sequence

    def _save_stream_state(self, state: _StreamState) -> None:
        with self._streams_lock:
            self._streams[state.stream_id] = state
            self._persist_streams_unlocked()

    def _register_stream(self, state: _StreamState) -> None:
        with self._streams_lock:
            cutoff = self._now_ms() - STREAM_TTL_MS
            for k in [sid for sid, st in self._streams.items() if st.created_at < cutoff]:
                self._streams.pop(k, None)
            while len(self._streams) >= MAX_ACTIVE_STREAMS:
                self._streams.popitem(last=False)
            self._streams[state.stream_id] = state
            self._persist_streams_unlocked()

    def _mark_stream_finalized(self, stream_id: str) -> None:
        with self._streams_lock:
            self._streams.pop(stream_id, None)
            self._finalized_streams[stream_id] = self._now_ms()
            while len(self._finalized_streams) > MAX_FINALIZED_STREAMS:
                self._finalized_streams.popitem(last=False)
            self._persist_streams_unlocked()

    # ---- Uploads ----

    def upload_image(self, raw_input: Mapping[str, Any]) -> dict[str, Any]:
        resolved = self._require_enabled_config()
        model = UserOpenApiUploadImageIn.model_validate(raw_input)
        raw_bytes = _decode_base64(model.data, "image data")

        def _do(uat: str, secrets: Sequence[str]) -> dict[str, Any]:
            resp = self.transport.upload_image(
                resolved.base_url,
                uat,
                data_bytes=raw_bytes,
                image_type=model.image_type,
                file_name=model.file_name,
                content_type=model.content_type,
                secrets=secrets,
            )
            image_key = str(resp.data.get("image_key") or "").strip()
            if not image_key:
                raise UserOpenApiServiceError(
                    code="USER_OPEN_API_INVALID_RESPONSE",
                    message="Feishu returned no image_key",
                    status_code=502,
                    log_id=resp.log_id,
                )
            out: dict[str, Any] = {
                "ok": True,
                "image_key": image_key,
                "bytes": len(raw_bytes),
                "code": resp.code,
                "msg": resp.msg,
            }
            if resp.log_id:
                out["log_id"] = resp.log_id
            return out

        return self._with_valid_uat(resolved, _do)

    def upload_file(self, raw_input: Mapping[str, Any]) -> dict[str, Any]:
        resolved = self._require_enabled_config()
        model = UserOpenApiUploadFileIn.model_validate(raw_input)
        raw_bytes = _decode_base64(model.data, "file data")

        def _do(uat: str, secrets: Sequence[str]) -> dict[str, Any]:
            resp = self.transport.upload_file(
                resolved.base_url,
                uat,
                data_bytes=raw_bytes,
                file_type=model.file_type,
                file_name=model.file_name,
                duration=model.duration,
                content_type=model.content_type,
                secrets=secrets,
            )
            file_key = str(resp.data.get("file_key") or "").strip()
            if not file_key:
                raise UserOpenApiServiceError(
                    code="USER_OPEN_API_INVALID_RESPONSE",
                    message="Feishu returned no file_key",
                    status_code=502,
                    log_id=resp.log_id,
                )
            out: dict[str, Any] = {
                "ok": True,
                "file_key": file_key,
                "bytes": len(raw_bytes),
                "code": resp.code,
                "msg": resp.msg,
            }
            if resp.log_id:
                out["log_id"] = resp.log_id
            return out

        return self._with_valid_uat(resolved, _do)

    # ---- Callbacks ----

    def sync_callback_listener(self) -> None:
        """同步回调长连接；锁外执行 client.start() 握手，确保热关闭与 stop() 毫秒级生效且无 15s 阻塞。"""
        with self._ws_sync_lock:
            self._sync_generation += 1
            gen = self._sync_generation
            resolved = self.resolved_config()
            if (
                not self._started
                or not resolved.enabled
                or not resolved.callback_listener_enabled
                or not resolved.app_id
                or not resolved.app_secret
            ):
                self._close_socket_unlocked()
                return
            secret_hash = hashlib.sha256(resolved.app_secret.encode("utf-8")).hexdigest()
            next_key = f"{resolved.base_url}|{resolved.app_id}|{secret_hash}"
            if self._socket and self._socket_key == next_key and self._socket.connected():
                return
            self._close_socket_unlocked()
            self._callback_last_error = None
            client = self._ws_client_factory(
                app_id=resolved.app_id,
                app_secret=resolved.app_secret,
                base_url=resolved.base_url,
                on_event=self.record_callback_event,
                on_error=lambda err: setattr(
                    self, "_callback_last_error", redact_secrets(str(err), resolved.secrets)
                ),
                on_reconnected=lambda: setattr(self, "_callback_last_error", None),
                secrets=resolved.secrets,
                ack_timeout_s=self._callback_ack_timeout_s,
            )
            self._connecting_sockets.add(client)

        try:
            client.start()
        except Exception as exc:
            with self._ws_sync_lock:
                self._connecting_sockets.discard(client)
                if gen == self._sync_generation:
                    self._callback_last_error = redact_secrets(str(exc), resolved.secrets)
            try:
                client.close()
            except Exception:
                pass
            return

        should_close = False
        with self._ws_sync_lock:
            self._connecting_sockets.discard(client)
            if not self._started or gen != self._sync_generation:
                should_close = True
            else:
                self._socket = client
                self._socket_key = next_key
        if should_close:
            try:
                client.close()
            except Exception:
                pass

    def _close_socket_unlocked(self) -> None:
        if self._socket is not None:
            try:
                self._socket.close()
            except Exception:
                pass
            self._socket = None
            self._socket_key = None
        for pending in list(self._connecting_sockets):
            try:
                pending.close()
            except Exception:
                pass
        self._connecting_sockets.clear()

    def record_callback_event(self, raw_event: Mapping[str, Any]) -> dict[str, Any]:
        """去重、持久化并广播 card.action.trigger 事件；同步占锁防并发首次竞态。"""
        ack_toast = {"toast": {"type": "info", "content": "已收到交互回调"}}
        header = raw_event.get("header") if isinstance(raw_event.get("header"), Mapping) else {}
        event_id = raw_event.get("event_id") or header.get("event_id")
        event_id = str(event_id).strip() if isinstance(event_id, str) and event_id.strip() else None

        ctx = raw_event.get("context") if isinstance(raw_event.get("context"), Mapping) else {}
        op = raw_event.get("operator") if isinstance(raw_event.get("operator"), Mapping) else {}
        act = raw_event.get("action") if isinstance(raw_event.get("action"), Mapping) else {}
        in_flight_key = event_id or "|".join([
            str(ctx.get("open_message_id") or ""),
            str(op.get("open_id") or ""),
            str(act.get("name") or ""),
            str(act.get("tag") or ""),
        ])

        with self._callbacks_mem_lock:
            self._load_callbacks_unlocked()
            if event_id and event_id in self._seen_callback_event_ids:
                return ack_toast
            if in_flight_key in self._callback_in_flight:
                return ack_toast
            self._callback_in_flight.add(in_flight_key)

        try:
            event: dict[str, Any] = {
                "id": f"cb_{uuid.uuid4().hex}",
                "received_at": self._now_ms(),
            }
            if event_id:
                event["event_id"] = event_id
            if op.get("open_id"):
                event["operator_open_id"] = str(op["open_id"])
            if ctx.get("open_message_id"):
                event["open_message_id"] = str(ctx["open_message_id"])
            if ctx.get("open_chat_id"):
                event["open_chat_id"] = str(ctx["open_chat_id"])
            if raw_event.get("token"):
                event["token"] = str(raw_event["token"])
            if act.get("tag"):
                event["action_tag"] = str(act["tag"])
            if "value" in act and act["value"] is not None:
                event["action_value"] = act["value"]
            if isinstance(act.get("form_value"), Mapping):
                event["form_value"] = dict(act["form_value"])

            with self._callbacks_mem_lock:
                if event_id:
                    self._seen_callback_event_ids[event_id] = None
                    while len(self._seen_callback_event_ids) > CALLBACK_SEEN_ID_LIMIT:
                        self._seen_callback_event_ids.popitem(last=False)
                self._callback_events.insert(0, event)
                if len(self._callback_events) > CALLBACK_EVENT_LIMIT:
                    self._callback_events = self._callback_events[:CALLBACK_EVENT_LIMIT]
                snapshot = list(self._callback_events)

            if self._on_callback_event:
                try:
                    self._on_callback_event(event)
                except Exception as exc:
                    self.log.warning(f"on_callback_event listener threw: {exc}")

            self._persist_callbacks()
            return ack_toast
        finally:
            with self._callbacks_mem_lock:
                self._callback_in_flight.discard(in_flight_key)

    def list_callbacks(self, limit: int = 50) -> dict[str, Any]:
        self._load_callbacks()
        resolved = self.resolved_config()
        capped = max(1, min(int(limit), CALLBACK_EVENT_LIMIT))
        with self._callbacks_mem_lock:
            items = list(self._callback_events[:capped])
        out: dict[str, Any] = {
            "connected": bool(self._socket and self._socket.connected()),
            "enabled": resolved.callback_listener_enabled,
            "items": items,
        }
        if self._callback_last_error:
            out["last_error"] = self._callback_last_error
        return out

    def reply_to_callback(self, raw_input: Mapping[str, Any]) -> dict[str, Any]:
        resolved = self._require_enabled_config()
        model = UserOpenApiCallbackReplyIn.model_validate(raw_input)
        if model.token:
            tat = self._get_tenant_access_token(resolved)
            tat_secrets = (*resolved.secrets, tat)
            _, content, _ = self._prepare_message_body(
                msg_type="interactive",
                card=model.card,
                preset=model.preset,
                content=model.content,
                ensure_update_multi=True if model.ensure_update_multi is None else model.ensure_update_multi,
            )
            try:
                resp = self.transport.delay_update_card(
                    resolved.base_url,
                    tat,
                    token=model.token,
                    card=json.loads(content),
                    secrets=tat_secrets,
                )
            except Exception as err:
                raise self._map_error(err, tat_secrets) from err
            out: dict[str, Any] = {"ok": True, "via": "token", "code": resp.code, "msg": resp.msg}
            if model.message_id:
                out["message_id"] = model.message_id
            if resp.log_id:
                out["log_id"] = resp.log_id
            return out

        patched = self.patch(
            model.message_id or "",
            {
                **({"card": model.card} if model.card is not None else {}),
                **({"preset": model.preset} if model.preset is not None else {}),
                **({"content": model.content} if model.content is not None else {}),
                **({"ensure_update_multi": model.ensure_update_multi} if model.ensure_update_multi is not None else {}),
            },
        )
        out = {
            "ok": True,
            "via": "patch",
            "message_id": patched["message_id"],
            "code": patched["code"],
            "msg": patched["msg"],
        }
        if patched.get("log_id"):
            out["log_id"] = patched["log_id"]
        return out

    def _load_callbacks(self) -> None:
        with self._callbacks_mem_lock:
            self._load_callbacks_unlocked()

    def _load_callbacks_unlocked(self) -> None:
        if self._callbacks_loaded:
            return
        self._callbacks_loaded = True
        if not self._callbacks_path.exists():
            return
        try:
            parsed = json.loads(self._callbacks_path.read_text(encoding="utf-8"))
            if isinstance(parsed, list):
                self._callback_events = [x for x in parsed[:CALLBACK_EVENT_LIMIT] if isinstance(x, dict)]
                for item in self._callback_events:
                    eid = item.get("event_id")
                    if isinstance(eid, str) and eid:
                        self._seen_callback_event_ids[eid] = None
        except Exception:
            pass

    def _persist_callbacks(self, snapshot: Optional[list[dict[str, Any]]] = None) -> None:
        try:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            with self._callbacks_persist_lock:
                if snapshot is None:
                    with self._callbacks_mem_lock:
                        latest = list(self._callback_events)
                else:
                    latest = snapshot
                with FileLock(self._callbacks_lock_path):
                    tmp = self.data_dir / f"user_openapi_callbacks.{os.getpid()}.{uuid.uuid4().hex}.tmp"
                    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                    with os.fdopen(fd, "w", encoding="utf-8") as fh:
                        fh.write(json.dumps(latest, ensure_ascii=False, indent=2) + "\n")
                    os.replace(str(tmp), str(self._callbacks_path))
                    try:
                        os.chmod(str(self._callbacks_path), 0o600)
                    except OSError:
                        pass
        except Exception:
            pass

    # ---- 4 Real Boundary Probes ----

    def probe(self, raw_input: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
        self._require_enabled_config()
        model = UserOpenApiProbeIn.model_validate(raw_input or {})
        results: list[dict[str, Any]] = []
        for kind in model.probes:
            if kind == "self_card":
                results.append(self._run_self_card_probe(model))
            elif kind == "group_without_bot":
                results.append(self._run_group_without_bot_probe(model))
            elif kind == "callback_route":
                results.append(self._run_callback_route_probe(model))
            elif kind == "cardkit_stream":
                results.append(self._run_cardkit_stream_probe(model))

        passed = sum(1 for r in results if r["status"] == "passed")
        skipped = sum(1 for r in results if r["status"] == "skipped")
        failed = sum(1 for r in results if r["status"] == "failed")
        cleanup_failed = sum(1 for r in results if r["cleanup_status"] == "failed")

        if failed > 0:
            overall = "failed"
        elif passed == 0 and skipped > 0:
            overall = "skipped"
        elif skipped > 0:
            overall = "partial"
        else:
            overall = "passed"
        ok = failed == 0 and cleanup_failed == 0 and skipped == 0 and passed > 0
        return {
            "ok": ok,
            "status": overall,
            "summary": {
                "passed": passed,
                "skipped": skipped,
                "failed": failed,
                "cleanup_failed": cleanup_failed,
            },
            "ran_at": self._now_ms(),
            "results": results,
        }

    def _run_probe_cleanup(
        self,
        requested: bool,
        message_id: Optional[str],
        existing_cleanup: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        if not requested:
            return {"cleaned_up": False, "cleanup_status": "not_requested"}
        if existing_cleanup is not None:
            if existing_cleanup.get("ok"):
                return {"cleaned_up": True, "cleanup_status": "cleaned"}
            return {
                "cleaned_up": False,
                "cleanup_status": "failed",
                "cleanup_error": str(existing_cleanup.get("msg") or "cleanup recall failed"),
            }
        if not message_id:
            return {"cleaned_up": False, "cleanup_status": "not_requested"}
        rec = self._attempt_recall(message_id)
        if rec.get("ok"):
            return {"cleaned_up": True, "cleanup_status": "cleaned"}
        return {
            "cleaned_up": False,
            "cleanup_status": "failed",
            "cleanup_error": str(rec.get("msg") or "cleanup recall failed"),
        }

    def _run_self_card_probe(self, model: UserOpenApiProbeIn) -> dict[str, Any]:
        msg_id: Optional[str] = None
        try:
            initial = build_progress_card({
                "kind": "progress",
                "status": "running",
                "title": "LarkAgentX send_as_user 自检探针",
                "summary": "步骤 1/2：已以本人身份发送 Schema 2.0 卡片，准备执行原地 PATCH 刷新...",
                "steps": [
                    {"label": "UAT 发卡到本人单聊", "status": "done"},
                    {"label": "UAT PATCH 原地更新", "status": "running"},
                ],
            })
            sent = self.send({
                "receive_id_type": "self",
                "card": {"kind": "raw", "card": initial},
                "uuid": f"probe_self_{uuid.uuid4().hex[:24]}",
            })
            msg_id = sent["message_id"]
            updated = build_progress_card({
                "kind": "progress",
                "status": "done",
                "title": "LarkAgentX send_as_user 自检探针",
                "summary": "步骤 2/2：Schema 2.0 发送与原地 PATCH 刷新均已通过。",
                "steps": [
                    {"label": "UAT 发卡到本人单聊", "status": "done", "detail": msg_id},
                    {"label": "UAT PATCH 原地更新", "status": "done"},
                ],
            })
            patched = self.patch(msg_id, {"card": {"kind": "raw", "card": updated}})
            cleanup = self._run_probe_cleanup(model.cleanup, msg_id)
            passed = cleanup["cleanup_status"] != "failed"
            return {
                "probe": "self_card",
                "ok": passed,
                "status": "passed" if passed else "failed",
                "step": "patch" if passed else "cleanup",
                "message_id": msg_id,
                **cleanup,
                "code": patched["code"],
                "msg": patched["msg"] if passed else (cleanup.get("cleanup_error") or patched["msg"]),
                **({"log_id": patched.get("log_id") or sent.get("log_id")} if (patched.get("log_id") or sent.get("log_id")) else {}),
                "detail": (
                    "Sent Schema 2.0 card to self open_id and patched in place"
                    if passed
                    else f"Sent and patched card, but cleanup recall failed for {msg_id}"
                ),
            }
        except Exception as err:
            diag = self._error_diagnostics(err)
            cleanup = self._run_probe_cleanup(model.cleanup, msg_id)
            return {
                "probe": "self_card",
                "ok": False,
                "status": "failed",
                "step": "patch" if msg_id else "send",
                **({"message_id": msg_id} if msg_id else {}),
                **cleanup,
                **diag,
            }

    def _run_group_without_bot_probe(self, model: UserOpenApiProbeIn) -> dict[str, Any]:
        if not model.chat_id:
            return {
                "probe": "group_without_bot",
                "ok": False,
                "status": "skipped",
                "skipped": True,
                "step": "validate",
                "cleaned_up": False,
                "cleanup_status": "not_requested",
                "detail": "chat_id (oc_...) is required for group_without_bot probe",
            }
        msg_id: Optional[str] = None
        try:
            card = build_progress_card({
                "kind": "progress",
                "status": "done",
                "title": "LarkAgentX 群边界探针",
                "summary": f"测试 UAT send_as_user 向群 `{model.chat_id}` 直接发送卡片（验证是否需要机器人进群）。",
            })
            sent = self.send({
                "receive_id_type": "chat_id",
                "receive_id": model.chat_id,
                "card": {"kind": "raw", "card": card},
                "uuid": f"probe_grp_{uuid.uuid4().hex[:24]}",
            })
            msg_id = sent["message_id"]
            cleanup = self._run_probe_cleanup(model.cleanup, msg_id)
            passed = cleanup["cleanup_status"] != "failed"
            return {
                "probe": "group_without_bot",
                "ok": passed,
                "status": "passed" if passed else "failed",
                "step": "send" if passed else "cleanup",
                "message_id": msg_id,
                **cleanup,
                "code": sent["code"],
                "msg": sent["msg"] if passed else (cleanup.get("cleanup_error") or sent["msg"]),
                **({"log_id": sent["log_id"]} if sent.get("log_id") else {}),
                "detail": (
                    "UAT sent card to group chat without bot membership error"
                    if passed
                    else f"Sent group probe card, but cleanup recall failed for {msg_id}"
                ),
            }
        except Exception as err:
            diag = self._error_diagnostics(err)
            cleanup = self._run_probe_cleanup(model.cleanup, msg_id)
            code = diag.get("code")
            detail = (
                "Feishu rejected with 230002 (Bot/User not in chat): app bot must be in group for OpenAPI send"
                if code == 230002
                else "Feishu rejected with 230054 (external/private interop chat restriction)"
                if code == 230054
                else diag["detail"]
            )
            return {
                "probe": "group_without_bot",
                "ok": False,
                "status": "failed",
                "step": "send",
                **({"message_id": msg_id} if msg_id else {}),
                **cleanup,
                **diag,
                "detail": detail,
            }

    def _run_callback_route_probe(self, model: UserOpenApiProbeIn) -> dict[str, Any]:
        probe_token = uuid.uuid4().hex[:12]
        listener_connected = bool(self._socket and self._socket.connected())
        msg_id: Optional[str] = None
        try:
            card = build_action_card({
                "kind": "action",
                "header": {"title": "LarkAgentX 回调路由探针", "subtitle": f"probe={probe_token}", "template": "indigo"},
                "markdown": "请点击下方「验证回调按钮」，随后调用 `lark card callbacks` 检查是否收到 `card.action.trigger` 事件。",
                "buttons": [
                    {
                        "label": "验证回调按钮",
                        "type": "primary",
                        "callback_value": {"probe": "callback_route", "probe_token": probe_token, "sent_at": self._now_ms()},
                    },
                    {
                        "label": "外链按钮（A 类）",
                        "type": "default",
                        "url": "https://open.feishu.cn/document/uAjLw4CM/ukzMukzMukzM/feishu-cards/feishu-card-overview",
                    },
                ],
            })
            req: dict[str, Any] = {
                "receive_id_type": model.receive_id_type or "self",
                "card": {"kind": "raw", "card": card},
                "uuid": f"probe_cb_{probe_token}",
            }
            if model.receive_id:
                req["receive_id"] = model.receive_id
            sent = self.send(req)
            msg_id = sent["message_id"]
            cleanup = self._run_probe_cleanup(model.cleanup, msg_id)
            passed = cleanup["cleanup_status"] != "failed"
            return {
                "probe": "callback_route",
                "ok": passed,
                "status": "passed" if passed else "failed",
                "step": "send" if passed else "cleanup",
                "message_id": msg_id,
                **cleanup,
                "code": sent["code"],
                "msg": sent["msg"] if passed else (cleanup.get("cleanup_error") or sent["msg"]),
                **({"log_id": sent["log_id"]} if sent.get("log_id") else {}),
                "detail": (
                    f"Callback test card sent (probe_token={probe_token}); WS listener connected={listener_connected}"
                    if passed
                    else f"Sent callback probe card, but cleanup recall failed for {msg_id}"
                ),
            }
        except Exception as err:
            cleanup = self._run_probe_cleanup(model.cleanup, msg_id)
            return {
                "probe": "callback_route",
                "ok": False,
                "status": "failed",
                "step": "send",
                **({"message_id": msg_id} if msg_id else {}),
                **cleanup,
                **self._error_diagnostics(err),
            }

    def _run_cardkit_stream_probe(self, model: UserOpenApiProbeIn) -> dict[str, Any]:
        chunks = model.stream_chunks or [
            "第 1 段：正在测试流式输出...\n",
            "第 2 段：已收到第二批增量内容。\n",
            "第 3 段：流式输出完成。",
        ]
        msg_id: Optional[str] = None
        try:
            req: dict[str, Any] = {
                "receive_id_type": model.receive_id_type or "self",
                "mode": "auto",
                "title": "LarkAgentX 流式卡片探针",
                "initial_content": "准备流式输出...",
                "element_id": "probe_stream_md",
                "fallback_on_cardkit_error": True,
                "chunks": chunks,
                "finalize": True,
                "chunk_delay_ms": 0,
            }
            if model.receive_id:
                req["receive_id"] = model.receive_id
            res = self.start_stream(req)
            msg_id = res["message_id"]
            cleanup = self._run_probe_cleanup(model.cleanup, msg_id)
            passed = cleanup["cleanup_status"] != "failed"
            out: dict[str, Any] = {
                "probe": "cardkit_stream",
                "ok": passed,
                "status": "passed" if passed else "failed",
                "step": "stream_finalize" if passed else "cleanup",
                "message_id": msg_id,
                "mode": res["mode"],
                "fallback_used": res["fallback_used"],
                **cleanup,
                "code": 0,
                "msg": "ok" if passed else (cleanup.get("cleanup_error") or "cleanup recall failed"),
                "detail": (
                    f"CardKit failed ({res.get('fallback_reason')}); succeeded via UAT PATCH fallback"
                    if res.get("fallback_used")
                    else f"Succeeded via {res['mode']} streaming ({len(chunks)} chunks)"
                ),
            }
            for k in ("card_id", "previous_message_id", "previous_card_id", "previous_recall", "log_id"):
                if res.get(k) is not None:
                    out[k] = res[k]
            return out
        except Exception as err:
            details = err.details if isinstance(err, UserOpenApiServiceError) and err.details else {}
            err_msg_id = msg_id or (details.get("message_id") if isinstance(details.get("message_id"), str) else None)
            err_cleanup = details.get("cleanup") if isinstance(details.get("cleanup"), dict) else None
            cleanup = self._run_probe_cleanup(model.cleanup, err_msg_id, err_cleanup)
            return {
                "probe": "cardkit_stream",
                "ok": False,
                "status": "failed",
                "step": "stream",
                **({"message_id": err_msg_id} if err_msg_id else {}),
                **cleanup,
                **self._error_diagnostics(err),
            }

    # ---- Auth / Refresh / Throttling / Error Mapping ----

    def _with_valid_uat(
        self,
        resolved: ResolvedUserOpenApiConfig,
        run_fn: Callable[[str, Sequence[str]], Any],
        *,
        record_last_error: bool = True,
    ) -> Any:
        active = resolved
        uat = active.user_access_token
        near_expiry = (
            active.token_expires_at is not None
            and self._now_ms() >= active.token_expires_at - TOKEN_REFRESH_BUFFER_MS
        )
        if (not uat or near_expiry) and active.refresh_token and active.app_id and active.app_secret:
            active = self._perform_refresh(active, record_last_error=record_last_error)
            uat = active.user_access_token
        if not uat:
            raise UserOpenApiServiceError(
                code="USER_OPEN_API_MISSING_TOKEN",
                message=(
                    "No user_access_token available; configure user_access_token, "
                    "token_file, or OAuth refresh_token + app credentials"
                ),
                status_code=400,
            )

        try:
            result = run_fn(uat, active.secrets)
            if record_last_error:
                self._last_error = None
            return result
        except Exception as err:
            if (
                isinstance(err, UserOpenApiError)
                and err.code in UAT_EXPIRED_CODES
                and active.refresh_token
                and active.app_id
                and active.app_secret
            ):
                refreshed = self._perform_refresh(active, stale_token=uat, record_last_error=record_last_error)
                if refreshed.user_access_token:
                    try:
                        retried = run_fn(refreshed.user_access_token, refreshed.secrets)
                        if record_last_error:
                            self._last_error = None
                        return retried
                    except Exception as retry_err:
                        raise self._map_error(retry_err, refreshed.secrets, record_last_error=record_last_error) from retry_err
            raise self._map_error(err, active.secrets, record_last_error=record_last_error) from err

    def _perform_refresh(
        self,
        resolved: ResolvedUserOpenApiConfig,
        stale_token: Optional[str] = None,
        *,
        record_last_error: bool = True,
    ) -> ResolvedUserOpenApiConfig:
        """单飞 + 跨进程文件锁刷新 UAT，并在锁前后二次核对 stale_token 防止竞态轮换冲突。"""
        if stale_token:
            latest = self.resolved_config()
            if latest.user_access_token and latest.user_access_token != stale_token:
                return latest
        with self._refresh_lock:
            with self.store.refresh_lock():
                current = self.resolved_config()
                if stale_token and current.user_access_token and current.user_access_token != stale_token:
                    return current
                effective = (
                    current
                    if (current.app_id and current.app_secret and current.refresh_token)
                    else resolved
                )
                if not (effective.app_id and effective.app_secret and effective.refresh_token):
                    raise UserOpenApiServiceError(
                        code="USER_OPEN_API_REFRESH_UNAVAILABLE",
                        message="Refreshing user_access_token requires app_id, app_secret, and refresh_token",
                        status_code=400,
                    )
                try:
                    refreshed = self.transport.refresh_user_access_token(
                        effective.base_url,
                        app_id=effective.app_id,
                        app_secret=effective.app_secret,
                        refresh_token=effective.refresh_token,
                        secrets=effective.secrets,
                    )
                except Exception as err:
                    raise self._map_error(err, effective.secrets, record_last_error=record_last_error) from err
                expires_at = (
                    self._now_ms() + refreshed["expires_in"] * 1000
                    if refreshed.get("expires_in") is not None
                    else None
                )
                self.store.save_tokens(
                    user_access_token=refreshed["access_token"],
                    refresh_token=refreshed.get("refresh_token"),
                    expires_at=expires_at,
                    source="refreshed",
                )
                self._self_open_id_cache = None
                self.clear_open_message_id_caches()
                return self.resolved_config()

    def _get_tenant_access_token(
        self,
        resolved: ResolvedUserOpenApiConfig,
        *,
        record_last_error: bool = True,
    ) -> str:
        if not resolved.app_id or not resolved.app_secret:
            raise UserOpenApiServiceError(
                code="USER_OPEN_API_MISSING_APP_CREDENTIALS",
                message="app_id and app_secret are required for app-level OpenAPI calls",
                status_code=400,
            )
        secret_hash = hashlib.sha256(resolved.app_secret.encode("utf-8")).hexdigest()
        key = f"{resolved.base_url}|{resolved.app_id}|{secret_hash}"
        if (
            self._tat_cache is not None
            and self._tat_cache[0] == key
            and self._now_ms() < self._tat_cache[2] - TOKEN_REFRESH_BUFFER_MS
        ):
            return self._tat_cache[1]
        try:
            tat = self.transport.get_tenant_access_token(
                resolved.base_url, resolved.app_id, resolved.app_secret, resolved.secrets
            )
        except Exception as err:
            raise self._map_error(err, resolved.secrets, record_last_error=record_last_error) from err
        self._tat_cache = (key, tat["tenant_access_token"], self._now_ms() + tat["expire_seconds"] * 1000)
        return tat["tenant_access_token"]

    def _enqueue_patch(self, message_id: str, task: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        with self._patch_meta_lock:
            now_s = self._now_ms() / 1000.0
            for k in [mid for mid, ts in list(self._patch_last_sent.items()) if now_s - ts > PATCH_LAST_SENT_TTL_S]:
                if k != message_id and not self._patch_locks.get(k, threading.Lock()).locked():
                    self._patch_last_sent.pop(k, None)
                    self._patch_locks.pop(k, None)
            lock = self._patch_locks.setdefault(message_id, threading.Lock())
        with lock:
            with self._patch_meta_lock:
                last_s = self._patch_last_sent.get(message_id, 0.0)
            wait_s = PATCH_MIN_INTERVAL_S - ((self._now_ms() / 1000.0) - last_s)
            if wait_s > 0:
                self._sleep(wait_s)
            with self._patch_meta_lock:
                self._patch_last_sent[message_id] = self._now_ms() / 1000.0
            return task()

    def _map_error(
        self,
        err: BaseException,
        secrets: Sequence[str],
        *,
        record_last_error: bool = True,
    ) -> UserOpenApiServiceError:
        if isinstance(err, UserOpenApiServiceError):
            return err
        if isinstance(err, UserOpenApiError):
            clean = redact_secrets(str(err), secrets)
            if record_last_error:
                self._last_error = clean
            is_uncertain = bool(
                err.error_code == "USER_OPEN_API_INVALID_RESPONSE"
                or err.code in (-1, 2200, 230049, 500, 502, 503, 504)
                or (err.http_status is not None and (err.http_status >= 500 or err.http_status == 408))
            )
            if err.error_code == "USER_OPEN_API_INVALID_RESPONSE":
                return UserOpenApiServiceError(
                    code="USER_OPEN_API_INVALID_RESPONSE",
                    message=clean,
                    status_code=502,
                    recoverable=False,
                    upstream_code=err.code,
                    upstream_http_status=err.http_status,
                    uncertain=True,
                    log_id=err.log_id,
                )
            http_status = err.http_status if (err.http_status and 400 <= err.http_status < 500) else 502
            return UserOpenApiServiceError(
                code=f"FEISHU_OPENAPI_{err.code}",
                message=clean,
                status_code=http_status,
                recoverable=(err.code == 99991400 or err.http_status == 429),
                upstream_code=err.code,
                upstream_http_status=err.http_status,
                uncertain=is_uncertain,
                log_id=err.log_id,
            )
        clean = redact_secrets(str(err), secrets)
        if record_last_error:
            self._last_error = clean
        return UserOpenApiServiceError(
            code="USER_OPEN_API_ERROR",
            message=clean,
            status_code=502,
            uncertain=isinstance(err, (TimeoutError, OSError, requests.RequestException)),
        )

    @staticmethod
    def _error_diagnostics(err: BaseException) -> dict[str, Any]:
        if isinstance(err, UserOpenApiServiceError):
            out: dict[str, Any] = {"msg": err.message, "detail": err.message}
            if err.upstream_code is not None:
                out["code"] = err.upstream_code
            if err.log_id:
                out["log_id"] = err.log_id
            return out
        if isinstance(err, UserOpenApiError):
            out = {"code": err.code, "msg": err.msg, "detail": str(err)}
            if err.log_id:
                out["log_id"] = err.log_id
            return out
        msg = str(err)
        return {"msg": msg, "detail": msg}
