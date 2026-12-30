"""用户态 OpenAPI 内部共享工具：0o600 原子 JSON 落盘与不确定投递错误判定。"""
from __future__ import annotations

import json
import os
import uuid
from pathlib import Path
from typing import Any

import requests

from ..locks import ensure_private_dir

UNCERTAIN_UPSTREAM_CODES = frozenset({-1, 2200, 230049, 500, 502, 503, 504})


def write_json_atomic_0600(file_path: Path, data: Any) -> None:
    """原子写入 JSON 并强制 0o600 权限（调用方负责跨进程 FileLock）。"""
    ensure_private_dir(file_path.parent)
    tmp_path = file_path.parent / f"{file_path.stem}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        try:
            os.fchmod(fd, 0o600)
        except (AttributeError, OSError):
            pass
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    os.replace(str(tmp_path), str(file_path))
    try:
        os.chmod(str(file_path), 0o600)
    except OSError:
        pass


def is_uncertain_card_delivery_error(error: BaseException) -> bool:
    """判断 OpenAPI 发卡失败是否处于结果不确定态（超时/网络/408/5xx/非 JSON/2200/230049），不确定态严禁切原生重发。"""
    if isinstance(error, (TimeoutError, OSError, requests.RequestException)):
        return True
    http_status = getattr(error, "upstream_http_status", None)
    if http_status is None:
        http_status = getattr(error, "http_status", None)
    if isinstance(http_status, int) and not isinstance(http_status, bool):
        if 400 <= http_status < 500 and http_status != 408:
            return False
        if http_status >= 500 or http_status == 408:
            return True
    if getattr(error, "uncertain", False) is True:
        return True
    err_code = getattr(error, "error_code", None) or getattr(error, "code", None)
    if err_code in ("USER_OPEN_API_INVALID_RESPONSE", "USER_OPEN_API_ERROR"):
        return True
    upstream_code = getattr(error, "upstream_code", None)
    if upstream_code is None:
        raw_code = getattr(error, "code", None)
        if isinstance(raw_code, int) and not isinstance(raw_code, bool):
            upstream_code = raw_code
    if isinstance(upstream_code, int) and not isinstance(upstream_code, bool) and upstream_code in UNCERTAIN_UPSTREAM_CODES:
        return True
    return False
