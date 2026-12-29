"""飞书 Card JSON 2.0 7 种预设构造器与 30 KB 序列化校验器。"""
from __future__ import annotations

import copy
import json
from typing import Any, Mapping, Optional, Sequence

from .schemas import CARD_HTTP_URL_ERROR_MESSAGE, is_valid_card_http_url

USER_OPEN_API_CARD_MAX_BYTES = 30 * 1024

CardJsonObject = dict[str, Any]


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


def _build_config_style(header: Optional[Mapping[str, Any]]) -> Optional[CardJsonObject]:
    if not header:
        return None
    custom_theme = _get(header, "custom_theme", "customTheme")
    if not isinstance(custom_theme, Mapping):
        return None
    color: CardJsonObject = {}
    bg = custom_theme.get("background")
    if isinstance(bg, Mapping):
        color["header_bg"] = {
            "light_mode": str(_get(bg, "light_color", "lightColor")),
            "dark_mode": str(_get(bg, "dark_color", "darkColor")),
        }
    title_c = custom_theme.get("title")
    if isinstance(title_c, Mapping):
        color["header_title"] = {
            "light_mode": str(_get(title_c, "light_color", "lightColor")),
            "dark_mode": str(_get(title_c, "dark_color", "darkColor")),
        }
    return {"color": color} if color else None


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
    cb_val = _get(button, "callback_value", "callbackValue")
    if isinstance(cb_val, Mapping):
        behaviors.append({"type": "callback", "value": dict(cb_val)})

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


def _build_overflow(options: Sequence[Mapping[str, Any]]) -> CardJsonObject:
    out_opts: list[CardJsonObject] = []
    for idx, opt in enumerate(options):
        entry: CardJsonObject = {
            "text": {"tag": "plain_text", "content": str(opt["label"])},
        }
        if opt.get("value") is not None:
            entry["value"] = str(opt["value"])
        multi_url = _get(opt, "multi_url", "multiUrl")
        if isinstance(multi_url, Mapping):
            entry["multi_url"] = _to_multi_url(multi_url, f"overflow[{idx}].multi_url")
        elif opt.get("url"):
            entry["url"] = _assert_http_url(opt["url"], f"overflow[{idx}].url")
        out_opts.append(entry)
    return {"tag": "overflow", "options": out_opts}


def build_button_row(
    buttons: Optional[Sequence[Mapping[str, Any]]] = None,
    overflow: Optional[Sequence[Mapping[str, Any]]] = None,
) -> Optional[CardJsonObject]:
    columns: list[CardJsonObject] = []
    for btn in buttons or ():
        columns.append({"tag": "column", "width": "auto", "elements": [_build_button(btn)]})
    if overflow:
        columns.append({"tag": "column", "width": "auto", "elements": [_build_overflow(overflow)]})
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
            "icon": {
                "tag": "standard_icon",
                "token": "down-small-ccm_outlined",
                "size": "16px 16px",
            },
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
    card_link: Optional[Mapping[str, Any]] = None,
    config_extra: Optional[Mapping[str, Any]] = None,
) -> CardJsonObject:
    built_header = _build_header(header)
    style = _build_config_style(header)
    config: CardJsonObject = {"update_multi": True, "width_mode": "fill"}
    if style:
        config["style"] = style
    if config_extra:
        config.update(config_extra)
    card: CardJsonObject = {"schema": "2.0", "config": config}
    if card_link:
        card["card_link"] = _to_multi_url(card_link, "card_link")
    if built_header:
        card["header"] = built_header
    card["body"] = {
        "direction": "vertical",
        "vertical_spacing": "10px",
        "elements": elements,
    }
    return card


