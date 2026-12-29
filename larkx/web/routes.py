import asyncio
import re
from typing import Literal, Optional

from fastapi import APIRouter, Body, Query
from fastapi.responses import JSONResponse, Response
from pydantic import ValidationError

from ..auth import AuthExpired
from ..openapi.service import UserOpenApiServiceError
from .manager import Manager, NotFound
from .schemas import AccountCreate, AddAccount, ChatAgentIn, CookieLogin, HistoryIn, LoginStart, MemoryIn, ResetIn, SendIn, SettingsIn

_CURSOR = re.compile(r'^(\d+)_(\d+)$')
_IDENT = r'^[A-Za-z0-9_-]{1,64}$'


def _parse_cursor(before: Optional[str]) -> Optional[tuple]:
    m = _CURSOR.match(before or '')
    return (int(m.group(1)), int(m.group(2))) if m else None


def build_router(mgr: Manager, auth_required: bool) -> APIRouter:
    r = APIRouter()

    @r.get('/meta')
    async def meta():
        return {**mgr.meta(), 'auth_required': auth_required}

    @r.get('/runtimes')
    async def runtimes():
        # 起子进程查版本会阻塞,放线程里跑,别卡住事件循环
        return await asyncio.to_thread(mgr.runtimes)

    @r.get('/accounts')
    async def list_accounts():
        return mgr.list()

    @r.post('/accounts')
    async def create_account(body: AccountCreate):
        return mgr.create(body.name, body.region)

    @r.post('/accounts/add')
    async def add_account(body: AddAccount):
        return await asyncio.to_thread(mgr.add_by_qr, body.region)

    @r.get('/accounts/{account_id}')
    async def get_account(account_id: str):
        return mgr.describe(mgr.require(account_id))

    @r.delete('/accounts/{account_id}')
    async def delete_account(account_id: str):
        await mgr.delete(account_id)
        return {'ok': True}

    @r.get('/accounts/{account_id}/avatars/{kind}/{ident}')
    async def avatar(account_id: str, kind: Literal['user', 'chat'], ident: str):
        if not re.match(_IDENT, ident):
            return Response(status_code=404)
        data, ctype = await asyncio.to_thread(mgr.avatar, account_id, kind, ident)
        if not data:
            # 失败不让浏览器缓存: 后端自己有失败缓存(重新登录时清掉),浏览器再缓存会拖住重新登录后的恢复
            return Response(status_code=404, headers={'Cache-Control': 'no-store'})
        return Response(data, media_type=ctype, headers={'Cache-Control': 'private, max-age=3600'})

    @r.post('/accounts/{account_id}/start')
    async def start(account_id: str):
        return await mgr.start(account_id)

    @r.post('/accounts/{account_id}/stop')
    async def stop(account_id: str):
        return await mgr.stop(account_id)

    @r.post('/accounts/{account_id}/restart')
    async def restart(account_id: str):
        return await mgr.restart(account_id)

    @r.get('/accounts/{account_id}/settings')
    async def get_settings(account_id: str):
        return mgr.get_settings(account_id)

    @r.put('/accounts/{account_id}/settings')
    async def put_settings(account_id: str, body: SettingsIn):
        return mgr.save_settings(account_id, body.model_dump())

    @r.post('/accounts/{account_id}/login/qr')
    async def login_qr(account_id: str, body: LoginStart = None):
        return mgr.start_login(account_id, body.region if body else None)

    @r.get('/accounts/{account_id}/login/status')
    async def login_status(account_id: str):
        return mgr.login_status(account_id)

    @r.delete('/accounts/{account_id}/login')
    async def login_cancel(account_id: str):
        mgr.cancel_add(account_id)
        return {'ok': True}

    @r.post('/accounts/{account_id}/login/cookie')
    async def login_cookie(account_id: str, body: CookieLogin):
        msg = await asyncio.to_thread(mgr.cookie_login, account_id, body.cookie, body.region)
        return {'ok': True, 'message': msg}

    @r.get('/accounts/{account_id}/overview')
    async def overview(account_id: str):
        return mgr.overview(account_id)

    @r.get('/accounts/{account_id}/stats')
    async def stats(account_id: str):
        return mgr.stats(account_id)

    @r.get('/accounts/{account_id}/chats')
    async def chats(account_id: str):
        return mgr.chats(account_id)

    @r.get('/accounts/{account_id}/chats/{chat_id}/topics')
    async def topics(account_id: str, chat_id: str):
        return mgr.topics(account_id, chat_id)

    @r.get('/accounts/{account_id}/chats/{chat_id}/messages')
    async def chat_messages(account_id: str, chat_id: str, anchor: Optional[str] = None,
                            before: Optional[str] = Query(None, pattern=r'^\d+_\d+$'), limit: int = Query(50, ge=1, le=200)):
        return mgr.chat_messages(account_id, chat_id, anchor=anchor, before=_parse_cursor(before), limit=limit)

    @r.post('/accounts/{account_id}/chats/{chat_id}/messages')
    async def send_message(account_id: str, chat_id: str, body: SendIn):
        return await asyncio.to_thread(mgr.send_message, account_id, chat_id, body.text, body.root_id)

    @r.post('/accounts/{account_id}/chats/{chat_id}/history')
    async def pull_history(account_id: str, chat_id: str, body: HistoryIn = None):
        return await asyncio.to_thread(mgr.pull_history, account_id, chat_id, body.count if body else 50)

    @r.put('/accounts/{account_id}/chats/{chat_id}/agent')
    async def chat_agent(account_id: str, chat_id: str, body: ChatAgentIn):
        return mgr.set_chat_agent(account_id, chat_id, body.enabled)

    @r.post('/accounts/{account_id}/chats/{chat_id}/reset')
    async def chat_reset(account_id: str, chat_id: str, body: ResetIn = None):
        return mgr.reset_session(account_id, chat_id, body.anchor if body else '')

    @r.get('/accounts/{account_id}/people')
    async def people(account_id: str, q: str = Query('', max_length=50), ids: str = Query('', max_length=4000)):
        """q: 按名字搜人;ids: 逗号分隔的 user_id,取名字。"""
        try:
            return await asyncio.to_thread(mgr.people, account_id, q.strip(), [i for i in ids.split(',') if i])
        except (AuthExpired, NotFound):
            raise
        except Exception as e:
            raise ValueError(f'搜索失败: {e}')

    @r.get('/accounts/{account_id}/memory')
    async def get_memory(account_id: str):
        return mgr.memory(account_id)

    @r.post('/accounts/{account_id}/memory')
    async def add_memory(account_id: str, body: MemoryIn):
        return await asyncio.to_thread(mgr.memory_change, account_id, 'add', text=body.text)

    @r.put('/accounts/{account_id}/memory/{n}')
    async def edit_memory(account_id: str, n: int, body: MemoryIn):
        return await asyncio.to_thread(mgr.memory_change, account_id, 'edit', n=n, text=body.text)

    @r.delete('/accounts/{account_id}/memory/{n}')
    async def remove_memory(account_id: str, n: int):
        return await asyncio.to_thread(mgr.memory_change, account_id, 'rm', n=n)

    @r.post('/accounts/{account_id}/memory/review')
    async def review_memory(account_id: str):
        return await asyncio.to_thread(mgr.memory_review, account_id)

    @r.get('/accounts/{account_id}/tasks')
    async def list_tasks(account_id: str):
        return mgr.tasks(account_id)

    @r.delete('/accounts/{account_id}/tasks/{task_id}')
    async def remove_task(account_id: str, task_id: int):
        return mgr.remove_task(account_id, task_id)

    @r.get('/accounts/{account_id}/logs')
    async def logs(account_id: str, since: int = 0):
        mgr.require(account_id)
        return mgr.logs.get(account_id, since)

    # ---------- 用户态 OpenAPI（send_as_user）卡片能力（17 条路由，均带 Cache-Control: no-store） ----------
    async def _run_openapi(account_id: str, fn):
        try:
            svc = mgr.openapi_service(account_id)
            result = await asyncio.to_thread(fn, svc)
            return JSONResponse(result, status_code=200, headers={'Cache-Control': 'no-store'})
        except NotFound:
            raise
        except UserOpenApiServiceError as exc:
            return JSONResponse(exc.to_dict(), status_code=exc.status_code, headers={'Cache-Control': 'no-store'})
        except ValidationError as exc:
            issue = exc.errors()[0] if exc.errors() else {}
            loc = '.'.join(str(x) for x in (issue.get('loc') or ()))
            msg = f"{loc}: {issue.get('msg', 'invalid input')}" if loc else str(issue.get('msg', 'invalid input'))
            return JSONResponse(
                {'error': {'code': 'USER_OPEN_API_INVALID_INPUT', 'message': msg, 'recoverable': False}},
                status_code=400,
                headers={'Cache-Control': 'no-store'},
            )
        except Exception:
            return JSONResponse(
                {'error': {'code': 'USER_OPEN_API_INTERNAL_ERROR', 'message': 'Internal User OpenAPI error', 'recoverable': False}},
                status_code=500,
                headers={'Cache-Control': 'no-store'},
            )

    @r.get('/accounts/{account_id}/user-open-api/status')
    async def uoa_status(account_id: str):
        return await _run_openapi(account_id, lambda svc: svc.status())

    @r.put('/accounts/{account_id}/user-open-api/config')
    async def uoa_config(account_id: str, body: dict = Body(default_factory=dict)):
        return await _run_openapi(account_id, lambda svc: svc.update_config(body))

    @r.post('/accounts/{account_id}/user-open-api/oauth/authorize-url')
    async def uoa_oauth_url(account_id: str, body: dict = Body(default_factory=dict)):
        return await _run_openapi(account_id, lambda svc: svc.oauth_authorize_url(body))

    @r.post('/accounts/{account_id}/user-open-api/oauth/exchange')
    async def uoa_oauth_exchange(account_id: str, body: dict = Body(default_factory=dict)):
        return await _run_openapi(account_id, lambda svc: svc.exchange_oauth_code(body))

    @r.post('/accounts/{account_id}/user-open-api/token/refresh')
    async def uoa_token_refresh(account_id: str):
        return await _run_openapi(account_id, lambda svc: svc.refresh_token())

    @r.post('/accounts/{account_id}/user-open-api/validate')
    async def uoa_validate(account_id: str, body: dict = Body(default_factory=dict)):
        return await _run_openapi(account_id, lambda svc: svc.validate(body))

    @r.post('/accounts/{account_id}/user-open-api/messages')
    async def uoa_send(account_id: str, body: dict = Body(default_factory=dict)):
        return await _run_openapi(account_id, lambda svc: svc.send(body))

    @r.post('/accounts/{account_id}/user-open-api/messages/{message_id}/reply')
    async def uoa_reply(account_id: str, message_id: str, body: dict = Body(default_factory=dict)):
        return await _run_openapi(account_id, lambda svc: svc.reply(message_id, body))

    @r.patch('/accounts/{account_id}/user-open-api/messages/{message_id}')
    async def uoa_patch(account_id: str, message_id: str, body: dict = Body(default_factory=dict)):
        return await _run_openapi(account_id, lambda svc: svc.patch(message_id, body))

    @r.delete('/accounts/{account_id}/user-open-api/messages/{message_id}')
    async def uoa_recall(account_id: str, message_id: str):
        return await _run_openapi(account_id, lambda svc: svc.recall(message_id))

    @r.post('/accounts/{account_id}/user-open-api/streams')
    async def uoa_start_stream(account_id: str, body: dict = Body(default_factory=dict)):
        return await _run_openapi(account_id, lambda svc: svc.start_stream(body))

    @r.patch('/accounts/{account_id}/user-open-api/streams/{stream_id}')
    async def uoa_update_stream(account_id: str, stream_id: str, body: dict = Body(default_factory=dict)):
        return await _run_openapi(account_id, lambda svc: svc.update_stream(stream_id, body))

    @r.post('/accounts/{account_id}/user-open-api/images')
    async def uoa_upload_image(account_id: str, body: dict = Body(default_factory=dict)):
        return await _run_openapi(account_id, lambda svc: svc.upload_image(body))

    @r.post('/accounts/{account_id}/user-open-api/files')
    async def uoa_upload_file(account_id: str, body: dict = Body(default_factory=dict)):
        return await _run_openapi(account_id, lambda svc: svc.upload_file(body))

    @r.get('/accounts/{account_id}/user-open-api/callbacks')
    async def uoa_callbacks(account_id: str, limit: int = Query(50, ge=1, le=200)):
        return await _run_openapi(account_id, lambda svc: svc.list_callbacks(limit=limit))

    @r.post('/accounts/{account_id}/user-open-api/callbacks/reply')
    async def uoa_callback_reply(account_id: str, body: dict = Body(default_factory=dict)):
        return await _run_openapi(account_id, lambda svc: svc.reply_to_callback(body))

    @r.post('/accounts/{account_id}/user-open-api/probe')
    async def uoa_probe(account_id: str, body: dict = Body(default_factory=dict)):
        return await _run_openapi(account_id, lambda svc: svc.probe(body))

    return r
