"""离线测试: python -m unittest dev.test_outgoing"""
import unittest
from unittest.mock import AsyncMock, Mock, patch

from larkx.agent.dispatcher import AgentDispatcher
from larkx.config import load_config
from larkx.listener import Listener
from larkx.proto.compose import message_request
from larkx.storage import Storage
from larkx.web.schemas import TriggersIn


class OutgoingTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.t = TriggersIn(prefix='!ask', group_at_only=True).model_dump()
        self.listener = Listener(cfg={'triggers': self.t})
        self.listener.SELF_ECHO_WAIT = 0
        self.listener.client = Mock()
        self.listener.client.is_self_chat.return_value = False
        self.listener.storage = Storage('sqlite://')
        self.addCleanup(self.listener.storage.close)
        self.d = self.listener.dispatcher = AgentDispatcher(None, None, cfg=self.listener.cfg)
        self.msg = dict(chat_id='1', msg_id='2', from_id='3', chat_type=1, content=' !ask question', position=1)

    def test_filters(self):
        with patch.dict('os.environ', {}, clear=True):
            self.assertFalse(load_config()['triggers']['outgoing_enabled'])
        self.assertFalse(self.d.should_handle(self.msg, '3', outgoing=True))
        self.t['outgoing_enabled'] = True
        self.assertFalse(self.d.should_handle(self.msg, '3'))
        for text in ('!ask ', 'hello', '/ai question'):
            self.assertFalse(self.d.should_handle(dict(self.msg, content=text), '3', outgoing=True))
        for rule in [dict(prefix=''), dict(prefix=' '), dict(dm_enabled=False), dict(chat_types=['group']),
                     dict(include_chats=['9']), dict(exclude_chats=['1']), dict(include_senders=['9']),
                     dict(exclude_senders=['3']), dict(keywords=['missing'])]:
            with patch.dict(self.t, rule):
                self.assertEqual(self.d.check(self.msg, '3', outgoing=True), 'skip')
        group = dict(self.msg, chat_type=2)
        self.assertFalse(self.d.should_handle(group, '4'))
        self.assertTrue(self.d.should_handle(dict(group, at_me=True), '4'))
        self.assertTrue(self.d.should_handle(self.msg, '4'))

    async def test_manual(self):
        self.t['outgoing_enabled'] = True
        self.d._enqueue = AsyncMock()
        for kind in (1, 2, 3):
            msg = dict(self.msg, chat_type=kind)
            flags = await self.listener._manual_triggers(msg)
            self.assertEqual(flags, (False, True))
            await self.d.submit(msg, my_user_id='3', outgoing=flags[1])
            self.d._enqueue.assert_awaited_once_with(msg, '', '')
            self.d._enqueue.reset_mock()
        self.listener.client.is_self_chat.return_value = True
        self.assertEqual(await self.listener._manual_triggers(self.msg), (False, False))
        self.t['self_chat_enabled'] = True
        self.assertEqual(await self.listener._manual_triggers(self.msg), (True, False))
        self.listener.client.is_self_chat.return_value = None
        self.assertEqual(await self.listener._manual_triggers(self.msg), (False, False))

    async def test_echo(self):
        self.t['outgoing_enabled'] = True
        cid = message_request('1', text=self.msg['content']).cid
        self.assertIsNone(await self.listener._manual_triggers(dict(self.msg, cid=cid)))
        st = self.listener.storage
        st.save_sent('2', '1', self.msg['content'], '3')
        self.assertIsNone(await self.listener._manual_triggers(self.msg))
        self.assertTrue(st.save_message(self.msg))
        self.assertFalse(st.save_message(self.msg))
