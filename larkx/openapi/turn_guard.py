"""跨进程替身卡片轮次协作、群聊 100% 话题收敛硬闸门与 lark send 透明升卡投递器。"""
from __future__ import annotations

import os
import time
import uuid
from typing import Any, Mapping, Optional

from loguru import logger

from .. import accounts
from ..proto import decoders
from .config import UserOpenApiEnvConfig, load_user_openapi_env
from .harness import compute_stand_in_card_fingerprint
from .service import UserOpenApiService, UserOpenApiServiceError
from .stand_in_card import (
    build_stand_in_final_card,
    build_stand_in_progress_card,
    is_uncertain_card_delivery_error,
)


def _build_account_echo_hooks(account_id: str) -> tuple[Any, Any]:
    """为指定账号构造 CardEcho 账本写入回调，使所有 send_as_user 发卡路径统一防自触发回环。"""
    from ..storage import Storage

    def _register(chat_id: str, uuid_str: str, fingerprint: str, in_flight: bool) -> Optional[int]:
        try:
            st = Storage(account_id=account_id)
            try:
                return st.card_echo_register(
                    chat_id,
                    uuid_str=uuid_str,
                    fingerprint=fingerprint,
                    in_flight=in_flight,
                )
            finally:
                st.close()
        except Exception:
            return None

    def _complete(
        echo_id: int,
        *,
        om_id: str = "",
        in_flight: bool = False,
        remove: bool = False,
    ) -> None:
        try:
            st = Storage(account_id=account_id)
            try:
                st.card_echo_complete(echo_id, om_id=om_id, in_flight=in_flight, remove=remove)
            finally:
                st.close()
        except Exception:
            pass

    return _register, _complete


def create_account_openapi_service(account_id: Optional[str] = None, **kwargs: Any) -> UserOpenApiService:
    """构造账号级 UserOpenApiService：全局环境变量 LARKX_USER_OPENAPI_* 仅注入 default 主账号。"""
    acct = accounts.normalize(account_id)
    env_cfg = kwargs.pop("env_config", None)
    if env_cfg is None:
        env_cfg = load_user_openapi_env() if acct == accounts.DEFAULT_ID else UserOpenApiEnvConfig()
    if "echo_hooks" not in kwargs:
        kwargs["echo_hooks"] = _build_account_echo_hooks(acct)
    return UserOpenApiService(
        account_id=acct,
        data_dir=accounts.home_of(acct),
        env_config=env_cfg,
        **kwargs,
    )


def is_group_or_topic_chat(msg: Mapping[str, Any]) -> bool:
    chat_type = msg.get("chat_type")
    if chat_type in (2, 3):
        return True
    type_name = str(msg.get("chat_type_name") or "").upper()
    return type_name in ("GROUP", "TOPIC_GROUP")


def thread_root_of(msg: Mapping[str, Any]) -> str:
    """群聊/话题群唯一话题根消息 ID：严格优先 root_id（避免 thread_id != root_id 时查不到根消息），再取 anchor，最后取 msg_id。"""
    root_id = str(msg.get("root_id") or "").strip()
    if root_id and root_id != "0":
        return root_id
    anchor = str(msg.get("anchor") or "").strip()
    if anchor and anchor != "0":
        return anchor
    return str(msg.get("msg_id") or "").strip()


