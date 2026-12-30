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
from larkx.web.app import create_app
from larkx.web.manager import Manager
from tests._openapi_helpers import FakeResponse, make_openapi_service


class TestWebOpenApiRoutes(unittest.TestCase):
    def test_web_openapi_4_management_routes_security_fail_closed_and_decoupling(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            with mock.patch.object(config, "DATA_DIR", home), mock.patch.object(
                config, "CREDENTIALS_PATH", home / "credentials.json"
            ), mock.patch.object(config, "DB_DEFAULT_PATH", home / "messages.db"):
                accounts.write_meta("default", {"name": "测试号", "region": "feishu"})
                mgr = Manager()

                def req(method: str, url: str, **kw: Any) -> FakeResponse:
                    if "/authen/v1/user_info" in url:
                        return FakeResponse(200, {"code": 0, "data": {"open_id": "ou_self"}})
                    if method == "POST" and "/im/v1/messages" in url:
                        return FakeResponse(200, {"code": 0, "msg": "ok", "data": {"message_id": "om_web_1"}})
                    return FakeResponse(200, {"code": 0, "msg": "ok", "data": {}})

                svc = make_openapi_service(
                    home,
                    req,
                    env=UserOpenApiEnvConfig(app_id="cli_1", app_secret="sec_1", user_access_token="u-secret-xyz"),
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

                    # 2. Probe while disabled -> 400 USER_OPEN_API_DISABLED
                    r_dis = client.post("/api/accounts/default/user-open-api/probe", json={"probes": ["self_card"]})
                    self.assertEqual(r_dis.status_code, 400)
                    self.assertEqual(r_dis.headers.get("cache-control"), "no-store")
                    self.assertEqual(r_dis.json()["error"]["code"], "USER_OPEN_API_DISABLED")

                    # 3. PUT /config rejects tokenFile / token_file and unknown/removed keys
                    for key in ("tokenFile", "token_file"):
                        r_tf = client.put("/api/accounts/default/user-open-api/config", json={key: "/etc/passwd"})
                        self.assertEqual(r_tf.status_code, 400)
                        self.assertEqual(r_tf.json()["error"]["code"], "USER_OPEN_API_TOKEN_FILE_ENV_ONLY")

                    for bad_key in ("callback_listener_enabled", "oauth_redirect_uri", "unknown_field"):
                        r_unk = client.put("/api/accounts/default/user-open-api/config", json={bad_key: "x"})
                        self.assertEqual(r_unk.status_code, 400)
                        self.assertEqual(r_unk.json()["error"]["code"], "USER_OPEN_API_INVALID_INPUT")

                    # 4. Offline POST /validate works when disabled & handles invalid cards cleanly (never 500)
                    r_val_ok = client.post(
                        "/api/accounts/default/user-open-api/validate",
                        json={"markdown": "## 结论\n**正常：**通过", "mode": "stand-in"},
                    )
                    self.assertEqual(r_val_ok.status_code, 200)
                    self.assertEqual(r_val_ok.headers.get("cache-control"), "no-store")
                    self.assertTrue(r_val_ok.json()["valid"])

                    r_val_bad = client.post(
                        "/api/accounts/default/user-open-api/validate",
                        json={"markdown": "hi", "unknown_flag": True},
                    )
                    self.assertEqual(r_val_bad.status_code, 200)
                    self.assertFalse(r_val_bad.json()["valid"])
                    self.assertEqual(r_val_bad.json()["diagnostics"][0]["code"], "USER_OPEN_API_INVALID_INPUT")

                    # 5. Enabling OpenAPI does NOT auto-enable stand_in_card in Settings
                    r_en = client.put("/api/accounts/default/user-open-api/config", json={"enabled": True})
                    self.assertEqual(r_en.status_code, 200)
                    self.assertTrue(r_en.json()["ready"])

                    r_settings = client.get("/api/accounts/default/settings")
                    self.assertEqual(r_settings.status_code, 200)
                    self.assertFalse(r_settings.json()["stand_in_card"])
                    self.assertFalse(r_settings.json()["stand_in_card_live_progress"])

                    # 6. POST /probe supports self_card and rejects removed probes / typos via extra='forbid'
                    r_prb = client.post("/api/accounts/default/user-open-api/probe", json={"probes": ["self_card"], "cleanup": True})
                    self.assertEqual(r_prb.status_code, 200)
                    self.assertEqual(r_prb.headers.get("cache-control"), "no-store")
                    self.assertTrue(r_prb.json()["ok"])

                    for bad_probe in ({"probe": "self_card"}, {"probes": ["group_without_bot"]}, {"probes": ["cardkit_stream"]}):
                        r_bp = client.post("/api/accounts/default/user-open-api/probe", json=bad_probe)
                        self.assertEqual(r_bp.status_code, 400)
                        self.assertEqual(r_bp.json()["error"]["code"], "USER_OPEN_API_INVALID_INPUT")

                    # 7. Removed 13 REST endpoints are no longer exposed (404/405)
                    for method, path in (
                        ("POST", "/api/accounts/default/user-open-api/messages"),
                        ("POST", "/api/accounts/default/user-open-api/messages/om_1/reply"),
                        ("PATCH", "/api/accounts/default/user-open-api/messages/om_1"),
                        ("DELETE", "/api/accounts/default/user-open-api/messages/om_1"),
                        ("POST", "/api/accounts/default/user-open-api/streams"),
                        ("PATCH", "/api/accounts/default/user-open-api/streams/uos_1"),
                        ("POST", "/api/accounts/default/user-open-api/images"),
                        ("POST", "/api/accounts/default/user-open-api/files"),
                        ("GET", "/api/accounts/default/user-open-api/callbacks"),
                        ("POST", "/api/accounts/default/user-open-api/callbacks/reply"),
                        ("POST", "/api/accounts/default/user-open-api/oauth/authorize-url"),
                        ("POST", "/api/accounts/default/user-open-api/oauth/exchange"),
                        ("POST", "/api/accounts/default/user-open-api/token/refresh"),
                    ):
                        resp = client.request(method, path)
                        self.assertIn(resp.status_code, (404, 405), msg=f"expected removed route {method} {path}")

                    # 8. Legacy user_openapi.json on disk with removed keys still loads & patches cleanly
                    (home / "user_openapi.json").write_text(
                        json.dumps({"enabled": True, "callback_ws_enabled": True, "oauth_redirect_uri": "https://old.example.com/cb"}),
                        encoding="utf-8",
                    )
                    r_leg = client.get("/api/accounts/default/user-open-api/status")
                    self.assertEqual(r_leg.status_code, 200)
                    self.assertTrue(r_leg.json()["ready"])
                    r_leg_put = client.put("/api/accounts/default/user-open-api/config", json={"domain": "feishu"})
                    self.assertEqual(r_leg_put.status_code, 200)
                    self.assertTrue(r_leg_put.json()["ready"])

                    # 9. Hot-disable rejects subsequent probe & Manager.openapi_service returns shared singleton
                    r_off = client.put("/api/accounts/default/user-open-api/config", json={"enabled": False})
                    self.assertEqual(r_off.status_code, 200)
                    r_after = client.post("/api/accounts/default/user-open-api/probe", json={"probes": ["self_card"]})
                    self.assertEqual(r_after.status_code, 400)
                    self.assertEqual(r_after.json()["error"]["code"], "USER_OPEN_API_DISABLED")
                    self.assertIs(mgr.openapi_service("default"), svc)


if __name__ == "__main__":
    unittest.main()