def build_report_card(inp: Mapping[str, Any]) -> CardJsonObject:
    elements: list[CardJsonObject] = []
    if isinstance(inp.get("summary"), str) and inp["summary"].strip():
        elements.append({"tag": "markdown", "content": inp["summary"]})
    for section in inp.get("sections") or ():
        if isinstance(section, str) and section.strip():
            elements.append({"tag": "markdown", "content": section})
    cols = inp.get("columns")
    if cols:
        col_items: list[CardJsonObject] = []
        for col in cols:
            c_obj: CardJsonObject = {
                "tag": "column",
                "width": str(col.get("width") or "weighted"),
                "weight": int(col["weight"]) if col.get("weight") is not None else 1,
                "elements": [{"tag": "markdown", "content": str(col["markdown"])}],
            }
            v_align = _get(col, "vertical_align", "verticalAlign")
            if v_align:
                c_obj["vertical_align"] = str(v_align)
            col_items.append(c_obj)
        elements.append({
            "tag": "column_set",
            "flex_mode": "none",
            "horizontal_spacing": "12px",
            "columns": col_items,
        })
    for person in inp.get("persons") or ():
        elements.append({
            "tag": "person",
            "user_id": str(_get(person, "user_id", "userId")),
            "show_avatar": bool(_get(person, "show_avatar", "showAvatar", default=True)),
            "show_name": bool(_get(person, "show_name", "showName", default=True)),
            "size": str(person.get("size") or "small"),
        })
    person_list = _get(inp, "person_list", "personList")
    if isinstance(person_list, Mapping):
        user_ids = _get(person_list, "user_ids", "userIds") or ()
        if user_ids:
            pl_obj: CardJsonObject = {
                "tag": "person_list",
                "persons": [{"id": str(uid)} for uid in user_ids],
                "show_avatar": bool(_get(person_list, "show_avatar", "showAvatar", default=True)),
                "show_name": bool(_get(person_list, "show_name", "showName", default=True)),
                "size": str(person_list.get("size") or "small"),
            }
            max_num = _get(person_list, "max_num", "maxNum")
            if max_num is not None:
                pl_obj["max_num"] = int(max_num)
            elements.append(pl_obj)
    img_comb = _get(inp, "image_combination", "imageCombination")
    if isinstance(img_comb, Mapping):
        img_keys = _get(img_comb, "img_keys", "imgKeys") or ()
        if img_keys:
            ic_obj: CardJsonObject = {
                "tag": "img_combination",
                "combination_mode": str(img_comb["mode"]),
                "img_list": [{"img_key": str(k)} for k in img_keys],
            }
            cr = _get(img_comb, "corner_radius", "cornerRadius")
            if cr:
                ic_obj["corner_radius"] = str(cr)
            elements.append(ic_obj)
    audio = inp.get("audio")
    if isinstance(audio, Mapping):
        elements.append({
            "tag": "audio",
            "file_key": str(_get(audio, "file_key", "fileKey")),
            "audio_id": str(_get(audio, "audio_id", "audioId", default="audio_1")),
            "show_time": bool(_get(audio, "show_time", "showTime", default=True)),
            "style": str(audio.get("style") or "normal"),
        })
    btn_row = build_button_row(inp.get("buttons"))
    if btn_row:
        elements.append(btn_row)
    footer_el = build_footer_element(inp.get("footer"))
    if footer_el:
        elements.extend([{"tag": "hr"}, footer_el])
    if not elements:
        header = inp.get("header") or {}
        elements.append({"tag": "markdown", "content": str(header.get("title") or "Report")})
    return _wrap_schema2_card(
        header=inp.get("header"),
        elements=elements,
        card_link=_get(inp, "card_link", "cardLink"),
    )


