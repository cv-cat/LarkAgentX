"""用户态 OpenAPI 单测公共夹具（FakeResponse 与 Service 构造工厂）。"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from larkx.openapi.config import UserOpenApiEnvConfig
from larkx.openapi.service import UserOpenApiService
from larkx.openapi.transport import UserOpenApiTransport


class FakeResponse:
    def __init__(
        self,
        status_code: int,
        body: Any,
        headers: dict[str, str] | None = None,
        *,
        log_id: str = "log_test_1",
    ):
        self.status_code = status_code
        self.reason = "OK" if status_code == 200 else "ERR"
        self.headers = headers if headers is not None else {"content-type": "application/json", "x-tt-logid": log_id}
        self.text = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)


def make_openapi_service(
    data_dir: Path | str,
    handler: Any,
    *,
    env: UserOpenApiEnvConfig | None = None,
    now_box: list[int] | None = None,
    sleep_fn: Any = None,
    echo_hooks: Any = None,
) -> UserOpenApiService:
    return UserOpenApiService(
        account_id="default",
        data_dir=Path(data_dir),
        env_config=env,
        transport=UserOpenApiTransport(request_fn=handler),
        now_ms_fn=(lambda: now_box[0]) if now_box is not None else None,
        sleep_fn=(lambda _s: None) if sleep_fn is None else sleep_fn,
        echo_hooks=echo_hooks,
    )
