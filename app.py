"""Kuro Command Chat: OpenAI turns a chat request into a task plan, then runs it on Kuro's MCP servers."""
import asyncio
import contextvars
import hmac
import json
import os
import time
import re
import uuid
import xml.etree.ElementTree as ET
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path

import httpx
from dotenv import load_dotenv
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from mcp import ClientSession, types
from mcp.client.streamable_http import streamable_http_client
from openai import AsyncOpenAI

import household as hh

load_dotenv(Path(__file__).with_name('.env'))
SERVERS = [u.strip() for u in os.getenv('MCP_SERVERS', 'http://192.168.10.10:8000/mcp,'
           'http://192.168.10.10:8002/mcp,http://192.168.10.13:8001/mcp').split(',') if u.strip()]
REGIONS = os.getenv('REGIONS', 'Kitchen,Cabinet,LivingRoom_receptionist,Bedroom,Entrance')
MODEL = os.getenv('OPENAI_MODEL', 'gpt-4.1-mini')
TRANSCRIBE_MODEL = os.getenv('TRANSCRIBE_MODEL', 'gpt-4o-mini-transcribe')
LOG = Path(os.getenv('KURO_LOG', Path(__file__).with_name('logs') / 'tasks.jsonl'))
BATTERY_HOURS = float(os.getenv('BATTERY_HOURS', '2'))  # Kuro has no battery sensor tool: estimate from run time
BATTERY_FILE = LOG.parent / 'battery-start'
APP_STARTED = time.time()
MAP_DIR = Path(os.getenv('KURO_MAP_DIR', Path(__file__).with_name('maps')))
CANCEL_TOOLS = ('cancel_navigation', 'cancel_pick', 'cancel_arm_motion')
MAX_STEPS = 40
MAX_AUDIO = 25 * 1024 * 1024
LONG = timedelta(hours=1)  # pick_object / detect_object can take minutes

app = FastAPI()


def require_user(request: Request):
    user = hh.read_session(request.cookies.get(hh.COOKIE))
    if not user:
        raise HTTPException(401, 'Sign in first.')
    request.state.user = user
    return user


api = APIRouter(dependencies=[Depends(require_user)])  # signed-in people only
STOP = asyncio.Event()
RUN_LOCK = asyncio.Lock()  # ponytail: one robot, so runs and reminders queue; no priority or pre-emption
SENDER = contextvars.ContextVar('sender', default=None)  # who asked for the run, for send_to_user  # ponytail: one global run; per-user runs if several people drive Kuro at once

# Face agent link: the head long-polls FACE_INBOX and posts messages to /api/face/outbox.
# With KURO_FACE_TOKEN set, the head must send it as X-Kuro-Token. Without it, only the robot's LAN may
# use the head link, so a public address (Tailscale Funnel, which proxies from 127.0.0.1) can't pose as Kuro.
FACE_TOKEN = os.getenv('KURO_FACE_TOKEN', '')
ROBOT_LAN = os.getenv('KURO_ROBOT_LAN', '192.168.10.')


def require_face(request: Request):
    if FACE_TOKEN:
        if not hmac.compare_digest(request.headers.get('x-kuro-token', ''), FACE_TOKEN):
            raise HTTPException(401, 'Robot token required.')
    elif not (request.client and request.client.host.startswith(ROBOT_LAN)):
        raise HTTPException(401, 'The robot link is open only to the robot network.')


FACE_INBOX = asyncio.Queue()
PENDING = {}         # message id -> Future resolved by the person's spoken reply
SUBSCRIBERS = set()  # (user id, queue) per open page
face_seen = -1e9     # monotonic time of the head's last poll
FACE_ONLINE_S = 40
SPEAK_SLACK_S = 15  # time for Kuro to say the message before the reply window counts
MESSAGE_TOOL = types.Tool(
    name='message_person',
    description='Say a message aloud through Kuro to the people near the robot (ask for help, pass on news) '
                'and optionally wait for their spoken reply. No motion.',
    inputSchema={'type': 'object', 'required': ['message'], 'properties': {
        'message': {'type': 'string', 'description': 'One polite sentence addressed to the people at the robot'},
        'wait_for_reply': {'type': 'boolean', 'default': True},
        'timeout_s': {'type': 'integer', 'minimum': 10, 'maximum': 180, 'default': 60}}})
SEND_TOOL = types.Tool(
    name='send_to_user',
    description="Send a text message to a household member's phone/web inbox (for people away from the robot). No motion.",
    inputSchema={'type': 'object', 'required': ['person', 'message'], 'properties': {
        'person': {'type': 'string', 'description': 'Household member name or alias'},
        'message': {'type': 'string', 'description': 'The message as they should read it'}}})


def broadcast(message):
    for user_id, queue in SUBSCRIBERS:
        if hh.for_user(message, user_id) or message.get('reply_to'):
            queue.put_nowait(message)


def send_to_user(person, text):
    user, sender = hh.resolve(person), SENDER.get()
    if not user:
        return {'ok': False, 'data': None, 'text': f'No household member called {person!r}.', 'images': []}
    own = sender and sender['id'] == user['id']  # a reminder to yourself comes from Kuro
    broadcast(hh.add_message(text, to=user['id'], from_name=sender['name'] if sender and not own else 'Kuro'))
    return {'ok': True, 'data': None, 'text': f'Sent to {user["name"]}.', 'images': []}