def build_chart_card(inp: Mapping[str, Any]) -> CardJsonObject:
    chart_spec = _get(inp, "chart_spec", "chartSpec")
    if (
        not isinstance(chart_spec, Mapping)
        or not isinstance(chart_spec.get("type"), str)
        or not chart_spec["type"].strip()
    ):
        raise CardValidationError(
            "USER_OPEN_API_INVALID_CHART",
            "chart_spec must be a valid VChart object with a non-empty string 'type' field",
        )
    elements: list[CardJsonObject] = []
    if isinstance(inp.get("summary"), str) and inp["summary"].strip():
        elements.append({"tag": "markdown", "content": inp["summary"]})
    chart_el: CardJsonObject = {
        "tag": "chart",
        "aspect_ratio": str(_get(inp, "aspect_ratio", "aspectRatio", default="16:9")),
        "preview": bool(inp.get("preview", True)),
        "chart_spec": dict(chart_spec),
    }
    color_theme = _get(inp, "color_theme", "colorTheme")
    if color_theme:
        chart_el["color_theme"] = str(color_theme)
    if inp.get("height"):
        chart_el["height"] = str(inp["height"])
    elements.append(chart_el)
    btn_row = build_button_row(inp.get("buttons"))
    if btn_row:
        elements.append(btn_row)
    footer_el = build_footer_element(inp.get("footer"))
    if footer_el:
        elements.extend([{"tag": "hr"}, footer_el])
    return _wrap_schema2_card(header=inp.get("header"), elements=elements)


def build_table_card(inp: Mapping[str, Any]) -> CardJsonObject:
    columns = inp.get("columns") or []
    rows = inp.get("rows") or []
    if not columns:
        raise CardValidationError("USER_OPEN_API_INVALID_TABLE", "table card requires at least one column")
    declared: set[str] = set()
    col_defs: list[CardJsonObject] = []
    for col in columns:
        name = str(col.get("name") or "")
        if not name.strip():
            raise CardValidationError("USER_OPEN_API_INVALID_TABLE", "table column name must be non-empty")
        if name in declared:
            raise CardValidationError("USER_OPEN_API_INVALID_TABLE", f'duplicate table column name: "{name}"')
        declared.add(name)
        c_def: CardJsonObject = {
            "name": name,
            "display_name": str(_get(col, "display_name", "displayName", default=name)),
            "data_type": str(_get(col, "data_type", "dataType", default="text")),
        }
        if col.get("width"):
            c_def["width"] = str(col["width"])
        h_align = _get(col, "horizontal_align", "horizontalAlign")
        if h_align:
            c_def["horizontal_align"] = str(h_align)
        v_align = _get(col, "vertical_align", "verticalAlign")
        if v_align:
            c_def["vertical_align"] = str(v_align)
        col_defs.append(c_def)

    for row_idx, row in enumerate(rows):
        if not isinstance(row, Mapping):
            raise CardValidationError("USER_OPEN_API_INVALID_TABLE", f"table row {row_idx} must be an object")
        for key in row.keys():
            if key not in declared:
                raise CardValidationError(
                    "USER_OPEN_API_INVALID_TABLE",
                    f'table row {row_idx} contains undeclared field "{key}"; '
                    "declare it in columns to avoid Feishu 200914/200915 errors",
                )

    elements: list[CardJsonObject] = []
    if isinstance(inp.get("summary"), str) and inp["summary"].strip():
        elements.append({"tag": "markdown", "content": inp["summary"]})

    raw_rh = _get(inp, "row_height", "rowHeight")
    normalized_rh = "middle" if raw_rh == "medium" else (str(raw_rh) if raw_rh else "low")
    h_style = _get(inp, "header_style", "headerStyle") or {}
    page_size = _get(inp, "page_size", "pageSize")
    elements.append({
        "tag": "table",
        "page_size": int(page_size) if page_size is not None else min(max(len(rows), 1), 10),
        "row_height": normalized_rh,
        "header_style": {
            "text_align": str(_get(h_style, "text_align", "textAlign", default="left")),
            "background_style": str(_get(h_style, "background_style", "backgroundStyle", default="grey")),
            "bold": bool(h_style.get("bold", True)),
        },
        "columns": col_defs,
        "rows": [dict(r) for r in rows],
    })
    btn_row = build_button_row(inp.get("buttons"))
    if btn_row:
        elements.append(btn_row)
    footer_el = build_footer_element(inp.get("footer"))
    if footer_el:
        elements.extend([{"tag": "hr"}, footer_el])
    return _wrap_schema2_card(header=inp.get("header"), elements=elements)


