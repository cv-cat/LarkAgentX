from datetime import datetime
from sqlalchemy import BigInteger, Column, DateTime, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import declarative_base
Base = declarative_base()


class Message(Base):
    __tablename__ = 'messages'
    id = Column(Integer, primary_key=True, autoincrement=True)
    msg_id = Column(String(32), nullable=False)
    chat_id = Column(String(32), nullable=False, index=True)
    chat_name = Column(String(256), default='')
    chat_type = Column(Integer, default=0)
    scope = Column(String(8), default='chat')
    anchor = Column(String(32), default='', index=True)
    root_id = Column(String(32), default='')
    parent_id = Column(String(32), default='')
    sender_id = Column(String(32), default='')
    sender_name = Column(String(256), default='')
    msg_type = Column(Integer, default=0)
    msg_type_name = Column(String(32), default='')
    content = Column(Text, default='')
    content_data = Column(Text, default='')
    position = Column(Integer, default=0)
    create_time = Column(BigInteger, default=0)
    direction = Column(String(4), default='in')
    stored_at = Column(DateTime, default=datetime.now)
    __table_args__ = (UniqueConstraint('msg_id', 'chat_id', name='uq_msg_chat'), Index('ix_chat_anchor_time', 'chat_id', 'anchor', 'create_time'))


class Chat(Base):
    __tablename__ = 'chats'
    chat_id = Column(String(32), primary_key=True)
    name = Column(String(256), default='')
    chat_type = Column(Integer, default=0)
    last_position = Column(Integer, default=0)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)


class AgentSession(Base):
    __tablename__ = 'agent_sessions'

    session_key = Column(String(80), primary_key=True)
    chat_id = Column(String(32), default='', index=True)
    anchor = Column(String(32), default='')
    agent_session_id = Column(String(64), default='')
    started = Column(Integer, default=0)
    msg_count = Column(Integer, default=0)
    created_at = Column(DateTime, default=datetime.now)
    last_active = Column(DateTime, default=datetime.now, onupdate=datetime.now)


class PendingMessage(Base):
    """交给 agent、还没处理完的消息。处理完就删;重启后接着处理。"""
    __tablename__ = 'pending_messages'
    id = Column(Integer, primary_key=True, autoincrement=True)
    session_key = Column(String(80), nullable=False)
    payload = Column(Text, nullable=False)
    created_at = Column(BigInteger, default=0)


class Task(Base):
    """定时任务。once: 到 run_at 执行一次;daily: 每天 daily_at(HH:MM)执行。到点后交给创建它的那个会话的 agent。"""
    __tablename__ = 'tasks'
    id = Column(Integer, primary_key=True, autoincrement=True)
    chat_id = Column(String(32), nullable=False)
    anchor = Column(String(32), default='')
    kind = Column(String(8), nullable=False)
    run_at = Column(BigInteger, default=0)
    daily_at = Column(String(5), default='')
    content = Column(Text, nullable=False)
    created_by = Column(String(8), default='user')
    created_at = Column(DateTime, default=datetime.now)


class AgentSent(Base):
    """agent 发出的消息,聊天记录里据此标出来。"""
    __tablename__ = 'agent_sent'
    msg_id = Column(String(32), primary_key=True)
    chat_id = Column(String(32), default='')


class CardEcho(Base):
    """send_as_user 卡片跨进程回显防自触发账本（uuid/cid 绑定 + 19 位数字 ID 提升 + 内容指纹 + 发送中屏障）。"""
    __tablename__ = 'card_echo_ledger'
    id = Column(Integer, primary_key=True, autoincrement=True)
    chat_id = Column(String(64), nullable=False, index=True)
    uuid = Column(String(64), default='', index=True)
    om_id = Column(String(64), default='')
    numeric_msg_id = Column(String(64), default='', index=True)
    fingerprint = Column(String(64), default='', index=True)
    in_flight = Column(Integer, default=0)
    created_at = Column(BigInteger, default=0)
    expires_at = Column(BigInteger, default=0)


class StandInTurn(Base):
    """Listener 与 Agent CLI 子进程共享的替身卡片轮次上下文与进度卡原子认领表。"""
    __tablename__ = 'stand_in_turns'
    turn_id = Column(String(64), primary_key=True)
    chat_id = Column(String(64), nullable=False, index=True)
    trigger_msg_id = Column(String(64), default='')
    thread_root_id = Column(String(64), default='')
    open_chat_id = Column(String(64), default='')
    target_kind = Column(String(16), default='fallback')
    target_om_id = Column(String(64), default='')
    target_thread_id = Column(String(64), default='')
    reply_in_thread = Column(Integer, default=0)
    card_mode_active = Column(Integer, default=0)
    thread_required = Column(Integer, default=0)
    progress_om_id = Column(String(64), default='')
    progress_closed = Column(Integer, default=0)
    external_card_sent = Column(Integer, default=0)
    raw_footer = Column(Text, default='')
    created_at = Column(BigInteger, default=0)
    closed_at = Column(BigInteger, default=0)
