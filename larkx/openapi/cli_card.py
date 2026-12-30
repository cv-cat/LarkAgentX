"""`lark card` 全部 17 个用户态 OpenAPI 卡片子命令实现与参数护栏。"""
from __future__ import annotations

import argparse
import base64
import json
import mimetypes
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


def _read_json_arg(raw_json: Optional[str], file_path: Optional[str], label: str) -> Any:
    if raw_json is not None:
        try:
            return json.loads(raw_json)
        except Exception as exc:
            raise UserOpenApiServiceError(
                code="USER_OPEN_API_INVALID_INPUT",
                message=f"invalid {label} JSON: {exc}",
                status_code=400,
            ) from exc
    if file_path:
        try:
            return json.loads(Path(file_path).read_text(encoding="utf-8"))
        except Exception as exc:
            raise UserOpenApiServiceError(
                code="USER_OPEN_API_INVALID_INPUT",
                message=f"failed to read {label} file {file_path}: {exc}",
                status_code=400,
            ) from exc
    return None


def _read_markdown_arg(markdown: Optional[str], markdown_file: Optional[str]) -> Optional[str]:
    if markdown is not None:
        if markdown == "-":
            return sys.stdin.read()
        return markdown
    if markdown_file:
        try:
            return Path(markdown_file).read_text(encoding="utf-8")
        except Exception as exc:
            raise UserOpenApiServiceError(
                code="USER_OPEN_API_INVALID_INPUT",
                message=f"failed to read markdown file {markdown_file}: {exc}",
                status_code=400,
            ) from exc
    return None


def _build_card_body_from_args(args: argparse.Namespace) -> dict[str, Any]:
    out: dict[str, Any] = {}
    md = _read_markdown_arg(getattr(args, "markdown", None), getattr(args, "markdown_file", None))
    preset = _read_json_arg(getattr(args, "preset_json", None), getattr(args, "preset_file", None), "preset")
    raw_card = _read_json_arg(getattr(args, "card_json", None), getattr(args, "card_file", None), "card")
    template_id = getattr(args, "template_id", None)
    card_id = getattr(args, "card_id", None)

    if md is not None:
        card_obj: dict[str, Any] = {"kind": "markdown", "markdown": md}
        for key in ("mode", "layout", "title", "subtitle", "footer"):
            val = getattr(args, key, None)
            if val is not None:
                card_obj[key] = val
        if getattr(args, "allow_structured_card_block", False):
            card_obj["allow_structured_card_block"] = True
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

    if getattr(args, "msg_type", None):
        out["msg_type"] = args.msg_type
    if getattr(args, "content", None) is not None:
        out["content"] = args.content
    return out


def _add_card_payload_flags(p: argparse.ArgumentParser, *, include_non_card: bool = False) -> None:
    p.add_argument("--markdown", help="Markdown 正文（写 - 从 stdin 读取）")
    p.add_argument("--markdown-file", help="从文件读取 Markdown 正文")
    p.add_argument("--preset-json", help="Schema 2.0 预设 JSON（report/chart/table/collapsible/action/form/progress）")
    p.add_argument("--preset-file", help="从文件读取预设 JSON")
    p.add_argument("--card-json", help="原始 Schema 2.0 卡片 JSON")
    p.add_argument("--card-file", help="从文件读取原始卡片 JSON")
    p.add_argument("--template-id", help="飞书卡片模板 ID")
    p.add_argument("--template-version", help="卡片模板版本名")
    p.add_argument("--template-var", help="卡片模板变量 JSON")
    p.add_argument("--card-id", help="CardKit card_id")
    p.add_argument("--mode", choices=["general", "stand-in"], default=None)
    p.add_argument("--layout", choices=["result", "progress", "risk", "blocked", "handoff"], default=None)
    p.add_argument("--title", default=None)
    p.add_argument("--subtitle", default=None)
    p.add_argument("--footer", default=None)
    p.add_argument("--allow-structured-card-block", action="store_true")
    p.add_argument("--forbid-interactive", action="store_true")
    if include_non_card:
        p.add_argument("--msg-type", default=None, help="非卡片消息类型（如 text/post/image/file）")
        p.add_argument("--content", default=None, help="非卡片消息 content JSON 字符串")