def build_collapsible_card(inp: Mapping[str, Any]) -> CardJsonObject:
    elements: list[CardJsonObject] = [{"tag": "markdown", "content": str(inp["summary"])}]
    for panel in inp.get("panels") or ():
        elements.append(_build_collapsible_panel(panel))
    btn_row = build_button_row(inp.get("buttons"), inp.get("overflow"))
    if btn_row:
        elements.append(btn_row)
    footer_el = build_footer_element(inp.get("footer"))
    if footer_el:
        elements.extend([{"tag": "hr"}, footer_el])
    return _wrap_schema2_card(
        header=inp.get("header"),
        elements=elements,
        card_link=_get(inp, "card_link", "cardLink"),
    )


def build_action_card(inp: Mapping[str, Any]) -> CardJsonObject:
    elements: list[CardJsonObject] = [{"tag": "markdown", "content": str(inp["markdown"])}]
    btn_row = build_button_row(inp.get("buttons"), inp.get("overflow"))
    if btn_row:
        elements.append(btn_row)
    footer_el = build_footer_element(inp.get("footer"))
    if footer_el:
        elements.extend([{"tag": "hr"}, footer_el])
    return _wrap_schema2_card(
        header=inp.get("header"),
        elements=elements,
        card_link=_get(inp, "card_link", "cardLink"),
    )


def _build_form_field(field: Mapping[str, Any]) -> CardJsonObject:
    ftype = str(field["type"])
    name = str(field["name"])
    if ftype == "input":
        rows = field.get("rows")
        el: CardJsonObject = {
            "tag": "input",
            "name": name,
            "required": bool(field.get("required", False)),
        }
        if field.get("label"):
            el["label"] = {"tag": "plain_text", "content": str(field["label"])}
        if field.get("placeholder"):
            el["placeholder"] = {"tag": "plain_text", "content": str(field["placeholder"])}
        default_val = _get(field, "default_value", "defaultValue")
        if default_val is not None:
            el["default_value"] = str(default_val)
        max_len = _get(field, "max_length", "maxLength")
        if max_len is not None:
            el["max_length"] = int(max_len)
        if rows is not None and int(rows) > 1:
            el["input_type"] = "multiline_text"
            el["rows"] = int(rows)
        return el
    if ftype in ("select_static", "multi_select_static"):
        el = {
            "tag": ftype,
            "name": name,
            "required": bool(field.get("required", False)),
            "options": [
                {"text": {"tag": "plain_text", "content": str(o["text"])}, "value": str(o["value"])}
                for o in (field.get("options") or ())
            ],
        }
        if field.get("placeholder"):
            el["placeholder"] = {"tag": "plain_text", "content": str(field["placeholder"])}
        init_opt = _get(field, "initial_option", "initialOption")
        if init_opt is not None:
            el["initial_option"] = str(init_opt)
        init_opts = _get(field, "initial_options", "initialOptions")
        if init_opts is not None:
            el["initial_options"] = [str(x) for x in init_opts]
        return el
    if ftype in ("select_person", "multi_select_person"):
        el = {
            "tag": ftype,
            "name": name,
            "required": bool(field.get("required", False)),
        }
        if field.get("placeholder"):
            el["placeholder"] = {"tag": "plain_text", "content": str(field["placeholder"])}
        if field.get("options"):
            el["options"] = [{"value": str(o["value"])} for o in field["options"]]
        return el
    if ftype in ("date_picker", "picker_time", "picker_datetime"):
        el = {
            "tag": ftype,
            "name": name,
            "required": bool(field.get("required", False)),
        }
        if field.get("placeholder"):
            el["placeholder"] = {"tag": "plain_text", "content": str(field["placeholder"])}
        init_val = _get(field, "initial_value", "initialValue")
        if init_val:
            key = {
                "date_picker": "initial_date",
                "picker_time": "initial_time",
                "picker_datetime": "initial_datetime",
            }[ftype]
            el[key] = str(init_val)
        return el
    if ftype == "checker":
        return {
            "tag": "checker",
            "name": name,
            "checked": bool(field.get("checked", False)),
            "text": {"tag": "plain_text", "content": str(field["label"])},
        }
    raise CardValidationError("USER_OPEN_API_INVALID_CARD", f"unsupported form field type: {ftype}")


