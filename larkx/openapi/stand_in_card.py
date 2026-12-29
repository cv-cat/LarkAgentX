"""无头极简个人替身卡构建（对齐 botmux）与围栏感知长纯文本折叠。"""
from __future__ import annotations

import re
from typing import Any, Mapping, Optional

import requests
from pydantic import TypeAdapter

from .builders import CardJsonObject
from .harness import (
    CARD_OUTER_REQUEST_MAX_BYTES,
    compile_markdown_to_card,
    compute_stand_in_card_fingerprint,
    extract_stand_in_card_fingerprint_text,
)
from .schemas import SendAsUserCardPreset
from .transport import UserOpenApiError

COLLAPSE_THRESHOLD_CHARS = 550
FIRST_PARAGRAPH_MAX_CHARS = 360
FENCED_LEAD_MAX_CHARS = 480
SENTENCE_SPLIT_MIN_CHARS = 140
SENTENCE_SPLIT_MAX_CHARS = 320
SUMMARY_HARD_CLIP_CHARS = 320

_CJK_RE = re.compile(r"[\u3400-\u9fff]")
_EXPLICIT_FOLD_SIGNAL_RE = re.compile(
    r"(?:<!--\s*detail\s*-->|"
    r"^[ \t]{0,3}#{1,3}[ \t]+(?:(?:明细|详情|证据|过程|详细排查|详细过程|排查详情|原始日志|变更明细|附录)|(?:Details?|Evidence|Appendix)\b)|"
    r"^[ \t]{0,3}`{3,}(?:vega-lite|open-lark-card)\b|"
    r"\|[^\n]+\|\n[ \t]*\|?[ \t]*:?-{1,}:?)",
    re.IGNORECASE | re.MULTILINE,
)
_PRESET_ADAPTER = TypeAdapter(SendAsUserCardPreset)

UNCERTAIN_UPSTREAM_CODES = frozenset({-1, 2200, 230049, 500, 502, 503, 504})


def _fold_title_for_answer(text: str) -> str:
    return "详情" if _CJK_RE.search(text) else "Details"


def _scan_fences_and_paragraph_breaks(
    text: str,
) -> tuple[list[tuple[int, int, bool]], list[tuple[int, int]]]:
    fence_ranges: list[tuple[int, int, bool]] = []
    paragraph_breaks: list[tuple[int, int]] = []
    active_fence: Optional[tuple[str, int, int]] = None  # (char, len, start)
    blank_run_start: Optional[int] = None
    pos = 0
    n = len(text)

    while pos <= n:
        nl = text.find("\n", pos)
        line_end = n if nl == -1 else nl
        line = text[pos:line_end]
        next_pos = n + 1 if nl == -1 else nl + 1

        if active_fence is not None:
            close_m = re.match(r"^[ \t]*(`{3,}|~{3,})[ \t]*$", line)
            if close_m and close_m.group(1)[0] == active_fence[0] and len(close_m.group(1)) >= active_fence[1]:
                fence_ranges.append((active_fence[2], line_end if nl == -1 else next_pos, True))
                active_fence = None
        else:
            open_m = re.match(r"^[ \t]*(`{3,}|~{3,})(.*)$", line)
            is_valid_open = bool(open_m) and (open_m.group(1)[0] == "~" or "`" not in open_m.group(2))
            if is_valid_open and open_m is not None:
                if blank_run_start is not None:
                    paragraph_breaks.append((blank_run_start, pos))
                    blank_run_start = None
                active_fence = (open_m.group(1)[0], len(open_m.group(1)), pos)
            elif re.match(r"^[ \t]*$", line):
                if blank_run_start is None and pos > 0:
                    blank_run_start = pos - 1
            elif blank_run_start is not None:
                paragraph_breaks.append((blank_run_start, pos))
                blank_run_start = None

        if nl == -1:
            break
        pos = next_pos

    if active_fence is not None:
        fence_ranges.append((active_fence[2], n, False))

    return fence_ranges, paragraph_breaks


def _is_inside_fence(index: int, fence_ranges: list[tuple[int, int, bool]]) -> bool:
    return any(start <= index < end for start, end, _ in fence_ranges)


def _find_sentence_boundary(
    text: str,
    min_idx: int,
    max_idx: int,
    fence_ranges: list[tuple[int, int, bool]],
) -> int:
    slice_end = min(len(text), max_idx)
    for i in range(slice_end - 1, min_idx - 1, -1):
        if _is_inside_fence(i, fence_ranges):
            continue
        ch = text[i]
        if ch in "。！？":
            if not _is_inside_fence(i + 1, fence_ranges):
                return i + 1
        if ch in ".!?" and (i + 1 >= len(text) or text[i + 1].isspace()):
            if not _is_inside_fence(i + 1, fence_ranges):
                return i + 1
    return -1