def face_online():
    return time.monotonic() - face_seen < FACE_ONLINE_S


async def message_person(message, wait_for_reply=True, timeout_s=60):
    if not face_online():
        return {'ok': False, 'data': None, 'text': 'Face agent offline: the robot head is not connected.', 'images': []}
    msg_id = uuid.uuid4().hex
    reply = asyncio.get_running_loop().create_future()
    if wait_for_reply:
        PENDING[msg_id] = reply
    try:
        await FACE_INBOX.put({'id': msg_id, 'text': message, 'wait_for_reply': bool(wait_for_reply), 'timeout_s': timeout_s,
                              'expires': time.monotonic() + (timeout_s if wait_for_reply else 30)})
        if not wait_for_reply:
            return {'ok': True, 'data': None, 'text': 'Queued for Kuro to say aloud.', 'images': []}
        try:
            ok, text = await asyncio.wait_for(reply, timeout_s + SPEAK_SLACK_S)
        except asyncio.TimeoutError:
            return {'ok': False, 'data': None, 'text': f'No reply within {timeout_s} s.', 'images': []}
        return {'ok': ok, 'data': None, 'text': ('Reply: ' if ok else '') + text, 'images': []}
    finally:
        PENDING.pop(msg_id, None)


@asynccontextmanager
async def mcp_session(url):
    async with httpx.AsyncClient(timeout=httpx.Timeout(5.0, read=None)) as http:
        async with streamable_http_client(url, http_client=http) as (read, write, _):
            async with ClientSession(read, write, read_timeout_seconds=LONG) as session:
                await session.initialize()
                yield session


async def discover():
    """Return ({tool_name: (url, tool)}, [server status]). First server wins on duplicate names."""
    async def one(url):
        try:
            async with mcp_session(url) as s:
                return url, (await asyncio.wait_for(s.list_tools(), 10)).tools, None
        except BaseException as exc:  # unreachable server must not break the others
            if isinstance(exc, asyncio.CancelledError):
                raise
            return url, [], repr(exc)[:200]
    results = await asyncio.gather(*(one(u) for u in SERVERS))
    tools, status = {}, []
    for url, found, error in results:
        status.append({'url': url, 'online': error is None, 'error': error,
                       'tools': [{'name': t.name, 'description': t.description or ''} for t in found]})
        for t in found:
            tools.setdefault(t.name, (url, t))
    status.append({'url': 'http://kuro-face/', 'name': 'Kuro face agent', 'online': face_online(),
                   'error': None, 'tools': [{'name': MESSAGE_TOOL.name, 'description': MESSAGE_TOOL.description}]})
    if face_online():
        tools[MESSAGE_TOOL.name] = (None, MESSAGE_TOOL)  # url None = handled locally
    tools[SEND_TOOL.name] = (None, SEND_TOOL)
    return tools, status


def encode_result(result):
    """MCP CallToolResult -> JSON-able dict with images as data URLs."""
    texts, images = [], []
    for item in result.content:
        if item.type == 'image':
            images.append(f'data:{item.mimeType};base64,{item.data}')
        elif item.type == 'text':
            texts.append(item.text)
    data = result.structuredContent
    ok = not result.isError and not (isinstance(data, dict) and data.get('success') is False)
    return {'ok': ok, 'data': data, 'text': '\n'.join(texts)[:4000], 'images': images}


async def call_tool(tools, name, args):
    if name not in tools:
        return {'ok': False, 'data': None, 'text': f'Unknown or offline tool: {name}', 'images': []}
    if name == MESSAGE_TOOL.name:
        if not isinstance(args.get('message'), str) or not args['message'].strip():
            return {'ok': False, 'data': None, 'text': 'message_person needs a message.', 'images': []}
        timeout = min(max(int(args.get('timeout_s') or 60), 10), 180)
        return await message_person(args['message'].strip()[:500], args.get('wait_for_reply', True), timeout)
    if name == SEND_TOOL.name:
        if not str(args.get('message', '')).strip():
            return {'ok': False, 'data': None, 'text': 'send_to_user needs a message.', 'images': []}
        return send_to_user(args.get('person', ''), str(args['message']).strip()[:1000])
    try:
        async with mcp_session(tools[name][0]) as s:
            return encode_result(await s.call_tool(name, args, read_timeout_seconds=LONG))
    except Exception as exc:
        return {'ok': False, 'data': None, 'text': f'{type(exc).__name__}: {exc}', 'images': []}


async def until_stopped(coro):
    """Run coro, but return None as soon as STOP is set (cancelling coro)."""
    task, stop = asyncio.ensure_future(coro), asyncio.ensure_future(STOP.wait())
    try:
        await asyncio.wait({task, stop}, return_when=asyncio.FIRST_COMPLETED)
        return task.result() if task.done() else None
    finally:
        for t in (task, stop):
            t.cancel()


