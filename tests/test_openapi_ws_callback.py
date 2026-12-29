from __future__ import annotations

import asyncio
import base64
import json
import os
import time
import unittest

os.environ["LARKX_NO_DOTENV"] = "1"

from larkx.openapi.ws_callback import (
    FRAME_METHOD_CONTROL,
    FRAME_METHOD_DATA,
    CallbackWSClient,
    FragmentCache,
)
from larkx.proto import proto_pb2 as P


def _make_frame(method: int, headers: dict[str, str], payload: bytes, seqid: int = 1, service: int = 99) -> bytes:
    f = P.Frame()
    f.seqid = seqid
    f.logid = seqid
    f.service = service
    f.method = method
    for k, v in headers.items():
        h = f.headers.add()
        h.key = k
        h.value = v
    f.payload = payload
    return f.SerializeToString()


class TestOpenApiWSCallback(unittest.TestCase):
    def test_fragment_cache_reassembly_and_validation(self) -> None:
        now = [100.0]
        fc = FragmentCache(ttl_s=10.0, now_fn=lambda: now[0])
        data = json.dumps({"hello": "world"}).encode("utf-8")
        p0, p1 = data[:8], data[8:]

        self.assertIsNone(fc.merge("m1", 2, 1, p1))
        self.assertEqual(fc.merge("m1", 2, 0, p0), {"hello": "world"})

        # Invalid metadata rejected
        with self.assertRaises(ValueError):
            fc.merge("m2", 0, 0, b"{}")
        with self.assertRaises(ValueError):
            fc.merge("m2", 2, 2, b"{}")
        fc.merge("m3", 2, 0, b'{"a":')
        with self.assertRaises(ValueError):
            fc.merge("m3", 3, 1, b"1}")

        # Expiry pruning
        fc.merge("m4", 2, 0, b'{"a":')
        now[0] += 15.0
        self.assertIsNone(fc.merge("m4", 2, 1, b"1}"))

    def test_handle_raw_frame_card_callback_and_pong(self) -> None:
        received: list[dict] = []

        def on_event(ev: dict) -> dict:
            received.append(ev)
            return {"toast": {"type": "info", "content": "已收到交互回调"}}

        client = CallbackWSClient(
            app_id="cli_1",
            app_secret="sec_1",
            base_url="https://open.feishu.cn",
            on_event=on_event,
        )

        # Pong control frame updates intervals
        pong_raw = _make_frame(
            FRAME_METHOD_CONTROL,
            {"type": "pong"},
            json.dumps({"PingInterval": 45, "ReconnectInterval": 10, "ReconnectCount": 5}).encode("utf-8"),
        )
        self.assertIsNone(asyncio.run(client.handle_raw_frame(pong_raw)))
        self.assertEqual(client._ping_interval_s, 45.0)

        # Data frame for card.action.trigger returns ACK frame with base64 JSON + biz_rt
        event_payload = {
            "schema": "2.0",
            "header": {"event_id": "ev_123", "event_type": "card.action.trigger"},
            "event": {
                "operator": {"open_id": "ou_op1"},
                "context": {"open_message_id": "om_msg1", "open_chat_id": "oc_chat1"},
                "action": {"tag": "button", "value": {"k": "v"}},
                "token": "tok_cb_1",
            },
        }
        data_raw = _make_frame(
            FRAME_METHOD_DATA,
            {"type": "event", "message_id": "mid_1", "sum": "1", "seq": "0"},
            json.dumps(event_payload).encode("utf-8"),
        )
        ack_raw = asyncio.run(client.handle_raw_frame(data_raw))
        assert ack_raw is not None
        self.assertEqual(len(received), 1)
        self.assertEqual(received[0]["event_id"], "ev_123")

        ack_frame = P.Frame()
        ack_frame.ParseFromString(ack_raw)
        hdrs = {h.key: h.value for h in ack_frame.headers}
        self.assertIn("biz_rt", hdrs)
        body = json.loads(ack_frame.payload.decode("utf-8"))
        self.assertEqual(body["code"], 200)
        decoded_result = json.loads(base64.b64decode(body["data"]).decode("utf-8"))
        self.assertEqual(decoded_result["toast"]["content"], "已收到交互回调")

    def test_ack_timeout_fast_return_prevents_200341(self) -> None:
        done_flag = [False]

        def slow_handler(ev: dict) -> dict:
            time.sleep(0.25)
            done_flag[0] = True
            return {"toast": {"type": "info", "content": "done"}}

        client = CallbackWSClient(
            app_id="cli_1",
            app_secret="sec_1",
            base_url="https://open.feishu.cn",
            on_event=slow_handler,
            ack_timeout_s=0.05,
        )
        event_payload = {
            "header": {"event_id": "ev_slow", "event_type": "card.action.trigger"},
            "event": {"operator": {"open_id": "ou_1"}, "action": {"tag": "button"}},
        }
        raw = _make_frame(
            FRAME_METHOD_DATA,
            {"type": "event", "message_id": "mid_slow", "sum": "1", "seq": "0"},
            json.dumps(event_payload).encode("utf-8"),
        )
        async def _measure() -> tuple[float, bytes | None]:
            t0 = time.monotonic()
            ack = await client.handle_raw_frame(raw)
            return time.monotonic() - t0, ack

        elapsed, ack_raw = asyncio.run(_measure())
        self.assertLess(elapsed, 0.2)
        assert ack_raw is not None
        ack_frame = P.Frame()
        ack_frame.ParseFromString(ack_raw)
        body = json.loads(ack_frame.payload.decode("utf-8"))
        self.assertEqual(body["code"], 200)
        decoded = json.loads(base64.b64decode(body["data"]).decode("utf-8"))
        self.assertEqual(decoded["toast"]["content"], "后台处理中")
        self.assertTrue(done_flag[0])

    def test_r1_logid_new_preserved_endpoint_bool_redirect_and_fragment_limits(self) -> None:
        # P1-1: Field 9 (LogIDNew) preserved verbatim in build_ack_frame
        logid_new_val = b"20261230_logid_new_abc"
        event_payload = {
            "header": {"event_id": "ev_log9", "event_type": "card.action.trigger"},
            "event": {"operator": {"open_id": "ou_1"}, "action": {"tag": "button"}},
        }
        raw_base = _make_frame(
            FRAME_METHOD_DATA,
            {"type": "event", "message_id": "mid_9", "sum": "1", "seq": "0"},
            json.dumps(event_payload).encode("utf-8"),
        )
        # Append protobuf wire field 9 (tag = (9<<3)|2 = 0x4a)
        raw_with_field9 = raw_base + b"\x4a" + bytes([len(logid_new_val)]) + logid_new_val
        client = CallbackWSClient(
            app_id="cli_1",
            app_secret="sec_1",
            base_url="https://open.feishu.cn",
            on_event=lambda ev: {"toast": {"type": "info", "content": "ok"}},
        )
        ack_bytes = asyncio.run(client.handle_raw_frame(raw_with_field9))
        assert ack_bytes is not None
        self.assertIn(logid_new_val, ack_bytes)

        # P1-1: endpoint rejects code=False and 3xx redirects with allow_redirects=False
        seen_kw: list[dict] = []

        class _EpResp:
            def __init__(self, status: int, body: dict):
                self.status_code = status
                self._body = body

            def json(self) -> dict:
                return self._body

        c_bool = CallbackWSClient(
            app_id="cli_1",
            app_secret="sec_1",
            base_url="https://open.feishu.cn",
            on_event=lambda ev: None,
            endpoint_post_fn=lambda url, **kw: (seen_kw.append(kw), _EpResp(200, {"code": False, "data": {"URL": "wss://x"}}))[1],
        )
        with self.assertRaises(RuntimeError):
            c_bool._pull_endpoint_config()
        self.assertFalse(seen_kw[0].get("allow_redirects", True))

        c_302 = CallbackWSClient(
            app_id="cli_1",
            app_secret="sec_1",
            base_url="https://open.feishu.cn",
            on_event=lambda ev: None,
            endpoint_post_fn=lambda url, **kw: _EpResp(302, {}),
        )
        with self.assertRaises(RuntimeError):
            c_302._pull_endpoint_config()

        c_500 = CallbackWSClient(
            app_id="cli_1",
            app_secret="sec_1",
            base_url="https://open.feishu.cn",
            on_event=lambda ev: None,
            endpoint_post_fn=lambda url, **kw: _EpResp(500, {"code": 0, "data": {"URL": "wss://x"}}),
        )
        with self.assertRaises(RuntimeError):
            c_500._pull_endpoint_config()

        # P2-8: FragmentCache rejects total > 256 and empty message_id for multi-part frames
        cache = FragmentCache()
        with self.assertRaises(ValueError):
            cache.merge("m_huge", 1000, 0, b"{}")
        with self.assertRaises(ValueError):
            cache.merge("", 2, 0, b"{")


if __name__ == "__main__":
    unittest.main()
