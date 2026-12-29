"""用户态 OpenAPI（send_as_user）配置加载、SSRF 域名校验、跨进程安全存储与脱敏。"""
from __future__ import annotations

import contextlib
import ipaddress
import json
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator, Mapping, Optional, Sequence
from urllib.parse import urlparse

from ..locks import FileLock

FEISHU_OPEN_BASE_URL = "https://open.feishu.cn"
LARK_OPEN_BASE_URL = "https://open.larksuite.com"

OFFICIAL_OPEN_API_HOSTS = frozenset({
    "open.feishu.cn",
    "open.larksuite.com",
    "open.larkoffice.com",
})

USER_OPEN_API_TOKEN_MAX_LENGTH = 16_384

_ENV_TRUE = frozenset({"1", "true", "yes", "on"})
_ENV_FALSE = frozenset({"0", "false", "no", "off"})
_INT_IP_RE = re.compile(r"^(?:0x[\da-f]+|\d+)(?:\.(?:0x[\da-f]+|\d+))*$", re.IGNORECASE)


def _parse_optional_env_bool(value: Optional[str]) -> Optional[bool]:
    if value is None:
        return None
    trimmed = value.strip().lower()
    if not trimmed:
        return None
    if trimmed in _ENV_TRUE:
        return True
    if trimmed in _ENV_FALSE:
        return False
    return None


_STRICT_ASCII_LDH_HOST_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$"
)


def _is_disallowed_hostname(raw_hostname: str) -> bool:
    host = raw_hostname.strip().lower().strip("[]")
    if not host or not host.isascii() or host.endswith("."):
        return True
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    if _INT_IP_RE.fullmatch(host):
        return True
    if not _STRICT_ASCII_LDH_HOST_RE.fullmatch(host):
        return True
    if (
        host == "localhost"
        or host.endswith(".localhost")
        or host.endswith(".local")
        or host.endswith(".internal")
        or host.endswith(".home.arpa")
        or host == "metadata.google.internal"
    ):
        return True
    return False


def normalize_allowed_custom_origin(raw: str) -> Optional[str]:
    trimmed = (raw or "").strip()
    if not trimmed:
        return None
    try:
        parsed = urlparse(trimmed)
    except ValueError:
        return None
    if (
        parsed.scheme.lower() != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or "@" in parsed.netloc
        or parsed.params
        or parsed.query
        or parsed.fragment
        or parsed.path not in ("", "/")
        or _is_disallowed_hostname(parsed.hostname)
    ):
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    host = parsed.hostname.lower()
    if port is not None and port != 443:
        return f"https://{host}:{port}"
    return f"https://{host}"


def parse_allowed_domains(raw: Optional[str]) -> list[str]:
    if not raw or not raw.strip():
        return []
    seen: list[str] = []
    for part in raw.split(","):
        origin = normalize_allowed_custom_origin(part)
        if origin and origin not in seen:
            seen.append(origin)
    return seen