async def execute(tools, plan):
    """Yield (event, payload). Steps run in order; a failing step ends the run unless stop_if_success
    (search step: failure means 'not here', success jumps to on_found; if every search step misses, on_not_found
    runs). repeat loops until Stop."""
    async def run(steps, offset):
        for i, step in enumerate(steps, offset):
            yield 'step', {'index': i}
            result = await until_stopped(call_tool(tools, step['tool'], step['args']))
            if result is None:
                yield 'stopped', {'index': i}
                return
            yield 'result', {'index': i, **result}
            if step.get('stop_if_success'):
                if result['ok']:
                    yield 'found', {'index': i}
                    return
            elif not result['ok']:
                yield 'failed', {'index': i}
                return

    steps, on_found, on_not_found = plan['plan'], plan.get('on_found', []), plan.get('on_not_found', [])
    searching = any(s.get('stop_if_success') for s in steps)
    while True:
        outcome = 'done'
        async for event, payload in run(steps, 0):
            if event in ('stopped', 'failed', 'found'):
                outcome = event
            yield event, payload
        if outcome == 'found':
            async for event, payload in run(on_found, len(steps)):
                yield event, payload
            return
        if outcome == 'done' and searching and on_not_found:
            yield 'not_found', {}
            async for event, payload in run(on_not_found, len(steps) + len(on_found)):
                yield event, payload
            return
        if outcome != 'done' or not plan.get('repeat') or not steps:
            return
        yield 'loop', {}


STEP_SCHEMA = {'type': 'object', 'additionalProperties': False,
               'required': ['tool', 'args_json', 'note', 'stop_if_success'],
               'properties': {'tool': {'type': 'string'},
                              'args_json': {'type': 'string', 'description': 'JSON object of tool arguments'},
                              'note': {'type': 'string', 'description': 'short human label for this step'},
                              'stop_if_success': {'type': 'boolean'}}}
SCHEDULE_SCHEMA = {'type': 'object', 'additionalProperties': False, 'required': ['at', 'daily'],
                   'properties': {'at': {'type': 'string', 'description': 'local time YYYY-MM-DDTHH:MM:SS, or "" to run now'},
                                  'daily': {'type': 'boolean'}}}
PLAN_SCHEMA = {'name': 'kuro_task', 'strict': True, 'schema': {
    'type': 'object', 'additionalProperties': False,
    'required': ['reply', 'plan', 'on_found', 'on_not_found', 'repeat', 'schedule'],
    'properties': {'reply': {'type': 'string'}, 'repeat': {'type': 'boolean'}, 'schedule': SCHEDULE_SCHEMA,
                   'plan': {'type': 'array', 'items': STEP_SCHEMA},
                   'on_found': {'type': 'array', 'items': STEP_SCHEMA},
                   'on_not_found': {'type': 'array', 'items': STEP_SCHEMA}}}}

SYSTEM = """You are Kuro, the Black Ping team's domestic mobile manipulator robot (RoboCup@Home).
Users chat with you in plain words. Turn each request into a task plan using ONLY the tools below,
then it is sent to the robot. Saved navigation regions (exact names): {regions}.

Tools (name, description, input schema):
{tools}

Rules:
- "reply": one or two friendly sentences telling the user what you will do (or answering them).
- "plan": ordered tool calls. args_json must be a JSON object matching the tool's input schema.
- Empty plan for chit-chat, questions you can answer, or when you must ask a clarifying question.
- Picture of a place: navigate_to_region there, set_neck_view front_view, wait_for_neck front_view,
  then get_camera_image. Picture of what you see now: just get_camera_image.
- Finding an object: for each likely region, navigate_to_region then detect_object with
  stop_if_success=true. Put follow-up steps in "on_found" (always get_detection_image; add pickup
  only if the user asked you to bring or pick it). stop_if_success is only for search steps.
- Patrol / guard / keep watching: a loop over regions with get_camera_image at each, repeat=true.
- Never plan pick_object or arm motion unless the user explicitly asks to pick up, bring, or move something.
- To tell, ask or notify people near the robot (ask someone for help, pass on a message), use
  message_person with one polite sentence addressed to them. If the user names a place or person's
  location, navigate there first. Messages relayed from the robot appear as
  "[Relayed by Kuro from someone at the robot]"; answer or act on them like any request.
- If a needed capability is not in the tool list, say so in reply and leave the plan empty.

People:
You are talking with {user}. Now it is {now} (local time).
Household members (name | also called | usual room | name in face recognition):
{household}
- Reminding or messaging YOURSELF ("remind me to buy milk at 2 pm", "remind me in 10 seconds"):
  one send_to_user step with person={user} and the reminder text, e.g. "Reminder: buy milk". No robot motion.
- Telling or reminding ANOTHER household member (e.g. "remind Mom to take her meds"): look for them at home
  first. Search EVERY region: their usual room first (if known), then all the other regions, each as
  navigate_to_region then find_person with stop_if_success=true. find_person's name is their name in face
  recognition exactly as listed above, and address them by their household name. on_found: message_person addressed to them that names who
  sent it, e.g. "Hi Mom, {user} reminds you to take your meds." with wait_for_reply=true.
  on_not_found: send_to_user to them with the same message, so it reaches their phone instead.
- Only when the user says the person is away or not home ("before he comes home", "he's at work"):
  skip the search and just send_to_user.
- on_not_found is only for a search that may miss; leave it empty otherwise.
- schedule: for "at 8 pm", "in 10 minutes", "in 30 seconds", "tomorrow morning" set schedule.at to that
  local time (YYYY-MM-DDTHH:MM:SS, worked out from the current time); daily=true for "every day". Otherwise
  at="" and daily=false. The plan then runs at that time; say the time in reply. A scheduled request
  still needs its steps in plan (a reminder is a send_to_user or message_person step).
- If a person isn't in the household list, ask who they mean (empty plan)."""


