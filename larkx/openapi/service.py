"""用户态 OpenAPI（send_as_user）核心业务服务。

聚焦核心能力与飞书协议安全边界：
- fail-closed 默认关闭 + 热关闭后写接口返回 USER_OPEN_API_DISABLED
- UAT 刷新单飞锁 + 跨进程 FileLock + 二次核对 stale_token 防 refresh_token 竞态轮换
- resolve_open_message_id: UAT 230027 -> TAT 回退 + 按 (account, open_chat_id) 独立 230002 负缓存
  + token_file 哈希热变更清负缓存 + ±1000ms 单候选强制文本核验 + 并发合流 + 读错不污染写 last_error
- 单消息 <= 5 QPS (220ms) PATCH 节流 + 230099/200570 无效图不动点剥离同 uuid 单次重试
- 单轨 UAT PATCH 准流式 + 0o600 有锁跨进程 JSON 登记表（续写 / 过期清理 / 终态 409）
- self_card 自检探针 + 离线无副作用 validate
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import threading
import time
import uuid
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

from loguru import logger
from pydantic import TypeAdapter, ValidationError

from ..locks import FileLock
from ._shared import is_uncertain_card_delivery_error, write_json_atomic_0600
from .builders import (
    CardValidationError,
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
    SendAsUserCardPreset,
    UserOpenApiConfigUpdateIn,
    UserOpenApiPatchIn,
    UserOpenApiProbeIn,
    UserOpenApiReplyIn,
    UserOpenApiSendIn,
    UserOpenApiStreamStartIn,
    UserOpenApiStreamUpdateIn,
    UserOpenApiValidateIn,
)
from .transport import UserOpenApiError, UserOpenApiTransport

UAT_EXPIRED_CODES = frozenset({99991663, 99991668, 99991677})
READ_PERM_DENIED_CODES = frozenset({230027, 99991672, 99991679})

TOKEN_REFRESH_BUFFER_MS = 120_000
PATCH_MIN_INTERVAL_S = 0.22
PATCH_LAST_SENT_TTL_S = 60.0
PATCH_FUTURE_SKEW_TOLERANCE_S = 5.0
LOCK_STRIPE_COUNT = 16
OP_LOCK_TIMEOUT_S = 30.0
OM_ID_CACHE_MAX_ENTRIES = 2_000
READ_PERM_NEG_CACHE_TTL_MS = 5 * 60 * 1000
NEG_CACHE_MAX_ENTRIES = 2_000
MAX_ACTIVE_STREAMS = 256
MAX_FINALIZED_STREAMS = 512
STREAM_TTL_MS = 60 * 60 * 1000

_PRESET_ADAPTER = TypeAdapter(SendAsUserCardPreset)


class UserOpenApiServiceError(Exception):
    def __init__(
        self, *, code: str, message: str, status_code: int = 400, recoverable: bool = False,
        upstream_code: Optional[int] = None, upstream_http_status: Optional[int] = None,
        uncertain: bool = False, log_id: Optional[str] = None, details: Optional[dict[str, Any]] = None,
    ):
        super().__init__(message)
        self.code, self.message, self.status_code, self.recoverable = code, message, status_code, recoverable
        self.upstream_code, self.upstream_http_status = upstream_code, upstream_http_status
        self.uncertain, self.log_id, self.details = uncertain, log_id, details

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
            changed = changed or chg
            out_list.append(nxt)
        return out_list, changed
    if isinstance(node, Mapping):
        changed = False
        out_dict: dict[str, Any] = {}
        for k, v in node.items():
            nxt, chg = _strip_images_from_card_node(v)
            changed = changed or chg
            out_dict[k] = nxt
        return out_dict, changed
    return node, False


def _strip_images_from_serialized_card(content: str) -> Optional[str]:
    try:
        parsed = json.loads(content)
    except Exception:
        return None
    stripped, changed = _strip_images_from_card_node(parsed)
    return json.dumps(stripped, ensure_ascii=False, separators=(",", ":")) if changed else None


def _extract_echo_fingerprint(raw_content: str) -> str:
    try:
        parsed = json.loads(raw_content)
        if isinstance(parsed, Mapping):
            return compute_stand_in_card_fingerprint(card=parsed) or ""
    except Exception:
        pass
    return ""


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
                    for k in ("title", "text"):
                        if isinstance(node.get(k), str) and node[k].strip():
                            chunks.append(node[k])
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
    return re.sub(r"\s+", " ", s).strip().lower()


class UserOpenApiService:
    """账号级用户态 OpenAPI 服务（线程安全，支持跨进程刷新锁与热更新）。"""

    def __init__(
        self,
        *,
        account_id: str,
        data_dir: Path | str,
        env_config: Optional[UserOpenApiEnvConfig] = None,
        transport: Optional[UserOpenApiTransport] = None,
        now_ms_fn: Optional[Callable[[], int]] = None,
        sleep_fn: Optional[Callable[[float], None]] = None,
        resolve_self_open_id_hook: Optional[Callable[[], Optional[str]]] = None,
        echo_hooks: Optional[tuple[Callable[..., Optional[int]], Callable[..., None]]] = None,
    ):
        self.account_id = account_id
        self.data_dir = Path(data_dir)
        self.store = UserOpenApiConfigStore(self.data_dir)
        self.env_config = env_config or UserOpenApiEnvConfig()
        self.transport = transport or UserOpenApiTransport()
        self._now_ms = now_ms_fn or (lambda: int(time.time() * 1000))
        self._sleep = sleep_fn or time.sleep
        self._resolve_self_open_id_hook = resolve_self_open_id_hook
        self._echo_hooks = echo_hooks
        self.log = logger.bind(account=account_id)

        self._started = False
        self._last_error: Optional[str] = None
        self._last_seen_uat_hash: Optional[str] = None
        self._self_open_id_cache: Optional[tuple[str, str]] = None
        self._tat_cache: Optional[tuple[str, str, int]] = None
        self._refresh_lock = threading.Lock()

        # Cross-process PATCH throttle & striped per-message / per-stream operation locks
        self._patch_throttle_path = self.data_dir / "user_openapi_patch_throttle.json"
        self._patch_throttle_lock_path = self.data_dir / "user_openapi_patch_throttle.lock"
        self._patch_meta_lock = threading.Lock()
        self._patch_stripe_locks: list[threading.Lock] = [threading.Lock() for _ in range(LOCK_STRIPE_COUNT)]

        # Minimal locked cross-process UAT PATCH stream registry
        self._streams_path = self.data_dir / "user_openapi_streams.json"
        self._streams_lock_path = self.data_dir / "user_openapi_streams.lock"
        self._streams_lock = threading.Lock()
        self._stream_stripe_locks: list[threading.Lock] = [threading.Lock() for _ in range(LOCK_STRIPE_COUNT)]

        # om_... lookup caches & coalescing
        self._om_lock = threading.Lock()
        self._open_message_id_cache: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._open_message_id_in_flight: dict[str, tuple[threading.Event, list[Any]]] = {}
        self._read_perm_denied_cache: OrderedDict[str, int] = OrderedDict()
        self._tat_read_perm_denied_cache: OrderedDict[str, int] = OrderedDict()
        self._tat_group_not_in_chat_cache: OrderedDict[str, int] = OrderedDict()
        self._group_message_lookup_state: Optional[dict[str, Any]] = None

    # ---- Lifecycle ----

    def start(self) -> None:
        self._started = True

    def stop(self) -> None:
        self._started = False
        with self._om_lock:
            self._open_message_id_in_flight.clear()

    @staticmethod
    def _lock_stripe(key: str) -> int:
        return hashlib.sha256(key.encode("utf-8")).digest()[0] % LOCK_STRIPE_COUNT

    def _stripe_lock_path(self, kind: str, stripe: int) -> Path:
        return self.data_dir / f"user_openapi_{kind}_{stripe:x}.lock"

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
                message="User OpenAPI (send_as_user) is disabled; enable it in settings or set LARKX_USER_OPENAPI_ENABLED=true",
                status_code=400,
            )
        return resolved

    def is_ready(self) -> bool:
        resolved = self.resolved_config()
        if not resolved.enabled:
            return False
        return bool(resolved.user_access_token) or bool(resolved.refresh_token and resolved.app_id and resolved.app_secret)

    def status(self) -> dict[str, Any]:
        return build_status_view(self.resolved_config(), {"last_error": self._last_error, "group_message_lookup": self._group_message_lookup_state})

    def update_config(self, raw_update: Mapping[str, Any]) -> dict[str, Any]:
        if "token_file" in raw_update or "tokenFile" in raw_update:
            raise UserOpenApiServiceError(
                code="USER_OPEN_API_TOKEN_FILE_ENV_ONLY",
                message="token_file cannot be modified via API/CLI; configure LARKX_USER_OPENAPI_TOKEN_FILE in the server environment",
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
            self.store.patch(data, allowed_custom_domains=self.env_config.allowed_domains, env_domain=self.env_config.domain)
        except ValueError as exc:
            raise UserOpenApiServiceError(code="USER_OPEN_API_INVALID_DOMAIN", message=str(exc), status_code=400) from exc
        self._self_open_id_cache = None
        self._tat_cache = None
        self.clear_open_message_id_caches()
        return self.status()

    def refresh_token(self) -> dict[str, Any]:
        resolved = self._require_enabled_config()
        self._perform_refresh(resolved)
        return self.status()

    # ---- Offline Validate (zero network side effects, works when disabled) ----

    def validate(self, raw_input: Mapping[str, Any]) -> dict[str, Any]:
        def _err(mode: str, code: str, message: str) -> dict[str, Any]:
            return {
                "valid": False,
                "mode": mode,
                "fits": False,
                "bytes": 0,
                "max_bytes": CARD_OUTER_REQUEST_MAX_BYTES,
                "diagnostics": [{"severity": "error", "code": code, "message": message}],
            }

        try:
            model = UserOpenApiValidateIn.model_validate(raw_input)
        except ValidationError as exc:
            return _err("general", "USER_OPEN_API_INVALID_INPUT", str(exc.errors()[0].get("msg")))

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
                    forbid_interactive_controls=model.forbid_interactive_controls,
                    max_bytes=CARD_OUTER_REQUEST_MAX_BYTES,
                    reserve_bytes=reserve,
                )
            if model.preset is not None:
                valid_preset = _PRESET_ADAPTER.validate_python(model.preset).model_dump(exclude_none=True)
                card = build_send_as_user_card_preset(valid_preset)
            elif model.raw is not None:
                card = model.raw
            elif model.card is not None:
                c_obj = model.card.model_dump(exclude_none=True) if hasattr(model.card, "model_dump") else dict(model.card)
                if "kind" not in c_obj:
                    card = c_obj
                else:
                    kind = c_obj.get("kind")
                    if kind == "preset":
                        if not isinstance(c_obj.get("preset"), dict):
                            raise CardValidationError("USER_OPEN_API_INVALID_CARD", "card.preset must be a JSON object")
                        valid_preset = _PRESET_ADAPTER.validate_python(c_obj["preset"]).model_dump(exclude_none=True)
                        card = build_send_as_user_card_preset(valid_preset)
                    elif kind == "raw":
                        if not isinstance(c_obj.get("card"), dict):
                            raise CardValidationError("USER_OPEN_API_INVALID_CARD", "card.card must be a JSON object")
                        card = c_obj["card"]
                    elif kind == "markdown":
                        if not isinstance(c_obj.get("markdown"), str) or not c_obj["markdown"].strip():
                            raise CardValidationError("USER_OPEN_API_INVALID_CARD", "card.markdown must be a non-empty string")
                        return compile_markdown_to_card(
                            c_obj["markdown"],
                            mode=c_obj.get("mode") or model.mode,
                            layout=c_obj.get("layout") or model.layout,
                            title=c_obj.get("title") or model.title,
                            subtitle=c_obj.get("subtitle") or model.subtitle,
                            footer=c_obj.get("footer") or model.footer,
                            forbid_interactive_controls=bool(
                                c_obj.get("forbid_interactive_controls", model.forbid_interactive_controls)
                            ),
                            max_bytes=CARD_OUTER_REQUEST_MAX_BYTES,
                            reserve_bytes=reserve,
                        )
                    elif kind in ("template", "card_id"):
                        req_key = "template_id" if kind == "template" else "card_id"
                        val = c_obj.get(req_key)
                        if not isinstance(val, str) or not val.strip():
                            raise CardValidationError("USER_OPEN_API_INVALID_CARD", f"card.{req_key} must be a non-empty string")
                        return {
                            "valid": True,
                            "mode": model.mode,
                            "fits": True,
                            "bytes": len(json.dumps(c_obj, ensure_ascii=False).encode("utf-8")),
                            "max_bytes": CARD_OUTER_REQUEST_MAX_BYTES,
                            "diagnostics": [],
                        }
                    else:
                        raise CardValidationError("USER_OPEN_API_INVALID_CARD", f"unsupported card kind: {kind!r}")
            else:
                return _err(model.mode, "USER_OPEN_API_INVALID_CARD", "unsupported validate payload")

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
            return _err(model.mode, code, msg)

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

    def _neg_cache_active(self, cache: OrderedDict[str, int], key: str, now_ms: int) -> bool:
        until = cache.get(key)
        if until is None:
            return False
        if until > now_ms:
            return True
        cache.pop(key, None)
        return False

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
        - 仅 exact ms 单候选允许免文本直出；落入 ±1000ms 模糊窗时强制核验文本匹配。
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
        with self._om_lock:
            uat_denied = self._neg_cache_active(self._read_perm_denied_cache, neg_key, self._now_ms())

        start_sec = str(max(0, target_ms // 1000 - 2))
        end_sec = str((target_ms + 999) // 1000 + 2)
        items: Optional[list[dict[str, Any]]] = None

        # 1. 主路径：UAT 查群消息（支持无机器人群）
        if not uat_denied:
            try:
                resp = self._with_valid_uat(
                    resolved,
                    lambda uat, secrets: self.transport.list_messages(
                        resolved.base_url, uat, container_id_type="chat", container_id=oc_id,
                        start_time=start_sec, end_time=end_sec, page_size=50, secrets=secrets,
                    ),
                    record_last_error=False,
                )
                raw_items = resp.data.get("items")
                items = list(raw_items) if isinstance(raw_items, list) else []
                if perm_scope == "group":
                    self._group_message_lookup_state = {"uat_missing_read_scope": False, "last_source": "uat", "updated_at": self._now_ms()}
            except Exception as err:
                if _is_read_permission_denied_error(err):
                    uat_denied = True
                    with self._om_lock:
                        self._set_bounded_cache(self._read_perm_denied_cache, neg_key, self._now_ms() + READ_PERM_NEG_CACHE_TTL_MS, NEG_CACHE_MAX_ENTRIES)
                    if perm_scope == "group":
                        code = _extract_upstream_code(err)
                        self._group_message_lookup_state = {
                            "uat_missing_read_scope": True, "last_source": "none",
                            **({"last_error_code": code} if code is not None else {}),
                            "last_error": redact_secrets(str(err), resolved.secrets)[:300], "updated_at": self._now_ms(),
                        }
                else:
                    self.log.warning(f"resolve_open_message_id UAT failed: {redact_secrets(str(err), resolved.secrets)}")
                    return None

        # 2. UAT 缺读权限时，若配了 app_id + app_secret，自动回退应用态 TAT
        if items is None and uat_denied and resolved.app_id and resolved.app_secret:
            tat_scope_key, tat_chat_key, now_ms = f"{acct}:tat:{perm_scope}", f"{acct}:{oc_id}", self._now_ms()
            with self._om_lock:
                tat_blocked = (
                    self._neg_cache_active(self._tat_read_perm_denied_cache, tat_scope_key, now_ms)
                    or self._neg_cache_active(self._tat_group_not_in_chat_cache, tat_chat_key, now_ms)
                )

            if not tat_blocked:
                tat = ""
                try:
                    tat = self._get_tenant_access_token(resolved, record_last_error=False)
                    tat_secrets = (*resolved.secrets, tat)
                    resp = self.transport.list_messages(
                        resolved.base_url, tat, container_id_type="chat", container_id=oc_id,
                        start_time=start_sec, end_time=end_sec, page_size=50, secrets=tat_secrets,
                    )
                    raw_items = resp.data.get("items")
                    items = list(raw_items) if isinstance(raw_items, list) else []
                    if perm_scope == "group":
                        self._group_message_lookup_state = {"uat_missing_read_scope": True, "last_source": "tat", "updated_at": self._now_ms()}
                except Exception as err:
                    tat_secrets = (*resolved.secrets, tat) if tat else resolved.secrets
                    code = _extract_upstream_code(err)
                    with self._om_lock:
                        if code == 230002:
                            self._set_bounded_cache(self._tat_group_not_in_chat_cache, tat_chat_key, self._now_ms() + READ_PERM_NEG_CACHE_TTL_MS, NEG_CACHE_MAX_ENTRIES)
                        elif _is_read_permission_denied_error(err):
                            self._set_bounded_cache(self._tat_read_perm_denied_cache, tat_scope_key, self._now_ms() + READ_PERM_NEG_CACHE_TTL_MS, NEG_CACHE_MAX_ENTRIES)
                    if perm_scope == "group":
                        self._group_message_lookup_state = {
                            "uat_missing_read_scope": True, "last_source": "none",
                            **({"last_error_code": code} if code is not None else {}),
                            "last_error": redact_secrets(str(err), tat_secrets)[:300], "updated_at": self._now_ms(),
                        }
                    self.log.warning(f"resolve_open_message_id TAT fallback failed: {redact_secrets(str(err), tat_secrets)}")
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
            try:
                val = int(str(it.get("create_time")))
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

        def _match_text(pool: list[Mapping[str, Any]], *, exact_only: bool = False) -> list[Mapping[str, Any]]:
            exact_t = [it for it in pool if _normalize_disambiguation_text(_extract_openapi_item_text(it)) == hint_norm]
            if exact_t or exact_only:
                return exact_t
            return [
                it
                for it in pool
                if (item_t := _normalize_disambiguation_text(_extract_openapi_item_text(it)))
                and (hint_norm in item_t or item_t in hint_norm)
            ]

        # 关键护栏：非 exact-ms 落入 ±1000ms 模糊窗时，无有效文本 hint 必须 fail-closed 返回 None，
        # 有文本 hint 时即便仅 1 条候选也强制核验匹配（跳过 @mention；单字消息要求精确相等）
        if not matched_exact:
            if not hint_norm:
                return None
            candidates = _match_text(candidates, exact_only=(len(hint_norm) == 1))
            if not candidates:
                return None
        elif len(candidates) > 1 and hint_norm:
            narrowed = _match_text(candidates, exact_only=(len(hint_norm) == 1))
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
                        url_diags = [d for d in lint_send_as_user_card(raw_card_obj) if d.get("code") == "INVALID_CARD_URL"]
                        if url_diags:
                            raise CardValidationError("USER_OPEN_API_INVALID_CARD_URL", str(url_diags[0]["message"]))
                        serialized, nbytes = serialize_and_validate_card(raw_card_obj, ensure_update_multi=ensure_update_multi)
                        return eff_type, serialized, nbytes
                    if kind == "preset":
                        built = build_send_as_user_card_preset(card_payload["preset"])
                        serialized, nbytes = serialize_and_validate_card(built, ensure_update_multi=ensure_update_multi)
                        return eff_type, serialized, nbytes
                    if kind == "markdown":
                        compiled = compile_markdown_to_card(
                            str(card_payload["markdown"]),
                            mode=str(card_payload.get("mode") or "general"),
                            layout=card_payload.get("layout"),
                            title=card_payload.get("title"),
                            subtitle=card_payload.get("subtitle"),
                            footer=card_payload.get("footer"),
                            forbid_interactive_controls=bool(card_payload.get("forbid_interactive_controls", False)),
                        )
                        if not compiled["valid"] or not compiled.get("card"):
                            first_err = next((d for d in compiled["diagnostics"] if d.get("severity") == "error"), None)
                            code = (
                                "USER_OPEN_API_CARD_TOO_LARGE"
                                if first_err and first_err.get("code") == "CARD_EXCEEDS_BYTE_BUDGET"
                                else "USER_OPEN_API_INVALID_CARD"
                            )
                            raise CardValidationError(
                                code,
                                str(first_err.get("message")) if first_err else "markdown card failed validation",
                            )
                        serialized, nbytes = serialize_and_validate_card(compiled["card"], ensure_update_multi=ensure_update_multi)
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
                    url_diags = [d for d in lint_send_as_user_card(parsed) if d.get("code") == "INVALID_CARD_URL"]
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

    def _deliver_with_echo(
        self,
        *,
        resolved: ResolvedUserOpenApiConfig,
        msg_type: str,
        content: str,
        nbytes: int,
        user_uuid: Optional[str],
        call_context: Optional[Mapping[str, Any]],
        missing_id_msg: str,
        send_fn: Callable[[str, Sequence[str], str, Optional[str]], Any],
    ) -> dict[str, Any]:
        """共享 send/reply 核心：自动回显记账、230099/200570 无效图同 uuid 单次重试、不确定错误防清除与响应组装。"""
        auto_echo = (
            msg_type == "interactive"
            and self._echo_hooks is not None
            and not bool((call_context or {}).get("echo_registered"))
        )
        eff_uuid = user_uuid or (f"uoa_{uuid.uuid4().hex[:24]}" if auto_echo else None)

        def _do(uat: str, secrets: Sequence[str]) -> dict[str, Any]:
            echo_id: Optional[int] = None
            if auto_echo and self._echo_hooks is not None:
                echo_chat = str((call_context or {}).get("numeric_chat_id") or "").strip() or "*"
                override_fp = str((call_context or {}).get("echo_fingerprint") or "").strip()
                echo_id = self._echo_hooks[0](echo_chat, eff_uuid or "", override_fp or _extract_echo_fingerprint(content), True)
            try:
                try:
                    resp = send_fn(uat, secrets, content, eff_uuid)
                except Exception as err:
                    if msg_type == "interactive" and _is_invalid_card_image_key_error(err):
                        stripped = _strip_images_from_serialized_card(content)
                        if stripped:
                            resp = send_fn(uat, secrets, stripped, eff_uuid)
                        else:
                            raise
                    else:
                        raise

                msg_id = str(resp.data.get("message_id") or "").strip()
                if not msg_id:
                    raise UserOpenApiServiceError(
                        code="USER_OPEN_API_INVALID_RESPONSE",
                        message=missing_id_msg,
                        status_code=502,
                        uncertain=True,
                        log_id=resp.log_id,
                    )
                if echo_id is not None and self._echo_hooks is not None:
                    self._echo_hooks[1](echo_id, om_id=msg_id, in_flight=False)
            except Exception as exc:
                if echo_id is not None and self._echo_hooks is not None:
                    # 不确定投递错误保留有界 in_flight 屏障（由回显命中或 TTL 自然收束）；确定失败立即移除
                    if not is_uncertain_card_delivery_error(exc):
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
            for key in ("chat_id", "thread_id"):
                if resp.data.get(key):
                    out[key] = resp.data[key]
            if resp.log_id:
                out["log_id"] = resp.log_id
            return out

        return self._with_valid_uat(resolved, _do)

    def send(self, raw_input: Mapping[str, Any], *, call_context: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
        resolved = self._require_enabled_config()
        model = UserOpenApiSendIn.model_validate(raw_input)
        msg_type, content, nbytes = self._prepare_message_body(
            msg_type=model.msg_type, card=model.card, preset=model.preset, content=model.content,
            ensure_update_multi=True if model.ensure_update_multi is None else model.ensure_update_multi,
        )

        def _send(uat: str, secrets: Sequence[str], body_content: str, eff_uuid: Optional[str]) -> Any:
            rid_type, rid = self._resolve_receive_target(resolved.base_url, uat, model.receive_id_type, model.receive_id, secrets)
            return self.transport.send_message(
                resolved.base_url, uat, receive_id_type=rid_type, receive_id=rid,
                msg_type=msg_type, content=body_content, uuid_str=eff_uuid, secrets=secrets,
            )

        return self._deliver_with_echo(
            resolved=resolved, msg_type=msg_type, content=content, nbytes=nbytes, user_uuid=model.uuid,
            call_context=call_context, missing_id_msg="Feishu returned no message_id", send_fn=_send,
        )

    def reply(self, message_id: str, raw_input: Mapping[str, Any], *, call_context: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
        resolved = self._require_enabled_config()
        model = UserOpenApiReplyIn.model_validate(raw_input)
        msg_type, content, nbytes = self._prepare_message_body(
            msg_type=model.msg_type, card=model.card, preset=model.preset, content=model.content,
            ensure_update_multi=True if model.ensure_update_multi is None else model.ensure_update_multi,
        )

        def _reply(uat: str, secrets: Sequence[str], body_content: str, eff_uuid: Optional[str]) -> Any:
            return self.transport.reply_message(
                resolved.base_url, uat, message_id, msg_type=msg_type, content=body_content,
                reply_in_thread=model.reply_in_thread, uuid_str=eff_uuid, secrets=secrets,
            )

        return self._deliver_with_echo(
            resolved=resolved, msg_type=msg_type, content=content, nbytes=nbytes, user_uuid=model.uuid,
            call_context=call_context, missing_id_msg="Feishu returned no message_id for reply", send_fn=_reply,
        )

    def patch(self, message_id: str, raw_input: Mapping[str, Any], *, call_context: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
        resolved = self._require_enabled_config()
        model = UserOpenApiPatchIn.model_validate(raw_input)
        _, content, nbytes = self._prepare_message_body(
            msg_type="interactive", card=model.card, preset=model.preset, content=model.content,
            ensure_update_multi=True if model.ensure_update_multi is None else model.ensure_update_multi,
        )

        def _do(uat: str, secrets: Sequence[str]) -> dict[str, Any]:
            def _send_once(payload: str) -> Any:
                return self._enqueue_patch(
                    message_id,
                    lambda: self.transport.patch_message(resolved.base_url, uat, message_id, payload, secrets),
                )

            try:
                resp = _send_once(content)
            except Exception as err:
                if _is_invalid_card_image_key_error(err):
                    stripped = _strip_images_from_serialized_card(content)
                    if stripped:
                        resp = _send_once(stripped)
                    else:
                        raise
                else:
                    raise
            out: dict[str, Any] = {
                "ok": True, "message_id": message_id, "msg_type": "interactive",
                "code": resp.code, "msg": resp.msg, "bytes": nbytes,
            }
            if resp.log_id:
                out["log_id"] = resp.log_id
            return out

        return self._with_valid_uat(resolved, _do)

    def recall(self, message_id: str) -> dict[str, Any]:
        resolved = self._require_enabled_config()

        def _do(uat: str, secrets: Sequence[str]) -> dict[str, Any]:
            resp = self.transport.delete_message(resolved.base_url, uat, message_id, secrets)
            out: dict[str, Any] = {"ok": True, "message_id": message_id, "code": resp.code, "msg": resp.msg}
            if resp.log_id:
                out["log_id"] = resp.log_id
            return out

        return self._with_valid_uat(resolved, _do)

    # ---- Single-Track UAT PATCH Streaming + Minimal Locked Cross-Process Registry ----

    def _read_stream_registry_locked(self) -> tuple[dict[str, dict[str, Any]], dict[str, int]]:
        active: dict[str, dict[str, Any]] = {}
        finalized: dict[str, int] = {}
        if self._streams_path.exists():
            try:
                parsed = json.loads(self._streams_path.read_text(encoding="utf-8"))
                if isinstance(parsed, dict):
                    if isinstance(parsed.get("active"), dict):
                        active = {k: dict(v) for k, v in parsed["active"].items() if isinstance(k, str) and isinstance(v, dict)}
                    if isinstance(parsed.get("finalized"), dict):
                        finalized = {
                            k: int(v) for k, v in parsed["finalized"].items()
                            if isinstance(k, str) and isinstance(v, int) and not isinstance(v, bool)
                        }
            except Exception:
                pass
        cutoff = self._now_ms() - STREAM_TTL_MS
        active = {
            k: v for k, v in active.items()
            if k not in finalized and int(v.get("created_at") or 0) >= cutoff
        }
        while len(active) > MAX_ACTIVE_STREAMS:
            active.pop(next(iter(active)), None)
        while len(finalized) > MAX_FINALIZED_STREAMS:
            finalized.pop(next(iter(finalized)), None)
        return active, finalized

    def _write_stream_registry_locked(self, active: dict[str, dict[str, Any]], finalized: dict[str, int]) -> None:
        write_json_atomic_0600(self._streams_path, {"active": active, "finalized": finalized})

    def _check_stream_entry(
        self,
        stream_id: str,
        active: Mapping[str, Any],
        finalized: Mapping[str, Any],
        *,
        allow_uncertain_finalize: bool = False,
    ) -> dict[str, Any]:
        entry = active.get(stream_id)
        if entry is None:
            if stream_id in finalized:
                raise UserOpenApiServiceError(
                    code="USER_OPEN_API_STREAM_FINALIZED",
                    message=f'stream "{stream_id}" is already finalized',
                    status_code=409,
                )
            self._require_enabled_config()
            raise UserOpenApiServiceError(
                code="USER_OPEN_API_STREAM_NOT_FOUND",
                message=f'stream "{stream_id}" not found or expired',
                status_code=404,
            )
        if entry.get("finalized"):
            raise UserOpenApiServiceError(
                code="USER_OPEN_API_STREAM_FINALIZED",
                message=f'stream "{stream_id}" is already finalized',
                status_code=409,
            )
        if entry.get("finalizing_uncertain"):
            if allow_uncertain_finalize:
                return entry
            raise UserOpenApiServiceError(
                code="USER_OPEN_API_STREAM_FINALIZED",
                message=f'stream "{stream_id}" has an uncertain finalize pending; only finalize=true retry is allowed',
                status_code=409,
            )
        if entry.get("finalizing"):
            raise UserOpenApiServiceError(
                code="USER_OPEN_API_STREAM_FINALIZED",
                message=f'stream "{stream_id}" is already finalizing or finalized',
                status_code=409,
            )
        return entry

    def _cleanup_failed_inline_stream(
        self, stream_id: str, msg_id: str, expected_version: int, err: BaseException
    ) -> UserOpenApiServiceError:
        mapped = self._map_error(err, self.resolved_config().secrets)
        if is_uncertain_card_delivery_error(mapped):
            cleanup: dict[str, Any] = {"attempted": False, "ok": False, "skipped_reason": "uncertain_delivery"}
        else:
            stripe = self._lock_stripe(stream_id)
            op_flock = FileLock(self._stripe_lock_path("stream", stripe))
            with self._stream_stripe_locks[stripe]:
                if not op_flock.wait(timeout=OP_LOCK_TIMEOUT_S):
                    cleanup = {"attempted": False, "ok": False, "skipped_reason": "stream_lock_timeout"}
                else:
                    try:
                        with self._streams_lock, FileLock(self._streams_lock_path):
                            active, finalized = self._read_stream_registry_locked()
                            entry = active.get(stream_id)
                            eligible = (
                                entry is not None
                                and str(entry.get("message_id") or "") == msg_id
                                and stream_id not in finalized
                                and not entry.get("finalized")
                                and not entry.get("finalizing")
                                and not entry.get("finalizing_uncertain")
                                and int(entry.get("version") or 1) == expected_version
                            )
                        if not eligible:
                            cleanup = {"attempted": False, "ok": False, "skipped_reason": "stream_already_advanced_or_finalized"}
                        else:
                            try:
                                rec = self.recall(msg_id)
                                cleanup = {
                                    "attempted": True, "ok": True, "code": rec["code"], "msg": rec["msg"],
                                    **({"log_id": rec["log_id"]} if rec.get("log_id") else {}),
                                }
                            except Exception as rec_err:
                                diag = self._error_diagnostics(rec_err)
                                http_st = diag.get("http_status")
                                if http_st is None and isinstance(rec_err, UserOpenApiServiceError):
                                    http_st = rec_err.status_code
                                cleanup = {
                                    "attempted": True, "ok": False, "msg": diag["msg"],
                                    "uncertain": is_uncertain_card_delivery_error(rec_err),
                                    **({"code": diag["code"]} if diag.get("code") is not None else {}),
                                    **({"log_id": diag["log_id"]} if diag.get("log_id") else {}),
                                    **({"http_status": http_st} if http_st is not None else {}),
                                }
                            if cleanup.get("ok"):
                                with self._streams_lock, FileLock(self._streams_lock_path):
                                    active, finalized = self._read_stream_registry_locked()
                                    active.pop(stream_id, None)
                                    finalized[stream_id] = self._now_ms()
                                    self._write_stream_registry_locked(active, finalized)
                    finally:
                        op_flock.release()
        details = {**(mapped.details or {}), "stream_id": stream_id, "message_id": msg_id, "delivered": True, "cleanup": cleanup}
        return UserOpenApiServiceError(
            code=mapped.code, message=mapped.message, status_code=mapped.status_code, recoverable=mapped.recoverable,
            upstream_code=mapped.upstream_code, upstream_http_status=mapped.upstream_http_status,
            uncertain=mapped.uncertain, log_id=mapped.log_id, details=details,
        )

    def start_stream(
        self,
        raw_input: Mapping[str, Any],
        *,
        call_context: Optional[Mapping[str, Any]] = None,
    ) -> dict[str, Any]:
        self._require_enabled_config()
        model = UserOpenApiStreamStartIn.model_validate(raw_input)
        stream_id = f"uos_{uuid.uuid4().hex[:24]}"
        has_inline_chunks = bool(model.chunks)
        finalize_immediately = (not has_inline_chunks) and bool(model.finalize)

        init_card = build_progress_card({
            "kind": "progress",
            "status": "done" if finalize_immediately else "running",
            "title": model.title,
            "summary": model.initial_content,
        })
        if model.reply_to_message_id:
            body: dict[str, Any] = {"card": {"kind": "raw", "card": init_card}}
            if model.reply_in_thread is not None:
                body["reply_in_thread"] = model.reply_in_thread
            if model.uuid:
                body["uuid"] = model.uuid
            sent = self.reply(model.reply_to_message_id, body, call_context=call_context)
        else:
            body = {"receive_id_type": model.receive_id_type, "card": {"kind": "raw", "card": init_card}}
            if model.receive_id:
                body["receive_id"] = model.receive_id
            if model.uuid:
                body["uuid"] = model.uuid
            sent = self.send(body, call_context=call_context)

        msg_id, log_id, now_ms = sent["message_id"], sent.get("log_id"), self._now_ms()
        with self._streams_lock, FileLock(self._streams_lock_path):
            active, finalized = self._read_stream_registry_locked()
            if finalize_immediately:
                finalized[stream_id] = now_ms
            else:
                active[stream_id] = {
                    "stream_id": stream_id, "message_id": msg_id, "title": model.title,
                    "created_at": now_ms, "finalized": False, "finalizing": False, "version": 1,
                }
            self._write_stream_registry_locked(active, finalized)

        version, finalized_flag = 1, finalize_immediately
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
                        {"content": accumulated, "finalize": (True if model.finalize is None else model.finalize) if is_last else False},
                    )
                    version, finalized_flag = updated["version"], updated["finalized"]
                    log_id = updated.get("log_id") or log_id
            except Exception as err:
                raise self._cleanup_failed_inline_stream(stream_id, msg_id, version, err) from err

        out: dict[str, Any] = {
            "ok": True, "stream_id": stream_id, "mode": "patch", "message_id": msg_id,
            "version": version, "sequence": version, "finalized": finalized_flag,
        }
        if log_id:
            out["log_id"] = log_id
        return out

    def update_stream(self, stream_id: str, raw_input: Mapping[str, Any]) -> dict[str, Any]:
        model = UserOpenApiStreamUpdateIn.model_validate(raw_input)
        should_finalize = bool(model.finalize)

        # 快速预检：已终态或不存在的 stream 直接拒绝
        with self._streams_lock, FileLock(self._streams_lock_path):
            active, finalized = self._read_stream_registry_locked()
            self._check_stream_entry(stream_id, active, finalized, allow_uncertain_finalize=should_finalize)

        # 跨进程 + 同进程分段操作锁：严格串行覆盖「终态复核 -> 跨进程 220ms 节流 PATCH -> 状态提交/回滚」
        stripe = self._lock_stripe(stream_id)
        op_flock = FileLock(self._stripe_lock_path("stream", stripe))
        with self._stream_stripe_locks[stripe]:
            if not op_flock.wait(timeout=OP_LOCK_TIMEOUT_S):
                raise TimeoutError(f"Timed out waiting for stream lock: {stream_id}")
            try:
                with self._streams_lock, FileLock(self._streams_lock_path):
                    active, finalized = self._read_stream_registry_locked()
                    entry = self._check_stream_entry(
                        stream_id, active, finalized, allow_uncertain_finalize=should_finalize
                    )
                    if should_finalize:
                        entry["finalizing"] = True
                        self._write_stream_registry_locked(active, finalized)
                    message_id = str(entry["message_id"])
                    cur_title = str(model.title or entry.get("title") or "实时输出")

                try:
                    self._require_enabled_config()
                    card = build_progress_card({
                        "kind": "progress",
                        "status": model.status or ("done" if should_finalize else "running"),
                        "title": cur_title,
                        "summary": model.content,
                    })
                    patched = self.patch(message_id, {"card": {"kind": "raw", "card": card}})

                    with self._streams_lock, FileLock(self._streams_lock_path):
                        active, finalized = self._read_stream_registry_locked()
                        latest = active.get(stream_id)
                        next_ver = (int(latest.get("version") or 1) if latest else 1) + 1
                        if should_finalize:
                            active.pop(stream_id, None)
                            finalized[stream_id] = self._now_ms()
                        elif latest is not None:
                            latest["version"] = next_ver
                            latest["title"] = cur_title
                        self._write_stream_registry_locked(active, finalized)

                    out: dict[str, Any] = {
                        "ok": True, "stream_id": stream_id, "mode": "patch", "message_id": message_id,
                        "version": next_ver, "sequence": next_ver, "finalized": should_finalize,
                    }
                    if patched.get("log_id"):
                        out["log_id"] = patched["log_id"]
                    return out
                except Exception as exc:
                    if should_finalize:
                        uncertain = is_uncertain_card_delivery_error(exc)
                        with self._streams_lock, FileLock(self._streams_lock_path):
                            active, finalized = self._read_stream_registry_locked()
                            latest = active.get(stream_id)
                            if latest is not None and not latest.get("finalized"):
                                if uncertain or latest.get("finalizing_uncertain"):
                                    latest["finalizing"] = True
                                    latest["finalizing_uncertain"] = True
                                else:
                                    latest["finalizing"] = False
                                self._write_stream_registry_locked(active, finalized)
                    raise
            finally:
                op_flock.release()

    # ---- Self-Card Connectivity Probe ----

    def probe(self, raw_input: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
        self._require_enabled_config()
        model = UserOpenApiProbeIn.model_validate(raw_input or {})
        res = self._run_self_card_probe(model.cleanup)
        passed = 1 if res["status"] == "passed" else 0
        failed = 1 if res["status"] == "failed" else 0
        cleanup_failed = 1 if res["cleanup_status"] == "failed" else 0
        return {
            "ok": failed == 0 and cleanup_failed == 0 and passed > 0,
            "status": "passed" if failed == 0 else "failed",
            "summary": {"passed": passed, "skipped": 0, "failed": failed, "cleanup_failed": cleanup_failed},
            "ran_at": self._now_ms(),
            "results": [res],
        }

    def _run_probe_cleanup(self, requested: bool, message_id: Optional[str]) -> dict[str, Any]:
        if not requested or not message_id:
            return {"cleaned_up": False, "cleanup_status": "not_requested"}
        try:
            self.recall(message_id)
            return {"cleaned_up": True, "cleanup_status": "cleaned"}
        except Exception as err:
            return {
                "cleaned_up": False,
                "cleanup_status": "failed",
                "cleanup_error": self._error_diagnostics(err)["msg"],
            }

    def _run_self_card_probe(self, cleanup_requested: bool) -> dict[str, Any]:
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
            cleanup = self._run_probe_cleanup(cleanup_requested, msg_id)
            passed = cleanup["cleanup_status"] != "failed"
            log_id = patched.get("log_id") or sent.get("log_id")
            return {
                "probe": "self_card",
                "ok": passed,
                "status": "passed" if passed else "failed",
                "step": "patch" if passed else "cleanup",
                "message_id": msg_id,
                **cleanup,
                "code": patched["code"],
                "msg": patched["msg"] if passed else (cleanup.get("cleanup_error") or patched["msg"]),
                **({"log_id": log_id} if log_id else {}),
                "detail": (
                    "Sent Schema 2.0 card to self open_id and patched in place"
                    if passed
                    else f"Sent and patched card, but cleanup recall failed for {msg_id}"
                ),
            }
        except Exception as err:
            diag = self._error_diagnostics(err)
            cleanup = self._run_probe_cleanup(cleanup_requested, msg_id)
            return {
                "probe": "self_card",
                "ok": False,
                "status": "failed",
                "step": "patch" if msg_id else "send",
                **({"message_id": msg_id} if msg_id else {}),
                **cleanup,
                **diag,
            }

    # ---- Auth / Refresh / Throttling / Error Mapping ----

    def _with_valid_uat(
        self, resolved: ResolvedUserOpenApiConfig, run_fn: Callable[[str, Sequence[str]], Any], *, record_last_error: bool = True,
    ) -> Any:
        active = resolved
        uat = active.user_access_token
        near_expiry = active.token_expires_at is not None and self._now_ms() >= active.token_expires_at - TOKEN_REFRESH_BUFFER_MS
        if (not uat or near_expiry) and active.refresh_token and active.app_id and active.app_secret:
            active = self._perform_refresh(active, record_last_error=record_last_error)
            uat = active.user_access_token
        if not uat:
            raise UserOpenApiServiceError(
                code="USER_OPEN_API_MISSING_TOKEN",
                message="No user_access_token available; configure user_access_token, token_file, or OAuth refresh_token + app credentials",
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
                and active.refresh_token and active.app_id and active.app_secret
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
        self, resolved: ResolvedUserOpenApiConfig, stale_token: Optional[str] = None, *, record_last_error: bool = True,
    ) -> ResolvedUserOpenApiConfig:
        """单飞 + 跨进程文件锁刷新 UAT，并在锁前后二次核对 stale_token 防止竞态轮换冲突。"""
        if stale_token:
            latest = self.resolved_config()
            if latest.user_access_token and latest.user_access_token != stale_token:
                return latest
        with self._refresh_lock, self.store.refresh_lock():
            current = self.resolved_config()
            if stale_token and current.user_access_token and current.user_access_token != stale_token:
                return current
            effective = current if (current.app_id and current.app_secret and current.refresh_token) else resolved
            if not (effective.app_id and effective.app_secret and effective.refresh_token):
                raise UserOpenApiServiceError(
                    code="USER_OPEN_API_REFRESH_UNAVAILABLE",
                    message="Refreshing user_access_token requires app_id, app_secret, and refresh_token",
                    status_code=400,
                )
            try:
                refreshed = self.transport.refresh_user_access_token(
                    effective.base_url, app_id=effective.app_id, app_secret=effective.app_secret,
                    refresh_token=effective.refresh_token, secrets=effective.secrets,
                )
            except Exception as err:
                raise self._map_error(err, effective.secrets, record_last_error=record_last_error) from err
            expires_at = self._now_ms() + refreshed["expires_in"] * 1000 if refreshed.get("expires_in") is not None else None
            self.store.save_tokens(
                user_access_token=refreshed["access_token"], refresh_token=refreshed.get("refresh_token"),
                expires_at=expires_at, source="refreshed",
            )
            self._self_open_id_cache = None
            self.clear_open_message_id_caches()
            return self.resolved_config()

    def _get_tenant_access_token(self, resolved: ResolvedUserOpenApiConfig, *, record_last_error: bool = True) -> str:
        if not resolved.app_id or not resolved.app_secret:
            raise UserOpenApiServiceError(
                code="USER_OPEN_API_MISSING_APP_CREDENTIALS",
                message="app_id and app_secret are required for app-level OpenAPI calls",
                status_code=400,
            )
        key = f"{resolved.base_url}|{resolved.app_id}|{hashlib.sha256(resolved.app_secret.encode('utf-8')).hexdigest()}"
        if self._tat_cache is not None and self._tat_cache[0] == key and self._now_ms() < self._tat_cache[2] - TOKEN_REFRESH_BUFFER_MS:
            return self._tat_cache[1]
        try:
            tat = self.transport.get_tenant_access_token(resolved.base_url, resolved.app_id, resolved.app_secret, resolved.secrets)
        except Exception as err:
            raise self._map_error(err, resolved.secrets, record_last_error=record_last_error) from err
        self._tat_cache = (key, tat["tenant_access_token"], self._now_ms() + tat["expire_seconds"] * 1000)
        return tat["tenant_access_token"]

    def _read_patch_timestamps_locked(
        self, now_s: float, message_id: Optional[str] = None
    ) -> tuple[dict[str, float], Optional[float]]:
        if not self._patch_throttle_path.exists():
            return {}, None
        try:
            parsed = json.loads(self._patch_throttle_path.read_text(encoding="utf-8"))
        except Exception:
            return {}, None
        if not isinstance(parsed, dict):
            return {}, None
        raw_last: Optional[float] = None
        if message_id is not None:
            rv = parsed.get(message_id)
            if isinstance(rv, (int, float)) and not isinstance(rv, bool) and math.isfinite(float(rv)):
                raw_last = float(rv)
        cleaned = {
            k: float(v)
            for k, v in parsed.items()
            if isinstance(k, str)
            and isinstance(v, (int, float))
            and not isinstance(v, bool)
            and math.isfinite(float(v))
            and (now_s - float(v)) <= PATCH_LAST_SENT_TTL_S
            and float(v) <= (now_s + PATCH_FUTURE_SKEW_TOLERANCE_S)
        }
        return cleaned, raw_last

    def _enqueue_patch(self, message_id: str, task: Callable[[], Any]) -> Any:
        """跨进程 + 同进程单消息 >=220ms PATCH 节流协调（0o600 持久化时间戳，防时钟回拨与脏键）。"""
        stripe = self._lock_stripe(message_id)
        msg_flock = FileLock(self._stripe_lock_path("patch", stripe))
        with self._patch_stripe_locks[stripe]:
            if not msg_flock.wait(timeout=OP_LOCK_TIMEOUT_S):
                raise TimeoutError(f"Timed out waiting for patch lock: {message_id}")
            try:
                with self._patch_meta_lock, FileLock(self._patch_throttle_lock_path):
                    now_s = self._now_ms() / 1000.0
                    stamps, raw_last = self._read_patch_timestamps_locked(now_s, message_id)
                    last_s = raw_last if raw_last is not None else stamps.get(message_id, 0.0)
                    if last_s > 0.0:
                        elapsed = now_s - last_s
                        if elapsed < 0.0:
                            wait_s = PATCH_MIN_INTERVAL_S
                            stamps[message_id] = now_s
                            write_json_atomic_0600(self._patch_throttle_path, stamps)
                        else:
                            wait_s = min(PATCH_MIN_INTERVAL_S, max(0.0, PATCH_MIN_INTERVAL_S - elapsed))
                    else:
                        wait_s = 0.0
                if wait_s > 0:
                    self._sleep(wait_s)
                try:
                    return task()
                finally:
                    with self._patch_meta_lock, FileLock(self._patch_throttle_lock_path):
                        sent_s = self._now_ms() / 1000.0
                        stamps, _ = self._read_patch_timestamps_locked(sent_s)
                        stamps[message_id] = sent_s
                        write_json_atomic_0600(self._patch_throttle_path, stamps)
            finally:
                msg_flock.release()

    def _map_error(
        self, err: BaseException, secrets: Sequence[str], *, record_last_error: bool = True,
    ) -> UserOpenApiServiceError:
        if isinstance(err, UserOpenApiServiceError):
            return err
        clean = redact_secrets(str(err), secrets)
        if record_last_error:
            self._last_error = clean
        if isinstance(err, UserOpenApiError):
            uncertain = is_uncertain_card_delivery_error(err)
            if err.error_code == "USER_OPEN_API_INVALID_RESPONSE":
                return UserOpenApiServiceError(
                    code="USER_OPEN_API_INVALID_RESPONSE", message=clean, status_code=502, recoverable=False,
                    upstream_code=err.code, upstream_http_status=err.http_status, uncertain=True, log_id=err.log_id,
                )
            http_status = err.http_status if (err.http_status and 400 <= err.http_status < 500) else 502
            err_code = (
                "USER_OPEN_API_HTTP_ERROR"
                if err.error_code == "USER_OPEN_API_HTTP_ERROR" and err.code == err.http_status
                else f"FEISHU_OPENAPI_{err.code}"
            )
            return UserOpenApiServiceError(
                code=err_code, message=clean, status_code=http_status,
                recoverable=(err.code == 99991400 or err.http_status == 429),
                upstream_code=err.code, upstream_http_status=err.http_status, uncertain=uncertain, log_id=err.log_id,
            )
        return UserOpenApiServiceError(
            code="USER_OPEN_API_ERROR", message=clean, status_code=502, uncertain=is_uncertain_card_delivery_error(err),
        )

    @staticmethod
    def _error_diagnostics(err: BaseException) -> dict[str, Any]:
        if isinstance(err, UserOpenApiServiceError):
            out: dict[str, Any] = {"msg": err.message, "detail": err.message}
            if err.upstream_code is not None:
                out["code"] = err.upstream_code
            if err.log_id:
                out["log_id"] = err.log_id
            if err.upstream_http_status is not None:
                out["http_status"] = err.upstream_http_status
            return out
        if isinstance(err, UserOpenApiError):
            out = {"code": err.code, "msg": err.msg, "detail": str(err)}
            if err.log_id:
                out["log_id"] = err.log_id
            if err.http_status is not None:
                out["http_status"] = err.http_status
            return out
        msg = str(err)
        return {"msg": msg, "detail": msg}
