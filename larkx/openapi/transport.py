"""用户态 OpenAPI HTTP 传输层与卡片动作网关回执解析。"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Optional, Sequence
from urllib.parse import quote, urlencode

import requests

from .config import redact_secrets

REQUEST_TIMEOUT_SECONDS = 30.0
CARD_ACTION_TOAST_ACCEPTED_CODE = 100


class UserOpenApiError(Exception):
    def __init__(
        self,
        *,
        action: str,
        code: int,
        msg: str,
        log_id: Optional[str] = None,
        http_status: Optional[int] = None,
        error_code: Optional[str] = None,
    ):
        suffix = f" (logId={log_id})" if log_id else ""
        super().__init__(f"{action} failed: code {code}, {msg}{suffix}")
        self.action = action
        self.code = code
        self.msg = msg
        self.log_id = log_id
        self.http_status = http_status
        self.error_code = error_code


@dataclass
class OpenApiResponseEnvelope:
    code: int
    msg: str
    data: dict[str, Any]
    log_id: Optional[str] = None


def parse_card_action_response(payload: Mapping[str, Any]) -> dict[str, Any]:
    """解析飞书卡片动作网关回执。

    飞书卡片动作网关 HTTP 200 下：
    - code == 0 为标准成功；
    - code == 100 且携带非空非错误 toast（toast.code != 2）为 toast-only 成功回执；
    - toast.code == 2 恒拒；无有效 toast 文案的裸 code == 100 及其他非 0 业务码恒拒。
    """
    raw_toast = payload.get("toast")
    toast_dict = raw_toast if isinstance(raw_toast, Mapping) else {}
    raw_content = toast_dict.get("content")
    toast_content = raw_content if isinstance(raw_content, str) and raw_content.strip() else None

    raw_toast_code = toast_dict.get("code")
    toast_code = 0
    if raw_toast_code is not None and not isinstance(raw_toast_code, bool):
        try:
            toast_code = int(raw_toast_code)
        except (TypeError, ValueError):
            toast_code = 0
    toast_is_error = raw_toast_code is not None and toast_code == 2

    raw_code = payload.get("code")
    has_valid_code = isinstance(raw_code, int) and not isinstance(raw_code, bool)
    code = raw_code if has_valid_code else -1
    accepted = has_valid_code and (not toast_is_error) and (
        code == 0 or (code == CARD_ACTION_TOAST_ACCEPTED_CODE and bool(toast_content))
    )
    result: dict[str, Any] = {
        "accepted": accepted,
        "code": code,
    }
    if toast_content:
        result["toast"] = {"code": toast_code, "content": toast_content}
    return result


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
        self,
        action: str,
        method: str,
        url: str,
        *,
        headers: Optional[dict[str, str]] = None,
        json_body: Optional[dict[str, Any]] = None,
        data: Optional[dict[str, Any]] = None,
        files: Optional[dict[str, Any]] = None,
        secrets: Sequence[str] = (),
    ) -> OpenApiResponseEnvelope:
        try:
            resp = self._request_fn(
                method,
                url,
                headers=headers,
                json=json_body,
                data=data,
                files=files,
                timeout=self._timeout,
                allow_redirects=False,
            )
        except UserOpenApiError:
            raise
        except Exception as exc:
            raise UserOpenApiError(
                action=action,
                code=-1,
                msg=redact_secrets(str(exc), secrets)[:500],
            ) from exc

        resp_headers = getattr(resp, "headers", None) or {}
        log_id = (
            resp_headers.get("x-tt-logid")
            or resp_headers.get("X-Tt-Logid")
            or None
        )
        status_code = int(getattr(resp, "status_code", 0) or 0)
        if 300 <= status_code < 400:
            raise UserOpenApiError(
                action=action,
                code=status_code,
                msg=f"HTTP {status_code} redirect rejected",
                log_id=log_id,
                http_status=status_code,
                error_code="USER_OPEN_API_REDIRECT_REJECTED",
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

        if not valid_json_obj:
            ctype = str(resp_headers.get("content-type") or resp_headers.get("Content-Type") or "")
            hint = (
                f"non-JSON response (HTTP {status_code}, {ctype.split(';', 1)[0]})"
                if ctype
                else f"non-JSON or empty response (HTTP {status_code})"
            )
            raise UserOpenApiError(
                action=action,
                code=-1 if 200 <= status_code < 300 else status_code,
                msg=redact_secrets(hint, secrets)[:500],
                log_id=log_id,
                http_status=status_code,
                error_code="USER_OPEN_API_INVALID_RESPONSE",
            )

        raw_code = parsed.get("code")
        if not isinstance(raw_code, int) or isinstance(raw_code, bool):
            err_msg = (
                parsed.get("msg")
                if isinstance(parsed.get("msg"), str)
                else parsed.get("error_description")
                if isinstance(parsed.get("error_description"), str)
                else parsed.get("error")
                if isinstance(parsed.get("error"), str)
                else f"JSON response missing numeric code (HTTP {status_code})"
            )
            raise UserOpenApiError(
                action=action,
                code=-1 if 200 <= status_code < 300 else status_code,
                msg=redact_secrets(str(err_msg), secrets)[:500],
                log_id=log_id,
                http_status=status_code,
                error_code="USER_OPEN_API_INVALID_RESPONSE",
            )

        msg_raw = (
            parsed.get("msg")
            if isinstance(parsed.get("msg"), str)
            else parsed.get("error_description")
            if isinstance(parsed.get("error_description"), str)
            else parsed.get("error")
            if isinstance(parsed.get("error"), str)
            else (getattr(resp, "reason", None) or "request failed")
        )
        clean_msg = redact_secrets(str(msg_raw), secrets)[:500]
        if not (200 <= status_code < 300) or raw_code != 0:
            raise UserOpenApiError(
                action=action,
                code=raw_code,
                msg=clean_msg,
                log_id=log_id,
                http_status=status_code,
            )

        data_obj = parsed.get("data") if isinstance(parsed.get("data"), dict) else parsed
        return OpenApiResponseEnvelope(
            code=raw_code,
            msg=clean_msg,
            data=data_obj,
            log_id=log_id,
        )

    def get_user_info(self, base_url: str, uat: str, secrets: Sequence[str] = ()) -> OpenApiResponseEnvelope:
        return self._request_json(
            "get user info",
            "GET",
            f"{base_url}/open-apis/authen/v1/user_info",
            headers={"Authorization": f"Bearer {uat}"},
            secrets=secrets,
        )

    def get_tenant_access_token(
        self, base_url: str, app_id: str, app_secret: str, secrets: Sequence[str] = ()
    ) -> dict[str, Any]:
        env = self._request_json(
            "get tenant access token",
            "POST",
            f"{base_url}/open-apis/auth/v3/tenant_access_token/internal",
            headers={"Content-Type": "application/json; charset=utf-8"},
            json_body={"app_id": app_id, "app_secret": app_secret},
            secrets=secrets,
        )
        token = env.data.get("tenant_access_token")
        if not isinstance(token, str) or not token.strip():
            raise UserOpenApiError(
                action="get tenant access token",
                code=-1,
                msg="Feishu returned no tenant_access_token",
                log_id=env.log_id,
                error_code="USER_OPEN_API_INVALID_RESPONSE",
            )
        expire = env.data.get("expire")
        expire_seconds = int(expire) if isinstance(expire, (int, float)) and not isinstance(expire, bool) else 7200
        return {
            "tenant_access_token": token.strip(),
            "expire_seconds": expire_seconds,
            "log_id": env.log_id,
        }

    def exchange_oauth_code(
        self,
        base_url: str,
        *,
        app_id: str,
        app_secret: str,
        code: str,
        redirect_uri: Optional[str] = None,
        secrets: Sequence[str] = (),
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "grant_type": "authorization_code",
            "client_id": app_id,
            "client_secret": app_secret,
            "code": code,
        }
        if redirect_uri:
            body["redirect_uri"] = redirect_uri
        env = self._request_json(
            "exchange OAuth code",
            "POST",
            f"{base_url}/open-apis/authen/v2/oauth/token",
            headers={"Content-Type": "application/json; charset=utf-8"},
            json_body=body,
            secrets=secrets,
        )
        access_token = env.data.get("access_token")
        if not isinstance(access_token, str) or not access_token.strip():
            raise UserOpenApiError(
                action="exchange OAuth code",
                code=-1,
                msg="OAuth response contained no access_token",
                log_id=env.log_id,
                error_code="USER_OPEN_API_INVALID_RESPONSE",
            )
        raw_exp = env.data.get("expires_in")
        return {
            "access_token": access_token.strip(),
            "refresh_token": env.data.get("refresh_token") if isinstance(env.data.get("refresh_token"), str) else None,
            "expires_in": int(raw_exp) if isinstance(raw_exp, (int, float)) and not isinstance(raw_exp, bool) else None,
            "log_id": env.log_id,
        }

    def refresh_user_access_token(
        self,
        base_url: str,
        *,
        app_id: str,
        app_secret: str,
        refresh_token: str,
        secrets: Sequence[str] = (),
    ) -> dict[str, Any]:
        env = self._request_json(
            "refresh user access token",
            "POST",
            f"{base_url}/open-apis/authen/v2/oauth/token",
            headers={"Content-Type": "application/json; charset=utf-8"},
            json_body={
                "grant_type": "refresh_token",
                "client_id": app_id,
                "client_secret": app_secret,
                "refresh_token": refresh_token,
            },
            secrets=secrets,
        )
        access_token = env.data.get("access_token")
        if not isinstance(access_token, str) or not access_token.strip():
            raise UserOpenApiError(
                action="refresh user access token",
                code=-1,
                msg="refresh token response contained no access_token",
                log_id=env.log_id,
                error_code="USER_OPEN_API_INVALID_RESPONSE",
            )
        raw_exp = env.data.get("expires_in")
        return {
            "access_token": access_token.strip(),
            "refresh_token": env.data.get("refresh_token") if isinstance(env.data.get("refresh_token"), str) else None,
            "expires_in": int(raw_exp) if isinstance(raw_exp, (int, float)) and not isinstance(raw_exp, bool) else None,
            "log_id": env.log_id,
        }

    def send_message(
        self,
        base_url: str,
        uat: str,
        *,
        receive_id_type: str,
        receive_id: str,
        msg_type: str,
        content: str,
        uuid_str: Optional[str] = None,
        secrets: Sequence[str] = (),
    ) -> OpenApiResponseEnvelope:
        body: dict[str, Any] = {
            "receive_id": receive_id,
            "msg_type": msg_type,
            "content": content,
        }
        if uuid_str:
            body["uuid"] = uuid_str
        return self._request_json(
            "send message as user",
            "POST",
            f"{base_url}/open-apis/im/v1/messages?receive_id_type={quote(receive_id_type, safe='')}",
            headers={
                "Authorization": f"Bearer {uat}",
                "Content-Type": "application/json; charset=utf-8",
            },
            json_body=body,
            secrets=secrets,
        )

    def reply_message(
        self,
        base_url: str,
        uat: str,
        message_id: str,
        *,
        msg_type: str,
        content: str,
        reply_in_thread: Optional[bool] = None,
        uuid_str: Optional[str] = None,
        secrets: Sequence[str] = (),
    ) -> OpenApiResponseEnvelope:
        body: dict[str, Any] = {
            "msg_type": msg_type,
            "content": content,
        }
        if reply_in_thread is not None:
            body["reply_in_thread"] = bool(reply_in_thread)
        if uuid_str:
            body["uuid"] = uuid_str
        return self._request_json(
            "reply message as user",
            "POST",
            f"{base_url}/open-apis/im/v1/messages/{quote(message_id, safe='')}/reply",
            headers={
                "Authorization": f"Bearer {uat}",
                "Content-Type": "application/json; charset=utf-8",
            },
            json_body=body,
            secrets=secrets,
        )

    def patch_message(
        self,
        base_url: str,
        uat: str,
        message_id: str,
        content: str,
        secrets: Sequence[str] = (),
    ) -> OpenApiResponseEnvelope:
        return self._request_json(
            "patch card message as user",
            "PATCH",
            f"{base_url}/open-apis/im/v1/messages/{quote(message_id, safe='')}",
            headers={
                "Authorization": f"Bearer {uat}",
                "Content-Type": "application/json; charset=utf-8",
            },
            json_body={"content": content},
            secrets=secrets,
        )

    def delete_message(
        self,
        base_url: str,
        uat: str,
        message_id: str,
        secrets: Sequence[str] = (),
    ) -> OpenApiResponseEnvelope:
        return self._request_json(
            "recall message as user",
            "DELETE",
            f"{base_url}/open-apis/im/v1/messages/{quote(message_id, safe='')}",
            headers={"Authorization": f"Bearer {uat}"},
            secrets=secrets,
        )

    def list_messages(
        self,
        base_url: str,
        token: str,
        *,
        container_id_type: str,
        container_id: str,
        start_time: Optional[str] = None,
        end_time: Optional[str] = None,
        sort_type: Optional[str] = None,
        page_size: int = 20,
        page_token: Optional[str] = None,
        secrets: Sequence[str] = (),
    ) -> OpenApiResponseEnvelope:
        query: dict[str, str] = {
            "container_id_type": container_id_type,
            "container_id": container_id,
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
            "list messages as user",
            "GET",
            f"{base_url}/open-apis/im/v1/messages?{urlencode(query)}",
            headers={"Authorization": f"Bearer {token}"},
            secrets=secrets,
        )

    def upload_image(
        self,
        base_url: str,
        uat: str,
        *,
        data_bytes: bytes,
        image_type: str = "message",
        file_name: str = "image.png",
        content_type: Optional[str] = None,
        secrets: Sequence[str] = (),
    ) -> OpenApiResponseEnvelope:
        return self._request_json(
            "upload image as user",
            "POST",
            f"{base_url}/open-apis/im/v1/images",
            headers={"Authorization": f"Bearer {uat}"},
            data={"image_type": image_type},
            files={"image": (file_name, data_bytes, content_type or "application/octet-stream")},
            secrets=secrets,
        )

    def upload_file(
        self,
        base_url: str,
        uat: str,
        *,
        data_bytes: bytes,
        file_type: str,
        file_name: str,
        duration: Optional[int] = None,
        content_type: Optional[str] = None,
        secrets: Sequence[str] = (),
    ) -> OpenApiResponseEnvelope:
        form: dict[str, str] = {"file_type": file_type, "file_name": file_name}
        if duration is not None:
            form["duration"] = str(int(duration))
        return self._request_json(
            "upload file as user",
            "POST",
            f"{base_url}/open-apis/im/v1/files",
            headers={"Authorization": f"Bearer {uat}"},
            data=form,
            files={"file": (file_name, data_bytes, content_type or "application/octet-stream")},
            secrets=secrets,
        )

    def create_cardkit_card(
        self,
        base_url: str,
        tat: str,
        card_json: str,
        secrets: Sequence[str] = (),
    ) -> OpenApiResponseEnvelope:
        return self._request_json(
            "create CardKit entity",
            "POST",
            f"{base_url}/open-apis/cardkit/v1/cards",
            headers={
                "Authorization": f"Bearer {tat}",
                "Content-Type": "application/json; charset=utf-8",
            },
            json_body={"type": "card_json", "data": card_json},
            secrets=secrets,
        )

    def stream_cardkit_content(
        self,
        base_url: str,
        tat: str,
        *,
        card_id: str,
        element_id: str,
        content: str,
        sequence: int,
        uuid_str: Optional[str] = None,
        secrets: Sequence[str] = (),
    ) -> OpenApiResponseEnvelope:
        body: dict[str, Any] = {"content": content, "sequence": int(sequence)}
        if uuid_str:
            body["uuid"] = uuid_str
        return self._request_json(
            "stream CardKit element content",
            "PUT",
            f"{base_url}/open-apis/cardkit/v1/cards/{quote(card_id, safe='')}/elements/{quote(element_id, safe='')}/content",
            headers={
                "Authorization": f"Bearer {tat}",
                "Content-Type": "application/json; charset=utf-8",
            },
            json_body=body,
            secrets=secrets,
        )

    def update_cardkit_settings(
        self,
        base_url: str,
        tat: str,
        *,
        card_id: str,
        settings: Mapping[str, Any],
        sequence: int,
        uuid_str: Optional[str] = None,
        secrets: Sequence[str] = (),
    ) -> OpenApiResponseEnvelope:
        body: dict[str, Any] = {
            "settings": json.dumps(settings, ensure_ascii=False, separators=(",", ":")),
            "sequence": int(sequence),
        }
        if uuid_str:
            body["uuid"] = uuid_str
        return self._request_json(
            "update CardKit settings",
            "PATCH",
            f"{base_url}/open-apis/cardkit/v1/cards/{quote(card_id, safe='')}/settings",
            headers={
                "Authorization": f"Bearer {tat}",
                "Content-Type": "application/json; charset=utf-8",
            },
            json_body=body,
            secrets=secrets,
        )

    def delay_update_card(
        self,
        base_url: str,
        tat: str,
        *,
        token: str,
        card: Mapping[str, Any],
        secrets: Sequence[str] = (),
    ) -> OpenApiResponseEnvelope:
        return self._request_json(
            "delay update interactive card",
            "POST",
            f"{base_url}/open-apis/interactive/v1/card/update",
            headers={
                "Authorization": f"Bearer {tat}",
                "Content-Type": "application/json; charset=utf-8",
            },
            json_body={"token": token, "card": dict(card)},
            secrets=secrets,
        )
