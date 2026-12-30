from __future__ import annotations

import argparse
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest import mock

os.environ["LARKX_NO_DOTENV"] = "1"

from larkx.openapi.cli_card import register_card_subparser, run_card_command
from larkx.openapi.config import UserOpenApiEnvConfig
from larkx.openapi.service import UserOpenApiService
from larkx.openapi.transport import UserOpenApiTransport


class _FakeResponse:
    def __init__(self, status_code: int, body: Any):
        self.status_code = status_code
        self.reason = "OK" if status_code == 200 else "ERR"
        self.headers = {"content-type": "application/json", "x-tt-logid": "log_cli_1"}
        self.text = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)


class TestCliCardCommands(unittest.TestCase):
    def _build_parser(self) -> argparse.ArgumentParser:
        parser = argparse.ArgumentParser(prog="lark")
        sub = parser.add_subparsers(dest="cmd", required=True)
        acct = argparse.ArgumentParser(add_help=False)
        acct.add_argument("--account", default=None)
        sub_acct = argparse.ArgumentParser(add_help=False)
        sub_acct.add_argument("--account", default=argparse.SUPPRESS)
        register_card_subparser(sub, acct, sub_acct, lambda a: 0)
        return parser

    def _run(self, svc: UserOpenApiService, argv: list[str], env_override: dict[str, str] | None = None) -> tuple[int, str, str]:
        parser = self._build_parser()
        args = parser.parse_args(["card", *argv])
        out_buf, err_buf = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env_override or {}, clear=False):
            with redirect_stdout(out_buf), redirect_stderr(err_buf):
                rc = run_card_command(args, service=svc)
        return rc, out_buf.getvalue(), err_buf.getvalue()

    def test_to_without_to_type_rejected_and_config_has_no_token_file(self) -> None:
        parser = self._build_parser()
        # config MUST NOT accept --token-file
        with self.assertRaises(SystemExit):
            with redirect_stderr(io.StringIO()):
                parser.parse_args(["card", "config", "--token-file", "/tmp/tok.json"])

        with tempfile.TemporaryDirectory() as tmp:
            calls: list[str] = []
            svc = UserOpenApiService(
                account_id="default",
                data_dir=Path(tmp),
                env_config=UserOpenApiEnvConfig(enabled=True, user_access_token="u-1"),
                transport=UserOpenApiTransport(request_fn=lambda m, u, **kw: (calls.append(u), _FakeResponse(200, {"code": 0, "data": {}}))[1]),
                sleep_fn=lambda _s: None,
            )
            for cmd in (
                ["send", "--to", "oc_123", "--markdown", "hi"],
                ["stream", "--to", "oc_123"],
                ["probe", "--probe", "callback_route", "--to", "oc_123"],
            ):
                rc, _, err = self._run(svc, cmd)
                self.assertEqual(rc, 2)
                self.assertIn("USER_OPEN_API_INVALID_TARGET", err)
            self.assertEqual(calls, [])

    def test_chunk_preserves_commas_spaces_newlines_and_thread_guard_blocks_group_leaks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            seen_chunks: list[str] = []
            reply_bodies: list[dict[str, Any]] = []

            def req(method: str, url: str, **kw: Any) -> _FakeResponse:
                body = kw.get("json") or {}
                if "/user_info" in url:
                    return _FakeResponse(200, {"code": 0, "data": {"open_id": "ou_self"}})
                if "/reply" in url:
                    reply_bodies.append(body)
                    return _FakeResponse(200, {"code": 0, "msg": "ok", "data": {"message_id": "om_reply_1"}})
                if method == "PATCH" and "/im/v1/messages/" in url:
                    card = json.loads(body["content"])
                    seen_chunks.append(card["body"]["elements"][0]["content"])
                    return _FakeResponse(200, {"code": 0, "msg": "ok", "data": {}})
                if method == "POST" and "/im/v1/messages" in url:
                    return _FakeResponse(200, {"code": 0, "msg": "ok", "data": {"message_id": "om_stream_1"}})
                return _FakeResponse(200, {"code": 0, "msg": "ok", "data": {}})

            svc = UserOpenApiService(
                account_id="default",
                data_dir=Path(tmp),
                env_config=UserOpenApiEnvConfig(enabled=True, user_access_token="u-1"),
                transport=UserOpenApiTransport(request_fn=req),
                sleep_fn=lambda _s: None,
            )

            # --chunk preserves commas, spaces, and newlines
            rc, out, _ = self._run(
                svc,
                ["stream", "--mode", "patch", "--chunk", "  hello, world\n", "--chunk", "a,b,c  ", "--finalize"],
            )
            self.assertEqual(rc, 0)
            self.assertIn("  hello, world\na,b,c  ", seen_chunks[-1])

            # StandInThreadGuard blocks group main chat sends and --no-thread replies
            guard_env = {
                "LARKX_AGENT": "1",
                "LARKX_THREAD_REQUIRED": "1",
                "LARKX_CHAT_ID": "730001",
                "LARKX_OPEN_CHAT_ID": "oc_grp_1",
            }
            rc_s, _, err_s = self._run(
                svc, ["send", "--to-type", "chat_id", "--to", "oc_grp_1", "--markdown", "hi"], env_override=guard_env
            )
            self.assertEqual(rc_s, 2)
            self.assertIn("USER_OPEN_API_STAND_IN_THREAD_REQUIRED", err_s)

            rc_r_bad, _, err_r_bad = self._run(
                svc, ["reply", "om_trigger", "--no-thread", "--markdown", "hi"], env_override=guard_env
            )
            self.assertEqual(rc_r_bad, 2)
            self.assertIn("USER_OPEN_API_STAND_IN_THREAD_REQUIRED", err_r_bad)

            # reply without --in-thread defaults to reply_in_thread=True under thread guard; --reply-in-thread alias also works!
            rc_r_ok, _, _ = self._run(
                svc, ["reply", "om_trigger", "--markdown", "ok"], env_override=guard_env
            )
            self.assertEqual(rc_r_ok, 0)
            self.assertTrue(reply_bodies[-1]["reply_in_thread"])

            rc_alias_r, _, _ = self._run(
                svc, ["reply", "om_trigger", "--reply-in-thread", "--markdown", "alias ok"]
            )
            self.assertEqual(rc_alias_r, 0)
            self.assertTrue(reply_bodies[-1]["reply_in_thread"])

            rc_alias_s, _, _ = self._run(
                svc, ["stream", "--mode", "patch", "--reply-to", "om_trigger", "--reply-in-thread", "--finalize"]
            )
            self.assertEqual(rc_alias_s, 0)
            self.assertTrue(reply_bodies[-1]["reply_in_thread"])

            # R2 P2-5: lark card probe respects StandInThreadGuard for group chat targets
            rc_p1, _, err_p1 = self._run(
                svc, ["probe", "--probe", "group_without_bot", "--chat-id", "oc_grp_1"], env_override=guard_env
            )
            self.assertEqual(rc_p1, 2)
            self.assertIn("USER_OPEN_API_STAND_IN_THREAD_REQUIRED", err_p1)
            rc_p2, _, err_p2 = self._run(
                svc, ["probe", "--probe", "cardkit_stream", "--to-type", "chat_id", "--to", " oc_grp_1 "], env_override=guard_env
            )
            self.assertEqual(rc_p2, 2)
            self.assertIn("USER_OPEN_API_STAND_IN_THREAD_REQUIRED", err_p2)

            # Offline validate works even when disabled
            svc.update_config({"enabled": False})
            rc_v, out_v, _ = self._run(svc, ["validate", "--mode", "stand-in", "--markdown", "**结论：**正常"])
            self.assertEqual(rc_v, 0)
            parsed_v = json.loads(out_v)
            self.assertTrue(parsed_v["valid"])

    def test_all_17_card_subcommands_registered(self) -> None:
        parser = self._build_parser()
        expected = {
            "status", "config", "oauth-url", "oauth-exchange", "refresh", "validate",
            "send", "reply", "patch", "recall", "stream", "stream-update",
            "upload-image", "upload-file", "callbacks", "callback-reply", "probe",
        }
        card_action = [a for a in parser._subparsers._group_actions[0]._name_parser_map["card"]._subparsers._group_actions][0]
        self.assertTrue(expected.issubset(set(card_action.choices.keys())))

    def test_cmd_send_transparent_upgrade_mention_media_uncertain_and_cmd_forward_guard(self) -> None:
        from larkx import accounts, cli, config
        from larkx.storage import Storage

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            with mock.patch.object(config, "DATA_DIR", home), mock.patch.object(
                config, "CREDENTIALS_PATH", home / "credentials.json"
            ), mock.patch.object(config, "DB_DEFAULT_PATH", home / "messages.db"), mock.patch.dict(
                os.environ, {"LARKX_STORAGE_URL": f"sqlite:///{home / 'messages.db'}"}, clear=False
            ):
                accounts.write_meta("default", {"name": "CLI测试"})
                st = Storage(account_id="default")
                turn = {
                    "turn_id": "trn_cli_1",
                    "chat_id": "730001",
                    "trigger_msg_id": "740001",
                    "thread_root_id": "740001",
                    "open_chat_id": "oc_grp_1",
                    "target_kind": "reply",
                    "target_om_id": "om_root_1",
                    "reply_in_thread": True,
                    "card_mode_active": True,
                    "thread_required": True,
                    "raw_footer": "",
                }
                st.turn_create(turn)
                st.close()

                base_env = {
                    "LARKX_AGENT": "1",
                    "LARKX_TURN_ID": "trn_cli_1",
                    "LARKX_THREAD_REQUIRED": "1",
                    "LARKX_THREAD_ROOT": "740001",
                    "LARKX_CHAT_ID": "730001",
                    "LARKX_OPEN_CHAT_ID": "oc_grp_1",
                }
                native_sends: list[dict[str, Any]] = []

                class _FakeClient:
                    def __init__(self, auth: Any) -> None:
                        self.auth = auth

                    def send(self, chat_id: str, **kw: Any) -> str:
                        native_sends.append({"chat_id": chat_id, **kw})
                        return f"75000{len(native_sends)}"

                    def get_user_name(self, uid: str, cid: str) -> str:
                        return "Alice"

                class _FakeAuth:
                    def __init__(self, account_id: Any = None) -> None:
                        self.user_id = "99999"

                def make_send_args(**kw: Any) -> argparse.Namespace:
                    defaults = dict(
                        account="default", chat_id="730001", text=["你好"],
                        root=None, quote="740001", markdown=True,
                        mention=[], image=[], file=[],
                    )
                    defaults.update(kw)
                    return argparse.Namespace(**defaults)

                # 1. Pure text -> transparent stand-in card (no native send!)
                with mock.patch.dict(os.environ, base_env, clear=False), \
                     mock.patch.object(cli, "LarkClient", _FakeClient), \
                     mock.patch.object(cli, "LarkAuth", _FakeAuth), \
                     mock.patch.object(cli, "create_account_openapi_service", return_value=object()), \
                     mock.patch.object(cli, "deliver_agent_send_as_card", return_value={"delivered": True, "message_id": "om_c1"}):
                    out = io.StringIO()
                    with redirect_stdout(out):
                        rc = cli.cmd_send(make_send_args())
                    self.assertEqual(rc, 0)
                    self.assertIn("om_c1", out.getvalue())
                    self.assertEqual(native_sends, [])

                # 2. Text + --image -> card for text + native image forced to root_id=740001, quote_id=None
                with mock.patch.dict(os.environ, base_env, clear=False), \
                     mock.patch.object(cli, "LarkClient", _FakeClient), \
                     mock.patch.object(cli, "LarkAuth", _FakeAuth), \
                     mock.patch.object(cli, "create_account_openapi_service", return_value=object()), \
                     mock.patch.object(cli, "deliver_agent_send_as_card", return_value={"delivered": True, "message_id": "om_c2"}), \
                     mock.patch("larkx.media.upload_image", return_value="img_key_1"):
                    with redirect_stdout(io.StringIO()):
                        rc = cli.cmd_send(make_send_args(image=["/tmp/a.png"]))
                    self.assertEqual(rc, 0)
                    self.assertEqual(len(native_sends), 1)
                    self.assertEqual(native_sends[-1]["image_key"], "img_key_1")
                    self.assertEqual(native_sends[-1]["root_id"], "740001")
                    self.assertIsNone(native_sends[-1]["quote_id"])

                # 3. --mention -> bypasses card, native send forced to root_id=740001, quote_id=None
                native_sends.clear()
                with mock.patch.dict(os.environ, base_env, clear=False), \
                     mock.patch.object(cli, "LarkClient", _FakeClient), \
                     mock.patch.object(cli, "LarkAuth", _FakeAuth), \
                     mock.patch.object(cli, "deliver_agent_send_as_card") as mock_card:
                    with redirect_stdout(io.StringIO()):
                        rc = cli.cmd_send(make_send_args(mention=["12345:Alice"], text=["@Alice 看下"]))
                    self.assertEqual(rc, 0)
                    mock_card.assert_not_called()
                    self.assertEqual(len(native_sends), 1)
                    self.assertEqual(native_sends[0]["root_id"], "740001")
                    self.assertIsNone(native_sends[0]["quote_id"])

                # 4. Uncertain card delivery error -> exit 1, NO native fallback!
                native_sends.clear()
                with mock.patch.dict(os.environ, base_env, clear=False), \
                     mock.patch.object(cli, "LarkClient", _FakeClient), \
                     mock.patch.object(cli, "LarkAuth", _FakeAuth), \
                     mock.patch.object(cli, "create_account_openapi_service", return_value=object()), \
                     mock.patch.object(cli, "deliver_agent_send_as_card", return_value={"delivered": False, "uncertain": True, "error": "timeout"}):
                    err = io.StringIO()
                    with redirect_stderr(err):
                        rc = cli.cmd_send(make_send_args())
                    self.assertEqual(rc, 1)
                    self.assertEqual(native_sends, [])

                # 5. Deterministic card error -> fallback native send STILL forced into thread!
                native_sends.clear()
                with mock.patch.dict(os.environ, base_env, clear=False), \
                     mock.patch.object(cli, "LarkClient", _FakeClient), \
                     mock.patch.object(cli, "LarkAuth", _FakeAuth), \
                     mock.patch.object(cli, "create_account_openapi_service", return_value=object()), \
                     mock.patch.object(cli, "deliver_agent_send_as_card", return_value={"delivered": False, "uncertain": False, "fallback_native": True}):
                    with redirect_stdout(io.StringIO()):
                        rc = cli.cmd_send(make_send_args())
                    self.assertEqual(rc, 0)
                    self.assertEqual(len(native_sends), 1)
                    self.assertEqual(native_sends[0]["root_id"], "740001")
                    self.assertIsNone(native_sends[0]["quote_id"])

                # 6. cmd_forward to guarded group chat (including whitespace-padded ID) -> rejected with exit 2
                with mock.patch.dict(os.environ, base_env, clear=False):
                    for padded in ("730001", " 730001 "):
                        err = io.StringIO()
                        with redirect_stderr(err):
                            rc = cli.cmd_forward(argparse.Namespace(account="default", msg_id=["740001"], to=padded, merge=False))
                        self.assertEqual(rc, 2)
                        self.assertIn("USER_OPEN_API_STAND_IN_THREAD_REQUIRED", err.getvalue())

                # 7. cmd_send with whitespace-padded chat_id still triggers forced thread convergence!
                native_sends.clear()
                with mock.patch.dict(os.environ, base_env, clear=False), \
                     mock.patch.object(cli, "LarkClient", _FakeClient), \
                     mock.patch.object(cli, "LarkAuth", _FakeAuth), \
                     mock.patch.object(cli, "deliver_agent_send_as_card") as mock_card:
                    with redirect_stdout(io.StringIO()):
                        rc = cli.cmd_send(make_send_args(chat_id=" 730001 ", mention=["12345:Alice"], text=["@Alice hi"]))
                    self.assertEqual(rc, 0)
                    mock_card.assert_not_called()
                    self.assertEqual(native_sends[0]["root_id"], "740001")
                    self.assertIsNone(native_sends[0]["quote_id"])


if __name__ == "__main__":
    unittest.main()