def register_card_subparser(sub: Any, acct: argparse.ArgumentParser, sub_acct: argparse.ArgumentParser, cmd_fn: Callable[[argparse.Namespace], int]) -> None:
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
    cb = q.add_mutually_exclusive_group()
    cb.add_argument("--callback-listener", dest="callback_listener_enabled", action="store_true", default=None)
    cb.add_argument("--no-callback-listener", dest="callback_listener_enabled", action="store_false")
    q.add_argument("--oauth-redirect-uri", help="OAuth 默认 redirect_uri（空字符串清空）")

    # 3. oauth-url
    q = csub.add_parser("oauth-url", parents=[sub_acct], help="生成 OAuth 2.0 授权链接")
    q.add_argument("--redirect-uri", default=None)
    q.add_argument("--state", default=None)
    q.add_argument("--scope", action="append", default=[], help="可重复指定 OAuth scope")

    # 4. oauth-exchange
    q = csub.add_parser("oauth-exchange", parents=[sub_acct], help="用授权 code 换取 UAT")
    q.add_argument("code")
    q.add_argument("--redirect-uri", default=None)

    # 5. refresh
    csub.add_parser("refresh", parents=[sub_acct], help="手动刷新 UAT")

    # 6. validate
    q = csub.add_parser("validate", parents=[sub_acct], help="离线无副作用校验卡片 / Markdown 编译预览")
    _add_card_payload_flags(q)
    q.add_argument("--reserve-bytes", type=int, default=None)

    # 7. send
    q = csub.add_parser("send", parents=[sub_acct], help="以本人身份发送卡片或消息")
    q.add_argument("--to-type", choices=["self", "chat_id", "open_id", "union_id", "user_id", "email"], default=None)
    q.add_argument("--to", default=None, help="目标 ID（传 --to 时必须同时传 --to-type）")
    _add_card_payload_flags(q, include_non_card=True)
    q.add_argument("--uuid", default=None)

    # 8. reply
    q = csub.add_parser("reply", parents=[sub_acct], help="以本人身份回复消息（支持话题内回复）")
    q.add_argument("message_id", help="目标消息 om_... ID")
    th = q.add_mutually_exclusive_group()
    th.add_argument("--in-thread", "--reply-in-thread", dest="reply_in_thread", action="store_true", default=None)
    th.add_argument("--no-thread", dest="reply_in_thread", action="store_false")
    _add_card_payload_flags(q, include_non_card=True)
    q.add_argument("--uuid", default=None)

    # 9. patch
    q = csub.add_parser("patch", parents=[sub_acct], help="原地更新已发卡片")
    q.add_argument("message_id", help="卡片消息 om_... ID")
    _add_card_payload_flags(q)

    # 10. recall
    q = csub.add_parser("recall", parents=[sub_acct], help="以本人身份撤回消息")
    q.add_argument("message_id")

    # 11. stream
    q = csub.add_parser("stream", parents=[sub_acct], help="启动双轨流式卡片（CardKit + UAT PATCH 自动降级）")
    q.add_argument("--to-type", choices=["self", "chat_id", "open_id", "union_id", "user_id", "email"], default=None)
    q.add_argument("--to", default=None)
    q.add_argument("--reply-to", dest="reply_to_message_id", default=None)
    th2 = q.add_mutually_exclusive_group()
    th2.add_argument("--in-thread", "--reply-in-thread", dest="reply_in_thread", action="store_true", default=None)
    th2.add_argument("--no-thread", dest="reply_in_thread", action="store_false")
    q.add_argument("--mode", choices=["auto", "cardkit", "patch"], default="auto")
    q.add_argument("--title", default="实时输出")
    q.add_argument("--header-template", default=None)
    q.add_argument("--initial", dest="initial_content", default="正在生成...")
    q.add_argument("--element-id", default="stream_markdown")
    q.add_argument("--chunk", action="append", default=[], help="追加流式分片（可重复，完整保留逗号/空格/换行）")
    fin = q.add_mutually_exclusive_group()
    fin.add_argument("--finalize", dest="finalize", action="store_true", default=None)
    fin.add_argument("--no-finalize", dest="finalize", action="store_false")
    q.add_argument("--chunk-delay-ms", type=int, default=0)
    q.add_argument("--no-fallback", action="store_true", help="禁用 CardKit 失败时自动降级 UAT PATCH")
    q.add_argument("--uuid", default=None)

    # 12. stream-update
    q = csub.add_parser("stream-update", parents=[sub_acct], help="向已有流式卡片推送内容或收尾")
    q.add_argument("stream_id")
    q.add_argument("content")
    q.add_argument("--finalize", action="store_true")
    q.add_argument("--status", choices=["running", "done", "failed"], default=None)
    q.add_argument("--title", default=None)

    # 13. upload-image
    q = csub.add_parser("upload-image", parents=[sub_acct], help="用 UAT 上传图片拿 image_key")
    q.add_argument("path")
    q.add_argument("--image-type", choices=["message", "avatar"], default="message")

    # 14. upload-file
    q = csub.add_parser("upload-file", parents=[sub_acct], help="用 UAT 上传文件/音频拿 file_key")
    q.add_argument("path")
    q.add_argument("--file-type", required=True, choices=["opus", "mp4", "pdf", "doc", "xls", "ppt", "stream"])
    q.add_argument("--duration", type=int, default=None)

    # 15. callbacks
    q = csub.add_parser("callbacks", parents=[sub_acct], help="查看收到的 card.action.trigger 回调记录")
    q.add_argument("--limit", type=int, default=50)

    # 16. callback-reply
    q = csub.add_parser("callback-reply", parents=[sub_acct], help="通过 token 或 message_id 回写更新回调卡片")
    q.add_argument("--message-id", default=None)
    q.add_argument("--token", default=None)
    _add_card_payload_flags(q)

    # 17. probe
    q = csub.add_parser("probe", parents=[sub_acct], help="运行 4 项飞书边界实测探针")
    q.add_argument(
        "--probe",
        action="append",
        dest="probes",
        choices=["self_card", "group_without_bot", "callback_route", "cardkit_stream"],
        default=[],
    )
    q.add_argument("--chat-id", default=None, help="group_without_bot 探针目标群 oc_...")
    q.add_argument("--to-type", choices=["self", "chat_id", "open_id", "union_id", "user_id", "email"], default=None)
    q.add_argument("--to", default=None)
    q.add_argument("--cleanup", action="store_true", help="探针结束后自动撤回测试卡片")
    q.add_argument("--chunk", action="append", default=[], help="自定义 cardkit_stream 分片（可重复）")

    p.set_defaults(fn=cmd_fn)


