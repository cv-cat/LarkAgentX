"""用户态 OpenAPI HTTP 传输层（严禁 3xx 重定向、严苛校验 HTTP 200 JSON 对象与显式数字 code）。"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Callable, Optional, Sequence
from urllib.parse import quote, urlencode

import requests

from .config import redact_secrets

REQUEST_TIMEOUT_SECONDS = 30.0
_JSON_CT = "application/json; charset=utf-8"


class UserOpenApiError(Exception):
    def __init__(
        self, *, action: str, code: int, msg: str,
        log_id: Optional[str] = None, http_status: Optional[int] = None, error_code: Optional[str] = None,
    ):
        suffix = f" (logId={log_id})" if log_id else ""
        super().__init__(f"{action} failed: code {code}, {msg}{suffix}")
        self.action, self.code, self.msg = action, code, msg
        self.log_id, self.http_status, self.error_code = log_id, http_status, error_code


@dataclass
class OpenApiResponseEnvelope:
    code: int
    msg: str
    data: dict[str, Any]
    log_id: Optional[str] = None


def _bearer_headers(token: str, *, json_content: bool = False) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}"}
    if json_content:
        headers["Content-Type"] = _JSON_CT
    return headers


def _extract_error_msg(parsed: dict[str, Any], default: str) -> str:
    for key in ("msg", "error_description", "error"):
        val = parsed.get(key)
        if isinstance(val, str):
            return val
    return default


class UserOpenApiTransport:
    """严苛校验 HTTP 200 JSON 对象与显式数字 code 的飞书 OpenAPI 传输层。"""

    def __init__(
        self,
        *,
        session: Optional[requests.Session] = None,
        request_fn: Optional[Callable[..., Any]] = None,
        timeout: float = REQUEST_TIMEOUT_SECONDS,
    ):
        self._session = session or requests.Session()
        self._request_fn = request_fn or self._session.request
        self._timeout = timeout

    def _request_json(
        self, action: str, method: str, url: str, *,
        headers: Optional[dict[str, str]] = None, json_body: Optional[dict[str, Any]] = None,
        secrets: Sequence[str] = (),
    ) -> OpenApiResponseEnvelope:
        try:
            resp = self._request_fn(method, url, headers=headers, json=json_body, timeout=self._timeout, allow_redirects=False)
        except UserOpenApiError:
            raise
        except Exception as exc:
            raise UserOpenApiError(action=action, code=-1, msg=redact_secrets(str(exc), secrets)[:500]) from exc

        resp_headers = getattr(resp, "headers", None) or {}
        log_id = resp_headers.get("x-tt-logid") or resp_headers.get("X-Tt-Logid") or None
        status_code = int(getattr(resp, "status_code", 0) or 0)
        if 300 <= status_code < 400:
            raise UserOpenApiError(
                action=action, code=status_code, msg=f"HTTP {status_code} redirect rejected",
                log_id=log_id, http_status=status_code, error_code="USER_OPEN_API_REDIRECT_REJECTED",
            )

        text = getattr(resp, "text", "") or ""
        parsed: Any = None
        valid_json_obj = False
        if text.strip():
            try:
                parsed = json.loads(text)
                valid_json_obj = isinstance(parsed, dict)
            except Exception:
                valid_json_obj = False

        if 400 <= status_code < 500 and status_code != 408:
            raw_code = parsed.get("code") if valid_json_obj else None
            has_num_code = isinstance(raw_code, int) and not isinstance(raw_code, bool)
            if valid_json_obj:
                raw_msg = _extract_error_msg(parsed, getattr(resp, "reason", None) or f"HTTP {status_code} request failed")
            else:
                ctype = str(resp_headers.get("content-type") or resp_headers.get("Content-Type") or "")
                reason = getattr(resp, "reason", None) or "request failed"
                raw_msg = f"HTTP {status_code} {reason}" + (f" ({ctype.split(';', 1)[0]})" if ctype else "")
            raise UserOpenApiError(
                action=action, code=raw_code if has_num_code else status_code,
                msg=redact_secrets(raw_msg, secrets)[:500], log_id=log_id,
                http_status=status_code, error_code="USER_OPEN_API_HTTP_ERROR",
            )

        if not valid_json_obj:
            ctype = str(resp_headers.get("content-type") or resp_headers.get("Content-Type") or "")
            hint = f"non-JSON response (HTTP {status_code}, {ctype.split(';', 1)[0]})" if ctype else f"non-JSON or empty response (HTTP {status_code})"
            raise UserOpenApiError(
                action=action, code=-1 if status_code == 200 else status_code,
                msg=redact_secrets(hint, secrets)[:500], log_id=log_id,
                http_status=status_code, error_code="USER_OPEN_API_INVALID_RESPONSE",
            )

        raw_code = parsed.get("code")
        if not isinstance(raw_code, int) or isinstance(raw_code, bool):
            err_msg = _extract_error_msg(parsed, f"JSON response missing numeric code (HTTP {status_code})")
            raise UserOpenApiError(
                action=action, code=-1 if status_code == 200 else status_code,
                msg=redact_secrets(err_msg, secrets)[:500], log_id=log_id,
                http_status=status_code, error_code="USER_OPEN_API_INVALID_RESPONSE",
            )

        clean_msg = redact_secrets(_extract_error_msg(parsed, getattr(resp, "reason", None) or "request failed"), secrets)[:500]
        if status_code != 200:
            if status_code < 400:
                raise UserOpenApiError(
                    action=action, code=-1, msg=f"unexpected HTTP {status_code} response: {clean_msg}",
                    log_id=log_id, http_status=status_code, error_code="USER_OPEN_API_INVALID_RESPONSE",
                )
            raise UserOpenApiError(action=action, code=raw_code, msg=clean_msg, log_id=log_id, http_status=status_code)
        if raw_code != 0:
            raise UserOpenApiError(action=action, code=raw_code, msg=clean_msg, log_id=log_id, http_status=status_code)

        data_obj = parsed.get("data") if isinstance(parsed.get("data"), dict) else parsed
        return OpenApiResponseEnvelope(code=raw_code, msg=clean_msg, data=data_obj, log_id=log_id)

    def get_user_info(self, base_url: str, uat: str, secrets: Sequence[str] = ()) -> OpenApiResponseEnvelope:
        return self._request_json(
            "get user info", "GET", f"{base_url}/open-apis/authen/v1/user_info",
            headers=_bearer_headers(uat), secrets=secrets,
        )

    def get_tenant_access_token(self, base_url: str, app_id: str, app_secret: str, secrets: Sequence[str] = ()) -> dict[str, Any]:
        env = self._request_json(
            "get tenant access token", "POST", f"{base_url}/open-apis/auth/v3/tenant_access_token/internal",
            headers={"Content-Type": _JSON_CT}, json_body={"app_id": app_id, "app_secret": app_secret}, secrets=secrets,
        )
        token = env.data.get("tenant_access_token")
        if not isinstance(token, str) or not token.strip():
            raise UserOpenApiError(
                action="get tenant access token", code=-1, msg="Feishu returned no tenant_access_token",
                log_id=env.log_id, error_code="USER_OPEN_API_INVALID_RESPONSE",
            )
        expire = env.data.get("expire")
        expire_seconds = int(expire) if isinstance(expire, (int, float)) and not isinstance(expire, bool) else 7200
        return {"tenant_access_token": token.strip(), "expire_seconds": expire_seconds, "log_id": env.log_id}

    def refresh_user_access_token(
        self, base_url: str, *, app_id: str, app_secret: str, refresh_token: str, secrets: Sequence[str] = (),
    ) -> dict[str, Any]:
        env = self._request_json(
            "refresh user access token", "POST", f"{base_url}/open-apis/authen/v2/oauth/token",
            headers={"Content-Type": _JSON_CT},
            json_body={"grant_type": "refresh_token", "client_id": app_id, "client_secret": app_secret, "refresh_token": refresh_token},
            secrets=secrets,
        )
        access_token = env.data.get("access_token")
        if not isinstance(access_token, str) or not access_token.strip():
            raise UserOpenApiError(
                action="refresh user access token", code=-1, msg="refresh token response contained no access_token",
                log_id=env.log_id, error_code="USER_OPEN_API_INVALID_RESPONSE",
            )
        raw_exp = env.data.get("expires_in")
        return {
            "access_token": access_token.strip(),
            "refresh_token": env.data.get("refresh_token") if isinstance(env.data.get("refresh_token"), str) else None,
            "expires_in": int(raw_exp) if isinstance(raw_exp, (int, float)) and not isinstance(raw_exp, bool) else None,
            "log_id": env.log_id,
        }

    def send_message(
        self, base_url: str, uat: str, *, receive_id_type: str, receive_id: str,
        msg_type: str, content: str, uuid_str: Optional[str] = None, secrets: Sequence[str] = (),
    ) -> OpenApiResponseEnvelope:
        body: dict[str, Any] = {"receive_id": receive_id, "msg_type": msg_type, "content": content}
        if uuid_str:
            body["uuid"] = uuid_str
        return self._request_json(
            "send message as user", "POST",
            f"{base_url}/open-apis/im/v1/messages?receive_id_type={quote(receive_id_type, safe='')}",
            headers=_bearer_headers(uat, json_content=True), json_body=body, secrets=secrets,
        )

    def reply_message(
        self, base_url: str, uat: str, message_id: str, *, msg_type: str, content: str,
        reply_in_thread: Optional[bool] = None, uuid_str: Optional[str] = None, secrets: Sequence[str] = (),
    ) -> OpenApiResponseEnvelope:
        body: dict[str, Any] = {"msg_type": msg_type, "content": content}
        if reply_in_thread is not None:
            body["reply_in_thread"] = bool(reply_in_thread)
        if uuid_str:
            body["uuid"] = uuid_str
        return self._request_json(
            "reply message as user", "POST", f"{base_url}/open-apis/im/v1/messages/{quote(message_id, safe='')}/reply",
            headers=_bearer_headers(uat, json_content=True), json_body=body, secrets=secrets,
        )

    def patch_message(self, base_url: str, uat: str, message_id: str, content: str, secrets: Sequence[str] = ()) -> OpenApiResponseEnvelope:
        return self._request_json(
            "patch card message as user", "PATCH", f"{base_url}/open-apis/im/v1/messages/{quote(message_id, safe='')}",
            headers=_bearer_headers(uat, json_content=True), json_body={"content": content}, secrets=secrets,
        )

    def delete_message(self, base_url: str, uat: str, message_id: str, secrets: Sequence[str] = ()) -> OpenApiResponseEnvelope:
        return self._request_json(
            "recall message as user", "DELETE", f"{base_url}/open-apis/im/v1/messages/{quote(message_id, safe='')}",
            headers=_bearer_headers(uat), secrets=secrets,
        )

    def list_messages(
        self, base_url: str, token: str, *, container_id_type: str, container_id: str,
        start_time: Optional[str] = None, end_time: Optional[str] = None,
        sort_type: Optional[str] = None, page_size: int = 20, page_token: Optional[str] = None,
        secrets: Sequence[str] = (),
    ) -> OpenApiResponseEnvelope:
        query: dict[str, str] = {
            "container_id_type": container_id_type, "container_id": container_id,
            "page_size": str(max(1, min(50, int(page_size)))),
        }
        # 飞书协议硬规则：仅 container_id_type=chat 允许传 start_time/end_time，thread 严禁传！
        if container_id_type == "chat":
            if start_time is not None:
                query["start_time"] = str(start_time)
            if end_time is not None:
                query["end_time"] = str(end_time)
        if sort_type:
            query["sort_type"] = sort_type
        if page_token:
            query["page_token"] = page_token
        return self._request_json(
            "list messages as user", "GET", f"{base_url}/open-apis/im/v1/messages?{urlencode(query)}",
            headers=_bearer_headers(token), secrets=secrets,
        )