def prepare_long_plain_answer_for_folding(answer: str) -> str:
    """长纯文本（>550 字）围栏感知自动折叠：多段零重复首段，单段按句末切分，绝不腰斩含空行围栏代码块。"""
    trimmed = (answer or "").strip()
    if len(trimmed) <= COLLAPSE_THRESHOLD_CHARS or _EXPLICIT_FOLD_SIGNAL_RE.search(trimmed):
        return trimmed

    heading = _fold_title_for_answer(trimmed)
    fence_ranges, paragraph_breaks = _scan_fences_and_paragraph_breaks(trimmed)

    # 1. 多段时优先在围栏外段落分隔处切分，折叠区只放第 2 段起，零重复首段
    for brk_start, brk_end in paragraph_breaks:
        lead = trimmed[:brk_start].strip()
        rest = trimmed[brk_end:].strip()
        if not lead or not rest:
            continue
        if len(lead) <= FIRST_PARAGRAPH_MAX_CHARS:
            return f"{lead}\n\n## {heading}\n\n{rest}"
        lead_has_closed_early_fence = any(
            closed and start < FIRST_PARAGRAPH_MAX_CHARS and end <= brk_start
            for start, end, closed in fence_ranges
        )
        if lead_has_closed_early_fence and len(lead) <= FENCED_LEAD_MAX_CHARS:
            return f"{lead}\n\n## {heading}\n\n{rest}"
        break

    # 2. 单段退化：在围栏外按句末标点切分，零重复首段
    boundary = _find_sentence_boundary(trimmed, SENTENCE_SPLIT_MIN_CHARS, SENTENCE_SPLIT_MAX_CHARS, fence_ranges)
    if 0 < boundary < len(trimmed):
        lead = trimmed[:boundary].strip()
        rest = trimmed[boundary:].strip()
        if lead and rest:
            return f"{lead}\n\n## {heading}\n\n{rest}"

    # 3. 硬切分兜底：绝不在围栏内部或跨未闭合围栏切分
    clip_end = min(len(trimmed), SUMMARY_HARD_CLIP_CHARS)
    crosses_or_unclosed = any(
        (start < clip_end < end) or ((not closed) and start < clip_end)
        for start, end, closed in fence_ranges
    )
    if crosses_or_unclosed:
        return trimmed

    summary = f"{trimmed[:SUMMARY_HARD_CLIP_CHARS].rstrip()}…"
    return f"{summary}\n\n## {heading}\n\n{trimmed}"


def build_stand_in_progress_card(
    *,
    stage: Optional[str] = None,
    footer: Optional[str] = None,
) -> CardJsonObject:
    """极简无头个人进度卡（对齐 botmux：无 header、无彩色横幅、无徽章，仅低调灰字 + 可选尾注）。"""
    status_line = (stage or "").strip() or "正在整理回复…"
    elements: list[CardJsonObject] = [
        {"tag": "markdown", "content": f"<font color='grey'>⏳ {status_line}</font>"},
    ]
    trimmed_footer = (footer or "").strip()
    if trimmed_footer:
        elements.extend([
            {"tag": "hr"},
            {"tag": "markdown", "content": f"<font color='grey'>{trimmed_footer}</font>", "text_size": "notation"},
        ])
    return {
        "schema": "2.0",
        "config": {"update_multi": True, "width_mode": "fill"},
        "body": {
            "direction": "vertical",
            "vertical_spacing": "8px",
            "elements": elements,
        },
    }


def _validate_structured_preset(raw: Any) -> Optional[Mapping[str, Any]]:
    try:
        model = _PRESET_ADAPTER.validate_python(raw)
        return model.model_dump(exclude_none=True)
    except Exception:
        return None


def build_stand_in_final_card(
    *,
    answer: str,
    footer: Optional[str] = None,
    allow_structured_card_block: bool = False,
    forbid_interactive_controls: bool = True,
) -> Optional[CardJsonObject]:
    """严格无头（header is None）个人替身终卡，对齐 botmux 体验。"""
    prepared = prepare_long_plain_answer_for_folding(answer)
    compiled = compile_markdown_to_card(
        prepared,
        mode="stand-in",
        footer=(footer.strip() if isinstance(footer, str) and footer.strip() else None),
        buttons=[],
        allow_structured_card_block=allow_structured_card_block,
        structured_card_validator=_validate_structured_preset,
        forbid_interactive_controls=forbid_interactive_controls,
        max_bytes=CARD_OUTER_REQUEST_MAX_BYTES,
        reserve_bytes=0,
    )
    if not compiled["valid"] or not compiled["fits"] or not compiled.get("card"):
        return None
    card = compiled["card"]
    # 双重护栏：替身个人卡严格无 header
    card.pop("header", None)
    return card


def is_uncertain_card_delivery_error(error: BaseException) -> bool:
    """判断 OpenAPI 发卡失败是否处于结果不确定态（超时/网络/408/5xx/非 JSON/2200/230049），不确定态严禁切原生重发。"""
    if isinstance(error, (TimeoutError, OSError, requests.RequestException)):
        return True
    if getattr(error, "uncertain", False) is True:
        return True
    err_code = getattr(error, "code", None)
    upstream_code = getattr(error, "upstream_code", None)
    upstream_http_status = getattr(error, "upstream_http_status", None)
    if err_code in ("USER_OPEN_API_INVALID_RESPONSE", "USER_OPEN_API_ERROR"):
        return True
    if isinstance(upstream_http_status, int) and (upstream_http_status >= 500 or upstream_http_status == 408):
        return True
    if isinstance(upstream_code, int) and upstream_code in UNCERTAIN_UPSTREAM_CODES:
        return True
    if isinstance(error, UserOpenApiError):
        if error.error_code == "USER_OPEN_API_INVALID_RESPONSE":
            return True
        if error.code in UNCERTAIN_UPSTREAM_CODES:
            return True
        if error.http_status is not None and (error.http_status >= 500 or error.http_status == 408):
            return True
        return False
    return False


__all__ = [
    "build_stand_in_final_card",
    "build_stand_in_progress_card",
    "compute_stand_in_card_fingerprint",
    "extract_stand_in_card_fingerprint_text",
    "is_uncertain_card_delivery_error",
    "prepare_long_plain_answer_for_folding",
]
