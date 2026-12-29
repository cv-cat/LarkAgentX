"""零新增依赖的飞书开放平台长连接回调客户端（card.action.trigger）。

复用 LarkAgentX 已有的 websockets==15.0.1、protobuf==5.29.3 与 proto_pb2.Frame
（与飞书开放平台 pbbp2.Frame 字段 1-8 完全一致），实现：
- POST {base_url}/callback/ws/endpoint 获取 WS 地址与心跳/重连配置
- 15s 握手超时保护与 20s Ping/Pong 活性看门狗
- 多分片事件重组（严格 sum/seq 边界校验 + 10s 过期清理）
- <= 2.5s ACK 竞赛保护（防 200341 超时）+ biz_rt 回帧
- 代际锁与 close() 强制退出（热关闭零僵尸连接）
"""
from __future__ import annotations

import asyncio
import base64
import inspect
import json
import threading
import time
from typing import Any, Callable, Optional, Sequence
from urllib.parse import parse_qs, urlparse

import requests
import websockets
from loguru import logger

from ..proto import proto_pb2 as P
from .config import redact_secrets

FRAME_METHOD_CONTROL = 0
FRAME_METHOD_DATA = 1

DEFAULT_HANDSHAKE_TIMEOUT_S = 15.0
DEFAULT_PING_TIMEOUT_S = 20.0
DEFAULT_ACK_TIMEOUT_S = 2.5
FRAGMENT_TTL_S = 10.0
MAX_FRAGMENT_PARTS = 256
MAX_CONCURRENT_DATA_FRAMES = 32

_FATAL_ENDPOINT_CODES = frozenset({403, 514, 1000040350})


class FragmentCache:
    """按 message_id 合并飞书 WS 多分片帧，严格防御非法 sum/seq 元数据。"""

    def __init__(self, *, ttl_s: float = FRAGMENT_TTL_S, now_fn: Callable[[], float] = time.monotonic):
        self._cache: dict[str, dict[str, Any]] = {}
        self._ttl_s = ttl_s
        self._now = now_fn

    def prune(self) -> None:
        now = self._now()
        expired = [k for k, v in self._cache.items() if now - v["created_at"] > self._ttl_s]
        for k in expired:
            self._cache.pop(k, None)

    def merge(self, message_id: str, total: int, seq: int, data: bytes) -> Optional[dict[str, Any]]:
        self.prune()
        if (
            not isinstance(total, int)
            or isinstance(total, bool)
            or total <= 0
            or total > MAX_FRAGMENT_PARTS
            or not isinstance(seq, int)
            or isinstance(seq, bool)
            or seq < 0
            or seq >= total
        ):
            raise ValueError(f"invalid event fragment metadata (sum={total}, seq={seq})")
        if total == 1 and seq == 0:
            return json.loads(data.decode("utf-8"))
        if not isinstance(message_id, str) or not message_id.strip():
            raise ValueError("invalid event fragment metadata: missing message_id for multi-part frame")

        entry = self._cache.get(message_id)
        if entry is None:
            buf: list[Optional[bytes]] = [None] * total
            buf[seq] = data
            self._cache[message_id] = {"buffer": buf, "created_at": self._now()}
            entry = self._cache[message_id]
        else:
            if len(entry["buffer"]) != total:
                self._cache.pop(message_id, None)
                raise ValueError(
                    f"invalid event fragment metadata (sum={total} differs from first fragment {len(entry['buffer'])})"
                )
            entry["buffer"][seq] = data

        if all(part is not None for part in entry["buffer"]):
            merged = b"".join(entry["buffer"])
            self._cache.pop(message_id, None)
            return json.loads(merged.decode("utf-8"))
        return None

    def clear(self) -> None:
        self._cache.clear()


def _headers_to_dict(frame: P.Frame) -> dict[str, str]:
    return {h.key: h.value for h in frame.headers}


def _extract_card_callback_event(payload: dict[str, Any]) -> Optional[dict[str, Any]]:
    """从 v2.0 事件信封或卡片回调体提取标准化的 card.action.trigger 事件对象。"""
    header = payload.get("header")
    if isinstance(header, dict):
        event_type = str(header.get("event_type") or "")
        if event_type and event_type != "card.action.trigger":
            return None
        ev = payload.get("event")
        if isinstance(ev, dict):
            out = dict(ev)
            if header.get("event_id") and "event_id" not in out:
                out["event_id"] = header["event_id"]
            out["header"] = dict(header)
            return out
    if any(k in payload for k in ("action", "operator", "context", "token")):
        return dict(payload)
    return None


def build_ping_frame(service_id: int) -> bytes:
    frame = P.Frame()
    frame.seqid = 0
    frame.logid = 0
    frame.service = int(service_id)
    frame.method = FRAME_METHOD_CONTROL
    entry = frame.headers.add()
    entry.key = "type"
    entry.value = "ping"
    return frame.SerializeToString()


