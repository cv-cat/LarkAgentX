"""无头极简个人替身卡构建（对齐 botmux）与围栏感知长纯文本折叠。"""
from __future__ import annotations

import re
from typing import Optional

from ._shared import UNCERTAIN_UPSTREAM_CODES, is_uncertain_card_delivery_error
from .builders import CardJsonObject
from .harness import CARD_OUTER_REQUEST_MAX_BYTES, compile_markdown_to_card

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
    r"^[ \t]{0,3}`{3,}vega-lite\b|"
    r"\|[^\n]+\|\n[ \t]*\|?[ \t]*:?-{1,}:?)",
    re.IGNORECASE | re.MULTILINE,
)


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
            if open_m and (open_m.group(1)[0] == "~" or "`" not in open_m.group(2)):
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
        if ch in "。！？" or (ch in ".!?" and (i + 1 >= len(text) or text[i + 1].isspace())):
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

    boundary = _find_sentence_boundary(trimmed, SENTENCE_SPLIT_MIN_CHARS, SENTENCE_SPLIT_MAX_CHARS, fence_ranges)
    if 0 < boundary < len(trimmed):
        lead = trimmed[:boundary].strip()
        rest = trimmed[boundary:].strip()
        if lead and rest:
            return f"{lead}\n\n## {heading}\n\n{rest}"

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


def build_stand_in_final_card(
    *,
    answer: str,
    footer: Optional[str] = None,
    forbid_interactive_controls: bool = True,
) -> Optional[CardJsonObject]:
    """严格无头（header is None）个人替身终卡，对齐 botmux 体验。"""
    prepared = prepare_long_plain_answer_for_folding(answer)
    compiled = compile_markdown_to_card(
        prepared,
        mode="stand-in",
        footer=(footer.strip() if isinstance(footer, str) and footer.strip() else None),
        buttons=[],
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


__all__ = [
    "UNCERTAIN_UPSTREAM_CODES",
    "build_stand_in_final_card",
    "build_stand_in_progress_card",
    "is_uncertain_card_delivery_error",
    "prepare_long_plain_answer_for_folding",
]