def tool_digest(tools):
    return '\n'.join(f'- {n}: {t.description} | {json.dumps(t.inputSchema.get("properties", {}))}'
                     for n, (_, t) in tools.items())


def household_digest():
    return '\n'.join(f'- {u["name"]} | {", ".join(u.get("aliases", [])) or "-"} | {u.get("room") or "unknown"} | '
                     f'{u.get("face_name") or u["name"]}' for u in hh.users()) or '(nobody yet)'


def system_prompt(tools, user):
    return SYSTEM.format(regions=REGIONS, tools=tool_digest(tools) or '(robot offline: no tools)', user=user['name'],
                         now=datetime.now().strftime('%A %Y-%m-%d %H:%M:%S'), household=household_digest())


PLAN_TIMEOUT_S = 60  # a stuck OpenAI call becomes an error message instead of endless "Thinking"


async def make_plan(tools, messages, user):
    client = AsyncOpenAI(timeout=PLAN_TIMEOUT_S, max_retries=1)
    system = system_prompt(tools, user)
    response = await client.chat.completions.create(
        model=MODEL, messages=[{'role': 'system', 'content': system}, *messages],
        response_format={'type': 'json_schema', 'json_schema': PLAN_SCHEMA})
    return finish_plan(json.loads(response.choices[0].message.content), user, messages)


def search_home(plan):
    """A plan that looks for a person is rebuilt here instead of trusting the model: every region, their usual
    room first, find_person with the name they are enrolled under in face recognition."""
    steps = plan['plan']
    searches = [s for s in steps if s['tool'] == 'find_person']
    if not searches or any(s['tool'] not in ('navigate_to_region', 'find_person') for s in steps):
        return
    names = [s['args'].get('name') for s in searches] + [s['args'].get('person') for s in plan['on_found'] + plan['on_not_found']
                                                         if s['tool'] == SEND_TOOL.name]
    person = next((p for p in map(hh.resolve, names) if p), None)
    face = (person.get('face_name') or person['name']) if person else searches[0]['args'].get('name')
    rooms = [r.strip() for r in REGIONS.split(',') if r.strip()]
    if person and person.get('room') in rooms:
        rooms.insert(0, rooms.pop(rooms.index(person['room'])))
    who = person['name'] if person else face
    plan['plan'] = [step for room in rooms for step in (
        {'tool': 'navigate_to_region', 'args': {'region': room}, 'note': f'Go to {room.replace("_", " ")}', 'stop_if_success': False},
        {'tool': 'find_person', 'args': {'name': face}, 'note': f'Look for {who}', 'stop_if_success': True})]


def finish_plan(plan, user, messages):
    for step in plan['plan'] + plan['on_found'] + plan['on_not_found']:
        try:
            step['args'] = json.loads(step.pop('args_json') or '{}')
        except json.JSONDecodeError:
            step['args'] = {}
    search_home(plan)
    if plan['schedule']['at'] and not plan['plan']:
        # A time with nothing to do: the planner meant a reminder for the person asking.
        request = next((m['content'] for m in reversed(messages) if m['role'] == 'user'), '')
        plan['plan'] = [{'tool': SEND_TOOL.name, 'args': {'person': user['name'], 'message': 'Reminder: ' + request},
                         'note': 'Send you the reminder', 'stop_if_success': False}]
    return plan


def sse(event, payload):
    return f'event: {event}\ndata: {json.dumps(payload)}\n\n'


def log(kind, **data):
    """Append one line to the task log; pictures are counted, not stored. Never breaks a task."""
    # ponytail: no rotation; logrotate or a size cap if it grows
    if 'images' in data:
        data['images'] = len(data['images'])
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open('a') as f:
            f.write(json.dumps({'time': time.strftime('%Y-%m-%dT%H:%M:%S'), 'kind': kind, **data}, default=str) + '\n')
    except OSError as exc:
        print('Task log not written:', exc)


SEARCH_TOOLS = {'confirm_object', 'get_object_pose'}  # plus every detect_* and find_* tool


