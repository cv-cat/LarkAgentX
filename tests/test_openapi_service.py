from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from collections import OrderedDict
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

os.environ["LARKX_NO_DOTENV"] = "1"

import requests
from loguru import logger

from larkx.client import (
    LarkClient,
    decode_pull_chat_open_id_response,
    encode_pull_chat_open_id_request,
)
from larkx.openapi.config import UserOpenApiEnvConfig
from larkx.openapi.service import UserOpenApiServiceError, _strip_images_from_card_node
from larkx.openapi.stand_in_card import is_uncertain_card_delivery_error
from larkx.openapi.transport import UserOpenApiError, UserOpenApiTransport
from larkx.proto import decoders, proto_pb2 as P
from tests._openapi_helpers import FakeResponse, make_openapi_service


class TestOpenApiServiceAndClientHooks(unittest.TestCase):
    def test_fail_closed_and_hot_disable_rejects_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            calls: list[str] = []

            def req(method: str, url: str, **kw: Any) -> FakeResponse:
                calls.append(f"{method} {url}")
                return FakeResponse(200, {"code": 0, "msg": "ok", "data": {"message_id": "om_1"}})

            svc = make_openapi_service(
                tmp,
                req,
                env=UserOpenApiEnvConfig(user_access_token="u-tok", app_id="cli_1", app_secret="sec_1"),
            )
            svc.start()
            self.assertFalse(svc.is_ready())
            with self.assertRaises(UserOpenApiServiceError) as ctx:
                svc.send({"receive_id_type": "open_id", "receive_id": "ou_1", "card": {"kind": "raw", "card": {"schema": "2.0", "body": {"elements": []}}}})
            self.assertEqual(ctx.exception.code, "USER_OPEN_API_DISABLED")
            self.assertEqual(calls, [])

            svc.update_config({"enabled": True})
            self.assertTrue(svc.is_ready())
            svc.update_config({"enabled": False})
            with self.assertRaises(UserOpenApiServiceError) as ctx2:
                svc.recall("om_1")
            self.assertEqual(ctx2.exception.code, "USER_OPEN_API_DISABLED")

    def test_strict_http_200_non_json_and_missing_code_and_empty_message_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            responses = [
                FakeResponse(200, "<html>login page</html>", {"content-type": "text/html"}),
                FakeResponse(200, {"msg": "no numeric code"}),
                FakeResponse(200, {"code": 0, "msg": "ok", "data": {}}),
            ]
            svc = make_openapi_service(tmp, lambda m, u, **kw: responses.pop(0), env=UserOpenApiEnvConfig(enabled=True, user_access_token="u-1"))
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

            def req(method: str, url: str, **kw: Any) -> FakeResponse:
                if "/oauth/token" in url:
                    refresh_calls[0] += 1
                    return FakeResponse(200, {"code": 0, "data": {"access_token": f"u-new-{refresh_calls[0]}", "refresh_token": "ur-new", "expires_in": 7200}})
                auth = (kw.get("headers") or {}).get("Authorization", "")
                if auth == "Bearer u-old":
                    return FakeResponse(200, {"code": 99991663, "msg": "token expired"})
                return FakeResponse(200, {"code": 0, "msg": "ok", "data": {"message_id": "om_refreshed"}})

            svc = make_openapi_service(
                tmp,
                req,
                env=UserOpenApiEnvConfig(enabled=True, app_id="cli_1", app_secret="sec_1", user_access_token="u-old", refresh_token="ur-old"),
            )
            r1 = svc.send({"receive_id_type": "open_id", "receive_id": "ou_1", "msg_type": "text", "content": '{"text":"hi"}'})
            self.assertEqual(r1["message_id"], "om_refreshed")
            self.assertEqual(refresh_calls[0], 1)

            after = svc._perform_refresh(svc.resolved_config(), stale_token="u-old")
            self.assertEqual(after.user_access_token, "u-new-1")
            self.assertEqual(refresh_calls[0], 1)

    def test_resolve_open_message_id_230027_tat_fallback_230002_isolation_and_fuzzy_text_check(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            now_box = [1_700_000_000_000]
            token_file = Path(tmp) / "uat.json"
            token_file.write_text(json.dumps({"user_access_token": "u-no-read"}), encoding="utf-8")
            list_calls: list[tuple[str, dict[str, list[str]]]] = []

            def req(method: str, url: str, **kw: Any) -> FakeResponse:
                auth = (kw.get("headers") or {}).get("Authorization", "")
                if "/tenant_access_token/" in url:
                    return FakeResponse(200, {"code": 0, "data": {"tenant_access_token": "t-app-1", "expire": 7200}})
                if "/open-apis/im/v1/messages?" in url:
                    qs = parse_qs(urlparse(url).query)
                    list_calls.append((auth, qs))
                    cid = qs["container_id"][0]
                    if auth == "Bearer u-no-read":
                        return FakeResponse(200, {"code": 230027, "msg": "no get_as_user permission"})
                    if auth == "Bearer t-app-1" and cid == "oc_no_bot":
                        return FakeResponse(200, {"code": 230002, "msg": "bot not in chat"})
                    return FakeResponse(200, {
                        "code": 0,
                        "data": {
                            "items": [
                                {
                                    "message_id": "om_hit_1",
                                    "thread_id": "omt_1",
                                    "create_time": "1700000000450",
                                    "body": {"content": json.dumps({"text": "@_user_1 汇报一下今天的进展"})},
                                }
                            ]
                        },
                    })
                return FakeResponse(200, {"code": 0, "data": {"message_id": "om_sent"}})

            svc = make_openapi_service(
                tmp,
                req,
                env=UserOpenApiEnvConfig(enabled=True, app_id="cli_1", app_secret="sec_1", token_file=str(token_file)),
                now_box=now_box,
            )
            svc._last_error = "existing write error"

            # 1. UAT 230027 -> TAT fallback on oc_with_bot; last_error untouched
            hit = svc.resolve_open_message_id(
                numeric_message_id="7400000001",
                open_chat_id="oc_with_bot",
                create_time=1_700_000_000,
                text_hint="汇报一下今天的进展",
            )
            self.assertEqual(hit, {"om_id": "om_hit_1", "thread_id": "omt_1"})
            self.assertEqual(svc._last_error, "existing write error")
            st = svc.status()
            self.assertTrue(st["group_message_lookup"]["uat_missing_read_scope"])
            self.assertEqual(st["group_message_lookup"]["last_source"], "tat")

            # 2. Fuzzy ±1000ms single candidate with mismatched or missing/mention-only text MUST return None (P1-4)
            for bad_hint in ("完全不相关的问题", None, "", "@chovey "):
                self.assertIsNone(
                    svc.resolve_open_message_id(
                        numeric_message_id=f"7400000002_{bad_hint!r}",
                        open_chat_id="oc_with_bot",
                        create_time=1_700_000_000,
                        text_hint=bad_hint,
                    ),
                    msg=f"fuzzy window should reject hint={bad_hint!r}",
                )
            # Exact-ms match still succeeds without text_hint
            self.assertEqual(
                svc.resolve_open_message_id(
                    numeric_message_id="7400000002_exact",
                    open_chat_id="oc_with_bot",
                    create_time=1_700_000_000_450,
                    text_hint=None,
                ),
                {"om_id": "om_hit_1", "thread_id": "omt_1"},
            )

            # 3. TAT 230002 on oc_no_bot negative-cached ONLY for oc_no_bot
            self.assertIsNone(
                svc.resolve_open_message_id(
                    numeric_message_id="7400000003",
                    open_chat_id="oc_no_bot",
                    create_time=1_700_000_000,
                    text_hint="汇报一下今天的进展",
                )
            )
            calls_before = len(list_calls)
            self.assertIsNone(
                svc.resolve_open_message_id(
                    numeric_message_id="7400000004",
                    open_chat_id="oc_no_bot",
                    create_time=1_700_000_000,
                    text_hint="汇报一下今天的进展",
                )
            )
            self.assertEqual(len(list_calls), calls_before)
            self.assertEqual(
                svc.resolve_open_message_id(
                    numeric_message_id="7400000005",
                    open_chat_id="oc_with_bot",
                    create_time=1_700_000_000,
                    text_hint="汇报一下今天的进展",
                ),
                {"om_id": "om_hit_1", "thread_id": "omt_1"},
            )

            # 4. Hot-swapping token_file clears UAT read_perm_denied_cache immediately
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
        t = UserOpenApiTransport(
            request_fn=lambda m, u, **kw: (seen_urls.append(u), FakeResponse(200, {"code": 0, "data": {"items": []}}))[1]
        )
        t.list_messages("https://open.feishu.cn", "u-1", container_id_type="thread", container_id="omt_1", start_time="100", end_time="200")
        qs = parse_qs(urlparse(seen_urls[0]).query)
        self.assertNotIn("start_time", qs)
        self.assertNotIn("end_time", qs)

    def test_invalid_image_230099_200570_retries_once_with_same_uuid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            attempts: list[dict[str, Any]] = []

            def req(method: str, url: str, **kw: Any) -> FakeResponse:
                body = kw.get("json") or {}
                attempts.append(body)
                if len(attempts) == 1:
                    return FakeResponse(400, {"code": 230099, "msg": "ErrCode: 200570 card contains invalid image keys"})
                return FakeResponse(200, {"code": 0, "msg": "ok", "data": {"message_id": "om_img_fixed"}})

            svc = make_openapi_service(tmp, req, env=UserOpenApiEnvConfig(enabled=True, user_access_token="u-1"))
            res = svc.send({
                "receive_id_type": "open_id",
                "receive_id": "ou_1",
                "uuid": "same_uuid_123",
                "card": {
                    "kind": "raw",
                    "card": {"schema": "2.0", "body": {"elements": [{"tag": "img", "img_key": "img_v3_bad"}]}},
                },
            })
            self.assertEqual(res["message_id"], "om_img_fixed")
            self.assertEqual(len(attempts), 2)
            self.assertEqual(attempts[0]["uuid"], "same_uuid_123")
            self.assertEqual(attempts[1]["uuid"], "same_uuid_123")
            self.assertIn("[Image omitted]", attempts[1]["content"])

    def test_single_track_patch_stream_throttle_cross_process_concurrent_and_409_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stream_dir = Path(tmp) / "stream"
            now_box = [1_700_000_000_000]
            sleeps: list[float] = []
            patch_contents: list[str] = []
            fail_next_patch = [False]
            fail_img_once = [False]
            msg_counter = [0]

            def req(method: str, url: str, **kw: Any) -> FakeResponse:
                body = kw.get("json") or {}
                if "/user_info" in url:
                    return FakeResponse(200, {"code": 0, "data": {"open_id": "ou_self"}})
                if method == "POST" and "/im/v1/messages" in url:
                    msg_counter[0] += 1
                    return FakeResponse(200, {"code": 0, "msg": "ok", "data": {"message_id": f"om_st_{msg_counter[0]}"}})
                if method == "PATCH" and "/im/v1/messages/" in url:
                    if fail_next_patch[0]:
                        fail_next_patch[0] = False
                        return FakeResponse(503, {"code": 99991400, "msg": "temp unavailable"})
                    if fail_img_once[0]:
                        fail_img_once[0] = False
                        return FakeResponse(400, {"code": 230099, "msg": "ErrCode: 200570 invalid image"})
                    card = json.loads(body["content"])
                    patch_contents.append(card["body"]["elements"][0]["content"])
                    return FakeResponse(200, {"code": 0, "msg": "ok", "data": {}})
                return FakeResponse(200, {"code": 0, "msg": "ok", "data": {}})

            def fake_sleep(sec: float) -> None:
                sleeps.append(sec)
                now_box[0] += int(sec * 1000)

            s1 = make_openapi_service(
                stream_dir, req, env=UserOpenApiEnvConfig(enabled=True, user_access_token="u-1"), now_box=now_box, sleep_fn=fake_sleep
            )
            s2 = make_openapi_service(
                stream_dir, req, env=UserOpenApiEnvConfig(enabled=True, user_access_token="u-1"), now_box=now_box, sleep_fn=fake_sleep
            )

            # 1. Immediate finalize=True without chunks rejects subsequent updates with 409
            fin0 = s1.start_stream({"title": "即时完成", "initial_content": "done", "finalize": True})
            self.assertEqual(fin0["mode"], "patch")
            self.assertTrue(fin0["finalized"])
            with self.assertRaises(UserOpenApiServiceError) as ctx0:
                s1.update_stream(fin0["stream_id"], {"content": "late"})
            self.assertEqual(ctx0.exception.status_code, 409)
            self.assertEqual(ctx0.exception.code, "USER_OPEN_API_STREAM_FINALIZED")

            # 2. Cross-process continuation + >=220ms PATCH throttle + 230099 image strip retry
            st = s1.start_stream({"title": "跨进程流", "initial_content": "init", "finalize": False})
            sid = st["stream_id"]
            u1 = s1.update_stream(sid, {"content": "part 1", "finalize": False})
            self.assertEqual(u1["version"], 2)
            # Second immediate patch on same message triggers >=220ms throttle
            u2 = s1.update_stream(sid, {"content": "part 2", "finalize": False})
            self.assertEqual(u2["version"], 3)
            self.assertTrue(any(s >= 0.21 for s in sleeps))

            # Brand-new process instance s2 updates with invalid image (230099 retry) & failed finalize rolls back finalizing flag
            fail_img_once[0] = True
            u3 = s2.update_stream(sid, {"content": "![bad](img_v3_bad) part 3", "finalize": False})
            self.assertEqual(u3["version"], 4)
            self.assertIn("[Image omitted: bad]", patch_contents[-1])
            self.assertNotIn("img_v3_bad", patch_contents[-1])

            fail_next_patch[0] = True
            with self.assertRaises(UserOpenApiServiceError):
                s2.update_stream(sid, {"content": "try final", "finalize": True})

            # After failed finalize rollback, s1 can still finalize cleanly (no permanent 409 deadlock!)
            u4 = s1.update_stream(sid, {"content": "final ok", "finalize": True})
            self.assertTrue(u4["finalized"])
            self.assertEqual(u4["version"], 5)
            with self.assertRaises(UserOpenApiServiceError) as ctx_409:
                s2.update_stream(sid, {"content": "after finalize"})
            self.assertEqual(ctx_409.exception.status_code, 409)

            # 3. Concurrent updates on same stream serialize cleanly with monotonic versions
            st_c = s1.start_stream({"title": "并发流", "finalize": False})
            sid_c = st_c["stream_id"]
            versions: list[int] = []
            errs: list[Exception] = []

            def worker(idx: int) -> None:
                try:
                    r = s1.update_stream(sid_c, {"content": f"chunk {idx}", "finalize": False})
                    versions.append(r["version"])
                except Exception as exc:
                    errs.append(exc)

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(errs, [])
            self.assertEqual(sorted(versions), [2, 3, 4, 5])

            # 4. Expired stream returns 404
            now_box[0] += 2 * 60 * 60 * 1000
            with self.assertRaises(UserOpenApiServiceError) as ctx_exp:
                s1.update_stream(sid_c, {"content": "expired"})
            self.assertEqual(ctx_exp.exception.status_code, 404)

    def test_r1_blind_review_stream_preemption_inline_failure_and_cross_process_throttle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # 1. [P1-1] Controlled preemption: stale non-finalize MUST NOT overwrite finalized card
            pre_dir = Path(tmp) / "preempt"
            sent_patches: list[str] = []

            def req_pre(method: str, url: str, **kw: Any) -> FakeResponse:
                body = kw.get("json") or {}
                if "/user_info" in url:
                    return FakeResponse(200, {"code": 0, "data": {"open_id": "ou_self"}})
                if method == "POST" and "/im/v1/messages" in url:
                    return FakeResponse(200, {"code": 0, "msg": "ok", "data": {"message_id": "om_pre_1"}})
                if method == "PATCH" and "/im/v1/messages/" in url:
                    card = json.loads(body["content"])
                    sent_patches.append(card["body"]["elements"][0]["content"])
                    return FakeResponse(200, {"code": 0, "msg": "ok", "data": {}})
                return FakeResponse(200, {"code": 0, "msg": "ok", "data": {}})

            svc = make_openapi_service(pre_dir, req_pre, env=UserOpenApiEnvConfig(enabled=True, user_access_token="u-1"))
            sid = svc.start_stream({"title": "抢占测试", "finalize": False})["stream_id"]
            stripe = svc._lock_stripe(sid)

            # Gate Thread N right before acquiring stream op lock while Thread F completes finalize
            orig_lock = svc._stream_stripe_locks[stripe]
            n_paused = threading.Event()
            release_n = threading.Event()

            class _PreemptLock:
                def __enter__(self) -> None:
                    if threading.current_thread().name == "thread-N":
                        n_paused.set()
                        release_n.wait(timeout=5.0)
                    orig_lock.acquire()

                def __exit__(self, *exc: Any) -> None:
                    orig_lock.release()

            svc._stream_stripe_locks[stripe] = _PreemptLock()  # type: ignore[assignment]
            n_err: list[Exception] = []

            def run_n() -> None:
                try:
                    svc.update_stream(sid, {"content": "STALE_RUNNING", "finalize": False})
                except Exception as exc:
                    n_err.append(exc)

            tn = threading.Thread(target=run_n, name="thread-N")
            tn.start()
            self.assertTrue(n_paused.wait(timeout=2.0))
            fin_res = svc.update_stream(sid, {"content": "FINAL_DONE", "finalize": True})
            self.assertTrue(fin_res["finalized"])
            release_n.set()
            tn.join(timeout=5.0)

            self.assertEqual(sent_patches, ["FINAL_DONE"])
            self.assertEqual(len(n_err), 1)
            self.assertIsInstance(n_err[0], UserOpenApiServiceError)
            self.assertEqual(n_err[0].code, "USER_OPEN_API_STREAM_FINALIZED")
            self.assertEqual(n_err[0].status_code, 409)

            # 2. [P1-2] start_stream inline chunk failure: deterministic -> recall + cleanup active; uncertain -> no blind recall
            in_dir = Path(tmp) / "inline_fail"
            ops: list[str] = []
            fail_mode = ["biz"]

            def req_inline(method: str, url: str, **kw: Any) -> FakeResponse:
                ops.append(method)
                if "/user_info" in url:
                    return FakeResponse(200, {"code": 0, "data": {"open_id": "ou_self"}})
                if method == "POST" and "/im/v1/messages" in url:
                    return FakeResponse(200, {"code": 0, "msg": "ok", "data": {"message_id": f"om_inl_{len(ops)}"}})
                if method == "PATCH" and "/im/v1/messages/" in url:
                    if fail_mode[0] == "biz":
                        return FakeResponse(400, {"code": 230001, "msg": "bad param"})
                    raise TimeoutError("patch read timed out")
                return FakeResponse(200, {"code": 0, "msg": "ok", "data": {}})

            svc_i = make_openapi_service(in_dir, req_inline, env=UserOpenApiEnvConfig(enabled=True, user_access_token="u-1"))
            with self.assertRaises(UserOpenApiServiceError) as ctx_biz:
                svc_i.start_stream({"title": "内联失败", "chunks": ["hello"]})
            self.assertEqual(ops, ["GET", "POST", "PATCH", "DELETE"])
            det = ctx_biz.exception.details or {}
            self.assertTrue(det.get("delivered"))
            self.assertTrue(str(det.get("stream_id", "")).startswith("uos_"))
            self.assertTrue(str(det.get("message_id", "")).startswith("om_inl_"))
            self.assertTrue((det.get("cleanup") or {}).get("ok"))
            reg_disk = json.loads((in_dir / "user_openapi_streams.json").read_text(encoding="utf-8"))
            self.assertNotIn(det["stream_id"], reg_disk.get("active", {}))
            with self.assertRaises(UserOpenApiServiceError) as ctx_re:
                svc_i.update_stream(det["stream_id"], {"content": "after recall"})
            self.assertEqual(ctx_re.exception.status_code, 409)

            ops.clear()
            fail_mode[0] = "uncertain"
            with self.assertRaises(UserOpenApiServiceError) as ctx_unc:
                svc_i.start_stream({"title": "内联不确定", "chunks": ["hello"]})
            self.assertEqual(ops, ["POST", "PATCH"])  # NO blind DELETE on uncertain error!
            det_u = ctx_unc.exception.details or {}
            self.assertTrue(det_u.get("delivered"))
            self.assertEqual((det_u.get("cleanup") or {}).get("skipped_reason"), "uncertain_delivery")

            # 3. [P1-3] Real multi-process (6 OS processes) concurrent stream PATCH throttle >= 215ms
            mp_dir = Path(tmp) / "mp_throttle"
            svc_mp = make_openapi_service(
                mp_dir,
                lambda m, u, **kw: FakeResponse(200, {"code": 0, "msg": "ok", "data": {"open_id": "ou_mp"} if "/user_info" in u else {"message_id": "om_mp_1"}}),
                env=UserOpenApiEnvConfig(enabled=True, user_access_token="u-1"),
            )
            mp_sid = svc_mp.start_stream({"title": "多进程节流", "finalize": False})["stream_id"]
            log_file = mp_dir / "patch_times.log"
            worker_code = (
                "import os, sys, time; from pathlib import Path; os.environ['LARKX_NO_DOTENV']='1'\n"
                "from larkx.openapi.config import UserOpenApiEnvConfig\n"
                "from tests._openapi_helpers import FakeResponse, make_openapi_service\n"
                "def req(m, u, **kw):\n"
                "    if m=='PATCH': open(sys.argv[3], 'a').write(f'{time.monotonic():.6f}\\n')\n"
                "    return FakeResponse(200, {'code': 0, 'msg': 'ok', 'data': {}})\n"
                "svc = make_openapi_service(Path(sys.argv[1]), req, env=UserOpenApiEnvConfig(enabled=True, user_access_token='u-1'), sleep_fn=time.sleep)\n"
                "print(svc.update_stream(sys.argv[2], {'content': f'p-{os.getpid()}', 'finalize': False})['version'])\n"
            )
            procs = [
                subprocess.Popen([sys.executable, "-c", worker_code, str(mp_dir), mp_sid, str(log_file)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                for _ in range(6)
            ]
            versions_mp = []
            for p in procs:
                out, err = p.communicate(timeout=20)
                self.assertEqual(p.returncode, 0, msg=f"worker stderr: {err}")
                versions_mp.append(int(out.strip()))
            self.assertEqual(sorted(versions_mp), [2, 3, 4, 5, 6, 7])
            ts_list = sorted(float(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line.strip())
            self.assertEqual(len(ts_list), 6)
            min_gap_ms = min((ts_list[i + 1] - ts_list[i]) * 1000.0 for i in range(len(ts_list) - 1))
            self.assertGreaterEqual(min_gap_ms, 215.0, msg=f"cross-process PATCH gap too small: {min_gap_ms:.2f}ms")

    def test_self_card_probe_and_offline_validate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            def req(method: str, url: str, **kw: Any) -> FakeResponse:
                if "/user_info" in url:
                    return FakeResponse(200, {"code": 0, "data": {"open_id": "ou_self"}})
                if method == "POST" and "/im/v1/messages" in url:
                    return FakeResponse(200, {"code": 0, "msg": "ok", "data": {"message_id": "om_probe_1"}})
                if method == "PATCH" and "/im/v1/messages/" in url:
                    return FakeResponse(200, {"code": 0, "msg": "ok", "data": {}})
                if method == "DELETE" and "/im/v1/messages/" in url:
                    return FakeResponse(400, {"code": 230011, "msg": "recall failed"})
                return FakeResponse(200, {"code": 0, "msg": "ok", "data": {}})

            svc = make_openapi_service(tmp, req, env=UserOpenApiEnvConfig(enabled=True, user_access_token="u-1"))

            # Probe cleanup failure => ok=False
            p_fail_clean = svc.probe({"probes": ["self_card"], "cleanup": True})
            self.assertFalse(p_fail_clean["ok"])
            self.assertEqual(p_fail_clean["results"][0]["cleanup_status"], "failed")

            # Offline validate catches invalid presets & whitespace template/card_id cleanly
            for bad_payload in (
                {"preset": {"kind": "table", "columns": [], "rows": []}},
                {"card": {"kind": "raw", "card": None}},
                {"card": {"kind": "template", "template_id": "   "}},
                {"card": {"kind": "card_id", "card_id": "   "}},
                {"card": {"kind": "markdown", "markdown": "   "}},
                {"card": {"kind": "unknown_kind"}},
            ):
                r_bad = svc.validate(bad_payload)
                self.assertFalse(r_bad["valid"], msg=f"should reject {bad_payload}")
                self.assertEqual(r_bad["diagnostics"][0]["code"], "USER_OPEN_API_INVALID_CARD")

            self.assertTrue(svc.validate({"card": {"kind": "template", "template_id": "AAq123"}})["valid"])
            self.assertTrue(svc.validate({"card": {"kind": "card_id", "card_id": "ck_123"}})["valid"])

    def test_client_cmd_5922_codec_halving_crypto_and_decoder_helpers(self) -> None:
        req_bytes = encode_pull_chat_open_id_request(["7400000001", "7400000002"])
        self.assertTrue(len(req_bytes) > 0)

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

        client = LarkClient.__new__(LarkClient)
        client.log = logger
        client._open_chat_ids = OrderedDict()
        client._open_chat_untranslatable = OrderedDict()
        client._crypto_chats = {}
        client._cache_lock = threading.Lock()
        client.get_chat_info = lambda cid: {"isCrypto": cid == "999"}  # type: ignore[method-assign]

        def fake_gateway_post(pkt: P.Packet) -> bytes:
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
        self.assertIsNone(client.get_open_chat_id("7400000002"))
        self.assertTrue(client.is_crypto_chat("999"))
        self.assertFalse(client.is_crypto_chat("888"))

        # Decoder helpers
        self.assertEqual(
            decoders.extract_text_hint_for_open_id({"msg_type": 4, "content": "@chovey 你好，帮我看下日志"}),
            "你好，帮我看下日志",
        )
        card_json = json.dumps({"schema": "2.0", "body": {"elements": [{"tag": "markdown", "content": "**结果**：OK"}]}})
        self.assertEqual(decoders.extract_card_echo_text({"jsonCard": card_json}), "结果：OK")
        self.assertEqual(decoders.extract_card_echo_text({"openCardContent": card_json.encode("utf-8")}), "结果：OK")
        self.assertEqual(decoders.extract_card_echo_text({"cardHeader": {"title": "标题"}, "cardDesc": "描述"}), "标题 描述")
        self.assertEqual(decoders.extract_text_hint_for_open_id({"msg_type": 5, "content": "[图片] imageKey=img_v3_abc"}), "")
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

        with self.assertRaises(ValueError):
            decode_pull_chat_open_id_response(b"\x0a\x06\x08\x7b\x12\x63ab")

    def test_uncertain_5xx_url_lint_refresh_disabled_and_read_error_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svc = make_openapi_service(
                Path(tmp) / "err",
                lambda m, u, **kw: FakeResponse(200, {"code": 0, "data": {}}),
                env=UserOpenApiEnvConfig(enabled=True, user_access_token="u-1"),
            )
            self.assertTrue(is_uncertain_card_delivery_error(svc._map_error(UserOpenApiError(action="send", code=99991400, msg="unavailable", http_status=503), ())))
            self.assertTrue(is_uncertain_card_delivery_error(svc._map_error(UserOpenApiError(action="send", code=123, msg="timeout", http_status=408), ())))
            self.assertTrue(is_uncertain_card_delivery_error(svc._map_error(TimeoutError("read timed out"), ())))

            node = {"body": {"elements": [{"tag": "markdown", "content": "![](https://bad.com/a.png) and ![alt](img_v3_expired_123)"}]}}
            cleaned, changed = _strip_images_from_card_node(node)
            self.assertTrue(changed)
            self.assertNotIn("img_v3_expired_123", cleaned["body"]["elements"][0]["content"])

            with self.assertRaises(UserOpenApiServiceError) as ctx_url:
                svc.send({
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

            s_off = make_openapi_service(
                Path(tmp) / "off_ref",
                lambda m, u, **kw: FakeResponse(200, {"code": 0, "data": {}}),
                env=UserOpenApiEnvConfig(enabled=False, app_id="cli_1", app_secret="sec_1", refresh_token="r-1"),
            )
            with self.assertRaises(UserOpenApiServiceError) as ctx_off:
                s_off.refresh_token()
            self.assertEqual(ctx_off.exception.code, "USER_OPEN_API_DISABLED")

            s_iso = make_openapi_service(
                Path(tmp) / "iso",
                lambda m, u, **kw: FakeResponse(400, {"code": 99991668, "msg": "bad refresh"}),
                env=UserOpenApiEnvConfig(enabled=True, app_id="cli_1", app_secret="sec_1", refresh_token="r-bad"),
            )
            s_iso._last_error = "existing write error"
            with self.assertRaises(UserOpenApiServiceError):
                s_iso._with_valid_uat(s_iso.resolved_config(), lambda u, sec: {}, record_last_error=False)
            self.assertEqual(s_iso._last_error, "existing write error")

    def test_r2_r3_blind_review_all_fixes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env1 = UserOpenApiEnvConfig(enabled=True, user_access_token="u-1")
            card_min = {"card": {"kind": "raw", "card": {"schema": "2.0", "body": {"elements": [{"tag": "markdown", "content": "ok"}]}}}}

            # 1. [P1-A] Public start_stream concurrent finalize between chunks MUST NOT recall final card
            p1a_dir, ops_a, did_fin = Path(tmp) / "p1a", [], [False]

            def req_a(method: str, url: str, **kw: Any) -> FakeResponse:
                ops_a.append(method)
                if "/user_info" in url:
                    return FakeResponse(200, {"code": 0, "data": {"open_id": "ou_self"}})
                return FakeResponse(200, {"code": 0, "msg": "ok", "data": {"message_id": "om_p1a"} if method == "POST" else {}})

            svc_a2 = make_openapi_service(p1a_dir, req_a, env=env1)

            def hook_sleep(sec: float) -> None:
                if sec >= 0.9 and not did_fin[0]:
                    did_fin[0] = True
                    sid_live = next(iter(json.loads((p1a_dir / "user_openapi_streams.json").read_text(encoding="utf-8"))["active"]))
                    self.assertTrue(svc_a2.update_stream(sid_live, {"content": "CONCURRENT_FINAL", "finalize": True})["finalized"])

            svc_a1 = make_openapi_service(p1a_dir, req_a, env=env1, sleep_fn=hook_sleep)
            with self.assertRaises(UserOpenApiServiceError) as ctx_a:
                svc_a1.start_stream({"title": "并发终卡", "chunks": ["one", "two"], "chunk_delay_ms": 1000})
            self.assertEqual(ctx_a.exception.code, "USER_OPEN_API_STREAM_FINALIZED")
            self.assertNotIn("DELETE", ops_a)
            self.assertEqual(
                (ctx_a.exception.details or {}).get("cleanup"),
                {"attempted": False, "ok": False, "skipped_reason": "stream_already_advanced_or_finalized"},
            )

            # 2. [P1-B] Uncertain finalize blocks non-finalize 409, allows idempotent finalize retry
            b_mode, b_patches = ["timeout"], []

            def req_b(method: str, url: str, **kw: Any) -> FakeResponse:
                if "/user_info" in url:
                    return FakeResponse(200, {"code": 0, "data": {"open_id": "ou_self"}})
                if method == "PATCH":
                    b_patches.append(json.loads(kw["json"]["content"])["body"]["elements"][0]["content"])
                    if b_mode[0] == "timeout":
                        raise TimeoutError("lost after apply")
                return FakeResponse(200, {"code": 0, "msg": "ok", "data": {"message_id": "om_p1b"} if method == "POST" else {}})

            svc_b = make_openapi_service(Path(tmp) / "p1b", req_b, env=env1)
            sid_b = svc_b.start_stream({"title": "不确定终结", "finalize": False})["stream_id"]
            with self.assertRaises(UserOpenApiServiceError) as ctx_b1:
                svc_b.update_stream(sid_b, {"content": "FINAL_APPLIED", "finalize": True})
            self.assertTrue(ctx_b1.exception.uncertain)
            with self.assertRaises(UserOpenApiServiceError) as ctx_b2:
                svc_b.update_stream(sid_b, {"content": "OLD_RUNNING", "finalize": False})
            self.assertEqual(ctx_b2.exception.status_code, 409)
            self.assertEqual(b_patches, ["FINAL_APPLIED"])  # OLD_RUNNING never hit transport
            b_mode[0] = "ok"
            self.assertTrue(svc_b.update_stream(sid_b, {"content": "FINAL_CONVERGED", "finalize": True})["finalized"])
            self.assertEqual(b_patches, ["FINAL_APPLIED", "FINAL_CONVERGED"])

            # 3. [P1-C] Invalid-image retry & UAT refresh retry both throttle >= 220ms between real PATCHes
            now_c, sleeps_c, img_calls = [10_000_000], [], [0]

            def req_img(method: str, url: str, **kw: Any) -> FakeResponse:
                img_calls[0] += 1
                if img_calls[0] == 1:
                    return FakeResponse(400, {"code": 230099, "msg": "invalid card image key 200570"})
                return FakeResponse(200, {"code": 0, "msg": "ok", "data": {}})

            svc_img = make_openapi_service(Path(tmp) / "p1c_img", req_img, env=env1, now_box=now_c, sleep_fn=sleeps_c.append)
            svc_img.patch("om_img", {"card": {"kind": "raw", "card": {"schema": "2.0", "body": {"elements": [{"tag": "img", "img_key": "img_bad"}, {"tag": "markdown", "content": "hi"}]}}}})
            self.assertEqual(img_calls[0], 2)
            self.assertTrue(any(s >= 0.219 for s in sleeps_c), msg=f"got {sleeps_c}")

            sleeps_r, ref_patches = [], [0]

            def req_ref(method: str, url: str, **kw: Any) -> FakeResponse:
                if "/oauth/token" in url:
                    return FakeResponse(200, {"code": 0, "access_token": "u-new", "refresh_token": "r-new", "expires_in": 7200})
                ref_patches[0] += 1
                return FakeResponse(400, {"code": 99991663, "msg": "token expired"}) if ref_patches[0] == 1 else FakeResponse(200, {"code": 0, "msg": "ok", "data": {}})

            svc_ref = make_openapi_service(
                Path(tmp) / "p1c_ref", req_ref,
                env=UserOpenApiEnvConfig(enabled=True, user_access_token="u-old", refresh_token="r-1", app_id="cli_1", app_secret="sec_1"),
                now_box=now_c, sleep_fn=sleeps_r.append,
            )
            svc_ref.patch("om_ref", card_min)
            self.assertEqual(ref_patches[0], 2)
            self.assertTrue(any(s >= 0.219 for s in sleeps_r), msg=f"got {sleeps_r}")

            # 4. [P2-A] Clock rollback 3600s MUST bound sleep <= 0.22s & prune future dirty keys
            clock_box, skew_sleeps, skew_dir = [10_000_000], [], Path(tmp) / "p2a_skew"
            svc_skew = make_openapi_service(
                skew_dir, lambda m, u, **kw: FakeResponse(200, {"code": 0, "msg": "ok", "data": {}}),
                env=env1, now_box=clock_box, sleep_fn=skew_sleeps.append,
            )
            svc_skew.patch("om_skew", card_min)
            (skew_dir / "user_openapi_patch_throttle.json").write_text(
                json.dumps({"om_skew": 10000.0, "om_dirty_future": 99999.0}), encoding="utf-8"
            )
            clock_box[0] = 6_400_000  # -3600s clock rollback
            svc_skew.patch("om_skew", card_min)
            self.assertEqual(len(skew_sleeps), 1)
            self.assertLessEqual(skew_sleeps[0], 0.221)
            self.assertGreater(skew_sleeps[0], 0.0)
            stamps_after = json.loads((skew_dir / "user_openapi_patch_throttle.json").read_text(encoding="utf-8"))
            self.assertNotIn("om_dirty_future", stamps_after)

            # 5. [P2-C] 30-combination HTTP status x body matrix (10 statuses x 3 bodies)
            bodies: list[Any] = [
                {"code": 0, "msg": "ok", "data": {"message_id": "om_mat"}},
                {},
                "<html>gateway error</html>",
            ]
            for st in (200, 201, 202, 299, 400, 403, 408, 429, 500, 502):
                for idx_b, body in enumerate(bodies):
                    def _mk_req(status: int = st, payload: Any = body) -> Any:
                        def _fn(m: str, u: str, **kw: Any) -> FakeResponse:
                            return FakeResponse(status, payload, headers={"x-tt-logid": f"lg_{status}_{idx_b}", "content-type": "text/html" if isinstance(payload, str) else "application/json"})
                        return _fn
                    tr = UserOpenApiTransport(request_fn=_mk_req())
                    if st == 200 and idx_b == 0:
                        res = tr.send_message("https://open.feishu.cn", "u-1", receive_id_type="open_id", receive_id="ou_1", msg_type="interactive", content="{}")
                        self.assertEqual(res.data["message_id"], "om_mat")
                        continue
                    with self.assertRaises(UserOpenApiError, msg=f"st={st} body_idx={idx_b}") as ctx_m:
                        tr.send_message("https://open.feishu.cn", "u-1", receive_id_type="open_id", receive_id="ou_1", msg_type="interactive", content="{}")
                    err_m = ctx_m.exception
                    mapped_m = svc_skew._map_error(err_m, (), record_last_error=False)
                    if st in (400, 403, 429):
                        self.assertFalse(is_uncertain_card_delivery_error(err_m), msg=f"4xx must be deterministic: st={st} body={idx_b}")
                        self.assertFalse(mapped_m.uncertain, msg=f"mapped 4xx must be deterministic: st={st} body={idx_b}")
                        self.assertEqual(mapped_m.status_code, st)
                    else:
                        self.assertTrue(is_uncertain_card_delivery_error(err_m), msg=f"must be uncertain: st={st} body={idx_b}")
                        self.assertTrue(mapped_m.uncertain, msg=f"mapped must be uncertain: st={st} body={idx_b}")

            # 5b. [R3 P2-1] 24-combo explicit 4xx x uncertain-looking business codes + finalize rollback on HTTP 400 code=503
            for st in (400, 403, 429):
                for bcode in (0, -1, 2200, 230049, 500, 502, 503, 504):
                    tr4 = UserOpenApiTransport(request_fn=lambda m, u, _s=st, _c=bcode, **kw: FakeResponse(_s, {"code": _c, "msg": "biz"}))
                    with self.assertRaises(UserOpenApiError) as ctx_4:
                        tr4.send_message("https://open.feishu.cn", "u-1", receive_id_type="open_id", receive_id="ou_1", msg_type="interactive", content="{}")
                    mapped_4 = svc_skew._map_error(ctx_4.exception, (), record_last_error=False)
                    self.assertFalse(is_uncertain_card_delivery_error(ctx_4.exception), msg=f"st={st} code={bcode}")
                    self.assertFalse(mapped_4.uncertain, msg=f"st={st} code={bcode}")
                    self.assertFalse(is_uncertain_card_delivery_error(mapped_4), msg=f"st={st} code={bcode}")
                    self.assertEqual(mapped_4.status_code, st)

            rb_mode = ["400_503"]
            def req_rb(method: str, url: str, **kw: Any) -> FakeResponse:
                if "/user_info" in url:
                    return FakeResponse(200, {"code": 0, "data": {"open_id": "ou_self"}})
                if method == "POST":
                    return FakeResponse(200, {"code": 0, "msg": "ok", "data": {"message_id": "om_rb"}})
                if method == "PATCH" and rb_mode[0] == "400_503":
                    return FakeResponse(400, {"code": 503, "msg": "client err with 503 code"})
                return FakeResponse(200, {"code": 0, "msg": "ok", "data": {}})

            rb_dir = Path(tmp) / "r3_rb"
            svc_rb = make_openapi_service(rb_dir, req_rb, env=UserOpenApiEnvConfig(enabled=True, user_access_token="u-1"))
            sid_rb = svc_rb.start_stream({"title": "4xx回滚", "finalize": False})["stream_id"]
            with self.assertRaises(UserOpenApiServiceError) as ctx_rb:
                svc_rb.update_stream(sid_rb, {"content": "FIN", "finalize": True})
            self.assertFalse(ctx_rb.exception.uncertain)
            reg_rb = json.loads((rb_dir / "user_openapi_streams.json").read_text(encoding="utf-8"))["active"][sid_rb]
            self.assertFalse(reg_rb.get("finalizing"))
            self.assertFalse(reg_rb.get("finalizing_uncertain", False))
            rb_mode[0] = "ok"
            self.assertEqual(svc_rb.update_stream(sid_rb, {"content": "NEXT_OK", "finalize": False})["version"], 2)

            # 6. [Nit] Recall failure preserves structured log_id / http_status / uncertain in cleanup
            def req_nit(method: str, url: str, **kw: Any) -> FakeResponse:
                if "/user_info" in url:
                    return FakeResponse(200, {"code": 0, "data": {"open_id": "ou_self"}})
                if method == "POST":
                    return FakeResponse(200, {"code": 0, "msg": "ok", "data": {"message_id": "om_nit"}})
                if method == "PATCH":
                    return FakeResponse(400, {"code": 230001, "msg": "bad patch"})
                if method == "DELETE":
                    return FakeResponse(400, {"code": 230011, "msg": "cannot recall"}, headers={"x-tt-logid": "lg_recall_230011"})
                return FakeResponse(200, {"code": 0, "msg": "ok", "data": {}})

            svc_nit = make_openapi_service(Path(tmp) / "nit", req_nit, env=UserOpenApiEnvConfig(enabled=True, user_access_token="u-1"))
            with self.assertRaises(UserOpenApiServiceError) as ctx_nit:
                svc_nit.start_stream({"title": "撤卡日志", "chunks": ["fail"]})
            cl = (ctx_nit.exception.details or {}).get("cleanup") or {}
            self.assertEqual(cl.get("code"), 230011)
            self.assertEqual(cl.get("log_id"), "lg_recall_230011")
            self.assertEqual(cl.get("http_status"), 400)
            self.assertIs(cl.get("uncertain"), False)


if __name__ == "__main__":
    unittest.main()
