from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path

os.environ["LARKX_NO_DOTENV"] = "1"

from larkx.openapi.config import (
    FEISHU_OPEN_BASE_URL,
    LARK_OPEN_BASE_URL,
    USER_OPEN_API_TOKEN_MAX_LENGTH,
    UserOpenApiConfigStore,
    UserOpenApiEnvConfig,
    build_status_view,
    load_user_openapi_env,
    mask_secret_value,
    read_token_file,
    redact_secrets,
    resolve_open_api_base_url,
    resolve_user_openapi_config,
)
from larkx.openapi.schemas import UserOpenApiConfigUpdateIn


class TestOpenApiConfig(unittest.TestCase):
    def test_fail_closed_defaults_even_when_credentials_exist(self) -> None:
        env = load_user_openapi_env({
            "LARKX_USER_OPENAPI_USER_ACCESS_TOKEN": "u-secret-token-12345",
            "LARKX_USER_OPENAPI_APP_ID": "cli_abc",
            "LARKX_USER_OPENAPI_APP_SECRET": "sec_xyz",
        })
        resolved = resolve_user_openapi_config(env, {})
        self.assertFalse(resolved.enabled)
        status = build_status_view(resolved, {})
        self.assertFalse(status["enabled"])
        self.assertFalse(status["ready"])
        self.assertFalse(status["capabilities"]["send_as_user"])
        # Zero plaintext secret leakage
        dumped = json.dumps(status)
        self.assertNotIn("u-secret-token-12345", dumped)
        self.assertNotIn("sec_xyz", dumped)
        self.assertTrue(status["credentials"]["user_access_token_configured"])
        self.assertTrue(status["credentials"]["app_secret_configured"])

    def test_ssrf_domain_validation_and_allowlist(self) -> None:
        self.assertEqual(resolve_open_api_base_url("feishu"), ("feishu", FEISHU_OPEN_BASE_URL))
        self.assertEqual(resolve_open_api_base_url("lark"), ("lark", LARK_OPEN_BASE_URL))
        self.assertEqual(
            resolve_open_api_base_url("https://open.larkoffice.com"),
            ("https://open.larkoffice.com", "https://open.larkoffice.com"),
        )
        bad_domains = [
            "http://open.feishu.cn",
            "https://127.0.0.1",
            "https://[::1]",
            "https://169.254.169.254",
            "https://2130706433",
            "https://localhost",
            "https://open.internal",
            "https://open.feishu.cn/evil",
            "https://user:pass@open.feishu.cn",
            "https://open.feishu.cn?a=1",
            "https://open.corp.example",
        ]
        for dom in bad_domains:
            with self.assertRaises(ValueError, msg=f"should reject {dom}"):
                resolve_open_api_base_url(dom)

        # Explicitly allowlisted private origin passes
        self.assertEqual(
            resolve_open_api_base_url("https://open.corp.example/", ["https://open.corp.example"]),
            ("https://open.corp.example", "https://open.corp.example"),
        )

    def test_store_atomic_0600_domain_wipe_and_env_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = UserOpenApiConfigStore(Path(tmp))
            store.patch({
                "enabled": True,
                "domain": "feishu",
                "app_id": "cli_feishu",
                "app_secret": "sec_feishu",
                "user_access_token": "u-feishu-token",
                "refresh_token": "ur-feishu-refresh",
            })
            mode = stat.S_IMODE(store.file_path.stat().st_mode)
            self.assertEqual(mode, 0o600)

            # Switching domain wipes stored secrets unless re-supplied
            after = store.patch({"domain": "lark"})
            self.assertEqual(after["domain"], "lark")
            self.assertNotIn("app_secret", after)
            self.assertNotIn("user_access_token", after)
            self.assertNotIn("refresh_token", after)

            # Env secrets for feishu must NOT leak when stored domain is lark
            env = UserOpenApiEnvConfig(
                enabled=True,
                domain="feishu",
                app_id="cli_env_feishu",
                app_secret="sec_env_feishu",
                user_access_token="u-env-feishu",
            )
            resolved = resolve_user_openapi_config(env, after)
            self.assertEqual(resolved.domain, "lark")
            self.assertIsNone(resolved.app_secret)
            self.assertIsNone(resolved.user_access_token)

    def test_token_file_reading_and_schema_rejects_token_file_and_checks_16384(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tf = Path(tmp) / "tok.json"
            tf.write_text(
                json.dumps({"user_access_token": "u-file-1", "refresh_token": "ur-file-1", "expires_at": 1800000000}),
                encoding="utf-8",
            )
            snap = read_token_file(str(tf))
            self.assertTrue(snap.readable)
            self.assertEqual(snap.user_access_token, "u-file-1")
            self.assertEqual(snap.refresh_token, "ur-file-1")
            self.assertEqual(snap.expires_at, 1800000000 * 1000)

        # Schema forbids tokenFile / token_file
        with self.assertRaises(Exception):
            UserOpenApiConfigUpdateIn.model_validate({"tokenFile": "/etc/passwd"})
        with self.assertRaises(Exception):
            UserOpenApiConfigUpdateIn.model_validate({"token_file": "/etc/passwd"})

        # 5,000-char JWT passes; 17,000-char rejected
        ok_jwt = "u-" + "a" * 5000
        parsed = UserOpenApiConfigUpdateIn.model_validate({"user_access_token": ok_jwt})
        self.assertEqual(parsed.user_access_token, ok_jwt)
        with self.assertRaises(Exception):
            UserOpenApiConfigUpdateIn.model_validate({"user_access_token": "u-" + "a" * (USER_OPEN_API_TOKEN_MAX_LENGTH + 1)})

    def test_mask_and_redact(self) -> None:
        self.assertEqual(mask_secret_value("short"), "****")
        self.assertEqual(mask_secret_value("u-1234567890abcd"), "u-12****abcd")
        self.assertEqual(redact_secrets("err token=u-secret-999", ["u-secret-999"]), "err token=[Redacted]")

    def test_r1_ssrf_trailing_dot_empty_userinfo_url_params_invalid_domain_and_redirect_uri(self) -> None:
        from larkx.openapi.config import normalize_allowed_custom_origin

        # P1-1: Trailing dot, empty userinfo, URL ;params MUST be rejected
        for bad in (
            "https://localhost.",
            "https://foo.localhost.",
            "https://a.local.",
            "https://metadata.google.internal.",
            "https://intranet.",
            "https://127.0.0.1.",
            "https://@open.feishu.cn",
            "https://:@open.feishu.cn",
            "https://open.feishu.cn/;evil",
        ):
            self.assertIsNone(normalize_allowed_custom_origin(bad), msg=f"should reject {bad}")
            with self.assertRaises(ValueError, msg=f"should raise on {bad}"):
                resolve_open_api_base_url(bad, allowed_custom_domains=[bad])

        # P2-3 & Nit-3: Invalid stored domain MUST NOT inherit env secrets, and patching back to feishu wipes old secrets
        env = UserOpenApiEnvConfig(
            enabled=True,
            app_id="cli_env",
            app_secret="sec_env",
            user_access_token="u-env",
            refresh_token="r-env",
        )
        res = resolve_user_openapi_config(env, {"domain": "https://127.0.0.1", "enabled": True})
        self.assertFalse(res.enabled)
        self.assertIsNone(res.app_id)
        self.assertIsNone(res.app_secret)
        self.assertIsNone(res.user_access_token)
        self.assertIsNone(res.refresh_token)

        with tempfile.TemporaryDirectory() as tmp:
            store = UserOpenApiConfigStore(Path(tmp))
            store.save({"domain": "https://127.0.0.1", "user_access_token": "u-old", "app_secret": "sec-old"})
            patched = store.patch({"domain": "feishu"})
            self.assertEqual(patched["domain"], "feishu")
            self.assertNotIn("user_access_token", patched)
            self.assertNotIn("app_secret", patched)

        # Legacy user_openapi.json backward compatibility: unknown historical keys tolerated on disk read
        with tempfile.TemporaryDirectory() as tmp_legacy:
            legacy_store = UserOpenApiConfigStore(Path(tmp_legacy))
            legacy_store.file_path.write_text(
                json.dumps({
                    "enabled": True,
                    "domain": "feishu",
                    "user_access_token": "u-legacy-1",
                    "callback_ws_enabled": True,
                    "callback_listener_enabled": True,
                    "oauth_redirect_uri": "https://legacy.example.com/cb",
                    "token_file": "/etc/passwd",
                }),
                encoding="utf-8",
            )
            loaded = legacy_store.load()
            self.assertNotIn("token_file", loaded)
            resolved_legacy = resolve_user_openapi_config(UserOpenApiEnvConfig(), loaded)
            self.assertTrue(resolved_legacy.enabled)
            self.assertEqual(resolved_legacy.user_access_token, "u-legacy-1")
            # Strict PUT /config schema still rejects removed/unknown fields
            for removed_key in ("callback_ws_enabled", "callback_listener_enabled", "oauth_redirect_uri"):
                with self.assertRaises(Exception):
                    UserOpenApiConfigUpdateIn.model_validate({removed_key: "x"})

        # R2 P2-2 & Nit-1: strict ASCII LDH rejects semicolon & Unicode IDNA dots; bool token_expires_at ignored
        for bad_ldh in (
            "https://127.0.0.1\u3002",
            "https://foo.localhost\u3002",
            "https://open.feishu.cn;foo=bar",
            "https://a..b.com",
        ):
            self.assertIsNone(normalize_allowed_custom_origin(bad_ldh), msg=f"should reject {bad_ldh!r}")
        res_bool_exp = resolve_user_openapi_config(
            UserOpenApiEnvConfig(),
            {"enabled": True, "user_access_token": "u-1", "token_expires_at": True},
        )
        self.assertIsNone(res_bool_exp.token_expires_at)

        # R2 P2-B + R3 P2-2: FileLock/ensure_private_dir create dirs atomically as 0o700 (no 0o777 window) & keep existing 0o755 dirs intact
        if os.name != "nt":
            from unittest import mock
            from larkx.locks import FileLock
            with tempfile.TemporaryDirectory() as tmp_lock:
                existing_755 = Path(tmp_lock) / "shared_755"
                existing_755.mkdir(mode=0o755)
                os.chmod(str(existing_755), 0o755)
                old_umask = os.umask(0)
                observed_mkdir_modes: list[int] = []
                orig_mkdir = os.mkdir

                def spy_mkdir(p: Any, mode: int = 0o777, *args: Any, **kwargs: Any) -> None:
                    orig_mkdir(p, mode, *args, **kwargs)
                    observed_mkdir_modes.append(stat.S_IMODE(Path(p).stat().st_mode))

                try:
                    new_dir = existing_755 / "fresh_priv_dir" / "nested"
                    lk_path = new_dir / "state.lock"
                    with mock.patch("os.mkdir", side_effect=spy_mkdir):
                        with FileLock(lk_path):
                            self.assertEqual(stat.S_IMODE(lk_path.stat().st_mode), 0o600)
                            self.assertEqual(stat.S_IMODE(new_dir.stat().st_mode), 0o700)
                    self.assertEqual(observed_mkdir_modes, [0o700, 0o700])
                    self.assertEqual(stat.S_IMODE(existing_755.stat().st_mode), 0o755)
                finally:
                    os.umask(old_umask)


if __name__ == "__main__":
    unittest.main()