def validate_plan(tools, plan):
    """A plan coming back from the browser: known tools, object args, sane size. Returns a clean copy."""
    schedule = plan.get('schedule') or {}
    clean = {'reply': str(plan.get('reply', '')), 'repeat': bool(plan.get('repeat')), 'plan': [], 'on_found': [], 'on_not_found': [],
             'schedule': {'at': str(schedule.get('at') or ''), 'daily': bool(schedule.get('daily'))}}
    for key in ('plan', 'on_found', 'on_not_found'):
        steps = plan.get(key) or []
        if not isinstance(steps, list):
            raise ValueError(f'{key} must be a list')
        for step in steps:
            if not isinstance(step, dict) or step.get('tool') not in tools:
                raise ValueError(f'Unknown or offline tool: {step.get("tool") if isinstance(step, dict) else step!r}')
            if not isinstance(step.get('args', {}), dict):
                raise ValueError(f'Arguments for {step["tool"]} must be an object')
            # Only a search can end a run early: the planner sometimes flags every step, and a successful
            # drive then ends "Go to the bedroom and take a picture" before the picture.
            search = step['tool'] in SEARCH_TOOLS or step['tool'].startswith(('detect_', 'find_'))
            clean[key].append({'tool': step['tool'], 'args': step.get('args', {}), 'note': str(step.get('note', ''))[:200],
                               'stop_if_success': bool(step.get('stop_if_success')) and search})
    if len(clean['plan']) + len(clean['on_found']) + len(clean['on_not_found']) > MAX_STEPS:
        raise ValueError(f'A plan may have at most {MAX_STEPS} steps')
    return clean


async def run_plan(tools, plan, request_text='', user=None):
    """Execute a plan one run at a time, logging every result. Yields (event, payload)."""
    async with RUN_LOCK:
        STOP.clear()
        SENDER.set(user)
        who = user['name'] if user else None
        log('run', request=request_text, user=who, plan=plan)
        outcome = 'done'
        steps = plan['plan'] + plan['on_found'] + plan.get('on_not_found', [])
        async for event, payload in execute(tools, plan):
            if event == 'result':
                log('result', tool=steps[payload['index']]['tool'], **{k: v for k, v in payload.items() if k != 'data'})
            elif event in ('found', 'failed', 'stopped'):
                outcome = event
            yield event, payload
        log('outcome', request=request_text, user=who, outcome=outcome)


async def run_events(tools, plan, request_text='', user=None):
    async for event, payload in run_plan(tools, plan, request_text, user):
        yield sse(event, payload)


def schedule_plan(user, request_text, plan):
    reminder = hh.add_reminder(user['id'], request_text, plan, plan['schedule']['at'], plan['schedule']['daily'])
    log('scheduled', request=request_text, user=user['name'], at=reminder['at'], daily=reminder['daily'])
    return reminder


@api.get('/api/tools')
async def list_tools():
    return (await discover())[1]


@api.post('/api/chat')
async def chat(body: dict, request: Request):
    """Plan a reply. With auto_run the plan runs at once; otherwise it waits for POST /api/run."""
    messages = [{'role': m['role'], 'content': str(m['content'])} for m in body.get('messages', [])
                if m.get('role') in ('user', 'assistant')][-20:]
    request_text = next((m['content'] for m in reversed(messages) if m['role'] == 'user'), '')

    async def stream():
        try:
            tools, _ = await discover()
            user = request.state.user
            plan = await make_plan(tools, messages, user)
            log('plan', request=request_text, user=user['name'], plan=plan, auto_run=bool(body.get('auto_run')))
            yield sse('plan', plan)
            if plan['plan'] and body.get('auto_run') and plan['schedule']['at']:
                yield sse('scheduled', schedule_plan(user, request_text, plan))
            elif plan['plan'] and body.get('auto_run'):
                async for line in run_events(tools, plan, request_text, user):
                    yield line
            elif plan['plan']:
                yield sse('awaiting_approval', {})
        except Exception as exc:
            log('error', request=request_text, message=str(exc))
            yield sse('error', {'message': f'{type(exc).__name__}: {exc}'})
        yield sse('done', {})
    return StreamingResponse(stream(), media_type='text/event-stream')


@api.post('/api/run')
async def run(body: dict, request: Request):
    """Run (or schedule) a plan the user approved, possibly with steps removed."""
    user, request_text = request.state.user, str(body.get('request', ''))[:500]

    async def stream():
        try:
            tools, _ = await discover()
            plan = validate_plan(tools, body.get('plan') or {})
            if plan['schedule']['at']:
                yield sse('scheduled', schedule_plan(user, request_text, plan))
            else:
                async for line in run_events(tools, plan, request_text, user):
                    yield line
        except Exception as exc:
            log('error', message=str(exc))
            yield sse('error', {'message': f'{type(exc).__name__}: {exc}'})
        yield sse('done', {})
    return StreamingResponse(stream(), media_type='text/event-stream')


@api.post('/api/cancel')
async def cancel(body: dict, request: Request):
    """The user declined a plan: only logged, nothing reached the robot."""
    log('cancelled', request=str(body.get('request', ''))[:500], user=request.state.user['name'])
    return {'ok': True}


async def read_tools(tools, names):
    """Call read-only tools in parallel: {name: data or None}. A missing or failing tool gives None."""
    names = [n for n in names if n in tools]
    results = await asyncio.gather(*(call_tool(tools, n, {}) for n in names))
    return {n: r for n, r in zip(names, results)}


@api.get('/api/status')
def flat_pose(data):
    """The real nav server nests the position (robot_pose: {x, y, yaw}); the mock puts it at the top."""
    return {**data, **(data.get('robot_pose') or {})} if isinstance(data, dict) else data


