import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import web_chat
from chat import mission_input


class WebInput(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.link = web_chat.WebChatLink('')  # empty URL: no polling thread, nothing sent
        patcher = patch.object(web_chat, 'LINK', self.link)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.link.start(asyncio.get_running_loop())

    async def test_link_not_started_keeps_plain_input(self):
        web_chat.LINK.loop = None
        async def ready_read():
            return 'hello'
        self.assertEqual(await mission_input(ready_read(), None), 'hello')

    async def test_web_message_interrupts_waiting_input(self):
        cancelled = asyncio.Event()

        async def waiting_read():
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        task = asyncio.create_task(mission_input(waiting_read(), None))
        await asyncio.sleep(0)
        self.link.inbox.put_nowait({'id': 'm1', 'text': 'buy milk'})
        self.assertEqual(await asyncio.wait_for(task, 1), {'_web_message': True, 'id': 'm1', 'text': 'buy milk'})
        self.assertTrue(cancelled.is_set())

    async def test_speech_wins_and_web_message_waits_for_next_input(self):
        self.link.inbox.put_nowait({'id': 'm1', 'text': 'buy milk'})

        async def ready_read():
            return 'hello'
        reading = ready_read()
        # Both are ready in the same step; speech is returned and the message stays queued.
        self.assertEqual(await mission_input(reading, None), 'hello')
        self.assertEqual(self.link.inbox.get_nowait()['id'], 'm1')

    async def test_message_is_spoken_and_next_utterance_is_the_reply(self):
        from chat import status_chat_loop
        inputs = asyncio.Queue()
        said = []

        class Status:
            source = 'test'

            def __init__(self):
                self.events = asyncio.Queue()
                self.current = SimpleNamespace(status='IDLE', revision=1, source='test')

            async def set(self, target, expected_revision=None):
                self.current = SimpleNamespace(status=target, revision=self.current.revision + 1, source='test')
                self.events.put_nowait(self.current)
                return True
        status = Status()
        self.link.send = AsyncMock(return_value=True)

        async def read(*args, **kwargs):
            return await inputs.get()
        voice = SimpleNamespace(read=read, hold=AsyncMock(), follow_status=AsyncMock(), set_awake=AsyncMock(), wait_for_doorbell=AsyncMock(),
                                activity=asyncio.Queue())
        bot = Mock(reply=AsyncMock())
        args = SimpleNamespace(url='http://test', model=None, speak=True, mission_client=None)

        def request(url, operation, payload=None):
            if operation == 'status':
                return {'robotStatus': {'revision': status.current.revision}}
            if operation == 'say':
                said.append(payload['text'])
                return {'synthetic': True}
        with patch('chat.Chatbot', return_value=bot), patch('chat.request', side_effect=request), \
                patch('chat.wait_for_speech', new=AsyncMock(return_value=True)):
            task = asyncio.create_task(status_chat_loop(args, status, voice=voice))
            try:
                started = self.link.inbox
                async with asyncio.timeout(2):
                    while self.link.inbox is started:  # status_chat_loop starts the link with a fresh inbox
                        await asyncio.sleep(.01)
                self.link.inbox.put_nowait({'id': 'm1', 'text': 'Could someone buy milk?', 'timeout_s': 60})
                async with asyncio.timeout(2):
                    while not said:
                        await asyncio.sleep(.01)
                inputs.put_nowait('Sure, I will get it')
                async with asyncio.timeout(2):
                    while not self.link.send.await_count or len(said) < 2:
                        await asyncio.sleep(.01)
                self.assertEqual(said, ['Message from the web chat: Could someone buy milk?', 'Okay, I will pass that on.'])
                self.link.send.assert_awaited_once_with('Sure, I will get it', reply_to='m1')
                bot.reply.assert_not_awaited()
                # The reply window is used up: the next utterance goes to the agent as usual.
                inputs.put_nowait('/quit')
                self.assertEqual(await asyncio.wait_for(task, 2), 0)
            finally:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