def build_form_card(inp: Mapping[str, Any]) -> CardJsonObject:
    elements: list[CardJsonObject] = []
    if isinstance(inp.get("summary"), str) and inp["summary"].strip():
        elements.append({"tag": "markdown", "content": inp["summary"]})
    form_elements: list[CardJsonObject] = [
        _build_form_field(f) for f in (inp.get("fields") or ())
    ]
    submit_btn: CardJsonObject = {
        "tag": "button",
        "name": "submit_btn",
        "text": {"tag": "plain_text", "content": str(_get(inp, "submit_label", "submitLabel", default="提交"))},
        "type": "primary",
        "form_action_type": "submit",
    }
    submit_val = _get(inp, "submit_value", "submitValue")
    if isinstance(submit_val, Mapping):
        submit_btn["behaviors"] = [{"type": "callback", "value": dict(submit_val)}]
    action_cols: list[CardJsonObject] = [
        {"tag": "column", "width": "auto", "elements": [submit_btn]}
    ]
    cancel_label = _get(inp, "cancel_label", "cancelLabel")
    if cancel_label:
        cancel_btn: CardJsonObject = {
            "tag": "button",
            "name": "cancel_btn",
            "text": {"tag": "plain_text", "content": str(cancel_label)},
            "type": "default",
            "form_action_type": "reset",
        }
        cancel_val = _get(inp, "cancel_value", "cancelValue")
        if isinstance(cancel_val, Mapping):
            cancel_btn["behaviors"] = [{"type": "callback", "value": dict(cancel_val)}]
        action_cols.append({"tag": "column", "width": "auto", "elements": [cancel_btn]})
    form_elements.append({
        "tag": "column_set",
        "flex_mode": "none",
        "horizontal_spacing": "8px",
        "columns": action_cols,
    })
    elements.append({
        "tag": "form",
        "name": str(_get(inp, "form_name", "formName")),
        "direction": "vertical",
        "vertical_spacing": "8px",
        "elements": form_elements,
    })
    extra_buttons = _get(inp, "extra_buttons", "extraButtons")
    btn_row = build_button_row(extra_buttons)
    if btn_row:
        elements.append(btn_row)
    footer_el = build_footer_element(inp.get("footer"))
    if footer_el:
        elements.extend([{"tag": "hr"}, footer_el])
    return _wrap_schema2_card(header=inp.get("header"), elements=elements)


_PROGRESS_STATUS_META = {
    "running": ("blue", "进行中", "blue"),
    "done": ("green", "已完成", "green"),
    "failed": ("red", "失败", "red"),
}
_STEP_ICONS = {"pending": "⚪", "running": "🔵", "done": "✅", "failed": "❌"}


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
        lines: list[str] = []
        for s in steps:
            icon = _STEP_ICONS.get(str(s.get("status") or "pending"), "⚪")
            detail = f" — {s['detail']}" if s.get("detail") else ""
            lines.append(f"{icon} **{s['label']}**{detail}")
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
    builders = {
        "report": build_report_card,
        "chart": build_chart_card,
        "table": build_table_card,
        "collapsible": build_collapsible_card,
        "action": build_action_card,
        "form": build_form_card,
        "progress": build_progress_card,
    }
    fn = builders.get(kind)
    if fn is None:
        raise CardValidationError("USER_OPEN_API_INVALID_CARD", f'unknown card preset kind: "{kind}"')
    return fn(preset)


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