async def robot_status(parts: str = 'pose,image'):
    """Pose and/or a fresh camera frame (parts=image for the live view); read-only tools only."""
    tools, _ = await discover()
    wanted = {'pose': 'get_robot_pose', 'image': 'get_camera_image'}
    got = await read_tools(tools, [wanted[p] for p in parts.split(',') if p in wanted])
    pose, camera = got.get('get_robot_pose'), got.get('get_camera_image')
    return {'pose': flat_pose(pose['data']) if pose and pose['ok'] else None, 'pose_error': pose and not pose['ok'] and pose['text'],
            'image': camera['images'][0] if camera and camera['ok'] and camera['images'] else None,
            'image_error': camera and not camera['ok'] and camera['text']}


def battery_estimate(now=None):
    """Count BATTERY_HOURS down from the later of the Jetson's boot and the last 'Battery swapped'."""
    # ponytail: a timer, not a sensor; replace with a get_battery tool reading the base's battery topic
    now = now or time.time()
    try:
        start = now - float(Path('/proc/uptime').read_text().split()[0])
    except (OSError, ValueError):
        start = APP_STARTED
    try:
        start = max(start, float(BATTERY_FILE.read_text()))
    except (OSError, ValueError):
        pass
    left = max(0., BATTERY_HOURS * 3600 - (now - start))
    return {'percent': round(left / (BATTERY_HOURS * 36), 1), 'minutes_left': round(left / 60), 'estimated': True}


@api.post('/api/battery/reset')
async def battery_reset():
    BATTERY_FILE.parent.mkdir(parents=True, exist_ok=True)
    BATTERY_FILE.write_text(str(time.time()))
    log('battery_reset')
    return battery_estimate()


@api.get('/api/robot')
async def robot_details():
    """Pose, vision status (held object, neck) and battery for the status page."""
    # ponytail: battery shows unknown until Kuro has a get_battery tool (or a topic behind one)
    tools, _ = await discover()
    got = await read_tools(tools, ['get_robot_pose', 'get_status', 'get_battery'])
    data = {n: r['data'] if r['ok'] else None for n, r in got.items()}
    return {'pose': flat_pose(data.get('get_robot_pose')), 'vision': data.get('get_status'),
            'battery': data.get('get_battery') if 'get_battery' in tools else battery_estimate()}


def read_map():
    """The Nav2 map copied from robot-base: resolution and origin from map.yaml, waypoints from waypoints.xml."""
    yaml = MAP_DIR / 'map.yaml'
    if not yaml.exists():
        return None
    text = yaml.read_text()
    resolution = re.search(r'^resolution:\s*([-\d.e]+)', text, re.M)
    origin = re.search(r'^origin:\s*\[\s*([-\d.e]+)\s*,\s*([-\d.e]+)', text, re.M)
    image = re.search(r'^image:\s*(\S+)', text, re.M)
    waypoints = []
    if (MAP_DIR / 'waypoints.xml').exists():
        for point in ET.parse(MAP_DIR / 'waypoints.xml').getroot().iter('Waypoint'):
            try:
                waypoints.append({'name': point.findtext('Name', '').strip(), 'x': float(point.findtext('Pos_x')),
                                  'y': float(point.findtext('Pos_y'))})
            except (TypeError, ValueError):
                continue  # a waypoint without coordinates
    return {'resolution': float(resolution[1]) if resolution else .05,
            'origin': [float(origin[1]), float(origin[2])] if origin else [0., 0.],
            'image': MAP_DIR / (image[1].strip('\'"') if image else 'map.pgm'), 'waypoints': waypoints}


@api.get('/api/map')
async def map_info():
    found = read_map()
    if not found:
        return {'available': False}
    return {'available': True, 'resolution': found['resolution'], 'origin': found['origin'],
            'waypoints': found['waypoints'], 'has_image': found['image'].is_file()}


@api.get('/api/map-image')
async def map_image():
    """The Nav2 pgm, or the drawn map.png from cute_map.py; no-cache so a new map shows on the next open."""
    found = read_map()
    if not found or not found['image'].is_file():
        return Response(status_code=404)
    kind = 'image/png' if found['image'].suffix == '.png' else 'image/x-portable-graymap'
    return FileResponse(found['image'], media_type=kind, headers={'Cache-Control': 'no-cache'})


@api.get('/api/tasks')
async def recent_tasks(n: int = 10):
    """The last n task outcomes from the task log, newest first."""
    try:
        lines = LOG.read_text().splitlines()[-2000:]
    except OSError:
        return []
    out = []
    for line in reversed(lines):
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if entry.get('kind') in ('outcome', 'cancelled'):
            out.append({'time': entry['time'], 'request': entry.get('request', ''), 'outcome': entry.get('outcome', 'cancelled')})
            if len(out) >= min(n, 50):
                break
    return out


@api.post('/api/transcribe')
async def transcribe(request: Request):
    """Browser microphone recording (raw webm/ogg/mp4 bytes) to text."""
    audio = await request.body()
    if not audio or len(audio) > MAX_AUDIO:
        return Response('Recording is empty or larger than 25 MB.', status_code=400)
    kind = request.headers.get('content-type', 'audio/webm').split(';')[0]
    suffix = {'audio/ogg': 'ogg', 'audio/mp4': 'mp4', 'audio/mpeg': 'mp3', 'audio/wav': 'wav'}.get(kind, 'webm')
    result = await AsyncOpenAI().audio.transcriptions.create(model=TRANSCRIBE_MODEL, file=(f'speech.{suffix}', audio, kind))
    return {'text': result.text.strip()}