def resolve_open_api_base_url(
    raw_domain: Optional[str] = None,
    allowed_custom_domains: Sequence[str] = (),
) -> tuple[str, str]:
    """返回 (domain, base_url)。严格拦截 IP、私网/回环与未白名单域名防 SSRF。"""
    trimmed = (raw_domain or "").strip() or "feishu"
    lower = trimmed.lower()
    if lower == "feishu":
        return "feishu", FEISHU_OPEN_BASE_URL
    if lower == "lark":
        return "lark", LARK_OPEN_BASE_URL

    try:
        parsed = urlparse(trimmed)
    except ValueError as exc:
        raise ValueError(
            f'Invalid user OpenAPI domain "{trimmed}": use "feishu", "lark", '
            "an official open platform origin, or an origin allowlisted in "
            "LARKX_USER_OPENAPI_ALLOWED_DOMAINS"
        ) from exc

    if (
        parsed.scheme.lower() != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or "@" in parsed.netloc
        or parsed.params
        or parsed.query
        or parsed.fragment
        or parsed.path not in ("", "/")
    ):
        raise ValueError(
            f'Invalid user OpenAPI domain "{trimmed}": must be a clean https:// origin with pathname "/"'
        )

    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f'Invalid user OpenAPI domain "{trimmed}": invalid port') from exc

    hostname = parsed.hostname.lower()
    if _is_disallowed_hostname(hostname):
        raise ValueError(
            f'Invalid user OpenAPI domain "{trimmed}": IP literals and local/private hostnames are forbidden'
        )

    origin = f"https://{hostname}:{port}" if (port is not None and port != 443) else f"https://{hostname}"
    allowed_set = {
        norm
        for item in allowed_custom_domains
        if (norm := normalize_allowed_custom_origin(item))
    }
    is_official = hostname in OFFICIAL_OPEN_API_HOSTS and (port is None or port == 443)
    if not is_official and origin not in allowed_set:
        raise ValueError(
            f'Unauthorized user OpenAPI domain "{origin}": only official Feishu/Lark open platform hosts '
            "or origins listed in LARKX_USER_OPENAPI_ALLOWED_DOMAINS are permitted"
        )
    return origin, origin


