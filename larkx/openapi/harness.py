"""Markdown -> 飞书 Schema 2.0 卡片编译器、清洗/5 项自修复、30 KB 预算拟合、离线预校验与回显指纹。"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Optional, Sequence
from urllib.parse import urlparse

from .builders import (
    CardJsonObject,
    build_button_row,
    build_footer_element,
    build_send_as_user_card_preset,
)
from .schemas import is_valid_card_http_url

CARD_OUTER_REQUEST_MAX_BYTES = 30_000
CARD_CHROME_RESERVE_BYTES = 2_000
CARD_MAX_ELEMENTS = 200
GENERAL_MAX_TABLES = 5
STAND_IN_MAX_TABLES = 4
STAND_IN_MAX_TABLE_COLS = 4
STAND_IN_MAX_TABLE_ROWS = 10
MAX_PROMOTED_HEADINGS = 6
MAX_CARD_CHARTS = 5
MAX_CHART_ROWS = 500
MAX_CHART_COLS = 20

FEISHU_IMG_KEY_RE = re.compile(r"^img_v\d+_[A-Za-z0-9_-]+$", re.IGNORECASE)

FORBIDDEN_CHART_KEYS = frozenset({
    "url",
    "expr",
    "signal",
    "signals",
    "params",
    "transform",
    "datasets",
})

INTERACTIVE_TAGS = frozenset({
    "input",
    "select_static",
    "multi_select_static",
    "select_person",
    "multi_select_person",
    "date_picker",
    "picker_time",
    "picker_datetime",
    "checker",
    "overflow",
    "form",
})

TABLE_FORBIDDEN_CONTAINERS = frozenset({"collapsible_panel", "column_set", "form"})

LAYOUT_META: dict[str, dict[str, str]] = {
    "result": {"prefix": "结果", "template": "green", "tag": "结果", "tag_color": "green"},
    "progress": {"prefix": "进展", "template": "blue", "tag": "进展", "tag_color": "blue"},
    "risk": {"prefix": "风险", "template": "orange", "tag": "风险", "tag_color": "orange"},
    "blocked": {"prefix": "阻塞", "template": "red", "tag": "阻塞", "tag_color": "red"},
    "handoff": {"prefix": "交接", "template": "indigo", "tag": "交接", "tag_color": "indigo"},
}

DETAIL_HEADING_RE = re.compile(
    r"^(?:(?:明细|详情|证据|过程|详细排查|详细过程|排查详情|原始日志|变更明细|附录)|(?:Details?|Evidence|Appendix)\b)",
    re.IGNORECASE,
)

EXIT_FOLD_HEADING_RE = re.compile(
    r"^(?:(?:结论|总结|提醒|注意事项|风险|建议|下一步)|(?:Summary|Conclusion|Warning|Risk|Recommendation|Next\s+steps?)\b)",
    re.IGNORECASE,
)

_COLON_GLUED_FENCE_RE = re.compile(
    r"([：:])([ \t]*)(`{3,})("
    r"bash|sh|zsh|shell|python|py|javascript|js|typescript|ts|json|yaml|yml|"
    r"sql|go|golang|rust|rs|java|cpp|c\+\+|c|html|css|xml|toml|ini|diff|"
    r"markdown|md|text|txt|powershell|ps1|ruby|rb|php|kotlin|kt|swift|"
    r"vega-lite|open-lark-card"
    r")?([ \t]*(?:\n|$))",
    re.IGNORECASE,
)

_HIDDEN_BLOCK_RE = re.compile(
    r"<(think|thinking|analysis|reasoning|tool_call|tool_result|tool_use|tool_output|"
    r"script|oai-mem-citation|trae-mem-citation)\b[^>]*>[\s\S]*?</\1>",
    re.IGNORECASE,
)
_HIDDEN_UNCLOSED_RE = re.compile(
    r"<(think|thinking|analysis|reasoning|tool_call|tool_result|tool_use|tool_output|script)\b[^>]*>[\s\S]*$",
    re.IGNORECASE,
)
_CODEX_CITATION_RE = re.compile(r"\uE200[^\uE201]*\uE201")
_STAND_IN_PREFIX_RE = re.compile(
    r"^\s*(?:[【\[]\s*(?:代[^\]】\n]{1,24}回复|替身回复|AI\s*(?:代答|替身回复))\s*[】\]][：:\s]*)+"
)
_PSEUDO_MD_LINK_RE = re.compile(
    r"\[([^\]]+)\]\(\s*(?:javascript|data|file|lark|feishu):(?:[^\s()]|\([^\s()]*\))*\s*\)",
    re.IGNORECASE,
)
_PSEUDO_BARE_RE = re.compile(
    r"\b(?:javascript:(?:[^\s()>\]]|\([^\s()]*\))+|"
    r"data:[a-z0-9.+-]+/[a-z0-9.+-]+(?:[^\s()>\]]|\([^\s()]*\))*|"
    r"file:///(?:[^\s()>\]]|\([^\s()]*\))*|"
    r"(?:lark|feishu)://(?:[^\s()>\]]|\([^\s()]*\))+)",
    re.IGNORECASE,
)
_INTERACTIVE_HTML_RE = re.compile(
    r"</?(?:button|action|callback|form|input|select|option|textarea|iframe|object|embed|script|style|a|img)\b[^>]*>",
    re.IGNORECASE,
)
_AT_BAD_ATTR_RE = re.compile(r"<at\b[^>]*\b(?:user_id|open_id)\s*=", re.IGNORECASE)
_AT_PAIR_RE = re.compile(r"<at\b[^>]*>([^<]*)</at>", re.IGNORECASE)
_AT_BARE_RE = re.compile(r"</?at\b[^>]*>", re.IGNORECASE)
_BARE_ID_OR_URL_RE = re.compile(
    r"(https?://[^\s)>\]]+)|([ \t]*)(?<![\w/-])(?:ou|oc|om)_[a-f0-9]{16,}\b"
    r"(?:[ \t]+(?:ou|oc|om)_[a-f0-9]{16,}\b)*([ \t]*)",
    re.IGNORECASE,
)
_PUNCT_AFTER_RE = re.compile(r"^[，。！？；：、,.!?;:)\]}）］】」』》〉]")
_OPEN_BEFORE_RE = re.compile(r"[(\[{（［【「『《〈]$")
_TRAILING_STRONG_PUNCT_RE = re.compile(
    r"\*\*([^*\n]+?)([：:，,。！？!?；;、）》」』】])\*\*(?=[^\s\n*])"
)
_LEADING_STRONG_PUNCT_RE = re.compile(
    r"([^\s\n*])\*\*([（(「『【《])([^*\n]+?)([）)」』】》])?\*\*"
)
_STRUCTURED_CARD_BLOCK_RE = re.compile(
    r"^[ \t]{0,3}`{3,}open-lark-card[ \t]*\n([\s\S]*?)^[ \t]{0,3}`{3,}[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)


def _diag(severity: str, code: str, message: str, path: Optional[str] = None) -> dict[str, Any]:
    out: dict[str, Any] = {"severity": severity, "code": code, "message": message}
    if path:
        out["path"] = path
    return out


# ---------------------------------------------------------------------------
# Literal range protection (fenced code blocks + inline code spans)
# ---------------------------------------------------------------------------


def find_markdown_literal_ranges(text: str) -> list[tuple[int, int]]:
    """定位围栏代码块与行内反引号字面量区间 [start, end)，避免清洗/修复误伤代码。"""
    ranges: list[tuple[int, int]] = []
    n = len(text)
    i = 0
    in_fence = False
    fence_char = "`"
    fence_len = 3
    fence_start = 0

    while i < n:
        line_start = i
        nl = text.find("\n", i)
        line_end = n if nl == -1 else nl
        line = text[line_start:line_end]
        next_pos = n if nl == -1 else nl + 1

        if in_fence:
            close_m = re.match(r"^[ \t]*(`{3,}|~{3,})[ \t]*$", line)
            if close_m and close_m.group(1)[0] == fence_char and len(close_m.group(1)) >= fence_len:
                ranges.append((fence_start, next_pos))
                in_fence = False
            i = next_pos
            continue

        open_m = re.match(r"^[ \t]*(`{3,}|~{3,})(.*)$", line)
        if open_m:
            marker = open_m.group(1)
            info = open_m.group(2)
            if marker[0] == "~" or "`" not in info:
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
                fence_start = line_start
                i = next_pos
                continue

        # Scan inline code spans within this line
        pos = line_start
        while pos < line_end:
            if text[pos] == "`":
                tick_end = pos
                while tick_end < line_end and text[tick_end] == "`":
                    tick_end += 1
                tick_count = tick_end - pos
                ticks = "`" * tick_count
                search_from = tick_end
                found = -1
                while search_from < line_end:
                    cand = text.find(ticks, search_from, line_end)
                    if cand == -1:
                        break
                    before_ok = cand == tick_end or text[cand - 1] != "`"
                    after_ok = cand + tick_count >= line_end or text[cand + tick_count] != "`"
                    if before_ok and after_ok:
                        found = cand
                        break
                    search_from = cand + 1
                if found != -1:
                    ranges.append((pos, found + tick_count))
                    pos = found + tick_count
                    continue
                pos = tick_end
            else:
                pos += 1
        i = next_pos

    if in_fence:
        ranges.append((fence_start, n))
    return ranges


def _transform_outside_literal_ranges(text: str, transform: Callable[[str], str]) -> str:
    ranges = find_markdown_literal_ranges(text)
    if not ranges:
        return transform(text)
    out: list[str] = []
    cursor = 0
    for start, end in ranges:
        if start > cursor:
            out.append(transform(text[cursor:start]))
        out.append(text[start:end])
        cursor = end
    if cursor < len(text):
        out.append(transform(text[cursor:]))
    return "".join(out)


# ---------------------------------------------------------------------------
# Layer 1: Sanitizer & 5 Feishu Auto-Repairs
# ---------------------------------------------------------------------------


def sanitize_card_markdown(
    raw_text: str,
    *,
    mode: str = "general",
    footer: Optional[str] = None,
) -> tuple[str, list[dict[str, Any]]]:
    diagnostics: list[dict[str, Any]] = []
    text = (raw_text or "").replace("\r\n", "\n")

    def _strip_hidden(seg: str) -> str:
        nxt = _HIDDEN_BLOCK_RE.sub("", seg)
        nxt = _HIDDEN_UNCLOSED_RE.sub("", nxt)
        nxt = _CODEX_CITATION_RE.sub("", nxt)
        nxt = nxt.replace("\uE200", "").replace("\uE201", "")
        return nxt

    stripped_hidden = _transform_outside_literal_ranges(text, _strip_hidden)
    if stripped_hidden != text:
        diagnostics.append(
            _diag("info", "STRIPPED_HIDDEN_TAGS", "Removed hidden reasoning, tool, script, or citation tags")
        )
        text = stripped_hidden

    if mode == "stand-in":
        stripped_prefix = _STAND_IN_PREFIX_RE.sub("", text)
        if stripped_prefix != text:
            diagnostics.append(
                _diag("info", "STAND_IN_SANITIZED_UNSAFE_MARKUP", "Removed self-added substitute prefix in stand-in mode")
            )
            text = stripped_prefix

        saw_at_user_id = False

        def _sanitize_stand_in(seg: str) -> str:
            nonlocal saw_at_user_id
            nxt = _PSEUDO_MD_LINK_RE.sub(r"\1", seg)
            nxt = _PSEUDO_BARE_RE.sub("[link removed]", nxt)
            nxt = _INTERACTIVE_HTML_RE.sub("", nxt)
            if _AT_BAD_ATTR_RE.search(nxt):
                saw_at_user_id = True
            nxt = _AT_PAIR_RE.sub(r"\1", nxt)
            nxt = _AT_BARE_RE.sub("", nxt)

            stripped_bare_id = False

            def _replace_id(m: re.Match[str]) -> str:
                nonlocal stripped_bare_id
                if m.group(1):
                    return m.group(0)
                stripped_bare_id = True
                pre_space = m.group(2) or ""
                post_space = m.group(3) or ""
                start = m.start()
                end = m.end()
                src = m.string
                before_ch = src[start - 1] if start > 0 else ""
                after_ch = src[end] if end < len(src) else ""
                # 若裸 ID 恰好位于括号内，注入哨兵以便后续仅移除因剥离 ID 产生的空括号，不误伤 foo()
                if before_ch in "(（" and after_ch in ")）":
                    return "\uE215"
                if not before_ch or before_ch == "\n":
                    return "" if (not after_ch or after_ch == "\n") else pre_space
                if (
                    not after_ch
                    or after_ch == "\n"
                    or _PUNCT_AFTER_RE.match(after_ch)
                    or _OPEN_BEFORE_RE.search(before_ch)
                ):
                    return ""
                if pre_space or post_space:
                    return " "
                return ""

            nxt = _BARE_ID_OR_URL_RE.sub(_replace_id, nxt)
            if stripped_bare_id and "\uE215" in nxt:
                def _cleanup_stripped_paren(m: re.Match[str]) -> str:
                    lead_sp = m.group(1) or ""
                    trail_sp = m.group(2) or ""
                    start = m.start()
                    end = m.end()
                    src = m.string
                    before_ch = src[start - 1] if start > 0 else ""
                    after_ch = src[end] if end < len(src) else ""
                    if (
                        not before_ch
                        or before_ch == "\n"
                        or not after_ch
                        or after_ch == "\n"
                        or _PUNCT_AFTER_RE.match(after_ch)
                        or _OPEN_BEFORE_RE.search(before_ch)
                    ):
                        return ""
                    return " " if (lead_sp or trail_sp) else ""

                nxt = re.sub(
                    r"([ \t]*)[（(][ \t]*\uE215+[ \t]*[)）]([ \t]*)",
                    _cleanup_stripped_paren,
                    nxt,
                )
                nxt = nxt.replace("\uE215", "")
            return nxt

        sanitized = _transform_outside_literal_ranges(text, _sanitize_stand_in)
        if saw_at_user_id:
            diagnostics.append(
                _diag(
                    "warning",
                    "AT_TAG_USE_ID_IN_CARD",
                    "Feishu card markdown requires <at id=ou_xxx></at> instead of user_id=/open_id=",
                )
            )
        if sanitized != text:
            diagnostics.append(
                _diag(
                    "info",
                    "STAND_IN_SANITIZED_UNSAFE_MARKUP",
                    "Stripped pseudo-protocol links, bare internal IDs, or interactive HTML tags in stand-in mode",
                )
            )
            text = sanitized

        candidates = [
            c
            for c in (
                footer.strip() if isinstance(footer, str) and footer.strip() else None,
                "🤖 AI 代答，仅供参考",
                "🤖 AI-generated reply — for reference only",
            )
            if c
        ]
        unique_footers = list(dict.fromkeys(candidates))
        if unique_footers:
            deduped = text
            changed = True
            while changed:
                changed = False
                for cand in unique_footers:
                    pat = re.compile(r"(?:\n|\s)*(?:---\s*\n+)?(?:>\s*)?" + re.escape(cand) + r"\s*$")
                    nxt = pat.sub("", deduped)
                    if nxt != deduped:
                        deduped = nxt
                        changed = True
            if deduped != text:
                diagnostics.append(
                    _diag("info", "STRIPPED_DUPLICATE_FOOTER", "Removed duplicated trailing stand-in footer")
                )
                text = deduped

    return text.strip(), diagnostics


def unescape_fence_lines(text: str) -> tuple[str, bool]:
    repaired = False
    out: list[str] = []
    for line in text.split("\n"):
        m = re.match(r"^([ \t]*)((?:\\`){3,})(.*)$", line)
        if not m:
            out.append(line)
            continue
        repaired = True
        ticks = len(m.group(2)) // 2
        out.append(f"{m.group(1)}{'`' * max(3, ticks)}{m.group(3)}")
    return "\n".join(out), repaired


def _inline_code_spans_in_line(line: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    pos = 0
    n = len(line)
    while pos < n:
        if line[pos] == "`":
            tick_end = pos
            while tick_end < n and line[tick_end] == "`":
                tick_end += 1
            tick_count = tick_end - pos
            ticks = "`" * tick_count
            search_from = tick_end
            found = -1
            while search_from < n:
                cand = line.find(ticks, search_from)
                if cand == -1:
                    break
                before_ok = cand == tick_end or line[cand - 1] != "`"
                after_ok = cand + tick_count >= n or line[cand + tick_count] != "`"
                if before_ok and after_ok:
                    found = cand
                    break
                search_from = cand + 1
            if found != -1:
                spans.append((pos, found + tick_count))
                pos = found + tick_count
                continue
            pos = tick_end
        else:
            pos += 1
    return spans


def repair_reply_markdown(text: str) -> tuple[str, bool]:
    """单趟状态机修复冒号贴围栏，同步更新 in_fence 防止后续多处冒号贴围栏被反相吞并。"""
    repaired = False
    fixes = 0
    in_fence = False
    fence_char = "`"
    fence_len = 3
    out_lines: list[str] = []

    for line in text.split("\n"):
        if in_fence:
            close_m = re.match(r"^[ \t]*(`{3,}|~{3,})[ \t]*\r?$", line)
            if close_m and close_m.group(1)[0] == fence_char and len(close_m.group(1)) >= fence_len:
                in_fence = False
            out_lines.append(line)
            continue

        open_m = re.match(r"^[ \t]*(`{3,}|~{3,})(.*)$", line)
        if open_m and (open_m.group(1)[0] == "~" or "`" not in open_m.group(2)):
            in_fence = True
            fence_char = open_m.group(1)[0]
            fence_len = len(open_m.group(1))
            out_lines.append(line)
            continue

        if fixes < 16:
            glued = _COLON_GLUED_FENCE_RE.search(line)
            if glued:
                inline_spans = _inline_code_spans_in_line(line)
                inside_inline = any(s <= glued.start() < e for s, e in inline_spans)
                if not inside_inline:
                    fixes += 1
                    repaired = True
                    fence_ticks = glued.group(3)
                    lang = glued.group(4) or ""
                    tail = glued.group(5) or ""
                    prefix = line[: glued.start()] + glued.group(1)
                    out_lines.append(f"{prefix}\n{fence_ticks}{lang}{tail}")
                    in_fence = True
                    fence_char = "`"
                    fence_len = len(fence_ticks)
                    continue

        out_lines.append(line)

    return "\n".join(out_lines), repaired


def close_process_code_fence(text: str) -> tuple[str, bool]:
    in_fence = False
    fence_char = "`"
    fence_len = 3
    for line in text.split("\n"):
        if not in_fence:
            m = re.match(r"^[ \t]*(`{3,}|~{3,})(.*)$", line)
            if m and (m.group(1)[0] == "~" or "`" not in m.group(2)):
                in_fence = True
                fence_char = m.group(1)[0]
                fence_len = len(m.group(1))
        else:
            m = re.match(r"^[ \t]*(`{3,}|~{3,})[ \t]*\r?$", line)
            if m and m.group(1)[0] == fence_char and len(m.group(1)) >= fence_len:
                in_fence = False
    if not in_fence:
        return text, False
    return f"{text.rstrip()}\n{fence_char * fence_len}", True


def repair_card_strong_punctuation(text: str) -> tuple[str, bool]:
    repaired = False

    def _fix(seg: str) -> str:
        nonlocal repaired
        placeholders: list[str] = []

        def _hold_link(m: re.Match[str]) -> str:
            idx = len(placeholders)
            placeholders.append(m.group(0))
            return f"\uE210L{idx}\uE211"

        protected = re.sub(r"!?\[[^\]]*\]\([^)]*\)", _hold_link, seg)

        def _fix_trail(m: re.Match[str]) -> str:
            nonlocal repaired
            repaired = True
            return f"**{m.group(1)}**{m.group(2)}"

        updated = _TRAILING_STRONG_PUNCT_RE.sub(_fix_trail, protected)

        def _fix_lead(m: re.Match[str]) -> str:
            nonlocal repaired
            repaired = True
            return f"{m.group(1)}{m.group(2)}**{m.group(3)}**{m.group(4) or ''}"

        updated = _LEADING_STRONG_PUNCT_RE.sub(_fix_lead, updated)
        return re.sub(r"\uE210L(\d+)\uE211", lambda m: placeholders[int(m.group(1))], updated)

    return _transform_outside_literal_ranges(text, _fix), repaired


def _encode_card_link_url(raw_url: str) -> str:
    """保留 `_` 和 `~`（RFC 3986 非保留字符），编码其余 Markdown 破坏字符。"""
    try:
        parsed = urlparse(raw_url)
    except ValueError:
        return raw_url
    if not parsed.scheme or not parsed.netloc:
        return raw_url
    origin = f"{parsed.scheme}://{parsed.netloc}"
    suffix = parsed.path or ""
    if parsed.query:
        suffix += f"?{parsed.query}"
    if parsed.fragment:
        suffix += f"#{parsed.fragment}"
    encoded_suffix = re.sub(
        r'[*()\[\]{}\\|^\s<>"`]',
        lambda m: f"%{ord(m.group(0)):02X}",
        suffix,
    )
    return f"{origin}{encoded_suffix}"


def _short_url_label(raw_url: str) -> str:
    try:
        parsed = urlparse(raw_url)
        host = parsed.netloc
        segments = [s for s in parsed.path.split("/") if s]
        if not segments:
            label = host
        elif len(segments) == 1:
            label = f"{host}/{segments[0]}"
        else:
            label = f"{host}/…/{segments[-1]}"
    except ValueError:
        label = raw_url[:48]
    # 剥离会破坏 Markdown 链接标签的方括号
    return label.replace("[", "").replace("]", "")


def protect_card_markdown_urls(text: str) -> tuple[str, bool]:
    repaired = False

    def _fix(seg: str) -> str:
        nonlocal repaired
        placeholders: list[str] = []

        def _fix_explicit(m: re.Match[str]) -> str:
            nonlocal repaired
            bang, label, url = m.group(1), m.group(2), m.group(3)
            if bang == "!":
                idx = len(placeholders)
                placeholders.append(m.group(0))
                return f"\uE212U{idx}\uE213"
            safe_url = _encode_card_link_url(url)
            if safe_url != url:
                repaired = True
            idx = len(placeholders)
            placeholders.append(f"[{label}]({safe_url})")
            return f"\uE212U{idx}\uE213"

        with_links = re.sub(
            r"(!?)\[([^\]]*)\]\((https?://(?:[^\s()]|\([^\s()]*\))+)\)",
            _fix_explicit,
            seg,
        )

        def _fix_bare(m: re.Match[str]) -> str:
            nonlocal repaired
            raw_match = m.group(0)
            trailing = ""
            cand = raw_match
            while cand:
                last = cand[-1]
                if last in ".,;:!?。，；：！？）":
                    trailing = last + trailing
                    cand = cand[:-1]
                    continue
                if last == ")" and cand.count(")") > cand.count("("):
                    trailing = last + trailing
                    cand = cand[:-1]
                    continue
                break
            if not re.search(r"[_*~()\[\]{}]", cand):
                return raw_match
            repaired = True
            safe_url = _encode_card_link_url(cand)
            label = _short_url_label(cand)
            return f"[{label}]({safe_url}){trailing}"

        with_bare = re.sub(r"\bhttps?://[^\s<>）」』】》。，；：！？]+", _fix_bare, with_links)
        return re.sub(r"\uE212U(\d+)\uE213", lambda m: placeholders[int(m.group(1))], with_bare)

    return _transform_outside_literal_ranges(text, _fix), repaired


def _omit_card_images_to_fixed_point(text: str, *, keep_feishu_keys: bool) -> tuple[str, int]:
    current = text
    omitted = 0

    def _pass(pattern: re.Pattern[str], inp: str) -> tuple[str, bool]:
        nonlocal omitted
        changed = False

        def _sub(seg: str) -> str:
            def _repl(m: re.Match[str]) -> str:
                nonlocal changed, omitted
                alt, raw_target = m.group(1), m.group(2)
                target = raw_target.strip().split()[0] if raw_target.strip() else ""
                if keep_feishu_keys and FEISHU_IMG_KEY_RE.match(target):
                    return m.group(0)
                changed = True
                omitted += 1
                clean_alt = re.sub(r"Image omitted(?::\s*)?", "", alt)
                clean_alt = re.sub(r"[\[\]()!]", "", clean_alt).strip()
                return f"[Image omitted: {clean_alt}]" if clean_alt else "[Image omitted]"

            return pattern.sub(_repl, seg)

        return _transform_outside_literal_ranges(inp, _sub), changed

    inner_re = re.compile(r"!\[([^\[\]\n]*)\]\(((?:[^\n()]|\([^\n()]*\))+)\)")
    outer_re = re.compile(r"!\[((?:[^\[\]\n]|\[[^\[\]\n]*\])*)\]\(((?:[^\n()]|\([^\n()]*\))+)\)")
    for _ in range(8):
        nxt, chg = _pass(inner_re, current)
        if chg:
            current = nxt
            continue
        nxt, chg = _pass(outer_re, current)
        current = nxt
        if not chg:
            break
    return current, omitted


def omit_invalid_card_images_to_fixed_point(text: str) -> tuple[str, int]:
    """不动点剥离所有非 img_v* 外链/本地图，防止嵌套链接复活。"""
    return _omit_card_images_to_fixed_point(text, keep_feishu_keys=True)


def omit_all_card_images_to_fixed_point(text: str) -> tuple[str, int]:
    """不动点剥离所有 Markdown 图片（含 img_v*），供 230099/200570 失效图单次重试使用。"""
    return _omit_card_images_to_fixed_point(text, keep_feishu_keys=False)


def repair_card_markdown_pipeline(
    raw_text: str,
    *,
    mode: str = "general",
    footer: Optional[str] = None,
) -> tuple[str, list[dict[str, Any]]]:
    text, diagnostics = sanitize_card_markdown(raw_text, mode=mode, footer=footer)

    text, rep = unescape_fence_lines(text)
    if rep:
        diagnostics.append(_diag("info", "REPAIRED_ESCAPED_FENCE", "Unescaped heredoc-escaped code fence lines"))

    text, rep = repair_reply_markdown(text)
    if rep:
        diagnostics.append(
            _diag("info", "REPAIRED_COLON_FENCE", "Inserted newline between colon and fenced code block")
        )

    text, rep = close_process_code_fence(text)
    if rep:
        diagnostics.append(_diag("info", "CLOSED_UNTERMINATED_FENCE", "Closed unterminated fenced code block"))

    text, rep = repair_card_strong_punctuation(text)
    if rep:
        diagnostics.append(
            _diag(
                "info",
                "REPAIRED_CJK_STRONG_PUNCTUATION",
                "Adjusted punctuation around **bold** spans for Feishu Markdown compatibility",
            )
        )

    text, rep = protect_card_markdown_urls(text)
    if rep:
        diagnostics.append(_diag("info", "PROTECTED_MARKDOWN_URLS", "Protected URLs with Markdown-sensitive characters"))

    text, omitted = omit_invalid_card_images_to_fixed_point(text)
    if omitted > 0:
        diagnostics.append(
            _diag(
                "warning",
                "OMITTED_INVALID_IMAGES",
                f"Replaced {omitted} non-Feishu image reference(s) with [Image omitted]",
            )
        )

    return text, diagnostics


# ---------------------------------------------------------------------------
# Layer 2: Markdown Block Parser (flattens nested code fences & tables)
# ---------------------------------------------------------------------------


@dataclass
class ParsedTable:
    headers: list[str]
    rows: list[list[str]]


@dataclass
class MarkdownBlock:
    kind: str  # "detail_marker" | "heading" | "code" | "table" | "hr" | "markdown"
    level: int = 0
    text: str = ""
    lang: str = ""
    content: str = ""
    table: Optional[ParsedTable] = None


def _is_pipe_row(line: str) -> bool:
    trimmed = line.strip()
    return "|" in trimmed and not re.match(r"^[ \t]*\|?[ \t]*$", trimmed)


def _is_table_separator(line: str) -> bool:
    trimmed = line.strip().lstrip("|").rstrip("|")
    if "-" not in trimmed:
        return False
    cells = [c.strip() for c in trimmed.split("|")]
    return len(cells) >= 1 and all(re.match(r"^:?-{1,}:?$", c) for c in cells)


def _split_pipe_cells(line: str) -> list[str]:
    inner = line.strip()
    if inner.startswith("|"):
        inner = inner[1:]
    if inner.endswith("|") and not inner.endswith("\\|"):
        inner = inner[:-1]
    cells: list[str] = []
    cur: list[str] = []
    i = 0
    while i < len(inner):
        if inner[i] == "\\" and i + 1 < len(inner) and inner[i + 1] == "|":
            cur.append("|")
            i += 2
            continue
        if inner[i] == "|":
            cells.append("".join(cur).strip())
            cur = []
            i += 1
            continue
        cur.append(inner[i])
        i += 1
    cells.append("".join(cur).strip())
    return cells


def parse_markdown_blocks(text: str) -> list[MarkdownBlock]:
    raw_lines = text.split("\n")
    blocks: list[MarkdownBlock] = []
    para_lines: list[str] = []

    def flush_para() -> None:
        nonlocal para_lines
        joined = "\n".join(para_lines).strip()
        para_lines = []
        if joined:
            blocks.append(MarkdownBlock(kind="markdown", content=joined))

    i = 0
    n = len(raw_lines)
    while i < n:
        line = raw_lines[i]
        trimmed = line.strip()

        if not trimmed:
            flush_para()
            i += 1
            continue

        if re.match(r"^<!--\s*detail\s*-->$", trimmed, re.IGNORECASE):
            flush_para()
            blocks.append(MarkdownBlock(kind="detail_marker"))
            i += 1
            continue

        # Fenced code block (top-level or indented inside list -> dedent & flatten to top-level)
        fence_m = re.match(r"^([ \t]*)(`{3,}|~{3,})([^\n]*)$", line)
        if fence_m and (fence_m.group(2)[0] == "~" or "`" not in fence_m.group(3)):
            flush_para()
            indent = len(fence_m.group(1))
            fence_char = fence_m.group(2)[0]
            fence_len = len(fence_m.group(2))
            lang = fence_m.group(3).strip().lower()
            code_lines: list[str] = []
            dedent_re = re.compile(rf"^[ \t]{{0,{indent}}}") if indent > 0 else None
            i += 1
            while i < n:
                cl = raw_lines[i]
                stripped = dedent_re.sub("", cl) if dedent_re is not None else cl
                close_m = re.match(r"^[ \t]*(`{3,}|~{3,})[ \t]*$", stripped)
                if close_m and close_m.group(1)[0] == fence_char and len(close_m.group(1)) >= fence_len:
                    i += 1
                    break
                code_lines.append(stripped)
                i += 1
            blocks.append(MarkdownBlock(kind="code", lang=lang, content="\n".join(code_lines)))
            continue

        # Blockquote containing fenced code or table -> flatten
        if re.match(r"^[ \t]{0,3}>\s?", line):
            quote_lines: list[str] = []
            start_i = i
            while i < n and re.match(r"^[ \t]{0,3}>\s?", raw_lines[i]):
                quote_lines.append(re.sub(r"^[ \t]{0,3}>\s?", "", raw_lines[i]))
                i += 1
            quote_text = "\n".join(quote_lines)
            has_complex = bool(re.search(r"^[ \t]{0,3}(?:`{3,}|~{3,})", quote_text, re.MULTILINE)) or any(
                _is_pipe_row(quote_lines[idx]) and _is_table_separator(quote_lines[idx + 1])
                for idx in range(len(quote_lines) - 1)
            )
            if has_complex:
                flush_para()
                blocks.extend(parse_markdown_blocks(quote_text))
            else:
                para_lines.extend(raw_lines[start_i:i])
            continue

        # ATX heading
        heading_m = re.match(r"^[ \t]{0,3}(#{1,6})[ \t]+(.+?)(?:[ \t]+#+)?[ \t]*$", line)
        if heading_m:
            flush_para()
            blocks.append(MarkdownBlock(kind="heading", level=len(heading_m.group(1)), text=heading_m.group(2).strip()))
            i += 1
            continue

        # Horizontal rule
        if re.match(r"^[ \t]{0,3}(?:[-*_][ \t]*){3,}$", line):
            flush_para()
            blocks.append(MarkdownBlock(kind="hr"))
            i += 1
            continue

        # Pipe table (top-level or indented inside list -> flattened!)
        if i + 1 < n and _is_pipe_row(line) and _is_table_separator(raw_lines[i + 1]):
            flush_para()
            headers = _split_pipe_cells(line)
            i += 2
            rows: list[list[str]] = []
            while i < n and raw_lines[i].strip() != "" and _is_pipe_row(raw_lines[i]):
                rows.append(_split_pipe_cells(raw_lines[i]))
                i += 1
            blocks.append(MarkdownBlock(kind="table", table=ParsedTable(headers=headers, rows=rows)))
            continue

        para_lines.append(line)
        i += 1

    flush_para()
    return blocks


# ---------------------------------------------------------------------------
# Vega-Lite -> VChart Whitelisted Builder + 4-Stage Degradation
# ---------------------------------------------------------------------------


def find_forbidden_chart_key(value: Any, current_path: str = "chart_spec") -> Optional[str]:
    if isinstance(value, list):
        for idx, item in enumerate(value):
            hit = find_forbidden_chart_key(item, f"{current_path}[{idx}]")
            if hit:
                return hit
        return None
    if isinstance(value, Mapping):
        for k, v in value.items():
            if str(k).lower() in FORBIDDEN_CHART_KEYS:
                return f"{current_path}.{k}"
            hit = find_forbidden_chart_key(v, f"{current_path}.{k}")
            if hit:
                return hit
    return None


@dataclass
class _ChartCandidate:
    container: list[CardJsonObject]
    element_index: int
    in_container: bool
    title: Optional[str]
    rows: list[dict[str, Any]]
    columns: list[str]
    stage: int = 0
    is_table: bool = False


def _build_safe_chart_fallback_list(
    rows: Sequence[Mapping[str, Any]],
    columns: Sequence[str],
    title: Optional[str] = None,
) -> CardJsonObject:
    safe_cols = list(columns)[:6]
    lines: list[str] = []
    if title:
        lines.append(f"**{title}**")
    for idx, row in enumerate(rows, 1):
        parts = [f"**{col}**：{'' if row.get(col) is None else row.get(col)}" for col in safe_cols]
        lines.append(f"{idx}. {' · '.join(parts)}")
    return {"tag": "markdown", "content": "\n".join(lines) or "（空图表数据）"}


def _build_safe_chart_fallback_table(
    rows: Sequence[Mapping[str, Any]],
    columns: Sequence[str],
) -> CardJsonObject:
    safe_cols = list(columns)[:8]
    col_defs = [{"name": f"c{idx}", "display_name": col, "data_type": "text"} for idx, col in enumerate(safe_cols)]
    mapped_rows = [
        {f"c{idx}": "" if row.get(col) is None else str(row.get(col)) for idx, col in enumerate(safe_cols)}
        for row in rows
    ]
    return {
        "tag": "table",
        "page_size": min(10, max(1, len(mapped_rows))),
        "row_height": "auto",
        "row_max_height": "300px",
        "header_style": {"text_align": "left", "background_style": "grey", "bold": True, "lines": 2},
        "columns": col_defs,
        "rows": mapped_rows,
    }


def _compile_vega_lite_block(
    raw_json: str,
    chart_index: int,
    diagnostics: list[dict[str, Any]],
    *,
    in_container: bool = False,
    fallback_renderer: Optional[Callable[[Sequence[Mapping[str, Any]], Sequence[str], Optional[str], bool], CardJsonObject]] = None,
) -> tuple[CardJsonObject, Optional[_ChartCandidate]]:
    if len(raw_json.encode("utf-8")) > CARD_OUTER_REQUEST_MAX_BYTES * 4:
        diagnostics.append(
            _diag(
                "warning",
                "CHART_SPEC_TOO_LARGE",
                f"vega-lite block #{chart_index + 1} exceeds 120 KB parse limit; degraded to text notice",
            )
        )
        return {"tag": "markdown", "content": "<font color='grey'>[图表数据超出预算上限，已省略]</font>"}, None

    try:
        parsed = json.loads(raw_json)
    except Exception:
        diagnostics.append(
            _diag("warning", "CHART_INVALID_JSON", f"vega-lite block #{chart_index + 1} is not valid JSON; kept as code block")
        )
        return {"tag": "markdown", "content": f"```json\n{raw_json}\n```"}, None

    if not isinstance(parsed, dict):
        diagnostics.append(
            _diag("warning", "CHART_INVALID_SPEC", f"vega-lite block #{chart_index + 1} must be a JSON object")
        )
        return {"tag": "markdown", "content": f"```json\n{raw_json}\n```"}, None

    forbidden = find_forbidden_chart_key(parsed)
    if forbidden:
        diagnostics.append(
            _diag(
                "warning",
                "CHART_FORBIDDEN_FIELD",
                f'vega-lite block #{chart_index + 1} contains disallowed field "{forbidden}"; degraded for safety',
            )
        )
        return {"tag": "markdown", "content": f"<font color='grey'>[图表包含受限字段 {forbidden}，已降级省略]</font>"}, None

    data_obj = parsed.get("data")
    raw_values = data_obj.get("values") if isinstance(data_obj, dict) else None
    if not isinstance(raw_values, list) or len(raw_values) == 0:
        diagnostics.append(
            _diag("warning", "CHART_MISSING_DATA", f"vega-lite block #{chart_index + 1} requires non-empty data.values")
        )
        return {"tag": "markdown", "content": "<font color='grey'>[图表缺少 data.values 数据，已省略]</font>"}, None

    if len(raw_values) > MAX_CHART_ROWS:
        diagnostics.append(
            _diag(
                "warning",
                "CHART_TOO_MANY_ROWS",
                f"vega-lite block #{chart_index + 1} has {len(raw_values)} rows (max {MAX_CHART_ROWS})",
            )
        )
        return {"tag": "markdown", "content": f"<font color='grey'>[图表超过 {MAX_CHART_ROWS} 行上限，已省略]</font>"}, None

    rows: list[dict[str, Any]] = []
    columns: list[str] = []
    col_seen: set[str] = set()
    for row in raw_values:
        if not isinstance(row, dict):
            continue
        clean_row: dict[str, Any] = {}
        for k, v in row.items():
            if v is None or isinstance(v, (str, int, float, bool)):
                clean_row[str(k)] = v
                if str(k) not in col_seen:
                    col_seen.add(str(k))
                    columns.append(str(k))
        rows.append(clean_row)

    if len(columns) == 0 or len(columns) > MAX_CHART_COLS:
        diagnostics.append(
            _diag(
                "warning",
                "CHART_INVALID_COLUMNS",
                f"vega-lite block #{chart_index + 1} has {len(columns)} columns (allowed 1-{MAX_CHART_COLS})",
            )
        )
        return {"tag": "markdown", "content": f"<font color='grey'>[图表列数超出限制（{len(columns)} 列），已省略]</font>"}, None

    raw_mark = parsed.get("mark")
    if isinstance(raw_mark, dict):
        mark_str = str(raw_mark.get("type") or "")
    elif isinstance(raw_mark, str):
        mark_str = raw_mark
    elif isinstance(parsed.get("type"), str):
        mark_str = parsed["type"]
    else:
        mark_str = ""

    mark_map = {
        "bar": "bar",
        "line": "line",
        "area": "area",
        "point": "scatter",
        "scatter": "scatter",
        "arc": "pie",
        "pie": "pie",
    }
    vchart_type = mark_map.get(mark_str.lower())
    raw_title = parsed.get("title")
    title: Optional[str] = None
    if isinstance(raw_title, str) and raw_title.strip():
        title = raw_title.strip()
    elif isinstance(raw_title, dict) and isinstance(raw_title.get("text"), str) and raw_title["text"].strip():
        title = raw_title["text"].strip()

    if not vchart_type:
        diagnostics.append(
            _diag(
                "warning",
                "CHART_UNSUPPORTED_MARK",
                f'vega-lite mark "{mark_str}" is not in whitelist (bar/line/area/point/arc); degraded to safe data table',
            )
        )
        if fallback_renderer is not None:
            fb = fallback_renderer(rows[:10], columns, title, in_container)
        else:
            fb = (
                _build_safe_chart_fallback_list(rows[:10], columns, title)
                if in_container
                else _build_safe_chart_fallback_table(rows[:10], columns)
            )
        return fb, None

    encoding = parsed.get("encoding") if isinstance(parsed.get("encoding"), dict) else {}

    def _enc_field(channel: str) -> Optional[str]:
        ch = encoding.get(channel)
        if isinstance(ch, dict) and isinstance(ch.get("field"), str) and ch["field"].strip():
            return ch["field"].strip()
        return None

    x_field = _enc_field("x") or (parsed.get("xField") if isinstance(parsed.get("xField"), str) else None) or columns[0]
    y_field = (
        _enc_field("y")
        or (parsed.get("yField") if isinstance(parsed.get("yField"), str) else None)
        or (columns[1] if len(columns) > 1 else columns[0])
    )
    color_field = _enc_field("color") or (
        parsed.get("seriesField") if isinstance(parsed.get("seriesField"), str) else None
    )
    theta_field = (
        _enc_field("theta")
        or (parsed.get("valueField") if isinstance(parsed.get("valueField"), str) else None)
        or y_field
    )

    if vchart_type == "pie":
        vchart_spec: dict[str, Any] = {
            "type": "pie",
            "data": [{"id": "id0", "values": rows}],
            "valueField": theta_field,
            "categoryField": color_field or x_field,
        }
    else:
        vchart_spec = {
            "type": vchart_type,
            "data": [{"id": "id0", "values": rows}],
            "xField": x_field,
            "yField": y_field,
        }
        if color_field:
            vchart_spec["seriesField"] = color_field
    if title:
        vchart_spec["title"] = {"visible": True, "text": title}

    element: CardJsonObject = {
        "tag": "chart",
        "aspect_ratio": "16:9",
        "preview": True,
        "chart_spec": vchart_spec,
    }
    candidate = _ChartCandidate(
        container=[],
        element_index=-1,
        in_container=in_container,
        title=title,
        rows=rows,
        columns=columns,
        stage=0,
    )
    return element, candidate


# ---------------------------------------------------------------------------
# Table Rendering & Collapsible Panel Builders
# ---------------------------------------------------------------------------


def _build_native_table_element(table: ParsedTable) -> CardJsonObject:
    col_names = [f"c{idx}" for idx in range(len(table.headers))]
    columns = [
        {"name": col_names[idx], "display_name": h or f"列 {idx + 1}", "data_type": "lark_md"}
        for idx, h in enumerate(table.headers)
    ]
    rows = [
        {col_names[idx]: (cells[idx] if idx < len(cells) else "") for idx in range(len(col_names))}
        for cells in table.rows
    ]
    return {
        "tag": "table",
        "page_size": min(10, max(1, len(rows))),
        "row_height": "auto",
        "row_max_height": "300px",
        "header_style": {"text_align": "left", "background_style": "grey", "bold": True, "lines": 2},
        "columns": columns,
        "rows": rows,
    }


def _degrade_table_to_numbered_list(table: ParsedTable) -> CardJsonObject:
    lines: list[str] = []
    for row_idx, cells in enumerate(table.rows, 1):
        parts: list[str] = []
        for col_idx, header in enumerate(table.headers):
            val = (cells[col_idx] if col_idx < len(cells) else "").strip()
            label = (header or f"列{col_idx + 1}").strip()
            parts.append(f"**{label}**：{val or '-'}")
        lines.append(f"{row_idx}. {' · '.join(parts)}")
    return {"tag": "markdown", "content": "\n".join(lines) or " | ".join(table.headers)}


def _degrade_table_to_plain_div(table: ParsedTable) -> CardJsonObject:
    lines = [" | ".join(table.headers)] + [" | ".join(r) for r in table.rows]
    return {"tag": "div", "text": {"tag": "plain_text", "content": "\n".join(lines)}}


def _build_collapsible_panel_element(title: str, inner_elements: list[CardJsonObject]) -> CardJsonObject:
    return {
        "tag": "collapsible_panel",
        "expanded": False,
        "background_color": "grey-50",
        "border": {"color": "grey-100", "corner_radius": "8px"},
        "header": {
            "title": {"tag": "plain_text", "content": title},
            "vertical_align": "center",
            "icon": {"tag": "standard_icon", "token": "down-small-ccm_outlined", "size": "16px 16px"},
            "icon_position": "right",
            "icon_expanded_angle": -180,
        },
        "vertical_spacing": "8px",
        "padding": "8px 12px 8px 12px",
        "elements": inner_elements,
    }


def _extract_structured_card_block(text: str) -> tuple[Optional[str], str]:
    m = _STRUCTURED_CARD_BLOCK_RE.search(text)
    if not m:
        return None, text
    stripped = f"{text[:m.start()]}\n{text[m.end():]}".strip()
    return m.group(1).strip(), stripped


# ---------------------------------------------------------------------------
# Layer 3: Budget, Element Count & Offline Validator
# ---------------------------------------------------------------------------


def measure_outer_card_request_bytes(card: Mapping[str, Any]) -> int:
    """按飞书真实外层请求体（含双层 JSON 转义 + receive_id + uuid）计算 UTF-8 字节数。"""
    envelope = json.dumps(
        {
            "receive_id": "oc_00000000000000000000000000000000",
            "msg_type": "interactive",
            "content": json.dumps(card, ensure_ascii=False, separators=(",", ":")),
            "uuid": "00000000-0000-0000-0000-000000000000",
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return len(envelope.encode("utf-8"))


def count_card_elements(card: Mapping[str, Any]) -> dict[str, int]:
    element_count = 0
    tables = 0
    charts = 0

    def walk(items: Any) -> None:
        nonlocal element_count, tables, charts
        if not isinstance(items, list):
            return
        for item in items:
            if not isinstance(item, Mapping):
                continue
            tag = item.get("tag") if isinstance(item.get("tag"), str) else ""
            if tag == "collapsible_panel":
                element_count += 3
                walk(item.get("elements"))
                continue
            element_count += 1
            if tag == "table":
                tables += 1
            elif tag == "chart":
                charts += 1
            if tag == "column_set" and isinstance(item.get("columns"), list):
                for col in item["columns"]:
                    if isinstance(col, Mapping):
                        walk(col.get("elements"))
            if isinstance(item.get("elements"), list):
                walk(item["elements"])

    body = card.get("body")
    if isinstance(body, Mapping):
        walk(body.get("elements"))
    if isinstance(card.get("elements"), list):
        walk(card.get("elements"))
    return {"element_count": element_count, "tables": tables, "charts": charts}


def lint_send_as_user_card(
    card: Mapping[str, Any],
    *,
    mode: str = "general",
    forbid_interactive_controls: bool = False,
) -> list[dict[str, Any]]:
    diagnostics: list[dict[str, Any]] = []

    if isinstance(card.get("elements"), list):
        diagnostics.append(
            _diag(
                "error",
                "SCHEMA_1_TOP_LEVEL_ELEMENTS",
                'Schema 2.0 forbids top-level "elements" (triggers Feishu 200861); place elements under "body.elements"',
                path="elements",
            )
        )

    cfg = card.get("config")
    if isinstance(cfg, Mapping) and "wide_screen_mode" in cfg:
        diagnostics.append(
            _diag(
                "error",
                "SCHEMA_1_WIDE_SCREEN_MODE",
                'Schema 2.0 deprecates "config.wide_screen_mode"; use "config.width_mode" instead',
                path="config.wide_screen_mode",
            )
        )

    def check_url(val: Any, url_path: str) -> None:
        if not isinstance(val, str):
            return
        if not is_valid_card_http_url(val):
            diagnostics.append(
                _diag(
                    "error",
                    "INVALID_CARD_URL",
                    "URL must be a plain http:// or https:// address (not a Markdown link or pseudo-protocol)",
                    path=url_path,
                )
            )

    def walk(node: Any, node_path: str, inside_opaque: bool = False, container_tag: Optional[str] = None) -> None:
        if isinstance(node, str):
            if not inside_opaque and re.search(r"<at\s+user_id\s*=", node, re.IGNORECASE):
                diagnostics.append(
                    _diag(
                        "warning",
                        "AT_TAG_USE_ID_IN_CARD",
                        'Interactive cards use "<at id=ou_xxx></at>", not "<at user_id=...>"',
                        path=node_path,
                    )
                )
            return
        if isinstance(node, list):
            for idx, item in enumerate(node):
                walk(item, f"{node_path}[{idx}]", inside_opaque, container_tag)
            return
        if not isinstance(node, Mapping):
            return

        tag = node.get("tag") if isinstance(node.get("tag"), str) else None

        if tag == "table" and container_tag:
            diagnostics.append(
                _diag(
                    "error",
                    "TABLE_NESTED_IN_CONTAINER",
                    f'Feishu Card JSON 2.0 forbids nesting tag "table" inside "{container_tag}" '
                    "(must be a direct child of body.elements)",
                    path=node_path,
                )
            )

        if tag == "action":
            diagnostics.append(
                _diag(
                    "error",
                    "SCHEMA_1_ACTION_TAG",
                    'Schema 2.0 forbids legacy tag "action" (triggers Feishu 200861); use "column_set" + "button" instead',
                    path=f"{node_path}.tag",
                )
            )

        if forbid_interactive_controls:
            if tag and tag in INTERACTIVE_TAGS:
                diagnostics.append(
                    _diag(
                        "error",
                        "FORBIDDEN_INTERACTIVE_CONTROL",
                        f'Interactive component "{tag}" is forbidden in {mode} mode',
                        path=node_path,
                    )
                )
            if "form_action_type" in node:
                diagnostics.append(
                    _diag(
                        "error",
                        "FORBIDDEN_INTERACTIVE_CONTROL",
                        f"Form action controls are forbidden in {mode} mode",
                        path=f"{node_path}.form_action_type",
                    )
                )
            if isinstance(node.get("behaviors"), list):
                for b_idx, beh in enumerate(node["behaviors"]):
                    if isinstance(beh, Mapping) and beh.get("type") == "callback":
                        diagnostics.append(
                            _diag(
                                "error",
                                "FORBIDDEN_CALLBACK_BEHAVIOR",
                                f"Callback button behaviors are forbidden in {mode} mode",
                                path=f"{node_path}.behaviors[{b_idx}]",
                            )
                        )

        if tag == "table":
            cols = node.get("columns") if isinstance(node.get("columns"), list) else []
            col_names = {str(c.get("name")) for c in cols if isinstance(c, Mapping) and isinstance(c.get("name"), str) and c.get("name")}
            rows = node.get("rows") if isinstance(node.get("rows"), list) else []
            for r_idx, row in enumerate(rows):
                if not isinstance(row, Mapping):
                    continue
                for key in row.keys():
                    if key not in col_names:
                        diagnostics.append(
                            _diag(
                                "error",
                                "TABLE_UNDECLARED_ROW_KEY",
                                f'Table row key "{key}" is not declared in columns (triggers Feishu 200914/200915)',
                                path=f"{node_path}.rows[{r_idx}].{key}",
                            )
                        )

        if tag == "chart":
            spec = node.get("chart_spec")
            if not isinstance(spec, Mapping):
                diagnostics.append(
                    _diag("error", "INVALID_CHART_SPEC", "chart component requires an object chart_spec", path=f"{node_path}.chart_spec")
                )
            else:
                forb = find_forbidden_chart_key(spec, f"{node_path}.chart_spec")
                if forb:
                    diagnostics.append(
                        _diag("error", "CHART_FORBIDDEN_FIELD", f'chart_spec contains disallowed field "{forb}"', path=forb)
                    )

        # URL checks on known URL fields outside opaque data
        if not inside_opaque:
            for url_key in ("url", "default_url", "pc_url", "ios_url", "android_url"):
                if url_key in node:
                    check_url(node[url_key], f"{node_path}.{url_key}")

        next_container = tag if (tag in TABLE_FORBIDDEN_CONTAINERS) else container_tag
        for k, v in node.items():
            child_opaque = inside_opaque or k in ("chart_spec", "value")
            walk(v, f"{node_path}.{k}", child_opaque, next_container)

    walk(card, "card")
    return diagnostics


def validate_send_as_user_card(
    card: Mapping[str, Any],
    *,
    mode: str = "general",
    forbid_interactive_controls: bool = False,
    max_bytes: int = CARD_OUTER_REQUEST_MAX_BYTES,
    reserve_bytes: int = 0,
    prior_diagnostics: Optional[Sequence[dict[str, Any]]] = None,
    degraded: bool = False,
) -> dict[str, Any]:
    diagnostics = list(prior_diagnostics or ())
    diagnostics.extend(
        lint_send_as_user_card(card, mode=mode, forbid_interactive_controls=forbid_interactive_controls)
    )
    outer_bytes = measure_outer_card_request_bytes(card)
    budget = max(1_000, max_bytes - reserve_bytes)
    fits = outer_bytes <= budget
    if not fits:
        diagnostics.append(
            _diag(
                "error",
                "CARD_EXCEEDS_BYTE_BUDGET",
                f"Outer card request is {outer_bytes} bytes, exceeding budget {budget} bytes (max {max_bytes})",
            )
        )
    counts = count_card_elements(card)
    if counts["element_count"] > CARD_MAX_ELEMENTS:
        diagnostics.append(
            _diag(
                "error",
                "CARD_EXCEEDS_ELEMENT_LIMIT",
                f"Card has {counts['element_count']} elements (max {CARD_MAX_ELEMENTS})",
            )
        )
    if counts["tables"] > GENERAL_MAX_TABLES:
        diagnostics.append(
            _diag(
                "warning",
                "CARD_TOO_MANY_TABLES",
                f"Card has {counts['tables']} native tables (Feishu max is {GENERAL_MAX_TABLES})",
            )
        )
    has_error = any(d.get("severity") == "error" for d in diagnostics)
    return {
        "valid": not has_error,
        "mode": mode,
        "bytes": outer_bytes,
        "max_bytes": max_bytes,
        "reserve_bytes": reserve_bytes,
        "fits": fits,
        "element_count": counts["element_count"],
        "max_elements": CARD_MAX_ELEMENTS,
        "tables": counts["tables"],
        "charts": counts["charts"],
        "degraded": degraded,
        "diagnostics": diagnostics,
        "card": dict(card),
    }


def compile_markdown_to_card(
    raw_markdown: str,
    *,
    mode: str = "general",
    layout: Optional[str] = None,
    title: Optional[str] = None,
    subtitle: Optional[str] = None,
    header_template: Optional[str] = None,
    footer: Optional[str] = None,
    buttons: Optional[Sequence[Mapping[str, Any]]] = None,
    allow_structured_card_block: bool = False,
    structured_card_validator: Optional[Callable[[Any], Optional[Mapping[str, Any]]]] = None,
    forbid_interactive_controls: bool = False,
    max_bytes: int = CARD_OUTER_REQUEST_MAX_BYTES,
    reserve_bytes: int = 0,
) -> dict[str, Any]:
    diagnostics: list[dict[str, Any]] = []
    degraded = False
    working_markdown = raw_markdown or ""

    # 1. Optional ```open-lark-card structured preset block
    if allow_structured_card_block:
        raw_json, stripped_text = _extract_structured_card_block(working_markdown)
        if raw_json is not None:
            structured_card: Optional[CardJsonObject] = None
            try:
                parsed = json.loads(raw_json)
                if structured_card_validator:
                    valid_preset = structured_card_validator(parsed)
                    if valid_preset is not None:
                        structured_card = build_send_as_user_card_preset(valid_preset)
                elif isinstance(parsed, Mapping) and isinstance(parsed.get("kind"), str):
                    structured_card = build_send_as_user_card_preset(parsed)
            except Exception as exc:
                diagnostics.append(
                    _diag(
                        "warning",
                        "STRUCTURED_CARD_FALLBACK",
                        f"Invalid open-lark-card block ({exc}); fell back to Markdown compiler",
                    )
                )

            if structured_card is not None:
                footer_el = build_footer_element(footer)
                if footer_el:
                    body = structured_card.get("body")
                    if isinstance(body, dict) and isinstance(body.get("elements"), list):
                        trimmed_footer = (footer or "").strip()
                        has_footer = any(
                            isinstance(el, Mapping)
                            and el.get("tag") == "markdown"
                            and isinstance(el.get("content"), str)
                            and trimmed_footer in el["content"]
                            for el in body["elements"]
                        )
                        if not has_footer:
                            body["elements"].extend([{"tag": "hr"}, footer_el])
                validated = validate_send_as_user_card(
                    structured_card,
                    mode=mode,
                    forbid_interactive_controls=forbid_interactive_controls,
                    max_bytes=max_bytes,
                    reserve_bytes=reserve_bytes,
                    prior_diagnostics=diagnostics,
                )
                if validated["valid"]:
                    return validated
                for d in validated["diagnostics"]:
                    if d.get("severity") == "error":
                        diagnostics.append({**d, "severity": "warning"})
                diagnostics.append(
                    _diag(
                        "warning",
                        "STRUCTURED_CARD_FALLBACK",
                        "open-lark-card block failed validation or policy; fell back to Markdown compiler",
                    )
                )
            elif not any(d.get("code") == "STRUCTURED_CARD_FALLBACK" for d in diagnostics):
                diagnostics.append(
                    _diag(
                        "warning",
                        "STRUCTURED_CARD_FALLBACK",
                        "open-lark-card block did not match a valid preset; fell back to Markdown compiler",
                    )
                )
            degraded = True
            working_markdown = stripped_text or raw_markdown

    # 2. Sanitize & 5 Feishu auto-repairs
    repaired_text, repair_diags = repair_card_markdown_pipeline(working_markdown, mode=mode, footer=footer)
    diagnostics.extend(repair_diags)
    blocks = parse_markdown_blocks(repaired_text)

    # 3. Semantic layout header (ONLY when layout or title is explicitly provided; stand-in stays headless!)
    header: Optional[CardJsonObject] = None
    consumed_first_heading = -1
    layout_meta = LAYOUT_META.get(layout) if layout else None
    if layout_meta or title:
        extracted_heading: Optional[str] = None
        if not title:
            for idx, blk in enumerate(blocks):
                if blk.kind == "heading" and blk.level <= 2:
                    extracted_heading = blk.text
                    consumed_first_heading = idx
                    break
                if blk.kind != "detail_marker":
                    break
        if title:
            header_title = title
        elif layout_meta and extracted_heading:
            header_title = f"{layout_meta['prefix']} · {extracted_heading}"
        else:
            header_title = extracted_heading or (layout_meta["prefix"] if layout_meta else "卡片")
        header = {
            "title": {"tag": "plain_text", "content": header_title},
            "template": header_template or (layout_meta["template"] if layout_meta else "blue"),
        }
        if subtitle:
            header["subtitle"] = {"tag": "plain_text", "content": subtitle}
        if layout_meta:
            header["text_tag_list"] = [
                {
                    "tag": "text_tag",
                    "text": {"tag": "plain_text", "content": layout_meta["tag"]},
                    "color": layout_meta["tag_color"],
                }
            ]

    # 4. Compile blocks into Schema 2.0 elements
    elements: list[CardJsonObject] = []
    chart_candidates: list[_ChartCandidate] = []
    promoted_headings = 0
    table_count = 0
    chart_count = 0

    fold_title: Optional[str] = None
    fold_level = 0
    fold_elements: list[CardJsonObject] = []

    def flush_fold() -> None:
        nonlocal fold_title, fold_level, fold_elements
        if fold_title is not None:
            if fold_elements:
                elements.append(_build_collapsible_panel_element(fold_title, fold_elements))
            fold_title = None
            fold_level = 0
            fold_elements = []

    def push_el(el: CardJsonObject, cand: Optional[_ChartCandidate] = None) -> None:
        if fold_title is not None:
            idx = len(fold_elements)
            fold_elements.append(el)
            if cand is not None:
                cand.container = fold_elements
                cand.element_index = idx
                cand.in_container = True
                chart_candidates.append(cand)
        else:
            idx = len(elements)
            elements.append(el)
            if cand is not None:
                cand.container = elements
                cand.element_index = idx
                cand.in_container = False
                chart_candidates.append(cand)

    def render_table(table: ParsedTable, inside_container: bool) -> CardJsonObject:
        nonlocal table_count, degraded
        if inside_container:
            degraded = True
            diagnostics.append(
                _diag(
                    "info",
                    "TABLE_DEGRADED_IN_CONTAINER",
                    "Table inside collapsible_panel degraded to numbered list (Feishu Card JSON 2.0 forbids nested native table)",
                )
            )
            return _degrade_table_to_numbered_list(table)
        col_count = len(table.headers)
        row_count = len(table.rows)
        if mode == "stand-in":
            if (
                table_count >= STAND_IN_MAX_TABLES
                or col_count > STAND_IN_MAX_TABLE_COLS
                or row_count == 0
                or row_count > STAND_IN_MAX_TABLE_ROWS
            ):
                degraded = True
                diagnostics.append(
                    _diag(
                        "info",
                        "TABLE_DEGRADED_TO_LIST",
                        f"Stand-in table ({col_count} cols, {row_count} rows, #{table_count + 1}) exceeded stand-in limits; converted to numbered list",
                    )
                )
                return _degrade_table_to_numbered_list(table)
            table_count += 1
            return _build_native_table_element(table)
        if table_count >= GENERAL_MAX_TABLES:
            degraded = True
            diagnostics.append(
                _diag(
                    "info",
                    "TABLE_LIMIT_DEGRADED",
                    f"Table #{table_count + 1} exceeded max {GENERAL_MAX_TABLES} native tables; degraded to plain_text div",
                )
            )
            return _degrade_table_to_plain_div(table)
        table_count += 1
        return _build_native_table_element(table)

    max_tables_limit = STAND_IN_MAX_TABLES if mode == "stand-in" else GENERAL_MAX_TABLES

    def render_chart_fallback(
        rows: Sequence[Mapping[str, Any]],
        columns: Sequence[str],
        chart_title: Optional[str],
        inside_container: bool,
        *,
        replacing_table: bool = False,
    ) -> tuple[CardJsonObject, bool]:
        nonlocal table_count
        effective_tables = table_count - (1 if replacing_table else 0)
        can_use_table = (
            (not inside_container)
            and effective_tables < max_tables_limit
            and len(rows) > 0
            and (
                mode != "stand-in"
                or (len(columns) <= STAND_IN_MAX_TABLE_COLS and len(rows) <= STAND_IN_MAX_TABLE_ROWS)
            )
        )
        if can_use_table:
            if not replacing_table:
                table_count += 1
            return _build_safe_chart_fallback_table(rows, columns), True
        if replacing_table:
            table_count = max(0, table_count - 1)
        return _build_safe_chart_fallback_list(rows, columns, chart_title), False

    for idx, blk in enumerate(blocks):
        if idx == consumed_first_heading:
            continue
        if blk.kind == "detail_marker":
            flush_fold()
            fold_title = "展开详细信息"
            fold_level = 0
            continue
        if blk.kind == "heading":
            if fold_title is not None:
                exits_by_level = fold_level > 0 and blk.level <= fold_level
                exits_by_kw = bool(EXIT_FOLD_HEADING_RE.match(blk.text))
                if exits_by_level or exits_by_kw:
                    flush_fold()
            if fold_title is None and blk.level <= 3 and DETAIL_HEADING_RE.match(blk.text):
                fold_title = blk.text
                fold_level = blk.level
                continue
            if fold_title is None and blk.level <= 2 and promoted_headings < MAX_PROMOTED_HEADINGS:
                promoted_headings += 1
                push_el({"tag": "markdown", "text_size": "heading-2", "content": blk.text})
            else:
                push_el({"tag": "markdown", "content": f"**{blk.text}**"})
            continue
        if blk.kind == "hr":
            push_el({"tag": "hr"})
            continue
        if blk.kind == "table" and blk.table is not None:
            push_el(render_table(blk.table, inside_container=(fold_title is not None)))
            continue
        if blk.kind == "code":
            if blk.lang == "vega-lite":
                if chart_count >= MAX_CARD_CHARTS:
                    degraded = True
                    diagnostics.append(
                        _diag(
                            "warning",
                            "CHART_LIMIT_DEGRADED",
                            f"Chart #{chart_count + 1} exceeded max {MAX_CARD_CHARTS} charts per card; degraded to notice",
                        )
                    )
                    push_el({"tag": "markdown", "content": "<font color='grey'>[图表数量超过单卡上限，已省略]</font>"})
                else:
                    el, cand = _compile_vega_lite_block(
                        blk.content,
                        chart_count,
                        diagnostics,
                        in_container=(fold_title is not None),
                        fallback_renderer=lambda r, c, t, ic: render_chart_fallback(r, c, t, ic)[0],
                    )
                    if cand is not None:
                        chart_count += 1
                        push_el(el, cand)
                    else:
                        degraded = True
                        push_el(el)
                continue
            fence_hdr = f"```{blk.lang}" if blk.lang else "```"
            push_el({"tag": "markdown", "content": f"{fence_hdr}\n{blk.content}\n```"})
            continue
        push_el({"tag": "markdown", "content": blk.content})

    flush_fold()

    if not elements:
        elements.append({"tag": "markdown", "content": repaired_text or title or "（无内容）"})

    btn_row = None if forbid_interactive_controls else build_button_row(buttons)
    if btn_row:
        elements.append(btn_row)

    footer_el = build_footer_element(footer)
    if footer_el:
        elements.extend([{"tag": "hr"}, footer_el])

    def build_card_obj() -> CardJsonObject:
        c: CardJsonObject = {
            "schema": "2.0",
            "config": {"update_multi": True, "width_mode": "fill"},
        }
        if header:
            c["header"] = header
        c["body"] = {"direction": "vertical", "vertical_spacing": "10px", "elements": elements}
        return c

    # 5. 4-level chart budget degradation
    budget_bytes = max(1_000, max_bytes - reserve_bytes)
    card = build_card_obj()
    while chart_candidates and measure_outer_card_request_bytes(card) > budget_bytes:
        pick: Optional[_ChartCandidate] = None
        pick_size = -1
        for cand in chart_candidates:
            if cand.stage >= 3 or cand.element_index < 0:
                continue
            sz = len(json.dumps(cand.container[cand.element_index], ensure_ascii=False).encode("utf-8"))
            if sz > pick_size:
                pick_size = sz
                pick = cand
        if pick is None:
            break
        pick.stage += 1
        degraded = True
        if pick.stage == 1:
            fb_el, used_table = render_chart_fallback(
                pick.rows[:50],
                pick.columns,
                pick.title,
                pick.in_container,
                replacing_table=pick.is_table,
            )
            pick.is_table = used_table
            pick.container[pick.element_index] = fb_el
            diagnostics.append(
                _diag(
                    "warning",
                    "CHART_DEGRADED_STAGE_1",
                    "Chart exceeded 30 KB budget; degraded to 50-row fallback (Stage 1)",
                )
            )
        elif pick.stage == 2:
            fb_el, used_table = render_chart_fallback(
                pick.rows[:10],
                pick.columns,
                pick.title,
                pick.in_container,
                replacing_table=pick.is_table,
            )
            pick.is_table = used_table
            pick.container[pick.element_index] = fb_el
            diagnostics.append(
                _diag(
                    "warning",
                    "CHART_DEGRADED_STAGE_2",
                    "Chart still exceeded 30 KB budget; degraded to 10-row fallback (Stage 2)",
                )
            )
        else:
            if pick.is_table:
                table_count = max(0, table_count - 1)
                pick.is_table = False
            label = f"图表「{pick.title}」" if pick.title else "图表"
            pick.container[pick.element_index] = {
                "tag": "markdown",
                "content": f"<font color='grey'>[{label}因超出 30 KB 预算已降级省略]</font>",
            }
            diagnostics.append(
                _diag(
                    "warning",
                    "CHART_DEGRADED_STAGE_3",
                    "Chart still exceeded 30 KB budget; degraded to text notice (Stage 3)",
                )
            )
        card = build_card_obj()

    return validate_send_as_user_card(
        card,
        mode=mode,
        forbid_interactive_controls=forbid_interactive_controls,
        max_bytes=max_bytes,
        reserve_bytes=reserve_bytes,
        prior_diagnostics=diagnostics,
        degraded=degraded,
    )


# ---------------------------------------------------------------------------
# Stand-in Card Echo Fingerprint (anti-self-reply loop)
# ---------------------------------------------------------------------------


def _normalize_fingerprint_fragment(raw: str) -> str:
    s = re.sub(r"</?font\b[^>]*>", "", raw, flags=re.IGNORECASE)
    s = re.sub(r"<br\s*/?>", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"^[ \t]*`{3,}[^\n]*$", "", s, flags=re.MULTILINE)
    s = re.sub(r"!\[([^\]\n]*)\]\([^)\n]*\)", r"\1", s)
    s = re.sub(r"\[([^\]\n]*)\]\([^)\n]*\)", r"\1", s)
    s = re.sub(r"^[ \t]{0,3}#{1,6}[ \t]+", "", s, flags=re.MULTILINE)
    s = re.sub(r"^[ \t]*(?:>[ \t]*)+", "", s, flags=re.MULTILINE)
    s = re.sub(r"^[ \t]*(?:[-*+•]|\d+[.)])[ \t]+", "", s, flags=re.MULTILINE)
    s = re.sub(r"\*\*|__|~~|`|\*", "", s)
    return re.sub(r"\s+", " ", s).strip()


def extract_stand_in_card_fingerprint_text(node: Any) -> str:
    """递归抽取卡片正文与表格文本，跳过不透明 chart 节点，消除发送前后与飞书回显结构差异。"""
    parts: list[str] = []

    def collect(value: Any, depth: int) -> None:
        if not value or depth > 40:
            return
        if isinstance(value, str):
            clean = _normalize_fingerprint_fragment(value)
            if clean:
                parts.append(clean)
            return
        if isinstance(value, list):
            for item in value:
                collect(item, depth + 1)
            return
        if isinstance(value, Mapping):
            # 跳过不透明 chart 节点，防止纯图表或 chart_spec 投影差异导致指纹错配
            if value.get("tag") == "chart":
                return
            for key in ("content", "display_name", "displayName"):
                if isinstance(value.get(key), str):
                    collect(value[key], depth + 1)
            if isinstance(value.get("text"), (str, Mapping)):
                collect(value["text"], depth + 1)
            for key in (
                "card",
                "user_dsl",
                "data",
                "metadata",
                "panels",
                "title",
                "subtitle",
                "header",
                "body",
                "elements",
                "children",
                "fields",
                "items",
                "columns",
            ):
                if value.get(key):
                    collect(value[key], depth + 1)
            rows = value.get("rows")
            if isinstance(rows, list):
                col_order: list[str] = []
                raw_cols = value.get("columns")
                if isinstance(raw_cols, list):
                    for col in raw_cols:
                        if isinstance(col, Mapping) and isinstance(col.get("name"), str):
                            col_order.append(col["name"])
                for row in rows:
                    if isinstance(row, Mapping):
                        seen_keys: set[str] = set()
                        for col_name in col_order:
                            if col_name in row:
                                seen_keys.add(col_name)
                                collect(row[col_name], depth + 1)
                        for k in sorted(str(rk) for rk in row.keys() if str(rk) not in seen_keys):
                            collect(row[k], depth + 1)
                    else:
                        collect(row, depth + 1)

    collect(node, 0)
    return re.sub(r"\s+", " ", " ".join(parts)).strip()


def compute_stand_in_card_fingerprint(
    *,
    text: Optional[str] = None,
    card: Optional[Mapping[str, Any]] = None,
) -> Optional[str]:
    """计算替身卡片内容 SHA-256 指纹；纯图表无尾注等空正文卡片返回 None，绝不写入空串哈希！"""
    if card is not None:
        raw = extract_stand_in_card_fingerprint_text(card)
    elif text is not None:
        raw = _normalize_fingerprint_fragment(text)
    else:
        raw = ""
    normalized = re.sub(r"\s+", "", raw).lower()[:4_000]
    if not normalized:
        return None
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()