def build_ack_frame(req_frame: P.Frame, *, code: int, result: Any, biz_rt_ms: int) -> bytes:
    """基于 CopyFrom 完整保留来帧全部字段（含未知字段 9 LogIDNew、payloadEncoding、payloadType），追加 biz_rt 与回执载荷。"""
    resp_frame = P.Frame()
    resp_frame.CopyFrom(req_frame)
    rt_entry = resp_frame.headers.add()
    rt_entry.key = "biz_rt"
    rt_entry.value = str(int(biz_rt_ms))

    resp_obj: dict[str, Any] = {"code": int(code)}
    if result is not None:
        raw_json = json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        resp_obj["data"] = base64.b64encode(raw_json).decode("ascii")
    resp_frame.payload = json.dumps(resp_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return resp_frame.SerializeToString()


class CallbackWSClient:
    """管理单个账号的飞书开放平台 card.action.trigger WS 长连接。"""

    def __init__(
        self,
        *,
        app_id: str,
        app_secret: str,
        base_url: str,
        on_event: Callable[[dict[str, Any]], Any],
        on_error: Optional[Callable[[Exception], None]] = None,
        on_reconnected: Optional[Callable[[], None]] = None,
        secrets: Sequence[str] = (),
        handshake_timeout_s: float = DEFAULT_HANDSHAKE_TIMEOUT_S,
        ping_timeout_s: float = DEFAULT_PING_TIMEOUT_S,
        ack_timeout_s: float = DEFAULT_ACK_TIMEOUT_S,
        endpoint_post_fn: Optional[Callable[..., Any]] = None,
        ws_connect_fn: Optional[Callable[..., Any]] = None,
    ):
        self.app_id = app_id
        self.app_secret = app_secret
        self.base_url = base_url.rstrip("/")
        self.on_event = on_event
        self.on_error = on_error
        self.on_reconnected = on_reconnected
        self.secrets = list(secrets)
        self.handshake_timeout_s = handshake_timeout_s
        self.ping_timeout_s = ping_timeout_s
        self.ack_timeout_s = ack_timeout_s
        self._endpoint_post_fn = endpoint_post_fn or requests.post
        self._ws_connect_fn = ws_connect_fn or websockets.connect

        self._fragments = FragmentCache()
        self._closed = False
        self._connected = False
        self._has_ever_connected = False
        self._ready_event = threading.Event()
        self._initial_error: Optional[Exception] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._stop_async: Optional[asyncio.Event] = None
        self._pong_event: Optional[asyncio.Event] = None
        self._ws: Any = None
        self._ping_interval_s = 120.0
        self._reconnect_interval_s = 30.0
        self._reconnect_count = -1
        self._service_id = 0
        self._last_inbound_at = 0.0

    def connected(self) -> bool:
        return self._connected and not self._closed

    def start(self) -> None:
        """启动后台 WS 线程并等待首次握手就绪（最多 handshake_timeout_s 秒）。"""
        if self._closed:
            raise RuntimeError("CallbackWSClient is already closed")
        self._thread = threading.Thread(target=self._run_thread, daemon=True, name="larkx-openapi-ws")
        self._thread.start()
        if not self._ready_event.wait(timeout=self.handshake_timeout_s):
            self.close()
            raise TimeoutError(f"Callback WS handshake timed out after {self.handshake_timeout_s:.1f}s")
        if self._initial_error is not None:
            err = self._initial_error
            self.close()
            raise err

    def close(self) -> None:
        """立即断开连接并终止后台重连循环（幂等）。"""
        self._closed = True
        self._connected = False
        self._fragments.clear()
        loop = self._loop
        if loop and not loop.is_closed():
            def _stop() -> None:
                if self._stop_async is not None:
                    self._stop_async.set()
                ws = self._ws
                if ws is not None:
                    asyncio.ensure_future(ws.close())
            try:
                loop.call_soon_threadsafe(_stop)
            except RuntimeError:
                pass
        thread = self._thread
        if thread and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=3.0)

    def _pull_endpoint_config(self) -> tuple[str, int]:
        url = f"{self.base_url}/callback/ws/endpoint"
        resp = self._endpoint_post_fn(
            url,
            json={"AppID": self.app_id, "AppSecret": self.app_secret},
            headers={"locale": "zh"},
            timeout=min(15.0, self.handshake_timeout_s),
            allow_redirects=False,
        )
        status_code = int(getattr(resp, "status_code", 200) or 200)
        if 300 <= status_code < 400:
            raise RuntimeError(f"pullConnectConfig rejected HTTP {status_code} redirect")
        if not (200 <= status_code < 300):
            raise RuntimeError(f"pullConnectConfig failed: HTTP {status_code}")
        parsed = resp.json() if hasattr(resp, "json") else json.loads(getattr(resp, "text", "") or "{}")
        if not isinstance(parsed, dict):
            raise RuntimeError("invalid /callback/ws/endpoint response")
        code = parsed.get("code")
        if not isinstance(code, int) or isinstance(code, bool) or code != 0:
            msg = redact_secrets(str(parsed.get("msg") or "endpoint error"), self.secrets)
            err = RuntimeError(f"pullConnectConfig failed: code={code}, msg={msg}")
            if isinstance(code, int) and not isinstance(code, bool) and code in _FATAL_ENDPOINT_CODES:
                setattr(err, "fatal", True)
            raise err
        data = parsed.get("data") or {}
        ws_url = str(data.get("URL") or "").strip()
        if not ws_url:
            raise RuntimeError("empty WS URL from /callback/ws/endpoint")
        client_cfg = data.get("ClientConfig") or {}
        if client_cfg.get("PingInterval"):
            self._ping_interval_s = max(5.0, float(client_cfg["PingInterval"]))
        if client_cfg.get("ReconnectInterval"):
            self._reconnect_interval_s = max(1.0, float(client_cfg["ReconnectInterval"]))
        if client_cfg.get("ReconnectCount") is not None:
            self._reconnect_count = int(client_cfg["ReconnectCount"])
        qs = parse_qs(urlparse(ws_url).query)
        service_id = int((qs.get("service_id") or ["0"])[0])
        return ws_url, service_id

    async def handle_raw_frame(self, raw: bytes) -> Optional[bytes]:
        """解析单个 protobuf Frame；若需回帧（如 card.action.trigger ACK），返回序列化后的响应 Frame 字节。"""
        frame = P.Frame()
        frame.ParseFromString(raw)
        self._last_inbound_at = time.monotonic()
        headers = _headers_to_dict(frame)

        if frame.method == FRAME_METHOD_CONTROL:
            msg_type = headers.get("type", "")
            if msg_type == "pong":
                if frame.payload:
                    try:
                        pong = json.loads(frame.payload.decode("utf-8"))
                        if isinstance(pong, dict):
                            if pong.get("PingInterval"):
                                self._ping_interval_s = max(5.0, float(pong["PingInterval"]))
                            if pong.get("ReconnectInterval"):
                                self._reconnect_interval_s = max(1.0, float(pong["ReconnectInterval"]))
                            if pong.get("ReconnectCount") is not None:
                                self._reconnect_count = int(pong["ReconnectCount"])
                    except Exception as exc:
                        logger.warning(f"openapi ws invalid pong payload: {exc}")
                if self._pong_event is not None:
                    self._pong_event.set()
            return None

        if frame.method != FRAME_METHOD_DATA:
            return None

        msg_type = headers.get("type", "")
        if msg_type not in ("event", "card"):
            return None

        message_id = headers.get("message_id", "")
        total = int(headers.get("sum", "1") or "1")
        seq = int(headers.get("seq", "0") or "0")
        merged = self._fragments.merge(message_id, total, seq, bytes(frame.payload))
        if merged is None:
            return None

        event = _extract_card_callback_event(merged)
        started_ms = int(time.monotonic() * 1000)
        resp_code = 200
        result: Any = None
        if event is not None:
            try:
                result = await self._invoke_event_with_ack_timeout(event)
            except Exception as exc:
                resp_code = 500
                logger.warning(
                    f"openapi ws callback handler failed: {redact_secrets(str(exc), self.secrets)}"
                )
        elapsed_ms = max(0, int(time.monotonic() * 1000) - started_ms)
        return build_ack_frame(frame, code=resp_code, result=result, biz_rt_ms=elapsed_ms)

    async def _invoke_event_with_ack_timeout(self, event: dict[str, Any]) -> Any:
        timeout_ack = {"toast": {"type": "info", "content": "后台处理中"}}
        loop = asyncio.get_running_loop()

        async def _run_handler() -> Any:
            ret = self.on_event(event)
            if inspect.isawaitable(ret):
                return await ret
            return ret

        # 同步回调放线程避免阻塞事件循环，异步回调直接在当前循环运行
        if inspect.iscoroutinefunction(self.on_event):
            task: asyncio.Future[Any] = asyncio.create_task(_run_handler())
        else:
            task = loop.run_in_executor(None, self.on_event, event)

        done, _ = await asyncio.wait({task}, timeout=self.ack_timeout_s)
        if task in done:
            return task.result()

        # 超时不取消后台任务，让其完成持久化/延迟回写，并静默吸收未捕获异常
        def _consume_late(fut: asyncio.Future[Any]) -> None:
            try:
                fut.exception()
            except Exception:
                pass

        task.add_done_callback(_consume_late)
        return timeout_ack

    def _run_thread(self) -> None:
        loop = asyncio.new_event_loop()
        self._loop = loop
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(self._lifecycle_loop())
        finally:
            try:
                pending = asyncio.all_tasks(loop)
                for t in pending:
                    t.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            except Exception:
                pass
            loop.close()

    async def _lifecycle_loop(self) -> None:
        self._stop_async = asyncio.Event()
        attempts = 0
        while not self._closed:
            try:
                ws_url, service_id = await asyncio.to_thread(self._pull_endpoint_config)
                self._service_id = service_id
                await self._connect_and_serve(ws_url, service_id)
                attempts = 0
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self._connected = False
                clean_err = RuntimeError(redact_secrets(str(exc), self.secrets))
                if not self._ready_event.is_set():
                    self._initial_error = clean_err
                    self._ready_event.set()
                    return
                if self.on_error:
                    try:
                        self.on_error(clean_err)
                    except Exception:
                        pass
                if getattr(exc, "fatal", False):
                    return
                attempts += 1
                if self._reconnect_count >= 0 and attempts >= self._reconnect_count:
                    return
            if self._closed:
                break
            try:
                await asyncio.wait_for(self._stop_async.wait(), timeout=self._reconnect_interval_s)
                break
            except asyncio.TimeoutError:
                continue

    async def _connect_and_serve(self, ws_url: str, service_id: int) -> None:
        async with self._ws_connect_fn(ws_url, open_timeout=self.handshake_timeout_s) as ws:
            if self._closed:
                await ws.close()
                return
            self._ws = ws
            self._connected = True
            self._last_inbound_at = time.monotonic()
            self._pong_event = asyncio.Event()
            send_lock = asyncio.Lock()
            sem = asyncio.Semaphore(MAX_CONCURRENT_DATA_FRAMES)
            inflight_tasks: set[asyncio.Task[Any]] = set()

            if not self._has_ever_connected:
                self._has_ever_connected = True
                self._ready_event.set()
            elif self.on_reconnected:
                try:
                    self.on_reconnected()
                except Exception:
                    pass

            async def _process_data_frame(raw_bytes: bytes) -> None:
                try:
                    async with sem:
                        ack = await self.handle_raw_frame(raw_bytes)
                        if ack is not None and not self._closed:
                            async with send_lock:
                                await ws.send(ack)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning(
                        f"openapi ws frame error: {redact_secrets(str(exc), self.secrets)}"
                    )

            ping_task = asyncio.create_task(self._ping_loop(ws, service_id, send_lock))
            try:
                async for raw in ws:
                    if self._closed:
                        break
                    if not isinstance(raw, (bytes, bytearray)):
                        continue
                    raw_bytes = bytes(raw)
                    # CONTROL 帧（如 pong）内联立即处理；DATA 帧派发并发任务消除 2.5s 队头阻塞
                    probe = P.Frame()
                    try:
                        probe.ParseFromString(raw_bytes)
                    except Exception as exc:
                        logger.warning(
                            f"openapi ws frame parse error: {redact_secrets(str(exc), self.secrets)}"
                        )
                        continue
                    if probe.method == FRAME_METHOD_CONTROL:
                        try:
                            await self.handle_raw_frame(raw_bytes)
                        except Exception as exc:
                            logger.warning(
                                f"openapi ws control frame error: {redact_secrets(str(exc), self.secrets)}"
                            )
                        continue
                    task = asyncio.create_task(_process_data_frame(raw_bytes))
                    inflight_tasks.add(task)
                    task.add_done_callback(inflight_tasks.discard)
            finally:
                ping_task.cancel()
                for t in list(inflight_tasks):
                    t.cancel()
                self._connected = False
                self._ws = None
                self._pong_event = None
                await asyncio.gather(ping_task, *inflight_tasks, return_exceptions=True)

    async def _ping_loop(self, ws: Any, service_id: int, send_lock: asyncio.Lock) -> None:
        next_ping_at = time.monotonic() + self._ping_interval_s
        while not self._closed:
            delay = max(0.0, next_ping_at - time.monotonic())
            if delay > 0:
                await asyncio.sleep(delay)
            if self._closed:
                break
            sent_at = time.monotonic()
            next_ping_at = sent_at + self._ping_interval_s
            pong_ev = self._pong_event
            if pong_ev is not None:
                pong_ev.clear()
            async with send_lock:
                await ws.send(build_ping_frame(service_id))
            # 20s 活性看门狗：基于 asyncio.Event 等待 pong，不额外拖慢固定心跳周期
            if pong_ev is not None:
                try:
                    await asyncio.wait_for(pong_ev.wait(), timeout=self.ping_timeout_s)
                except asyncio.TimeoutError:
                    if not self._closed and self._last_inbound_at < sent_at:
                        logger.warning("openapi ws pong watchdog expired; reconnecting")
                        await ws.close()
                        break
