"""Link to Kuro Command Chat, the web chat on the Jetson.

The web chat queues messages for Kuro to say aloud; this module long-polls for them in a daemon
thread and hands them to the asyncio loop through `inbox`. Replies and messages people ask Kuro to
pass on go back with `send`. Every failure is logged and swallowed: the voice agent never depends on it.
Set KURO_CHAT_URL to change the endpoint, or to an empty string to turn the link off. Set KURO_CHAT_TOKEN when
the web chat requires one (KURO_FACE_TOKEN on the server).
"""
import asyncio
import json
import os
import sys
import threading
import time
from urllib.request import Request, urlopen

HEADERS = {'X-Kuro-Token': os.environ['KURO_CHAT_TOKEN']} if os.environ.get('KURO_CHAT_TOKEN') else {}

POLL_TIMEOUT_S = 35  # the server answers within 25 s
RETRY_S = 5


class WebChatLink:
    def __init__(self, base_url):
        self.base_url = base_url.rstrip('/')
        self.inbox = None  # an asyncio.Queue for the loop that called start()
        self.loop = None
        self._thread = None

    def start(self, loop):
        """Deliver messages to `loop` from now on (each status loop or test run brings its own)."""
        self.loop, self.inbox = loop, asyncio.Queue()
        if self.base_url and self._thread is None:
            self._thread = threading.Thread(target=self._poll_forever, name='web-chat-link', daemon=True)
            self._thread.start()

    def active(self):
        """True when started on the running loop."""
        try:
            return self.inbox is not None and self.loop is asyncio.get_running_loop()
        except RuntimeError:
            return False

    def _deliver(self, inbox, message):
        if inbox is self.inbox:
            inbox.put_nowait(message)

    def _poll_forever(self):
        failing = False
        while True:
            loop, inbox = self.loop, self.inbox
            if loop is None or loop.is_closed():
                time.sleep(RETRY_S)
                continue
            try:
                with urlopen(Request(self.base_url + '/api/face/inbox', headers=HEADERS), timeout=POLL_TIMEOUT_S) as response:
                    body = response.read() if response.status == 200 else b''
                if failing:
                    print('Web chat link connected.', flush=True)
                    failing = False
                if body:
                    message = json.loads(body)
                    if isinstance(message, dict) and isinstance(message.get('text'), str) and message.get('id'):
                        loop.call_soon_threadsafe(self._deliver, inbox, message)
            except Exception as error:  # offline web chat, closed loop, bad JSON: retry quietly
                if not failing:
                    print('Web chat link unavailable (retrying): ' + str(error)[:200], file=sys.stderr, flush=True)
                    failing = True
                time.sleep(RETRY_S)

    def _post(self, payload):
        request = Request(self.base_url + '/api/face/outbox', json.dumps(payload).encode(),
                          {'Content-Type': 'application/json', **HEADERS})
        with urlopen(request, timeout=5) as response:
            return response.status == 200

    async def send(self, text, reply_to=None, error=False, to=''):
        """Post a message to the web chat, to one household member (`to`, a name) or everyone.
        Returns False instead of raising when it is unreachable."""
        if not self.base_url:
            return False
        try:
            return await asyncio.to_thread(self._post, dict(text=text, reply_to=reply_to, error=error, to=to))
        except Exception as failure:
            print('Web chat message not sent: ' + str(failure)[:200], file=sys.stderr, flush=True)
            return False


LINK = WebChatLink(os.environ.get('KURO_CHAT_URL', 'http://192.168.10.13:7860'))
