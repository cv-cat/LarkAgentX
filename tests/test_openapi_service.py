from __future__ import annotations

import base64
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

os.environ["LARKX_NO_DOTENV"] = "1"

import requests

from larkx.client import (
    LarkClient,
    decode_pull_chat_open_id_response,
    encode_pull_chat_open_id_request,
)
from larkx.openapi.config import UserOpenApiEnvConfig
from larkx.openapi.service import UserOpenApiService, UserOpenApiServiceError
from larkx.openapi.transport import UserOpenApiTransport
from larkx.proto import decoders, proto_pb2 as P


class _FakeResponse:
    def __init__(self, status_code: int, body: Any, headers: dict[str, str] | None = None):
        self.status_code = status_code
        self.reason = "OK" if status_code == 200 else "ERR"
        self.headers = headers or {"content-type": "application/json", "x-tt-logid": "log_test_1"}
        self.text = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)


class _FakeWS:
    def __init__(self, **kwargs: Any):
        self.kwargs = kwargs
        self._connected = False
        self.closed = False

    def start(self) -> None:
        self._connected = True

    def connected(self) -> bool:
        return self._connected and not self.closed

    def close(self) -> None:
        self.closed = True
        self._connected = False


class TestOpenApiServiceAndClientHooks(unittest.TestCase):
    def _make_service(
        self,
        tmp: str,
        handler: Any,
        *,
        env: UserOpenApiEnvConfig | None = None,
        ws_list: list[_FakeWS] | None = None,
        now_box: list[int] | None = None,
    ) -> UserOpenApiService:
        transport = UserOpenApiTransport(request_fn=handler)
        created_ws = ws_list if ws_list is not None else []

        def ws_factory(**kw: Any) -> _FakeWS:
            inst = _FakeWS(**kw)
            created_ws.append(inst)
            return inst

        return UserOpenApiService(
            account_id="default",
            data_dir=Path(tmp),
            env_config=env,
            transport=transport,
            ws_client_factory=ws_factory,
            now_ms_fn=(lambda: now_box[0]) if now_box is not None else None,
            sleep_fn=lambda _s: None,
        )

    def test_fail_closed_and_hot_disable_disconnects_ws(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws_list: list[_FakeWS] = []
            calls: list[str] = []

            def req(method: str, url: str, **kw: Any) -> _FakeResponse:
                calls.append(f"{method} {url}")
                return _FakeResponse(200, {"code": 0, "msg": "ok", "data": {"message_id": "om_1"}})

            svc = self._make_service(
                tmp,
                req,
                env=UserOpenApiEnvConfig(user_access_token="u-tok", app_id="cli_1", app_secret="sec_1"),
                ws_list=ws_list,
            )
            svc.start()
            # Disabled by default -> zero network calls, write fails with USER_OPEN_API_DISABLED
            self.assertFalse(svc.is_ready())
            with self.assertRaises(UserOpenApiServiceError) as ctx:
                svc.send({"receive_id_type": "open_id", "receive_id": "ou_1", "card": {"kind": "raw", "card": {"schema": "2.0", "body": {"elements": []}}}})
            self.assertEqual(ctx.exception.code, "USER_OPEN_API_DISABLED")
            self.assertEqual(calls, [])

            # Enable + callback listener -> WS connects
            svc.update_config({"enabled": True, "callback_listener_enabled": True})
            self.assertEqual(len(ws_list), 1)
            self.assertTrue(ws_list[0].connected())

            # Hot disable -> WS closes immediately & writes fail again
            svc.update_config({"enabled": False})
            self.assertTrue(ws_list[0].closed)
            with self.assertRaises(UserOpenApiServiceError) as ctx2:
                svc.recall("om_1")
            self.assertEqual(ctx2.exception.code, "USER_OPEN_API_DISABLED")

    def test_strict_http_200_non_json_and_missing_code_and_empty_message_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            responses = [
                _FakeResponse(200, "<html>login page</html>", {"content-type": "text/html"}),
                _FakeResponse(200, {"msg": "no numeric code"}),
                _FakeResponse(200, {"code": 0, "msg": "ok", "data": {}}),  # empty message_id
            ]

            def req(method: str, url: str, **kw: Any) -> _FakeResponse:
                return responses.pop(0)

            svc = self._make_service(tmp, req, env=UserOpenApiEnvConfig(enabled=True, user_access_token="u-1"))
            for _ in range(3):
                with self.assertRaises(UserOpenApiServiceError) as ctx:
                    svc.send({
                        "receive_id_type": "open_id",
                        "receive_id": "ou_1",
                        "card": {"kind": "raw", "card": {"schema": "2.0", "body": {"elements": []}}},
                    })
                self.assertEqual(ctx.exception.code, "USER_OPEN_API_INVALID_RESPONSE")
                self.assertEqual(ctx.exception.status_code, 502)

    def test_refresh_single_flight_and_stale_token_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            refresh_calls = [0]

            def req(method: str, url: str, **kw: Any) -> _FakeResponse:
                if "/oauth/token" in url:
                    refresh_calls[0] += 1
                    return _FakeResponse(200, {"code": 0, "data": {"access_token": f"u-new-{refresh_calls[0]}", "refresh_token": "ur-new", "expires_in": 7200}})
                auth = (kw.get("headers") or {}).get("Authorization", "")
                if auth == "Bearer u-old":
                    return _FakeResponse(200, {"code": 99991663, "msg": "token expired"})
                return _FakeResponse(200, {"code": 0, "msg": "ok", "data": {"message_id": "om_refreshed"}})

            svc = self._make_service(
                tmp,
                req,
                env=UserOpenApiEnvConfig(enabled=True, app_id="cli_1", app_secret="sec_1", user_access_token="u-old", refresh_token="ur-old"),
            )
            r1 = svc.send({"receive_id_type": "open_id", "receive_id": "ou_1", "msg_type": "text", "content": '{"text":"hi"}'})
            self.assertEqual(r1["message_id"], "om_refreshed")
            self.assertEqual(refresh_calls[0], 1)

            # Second late call with stale_token="u-old" must reuse already-saved token without calling refresh again
            resolved = svc.resolved_config()
            after = svc._perform_refresh(resolved, stale_token="u-old")
            self.assertEqual(after.user_access_token, "u-new-1")
            self.assertEqual(refresh_calls[0], 1)

    def test_resolve_open_message_id_230027_tat_fallback_230002_isolation_and_fuzzy_text_check(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            now_box = [1_700_000_000_000]
            token_file = Path(tmp) / "uat.json"
            token_file.write_text(json.dumps({"user_access_token": "u-no-read"}), encoding="utf-8")
            list_calls: list[tuple[str, dict[str, list[str]]]] = []

            def req(method: str, url: str, **kw: Any) -> _FakeResponse:
                auth = (kw.get("headers") or {}).get("Authorization", "")
                if "/tenant_access_token/" in url:
                    return _FakeResponse(200, {"code": 0, "data": {"tenant_access_token": "t-app-1", "expire": 7200}})
                if "/open-apis/im/v1/messages?" in url:
                    qs = parse_qs(urlparse(url).query)
                    list_calls.append((auth, qs))
                    cid = qs["container_id"][0]
                    if auth == "Bearer u-no-read":
                        return _FakeResponse(200, {"code": 230027, "msg": "no get_as_user permission"})
                    if auth == "Bearer t-app-1" and cid == "oc_no_bot":
                        return _FakeResponse(200, {"code": 230002, "msg": "bot not in chat"})
                    return _FakeResponse(200, {
                        "code": 0,
                        "data": {
                            "items": [
                                {
                                    "message_id": "om_hit_1",
                                    "thread_id": "omt_1",
                                    "create_time": "1700000000450",  # +450ms fuzzy window!
                                    "body": {"content": json.dumps({"text": "@_user_1 汇报一下今天的进展"})},
                                }
                            ]
                        },
                    })
                return _FakeResponse(200, {"code": 0, "data": {"message_id": "om_sent"}})

            svc = self._make_service(
                tmp,
                req,
                env=UserOpenApiEnvConfig(enabled=True, app_id="cli_1", app_secret="sec_1", token_file=str(token_file)),
                now_box=now_box,
            )
            svc._last_error = "existing write error"

            # 1. UAT gets 230027 -> TAT fallback succeeds on oc_with_bot; last_error untouched!
            hit = svc.resolve_open_message_id(
                numeric_message_id="7400000001",
                open_chat_id="oc_with_bot",
                create_time=1_700_000_000,  # Unix seconds
                text_hint="汇报一下今天的进展",
            )
            self.assertEqual(hit, {"om_id": "om_hit_1", "thread_id": "omt_1"})
            self.assertEqual(svc._last_error, "existing write error")  # read error did NOT clear or pollute write error!
            st = svc.status()
            self.assertTrue(st["group_message_lookup"]["uat_missing_read_scope"])
            self.assertEqual(st["group_message_lookup"]["last_source"], "tat")

            # 2. Fuzzy ±1000ms single candidate with mismatched text MUST return None (never misbind!)
            miss_text = svc.resolve_open_message_id(
                numeric_message_id="7400000002",
                open_chat_id="oc_with_bot",
                create_time=1_700_000_000,
                text_hint="完全不相关的问题",
            )
            self.assertIsNone(miss_text)

            # 3. TAT gets 230002 on oc_no_bot -> negative cached ONLY for oc_no_bot, NOT oc_with_bot!
            miss_nobot = svc.resolve_open_message_id(
                numeric_message_id="7400000003",
                open_chat_id="oc_no_bot",
                create_time=1_700_000_000,
                text_hint="汇报一下今天的进展",
            )
            self.assertIsNone(miss_nobot)
            calls_before = len(list_calls)
            self.assertIsNone(
                svc.resolve_open_message_id(
                    numeric_message_id="7400000004",
                    open_chat_id="oc_no_bot",
                    create_time=1_700_000_000,
                    text_hint="汇报一下今天的进展",
                )
            )
            self.assertEqual(len(list_calls), calls_before)  # negative cache hit!

            # oc_with_bot still works via TAT!
            hit2 = svc.resolve_open_message_id(
                numeric_message_id="7400000005",
                open_chat_id="oc_with_bot",
                create_time=1_700_000_000,
                text_hint="汇报一下今天的进展",
            )
            self.assertEqual(hit2, {"om_id": "om_hit_1", "thread_id": "omt_1"})

            # 4. Hot-swapping token_file UAT immediately clears UAT read_perm_denied_cache!
            token_file.write_text(json.dumps({"user_access_token": "u-with-read-perm"}), encoding="utf-8")
            hit3 = svc.resolve_open_message_id(
                numeric_message_id="7400000006",
                open_chat_id="oc_no_bot",
                create_time=1_700_000_000,
                text_hint="汇报一下今天的进展",
            )
            self.assertEqual(hit3, {"om_id": "om_hit_1", "thread_id": "omt_1"})
            self.assertEqual(list_calls[-1][0], "Bearer u-with-read-perm")

    def test_list_messages_thread_omits_start_end_time(self) -> None:
        seen_urls: list[str] = []

        def req(method: str, url: str, **kw: Any) -> _FakeResponse:
            seen_urls.append(url)
            return _FakeResponse(200, {"code": 0, "data": {"items": []}})

        t = UserOpenApiTransport(request_fn=req)
        t.list_messages("https://open.feishu.cn", "u-1", container_id_type="thread", container_id="omt_1", start_time="100", end_time="200")
        qs = parse_qs(urlparse(seen_urls[0]).query)
        self.assertNotIn("start_time", qs)
        self.assertNotIn("end_time", qs)

    def test_invalid_image_230099_200570_retries_once_with_same_uuid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            attempts: list[dict[str, Any]] = []

            def req(method: str, url: str, **kw: Any) -> _FakeResponse:
                body = kw.get("json") or {}
                attempts.append(body)
                if len(attempts) == 1:
                    return _FakeResponse(400, {"code": 230099, "msg": "ErrCode: 200570 card contains invalid image keys"})
                return _FakeResponse(200, {"code": 0, "msg": "ok", "data": {"message_id": "om_img_fixed"}})

            svc = self._make_service(tmp, req, env=UserOpenApiEnvConfig(enabled=True, user_access_token="u-1"))
            res = svc.send({
                "receive_id_type": "open_id",
                "receive_id": "ou_1",
                "uuid": "same_uuid_123",
                "card": {
                    "kind": "raw",
                    "card": {
                        "schema": "2.0",
                        "body": {"elements": [{"tag": "img", "img_key": "img_v3_bad"}]},
                    },
                },
            })
            self.assertEqual(res["message_id"], "om_img_fixed")
            self.assertEqual(len(attempts), 2)
            self.assertEqual(attempts[0]["uuid"], "same_uuid_123")
            self.assertEqual(attempts[1]["uuid"], "same_uuid_123")
            self.assertIn("[Image omitted]", attempts[1]["content"])

    def test_dual_track_stream_cardkit_fallback_settings_and_finalized_409(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            recalled: list[str] = []
            settings_payloads: list[dict[str, Any]] = []
            fail_cardkit = [False]

            def req(method: str, url: str, **kw: Any) -> _FakeResponse:
                if "/tenant_access_token/" in url:
                    return _FakeResponse(200, {"code": 0, "data": {"tenant_access_token": "t-1", "expire": 7200}})
                if "/cardkit/v1/cards" in url and method == "POST":
                    return _FakeResponse(200, {"code": 0, "data": {"card_id": "ck_1"}})
                if "/elements/" in url and method == "PUT":
                    if fail_cardkit[0]:
                        return _FakeResponse(400, {"code": 99991672, "msg": "no cardkit permission"})
                    return _FakeResponse(200, {"code": 0, "msg": "ok", "data": {}})
                if "/settings" in url and method == "PATCH":
                    settings_payloads.append(json.loads((kw.get("json") or {})["settings"]))
                    return _FakeResponse(200, {"code": 0, "msg": "ok", "data": {}})
                if "/im/v1/messages/" in url and method == "DELETE":
                    recalled.append(url.rsplit("/", 1)[-1])
                    return _FakeResponse(200, {"code": 0, "msg": "ok", "data": {}})
                if "/im/v1/messages" in url and method == "POST":
                    return _FakeResponse(200, {"code": 0, "msg": "ok", "data": {"message_id": f"om_stream_{len(recalled) + 1}"}})
                if "/im/v1/messages/" in url and method == "PATCH":
                    return _FakeResponse(200, {"code": 0, "msg": "ok", "data": {}})
                return _FakeResponse(200, {"code": 0, "data": {"open_id": "ou_self"}})

            svc = self._make_service(
                tmp,
                req,
                env=UserOpenApiEnvConfig(enabled=True, app_id="cli_1", app_secret="sec_1", user_access_token="u-1"),
            )

            # 1. CardKit immediate finalize with NO chunks sends settings={"config":{"streaming_mode":False}}
            s1 = svc.start_stream({"receive_id_type": "self", "initial_content": "done", "finalize": True})
            self.assertEqual(s1["mode"], "cardkit")
            self.assertTrue(s1["finalized"])
            self.assertEqual(settings_payloads[-1], {"config": {"streaming_mode": False}})
            # Late update after finalize -> 409 USER_OPEN_API_STREAM_FINALIZED
            with self.assertRaises(UserOpenApiServiceError) as ctx:
                svc.update_stream(s1["stream_id"], {"content": "late"})
            self.assertEqual(ctx.exception.status_code, 409)
            self.assertEqual(ctx.exception.code, "USER_OPEN_API_STREAM_FINALIZED")

            # 2. Step-wise CardKit failure 99991672 auto-recalls & falls back to UAT PATCH
            s2 = svc.start_stream({"receive_id_type": "self", "initial_content": "init"})
            fail_cardkit[0] = True
            u2 = svc.update_stream(s2["stream_id"], {"content": "step 2", "finalize": True})
            self.assertEqual(u2["mode"], "patch")
            self.assertTrue(u2["fallback_used"])
            self.assertEqual(u2["previous_message_id"], s2["message_id"])
            self.assertTrue(u2["previous_recall"]["ok"])
            self.assertIn(s2["message_id"], recalled)

    def test_callbacks_dedup_probes_and_offline_validate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            def req(method: str, url: str, **kw: Any) -> _FakeResponse:
                if "/user_info" in url:
                    return _FakeResponse(200, {"code": 0, "data": {"open_id": "ou_self"}})
                if method == "POST" and "/im/v1/messages" in url:
                    return _FakeResponse(200, {"code": 0, "msg": "ok", "data": {"message_id": "om_probe_1"}})
                if method == "PATCH" and "/im/v1/messages/" in url:
                    return _FakeResponse(200, {"code": 0, "msg": "ok", "data": {}})
                if method == "DELETE" and "/im/v1/messages/" in url:
                    return _FakeResponse(400, {"code": 230011, "msg": "recall failed"})
                return _FakeResponse(200, {"code": 0, "msg": "ok", "data": {}})

            svc = self._make_service(tmp, req, env=UserOpenApiEnvConfig(enabled=True, user_access_token="u-1"))

            # Callback event_id persistent dedup
            ev = {"event_id": "ev_dup_1", "operator": {"open_id": "ou_1"}, "context": {"open_message_id": "om_1"}, "action": {"tag": "button"}}
            svc.record_callback_event(ev)
            svc.record_callback_event(ev)
            self.assertEqual(len(svc.list_callbacks()["items"]), 1)

            # Probe skipped (missing chat_id) => ok=False, status="skipped"
            p_skip = svc.probe({"probes": ["group_without_bot"]})
            self.assertFalse(p_skip["ok"])
            self.assertEqual(p_skip["status"], "skipped")

            # Probe cleanup failure => ok=False!
            p_fail_clean = svc.probe({"probes": ["self_card"], "cleanup": True})
            self.assertFalse(p_fail_clean["ok"])
            self.assertEqual(p_fail_clean["results"][0]["cleanup_status"], "failed")

            # Offline validate catches CardValidationError cleanly instead of raising 500
            bad_val = svc.validate({
                "preset": {
                    "kind": "table",
                    "columns": [{"name": "a", "display_name": "A"}],
                    "rows": [{"a": "1", "undeclared": "x"}],
                }
            })
            self.assertFalse(bad_val["valid"])
            self.assertEqual(bad_val["diagnostics"][0]["code"], "USER_OPEN_API_INVALID_TABLE")

    def test_client_cmd_5922_codec_halving_crypto_and_decoder_helpers(self) -> None:
        # Protobuf wire codec round-trip for cmd=5922
        req_bytes = encode_pull_chat_open_id_request(["7400000001", "7400000002"])
        self.assertTrue(len(req_bytes) > 0)

        # Build synthetic PullChatOpenIDByIdsResponse payload: map<int64, string> field 1
        def _varint(v: int) -> bytes:
            out = bytearray()
            while True:
                b = v & 0x7F
                v >>= 7
                if v:
                    out.append(b | 0x80)
                else:
                    out.append(b)
                    return bytes(out)

        val = b"oc_abc1234567890"
        entry = b"\x08" + _varint(7400000001) + b"\x12" + _varint(len(val)) + val
        resp_payload = b"\x0a" + _varint(len(entry)) + entry
        self.assertEqual(decode_pull_chat_open_id_response(resp_payload), {"7400000001": "oc_abc1234567890"})

        # Test HTTP 400 halving on LarkClient without real auth
        client = LarkClient.__new__(LarkClient)
        from collections import OrderedDict
        from loguru import logger
        client.log = logger
        client._open_chat_ids = OrderedDict()
        client._open_chat_untranslatable = OrderedDict()
        client._crypto_chats = {}
        client._cache_lock = threading.Lock()
        client.get_chat_info = lambda cid: {"isCrypto": cid == "999"}  # type: ignore[method-assign]

        def fake_gateway_post(pkt: P.Packet) -> bytes:
            # Reject batch if bad id 7400000002 is inside
            bad_encoded = b"\x08" + _varint(7400000002)
            if bad_encoded in pkt.payload:
                err_resp = requests.Response()
                err_resp.status_code = 400
                raise requests.HTTPError("400", response=err_resp)
            rp = P.Packet()
            rp.payload = resp_payload
            return rp.SerializeToString()

        client._gateway_post = fake_gateway_post  # type: ignore[method-assign]
        mapped = client.translate_open_chat_ids(["7400000001", "7400000002"])
        self.assertEqual(mapped, {"7400000001": "oc_abc1234567890"})
        self.assertEqual(client.get_open_chat_id("7400000001"), "oc_abc1234567890")
        self.assertIsNone(client.get_open_chat_id("7400000002"))  # negative cached
        self.assertTrue(client.is_crypto_chat("999"))
        self.assertFalse(client.is_crypto_chat("888"))

        # Decoder helpers: extract_text_hint_for_open_id strips @mention; extract_card_echo_text handles 4 ways
        hint = decoders.extract_text_hint_for_open_id({"msg_type": 4, "content": "@张三 你好，帮我看下日志"})
        self.assertEqual(hint, "你好，帮我看下日志")

        card_json = json.dumps({"schema": "2.0", "body": {"elements": [{"tag": "markdown", "content": "**结果**：OK"}]}})
        self.assertEqual(decoders.extract_card_echo_text({"jsonCard": card_json}), "结果：OK")
        self.assertEqual(decoders.extract_card_echo_text({"openCardContent": card_json.encode("utf-8")}), "结果：OK")
        self.assertEqual(decoders.extract_card_echo_text({"cardHeader": {"title": "标题"}, "cardDesc": "描述"}), "标题 描述")

        # P1-2: non-text IMAGE message returns empty text hint (never synthetic summary)
        self.assertEqual(decoders.extract_text_hint_for_open_id({"msg_type": 5, "content": "[图片] imageKey=img_v3_abc"}), "")
        # P1-10 & P2-4: decoders crypto variants & client info=None fail-closed + Packet.status!=0 no 6h ban
        self.assertTrue(decoders.is_crypto_chat({"supportView": "VIEW_CRYPTO"}))
        self.assertTrue(decoders.is_crypto_chat({"cryptoChatInfo": {"enabled": True}}))
        client.get_chat_info = lambda cid: None  # type: ignore[method-assign]
        self.assertTrue(client.is_crypto_chat("777"))
        self.assertNotIn("777", client._crypto_chats)

        def fail_status_gateway(pkt: P.Packet) -> bytes:
            rp = P.Packet()
            rp.status = 500
            rp.payload = b""
            return rp.SerializeToString()

        client._gateway_post = fail_status_gateway  # type: ignore[method-assign]
        with self.assertRaises(RuntimeError):
            client.translate_open_chat_ids(["7400000099"])
        self.assertFalse(client._is_open_chat_untranslatable("7400000099"))

        # P2-7: truncated protobuf map entry raises ValueError
        bad_payload = b"\x0a\x06\x08\x7b\x12\x63ab"
        with self.assertRaises(ValueError):
            decode_pull_chat_open_id_response(bad_payload)

    def test_r1_service_uncertain_5xx_cross_process_stream_url_lint_tat_redaction_and_nonblocking_ws(self) -> None:
        from larkx.openapi.service import _strip_images_from_card_node
        from larkx.openapi.stand_in_card import is_uncertain_card_delivery_error
        from larkx.openapi.transport import UserOpenApiError

        with tempfile.TemporaryDirectory() as tmp:
            # P1-2 / P1-6: mapped 503 with custom code & 408 & TimeoutError are uncertain!
            svc_err = UserOpenApiService(
                account_id="default",
                data_dir=Path(tmp) / "err",
                env_config=UserOpenApiEnvConfig(enabled=True, user_access_token="u-1"),
                transport=UserOpenApiTransport(request_fn=lambda m, u, **kw: _FakeResponse(200, {"code": 0, "data": {}})),
                sleep_fn=lambda _s: None,
            )
            mapped_503 = svc_err._map_error(UserOpenApiError(action="send", code=99991400, msg="unavailable", http_status=503), ())
            mapped_408 = svc_err._map_error(UserOpenApiError(action="send", code=123, msg="timeout", http_status=408), ())
            mapped_to = svc_err._map_error(TimeoutError("read timed out"), ())
            self.assertTrue(is_uncertain_card_delivery_error(mapped_503))
            self.assertTrue(is_uncertain_card_delivery_error(mapped_408))
            self.assertTrue(is_uncertain_card_delivery_error(mapped_to))

            # P1-7: _strip_images_from_card_node strips BOTH external URL and expired img_v3_*
            node = {"body": {"elements": [{"tag": "markdown", "content": "![](https://bad.com/a.png) and ![alt](img_v3_expired_123)"}]}}
            cleaned, changed = _strip_images_from_card_node(node)
            self.assertTrue(changed)
            self.assertNotIn("img_v3_expired_123", cleaned["body"]["elements"][0]["content"])

            # P1-8: Cross-process stream persistence (service 1 starts, brand-new service 2 updates & finalizes)
            stream_dir = Path(tmp) / "stream"
            def req_stream(method: str, url: str, **kw: Any) -> _FakeResponse:
                if "/user_info" in url:
                    return _FakeResponse(200, {"code": 0, "data": {"open_id": "ou_s"}})
                if method == "POST" and "/im/v1/messages" in url:
                    return _FakeResponse(200, {"code": 0, "msg": "ok", "data": {"message_id": "om_sp_1"}})
                return _FakeResponse(200, {"code": 0, "msg": "ok", "data": {}})

            s1 = UserOpenApiService(
                account_id="default",
                data_dir=stream_dir,
                env_config=UserOpenApiEnvConfig(enabled=True, user_access_token="u-1"),
                transport=UserOpenApiTransport(request_fn=req_stream),
                sleep_fn=lambda _s: None,
            )
            started = s1.start_stream({"mode": "patch", "title": "跨进程", "finalize": False})
            sid = started["stream_id"]

            s2 = UserOpenApiService(
                account_id="default",
                data_dir=stream_dir,
                env_config=UserOpenApiEnvConfig(enabled=True, user_access_token="u-1"),
                transport=UserOpenApiTransport(request_fn=req_stream),
                sleep_fn=lambda _s: None,
            )
            upd = s2.update_stream(sid, {"content": "第2进程更新", "finalize": True})
            self.assertTrue(upd["finalized"])
            self.assertEqual(upd["sequence"], 2)
            with self.assertRaises(UserOpenApiServiceError) as ctx_409:
                s2.update_stream(sid, {"content": "late"})
            self.assertEqual(ctx_409.exception.status_code, 409)

            # P2-2: raw card with javascript: URL rejected on send; invalid validate card returns valid=False
            with self.assertRaises(UserOpenApiServiceError) as ctx_url:
                s1.send({
                    "receive_id_type": "self",
                    "card": {
                        "kind": "raw",
                        "card": {
                            "schema": "2.0",
                            "card_link": {"url": "javascript:alert(1)"},
                            "body": {"elements": [{"tag": "markdown", "content": "hi"}]},
                        },
                    },
                })
            self.assertEqual(ctx_url.exception.code, "USER_OPEN_API_INVALID_CARD_URL")
            val_bad = s1.validate({"card": {"kind": "raw", "card": None}})
            self.assertFalse(val_bad["valid"])

            # P2-3: refresh_token requires enabled=True
            s_off = UserOpenApiService(
                account_id="default",
                data_dir=Path(tmp) / "off_ref",
                env_config=UserOpenApiEnvConfig(enabled=False, app_id="cli_1", app_secret="sec_1", refresh_token="r-1"),
                transport=UserOpenApiTransport(request_fn=req_stream),
                sleep_fn=lambda _s: None,
            )
            with self.assertRaises(UserOpenApiServiceError) as ctx_off:
                s_off.refresh_token()
            self.assertEqual(ctx_off.exception.code, "USER_OPEN_API_DISABLED")

            # P2-6: _with_valid_uat(record_last_error=False) refresh error does NOT overwrite write last_error
            s_iso = UserOpenApiService(
                account_id="default",
                data_dir=Path(tmp) / "iso",
                env_config=UserOpenApiEnvConfig(enabled=True, app_id="cli_1", app_secret="sec_1", refresh_token="r-bad"),
                transport=UserOpenApiTransport(request_fn=lambda m, u, **kw: _FakeResponse(400, {"code": 99991668, "msg": "bad refresh"})),
                sleep_fn=lambda _s: None,
            )
            s_iso._last_error = "existing write error"
            with self.assertRaises(UserOpenApiServiceError):
                s_iso._with_valid_uat(s_iso.resolved_config(), lambda u, sec: {}, record_last_error=False)
            self.assertEqual(s_iso._last_error, "existing write error")

            # P2-4: start_stream(finalize=True) fallback re-send failure preserves previous_recall & does not double recall
            recall_ids: list[str] = []
            send_count = [0]

            def req_fb_fail(method: str, url: str, **kw: Any) -> _FakeResponse:
                if "/tenant_access_token" in url:
                    return _FakeResponse(200, {"code": 0, "tenant_access_token": "t-secret-xyz", "expire": 7200})
                if "/user_info" in url:
                    return _FakeResponse(200, {"code": 0, "data": {"open_id": "ou_s"}})
                if "/cardkit/v1/cards" in url and method == "POST":
                    return _FakeResponse(200, {"code": 0, "msg": "ok", "data": {"card_id": "ck_fb_1"}})
                if "/settings" in url:
                    return _FakeResponse(400, {"code": 99991672, "msg": "no cardkit perm with t-secret-xyz"})
                if method == "DELETE" and "/im/v1/messages/" in url:
                    recall_ids.append(url.rsplit("/", 1)[-1])
                    return _FakeResponse(200, {"code": 0, "msg": "ok", "data": {}})
                if method == "POST" and "/im/v1/messages" in url:
                    send_count[0] += 1
                    if send_count[0] == 1:
                        return _FakeResponse(200, {"code": 0, "msg": "ok", "data": {"message_id": "om_ck_1"}})
                    return _FakeResponse(400, {"code": 230002, "msg": "fallback send failed"})
                return _FakeResponse(200, {"code": 0, "msg": "ok", "data": {}})

            s_fb = UserOpenApiService(
                account_id="default",
                data_dir=Path(tmp) / "fb",
                env_config=UserOpenApiEnvConfig(enabled=True, app_id="cli_1", app_secret="sec_1", user_access_token="u-1"),
                transport=UserOpenApiTransport(request_fn=req_fb_fail),
                sleep_fn=lambda _s: None,
            )
            with self.assertRaises(UserOpenApiServiceError) as ctx_fb:
                s_fb.start_stream({"mode": "cardkit", "finalize": True})
            self.assertEqual(recall_ids, ["om_ck_1"])  # recalled ONCE, not twice!
            self.assertEqual((ctx_fb.exception.details or {}).get("previous_message_id"), "om_ck_1")
            self.assertTrue(((ctx_fb.exception.details or {}).get("previous_recall") or {}).get("ok"))

            # P1-11: sync_callback_listener does NOT block hot-disable during slow WS handshake
            hs_started = threading.Event()
            hs_release = threading.Event()
            closed_flag = [False]

            class _SlowWS:
                def __init__(self, **kw: Any) -> None:
                    self._connected = False

                def start(self) -> None:
                    hs_started.set()
                    hs_release.wait(timeout=5.0)
                    self._connected = True

                def connected(self) -> bool:
                    return self._connected and not closed_flag[0]

                def close(self) -> None:
                    closed_flag[0] = True
                    hs_release.set()

            s_ws = UserOpenApiService(
                account_id="default",
                data_dir=Path(tmp) / "ws_nonblock",
                env_config=UserOpenApiEnvConfig(enabled=True, app_id="cli_1", app_secret="sec_1", callback_listener_enabled=True),
                ws_client_factory=lambda **kw: _SlowWS(**kw),
                sleep_fn=lambda _s: None,
            )
            t_start = threading.Thread(target=s_ws.start)
            t_start.start()
            self.assertTrue(hs_started.wait(timeout=2.0))
            t0 = time.monotonic()
            s_ws.update_config({"enabled": False})
            elapsed = time.monotonic() - t0
            t_start.join(timeout=2.0)
            self.assertLess(elapsed, 0.5)
            self.assertTrue(closed_flag[0])
            self.assertIsNone(s_ws._socket)

    def test_r2_cross_process_cardkit_to_patch_monotonic_seq_cardkit_echo_fp_and_validate_kinds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # P1-1 & P2-1: Cross-process CardKit -> PATCH fallback keeps sequence monotonic and svc1 adopts PATCH!
            stream_dir = Path(tmp) / "r2_stream"
            fail_cardkit_stream = [False]
            patched_ids: list[str] = []
            cardkit_stream_calls: list[int] = []
            recorded_echo_fps: list[str] = []
            msg_counter = [0]

            def req_r2(method: str, url: str, **kw: Any) -> _FakeResponse:
                body = kw.get("json") or {}
                if "/tenant_access_token" in url:
                    return _FakeResponse(200, {"code": 0, "tenant_access_token": "t-r2", "expire": 7200})
                if "/user_info" in url:
                    return _FakeResponse(200, {"code": 0, "data": {"open_id": "ou_r2"}})
                if "/cardkit/v1/cards" in url and method == "POST":
                    return _FakeResponse(200, {"code": 0, "msg": "ok", "data": {"card_id": "ck_r2_1"}})
                if "/elements/" in url and method == "PUT":
                    if fail_cardkit_stream[0]:
                        return _FakeResponse(400, {"code": 99991672, "msg": "no cardkit perm"})
                    cardkit_stream_calls.append(int(body.get("sequence", 0)))
                    return _FakeResponse(200, {"code": 0, "msg": "ok", "data": {}})
                if method == "POST" and "/im/v1/messages" in url:
                    msg_counter[0] += 1
                    return _FakeResponse(200, {"code": 0, "msg": "ok", "data": {"message_id": f"om_r2_{msg_counter[0]}"}})
                if method == "PATCH" and "/im/v1/messages/" in url:
                    patched_ids.append(url.rsplit("/", 1)[-1])
                    return _FakeResponse(200, {"code": 0, "msg": "ok", "data": {}})
                return _FakeResponse(200, {"code": 0, "msg": "ok", "data": {}})

            echo_hooks = (
                lambda cid, u, fp, inf: (recorded_echo_fps.append(fp), len(recorded_echo_fps))[1],
                lambda eid, **kw: None,
            )

            svc1 = UserOpenApiService(
                account_id="default",
                data_dir=stream_dir,
                env_config=UserOpenApiEnvConfig(enabled=True, app_id="cli_1", app_secret="sec_1", user_access_token="u-1"),
                transport=UserOpenApiTransport(request_fn=req_r2),
                echo_hooks=echo_hooks,
                sleep_fn=lambda _s: None,
            )
            svc2 = UserOpenApiService(
                account_id="default",
                data_dir=stream_dir,
                env_config=UserOpenApiEnvConfig(enabled=True, app_id="cli_1", app_secret="sec_1", user_access_token="u-1"),
                transport=UserOpenApiTransport(request_fn=req_r2),
                echo_hooks=echo_hooks,
                sleep_fn=lambda _s: None,
            )

            started = svc1.start_stream({"mode": "cardkit", "title": "流式", "initial_content": "初始内容", "finalize": False})
            sid = started["stream_id"]
            # P2-1: CardKit card_id send MUST record non-empty content fingerprint!
            self.assertTrue(len(recorded_echo_fps) >= 1 and len(recorded_echo_fps[0]) == 64)

            u1 = svc1.update_stream(sid, {"content": "chunk 1", "finalize": False})
            u2 = svc1.update_stream(sid, {"content": "chunk 2", "finalize": False})
            self.assertEqual((u1["sequence"], u2["sequence"]), (2, 3))

            # svc2 triggers CardKit failure -> falls back to PATCH with strictly monotonic sequence (>3)!
            fail_cardkit_stream[0] = True
            fb = svc2.update_stream(sid, {"content": "chunk 3", "finalize": False})
            self.assertEqual(fb["mode"], "patch")
            self.assertTrue(fb["fallback_used"])
            self.assertGreater(fb["sequence"], 3)
            patch_msg_id = fb["message_id"]
            self.assertNotEqual(patch_msg_id, "om_r2_1")

            # svc1 MUST adopt disk PATCH fallback and patch live patch_msg_id (NEVER hit recalled om_r2_1!)
            fail_cardkit_stream[0] = False
            fin = svc1.update_stream(sid, {"content": "final", "finalize": True})
            self.assertEqual(fin["mode"], "patch")
            self.assertEqual(fin["message_id"], patch_msg_id)
            self.assertGreater(fin["sequence"], fb["sequence"])
            self.assertEqual(patched_ids, [patch_msg_id])

            # P2-3: validate() rejects invalid template / card_id / unknown kind wrapper dicts
            for bad_card in (
                {"kind": "template", "template_id": ""},
                {"kind": "card_id", "card_id": None},
                {"kind": "unknown_kind"},
            ):
                r_bad = svc1.validate({"card": bad_card})
                self.assertFalse(r_bad["valid"], msg=f"should reject {bad_card}")
                self.assertEqual(r_bad["diagnostics"][0]["code"], "USER_OPEN_API_INVALID_CARD")
            self.assertTrue(svc1.validate({"card": {"kind": "template", "template_id": "AAq123"}})["valid"])
            self.assertTrue(svc1.validate({"card": {"kind": "card_id", "card_id": "ck_123"}})["valid"])

            # R3 Nit-1: Pure whitespace consistently rejected across template / card_id / markdown
            for ws_card in (
                {"kind": "template", "template_id": "   "},
                {"kind": "card_id", "card_id": "   "},
                {"kind": "markdown", "markdown": "   "},
            ):
                r_ws = svc1.validate({"card": ws_card})
                self.assertFalse(r_ws["valid"], msg=f"should reject whitespace {ws_card}")

            # R3 P2-1: Unrelated stream persistence on svc1 MUST NOT roll back newer stream state persisted by svc2!
            st_a = svc1.start_stream({"mode": "cardkit", "title": "流A", "finalize": False})
            sid_a = st_a["stream_id"]
            # svc2 falls back sid_a to patch (seq > 1)
            fail_cardkit_stream[0] = True
            fb_a = svc2.update_stream(sid_a, {"content": "A降级", "finalize": False})
            self.assertEqual(fb_a["mode"], "patch")
            # svc1 creates an unrelated stream sid_b -> triggers _persist_streams_unlocked()
            fail_cardkit_stream[0] = False
            svc1.start_stream({"mode": "patch", "title": "流B", "finalize": False})
            # Check disk AND svc1 memory: sid_a MUST still be mode="patch" with fb_a["message_id"]!
            disk_after = json.loads((stream_dir / "user_openapi_streams.json").read_text(encoding="utf-8"))
            self.assertEqual(disk_after["active"][sid_a]["mode"], "patch")
            self.assertEqual(disk_after["active"][sid_a]["message_id"], fb_a["message_id"])
            self.assertEqual(svc1._streams[sid_a].mode, "patch")

            # R3 P2-2: Cross-process finalizing=False rollback sync prevents permanent 409 lockup
            svc1._streams[sid_a].finalizing = True
            disk_after["active"][sid_a]["finalizing"] = False
            (stream_dir / "user_openapi_streams.json").write_text(json.dumps(disk_after), encoding="utf-8")
            res_after_rb = svc1.update_stream(sid_a, {"content": "回滚后继续", "finalize": True})
            self.assertTrue(res_after_rb["finalized"])


if __name__ == "__main__":
    unittest.main()
