from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

os.environ["LARKX_NO_DOTENV"] = "1"

from larkx.agent.dispatcher import AgentDispatcher
from larkx.config import load_config
from larkx.openapi.config import UserOpenApiEnvConfig
from larkx.openapi.harness import compute_stand_in_card_fingerprint
from larkx.openapi.service import UserOpenApiService
from larkx.openapi.transport import UserOpenApiTransport
from larkx.openapi.turn_guard import (
    cleanup_turn_progress_card,
    deliver_agent_send_as_card,
    resolve_stand_in_card_target,
    start_turn_progress_card,
)
from larkx.storage import Storage


class _FakeResponse:
    def __init__(self, status_code: int, body: Any):
        self.status_code = status_code
        self.reason = "OK" if status_code == 200 else "ERR"
        self.headers = {"content-type": "application/json", "x-tt-logid": "log_si_1"}
        self.text = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)


class _DummyBackend:
    name = "dummy"

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def run(self, session_key: str, prompt: str, chat_id: str = "", anchor: str = "", extra_env: dict | None = None) -> str:
        self.calls.append({"session_key": session_key, "prompt": prompt, "chat_id": chat_id, "anchor": anchor, "extra_env": extra_env})
        return "done"

    def reset_session(self, session_key: str) -> None:
        pass

    def session_started(self, session_key: str) -> bool:
        return True


class _DummyClient:
    def __init__(self, *, open_chat_id: str = "oc_group_1", crypto: bool = False, msgs_by_id: dict[str, dict] | None = None):
        self.open_chat_id = open_chat_id
        self.crypto = crypto
        self.msgs_by_id = msgs_by_id or {}
        self.open_chat_calls = 0

    def is_crypto_chat(self, chat_id: str) -> bool:
        return self.crypto

    def get_open_chat_id(self, chat_id: str) -> str | None:
        self.open_chat_calls += 1
        return self.open_chat_id

    def messages_by_ids(self, ids: list[str]) -> list[dict]:
        return [self.msgs_by_id[i] for i in ids if i in self.msgs_by_id]