@app.get('/api/face/inbox', dependencies=[Depends(require_face)])
async def face_inbox():
    """Long-poll for the robot head: the next message to say aloud, or 204 after 25 s."""
    global face_seen
    face_seen = time.monotonic()
    deadline = time.monotonic() + 25
    try:
        while True:  # skip messages whose task already timed out or was stopped
            message = await asyncio.wait_for(FACE_INBOX.get(), max(deadline - time.monotonic(), .01))
            if time.monotonic() < message['expires'] and (not message['wait_for_reply'] or message['id'] in PENDING):
                return {k: v for k, v in message.items() if k != 'expires'}
    except asyncio.TimeoutError:
        return Response(status_code=204)
    finally:
        face_seen = time.monotonic()


@app.post('/api/face/outbox', dependencies=[Depends(require_face)])
async def face_outbox(body: dict):
    """A message from the robot head: a reply to message_person (reply_to) or one the person asked to send."""
    text, reply_to, error = str(body.get('text', '')).strip()[:2000], body.get('reply_to'), bool(body.get('error'))
    if not text:
        return Response(status_code=400)
    future = PENDING.get(reply_to)
    if future and not future.done():
        future.set_result((not error, text))
    name = str(body.get('to') or '').strip()[:40]
    person = hh.resolve(name) if name else None
    if name and not person:
        text = f'(for {name}) {text}'  # unknown name: everyone sees it, so it still reaches someone
    message = hh.add_message(text, to=person['id'] if person else '*', from_name='Kuro', reply_to=reply_to, error=error)
    broadcast(message)
    return {'ok': True, 'to': person['name'] if person else 'everyone'}


@api.get('/api/events')
async def events(request: Request):
    """Browser stream of this person's messages: robot messages, inbox messages, message_person replies."""
    queue, user_id = asyncio.Queue(), request.state.user['id']
    for message in hh.inbox(user_id, unread=True):  # the page skips ids it already has
        queue.put_nowait(message)
    entry = (user_id, queue)
    SUBSCRIBERS.add(entry)

    async def stream():
        try:
            while not await request.is_disconnected():
                try:
                    yield sse('face', await asyncio.wait_for(queue.get(), 15))
                except asyncio.TimeoutError:
                    yield 'event: ping\ndata: {}\n\n'  # the page reopens the stream when these stop (dead Tailscale link)
        finally:
            SUBSCRIBERS.discard(entry)
    return StreamingResponse(stream(), media_type='text/event-stream')


@api.post('/api/stop')
async def stop():
    STOP.set()
    tools, _ = await discover()
    names = [n for n in CANCEL_TOOLS if n in tools]
    results = await asyncio.gather(*(call_tool(tools, n, {}) for n in names))
    return {n: r['ok'] for n, r in zip(names, results)}


# --- People, inbox, reminders ---------------------------------------------------------
def login_response(user):
    response = JSONResponse(hh.public(user))
    response.set_cookie(hh.COOKIE, hh.make_session(user['id']), max_age=hh.SESSION_DAYS * 86400, httponly=True, samesite='lax')
    return response


@app.get('/api/people')
async def people():
    """Names for the sign-in screen; setup=True until the first person exists."""
    everyone = hh.users()
    return {'setup': not everyone, 'people': [{'id': u['id'], 'name': u['name']} for u in everyone]}


@app.post('/api/setup')
async def setup(body: dict):
    if hh.users():
        raise HTTPException(403, 'Kuro is already set up.')
    if not hmac.compare_digest(str(body.get('code', '')).strip(), hh.setup_code()):
        raise HTTPException(401, 'Wrong setup code. It is printed in the server log and saved in data/setup-code.')
    try:
        user = hh.add_user(body, admin=True)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    (hh.DATA / 'setup-code').unlink(missing_ok=True)
    log('user_added', user=user['name'], by='setup')
    return login_response(user)


@app.post('/api/login')
async def login(body: dict):
    user, error = hh.check_pin(str(body.get('id', '')), body.get('pin'))
    if error:
        raise HTTPException(401, error)
    return login_response(user)


@app.post('/api/logout')
async def logout():
    response = JSONResponse({'ok': True})
    response.delete_cookie(hh.COOKIE)
    return response


@api.get('/api/me')
async def me(request: Request):
    return hh.public(request.state.user)


def require_admin(request: Request):
    if not request.state.user.get('admin'):
        raise HTTPException(403, 'Only an admin can change the household.')


@api.get('/api/users')
async def list_users():
    return [hh.public(u) for u in hh.users()]


@api.post('/api/users', dependencies=[Depends(require_admin)])
async def create_user(body: dict, request: Request):
    try:
        user = hh.add_user(body, admin=bool(body.get('admin')))
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    log('user_added', user=user['name'], by=request.state.user['name'])
    return hh.public(user)


