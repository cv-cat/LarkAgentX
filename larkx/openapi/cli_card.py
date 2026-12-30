"""`lark card` 11 个核心用户态 OpenAPI 卡片子命令实现与参数护栏。"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Callable, Optional

from pydantic import ValidationError

from ..storage import Storage
from .service import UserOpenApiService, UserOpenApiServiceError
from .turn_guard import (
    assert_stand_in_thread_guard,
    cleanup_turn_progress_card,
    create_account_openapi_service,
)


def _print_json(obj: Any) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2, default=str))


def _print_error(code: str, message: str, details: Optional[dict[str, Any]] = None) -> None:
    payload: dict[str, Any] = {"error": {"code": code, "message": message}}
    if details:
        payload["error"]["details"] = details
    print(json.dumps(payload, ensure_ascii=False, indent=2), file=sys.stderr)


def _normalize_target_flags(args: argparse.Namespace) -> tuple[str, Optional[str]]:
    """防误发护栏：传 --to 时必须显式指定 --to-type，严禁隐式兜底 self。"""
    to = getattr(args, "to", None)
    to_type = getattr(args, "to_type", None)
    if to and not to_type:
        raise UserOpenApiServiceError(
            code="USER_OPEN_API_INVALID_TARGET",
            message="--to requires explicit --to-type (chat_id/open_id/union_id/user_id/email); refusing implicit 'self' fallback",
            status_code=400,
        )
    if not to_type:
        return "self", None
    if to_type != "self" and not to:
        raise UserOpenApiServiceError(
            code="USER_OPEN_API_MISSING_TARGET",
            message=f"--to is required when --to-type={to_type}",
            status_code=400,
        )
    return str(to_type), str(to) if to else None


def _read_text_file(file_path: str, label: str) -> str:
    try:
        return Path(file_path).read_text(encoding="utf-8")
    except Exception as exc:
        raise UserOpenApiServiceError(
            code="USER_OPEN_API_INVALID_INPUT",
            message=f"failed to read {label} file {file_path}: {exc}",
            status_code=400,
        ) from exc


def _read_json_arg(raw_json: Optional[str], file_path: Optional[str], label: str) -> Any:
    text = raw_json if raw_json is not None else (_read_text_file(file_path, label) if file_path else None)
    if text is None:
        return None
    try:
        return json.loads(text)
    except Exception as exc:
        raise UserOpenApiServiceError(
            code="USER_OPEN_API_INVALID_INPUT",
            message=f"invalid {label} JSON: {exc}",
            status_code=400,
        ) from exc


def _read_markdown_arg(markdown: Optional[str], markdown_file: Optional[str]) -> Optional[str]:
    if markdown is not None:
        return sys.stdin.read() if markdown == "-" else markdown
    return _read_text_file(markdown_file, "markdown") if markdown_file else None


def _pick_attrs(args: argparse.Namespace, *keys: str) -> dict[str, Any]:
    return {k: v for k in keys if (v := getattr(args, k, None)) is not None}


def _build_card_body_from_args(args: argparse.Namespace) -> dict[str, Any]:
    out: dict[str, Any] = {}
    md = _read_markdown_arg(getattr(args, "markdown", None), getattr(args, "markdown_file", None))
    preset = _read_json_arg(getattr(args, "preset_json", None), getattr(args, "preset_file", None), "preset")
    raw_card = _read_json_arg(getattr(args, "card_json", None), getattr(args, "card_file", None), "card")
    template_id = getattr(args, "template_id", None)
    card_id = getattr(args, "card_id", None)

    if md is not None:
        card_obj: dict[str, Any] = {"kind": "markdown", "markdown": md, **_pick_attrs(args, "mode", "layout", "title", "subtitle", "footer")}
        if getattr(args, "forbid_interactive", False):
            card_obj["forbid_interactive_controls"] = True
        out["card"] = card_obj
    elif preset is not None:
        out["preset"] = preset
    elif raw_card is not None:
        out["card"] = {"kind": "raw", "card": raw_card}
    elif template_id:
        tpl: dict[str, Any] = {"kind": "template", "template_id": template_id}
        if getattr(args, "template_version", None):
            tpl["template_version_name"] = args.template_version
        if getattr(args, "template_var", None):
            tpl["template_variable"] = _read_json_arg(args.template_var, None, "template_var")
        out["card"] = tpl
    elif card_id:
        out["card"] = {"kind": "card_id", "card_id": card_id}

    out.update(_pick_attrs(args, "msg_type", "content"))
    return out


def _add_card_payload_flags(p: argparse.ArgumentParser, *, include_non_card: bool = False) -> None:
    p.add_argument("--markdown", help="Markdown 正文（写 - 从 stdin 读取）")
    p.add_argument("--markdown-file", help="从文件读取 Markdown 正文")
    p.add_argument("--preset-json", help="Schema 2.0 进度卡预设 JSON（progress）")
    p.add_argument("--preset-file", help="从文件读取预设 JSON")
    p.add_argument("--card-json", help="原始 Schema 2.0 卡片 JSON")
    p.add_argument("--card-file", help="从文件读取原始卡片 JSON")
    p.add_argument("--template-id", help="飞书卡片模板 ID")
    p.add_argument("--template-version", help="卡片模板版本名")
    p.add_argument("--template-var", help="卡片模板变量 JSON")
    p.add_argument("--card-id", help="卡片实体 card_id")
    p.add_argument("--mode", choices=["general", "stand-in"], default=None)
    p.add_argument("--layout", choices=["result", "progress", "risk", "blocked", "handoff"], default=None)
    p.add_argument("--title", default=None)
    p.add_argument("--subtitle", default=None)
    p.add_argument("--footer", default=None)
    p.add_argument("--forbid-interactive", action="store_true")
    if include_non_card:
        p.add_argument("--msg-type", default=None, help="非卡片消息类型（如 text/post/image/file）")
        p.add_argument("--content", default=None, help="非卡片消息 content JSON 字符串")


def _add_target_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument("--to-type", choices=["self", "chat_id", "open_id", "union_id", "user_id", "email"], default=None)
    p.add_argument("--to", default=None, help="目标 ID（传 --to 时必须同时传 --to-type）")


def _add_thread_flags(p: argparse.ArgumentParser) -> None:
    th = p.add_mutually_exclusive_group()
    th.add_argument("--in-thread", "--reply-in-thread", dest="reply_in_thread", action="store_true", default=None)
    th.add_argument("--no-thread", dest="reply_in_thread", action="store_false")


def register_card_subparser(
    sub: Any,
    acct: argparse.ArgumentParser,
    sub_acct: argparse.ArgumentParser,
    cmd_fn: Callable[[argparse.Namespace], int],
) -> None:
    p = sub.add_parser("card", parents=[acct], help="用户态 OpenAPI（send_as_user）自定义交互卡片")
    csub = p.add_subparsers(dest="card_action", required=True)

    # 1. status
    csub.add_parser("status", parents=[sub_acct], help="查看用户态 OpenAPI 状态与脱敏凭据信息")

    # 2. config (严禁提供 --token-file)
    q = csub.add_parser("config", parents=[sub_acct], help="更新用户态 OpenAPI 配置（token_file 仅限环境变量配置）")
    en = q.add_mutually_exclusive_group()
    en.add_argument("--enable", action="store_true", help="开启用户态 OpenAPI 总开关")
    en.add_argument("--disable", action="store_true", help="关闭用户态 OpenAPI 总开关")
    q.add_argument("--domain", help="feishu | lark | 白名单 HTTPS 开放平台源")
    q.add_argument("--app-id", help="自建应用 App ID（空字符串清空）")
    q.add_argument("--app-secret", help="自建应用 App Secret（空字符串清空）")
    q.add_argument("--uat", dest="user_access_token", help="直接配置 UAT（上限 16,384 字符；空字符串清空）")
    q.add_argument("--refresh-token", help="配置 OAuth refresh_token（空字符串清空）")

    # 3. refresh
    csub.add_parser("refresh", parents=[sub_acct], help="手动刷新 UAT")

    # 4. validate
    q = csub.add_parser("validate", parents=[sub_acct], help="离线无副作用校验卡片 / Markdown 编译预览")
    _add_card_payload_flags(q)
    q.add_argument("--reserve-bytes", type=int, default=None)

    # 5. send
    q = csub.add_parser("send", parents=[sub_acct], help="以本人身份发送卡片或消息")
    _add_target_flags(q)
    _add_card_payload_flags(q, include_non_card=True)
    q.add_argument("--uuid", default=None)

    # 6. reply
    q = csub.add_parser("reply", parents=[sub_acct], help="以本人身份回复消息（支持话题内回复）")
    q.add_argument("message_id", help="目标消息 om_... ID")
    _add_thread_flags(q)
    _add_card_payload_flags(q, include_non_card=True)
    q.add_argument("--uuid", default=None)

    # 7. patch
    q = csub.add_parser("patch", parents=[sub_acct], help="原地更新已发卡片")
    q.add_argument("message_id", help="卡片消息 om_... ID")
    _add_card_payload_flags(q)

    # 8. recall
    q = csub.add_parser("recall", parents=[sub_acct], help="以本人身份撤回消息")
    q.add_argument("message_id")

    # 9. stream (单轨 UAT PATCH 准流式)
    q = csub.add_parser("stream", parents=[sub_acct], help="启动 UAT PATCH 准流式卡片")
    _add_target_flags(q)
    q.add_argument("--reply-to", dest="reply_to_message_id", default=None)
    _add_thread_flags(q)
    q.add_argument("--title", default="实时输出")
    q.add_argument("--initial", dest="initial_content", default="正在生成...")
    q.add_argument("--chunk", action="append", default=[], help="追加流式分片（可重复，完整保留逗号/空格/换行）")
    fin = q.add_mutually_exclusive_group()
    fin.add_argument("--finalize", dest="finalize", action="store_true", default=None)
    fin.add_argument("--no-finalize", dest="finalize", action="store_false")
    q.add_argument("--chunk-delay-ms", type=int, default=0)
    q.add_argument("--uuid", default=None)

    # 10. stream-update
    q = csub.add_parser("stream-update", parents=[sub_acct], help="向已有流式卡片推送内容或收尾")
    q.add_argument("stream_id")
    q.add_argument("content")
    q.add_argument("--finalize", action="store_true")
    q.add_argument("--status", choices=["running", "done", "failed"], default=None)
    q.add_argument("--title", default=None)

    # 11. probe (仅保留 self_card 连通性自检)
    q = csub.add_parser("probe", parents=[sub_acct], help="运行 self_card 连通性自检探针（本人发卡 -> PATCH -> 可选撤回）")
    q.add_argument("--probe", action="append", dest="probes", choices=["self_card"], default=[])
    q.add_argument("--cleanup", action="store_true", help="探针结束后自动撤回测试卡片")

    p.set_defaults(fn=cmd_fn)


def _mark_turn_card_sent(account: Optional[str], svc: UserOpenApiService, turn_id: Optional[str]) -> None:
    if not turn_id:
        return
    st = Storage(account_id=account)
    try:
        st.turn_mark_external_card_sent(turn_id)
        cleanup_turn_progress_card(st, svc, turn_id)
    finally:
        st.close()


def run_card_command(
    args: argparse.Namespace,
    *,
    service: Optional[UserOpenApiService] = None,
) -> int:
    account = getattr(args, "account", None)
    svc = service or create_account_openapi_service(account)
    action = args.card_action
    turn_id = os.environ.get("LARKX_TURN_ID") if os.environ.get("LARKX_AGENT") == "1" else None

    try:
        if action == "status":
            _print_json(svc.status())
            return 0

        if action == "config":
            upd = _pick_attrs(args, "domain", "app_id", "app_secret", "user_access_token", "refresh_token")
            if args.enable:
                upd["enabled"] = True
            elif args.disable:
                upd["enabled"] = False
            _print_json(svc.update_config(upd))
            return 0

        if action == "refresh":
            _print_json(svc.refresh_token())
            return 0

        if action == "validate":
            body = _build_card_body_from_args(args)
            val_in: dict[str, Any] = {
                "mode": args.mode or "general",
                "forbid_interactive_controls": bool(args.forbid_interactive),
                **_pick_attrs(args, "layout", "title", "subtitle", "footer", "reserve_bytes"),
            }
            if "card" in body and body["card"].get("kind") == "markdown":
                val_in["markdown"] = body["card"]["markdown"]
            elif "card" in body and body["card"].get("kind") == "raw":
                val_in["raw"] = body["card"]["card"]
            elif "preset" in body:
                val_in["preset"] = body["preset"]
            elif "card" in body:
                val_in["card"] = body["card"]
            res = svc.validate(val_in)
            _print_json(res)
            return 0 if res.get("valid") else 1

        if action == "send":
            to_type, to_id = _normalize_target_flags(args)
            assert_stand_in_thread_guard(action="send", receive_id_type=to_type, receive_id=to_id)
            body = {**_build_card_body_from_args(args), "receive_id_type": to_type, **_pick_attrs(args, "uuid")}
            if to_id:
                body["receive_id"] = to_id
            res = svc.send(body)
            _mark_turn_card_sent(account, svc, turn_id)
            _print_json(res)
            return 0

        if action == "reply":
            eff_in_thread = assert_stand_in_thread_guard(action="reply", reply_in_thread=args.reply_in_thread)
            body = {**_build_card_body_from_args(args), **_pick_attrs(args, "uuid")}
            if eff_in_thread is not None:
                body["reply_in_thread"] = eff_in_thread
            res = svc.reply(args.message_id, body)
            _mark_turn_card_sent(account, svc, turn_id)
            _print_json(res)
            return 0

        if action == "patch":
            _print_json(svc.patch(args.message_id, _build_card_body_from_args(args)))
            return 0

        if action == "recall":
            _print_json(svc.recall(args.message_id))
            return 0

        if action == "stream":
            to_type, to_id = _normalize_target_flags(args)
            eff_in_thread = assert_stand_in_thread_guard(
                action="stream",
                receive_id_type=to_type,
                receive_id=to_id,
                reply_in_thread=args.reply_in_thread,
                has_reply_to=bool(args.reply_to_message_id),
            )
            payload: dict[str, Any] = {
                "receive_id_type": to_type,
                "title": args.title,
                "initial_content": args.initial_content,
                "chunk_delay_ms": args.chunk_delay_ms,
                **_pick_attrs(args, "reply_to_message_id", "finalize", "uuid"),
            }
            if to_id:
                payload["receive_id"] = to_id
            if eff_in_thread is not None:
                payload["reply_in_thread"] = eff_in_thread
            if args.chunk:
                payload["chunks"] = list(args.chunk)
            res = svc.start_stream(payload)
            _mark_turn_card_sent(account, svc, turn_id)
            _print_json(res)
            return 0

        if action == "stream-update":
            payload = {"content": args.content, "finalize": bool(args.finalize), **_pick_attrs(args, "status", "title")}
            _print_json(svc.update_stream(args.stream_id, payload))
            return 0

        if action == "probe":
            res = svc.probe({"probes": ["self_card"], "cleanup": bool(args.cleanup)})
            _print_json(res)
            return 0 if res.get("ok") else 1

        _print_error("USER_OPEN_API_INVALID_INPUT", f"unknown card action: {action}")
        return 2
    except UserOpenApiServiceError as exc:
        _print_error(exc.code, exc.message, exc.details)
        return 2 if exc.code in ("USER_OPEN_API_INVALID_TARGET", "USER_OPEN_API_STAND_IN_THREAD_REQUIRED") else 1
    except ValidationError as exc:
        _print_error("USER_OPEN_API_INVALID_INPUT", str(exc.errors()[0].get("msg") or exc))
        return 2
    except OSError as exc:
        _print_error("USER_OPEN_API_IO_ERROR", str(exc))
        return 1