class TestStandInCardDelivery(unittest.TestCase):
    def _make_storage(self, tmp: str) -> Storage:
        return Storage(url=f"sqlite:///{Path(tmp) / 'test.db'}")

    def test_switch_off_and_not_ready_and_crypto_zero_regression(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            st = self._make_storage(tmp)
            api_calls: list[str] = []

            def req(method: str, url: str, **kw: Any) -> _FakeResponse:
                api_calls.append(f"{method} {url}")
                return _FakeResponse(200, {"code": 0, "data": {"items": []}})

            svc_ready = UserOpenApiService(
                account_id="default",
                data_dir=Path(tmp),
                env_config=UserOpenApiEnvConfig(enabled=True, user_access_token="u-ready"),
                transport=UserOpenApiTransport(request_fn=req),
                sleep_fn=lambda _s: None,
            )
            svc_disabled = UserOpenApiService(
                account_id="default",
                data_dir=Path(tmp) / "off",
                env_config=UserOpenApiEnvConfig(enabled=False, user_access_token="u-ready"),
                transport=UserOpenApiTransport(request_fn=req),
                sleep_fn=lambda _s: None,
            )

            group_msg = {
                "msg_id": "7400001001",
                "chat_id": "7300001001",
                "chat_type": 2,
                "chat_type_name": "GROUP",
                "from_id": "1001",
                "scope": "chat",
                "anchor": "",
                "create_time": 1700000000,
                "content": "你好",
            }

            # Baseline prompt with stand_in_card=False
            base_cfg = load_config({"reply_mode": "direct", "reply_in_topic": False, "stand_in_card": False})
            self.assertFalse(base_cfg["stand_in_card"])
            self.assertFalse(base_cfg["stand_in_card_live_progress"])
            b0 = _DummyBackend()
            d0 = AgentDispatcher(b0, lambda *a: None, cfg=base_cfg, storage=st)
            baseline_prompt = d0.build_prompt("s1", group_msg)

            # Case 1: stand_in_card=False even when OpenAPI is ready -> zero calls, byte-identical prompt, extra_env=None
            b1 = _DummyBackend()
            c1 = _DummyClient()
            d1 = AgentDispatcher(b1, lambda *a: None, cfg=base_cfg, storage=st, client=c1, openapi_service=svc_ready)
            asyncio.run(d1.handle_message("s1", group_msg))
            self.assertEqual(api_calls, [])
            self.assertEqual(c1.open_chat_calls, 0)
            self.assertEqual(b1.calls[0]["prompt"], baseline_prompt)
            self.assertIsNone(b1.calls[0]["extra_env"])

            # Case 2: stand_in_card=True but OpenAPI disabled -> zero calls, byte-identical prompt, extra_env=None
            on_cfg = load_config({"reply_mode": "direct", "reply_in_topic": False, "stand_in_card": True})
            b2 = _DummyBackend()
            c2 = _DummyClient()
            d2 = AgentDispatcher(b2, lambda *a: None, cfg=on_cfg, storage=st, client=c2, openapi_service=svc_disabled)
            asyncio.run(d2.handle_message("s1", group_msg))
            self.assertEqual(api_calls, [])
            self.assertEqual(c2.open_chat_calls, 0)
            self.assertEqual(b2.calls[0]["prompt"], baseline_prompt)
            self.assertIsNone(b2.calls[0]["extra_env"])

            # Case 3: encrypted chat -> zero OpenAPI card calls, byte-identical prompt
            b3 = _DummyBackend()
            c3 = _DummyClient(crypto=True)
            d3 = AgentDispatcher(b3, lambda *a: None, cfg=on_cfg, storage=st, client=c3, openapi_service=svc_ready)
            asyncio.run(d3.handle_message("s1", group_msg))
            self.assertEqual(api_calls, [])
            self.assertEqual(b3.calls[0]["prompt"], baseline_prompt)
            self.assertIsNone(b3.calls[0]["extra_env"])

            st.close()

    def test_group_100_percent_thread_convergence_and_existing_thread_root_lookup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            st = self._make_storage(tmp)
            queries: list[dict[str, list[str]]] = []

            def req(method: str, url: str, **kw: Any) -> _FakeResponse:
                qs = parse_qs(urlparse(url).query)
                queries.append(qs)
                if qs["start_time"][0] == "1699999998":
                    return _FakeResponse(200, {
                        "code": 0,
                        "data": {
                            "items": [
                                {
                                    "message_id": "om_root_99",
                                    "thread_id": "omt_99",
                                    "create_time": "1700000000200",
                                    "body": {"content": json.dumps({"text": "原始话题根问题"})},
                                }
                            ]
                        },
                    })
                return _FakeResponse(200, {"code": 230027, "msg": "no read permission"})

            svc = UserOpenApiService(
                account_id="default",
                data_dir=Path(tmp),
                env_config=UserOpenApiEnvConfig(enabled=True, user_access_token="u-1"),
                transport=UserOpenApiTransport(request_fn=req),
                sleep_fn=lambda _s: None,
            )
            cfg = load_config({"reply_mode": "direct", "reply_in_topic": False, "stand_in_card": True})

            # 1. Trigger inside existing thread -> MUST query thread ROOT's create_time (1700000000), NOT child's (1700005000)
            root_msg = {"msg_id": "7400002000", "chat_id": "7300002000", "msg_type": 4, "create_time": 1700000000, "content": "原始话题根问题"}
            child_msg = {
                "msg_id": "7400002009",
                "chat_id": "7300002000",
                "chat_type": 2,
                "chat_type_name": "GROUP",
                "from_id": "1001",
                "scope": "topic",
                "anchor": "7400002000",
                "root_id": "7400002000",
                "create_time": 1700005000,
                "content": "继续追问",
            }
            c = _DummyClient(open_chat_id="oc_grp_2", msgs_by_id={"7400002000": root_msg})
            resolved = resolve_stand_in_card_target(client=c, storage=st, service=svc, msg=child_msg, cfg=cfg)
            self.assertTrue(resolved["card_feature_active"])
            self.assertTrue(resolved["card_mode_active"])
            self.assertTrue(resolved["thread_required"])
            self.assertEqual(resolved["target_kind"], "reply")
            self.assertEqual(resolved["target_om_id"], "om_root_99")
            self.assertTrue(resolved["reply_in_thread"])
            self.assertEqual(queries[0]["start_time"][0], "1699999998")

            # 2. Unresolvable om_... in group -> NEVER send(chat_id), card_mode_active=False, BUT thread_required=True!
            top_msg = {
                "msg_id": "7400003001",
                "chat_id": "7300003001",
                "chat_type": 2,
                "chat_type_name": "GROUP",
                "from_id": "1001",
                "scope": "chat",
                "anchor": "",
                "create_time": 1700009000,
                "content": "无读权限测试",
            }
            b = _DummyBackend()
            d = AgentDispatcher(b, lambda *a: None, cfg=cfg, storage=st, client=c, openapi_service=svc)
            asyncio.run(d.handle_message("s2", top_msg))
            # Native fallback prompt still enforces --root <trigger_id> and does NOT inject card mode guide!
            self.assertIn("--root 7400003001", b.calls[0]["prompt"])
            self.assertNotIn("飞书卡片模式规范", b.calls[0]["prompt"])
            self.assertEqual(b.calls[0]["extra_env"]["LARKX_THREAD_REQUIRED"], "1")
            self.assertEqual(b.calls[0]["extra_env"]["LARKX_THREAD_ROOT"], "7400003001")

            # 3. /clear command in group main chat converges into trigger thread when card_feature_active
            sent_replies: list[tuple] = []

            async def reply_fn(cid, text, root_id=None, quote_id=None):
                sent_replies.append((cid, text, root_id, quote_id))
                return "7400009999"

            d_cmd = AgentDispatcher(b, reply_fn, cfg=cfg, storage=st, client=c, openapi_service=svc)
            asyncio.run(d_cmd._run_command("clear", "", top_msg, "群", "我"))
            self.assertEqual(sent_replies[0][2], "7400003001")
            st.close()

    def test_progress_card_single_claim_no_overwrite_and_uncertain_no_fallback_and_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            st = self._make_storage(tmp)
            sent_ops: list[tuple[str, str, dict[str, Any]]] = []
            mode = ["ok"]

            def req(method: str, url: str, **kw: Any) -> _FakeResponse:
                body = kw.get("json") or {}
                sent_ops.append((method, url, body))
                if mode[0] == "uncertain":
                    return _FakeResponse(502, "<html>bad gateway</html>")
                if mode[0] == "deterministic":
                    return _FakeResponse(400, {"code": 230002, "msg": "bot not in chat"})
                if method == "POST" and "/reply" in url:
                    return _FakeResponse(200, {"code": 0, "msg": "ok", "data": {"message_id": f"om_card_{len(sent_ops)}"}})
                return _FakeResponse(200, {"code": 0, "msg": "ok", "data": {}})

            svc = UserOpenApiService(
                account_id="default",
                data_dir=Path(tmp),
                env_config=UserOpenApiEnvConfig(enabled=True, user_access_token="u-1"),
                transport=UserOpenApiTransport(request_fn=req),
                sleep_fn=lambda _s: None,
            )

            turn = {
                "turn_id": "trn_1",
                "chat_id": "7300001",
                "trigger_msg_id": "7400001",
                "thread_root_id": "7400001",
                "open_chat_id": "oc_1",
                "target_kind": "reply",
                "target_om_id": "om_trigger_1",
                "reply_in_thread": True,
                "card_mode_active": True,
                "thread_required": True,
                "raw_footer": "—— 🤖 数字分身",
            }
            st.turn_create(turn)
            prog_id = start_turn_progress_card(storage=st, service=svc, turn=turn)
            self.assertEqual(prog_id, "om_card_1")

            # 1st deliver claims & PATCHes progress card in place
            r1 = deliver_agent_send_as_card(storage=st, service=svc, turn=turn, text="第一条终卡回答", raw_footer="—— 🤖 数字分身")
            self.assertTrue(r1["delivered"])
            self.assertEqual(r1["via"], "patch")
            self.assertEqual(r1["message_id"], "om_card_1")

            # 2nd deliver in same turn MUST send a NEW reply card (never overwrite 1st final card!)
            r2 = deliver_agent_send_as_card(storage=st, service=svc, turn=turn, text="第二条补充回答", raw_footer="—— 🤖 数字分身")
            self.assertTrue(r2["delivered"])
            self.assertEqual(r2["via"], "reply")
            self.assertNotEqual(r2["message_id"], "om_card_1")

            # Uncertain error -> MUST NOT fallback to native!
            mode[0] = "uncertain"
            r_unc = deliver_agent_send_as_card(storage=st, service=svc, turn=turn, text="不确定测试")
            self.assertFalse(r_unc["delivered"])
            self.assertTrue(r_unc["uncertain"])
            self.assertFalse(r_unc.get("fallback_native", False))

            # Deterministic error -> safe native fallback
            mode[0] = "deterministic"
            r_det = deliver_agent_send_as_card(storage=st, service=svc, turn=turn, text="确定性拒收测试")
            self.assertFalse(r_det["delivered"])
            self.assertFalse(r_det["uncertain"])
            self.assertTrue(r_det["fallback_native"])

            # Orphan progress card cleanup on turn_2 recalls progress card
            mode[0] = "ok"
            turn2 = {**turn, "turn_id": "trn_2"}
            st.turn_create(turn2)
            prog2 = start_turn_progress_card(storage=st, service=svc, turn=turn2)
            self.assertIsNotNone(prog2)
            self.assertTrue(cleanup_turn_progress_card(st, svc, "trn_2"))
            # Second cleanup is idempotent no-op
            self.assertFalse(cleanup_turn_progress_card(st, svc, "trn_2"))
            self.assertTrue(any(m == "DELETE" and prog2 in u for m, u, _ in sent_ops))
            st.close()

    def test_card_echo_ledger_uuid_fingerprint_promotion_and_no_empty_chart_hash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            st = self._make_storage(tmp)
            # 1. uuid/cid match promotes 19-digit numeric_msg_id permanently & marks AgentSent
            eid1 = st.card_echo_register("730001", uuid_str="si_card_abc123", fingerprint="", in_flight=True)
            self.assertTrue(st.card_echo_has_in_flight("730001"))
            st.card_echo_complete(eid1, om_id="om_1", in_flight=False)
            self.assertFalse(st.card_echo_has_in_flight("730001"))

            hit = st.card_echo_match_and_promote("730001", "7451234567890123456", cid="feishu_prefix_si_card_abc123")
            self.assertIsNotNone(hit)
            assert hit is not None
            self.assertEqual(hit["via"], "uuid")
            self.assertIn("7451234567890123456", st.agent_sent_ids(["7451234567890123456"]))
            # Subsequent sync matches directly by permanent numeric_id even after TTL
            hit_later = st.card_echo_match_and_promote("730001", "7451234567890123456", now_ts=2_000_000_000)
            self.assertEqual(hit_later["via"], "numeric_id")

            # 2. Fingerprint match (pure chart with empty text never matches empty string)
            fp = compute_stand_in_card_fingerprint(text="核心结论：今日巡检全部通过") or ""
            st.card_echo_register("730002", uuid_str="si_card_fp", fingerprint=fp, in_flight=False)
            st.card_echo_register("730002", uuid_str="si_card_empty", fingerprint="", in_flight=False)
            # Empty fingerprint must NOT match pure-chart empty row!
            self.assertIsNone(st.card_echo_match_and_promote("730002", "7450000000000000001", fingerprint=""))
            # Real fingerprint matches and promotes!
            hit_fp = st.card_echo_match_and_promote("730002", "7450000000000000002", fingerprint=fp)
            self.assertIsNotNone(hit_fp)
            assert hit_fp is not None
            self.assertEqual(hit_fp["via"], "fingerprint")
            st.close()

    def test_listener_deny_thread_convergence_and_self_chat_card_echo_zero_loop(self) -> None:
        from larkx.listener import Listener

        with tempfile.TemporaryDirectory() as tmp:
            st = self._make_storage(tmp)
            svc_ready = UserOpenApiService(
                account_id="default",
                data_dir=Path(tmp),
                env_config=UserOpenApiEnvConfig(enabled=True, user_access_token="u-1"),
                transport=UserOpenApiTransport(request_fn=lambda m, u, **kw: _FakeResponse(200, {"code": 0, "data": {}})),
                sleep_fn=lambda _s: None,
            )

            # 1. Listener._deny() converges into trigger thread when card_feature_active=True, keeps quote when off
            listener = Listener(account_id="default")
            listener.storage = st
            listener.cfg = load_config({"deny_reply": "暂不对外服务", "stand_in_card": True})
            listener.dispatcher = AgentDispatcher(_DummyBackend(), lambda *a: None, cfg=listener.cfg, storage=st, client=_DummyClient(), openapi_service=svc_ready)
            group_msg = {"msg_id": "7400088", "chat_id": "7300088", "chat_type": 2, "anchor": ""}
            deny_calls: list[tuple] = []

            async def fake_reply(cid, text, root_id=None, quote_id=None):
                deny_calls.append((cid, text, root_id, quote_id))

            asyncio.run(listener._deny(group_msg, fake_reply))
            self.assertEqual(deny_calls[-1], ("7300088", "暂不对外服务", "7400088", None))

            # Switch off -> restores original quote_id behavior
            listener.cfg = load_config({"deny_reply": "暂不对外服务2", "stand_in_card": False})
            listener.dispatcher.cfg = listener.cfg
            asyncio.run(listener._deny(group_msg, fake_reply))
            self.assertEqual(deny_calls[-1], ("7300088", "暂不对外服务2", None, "7400088"))

            # 2. Card echo matching prevents self-chat loop and command hijacking (even if card text is "/stop")
            fp_stop = compute_stand_in_card_fingerprint(text="/stop") or ""
            st.card_echo_register("7300099", uuid_str="si_card_self_1", fingerprint=fp_stop, in_flight=False)
            hit = st.card_echo_match_and_promote("7300099", "7450000000000009999", fingerprint=fp_stop)
            self.assertIsNotNone(hit)
            # Promoted numeric id is now recorded in agent_sent_ids
            self.assertIn("7450000000000009999", st.agent_sent_ids(["7450000000000009999"]))
            st.close()

    def test_r1_p0_thread_root_priority_echo_one_to_one_binding_and_auto_echo_hooks(self) -> None:
        from larkx.openapi.turn_guard import assert_stand_in_thread_guard, thread_root_of

        # P0-1: thread_root_of MUST prioritize root_id over anchor (threadId != rootId)
        msg_diff = {
            "msg_id": "7450000000000000002",
            "root_id": "7450000000000000001",
            "anchor": "7450000000000099999",
        }
        self.assertEqual(thread_root_of(msg_diff), "7450000000000000001")

        # P1-3: whitespace-padded IDs still blocked by StandInThreadGuard
        guard_env = {
            "LARKX_AGENT": "1",
            "LARKX_THREAD_REQUIRED": "1",
            "LARKX_CHAT_ID": "730001",
            "LARKX_OPEN_CHAT_ID": "oc_grp_1",
        }
        from larkx.openapi.service import UserOpenApiServiceError
        with self.assertRaises(UserOpenApiServiceError):
            assert_stand_in_thread_guard(action="forward", chat_id=" 730001 ", env=guard_env)
        with self.assertRaises(UserOpenApiServiceError):
            assert_stand_in_thread_guard(action="send", receive_id_type="chat_id", receive_id=" oc_grp_1 ", env=guard_env)

        # P0-2: Permanently bound CardEcho row MUST NOT match a future human card with same fingerprint!
        with tempfile.TemporaryDirectory() as tmp:
            st = self._make_storage(tmp)
            fp = compute_stand_in_card_fingerprint(text="好的") or ""
            st.card_echo_register("730001", uuid_str="si_card_1", fingerprint=fp, in_flight=False)
            m1 = st.card_echo_match_and_promote("730001", "7000000000000000001", fingerprint=fp)
            self.assertIsNotNone(m1)
            # Replaying the exact same numeric_msg_id hits via numeric_id
            m1_replay = st.card_echo_match_and_promote("730001", "7000000000000000001", fingerprint=fp)
            self.assertEqual(m1_replay["via"], "numeric_id")
            # A DIFFERENT future message with the same text MUST NOT be swallowed!
            m2 = st.card_echo_match_and_promote("730001", "7000000000000999999", fingerprint=fp)
            self.assertIsNone(m2)
            self.assertNotIn("7000000000000999999", st.agent_sent_ids(["7000000000000999999"]))

            # P0-3: Wildcard '*' auto echo registration from UserOpenApiService.send() matches once and binds to chat_id
            echo_hooks = (
                lambda cid, u, f, inf: st.card_echo_register(cid, uuid_str=u, fingerprint=f, in_flight=inf),
                lambda eid, **kw: st.card_echo_complete(eid, **kw),
            )
            svc = UserOpenApiService(
                account_id="default",
                data_dir=Path(tmp),
                env_config=UserOpenApiEnvConfig(enabled=True, user_access_token="u-1"),
                transport=UserOpenApiTransport(
                    request_fn=lambda m, u, **kw: _FakeResponse(
                        200,
                        {"code": 0, "data": {"open_id": "ou_self"} if "/user_info" in u else {"message_id": "om_self_1"}},
                    )
                ),
                echo_hooks=echo_hooks,
                sleep_fn=lambda _s: None,
            )
            svc.send({"receive_id_type": "self", "card": {"kind": "markdown", "markdown": "自检完成"}})
            fp_self = compute_stand_in_card_fingerprint(text="自检完成") or ""
            hit = st.card_echo_match_and_promote("799999", "7450000000000008888", fingerprint=fp_self)
            self.assertIsNotNone(hit)
            self.assertIn("7450000000000008888", st.agent_sent_ids(["7450000000000008888"]))
            # Second message with same text does NOT match the already-consumed wildcard row
            self.assertIsNone(st.card_echo_match_and_promote("799999", "7450000000000008889", fingerprint=fp_self))

            # Nit-4: Short manual uuid (<8 chars) only matches exact cid, NOT arbitrary substring
            st.card_echo_register("799998", uuid_str="ab", fingerprint="", in_flight=False)
            self.assertIsNone(st.card_echo_match_and_promote("799998", "7450000000000007771", cid="unrelated_ab_cid"))
            self.assertIsNotNone(st.card_echo_match_and_promote("799998", "7450000000000007772", cid="ab"))
            st.close()

    def test_r2_p1_listener_cleanup_stops_shared_openapi_service_ws(self) -> None:
        from larkx.listener import Listener

        with tempfile.TemporaryDirectory() as tmp:
            ws_state = {"connected": False, "closed": False}

            class _FakeSharedWS:
                def __init__(self, **kw: Any) -> None:
                    pass

                def start(self) -> None:
                    ws_state["connected"] = True
                    ws_state["closed"] = False

                def connected(self) -> bool:
                    return ws_state["connected"] and not ws_state["closed"]

                def close(self) -> None:
                    ws_state["connected"] = False
                    ws_state["closed"] = True

            shared_svc = UserOpenApiService(
                account_id="default",
                data_dir=Path(tmp),
                env_config=UserOpenApiEnvConfig(
                    enabled=True,
                    app_id="cli_1",
                    app_secret="sec_1",
                    callback_listener_enabled=True,
                ),
                ws_client_factory=lambda **kw: _FakeSharedWS(**kw),
                sleep_fn=lambda _s: None,
            )
            shared_svc.start()
            self.assertTrue(ws_state["connected"])

            listener = Listener(account_id="default", agent=False, openapi_service=shared_svc)
            self.assertFalse(listener._owns_openapi_service)
            asyncio.run(listener._cleanup())
            # P1-2: Shared service WS MUST be stopped on Listener._cleanup() to prevent zombie WS leak!
            self.assertFalse(ws_state["connected"])
            self.assertTrue(ws_state["closed"])
            self.assertFalse(shared_svc._started)
            # Shared reference kept & cleanly restartable
            self.assertIs(listener.openapi_service, shared_svc)
            shared_svc.start()
            self.assertTrue(ws_state["connected"])
            shared_svc.stop()


if __name__ == "__main__":
    unittest.main()