def run_card_command(
    args: argparse.Namespace,
    *,
    service: Optional[UserOpenApiService] = None,
) -> int:
    svc = service or create_account_openapi_service(getattr(args, "account", None))
    action = args.card_action
    turn_id = os.environ.get("LARKX_TURN_ID") if os.environ.get("LARKX_AGENT") == "1" else None

    try:
        if action == "status":
            _print_json(svc.status())
            return 0

        if action == "config":
            upd: dict[str, Any] = {}
            if args.enable:
                upd["enabled"] = True
            elif args.disable:
                upd["enabled"] = False
            for k in ("domain", "app_id", "app_secret", "user_access_token", "refresh_token", "callback_listener_enabled", "oauth_redirect_uri"):
                v = getattr(args, k, None)
                if v is not None:
                    upd[k] = v
            _print_json(svc.update_config(upd))
            return 0

        if action == "oauth-url":
            payload: dict[str, Any] = {}
            if args.redirect_uri:
                payload["redirect_uri"] = args.redirect_uri
            if args.state:
                payload["state"] = args.state
            if args.scope:
                payload["scopes"] = args.scope
            _print_json(svc.oauth_authorize_url(payload))
            return 0

        if action == "oauth-exchange":
            payload = {"code": args.code}
            if args.redirect_uri:
                payload["redirect_uri"] = args.redirect_uri
            _print_json(svc.exchange_oauth_code(payload))
            return 0

        if action == "refresh":
            _print_json(svc.refresh_token())
            return 0

        if action == "validate":
            body = _build_card_body_from_args(args)
            val_in: dict[str, Any] = {
                "mode": args.mode or "general",
                "allow_structured_card_block": bool(args.allow_structured_card_block),
                "forbid_interactive_controls": bool(args.forbid_interactive),
            }
            if args.layout:
                val_in["layout"] = args.layout
            if args.title:
                val_in["title"] = args.title
            if args.subtitle:
                val_in["subtitle"] = args.subtitle
            if args.footer:
                val_in["footer"] = args.footer
            if args.reserve_bytes is not None:
                val_in["reserve_bytes"] = args.reserve_bytes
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
            body = _build_card_body_from_args(args)
            body["receive_id_type"] = to_type
            if to_id:
                body["receive_id"] = to_id
            if args.uuid:
                body["uuid"] = args.uuid
            res = svc.send(body)
            if turn_id:
                st = Storage(account_id=getattr(args, "account", None))
                try:
                    st.turn_mark_external_card_sent(turn_id)
                    cleanup_turn_progress_card(st, svc, turn_id)
                finally:
                    st.close()
            _print_json(res)
            return 0

        if action == "reply":
            eff_in_thread = assert_stand_in_thread_guard(action="reply", reply_in_thread=args.reply_in_thread)
            body = _build_card_body_from_args(args)
            if eff_in_thread is not None:
                body["reply_in_thread"] = eff_in_thread
            if args.uuid:
                body["uuid"] = args.uuid
            res = svc.reply(args.message_id, body)
            if turn_id:
                st = Storage(account_id=getattr(args, "account", None))
                try:
                    st.turn_mark_external_card_sent(turn_id)
                    cleanup_turn_progress_card(st, svc, turn_id)
                finally:
                    st.close()
            _print_json(res)
            return 0

        if action == "patch":
            body = _build_card_body_from_args(args)
            _print_json(svc.patch(args.message_id, body))
            return 0

        if action == "recall":
            _print_json(svc.recall(args.message_id))
            return 0

        if action == "stream":
            to_type, to_id = _normalize_target_flags(args)
            has_reply_to = bool(args.reply_to_message_id)
            eff_in_thread = assert_stand_in_thread_guard(
                action="stream",
                receive_id_type=to_type,
                receive_id=to_id,
                reply_in_thread=args.reply_in_thread,
                has_reply_to=has_reply_to,
            )
            payload = {
                "receive_id_type": to_type,
                "mode": args.mode,
                "title": args.title,
                "initial_content": args.initial_content,
                "element_id": args.element_id,
                "fallback_on_cardkit_error": not args.no_fallback,
                "chunk_delay_ms": args.chunk_delay_ms,
            }
            if to_id:
                payload["receive_id"] = to_id
            if args.reply_to_message_id:
                payload["reply_to_message_id"] = args.reply_to_message_id
            if eff_in_thread is not None:
                payload["reply_in_thread"] = eff_in_thread
            if args.header_template:
                payload["header_template"] = args.header_template
            if args.chunk:
                payload["chunks"] = list(args.chunk)
            if args.finalize is not None:
                payload["finalize"] = args.finalize
            if args.uuid:
                payload["uuid"] = args.uuid
            res = svc.start_stream(payload)
            if turn_id:
                st = Storage(account_id=getattr(args, "account", None))
                try:
                    st.turn_mark_external_card_sent(turn_id)
                    cleanup_turn_progress_card(st, svc, turn_id)
                finally:
                    st.close()
            _print_json(res)
            return 0

        if action == "stream-update":
            payload = {"content": args.content, "finalize": bool(args.finalize)}
            if args.status:
                payload["status"] = args.status
            if args.title:
                payload["title"] = args.title
            _print_json(svc.update_stream(args.stream_id, payload))
            return 0

        if action == "upload-image":
            p = Path(args.path)
            raw_b64 = base64.b64encode(p.read_bytes()).decode("ascii")
            ctype = mimetypes.guess_type(str(p))[0] or "application/octet-stream"
            _print_json(svc.upload_image({
                "data": raw_b64,
                "image_type": args.image_type,
                "file_name": p.name,
                "content_type": ctype,
            }))
            return 0

        if action == "upload-file":
            p = Path(args.path)
            raw_b64 = base64.b64encode(p.read_bytes()).decode("ascii")
            ctype = mimetypes.guess_type(str(p))[0] or "application/octet-stream"
            payload = {
                "data": raw_b64,
                "file_type": args.file_type,
                "file_name": p.name,
                "content_type": ctype,
            }
            if args.duration is not None:
                payload["duration"] = args.duration
            _print_json(svc.upload_file(payload))
            return 0

        if action == "callbacks":
            _print_json(svc.list_callbacks(limit=args.limit))
            return 0

        if action == "callback-reply":
            body = _build_card_body_from_args(args)
            if args.message_id:
                body["message_id"] = args.message_id
            if args.token:
                body["token"] = args.token
            _print_json(svc.reply_to_callback(body))
            return 0

        if action == "probe":
            to_type, to_id = _normalize_target_flags(args)
            if args.chat_id:
                assert_stand_in_thread_guard(
                    action="send",
                    receive_id_type="chat_id",
                    receive_id=args.chat_id,
                )
            if to_type == "chat_id" and to_id:
                assert_stand_in_thread_guard(
                    action="send",
                    receive_id_type="chat_id",
                    receive_id=to_id,
                )
            payload = {
                "probes": list(args.probes) if args.probes else ["self_card"],
                "cleanup": bool(args.cleanup),
            }
            if args.chat_id:
                payload["chat_id"] = args.chat_id
            if args.to_type is not None:
                payload["receive_id_type"] = to_type
            if to_id:
                payload["receive_id"] = to_id
            if args.chunk:
                payload["stream_chunks"] = list(args.chunk)
            res = svc.probe(payload)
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
