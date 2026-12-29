import json
from datetime import datetime
from sqlalchemy import and_, create_engine, desc, event, exists, func, or_
from sqlalchemy.orm import aliased, sessionmaker
from .. import accounts
from ..config import load_config
from .models import AgentSent, AgentSession, Base, CardEcho, Chat, Message, PendingMessage, StandInTurn, Task


def _json_default(o):
    # 内联缩略图等原始字节对入库无用,转成字符串会撑爆长度上限、截断出非法 JSON
    if isinstance(o, (bytes, bytearray)):
        return f'<{len(o)} bytes>'
    return str(o)


def _without_echo_twins(q):
    """旧版 lark send 用本地 id 落库,WS 回显又插了一条,同一条消息存了两份。
    没有 position 的那份是多余的:只在读取时滤掉,不动用户数据。没有孪生的(监听没开时发的)照常显示。"""
    twin = aliased(Message)
    has_twin = exists().where(and_(twin.chat_id == Message.chat_id, twin.sender_id == Message.sender_id, twin.content == Message.content,
                                   twin.position > 0, func.abs(twin.create_time - Message.create_time) <= 60))
    return q.filter(or_(Message.position > 0, ~has_twin))


class Storage:
    def __init__(self, url: str=None, account_id: str=None):
        account_id = accounts.normalize(account_id)
        if url:
            self.url = url
        elif account_id == accounts.DEFAULT_ID:
            # 默认账号沿用 LARKX_STORAGE_URL(可切 MySQL);其它账号各用自己目录下的 SQLite
            self.url = load_config()['storage_url']
        else:
            accounts.home_of(account_id).mkdir(parents=True, exist_ok=True)
            self.url = f'sqlite:///{accounts.db_path(account_id)}'
        if self.url.startswith('sqlite'):
            self.engine = create_engine(self.url, pool_pre_ping=True, connect_args={'timeout': 30})

            @event.listens_for(self.engine, 'connect')
            def _configure_sqlite(dbapi_conn, _conn_record):
                cur = dbapi_conn.cursor()
                try:
                    cur.execute('PRAGMA journal_mode=WAL')
                    cur.execute('PRAGMA busy_timeout=5000')
                finally:
                    cur.close()
        else:
            self.engine = create_engine(self.url, pool_pre_ping=True)
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)

    def close(self):
        self.engine.dispose()

    def save_sent(self, msg_id: str, chat_id: str, text: str, user_id: str, root_id: str=None, msg_type: int=4, msg_type_name: str='TEXT') -> bool:
        """发送成功后用服务端 id 落库,监听收到回显时会补全这条而不是再插一条。"""
        return self.save_message({'msg_id': msg_id, 'chat_id': chat_id, 'chat_type': 0, 'scope': 'topic' if root_id else 'chat', 'anchor': root_id or '', 'from_id': user_id, 'msg_type': msg_type, 'msg_type_name': msg_type_name, 'content': text, 'create_time': int(datetime.now().timestamp())}, sender_name='我', direction='out')

    def message_exists(self, msg_id: str, chat_id: str) -> bool:
        s = self.Session()
        try:
            return s.query(Message.id).filter_by(msg_id=str(msg_id), chat_id=str(chat_id)).first() is not None
        finally:
            s.close()

    def oldest_position(self, chat_id: str) -> int:
        s = self.Session()
        try:
            return s.query(func.min(Message.position)).filter(Message.chat_id == str(chat_id), Message.position > 0).scalar() or 0
        finally:
            s.close()

    def save_message(self, msg: dict, sender_name='', chat_name='', direction='in') -> bool:
        s = self.Session()
        try:
            fields = dict(msg_id=str(msg['msg_id']), chat_id=str(msg['chat_id']), chat_name=chat_name or '', chat_type=msg.get('chat_type', 0), scope=msg.get('scope', 'chat'), anchor=msg.get('anchor', '') or '', root_id=msg.get('root_id', '') or '', parent_id=msg.get('parent_id', '') or '', sender_id=str(msg.get('from_id') or ''), sender_name=sender_name or '', msg_type=msg.get('msg_type', 0), msg_type_name=msg.get('msg_type_name', ''), content=msg.get('content', '') or '', content_data=json.dumps(msg.get('content_data'), ensure_ascii=False, default=_json_default)[:20000] if msg.get('content_data') is not None else '', position=msg.get('position') or 0, create_time=msg.get('create_time') or 0, direction=direction)
            row = s.query(Message).filter_by(msg_id=fields['msg_id'], chat_id=fields['chat_id']).first()
            if row:
                # lark send 先落的记录没有 position;WS 回显到达时用回显补全,并视作首次入库
                if row.position or not fields['position']:
                    return False
                for k, v in fields.items():
                    setattr(row, k, v)
            else:
                row = Message(**fields)
                s.add(row)
            self._touch_chat(s, row)
            s.commit()
            return True
        except Exception:
            s.rollback()
            raise
        finally:
            s.close()

    def _touch_chat(self, s, row: Message):
        chat = s.query(Chat).filter_by(chat_id=row.chat_id).first()
        if not chat:
            chat = Chat(chat_id=row.chat_id, chat_type=row.chat_type)
            s.add(chat)
        if row.chat_name and (not chat.name):
            chat.name = row.chat_name
        if row.position and row.position > (chat.last_position or 0):
            chat.last_position = row.position
        chat.updated_at = datetime.now()

    def update_chat_name(self, chat_id: str, name: str, chat_type: int=0):
        s = self.Session()
        try:
            chat = s.query(Chat).filter_by(chat_id=str(chat_id)).first()
            if not chat:
                chat = Chat(chat_id=str(chat_id), chat_type=chat_type)
                s.add(chat)
            chat.name = name
            s.commit()
        finally:
            s.close()

    def list_chats(self, limit=50):
        s = self.Session()
        try:
            return s.query(Chat).order_by(desc(Chat.updated_at)).limit(limit).all()
        finally:
            s.close()

    def get_messages(self, chat_id: str, anchor: str=None, limit=50, before_ts: int=None):
        s = self.Session()
        try:
            q = s.query(Message).filter(Message.chat_id == str(chat_id))
            if anchor is not None:
                q = q.filter(Message.anchor == anchor)
            if before_ts:
                q = q.filter(Message.create_time < before_ts)
            rows = q.order_by(desc(Message.create_time)).limit(limit).all()
            rows.reverse()
            return rows
        finally:
            s.close()

    def daily_counts(self, days=7, now=None):
        """最近 days 天(含今天)每天的收/发消息数。按本地日期分桶,在 Python 里做以兼容 SQLite/MySQL。"""
        from datetime import timedelta
        today = datetime.fromtimestamp(now).date() if now else datetime.now().date()
        start = today - timedelta(days=days - 1)
        cutoff = int(datetime.combine(start, datetime.min.time()).timestamp())
        buckets = {start + timedelta(days=i): {'in': 0, 'out': 0} for i in range(days)}
        s = self.Session()
        try:
            for ts, direction in _without_echo_twins(s.query(Message.create_time, Message.direction)).filter(Message.create_time >= cutoff).all():
                d = datetime.fromtimestamp(ts).date()
                if d in buckets and direction in ('in', 'out'):
                    buckets[d][direction] += 1
        finally:
            s.close()
        return [{'date': d.strftime('%m-%d'), **v} for d, v in buckets.items()]

    def chat_summaries(self, limit=200, me: str=''):
        """会话列表: 每个会话的名称/类型/消息数/最后一条消息/对方 id,按最后消息时间倒序。"""
        s = self.Session()
        try:
            latest = (_without_echo_twins(s.query(Message.chat_id, func.max(Message.create_time).label('t'), func.count(Message.id).label('n')))
                      .group_by(Message.chat_id).subquery())
            rows = (_without_echo_twins(s.query(Message, latest.c.n)
                    .join(latest, (Message.chat_id == latest.c.chat_id) & (Message.create_time == latest.c.t)))
                    .order_by(desc(Message.create_time), desc(Message.id)).all())
            peers = dict(s.query(Message.chat_id, func.max(Message.sender_id))
                         .filter(Message.sender_id != str(me), Message.sender_id != '').group_by(Message.chat_id).all())
            names = {c.chat_id: (c.name, c.chat_type) for c in s.query(Chat).all()}
            out, seen = [], set()
            for m, n in rows:
                if m.chat_id in seen:      # 同一秒的多条只取最新一条
                    continue
                seen.add(m.chat_id)
                name, ctype = names.get(m.chat_id, ('', 0))
                out.append({'chat_id': m.chat_id, 'name': name or m.chat_name or '', 'chat_type': ctype or m.chat_type,
                            'count': n, 'last_time': m.create_time, 'last_sender': m.sender_name or m.sender_id,
                            'last_direction': m.direction, 'last_content': (m.content or '')[:80],
                            'peer_id': peers.get(m.chat_id, '')})
                if len(out) >= limit:
                    break
            return out
        finally:
            s.close()

    def topic_summaries(self, chat_id: str):
        """某会话下的话题(anchor 非空)及各自消息数、最近时间。"""
        s = self.Session()
        try:
            rows = (s.query(Message.anchor, func.count(Message.id), func.max(Message.create_time))
                    .filter(Message.chat_id == str(chat_id), Message.anchor != '')
                    .group_by(Message.anchor).all())
            out = []
            for anchor, n, last in rows:
                first = (s.query(Message).filter(Message.chat_id == str(chat_id), Message.anchor == anchor)
                         .order_by(Message.create_time, Message.id).first())
                out.append({'anchor': anchor, 'count': n, 'last_time': last, 'title': (first.content or '')[:40] if first else ''})
            out.sort(key=lambda t: t['last_time'] or 0, reverse=True)
            return out
        finally:
            s.close()

    def recent_messages(self, limit=30):
        s = self.Session()
        try:
            return _without_echo_twins(s.query(Message)).order_by(desc(Message.create_time), desc(Message.id)).limit(limit).all()
        finally:
            s.close()

    def message_counts(self) -> dict:
        s = self.Session()
        try:
            rows = _without_echo_twins(s.query(Message.direction, func.count(Message.id))).group_by(Message.direction).all()
            return {d: n for d, n in rows}
        finally:
            s.close()

    def chat_page(self, chat_id: str, anchor: str=None, before: tuple=None, limit=50):
        """倒序翻页取一页消息(返回按时间正序)。before 是上一页最老那条的 (create_time, id):
        回填的历史主键比新消息大,不能按主键排;带上主键是为了同一秒的消息不漏页。"""
        s = self.Session()
        try:
            q = _without_echo_twins(s.query(Message)).filter(Message.chat_id == str(chat_id))
            if anchor is not None:
                q = q.filter(Message.anchor == anchor)
            if before:
                q = q.filter(or_(Message.create_time < before[0], and_(Message.create_time == before[0], Message.id < before[1])))
            rows = q.order_by(desc(Message.create_time), desc(Message.id)).limit(limit + 1).all()
            has_more = len(rows) > limit
            rows = rows[:limit]
            rows.reverse()
            return rows, has_more
        finally:
            s.close()

    def get_chat_name(self, chat_id: str) -> str:
        s = self.Session()
        try:
            chat = s.query(Chat).filter_by(chat_id=str(chat_id)).first()
            return chat.name if chat else ''
        finally:
            s.close()

    def session_get(self, session_key: str):
        s = self.Session()
        try:
            return s.query(AgentSession).filter_by(session_key=session_key).first()
        finally:
            s.close()

    def session_upsert(self, session_key: str, chat_id: str, anchor: str, agent_session_id: str, started: bool):
        s = self.Session()
        try:
            row = s.query(AgentSession).filter_by(session_key=session_key).first()
            if not row:
                row = AgentSession(session_key=session_key, chat_id=chat_id, anchor=anchor or '')
                s.add(row)
            row.agent_session_id = agent_session_id
            row.started = 1 if started else 0
            s.commit()
        finally:
            s.close()

    def session_touch(self, session_key: str):
        s = self.Session()
        try:
            row = s.query(AgentSession).filter_by(session_key=session_key).first()
            if row:
                row.msg_count = (row.msg_count or 0) + 1
                row.last_active = datetime.now()
                s.commit()
        finally:
            s.close()

    def list_sessions(self, limit=50):
        s = self.Session()
        try:
            return s.query(AgentSession).order_by(desc(AgentSession.last_active)).limit(limit).all()
        finally:
            s.close()

    # ---- 交给 agent 还没处理完的消息 ----
    def pending_add(self, session_key: str, payload: dict) -> int:
        s = self.Session()
        try:
            row = PendingMessage(session_key=session_key, payload=json.dumps(payload, ensure_ascii=False, default=_json_default),
                                 created_at=int(datetime.now().timestamp()))
            s.add(row)
            s.commit()
            return row.id
        finally:
            s.close()

    def pending_done(self, pending_id: int):
        s = self.Session()
        try:
            s.query(PendingMessage).filter(PendingMessage.id == pending_id).delete()
            s.commit()
        finally:
            s.close()

    def pending_clear(self, session_key: str = None):
        s = self.Session()
        try:
            q = s.query(PendingMessage)
            if session_key is not None:
                q = q.filter(PendingMessage.session_key == session_key)
            q.delete()
            s.commit()
        finally:
            s.close()

    def pending_all(self) -> list:
        """[(id, session_key, payload, created_at)],按先后顺序。"""
        s = self.Session()
        try:
            rows = s.query(PendingMessage).order_by(PendingMessage.id).all()
            return [(r.id, r.session_key, json.loads(r.payload), r.created_at) for r in rows]
        finally:
            s.close()

    # ---- 定时任务 ----
    def task_add(self, chat_id: str, anchor: str, kind: str, content: str, run_at: int = 0, daily_at: str = '', created_by: str = 'user') -> int:
        s = self.Session()
        try:
            row = Task(chat_id=str(chat_id), anchor=anchor or '', kind=kind, run_at=int(run_at), daily_at=daily_at, content=content, created_by=created_by)
            s.add(row)
            s.commit()
            return row.id
        finally:
            s.close()

    def task_list(self) -> list:
        s = self.Session()
        try:
            return s.query(Task).order_by(Task.run_at, Task.id).all()
        finally:
            s.close()

    def task_remove(self, task_id: int) -> bool:
        s = self.Session()
        try:
            n = s.query(Task).filter(Task.id == int(task_id)).delete()
            s.commit()
            return n > 0
        finally:
            s.close()

    def task_reschedule(self, task_id: int, run_at: int):
        s = self.Session()
        try:
            s.query(Task).filter(Task.id == int(task_id)).update({'run_at': int(run_at)})
            s.commit()
        finally:
            s.close()

    def sender_names(self, user_ids) -> dict:
        """这些人在本地消息里出现过的名字 {user_id: name}。"""
        user_ids = [str(u) for u in user_ids]
        if not user_ids:
            return {}
        s = self.Session()
        try:
            rows = (s.query(Message.sender_id, Message.sender_name)
                    .filter(Message.sender_id.in_(user_ids), Message.sender_name != '', Message.sender_name != '我').all())
            return {uid: name for uid, name in rows}
        finally:
            s.close()

    def mark_recalled(self, msg_id: str):
        """撤回后本地也标一下,聊天记录里不再显示原文。"""
        s = self.Session()
        try:
            s.query(Message).filter(Message.msg_id == str(msg_id)).update({'content': '[已撤回]'})
            s.commit()
        finally:
            s.close()

    # ---- agent 发出的消息 ----
    def mark_agent_sent(self, msg_id: str, chat_id: str):
        s = self.Session()
        try:
            if not s.get(AgentSent, str(msg_id)):
                s.add(AgentSent(msg_id=str(msg_id), chat_id=str(chat_id)))
                s.commit()
        finally:
            s.close()

    def agent_sent_ids(self, msg_ids) -> set:
        msg_ids = [str(m) for m in msg_ids if m]
        if not msg_ids:
            return set()
        s = self.Session()
        try:
            return {r.msg_id for r in s.query(AgentSent.msg_id).filter(AgentSent.msg_id.in_(msg_ids)).all()}
        finally:
            s.close()

    # ---- 补收 ----
    def catchup_range(self, chat_id: str, before_ts: int) -> tuple:
        """补收用: (起点, 起点之后本地已有的 position 集合)。起点是 before_ts 之前本地最后一条消息的 position,没有就是 0。
        只按 before_ts 之前的消息定起点: 长连接后来推到的新消息不会把中间漏掉的那段跳过去。"""
        s = self.Session()
        try:
            base = (s.query(func.max(Message.position))
                    .filter(Message.chat_id == str(chat_id), Message.position > 0, Message.create_time < int(before_ts)).scalar() or 0)
            have = {p for (p,) in s.query(Message.position).filter(Message.chat_id == str(chat_id), Message.position > base)}
            return base, have
        finally:
            s.close()

    def latest_message_time(self) -> int:
        s = self.Session()
        try:
            return int(s.query(func.max(Message.create_time)).filter(Message.position > 0).scalar() or 0)
        finally:
            s.close()

    def last_out_content(self, chat_id: str) -> str:
        """这个会话里最近一条我发出的消息内容。"""
        s = self.Session()
        try:
            row = (s.query(Message.content).filter(Message.chat_id == str(chat_id), Message.direction == 'out')
                   .order_by(desc(Message.create_time), desc(Message.id)).first())
            return (row[0] or '').strip() if row else ''
        finally:
            s.close()

    def messages_since(self, since_ts: int, limit: int = 500) -> list:
        """since_ts 之后的消息(按时间正序,最多 limit 条,取最新的那些)。每日回顾用。"""
        s = self.Session()
        try:
            rows = (_without_echo_twins(s.query(Message)).filter(Message.create_time >= int(since_ts))
                    .order_by(desc(Message.create_time), desc(Message.id)).limit(limit).all())
            rows.reverse()
            return rows
        finally:
            s.close()

    def get_message_by_id(self, msg_id: str, chat_id: str = None):
        """按消息 id 查找单条本地消息记录。"""
        s = self.Session()
        try:
            q = s.query(Message).filter(Message.msg_id == str(msg_id))
            if chat_id:
                q = q.filter(Message.chat_id == str(chat_id))
            return q.order_by(desc(Message.position), desc(Message.id)).first()
        finally:
            s.close()

    # ---- send_as_user 卡片跨进程回显账本 ----
    def card_echo_register(
        self,
        chat_id: str,
        *,
        uuid_str: str = '',
        fingerprint: str = '',
        om_id: str = '',
        in_flight: bool = True,
        ttl_s: int = 2400,
        now_ts: int = None,
    ) -> int:
        now = int(now_ts if now_ts is not None else datetime.now().timestamp())
        # 纯图表空正文绝不写入空串指纹
        clean_fp = (fingerprint or '').strip()
        s = self.Session()
        try:
            # 清理已过期且未绑定数字 ID 的陈旧记录
            s.query(CardEcho).filter(
                CardEcho.expires_at > 0,
                CardEcho.expires_at < now,
                CardEcho.numeric_msg_id == '',
                CardEcho.in_flight == 0,
            ).delete()
            row = CardEcho(
                chat_id=str(chat_id),
                uuid=(uuid_str or '').strip()[:64],
                om_id=(om_id or '').strip()[:64],
                numeric_msg_id='',
                fingerprint=clean_fp[:64],
                in_flight=1 if in_flight else 0,
                created_at=now,
                expires_at=now + max(2100, int(ttl_s)),
            )
            s.add(row)
            s.commit()
            return row.id
        except Exception:
            s.rollback()
            raise
        finally:
            s.close()

    def card_echo_complete(
        self,
        echo_id: int,
        *,
        om_id: str = '',
        in_flight: bool = False,
        remove: bool = False,
    ):
        s = self.Session()
        try:
            if remove:
                s.query(CardEcho).filter(CardEcho.id == int(echo_id)).delete()
            else:
                updates = {'in_flight': 1 if in_flight else 0}
                if om_id:
                    updates['om_id'] = str(om_id)[:64]
                s.query(CardEcho).filter(CardEcho.id == int(echo_id)).update(updates)
            s.commit()
        finally:
            s.close()

    def card_echo_has_in_flight(self, chat_id: str, now_ts: int = None) -> bool:
        now = int(now_ts if now_ts is not None else datetime.now().timestamp())
        s = self.Session()
        try:
            return (
                s.query(CardEcho.id)
                .filter(
                    CardEcho.chat_id.in_([str(chat_id), '*']),
                    CardEcho.in_flight == 1,
                    CardEcho.created_at >= now - 60,
                )
                .first()
                is not None
            )
        finally:
            s.close()

    def card_echo_match_and_promote(
        self,
        chat_id: str,
        numeric_msg_id: str,
        *,
        cid: str = '',
        fingerprint: str = '',
        now_ts: int = None,
    ):
        """检查 WS 回显是否属于我方发出的 send_as_user 卡片；命中即永久绑定 19 位数字 msg_id 并写入 AgentSent。"""
        now = int(now_ts if now_ts is not None else datetime.now().timestamp())
        cid_clean = (cid or '').strip()
        fp_clean = (fingerprint or '').strip()
        num_id = str(numeric_msg_id or '').strip()
        chat_s = str(chat_id)
        s = self.Session()
        try:
            # 1. 已永久提升过的数字消息 ID 直接精确命中（仅负责幂等重放，绝不参与其他新消息匹配）
            if num_id:
                existing = (
                    s.query(CardEcho)
                    .filter(CardEcho.chat_id == chat_s, CardEcho.numeric_msg_id == num_id)
                    .first()
                )
                if existing is not None:
                    return {'id': existing.id, 'om_id': existing.om_id, 'via': 'numeric_id'}

            # 2 & 3. 严格只查询未绑定（numeric_msg_id == ''）且未过期（expires_at >= now）记录，
            #        确保一条发送记录至多绑定 1 个数字 msg_id，绝不误吞未来真人同文案卡片！
            active = (
                s.query(CardEcho)
                .filter(
                    CardEcho.chat_id.in_([chat_s, '*']),
                    CardEcho.numeric_msg_id == '',
                    CardEcho.expires_at >= now,
                )
                .order_by(desc(CardEcho.id))
                .limit(200)
                .all()
            )
            # 精确 chat_id 优先于通配符 '*'
            ordered = sorted(active, key=lambda r: (0 if r.chat_id == chat_s else 1, -r.id))
            matched = None
            via = ''
            # 2. 优先匹配 uuid / cid 尾缀绑定（子串匹配限定 len>=8 防极短手工 --uuid 过宽命中）
            if cid_clean:
                for row in ordered:
                    if row.uuid and (
                        cid_clean == row.uuid
                        or (len(row.uuid) >= 8 and (cid_clean.endswith(row.uuid) or row.uuid in cid_clean))
                    ):
                        matched, via = row, 'uuid'
                        break
            # 3. 其次匹配非空内容 SHA-256 指纹
            if matched is None and fp_clean:
                for row in ordered:
                    if row.fingerprint and row.fingerprint == fp_clean:
                        matched, via = row, 'fingerprint'
                        break

            if matched is None:
                return None

            if num_id:
                matched.chat_id = chat_s
                matched.numeric_msg_id = num_id
                matched.expires_at = 0  # 首次命中即永久保留该数字 ID 绑定
                if not s.get(AgentSent, num_id):
                    s.add(AgentSent(msg_id=num_id, chat_id=chat_s))
            s.commit()
            return {'id': matched.id, 'om_id': matched.om_id, 'via': via}
        except Exception:
            s.rollback()
            raise
        finally:
            s.close()

    # ---- 跨进程替身卡片轮次状态 ----
    def turn_create(self, data: dict) -> str:
        s = self.Session()
        try:
            now = int(datetime.now().timestamp())
            # 顺手清理超过 24h 的历史轮次
            s.query(StandInTurn).filter(StandInTurn.created_at < now - 86400).delete()
            row = StandInTurn(
                turn_id=str(data['turn_id']),
                chat_id=str(data['chat_id']),
                trigger_msg_id=str(data.get('trigger_msg_id') or ''),
                thread_root_id=str(data.get('thread_root_id') or ''),
                open_chat_id=str(data.get('open_chat_id') or ''),
                target_kind=str(data.get('target_kind') or 'fallback'),
                target_om_id=str(data.get('target_om_id') or ''),
                target_thread_id=str(data.get('target_thread_id') or ''),
                reply_in_thread=1 if data.get('reply_in_thread') else 0,
                card_mode_active=1 if data.get('card_mode_active') else 0,
                thread_required=1 if data.get('thread_required') else 0,
                progress_om_id=str(data.get('progress_om_id') or ''),
                progress_closed=1 if data.get('progress_closed') else 0,
                external_card_sent=1 if data.get('external_card_sent') else 0,
                raw_footer=str(data.get('raw_footer') or ''),
                created_at=now,
                closed_at=0,
            )
            s.add(row)
            s.commit()
            return row.turn_id
        except Exception:
            s.rollback()
            raise
        finally:
            s.close()

    def turn_get(self, turn_id: str):
        if not turn_id:
            return None
        s = self.Session()
        try:
            r = s.get(StandInTurn, str(turn_id))
            if not r:
                return None
            return {
                'turn_id': r.turn_id,
                'chat_id': r.chat_id,
                'trigger_msg_id': r.trigger_msg_id,
                'thread_root_id': r.thread_root_id,
                'open_chat_id': r.open_chat_id,
                'target_kind': r.target_kind,
                'target_om_id': r.target_om_id,
                'target_thread_id': r.target_thread_id,
                'reply_in_thread': bool(r.reply_in_thread),
                'card_mode_active': bool(r.card_mode_active),
                'thread_required': bool(r.thread_required),
                'progress_om_id': r.progress_om_id,
                'progress_closed': bool(r.progress_closed),
                'external_card_sent': bool(r.external_card_sent),
                'raw_footer': r.raw_footer,
                'created_at': r.created_at,
                'closed_at': r.closed_at,
            }
        finally:
            s.close()

    def turn_set_progress(self, turn_id: str, progress_om_id: str):
        s = self.Session()
        try:
            s.query(StandInTurn).filter(StandInTurn.turn_id == str(turn_id)).update({
                'progress_om_id': str(progress_om_id),
                'progress_closed': 0,
            })
            s.commit()
        finally:
            s.close()

    def turn_claim_progress(self, turn_id: str):
        """原子条件认领进度卡（WHERE progress_closed=0），确保同一轮次至多消费/原地 PATCH 一次。"""
        s = self.Session()
        try:
            r = s.get(StandInTurn, str(turn_id))
            if not r or not r.progress_om_id or r.progress_closed:
                return None
            prog_id = r.progress_om_id
            updated = (
                s.query(StandInTurn)
                .filter(
                    StandInTurn.turn_id == str(turn_id),
                    StandInTurn.progress_closed == 0,
                    StandInTurn.progress_om_id == prog_id,
                )
                .update({'progress_closed': 1})
            )
            s.commit()
            return prog_id if updated == 1 else None
        except Exception:
            s.rollback()
            raise
        finally:
            s.close()

    def turn_mark_external_card_sent(self, turn_id: str):
        if not turn_id:
            return
        s = self.Session()
        try:
            s.query(StandInTurn).filter(StandInTurn.turn_id == str(turn_id)).update({'external_card_sent': 1})
            s.commit()
        finally:
            s.close()

    def turn_close(self, turn_id: str):
        if not turn_id:
            return
        s = self.Session()
        try:
            s.query(StandInTurn).filter(StandInTurn.turn_id == str(turn_id)).update({
                'closed_at': int(datetime.now().timestamp()),
            })
            s.commit()
        finally:
            s.close()
