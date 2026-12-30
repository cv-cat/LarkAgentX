from __future__ import annotations

import json
import os
import unittest

os.environ["LARKX_NO_DOTENV"] = "1"

from pydantic import TypeAdapter, ValidationError

from larkx.openapi.builders import (
    USER_OPEN_API_CARD_MAX_BYTES,
    CardValidationError,
    build_send_as_user_card_preset,
    serialize_and_validate_card,
)
from larkx.openapi.schemas import (
    CARD_HTTP_URL_ERROR_MESSAGE,
    SendAsUserCardPreset,
    is_valid_card_http_url,
)
from larkx.openapi.transport import UserOpenApiError, UserOpenApiTransport
from tests._openapi_helpers import FakeResponse

_PRESET_ADAPTER = TypeAdapter(SendAsUserCardPreset)


class TestOpenApiBuildersAndSchemas(unittest.TestCase):
    def test_url_validation_rejects_markdown_and_pseudo_protocols(self) -> None:
        self.assertTrue(is_valid_card_http_url("https://open.feishu.cn/docs"))
        self.assertTrue(is_valid_card_http_url("http://example.com:8080/a_b~c"))
        for bad in (
            "[飞书](https://open.feishu.cn)",
            "javascript:alert(1)",
            "data:text/html,hi",
            "https://open.feishu.cn with space",
            " https://open.feishu.cn",
            "",
        ):
            self.assertFalse(is_valid_card_http_url(bad), f"expected invalid: {bad}")

        with self.assertRaises(ValidationError) as ctx:
            _PRESET_ADAPTER.validate_python({
                "kind": "progress",
                "status": "done",
                "title": "测试",
                "buttons": [{"label": "Docs", "url": "[docs](https://open.feishu.cn)"}],
            })
        self.assertIn(CARD_HTTP_URL_ERROR_MESSAGE, str(ctx.exception))

    def test_progress_preset_and_removed_presets_rejected(self) -> None:
        prog = build_send_as_user_card_preset({
            "kind": "progress",
            "status": "done",
            "title": "发布完成",
            "subtitle": "v2",
            "summary": "全部通过",
            "steps": [{"label": "构建", "status": "done", "detail": "12s"}],
            "details": [{"title": "日志", "markdown": "ok"}],
            "buttons": [{"label": "查看", "url": "https://open.feishu.cn"}],
            "footer": "底部说明",
        })
        self.assertEqual(prog["schema"], "2.0")
        self.assertEqual(prog["header"]["template"], "green")
        tags = [e["tag"] for e in prog["body"]["elements"]]
        self.assertIn("collapsible_panel", tags)
        self.assertIn("column_set", tags)
        self.assertIn("hr", tags)

        for removed_kind in ("report", "chart", "table", "collapsible", "action", "form"):
            with self.assertRaises(CardValidationError) as ctx:
                build_send_as_user_card_preset({"kind": removed_kind})
            self.assertEqual(ctx.exception.code, "USER_OPEN_API_INVALID_CARD")

    def test_serialize_30kb_budget_and_update_multi(self) -> None:
        raw_json, nbytes = serialize_and_validate_card({"schema": "2.0", "body": {"elements": []}})
        self.assertTrue(json.loads(raw_json)["config"]["update_multi"])
        self.assertLess(nbytes, USER_OPEN_API_CARD_MAX_BYTES)

        huge = {"schema": "2.0", "body": {"elements": [{"tag": "markdown", "content": "x" * 35_000}]}}
        with self.assertRaises(CardValidationError) as ctx:
            serialize_and_validate_card(huge)
        self.assertEqual(ctx.exception.code, "USER_OPEN_API_CARD_TOO_LARGE")

    def test_r1_transport_disables_redirects_and_excludes_bool_expires_in(self) -> None:
        seen_kwargs: list[dict] = []

        def req_302(method: str, url: str, **kw):
            seen_kwargs.append(kw)
            return FakeResponse(302, {})

        t_302 = UserOpenApiTransport(request_fn=req_302)
        with self.assertRaises(UserOpenApiError) as ctx:
            t_302.get_user_info("https://open.feishu.cn", "u-1")
        self.assertEqual(ctx.exception.error_code, "USER_OPEN_API_REDIRECT_REJECTED")
        self.assertFalse(seen_kwargs[0].get("allow_redirects", True))

        t_bool = UserOpenApiTransport(
            request_fn=lambda m, u, **kw: FakeResponse(200, {"code": 0, "access_token": "u-1", "expires_in": True})
        )
        rf = t_bool.refresh_user_access_token("https://open.feishu.cn", app_id="a", app_secret="s", refresh_token="r")
        self.assertIsNone(rf["expires_in"])

        # P2-1: Strictly accept HTTP 200 only; reject 201/202/299 as uncertain invalid response
        from larkx.openapi.stand_in_card import is_uncertain_card_delivery_error

        for non_200 in (201, 202, 299):
            t_2xx = UserOpenApiTransport(
                request_fn=lambda m, u, _s=non_200, **kw: FakeResponse(_s, {"code": 0, "msg": "ok", "data": {"message_id": "om_1"}})
            )
            with self.assertRaises(UserOpenApiError) as ctx_2xx:
                t_2xx.send_message(
                    "https://open.feishu.cn", "u-1",
                    receive_id_type="open_id", receive_id="ou_1", msg_type="text", content='{"text":"hi"}',
                )
            self.assertEqual(ctx_2xx.exception.error_code, "USER_OPEN_API_INVALID_RESPONSE")
            self.assertEqual(ctx_2xx.exception.http_status, non_200)
            self.assertTrue(is_uncertain_card_delivery_error(ctx_2xx.exception))


if __name__ == "__main__":
    unittest.main()