def _lookup_message_for_om(client: Any, storage: Any, chat_id: str, msg_id: str, fallback_msg: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    if str(msg_id) == str(fallback_msg.get("msg_id") or ""):
        return dict(fallback_msg)
    if storage is not None:
        row = storage.get_message_by_id(msg_id, chat_id=chat_id)
        if row is not None and row.create_time:
            return {
                "msg_id": row.msg_id,
                "chat_id": row.chat_id,
                "msg_type": row.msg_type,
                "create_time": row.create_time,
                "content": row.content,
                "content_data": row.content_data,
            }
    if client is not None and hasattr(client, "messages_by_ids"):
        try:
            fetched = client.messages_by_ids([msg_id]) or []
            for item in fetched:
                if str(item.get("msg_id") or "") == str(msg_id):
                    return dict(item)
        except Exception:
            pass
    return None


def resolve_stand_in_card_target(
    *,
    client: Any,
    storage: Any,
    service: UserOpenApiService,
    msg: Mapping[str, Any],
    cfg: Mapping[str, Any],
) -> dict[str, Any]:
    """预解析本轮替身卡片目标与强话题收敛策略。

    返回字典：
    - card_feature_active: bool (stand_in_card && service.is_ready() && 非加密群)
    - thread_required: bool (群聊/话题群在 card_feature_active 下恒为 True)
    - thread_root_id: str
    - open_chat_id: str
    - target_kind: "reply" | "send" | "fallback"
    - target_om_id: str
    - target_thread_id: str
    - reply_in_thread: bool
    - card_mode_active: bool (本轮是否真正具备 OpenAPI 发卡落点)
    """
    chat_id = str(msg.get("chat_id") or "")
    trigger_id = str(msg.get("msg_id") or "")
    is_group = is_group_or_topic_chat(msg)
    thread_root = thread_root_of(msg) if is_group else ""

    base: dict[str, Any] = {
        "card_feature_active": False,
        "thread_required": False,
        "thread_root_id": thread_root,
        "open_chat_id": "",
        "target_kind": "fallback",
        "target_om_id": "",
        "target_thread_id": "",
        "reply_in_thread": False,
        "card_mode_active": False,
    }
    if not cfg.get("stand_in_card") or service is None:
        return base
    if not service.is_ready():
        return base
    if client is not None and hasattr(client, "is_crypto_chat"):
        try:
            if client.is_crypto_chat(chat_id):
                return base
        except Exception:
            return base

    base["card_feature_active"] = True
    if is_group and thread_root:
        base["thread_required"] = True

    open_chat_id = ""
    if chat_id.startswith("oc_"):
        open_chat_id = chat_id
    elif client is not None and hasattr(client, "get_open_chat_id"):
        try:
            open_chat_id = client.get_open_chat_id(chat_id) or ""
        except Exception:
            open_chat_id = ""
    base["open_chat_id"] = open_chat_id

    chat_type_label = "group" if is_group else "p2p"

    def _resolve_om(numeric_id: str) -> Optional[dict[str, Any]]:
        if not numeric_id:
            return None
        if numeric_id.startswith("om_"):
            return {"om_id": numeric_id}
        if not open_chat_id:
            return None
        src_msg = _lookup_message_for_om(client, storage, chat_id, numeric_id, msg)
        if not src_msg or not src_msg.get("create_time"):
            return None
        hint = decoders.extract_text_hint_for_open_id(src_msg)
        return service.resolve_open_message_id(
            numeric_message_id=numeric_id,
            open_chat_id=open_chat_id,
            create_time=int(src_msg["create_time"]),
            chat_type=chat_type_label,
            text_hint=hint or None,
        )

    # 1. 群聊 / 话题群：硬闸门，必须解析出唯一 om_... 并强制 reply_in_thread=True；
    #    绝不允许裸发 send(chat_id) 跳出话题！
    if is_group:
        # 已有话题内触发查根消息（绝不用子消息时间戳），普通群主消息查触发消息
        lookup_id = thread_root or trigger_id
        resolved = _resolve_om(lookup_id)
        if not resolved or not resolved.get("om_id"):
            return base
        base["target_kind"] = "reply"
        base["target_om_id"] = str(resolved["om_id"])
        base["target_thread_id"] = str(resolved.get("thread_id") or "")
        base["reply_in_thread"] = True
        base["card_mode_active"] = True
        return base

    # 2. 私聊（P2P）：优先 reply(om_id, reply_in_thread=False) 保留引用；仅私聊允许降级 send(chat_id)
    if trigger_id:
        p2p_resolved = _resolve_om(trigger_id)
        if p2p_resolved and p2p_resolved.get("om_id"):
            base["target_kind"] = "reply"
            base["target_om_id"] = str(p2p_resolved["om_id"])
            base["reply_in_thread"] = False
            base["card_mode_active"] = True
            return base
    if open_chat_id:
        base["target_kind"] = "send"
        base["reply_in_thread"] = False
        base["card_mode_active"] = True
        return base
    return base


def start_turn_progress_card(
    *,
    storage: Any,
    service: UserOpenApiService,
    turn: Mapping[str, Any],
    stage: str = "正在整理回复…",
) -> Optional[str]:
    """在 stand_in_card_live_progress=True 且目标就绪时发出极简无头灰字进度卡。"""
    if not turn.get("card_mode_active"):
        return None
    target_kind = turn.get("target_kind")
    if turn.get("thread_required") and target_kind != "reply":
        return None
    card = build_stand_in_progress_card(stage=stage, footer=turn.get("raw_footer") or "")
    trigger_id = str(turn.get("trigger_msg_id") or uuid.uuid4().hex[:12])
    uuid_str = f"si_prog_{trigger_id}"[:50]
    fp = compute_stand_in_card_fingerprint(card=card) or ""
    echo_id = storage.card_echo_register(
        str(turn["chat_id"]),
        uuid_str=uuid_str,
        fingerprint=fp,
        in_flight=True,
    )
    try:
        if target_kind == "reply":
            sent = service.reply(
                str(turn["target_om_id"]),
                {
                    "card": {"kind": "raw", "card": card},
                    "reply_in_thread": bool(turn.get("reply_in_thread")),
                    "uuid": uuid_str,
                },
                call_context={"origin": "internal", "turn_id": turn["turn_id"], "echo_registered": True},
            )
        else:
            sent = service.send(
                {
                    "receive_id_type": "chat_id",
                    "receive_id": str(turn["open_chat_id"]),
                    "card": {"kind": "raw", "card": card},
                    "uuid": uuid_str,
                },
                call_context={"origin": "internal", "turn_id": turn["turn_id"], "echo_registered": True},
            )
        msg_id = str(sent.get("message_id") or "")
        storage.card_echo_complete(echo_id, om_id=msg_id, in_flight=False)
        if msg_id:
            storage.turn_set_progress(str(turn["turn_id"]), msg_id)
        return msg_id or None
    except Exception as exc:
        if is_uncertain_card_delivery_error(exc):
            storage.card_echo_complete(echo_id, in_flight=False)
        else:
            storage.card_echo_complete(echo_id, remove=True)
        logger.debug(f"替身进度卡发送失败（将由终态直接发卡或降级）: {exc}")
        return None


def cleanup_turn_progress_card(storage: Any, service: Optional[UserOpenApiService], turn_id: str) -> bool:
    """轮次结束或失败时幂等认领并撤回尚未翻转的进度卡，防止永久停在「正在整理回复…」。"""
    if not turn_id or storage is None or service is None:
        return False
    prog_id = storage.turn_claim_progress(turn_id)
    if not prog_id:
        return False
    try:
        service.recall(prog_id)
        return True
    except Exception as exc:
        logger.debug(f"撤回未收尾进度卡 {prog_id} 失败(忽略): {exc}")
        return False


def _norm_chat_token(value: Optional[str]) -> str:
    raw = str(value or "").strip()
    if raw.isdigit():
        try:
            return str(int(raw))
        except ValueError:
            return raw
    return raw


def assert_stand_in_thread_guard(
    *,
    action: str,
    chat_id: Optional[str] = None,
    receive_id_type: Optional[str] = None,
    receive_id: Optional[str] = None,
    reply_in_thread: Optional[bool] = None,
    has_reply_to: bool = False,
    env: Optional[Mapping[str, str]] = None,
) -> Optional[bool]:
    """群聊替身工具硬闸门（口子 B）：阻止 Agent 调 lark card / lark forward 跳出原话题。

    返回可能被收敛后的 reply_in_thread（对 reply/stream 未传参时默认收敛为 True）。
    """
    src = os.environ if env is None else env
    if src.get("LARKX_AGENT") != "1" or src.get("LARKX_THREAD_REQUIRED") != "1":
        return reply_in_thread

    turn_chat_id = _norm_chat_token(src.get("LARKX_CHAT_ID"))
    turn_open_chat_id = (src.get("LARKX_OPEN_CHAT_ID") or "").strip()
    norm_chat_id = _norm_chat_token(chat_id)
    norm_receive_id = _norm_chat_token(receive_id)
    raw_receive_id = str(receive_id or "").strip()

    if action == "forward":
        if norm_chat_id and turn_chat_id and norm_chat_id == turn_chat_id:
            raise UserOpenApiServiceError(
                code="USER_OPEN_API_STAND_IN_THREAD_REQUIRED",
                message="Stand-in card mode enforces thread convergence in groups; forwarding into the group main chat is forbidden",
                status_code=400,
            )
        return reply_in_thread

    if action == "send":
        if receive_id_type == "chat_id" and raw_receive_id and (
            (turn_open_chat_id and raw_receive_id == turn_open_chat_id)
            or (turn_chat_id and norm_receive_id == turn_chat_id)
            or not turn_open_chat_id
        ):
            raise UserOpenApiServiceError(
                code="USER_OPEN_API_STAND_IN_THREAD_REQUIRED",
                message="Stand-in card mode forbids sending bare cards to group main chat; reply inside the trigger thread instead",
                status_code=400,
            )
        return reply_in_thread

    if action == "reply":
        if reply_in_thread is False:
            raise UserOpenApiServiceError(
                code="USER_OPEN_API_STAND_IN_THREAD_REQUIRED",
                message="Stand-in card mode requires reply_in_thread=True for group replies",
                status_code=400,
            )
        return True

    if action == "stream":
        if not has_reply_to:
            if receive_id_type == "chat_id" and raw_receive_id and (
                (turn_open_chat_id and raw_receive_id == turn_open_chat_id)
                or (turn_chat_id and norm_receive_id == turn_chat_id)
                or not turn_open_chat_id
            ):
                raise UserOpenApiServiceError(
                    code="USER_OPEN_API_STAND_IN_THREAD_REQUIRED",
                    message="Stand-in card mode forbids bare chat_id streaming into group main chat; use --reply-to with thread reply",
                    status_code=400,
                )
            return reply_in_thread
        if reply_in_thread is False:
            raise UserOpenApiServiceError(
                code="USER_OPEN_API_STAND_IN_THREAD_REQUIRED",
                message="Stand-in card mode requires reply_in_thread=True for group reply streams",
                status_code=400,
            )
        return True

    return reply_in_thread


def deliver_agent_send_as_card(
    *,
    storage: Any,
    service: UserOpenApiService,
    turn: Mapping[str, Any],
    text: str,
    raw_footer: str = "",
    sleep_fn: Any = time.sleep,
) -> dict[str, Any]:
    """将 Agent 通过 `lark send` 发出的文本透明升级为无头 Schema 2.0 个人替身卡。

    返回值：
    - {"delivered": True, "message_id": "om_...", "via": "patch"|"reply"|"send"}
    - {"delivered": False, "uncertain": True, "error": "..."} -> 绝不回退原生发消息防双发！
    - {"delivered": False, "uncertain": False, "fallback_native": True, "error": "..."} -> 安全回退原生话题回复
    """
    if not turn.get("card_mode_active") or not service.is_ready():
        return {"delivered": False, "uncertain": False, "fallback_native": True, "error": "card mode not active"}

    target_kind = str(turn.get("target_kind") or "fallback")
    if turn.get("thread_required") and target_kind != "reply":
        return {"delivered": False, "uncertain": False, "fallback_native": True, "error": "group thread target missing"}
    if target_kind == "fallback":
        return {"delivered": False, "uncertain": False, "fallback_native": True, "error": "no card target"}

    effective_footer = raw_footer if raw_footer is not None else str(turn.get("raw_footer") or "")
    card = build_stand_in_final_card(
        answer=text,
        footer=effective_footer,
        allow_structured_card_block=False,
        forbid_interactive_controls=True,
    )
    if card is None:
        cleanup_turn_progress_card(storage, service, str(turn["turn_id"]))
        return {
            "delivered": False,
            "uncertain": False,
            "fallback_native": True,
            "error": "compiled stand-in card exceeded budget or failed validation",
        }

    fp = compute_stand_in_card_fingerprint(card=card) or ""
    chat_id = str(turn["chat_id"])

    # 1. 原子认领本轮进度卡（同一轮次至多消费 1 次，第 2+ 次 lark send 绝不覆盖第 1 张终卡！）
    claimed_prog_id = storage.turn_claim_progress(str(turn["turn_id"]))
    if claimed_prog_id:
        echo_id = storage.card_echo_register(chat_id, om_id=claimed_prog_id, fingerprint=fp, in_flight=True)
        last_err: Optional[Exception] = None
        for attempt in range(2):
            try:
                service.patch(
                    claimed_prog_id,
                    {"card": {"kind": "raw", "card": card}},
                    call_context={"origin": "internal", "turn_id": turn["turn_id"], "echo_registered": True},
                )
                storage.card_echo_complete(echo_id, om_id=claimed_prog_id, in_flight=False)
                return {"delivered": True, "message_id": claimed_prog_id, "via": "patch"}
            except Exception as exc:
                last_err = exc
                # 幂等 PATCH 遇不确定传输异常允许短退避重试 1 次
                if attempt == 0 and is_uncertain_card_delivery_error(exc):
                    sleep_fn(0.25)
                    continue
                break
        if last_err is not None and is_uncertain_card_delivery_error(last_err):
            storage.card_echo_complete(echo_id, in_flight=False)
            return {"delivered": False, "uncertain": True, "error": str(last_err)}
        storage.card_echo_complete(echo_id, remove=True)
        # 确定性 PATCH 失败：尽力撤回残余进度卡后再回退
        try:
            service.recall(claimed_prog_id)
        except Exception:
            pass

    # 2. 直接发送新无头卡片（第 1 次无进度卡，或同一轮次后续补充发言）
    uuid_str = f"si_card_{uuid.uuid4().hex[:24]}"[:50]
    echo_id = storage.card_echo_register(chat_id, uuid_str=uuid_str, fingerprint=fp, in_flight=True)
    try:
        if target_kind == "reply":
            sent = service.reply(
                str(turn["target_om_id"]),
                {
                    "card": {"kind": "raw", "card": card},
                    "reply_in_thread": bool(turn.get("reply_in_thread")),
                    "uuid": uuid_str,
                },
                call_context={"origin": "internal", "turn_id": turn["turn_id"], "echo_registered": True},
            )
            via = "reply"
        else:
            sent = service.send(
                {
                    "receive_id_type": "chat_id",
                    "receive_id": str(turn["open_chat_id"]),
                    "card": {"kind": "raw", "card": card},
                    "uuid": uuid_str,
                },
                call_context={"origin": "internal", "turn_id": turn["turn_id"], "echo_registered": True},
            )
            via = "send"
        msg_id = str(sent.get("message_id") or "")
        storage.card_echo_complete(echo_id, om_id=msg_id, in_flight=False)
        return {"delivered": True, "message_id": msg_id, "via": via}
    except Exception as exc:
        if is_uncertain_card_delivery_error(exc):
            storage.card_echo_complete(echo_id, in_flight=False)
            return {"delivered": False, "uncertain": True, "error": str(exc)}
        storage.card_echo_complete(echo_id, remove=True)
        return {"delivered": False, "uncertain": False, "fallback_native": True, "error": str(exc)}
