from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

os.environ["LARKX_NO_DOTENV"] = "1"

from fastapi.testclient import TestClient

from larkx import accounts, config
from larkx.openapi.config import UserOpenApiEnvConfig
from larkx.openapi.service import UserOpenApiService
from larkx.openapi.transport import UserOpenApiTransport
from larkx.web.app import create_app
from larkx.web.manager import Manager


class _FakeResponse:
    def __init__(self, status_code: int, body: Any):
        self.status_code = status_code
        self.reason = "OK" if status_code == 200 else "ERR"
        self.headers = {"content-type": "application/json", "x-tt-logid": "log_web_1"}
        self.text = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)


class _FakeWS:
    def __init__(self, **kw: Any):
        self.closed = False
        self._connected = False

    def start(self) -> None:
        self._connected = True

    def connected(self) -> bool:
        return self._connected and not self.closed

    def close(self) -> None:
        self.closed = True
        self._connected = False


class TestWebOpenApiRoutes(unittest.TestCase):
    def test_web_openapi_routes_fail_closed_token_file_reject_validate_and_settings_decoupling(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            with mock.patch.object(config, "DATA_DIR", home), mock.patch.object(
                config, "CREDENTIALS_PATH", home / "credentials.json"
            ), mock.patch.object(config, "DB_DEFAULT_PATH", home / "messages.db"):
                accounts.write_meta("default", {"name": "测试号", "region": "feishu"})
                mgr = Manager()
                ws_list: list[_FakeWS] = []

                def req(method: str, url: str, **kw: Any) -> _FakeResponse:
                    if "/authen/v1/user_info" in url:
                        return _FakeResponse(200, {"code": 0, "data": {"open_id": "ou_self"}})
                    if "/authen/v2/oauth/token" in url:
                        return _FakeResponse(200, {"code": 0, "access_token": "u-new-tok", "refresh_token": "r-new", "expires_in": 7200})
                    if "/im/v1/images" in url:
                        return _FakeResponse(200, {"code": 0, "msg": "ok", "data": {"image_key": "img_web_1"}})
                    if "/im/v1/files" in url:
                        return _FakeResponse(200, {"code": 0, "msg": "ok", "data": {"file_key": "file_web_1"}})
                    if "/cardkit/v1/cards" in url and method == "POST":
                        return _FakeResponse(200, {"code": 0, "msg": "ok", "data": {"card_id": "ck_web_1"}})
                    if method == "POST" and "/reply" in url:
                        return _FakeResponse(200, {"code": 0, "msg": "ok", "data": {"message_id": "om_reply_web_1"}})
                    if method == "POST" and "/im/v1/messages" in url:
                        return _FakeResponse(200, {"code": 0, "msg": "ok", "data": {"message_id": "om_web_1"}})
                    return _FakeResponse(200, {"code": 0, "msg": "ok", "data": {}})

                svc = UserOpenApiService(
                    account_id="default",
                    data_dir=home,
                    env_config=UserOpenApiEnvConfig(app_id="cli_1", app_secret="sec_1", user_access_token="u-secret-xyz"),
                    transport=UserOpenApiTransport(request_fn=req),
                    ws_client_factory=lambda **kw: (ws_list.append(_FakeWS(**kw)), ws_list[-1])[1],
                    sleep_fn=lambda _s: None,
                )
                svc.start()
                mgr.openapi_services["default"] = svc

                app = create_app(token="", autostart=False, manager=mgr)
                with TestClient(app, base_url="http://127.0.0.1") as client:
                    # 1. Default fail-closed status + Cache-Control: no-store + zero plaintext secret
                    r = client.get("/api/accounts/default/user-open-api/status")
                    self.assertEqual(r.status_code, 200)
                    self.assertEqual(r.headers.get("cache-control"), "no-store")
                    body = r.json()
                    self.assertFalse(body["enabled"])
                    self.assertFalse(body["ready"])
                    self.assertNotIn("u-secret-xyz", r.text)
                    self.assertNotIn("sec_1", r.text)

                    # 2. Write while disabled -> 400 USER_OPEN_API_DISABLED
                    r_dis = client.post(
                        "/api/accounts/default/user-open-api/messages",
                        json={"receive_id_type": "self", "card": {"kind": "markdown", "markdown": "hi"}},
                    )
                    self.assertEqual(r_dis.status_code, 400)
                    self.assertEqual(r_dis.json()["error"]["code"], "USER_OPEN_API_DISABLED")

                    # 3. PUT /config with tokenFile or token_file -> 400 USER_OPEN_API_TOKEN_FILE_ENV_ONLY
                    for key in ("tokenFile", "token_file"):
                        r_tf = client.put("/api/accounts/default/user-open-api/config", json={key: "/etc/passwd"})
                        self.assertEqual(r_tf.status_code, 400)
                        self.assertEqual(r_tf.json()["error"]["code"], "USER_OPEN_API_TOKEN_FILE_ENV_ONLY")

                    # 4. Offline POST /validate works when disabled & returns 200 {valid: false} on CardValidationError (never 500)
                    r_val_ok = client.post(
                        "/api/accounts/default/user-open-api/validate",
                        json={"markdown": "## 结论\n**正常：**通过", "mode": "stand-in"},
                    )
                    self.assertEqual(r_val_ok.status_code, 200)
                    self.assertTrue(r_val_ok.json()["valid"])

                    r_val_bad = client.post(
                        "/api/accounts/default/user-open-api/validate",
                        json={
                            "preset": {
                                "kind": "table",
                                "columns": [{"name": "a", "display_name": "A"}],
                                "rows": [{"a": "1", "undeclared": "x"}],
                            }
                        },
                    )
                    self.assertEqual(r_val_bad.status_code, 200)
                    self.assertFalse(r_val_bad.json()["valid"])
                    self.assertEqual(r_val_bad.json()["diagnostics"][0]["code"], "USER_OPEN_API_INVALID_TABLE")

                    # 5. Enabling OpenAPI + callback listener connects WS, does NOT auto-enable stand_in_card in Settings!
                    r_en = client.put(
                        "/api/accounts/default/user-open-api/config",
                        json={"enabled": True, "callback_listener_enabled": True},
                    )
                    self.assertEqual(r_en.status_code, 200)
                    self.assertTrue(r_en.json()["ready"])
                    self.assertEqual(len(ws_list), 1)
                    self.assertTrue(ws_list[0].connected())

                    r_settings = client.get("/api/accounts/default/settings")
                    self.assertEqual(r_settings.status_code, 200)
                    self.assertFalse(r_settings.json()["stand_in_card"])
                    self.assertFalse(r_settings.json()["stand_in_card_live_progress"])

                    # 6. Full surface of enabled endpoints + Cache-Control: no-store
                    import base64
                    png_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\nfake").decode("ascii")
                    txt_b64 = base64.b64encode(b"hello file").decode("ascii")

                    r_oauth = client.post("/api/accounts/default/user-open-api/oauth/authorize-url", json={"redirect_uri": "https://example.com/cb"})
                    self.assertEqual(r_oauth.status_code, 200)
                    self.assertIn("authorize", r_oauth.json()["url"])

                    r_exch = client.post("/api/accounts/default/user-open-api/oauth/exchange", json={"code": "auth_code_1", "redirect_uri": "https://example.com/cb"})
                    self.assertEqual(r_exch.status_code, 200)
                    self.assertEqual(r_exch.headers.get("cache-control"), "no-store")

                    r_ref = client.post("/api/accounts/default/user-open-api/token/refresh")
                    self.assertEqual(r_ref.status_code, 200)

                    r_send = client.post(
                        "/api/accounts/default/user-open-api/messages",
                        json={"receive_id_type": "self", "card": {"kind": "markdown", "markdown": "hello"}},
                    )
                    self.assertEqual(r_send.status_code, 200)
                    self.assertEqual(r_send.json()["message_id"], "om_web_1")

                    r_rep = client.post(
                        "/api/accounts/default/user-open-api/messages/om_web_1/reply",
                        json={"reply_in_thread": True, "card": {"kind": "markdown", "markdown": "reply"}},
                    )
                    self.assertEqual(r_rep.status_code, 200)
                    self.assertEqual(r_rep.json()["message_id"], "om_reply_web_1")

                    r_pat = client.patch(
                        "/api/accounts/default/user-open-api/messages/om_web_1",
                        json={"card": {"kind": "markdown", "markdown": "patched"}},
                    )
                    self.assertEqual(r_pat.status_code, 200)

                    r_st = client.post(
                        "/api/accounts/default/user-open-api/streams",
                        json={"receive_id_type": "self", "mode": "patch", "chunks": ["part1"], "finalize": False},
                    )
                    self.assertEqual(r_st.status_code, 200)
                    sid = r_st.json()["stream_id"]
                    r_stu = client.patch(
                        f"/api/accounts/default/user-open-api/streams/{sid}",
                        json={"content": "part1\npart2", "finalize": True},
                    )
                    self.assertEqual(r_stu.status_code, 200)
                    r_stu_409 = client.patch(
                        f"/api/accounts/default/user-open-api/streams/{sid}",
                        json={"content": "after done"},
                    )
                    self.assertEqual(r_stu_409.status_code, 409)

                    r_img = client.post("/api/accounts/default/user-open-api/images", json={"file_name": "a.png", "data": png_b64})
                    self.assertEqual(r_img.status_code, 200)
                    self.assertEqual(r_img.json()["image_key"], "img_web_1")

                    r_fil = client.post("/api/accounts/default/user-open-api/files", json={"file_name": "a.txt", "file_type": "stream", "data": txt_b64})
                    self.assertEqual(r_fil.status_code, 200)
                    self.assertEqual(r_fil.json()["file_key"], "file_web_1")

                    r_cbs = client.get("/api/accounts/default/user-open-api/callbacks?limit=10")
                    self.assertEqual(r_cbs.status_code, 200)

                    r_prb = client.post("/api/accounts/default/user-open-api/probe", json={"probes": ["self_card"]})
                    self.assertEqual(r_prb.status_code, 200)
                    self.assertTrue(r_prb.json()["ok"])

                    # Strict extra='forbid' rejects unknown/typo fields on REST request schemas
                    r_prb_typo = client.post(
                        "/api/accounts/default/user-open-api/probe",
                        json={"probe": "cardkit_stream"},
                    )
                    self.assertEqual(r_prb_typo.status_code, 400)
                    self.assertEqual(r_prb_typo.headers.get("cache-control"), "no-store")
                    self.assertEqual(r_prb_typo.json()["error"]["code"], "USER_OPEN_API_INVALID_INPUT")

                    r_st_typo = client.post(
                        "/api/accounts/default/user-open-api/streams",
                        json={"receive_id_type": "self", "mode": "patch", "finalize": False},
                    )
                    self.assertEqual(r_st_typo.status_code, 200)
                    sid_typo = r_st_typo.json()["stream_id"]
                    r_stu_typo = client.patch(
                        f"/api/accounts/default/user-open-api/streams/{sid_typo}",
                        json={"content": "next", "finish": True},
                    )
                    self.assertEqual(r_stu_typo.status_code, 400)
                    self.assertEqual(r_stu_typo.headers.get("cache-control"), "no-store")
                    self.assertEqual(r_stu_typo.json()["error"]["code"], "USER_OPEN_API_INVALID_INPUT")

                    r_send_typo = client.post(
                        "/api/accounts/default/user-open-api/messages",
                        json={"receive_id_type": "self", "card": {"kind": "markdown", "markdown": "hi"}, "unknown_field": 1},
                    )
                    self.assertEqual(r_send_typo.status_code, 400)
                    self.assertEqual(r_send_typo.json()["error"]["code"], "USER_OPEN_API_INVALID_INPUT")

                    r_val_typo = client.post(
                        "/api/accounts/default/user-open-api/validate",
                        json={"markdown": "hi", "unknown_flag": True},
                    )
                    self.assertEqual(r_val_typo.status_code, 200)
                    self.assertFalse(r_val_typo.json()["valid"])
                    self.assertEqual(r_val_typo.json()["diagnostics"][0]["code"], "USER_OPEN_API_INVALID_INPUT")

                    # 7. Hot-disable immediately closes WS and rejects subsequent writes (including token/refresh!)
                    r_off = client.put("/api/accounts/default/user-open-api/config", json={"enabled": False})
                    self.assertEqual(r_off.status_code, 200)
                    self.assertTrue(ws_list[0].closed)
                    r_after = client.delete("/api/accounts/default/user-open-api/messages/om_web_1")
                    self.assertEqual(r_after.status_code, 400)
                    self.assertEqual(r_after.headers.get("cache-control"), "no-store")
                    self.assertEqual(r_after.json()["error"]["code"], "USER_OPEN_API_DISABLED")

                    r_ref_off = client.post("/api/accounts/default/user-open-api/token/refresh")
                    self.assertEqual(r_ref_off.status_code, 400)
                    self.assertEqual(r_ref_off.json()["error"]["code"], "USER_OPEN_API_DISABLED")

                    # P2-1: PUT /config rejects javascript: oauth_redirect_uri
                    r_bad_uri = client.put(
                        "/api/accounts/default/user-open-api/config",
                        json={"oauth_redirect_uri": "javascript:alert(1)"},
                    )
                    self.assertEqual(r_bad_uri.status_code, 400)

                    # P1-5: Manager.openapi_service returns the single shared instance
                    self.assertIs(mgr.openapi_service("default"), svc)


if __name__ == "__main__":
    unittest.main()
