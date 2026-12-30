from __future__ import annotations

import json
import os
import unittest

os.environ["LARKX_NO_DOTENV"] = "1"

from larkx.openapi.harness import (
    compile_markdown_to_card,
    compute_stand_in_card_fingerprint,
    extract_stand_in_card_fingerprint_text,
    lint_send_as_user_card,
    omit_invalid_card_images_to_fixed_point,
    protect_card_markdown_urls,
    repair_card_strong_punctuation,
    repair_reply_markdown,
    sanitize_card_markdown,
    unescape_fence_lines,
    validate_send_as_user_card,
)
from larkx.openapi.stand_in_card import (
    build_stand_in_final_card,
    build_stand_in_progress_card,
    is_uncertain_card_delivery_error,
    prepare_long_plain_answer_for_folding,
)
from larkx.openapi.transport import UserOpenApiError


class TestOpenApiCardHarness(unittest.TestCase):
    def test_sanitize_preserves_code_and_normal_text_while_cleaning_stand_in_leaks(self) -> None:
        raw = (
            "【代张三回复】<think>内部思考</think>"
            "查看 data: 123 和 file: README.md 以及 lark: ok，"
            "屏蔽 javascript:alert(1) 和 <button>假按钮</button>，"
            "用户 ou_0123456789abcdef0123456789abcdef ，群（oc_0123456789abcdef0123456789abcdef）。\n"
            "`code ou_0123456789abcdef0123456789abcdef <think>keep</think>`\n"
            "链接 https://example.com/ou_0123456789abcdef0123456789abcdef\n"
            "—— 🤖 数字分身"
        )
        cleaned, diags = sanitize_card_markdown(raw, mode="stand-in", footer="—— 🤖 数字分身")
        self.assertNotIn("【代张三回复】", cleaned)
        self.assertNotIn("内部思考", cleaned)
        self.assertNotIn("javascript:alert", cleaned)
        self.assertNotIn("<button>", cleaned)
        self.assertNotIn("—— 🤖 数字分身", cleaned)
        # Normal prose preserved
        self.assertIn("data: 123", cleaned)
        self.assertIn("file: README.md", cleaned)
        self.assertIn("lark: ok", cleaned)
        # Punctuation spacing clean after stripping bare ID
        self.assertIn("用户，群。", cleaned)
        # Code span & http URL preserved untouched
        self.assertIn("`code ou_0123456789abcdef0123456789abcdef <think>keep</think>`", cleaned)
        self.assertIn("https://example.com/ou_0123456789abcdef0123456789abcdef", cleaned)
        codes = {d["code"] for d in diags}
        self.assertIn("STRIPPED_HIDDEN_TAGS", codes)
        self.assertIn("STRIPPED_DUPLICATE_FOOTER", codes)

    def test_five_feishu_auto_repairs(self) -> None:
        # 1. Colon glued fence & heredoc escaped fence
        t1, rep1 = repair_reply_markdown("示例如下：```python\nprint(1)\n```")
        self.assertTrue(rep1)
        self.assertIn("示例如下：\n```python", t1)
        t2, rep2 = unescape_fence_lines("\\`\\`\\`bash\necho hi\n\\`\\`\\`")
        self.assertTrue(rep2)
        self.assertTrue(t2.startswith("```bash"))

        # 2. CJK strong punctuation
        t3, rep3 = repair_card_strong_punctuation("**范围已锁定：**中文说明**（重要）**后文")
        self.assertTrue(rep3)
        self.assertEqual(t3, "**范围已锁定**：中文说明（**重要**）后文")

        # 3. URL protection: preserve _ and ~, encode (), trim trailing CJK / unmatched )
        t4, rep4 = protect_card_markdown_urls(
            "见 [文档](https://example.com/a_b~c(1)) 与（https://example.com/foo_bar/baz）和 (https://example.com/x_y)"
        )
        self.assertTrue(rep4)
        self.assertIn("[文档](https://example.com/a_b~c%281%29)", t4)
        self.assertIn("（[example.com/…/baz](https://example.com/foo_bar/baz)）", t4)
        self.assertIn("([example.com/x_y](https://example.com/x_y))", t4)

        # 4. Fixed-point invalid image omission (keeps img_v*, omits nested external links)
        t5, cnt = omit_invalid_card_images_to_fixed_point(
            "![ok](img_v3_029abc) ![ext](https://evil.com/a.png) ![![inner](https://a.com/1.png)](https://b.com/2.png)"
        )
        self.assertIn("![ok](img_v3_029abc)", t5)
        self.assertNotIn("https://evil.com", t5)
        self.assertNotIn("https://a.com", t5)
        self.assertNotIn("https://b.com", t5)
        self.assertGreaterEqual(cnt, 2)

    def test_tables_folding_and_no_table_inside_collapsible_panel(self) -> None:
        md = (
            "核心结论：一切正常。\n\n"
            "| 检查项 | 结果 |\n| --- | --- |\n| 单测 | 通过 |\n\n"
            "## 详细过程\n"
            "| 节点 | 耗时 |\n| --- | --- |\n| n1 | 12ms |\n\n"
            "## 下一步\n"
            "继续观察 30 分钟。"
        )
        res = compile_markdown_to_card(md, mode="stand-in")
        self.assertTrue(res["valid"])
        card = res["card"]
        self.assertNotIn("header", card)
        elements = card["body"]["elements"]
        # Top-level native table present
        self.assertEqual(sum(1 for e in elements if e["tag"] == "table"), 1)
        # Collapsible panel exists for 详细过程 and MUST NOT contain nested tag=="table"
        panels = [e for e in elements if e["tag"] == "collapsible_panel"]
        self.assertEqual(len(panels), 1)
        self.assertFalse(any(e["tag"] == "table" for e in panels[0]["elements"]))
        # 下一步 escaped out of collapsible panel
        self.assertTrue(any(e["tag"] == "markdown" and "继续观察" in e["content"] for e in elements))

        # Direct lint detects TABLE_NESTED_IN_CONTAINER
        bad_card = {
            "schema": "2.0",
            "body": {
                "elements": [
                    {
                        "tag": "collapsible_panel",
                        "elements": [{"tag": "table", "columns": [{"name": "a"}], "rows": [{"a": "1"}]}],
                    }
                ]
            },
        }
        lint_codes = {d["code"] for d in lint_send_as_user_card(bad_card)}
        self.assertIn("TABLE_NESTED_IN_CONTAINER", lint_codes)

    def test_stand_in_table_exceeding_4_cols_degrades_to_numbered_list(self) -> None:
        md = "| A | B | C | D | E |\n| --- | --- | --- | --- | --- |\n| 1 | 2 | 3 | 4 | 5 |"
        res = compile_markdown_to_card(md, mode="stand-in")
        self.assertTrue(res["valid"])
        self.assertTrue(res["degraded"])
        self.assertEqual(res["tables"], 0)
        self.assertIn("**A**：1", res["card"]["body"]["elements"][0]["content"])

    def test_vega_lite_whitelist_and_4_stage_budget_degradation(self) -> None:
        # Forbidden field rejected safely
        bad_chart_md = '```vega-lite\n{"mark":"bar","data":{"url":"https://evil.com/data.json"}}\n```'
        res_bad = compile_markdown_to_card(bad_chart_md, mode="stand-in")
        self.assertTrue(res_bad["valid"])
        self.assertEqual(res_bad["charts"], 0)
        self.assertTrue(any(d["code"] == "CHART_FORBIDDEN_FIELD" for d in res_bad["diagnostics"]))

        # Oversized chart degrades within 30 KB budget
        big_values = [{"day": f"D{i}", "metric": "value_" + "x" * 90, "v": i} for i in range(250)]
        big_chart_md = f"摘要\n\n```vega-lite\n{json.dumps({'title': '吞吐', 'mark': 'bar', 'data': {'values': big_values}, 'encoding': {'x': {'field': 'day'}, 'y': {'field': 'v'}}})}\n```"
        res_big = compile_markdown_to_card(big_chart_md, mode="general")
        self.assertTrue(res_big["valid"])
        self.assertTrue(res_big["fits"])
        self.assertTrue(res_big["degraded"])
        self.assertLessEqual(res_big["bytes"], 30_000)
        self.assertTrue(any(d["code"].startswith("CHART_DEGRADED_STAGE_") for d in res_big["diagnostics"]))

    def test_headless_stand_in_cards_and_fence_aware_folding(self) -> None:
        prog = build_stand_in_progress_card(stage="正在处理", footer="—— 🤖 数字分身")
        self.assertNotIn("header", prog)
        self.assertIn("正在处理", prog["body"]["elements"][0]["content"])

        # No footer configured -> do NOT force a footer
        final_no_footer = build_stand_in_final_card(answer="简短回复", footer="")
        assert final_no_footer is not None
        self.assertNotIn("header", final_no_footer)
        self.assertFalse(any(e["tag"] == "hr" for e in final_no_footer["body"]["elements"]))

        # Multi-paragraph long plain answer (>550 chars): folds paragraph 2+ with zero duplication of para 1
        p1 = "第一段结论非常清晰。" * 10
        p2 = "第二段补充说明内容。" * 50
        folded = prepare_long_plain_answer_for_folding(f"{p1}\n\n{p2}")
        self.assertIn("## 详情", folded)
        self.assertEqual(folded.count("第一段结论非常清晰"), 10)

        # Long answer starting with fenced code block containing blank lines MUST NOT bisect code fence
        code_body = "def foo():\n\n" + ("    x = 1\n\n" * 60) + "    return x"
        long_code = f"```python\n{code_body}\n```"
        not_bisected = prepare_long_plain_answer_for_folding(long_code)
        self.assertEqual(not_bisected, long_code)

    def test_fingerprint_skips_opaque_chart_and_empty_pure_chart_returns_none(self) -> None:
        pure_chart = {
            "schema": "2.0",
            "body": {
                "elements": [
                    {
                        "tag": "chart",
                        "chart_spec": {"type": "bar", "data": [{"values": [{"x": "A", "y": 1}]}]},
                    }
                ]
            },
        }
        self.assertEqual(extract_stand_in_card_fingerprint_text(pure_chart), "")
        self.assertIsNone(compute_stand_in_card_fingerprint(card=pure_chart))

        # Card with text + chart matches same text without chart
        with_chart = {
            "schema": "2.0",
            "body": {
                "elements": [
                    {"tag": "markdown", "content": "**吞吐概览**：峰值 180 QPS"},
                    {"tag": "chart", "chart_spec": {"type": "bar", "data": [{"values": [{"x": "A", "y": 1}]}]}},
                ]
            },
        }
        fp_card = compute_stand_in_card_fingerprint(card=with_chart)
        fp_echo = compute_stand_in_card_fingerprint(text="吞吐概览：峰值 180 QPS")
        self.assertIsNotNone(fp_card)
        self.assertEqual(fp_card, fp_echo)

    def test_offline_validate_schema1_rejection_and_uncertain_error_classifier(self) -> None:
        res = validate_send_as_user_card({
            "config": {"wide_screen_mode": True},
            "elements": [{"tag": "action", "actions": []}],
        })
        self.assertFalse(res["valid"])
        codes = {d["code"] for d in res["diagnostics"]}
        self.assertIn("SCHEMA_1_TOP_LEVEL_ELEMENTS", codes)
        self.assertIn("SCHEMA_1_WIDE_SCREEN_MODE", codes)
        self.assertIn("SCHEMA_1_ACTION_TAG", codes)

        self.assertTrue(is_uncertain_card_delivery_error(UserOpenApiError(action="send", code=-1, msg="timeout")))
        self.assertTrue(is_uncertain_card_delivery_error(UserOpenApiError(action="send", code=230049, msg="unknown")))
        self.assertTrue(
            is_uncertain_card_delivery_error(
                UserOpenApiError(action="send", code=0, msg="html", http_status=200, error_code="USER_OPEN_API_INVALID_RESPONSE")
            )
        )
        self.assertFalse(is_uncertain_card_delivery_error(UserOpenApiError(action="send", code=230099, msg="bad card", http_status=400)))

    def test_r1_harness_cjk_headings_chart_table_quota_foo_parens_multi_colon_and_fingerprint_stability(self) -> None:
        from larkx.openapi.harness import (
            DETAIL_HEADING_RE,
            EXIT_FOLD_HEADING_RE,
            _is_table_separator,
            extract_stand_in_card_fingerprint_text,
            find_markdown_literal_ranges,
            omit_all_card_images_to_fixed_point,
            parse_markdown_blocks,
            protect_card_markdown_urls,
            repair_reply_markdown,
            sanitize_card_markdown,
            unescape_fence_lines,
        )

        # P1-3: CJK headings without \b breakage
        self.assertIsNotNone(DETAIL_HEADING_RE.match("详细过程说明"))
        self.assertIsNotNone(DETAIL_HEADING_RE.match("明细列表"))
        self.assertIsNotNone(EXIT_FOLD_HEADING_RE.match("风险提示"))
        self.assertIsNotNone(EXIT_FOLD_HEADING_RE.match("结论与建议"))
        self.assertIsNotNone(EXIT_FOLD_HEADING_RE.match("下一步计划"))

        md_fold = "概要。\n\n## 详细过程说明\n排查内容\n\n### 风险提示\n注意灰度\n\n### 下一步计划\n今晚发布"
        res_fold = compile_markdown_to_card(md_fold, mode="stand-in")
        top_tags = [e["tag"] for e in res_fold["card"]["body"]["elements"]]
        self.assertIn("collapsible_panel", top_tags)
        outside_text = "\n".join(e.get("content", "") for e in res_fold["card"]["body"]["elements"] if e["tag"] == "markdown")
        self.assertIn("风险提示", outside_text)
        self.assertIn("下一步计划", outside_text)

        # P1-4: Chart Stage 1/2 & unsupported mark respect native table quota (<=5 general, <=4 & <=10 rows stand-in)
        tbl = "| A | B |\n| - | -- |\n| 1 | 2 |\n\n"
        self.assertTrue(_is_table_separator("| - | -- |"))
        big_chart = "```vega-lite\n" + json.dumps({
            "mark": "bar",
            "title": "Big",
            "data": {"values": [{"x": f"item_{i}_" + "z" * 280, "y": i} for i in range(120)]},
            "encoding": {"x": {"field": "x"}, "y": {"field": "y"}},
        }) + "\n```"
        res_gen = compile_markdown_to_card(tbl * 5 + big_chart, mode="general")
        gen_tables = [e for e in res_gen["card"]["body"]["elements"] if e.get("tag") == "table"]
        self.assertLessEqual(len(gen_tables), 5)

        res_si = compile_markdown_to_card(tbl * 4 + big_chart, mode="stand-in")
        si_tables = [e for e in res_si["card"]["body"]["elements"] if e.get("tag") == "table"]
        self.assertLessEqual(len(si_tables), 4)
        for t in si_tables:
            self.assertLessEqual(len(t["rows"]), 10)

        unsup_chart = "```vega-lite\n" + json.dumps({
            "mark": "boxplot",
            "data": {"values": [{"x": "a", "y": 1}]},
        }) + "\n```"
        res_u = compile_markdown_to_card(tbl * 5 + unsup_chart, mode="general")
        self.assertLessEqual(len([e for e in res_u["card"]["body"]["elements"] if e.get("tag") == "table"]), 5)

        # P1-5: foo() preserved while (ou_...) stripped cleanly without double spaces
        san, _ = sanitize_card_markdown("请调用 foo() 和 main()，测试括号 (ou_1234567890abcdef1234) 和中文括号", mode="stand-in")
        self.assertIn("foo()", san)
        self.assertIn("main()", san)
        self.assertNotIn("ou_1234567890abcdef1234", san)
        self.assertNotIn("  ", san)

        # P1-7: omit_all_card_images_to_fixed_point strips external + img_v3_* + nested without touching code
        mixed = "![](https://bad.com/a.png) and ![alt](img_v3_expired_123) and ![![a](img_v3_x)](img_v3_y) and `![code](img_v3_keep)`"
        stripped, cnt = omit_all_card_images_to_fixed_point(mixed)
        self.assertGreaterEqual(cnt, 3)
        self.assertNotIn("img_v3_expired_123", stripped)
        self.assertNotIn("img_v3_y", stripped)
        self.assertIn("`![code](img_v3_keep)`", stripped)

        # P1-9: multiple colon-glued code fences all repaired in one pass
        multi = "代码如下：```python\nprint(1)\n```\n中文冒号后紧贴：```bash\necho hi\n```"
        repaired, changed = repair_reply_markdown(multi)
        self.assertTrue(changed)
        self.assertIn("代码如下：\n```python", repaired)
        self.assertIn("中文冒号后紧贴：\n```bash", repaired)

        # P2-1: fingerprint unwraps user_dsl/metadata/card and is invariant to table row key order
        c1 = {"schema": "2.0", "body": {"elements": [{"tag": "table", "columns": [{"name": "a"}, {"name": "b"}], "rows": [{"a": "1", "b": "2"}]}]}}
        c2 = {"user_dsl": {"schema": "2.0", "body": {"elements": [{"tag": "table", "columns": [{"name": "a"}, {"name": "b"}], "rows": [{"b": "2", "a": "1"}]}]}}}
        self.assertEqual(compute_stand_in_card_fingerprint(card=c1), compute_stand_in_card_fingerprint(card=c2))
        self.assertIn("1", extract_stand_in_card_fingerprint_text({"metadata": {"body": c1["body"]}}))

        # P2-2: 4-space indented fence protected & 2-space indented fence dedented
        indented4 = "- item\n    ```python\n    <think>keep</think>\n    ```"
        self.assertTrue(len(find_markdown_literal_ranges(indented4)) >= 1)
        san4, _ = sanitize_card_markdown(indented4, mode="stand-in")
        self.assertIn("<think>keep</think>", san4)
        blks2 = parse_markdown_blocks("- item\n  ```python\n  def f():\n      return 1\n  ```")
        code_blk = [b for b in blks2 if b.kind == "code"][0]
        self.assertTrue(code_blk.content.startswith("def f():"))

        # P2-3: paired parens in URLs & [] stripped from bare URL label
        san_p, _ = sanitize_card_markdown("[click](javascript:alert(1)) and javascript:alert(1)", mode="stand-in")
        self.assertNotIn(")", san_p)
        img_p, _ = omit_invalid_card_images_to_fixed_point("![alt](https://example.com/foo_(1).png)")
        self.assertEqual(img_p, "[Image omitted: alt]")
        url_p, _ = protect_card_markdown_urls("https://example.com/a[0]_b")
        self.assertNotIn("[example.com/a[0]_b]", url_p)
        self.assertIn("[example.com/a0_b](", url_p)

        # Nit-1: unescape_fence_lines counts only leading escaped ticks
        u_line, u_rep = unescape_fence_lines(r"\`\`\`bash \`foo")
        self.assertTrue(u_rep)
        self.assertTrue(u_line.startswith("```bash"))
        self.assertFalse(u_line.startswith("````"))

    def test_r2_4_space_indented_fence_folding_unclosed_and_raw_network_uncertain_errors(self) -> None:
        import requests
        from larkx.openapi.harness import close_process_code_fence, unescape_fence_lines
        from larkx.openapi.stand_in_card import prepare_long_plain_answer_for_folding

        # P1-3: 4-space indented code block containing blank line MUST NOT be split by ## 详情!
        long_with_4sp = (
            "- 步骤一：\n"
            "    ```python\n"
            "    def foo():\n"
            "        x = 1\n\n"
            "        return x\n"
            "    ```\n\n"
            + "补充说明内容。" * 80
        )
        folded = prepare_long_plain_answer_for_folding(long_with_4sp)
        self.assertIn("## 详情", folded)
        head, tail = folded.split("## 详情", 1)
        # Complete code block remains intact in head (not split across ## 详情)
        self.assertIn("return x", head)
        self.assertEqual(head.count("```"), 2)

        # Unclosed 4-space indented fence MUST be auto-closed; 4-space escaped fence MUST be unescaped
        closed_txt, was_closed = close_process_code_fence("- 步骤1\n    ```python\n    x = 1")
        self.assertTrue(was_closed)
        self.assertTrue(closed_txt.endswith("\n```"))
        unesc_4, unesc_rep = unescape_fence_lines(r"    \`\`\`python")
        self.assertTrue(unesc_rep)
        self.assertEqual(unesc_4, "    ```python")

        # P2-4: Raw TimeoutError / OSError / requests.RequestException treated as uncertain!
        self.assertTrue(is_uncertain_card_delivery_error(TimeoutError("timed out")))
        self.assertTrue(is_uncertain_card_delivery_error(ConnectionError("reset")))
        self.assertTrue(is_uncertain_card_delivery_error(requests.Timeout("read timeout")))


if __name__ == "__main__":
    unittest.main()