@api.patch('/api/users/{user_id}')
async def edit_user(user_id: str, body: dict, request: Request):
    me_ = request.state.user
    if not me_.get('admin'):  # people may only change their own PIN
        if user_id != me_['id'] or set(body) - {'pin'}:
            raise HTTPException(403, 'You can only change your own PIN.')
    try:
        return hh.public(hh.update_user(user_id, body))
    except KeyError:
        raise HTTPException(404, 'No such person.')
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@api.delete('/api/users/{user_id}', dependencies=[Depends(require_admin)])
async def remove_user(user_id: str, request: Request):
    if user_id == request.state.user['id']:
        raise HTTPException(400, 'You cannot remove yourself.')
    try:
        hh.delete_user(user_id)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {'ok': True}


@api.get('/api/inbox')
async def get_inbox(request: Request, unread: int = 0):
    return hh.inbox(request.state.user['id'], unread=bool(unread))[-100:]


@api.post('/api/inbox/read')
async def read_inbox(body: dict, request: Request):
    hh.mark_read(request.state.user['id'], set(map(str, body.get('ids', []))))
    return {'ok': True}


@api.get('/api/reminders')
async def list_reminders(request: Request):
    user, names = request.state.user, {u['id']: u['name'] for u in hh.users()}
    mine = [r for r in hh.reminders() if user.get('admin') or r['owner'] == user['id']]
    return [{'id': r['id'], 'request': r['request'], 'at': r['at'], 'daily': r['daily'], 'owner': names.get(r['owner'], '?'),
             'reply': r['plan'].get('reply', '')} for r in sorted(mine, key=lambda r: r['at'])]


@api.delete('/api/reminders/{reminder_id}')
async def cancel_reminder(reminder_id: str, request: Request):
    user = request.state.user
    reminder = next((r for r in hh.reminders() if r['id'] == reminder_id), None)
    if not reminder or not (user.get('admin') or reminder['owner'] == user['id']):
        raise HTTPException(404, 'No such reminder.')
    hh.remove_reminder(reminder_id)
    log('reminder_cancelled', request=reminder['request'], user=user['name'])
    return {'ok': True}


def summarize_run(plan, results, outcome):
    """One line for the owner's inbox: what happened, using the last useful results."""
    steps = plan['plan'] + plan['on_found'] + plan.get('on_not_found', [])
    who = next((s['args'].get('name') for s in steps if s['tool'] == 'find_person'), None) or 'They'
    said = [f'{who} replied: "{r["text"][7:]}"' if r['text'].startswith('Reply: ') else r['text']
            for i, r in results if steps[i]['tool'] in ('message_person', 'send_to_user')]
    if outcome == 'found' and said:
        return said[-1]
    if outcome == 'found':
        return 'Done.'
    searched = [steps[i]['args'].get('region') for i, r in results if steps[i]['tool'] == 'navigate_to_region' and r['ok']]
    if outcome == 'done' and any(s.get('stop_if_success') for s in steps):  # every search step missed
        missed = f'Could not find {who.lower() if who == "They" else who} at home' + (f' (looked in {", ".join(searched)})' if searched else '')
        fallback = [r for i, r in results if i >= len(plan['plan']) + len(plan['on_found'])]
        if fallback and all(r['ok'] for r in fallback):
            return missed + ', so it was sent to their phone instead.'
        return missed + '.'
    if outcome == 'done':
        return said[-1] if said else 'Done.'
    last = results[-1][1]['text'] if results else 'nothing ran'
    return f'Stopped: {last[:200]}'


async def run_reminder(reminder, now=None):
    owner = hh.get(reminder['owner'])
    late = (now or datetime.now()) - datetime.fromisoformat(reminder['at'])
    if late > timedelta(hours=2):
        text = f'Missed reminder ({reminder["request"]}): Kuro was off at {reminder["at"][11:16]}.'
        log('reminder_missed', request=reminder['request'])
    else:
        try:
            tools, _ = await discover()
            plan = validate_plan(tools, reminder['plan'])
            results, outcome = [], 'done'
            async for event, payload in run_plan(tools, plan, reminder['request'], owner):
                if event == 'result':
                    results.append((payload['index'], payload))
                elif event in ('found', 'failed', 'stopped'):
                    outcome = event
            steps = plan['plan'] + plan['on_found'] + plan['on_not_found']
            if results and all(r['ok'] and steps[i]['tool'] == SEND_TOOL.name and hh.resolve(steps[i]['args'].get('person')) == owner
                               for i, r in results):
                hh.finish(reminder, now)  # a reminder to yourself already arrived; no "it was sent" note
                return
            text = f'Reminder "{reminder["request"]}": {summarize_run(plan, results, outcome)}'
        except Exception as exc:
            text = f'Reminder "{reminder["request"]}" could not run: {exc}'
    hh.finish(reminder, now)
    if owner:
        broadcast(hh.add_message(text, to=owner['id'], from_name='Kuro'))


async def reminder_loop():
    while True:
        for reminder in hh.due():
            try:
                await run_reminder(reminder)
            except Exception as exc:  # one broken reminder must not stop the others
                print('Reminder failed:', exc)
                hh.finish(reminder)
        await asyncio.sleep(5)


@app.on_event('startup')
async def start_reminders():
    if not hh.users():
        print(f'\n  Kuro is not set up yet. Setup code: {hh.setup_code()}\n', flush=True)
    asyncio.get_running_loop().create_task(reminder_loop())


app.include_router(api)
app.mount('/', StaticFiles(directory=Path(__file__).with_name('static'), html=True), name='static')
