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
    UserOpenApiStreamStartIn,
    is_valid_card_http_url,
)
from larkx.openapi.transport import parse_card_action_response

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
                "kind": "action",
                "markdown": "test",
                "buttons": [{"label": "Docs", "url": "[docs](https://open.feishu.cn)"}],
            })
        self.assertIn(CARD_HTTP_URL_ERROR_MESSAGE, str(ctx.exception))

    def test_all_seven_presets_and_schema2_conventions(self) -> None:
        # 1. report (customTheme -> config.style.color, audio show_time/style/audio_id)
        report = build_send_as_user_card_preset({
            "kind": "report",
            "header": {
                "title": "巡检报告",
                "custom_theme": {
                    "background": {"light_color": "#EEF4FF", "dark_color": "#1E293B"},
                    "title": {"light_color": "#111827", "dark_color": "#F8FAFC"},
                },
                "text_tags": [{"text": "T1"}, {"text": "T2"}, {"text": "T3"}, {"text": "T4"}],
            },
            "summary": "全部正常",
            "columns": [{"markdown": "左栏", "weight": 1}, {"markdown": "右栏", "weight": 2}],
            "audio": {"file_key": "file_v3_1", "audio_id": "aud_1", "show_time": True, "style": "speak"},
            "footer": "底部说明",
        })
        self.assertEqual(report["schema"], "2.0")
        self.assertIn("style", report["config"])
        self.assertNotIn("style", report["header"])
        self.assertEqual(len(report["header"]["text_tag_list"]), 3)
        audio_el = next(el for el in report["body"]["elements"] if el["tag"] == "audio")
        self.assertEqual(audio_el["audio_id"], "aud_1")
        self.assertTrue(audio_el["show_time"])
        self.assertEqual(audio_el["style"], "speak")

        # 2. chart
        chart = build_send_as_user_card_preset({
            "kind": "chart",
            "chart_spec": {"type": "bar", "data": {"values": [{"x": "A", "y": 10}]}, "xField": "x", "yField": "y"},
        })
        self.assertEqual(chart["body"]["elements"][0]["tag"], "chart")

        # 3. table (medium -> middle & undeclared row field rejection)
        table = build_send_as_user_card_preset({
            "kind": "table",
            "row_height": "medium",
            "columns": [{"name": "k", "display_name": "键"}],
            "rows": [{"k": "v"}],
        })
        self.assertEqual(table["body"]["elements"][0]["row_height"], "middle")
        with self.assertRaises(CardValidationError) as ctx:
            build_send_as_user_card_preset({
                "kind": "table",
                "columns": [{"name": "k", "display_name": "键"}],
                "rows": [{"k": "v", "extra": "boom"}],
            })
        self.assertEqual(ctx.exception.code, "USER_OPEN_API_INVALID_TABLE")

        # 4. collapsible
        coll = build_send_as_user_card_preset({
            "kind": "collapsible",
            "summary": "摘要",
            "panels": [{"title": "详情", "markdown": "内容"}],
            "overflow": [{"label": "文档", "url": "https://open.feishu.cn"}],
        })
        self.assertEqual(coll["body"]["elements"][1]["tag"], "collapsible_panel")

        # 5. action
        act = build_send_as_user_card_preset({
            "kind": "action",
            "markdown": "操作",
            "buttons": [{"label": "确认", "callback_value": {"ok": True}}],
        })
        self.assertEqual(act["body"]["elements"][1]["tag"], "column_set")

        # 6. form (rows > 1 -> multiline_text)
        form = build_send_as_user_card_preset({
            "kind": "form",
            "form_name": "approval",
            "fields": [
                {"type": "input", "name": "note", "rows": 3},
                {"type": "checker", "name": "agree", "label": "同意"},
            ],
        })
        form_el = form["body"]["elements"][0]
        self.assertEqual(form_el["elements"][0]["input_type"], "multiline_text")

        # 7. progress
        prog = build_send_as_user_card_preset({
            "kind": "progress",
            "status": "done",
            "title": "发布完成",
            "steps": [{"label": "构建", "status": "done"}],
        })
        self.assertEqual(prog["header"]["template"], "green")

    def test_element_id_regex_and_serialize_30kb_budget(self) -> None:
        ok = UserOpenApiStreamStartIn.model_validate({"element_id": "stream_md_1"})
        self.assertEqual(ok.element_id, "stream_md_1")
        for bad in ("1starts_digit", "too_long_element_id_exceeds_20", "bad-dash"):
            with self.assertRaises(ValidationError):
                UserOpenApiStreamStartIn.model_validate({"element_id": bad})

        raw_json, nbytes = serialize_and_validate_card({"schema": "2.0", "body": {"elements": []}})
        self.assertTrue(json.loads(raw_json)["config"]["update_multi"])
        self.assertLess(nbytes, USER_OPEN_API_CARD_MAX_BYTES)

        huge = {"schema": "2.0", "body": {"elements": [{"tag": "markdown", "content": "x" * 35_000}]}}
        with self.assertRaises(CardValidationError) as ctx:
            serialize_and_validate_card(huge)
        self.assertEqual(ctx.exception.code, "USER_OPEN_API_CARD_TOO_LARGE")

    def test_parse_card_action_response_code_100_toast_rules(self) -> None:
        self.assertTrue(parse_card_action_response({"code": 0})["accepted"])
        # code=100 + non-error non-empty toast => accepted!
        r100 = parse_card_action_response({"code": 100, "toast": {"code": 3, "content": "已收到交互回调"}})
        self.assertTrue(r100["accepted"])
        self.assertEqual(r100["toast"]["content"], "已收到交互回调")
        # bare code=100 without toast => rejected
        self.assertFalse(parse_card_action_response({"code": 100})["accepted"])
        self.assertFalse(parse_card_action_response({"code": 100, "toast": {"code": 3, "content": "   "}})["accepted"])
        # toast.code == 2 (error toast) => ALWAYS rejected even if code == 0
        self.assertFalse(parse_card_action_response({"code": 0, "toast": {"code": 2, "content": "失败"}})["accepted"])
        self.assertFalse(parse_card_action_response({"code": 100, "toast": {"code": 2, "content": "失败"}})["accepted"])
        # other non-zero business code => rejected
        self.assertFalse(parse_card_action_response({"code": 200341, "toast": {"code": 3, "content": "timeout"}})["accepted"])

        # P0-4: missing / bool / non-int code MUST NOT default to 0 / accepted=True
        for bad_payload in ({}, {"code": True}, {"code": False}, {"code": "200341"}, {"code": None}):
            res = parse_card_action_response(bad_payload)
            self.assertFalse(res["accepted"], msg=f"should reject {bad_payload}")
            self.assertEqual(res["code"], -1)

    def test_r1_transport_disables_redirects_and_excludes_bool_expires_in(self) -> None:
        from larkx.openapi.transport import UserOpenApiError, UserOpenApiTransport

        seen_kwargs: list[dict] = []

        class _Resp:
            def __init__(self, status: int, body: dict):
                self.status_code = status
                self.reason = "OK"
                self.headers = {"content-type": "application/json"}
                self.text = json.dumps(body)

        # P1-1: 3xx redirect rejected and allow_redirects=False passed
        def req_302(method: str, url: str, **kw):
            seen_kwargs.append(kw)
            return _Resp(302, {})

        t_302 = UserOpenApiTransport(request_fn=req_302)
        with self.assertRaises(UserOpenApiError) as ctx:
            t_302.get_user_info("https://open.feishu.cn", "u-1")
        self.assertEqual(ctx.exception.error_code, "USER_OPEN_API_REDIRECT_REJECTED")
        self.assertFalse(seen_kwargs[0].get("allow_redirects", True))

        # Nit-2: bool expires_in excluded in exchange_oauth_code & refresh_user_access_token
        t_bool = UserOpenApiTransport(
            request_fn=lambda m, u, **kw: _Resp(200, {"code": 0, "access_token": "u-1", "expires_in": True})
        )
        ex = t_bool.exchange_oauth_code("https://open.feishu.cn", app_id="a", app_secret="s", code="c")
        rf = t_bool.refresh_user_access_token("https://open.feishu.cn", app_id="a", app_secret="s", refresh_token="r")
        self.assertIsNone(ex["expires_in"])
        self.assertIsNone(rf["expires_in"])


if __name__ == "__main__":
    unittest.main()