def mask_secret_value(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    trimmed = value.strip()
    if not trimmed:
        return None
    if len(trimmed) <= 8:
        return "****"
    return f"{trimmed[:4]}****{trimmed[-4:]}"


def redact_secrets(text: str, secrets: Sequence[str]) -> str:
    cleaned = text
    for secret in secrets:
        if secret and len(secret) >= 4:
            cleaned = cleaned.replace(secret, "[Redacted]")
    return cleaned


@dataclass(frozen=True)
class UserOpenApiEnvConfig:
    enabled: Optional[bool] = None
    domain: Optional[str] = None
    allowed_domains: tuple[str, ...] = ()
    app_id: Optional[str] = None
    app_secret: Optional[str] = None
    user_access_token: Optional[str] = None
    refresh_token: Optional[str] = None
    token_file: Optional[str] = None
    callback_listener_enabled: Optional[bool] = None
    oauth_redirect_uri: Optional[str] = None


@dataclass
class TokenFileSnapshot:
    readable: bool
    user_access_token: Optional[str] = None
    refresh_token: Optional[str] = None
    expires_at: Optional[int] = None
    error: Optional[str] = None


@dataclass
class ResolvedUserOpenApiConfig:
    enabled: bool
    domain: str
    base_url: str
    allowed_custom_domains: list[str]
    source: str  # "env" | "stored" | "mixed" | "none"
    app_id: Optional[str] = None
    app_secret: Optional[str] = None
    user_access_token: Optional[str] = None
    user_access_token_source: Optional[str] = None  # "env"|"file"|"stored"|"oauth"|"refreshed"
    refresh_token: Optional[str] = None
    token_expires_at: Optional[int] = None
    token_file: Optional[str] = None
    token_file_readable: Optional[bool] = None
    callback_listener_enabled: bool = False
    oauth_redirect_uri: Optional[str] = None
    secrets: list[str] = field(default_factory=list)


def load_user_openapi_env(env: Optional[Mapping[str, str]] = None) -> UserOpenApiEnvConfig:
    """从服务端环境变量加载用户态 OpenAPI 配置（仅应注入 default 主账号）。"""
    src = os.environ if env is None else env
    return UserOpenApiEnvConfig(
        enabled=_parse_optional_env_bool(src.get("LARKX_USER_OPENAPI_ENABLED")),
        domain=(src.get("LARKX_USER_OPENAPI_DOMAIN") or "").strip() or None,
        allowed_domains=tuple(parse_allowed_domains(src.get("LARKX_USER_OPENAPI_ALLOWED_DOMAINS"))),
        app_id=(src.get("LARKX_USER_OPENAPI_APP_ID") or "").strip() or None,
        app_secret=(src.get("LARKX_USER_OPENAPI_APP_SECRET") or "").strip() or None,
        user_access_token=(src.get("LARKX_USER_OPENAPI_USER_ACCESS_TOKEN") or "").strip() or None,
        refresh_token=(src.get("LARKX_USER_OPENAPI_REFRESH_TOKEN") or "").strip() or None,
        token_file=(src.get("LARKX_USER_OPENAPI_TOKEN_FILE") or "").strip() or None,
        callback_listener_enabled=_parse_optional_env_bool(src.get("LARKX_USER_OPENAPI_CALLBACK_LISTENER")),
        oauth_redirect_uri=(src.get("LARKX_USER_OPENAPI_OAUTH_REDIRECT_URI") or "").strip() or None,
    )


def read_token_file(file_path: str) -> TokenFileSnapshot:
    try:
        raw = Path(os.path.expanduser(file_path)).read_text(encoding="utf-8")
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            return TokenFileSnapshot(readable=False, error="token file must contain a JSON object")
        token: Optional[str] = None
        for key in ("userAccessToken", "user_access_token", "access_token", "accessToken"):
            val = parsed.get(key)
            if isinstance(val, str) and val.strip():
                token = val.strip()
                break
        refresh: Optional[str] = None
        for key in ("refreshToken", "refresh_token"):
            val = parsed.get(key)
            if isinstance(val, str) and val.strip():
                refresh = val.strip()
                break
        raw_expiry = parsed.get("expiresAt")
        if raw_expiry is None:
            raw_expiry = parsed.get("expires_at")
        expires_at: Optional[int] = None
        if isinstance(raw_expiry, (int, float)) and not isinstance(raw_expiry, bool):
            expires_at = int(raw_expiry) if raw_expiry > 1e12 else int(raw_expiry * 1000)
        elif isinstance(raw_expiry, str) and raw_expiry.strip():
            try:
                iso = raw_expiry.strip().replace("Z", "+00:00")
                expires_at = int(datetime.fromisoformat(iso).timestamp() * 1000)
            except ValueError:
                expires_at = None
        return TokenFileSnapshot(
            readable=True,
            user_access_token=token,
            refresh_token=refresh,
            expires_at=expires_at,
        )
    except Exception as exc:
        return TokenFileSnapshot(readable=False, error=str(exc))


_STORED_SECRET_FIELDS = (
    "app_id",
    "app_secret",
    "user_access_token",
    "user_access_token_source",
    "refresh_token",
    "token_expires_at",
)


class UserOpenApiConfigStore:
    """独立持久化于每账号目录 user_openapi.json（权限 0600），与 account.json 完全隔离。

    读写与 token 刷新通过线程锁 + 跨进程 FileLock(user_openapi.lock) 串行化，
    避免 Listener 与 CLI 子进程并发刷新导致 refresh_token 竞态轮换失效。
    """

    def __init__(self, data_dir: Path | str):
        self.data_dir = Path(data_dir)
        self.file_path = self.data_dir / "user_openapi.json"
        self.lock_path = self.data_dir / "user_openapi.lock"
        self._thread_lock = threading.RLock()
        self._lock_depth = 0
        self._active_flock: Optional[FileLock] = None

    @contextlib.contextmanager
    def _locked(self, timeout: float = 15.0) -> Iterator[None]:
        with self._thread_lock:
            acquired_here = False
            if self._lock_depth == 0:
                flock = FileLock(self.lock_path)
                if not flock.wait(timeout=timeout):
                    raise TimeoutError(f"Timed out waiting for user_openapi lock: {self.lock_path}")
                self._active_flock = flock
                acquired_here = True
            self._lock_depth += 1
            try:
                yield
            finally:
                self._lock_depth -= 1
                if acquired_here and self._active_flock is not None:
                    try:
                        self._active_flock.release()
                    finally:
                        self._active_flock = None

    @contextlib.contextmanager
    def refresh_lock(self, timeout: float = 30.0) -> Iterator[None]:
        """跨进程 UAT 刷新互斥锁，供 UserOpenApiService 刷新轮换时使用。"""
        with self._locked(timeout=timeout):
            yield

    def _read_unlocked(self) -> dict[str, Any]:
        if not self.file_path.exists():
            return {}
        try:
            parsed = json.loads(self.file_path.read_text(encoding="utf-8"))
        except Exception:
            return {}
        if not isinstance(parsed, dict):
            return {}
        cleaned = dict(parsed)
        cleaned.pop("token_file", None)
        cleaned.pop("tokenFile", None)
        return cleaned

    def _write_atomic_unlocked(self, data: dict[str, Any]) -> dict[str, Any]:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        stamped = dict(data)
        stamped.pop("token_file", None)
        stamped.pop("tokenFile", None)
        stamped["updated_at"] = int(time.time() * 1000)
        tmp_path = self.data_dir / f"user_openapi.{os.getpid()}.{uuid.uuid4().hex}.tmp"
        payload = json.dumps(stamped, ensure_ascii=False, indent=2) + "\n"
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
        os.replace(str(tmp_path), str(self.file_path))
        try:
            os.chmod(str(self.file_path), 0o600)
        except OSError:
            pass
        return stamped

    def load(self) -> dict[str, Any]:
        with self._locked():
            return self._read_unlocked()

    def save(self, data: dict[str, Any]) -> dict[str, Any]:
        with self._locked():
            return self._write_atomic_unlocked(data)

    def patch(
        self,
        update: Mapping[str, Any],
        *,
        allowed_custom_domains: Sequence[str] = (),
        env_domain: Optional[str] = None,
    ) -> dict[str, Any]:
        """部分合并更新；切 domain 时清空旧域已存凭据防跨域泄露；空字符串清除对应字段。"""
        with self._locked():
            current = self._read_unlocked()
            nxt = dict(current)

            domain_changed = False
            if "domain" in update and update["domain"] is not None:
                next_domain, next_base = resolve_open_api_base_url(
                    str(update["domain"]), allowed_custom_domains
                )
                try:
                    _, prev_base = resolve_open_api_base_url(
                        current.get("domain") or env_domain or "feishu",
                        allowed_custom_domains,
                    )
                    domain_changed = next_base != prev_base
                except ValueError:
                    # 磁盘上已有 domain 被篡改为非法值时强制视作切域，清空旧凭据
                    domain_changed = True
                nxt["domain"] = next_domain

            if domain_changed:
                for key in _STORED_SECRET_FIELDS:
                    nxt.pop(key, None)

            if "enabled" in update and update["enabled"] is not None:
                nxt["enabled"] = bool(update["enabled"])

            for field_name in ("app_id", "app_secret", "refresh_token", "oauth_redirect_uri"):
                if field_name in update and update[field_name] is not None:
                    val = str(update[field_name]).strip()
                    if val == "":
                        nxt.pop(field_name, None)
                    else:
                        nxt[field_name] = val

            if "user_access_token" in update and update["user_access_token"] is not None:
                val = str(update["user_access_token"]).strip()
                if val == "":
                    nxt.pop("user_access_token", None)
                    nxt.pop("user_access_token_source", None)
                    nxt.pop("token_expires_at", None)
                else:
                    nxt["user_access_token"] = val
                    nxt["user_access_token_source"] = "stored"
                    nxt.pop("token_expires_at", None)

            if "callback_listener_enabled" in update and update["callback_listener_enabled"] is not None:
                nxt["callback_listener_enabled"] = bool(update["callback_listener_enabled"])

            return self._write_atomic_unlocked(nxt)

    def save_tokens(
        self,
        *,
        user_access_token: str,
        refresh_token: Optional[str] = None,
        expires_at: Optional[int] = None,
        source: str = "refreshed",
    ) -> dict[str, Any]:
        with self._locked():
            current = self._read_unlocked()
            nxt = dict(current)
            nxt["user_access_token"] = user_access_token
            nxt["user_access_token_source"] = source
            if refresh_token:
                nxt["refresh_token"] = refresh_token
            if expires_at is not None:
                nxt["token_expires_at"] = int(expires_at)
            return self._write_atomic_unlocked(nxt)


def resolve_user_openapi_config(
    env: UserOpenApiEnvConfig,
    stored: Mapping[str, Any],
) -> ResolvedUserOpenApiConfig:
    """合并 env 与持久化配置。严格默认 enabled=False；stored 域名与 env 不同时禁继承 env 密钥。"""
    allowed_custom = list(env.allowed_domains)
    enabled = (
        bool(stored["enabled"])
        if "enabled" in stored and stored["enabled"] is not None
        else (bool(env.enabled) if env.enabled is not None else False)
    )

    try:
        env_domain, env_base = resolve_open_api_base_url(env.domain or "feishu", allowed_custom)
    except ValueError:
        env_domain, env_base = "feishu", FEISHU_OPEN_BASE_URL

    domain = env_domain
    base_url = env_base
    invalid_stored_domain = False
    stored_domain = stored.get("domain")
    if isinstance(stored_domain, str) and stored_domain.strip():
        try:
            domain, base_url = resolve_open_api_base_url(stored_domain, allowed_custom)
        except ValueError:
            invalid_stored_domain = True
            domain, base_url = env_domain, env_base

    domain_differs = invalid_stored_domain or (bool(stored_domain) and (base_url != env_base))

    app_id = stored.get("app_id") or (None if domain_differs else env.app_id)
    app_secret = stored.get("app_secret") or (None if domain_differs else env.app_secret)
    token_file = None if domain_differs else env.token_file
    callback_listener_enabled = (
        bool(stored["callback_listener_enabled"])
        if "callback_listener_enabled" in stored and stored["callback_listener_enabled"] is not None
        else (bool(env.callback_listener_enabled) if env.callback_listener_enabled is not None else False)
    )
    oauth_redirect_uri = stored.get("oauth_redirect_uri") or env.oauth_redirect_uri

    file_snapshot: Optional[TokenFileSnapshot] = read_token_file(token_file) if token_file else None

    user_access_token: Optional[str] = None
    user_access_token_source: Optional[str] = None
    token_expires_at: Optional[int] = None

    if stored.get("user_access_token"):
        user_access_token = str(stored["user_access_token"])
        user_access_token_source = str(stored.get("user_access_token_source") or "stored")
        raw_exp = stored.get("token_expires_at")
        token_expires_at = (
            int(raw_exp)
            if isinstance(raw_exp, (int, float)) and not isinstance(raw_exp, bool)
            else None
        )
    elif file_snapshot and file_snapshot.user_access_token:
        user_access_token = file_snapshot.user_access_token
        user_access_token_source = "file"
        token_expires_at = file_snapshot.expires_at
    elif not domain_differs and env.user_access_token:
        user_access_token = env.user_access_token
        user_access_token_source = "env"

    refresh_token = (
        stored.get("refresh_token")
        or (file_snapshot.refresh_token if file_snapshot else None)
        or (None if domain_differs else env.refresh_token)
    )

    has_env = any([
        env.enabled is not None,
        bool(env.domain),
        bool(env.allowed_domains),
        bool(env.app_id),
        bool(env.app_secret),
        bool(env.user_access_token),
        bool(env.refresh_token),
        bool(env.token_file),
        env.callback_listener_enabled is not None,
        bool(env.oauth_redirect_uri),
    ])
    has_stored = any([
        stored.get("enabled") is not None,
        bool(stored.get("domain")),
        bool(stored.get("app_id")),
        bool(stored.get("app_secret")),
        bool(stored.get("user_access_token")),
        bool(stored.get("refresh_token")),
        stored.get("callback_listener_enabled") is not None,
        bool(stored.get("oauth_redirect_uri")),
    ])
    source = "mixed" if (has_env and has_stored) else ("stored" if has_stored else ("env" if has_env else "none"))
    secrets = [s for s in (app_secret, user_access_token, refresh_token) if isinstance(s, str) and s]

    return ResolvedUserOpenApiConfig(
        enabled=False if invalid_stored_domain else enabled,
        domain=domain,
        base_url=base_url,
        allowed_custom_domains=allowed_custom,
        source=source,
        app_id=str(app_id) if app_id else None,
        app_secret=str(app_secret) if app_secret else None,
        user_access_token=user_access_token,
        user_access_token_source=user_access_token_source,
        refresh_token=str(refresh_token) if refresh_token else None,
        token_expires_at=token_expires_at,
        token_file=token_file,
        token_file_readable=file_snapshot.readable if file_snapshot is not None else None,
        callback_listener_enabled=callback_listener_enabled,
        oauth_redirect_uri=str(oauth_redirect_uri) if oauth_redirect_uri else None,
        secrets=secrets,
    )


def build_status_view(
    resolved: ResolvedUserOpenApiConfig,
    runtime: Mapping[str, Any],
) -> dict[str, Any]:
    """构造完全脱敏的状态视图（绝不回传明文密钥或令牌）。"""
    can_refresh = bool(resolved.refresh_token and resolved.app_id and resolved.app_secret)
    has_token = bool(resolved.user_access_token) or can_refresh
    ready = resolved.enabled and has_token
    has_app_creds = bool(resolved.app_id and resolved.app_secret)

    credentials: dict[str, Any] = {
        "app_id_configured": bool(resolved.app_id),
        "app_secret_configured": bool(resolved.app_secret),
        "user_access_token_configured": bool(resolved.user_access_token),
        "refresh_token_configured": bool(resolved.refresh_token),
    }
    if resolved.app_id:
        credentials["app_id_masked"] = mask_secret_value(resolved.app_id)
    if resolved.user_access_token_source:
        credentials["user_access_token_source"] = resolved.user_access_token_source
    if resolved.user_access_token:
        credentials["user_access_token_masked"] = mask_secret_value(resolved.user_access_token)
    if resolved.token_file:
        credentials["token_file"] = resolved.token_file
    if resolved.token_file_readable is not None:
        credentials["token_file_readable"] = resolved.token_file_readable
    if resolved.token_expires_at is not None:
        credentials["token_expires_at"] = resolved.token_expires_at

    cb_listener: dict[str, Any] = {
        "enabled": resolved.callback_listener_enabled,
        "connected": bool(runtime.get("callback_connected", False)),
        "event_count": int(runtime.get("callback_event_count", 0)),
    }
    if runtime.get("callback_last_error"):
        cb_listener["last_error"] = str(runtime["callback_last_error"])

    gml_raw = runtime.get("group_message_lookup") or {}
    group_lookup: dict[str, Any] = {
        "tat_fallback_available": has_app_creds,
        "uat_missing_read_scope": bool(gml_raw.get("uat_missing_read_scope", False)),
    }
    for key in ("last_source", "last_error_code", "last_error", "updated_at"):
        if gml_raw.get(key) is not None:
            group_lookup[key] = gml_raw[key]

    view: dict[str, Any] = {
        "enabled": resolved.enabled,
        "ready": ready,
        "domain": resolved.domain,
        "base_url": resolved.base_url,
        "allowed_custom_domains": list(resolved.allowed_custom_domains),
        "source": resolved.source,
        "credentials": credentials,
        "capabilities": {
            "send_as_user": ready,
            "cardkit_streaming": ready and has_app_creds,
            "callback_listener": resolved.enabled and resolved.callback_listener_enabled and has_app_creds,
            "oauth_helper": has_app_creds,
        },
        "callback_listener": cb_listener,
        "group_message_lookup": group_lookup,
    }
    if resolved.oauth_redirect_uri:
        view["oauth_redirect_uri"] = resolved.oauth_redirect_uri
    if runtime.get("last_error"):
        view["last_error"] = str(runtime["last_error"])
    return view
