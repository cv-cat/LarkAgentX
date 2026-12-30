"""飞书 Card JSON 2.0 进度卡预设、共享安全组件基元与 30 KB 序列化校验器。"""
from __future__ import annotations

import copy
import json
from typing import Any, Mapping, Optional, Sequence

from .schemas import CARD_HTTP_URL_ERROR_MESSAGE, is_valid_card_http_url

USER_OPEN_API_CARD_MAX_BYTES = 30 * 1024

CardJsonObject = dict[str, Any]

_PROGRESS_STATUS_META = {
    "running": ("blue", "进行中", "blue"),
    "done": ("green", "已完成", "green"),
    "failed": ("red", "失败", "red"),
}
_STEP_ICONS = {"pending": "⚪", "running": "🔵", "done": "✅", "failed": "❌"}


class CardValidationError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _get(d: Mapping[str, Any], *keys: str, default: Any = None) -> Any:
    for key in keys:
        if key in d and d[key] is not None:
            return d[key]
    return default


def _assert_http_url(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not is_valid_card_http_url(value):
        raise CardValidationError(
            "USER_OPEN_API_INVALID_CARD",
            f"{field_name}: {CARD_HTTP_URL_ERROR_MESSAGE}",
        )
    return value


def _to_multi_url(link: Mapping[str, Any], field_prefix: str = "multi_url") -> dict[str, str]:
    url = _assert_http_url(_get(link, "url"), f"{field_prefix}.url")
    pc_raw = _get(link, "pc_url", "pcUrl")
    ios_raw = _get(link, "ios_url", "iosUrl")
    android_raw = _get(link, "android_url", "androidUrl")
    return {
        "url": url,
        "pc_url": _assert_http_url(pc_raw, f"{field_prefix}.pc_url") if pc_raw else url,
        "ios_url": _assert_http_url(ios_raw, f"{field_prefix}.ios_url") if ios_raw else url,
        "android_url": _assert_http_url(android_raw, f"{field_prefix}.android_url") if android_raw else url,
    }


def _build_header(header: Optional[Mapping[str, Any]]) -> Optional[CardJsonObject]:
    if not header:
        return None
    result: CardJsonObject = {
        "title": {"tag": "plain_text", "content": str(header["title"])},
    }
    if header.get("subtitle"):
        result["subtitle"] = {"tag": "plain_text", "content": str(header["subtitle"])}
    if header.get("template"):
        result["template"] = str(header["template"])
    text_tags = _get(header, "text_tags", "textTags")
    if isinstance(text_tags, Sequence) and len(text_tags) > 0:
        tags_out: list[CardJsonObject] = []
        for tag in list(text_tags)[:3]:
            entry: CardJsonObject = {
                "tag": "text_tag",
                "text": {"tag": "plain_text", "content": str(tag["text"])},
            }
            if tag.get("color"):
                entry["color"] = str(tag["color"])
            tags_out.append(entry)
        result["text_tag_list"] = tags_out
    return result


def _build_button(button: Mapping[str, Any]) -> CardJsonObject:
    behaviors: list[CardJsonObject] = []
    multi_url = _get(button, "multi_url", "multiUrl")
    url = button.get("url")
    if isinstance(multi_url, Mapping):
        resolved = _to_multi_url(multi_url, "buttons[].multi_url")
        behaviors.append({
            "type": "open_url",
            "default_url": resolved["url"],
            "pc_url": resolved["pc_url"],
            "ios_url": resolved["ios_url"],
            "android_url": resolved["android_url"],
        })
    elif url:
        safe = _assert_http_url(url, "buttons[].url")
        behaviors.append({
            "type": "open_url",
            "default_url": safe,
            "pc_url": safe,
            "ios_url": safe,
            "android_url": safe,
        })
    out: CardJsonObject = {
        "tag": "button",
        "text": {"tag": "plain_text", "content": str(button["label"])},
        "type": str(button.get("type") or "default"),
    }
    if button.get("size"):
        out["size"] = str(button["size"])
    if behaviors:
        out["behaviors"] = behaviors
    confirm = button.get("confirm")
    if isinstance(confirm, Mapping):
        out["confirm"] = {
            "title": {"tag": "plain_text", "content": str(confirm["title"])},
            "text": {"tag": "plain_text", "content": str(confirm["text"])},
        }
    return out


def build_button_row(buttons: Optional[Sequence[Mapping[str, Any]]] = None) -> Optional[CardJsonObject]:
    columns = [{"tag": "column", "width": "auto", "elements": [_build_button(btn)]} for btn in (buttons or ())]
    if not columns:
        return None
    return {
        "tag": "column_set",
        "flex_mode": "none",
        "horizontal_spacing": "8px",
        "columns": columns,
    }


def _build_collapsible_panel(panel: Mapping[str, Any]) -> CardJsonObject:
    out: CardJsonObject = {
        "tag": "collapsible_panel",
        "expanded": bool(panel.get("expanded", False)),
        "header": {
            "title": {"tag": "plain_text", "content": str(panel["title"])},
            "vertical_align": "center",
            "icon": {"tag": "standard_icon", "token": "down-small-ccm_outlined", "size": "16px 16px"},
            "icon_position": "right",
            "icon_expanded_angle": -180,
        },
        "vertical_spacing": "8px",
        "padding": "8px 12px 8px 12px",
        "elements": [{"tag": "markdown", "content": str(panel["markdown"])}],
    }
    if panel.get("bordered") is not False:
        out["border"] = {"color": "grey", "corner_radius": "5px"}
    return out


def build_footer_element(footer: Optional[str]) -> Optional[CardJsonObject]:
    if not footer or not footer.strip():
        return None
    return {
        "tag": "markdown",
        "content": f"<font color='grey'>{footer.strip()}</font>",
        "text_size": "notation",
    }


def _wrap_schema2_card(
    *,
    header: Optional[Mapping[str, Any]] = None,
    elements: list[CardJsonObject],
) -> CardJsonObject:
    card: CardJsonObject = {
        "schema": "2.0",
        "config": {"update_multi": True, "width_mode": "fill"},
    }
    built_header = _build_header(header)
    if built_header:
        card["header"] = built_header
    card["body"] = {
        "direction": "vertical",
        "vertical_spacing": "10px",
        "elements": elements,
    }
    return card


def build_progress_card(inp: Mapping[str, Any]) -> CardJsonObject:
    status = str(inp.get("status") or "running")
    template, tag_text, tag_color = _PROGRESS_STATUS_META.get(status, _PROGRESS_STATUS_META["running"])
    header: CardJsonObject = {
        "title": str(inp["title"]),
        "template": template,
        "text_tags": [{"text": tag_text, "color": tag_color}],
    }
    if inp.get("subtitle"):
        header["subtitle"] = str(inp["subtitle"])

    elements: list[CardJsonObject] = []
    if isinstance(inp.get("summary"), str) and inp["summary"].strip():
        elements.append({"tag": "markdown", "content": inp["summary"]})
    steps = inp.get("steps") or ()
    if steps:
        lines = [
            f"{_STEP_ICONS.get(str(s.get('status') or 'pending'), '⚪')} **{s['label']}**"
            + (f" — {s['detail']}" if s.get("detail") else "")
            for s in steps
        ]
        elements.append({"tag": "markdown", "content": "\n".join(lines)})
    for panel in inp.get("details") or ():
        elements.append(_build_collapsible_panel(panel))
    btn_row = build_button_row(inp.get("buttons"))
    if btn_row:
        elements.append(btn_row)
    footer_el = build_footer_element(inp.get("footer"))
    if footer_el:
        elements.extend([{"tag": "hr"}, footer_el])
    if not elements:
        elements.append({"tag": "markdown", "content": str(inp["title"])})
    return _wrap_schema2_card(header=header, elements=elements)


def build_send_as_user_card_preset(preset: Mapping[str, Any]) -> CardJsonObject:
    kind = str(preset.get("kind") or "")
    if kind == "progress":
        return build_progress_card(preset)
    raise CardValidationError("USER_OPEN_API_INVALID_CARD", f'unsupported card preset kind: "{kind}" (only "progress" is supported; use markdown or raw card JSON)')


def serialize_and_validate_card(
    card: Mapping[str, Any],
    *,
    ensure_update_multi: bool = True,
) -> tuple[str, int]:
    """序列化卡片并自动补齐 config.update_multi=True，严格校验 <= 30 KB。"""
    if not isinstance(card, Mapping):
        raise CardValidationError("USER_OPEN_API_INVALID_CARD", "card must be a JSON object")
    cloned = copy.deepcopy(dict(card))
    if ensure_update_multi and cloned.get("type") not in ("template", "card"):
        cfg = cloned.get("config")
        if not isinstance(cfg, dict):
            cfg = {}
            cloned["config"] = cfg
        if "update_multi" not in cfg:
            cfg["update_multi"] = True
    serialized = json.dumps(cloned, ensure_ascii=False, separators=(",", ":"))
    size = len(serialized.encode("utf-8"))
    if size > USER_OPEN_API_CARD_MAX_BYTES:
        raise CardValidationError(
            "USER_OPEN_API_CARD_TOO_LARGE",
            f"card JSON is {size} bytes, exceeding Feishu 30 KB ({USER_OPEN_API_CARD_MAX_BYTES} bytes) limit",
        )
    return serialized, size
