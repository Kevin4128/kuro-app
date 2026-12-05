"""Self-check: real MCP round trip against a fake Kuro server, plus executor control flow."""
import asyncio
import threading
import time
from typing import Any

import uvicorn
from mcp.server.fastmcp import FastMCP, Image

import json
import tempfile
from pathlib import Path

import app
import household as hh
import mock_robot

PORT = 8765
fake = FastMCP('fake kuro', port=PORT, stateless_http=True, json_response=True)
fake_calls = []


@fake.tool()
def navigate_to_region(region: str) -> dict[str, Any]:
    fake_calls.append(region)
    return {'success': True, 'region': region}


@fake.tool()
def detect_object(object_description: str) -> dict[str, Any]:
    return {'success': fake_calls[-1] == 'Bedroom'}


@fake.tool()
def get_camera_image() -> Image:
    return Image(data=b'\x89PNG fake', format='png')


async def collect(tools, plan):
    return [(e, p) async for e, p in app.execute(tools, plan)]


async def main():
    hh.DATA = Path(tempfile.mkdtemp())
    app.SERVERS = [f'http://127.0.0.1:{PORT}/mcp', 'http://127.0.0.1:1/mcp']  # second one is offline
    tools, status = await app.discover()
    assert set(tools) == {'navigate_to_region', 'detect_object', 'get_camera_image', 'send_to_user'}, tools
    assert [s['online'] for s in status] == [True, False, False]  # + face agent row

    step = lambda tool, args={}, stop=False: {'tool': tool, 'args': args, 'stop_if_success': stop}
    nav = lambda r: step('navigate_to_region', {'region': r})
    detect = step('detect_object', {'object_description': 'bottle'}, True)

    # Picture: image comes back as a data URL.
    events = await collect(tools, {'plan': [nav('Kitchen'), step('get_camera_image')]})
    image = [p for e, p in events if e == 'result'][1]['images'][0]
    assert image.startswith('data:image/png;base64,'), image

    # Search: Kitchen miss keeps going, Bedroom hit jumps to on_found and skips Entrance.
    fake_calls.clear()
    events = await collect(tools, {'plan': [nav('Kitchen'), detect, nav('Bedroom'), detect, nav('Entrance'), detect],
                                   'on_found': [step('get_camera_image')]})
    assert fake_calls == ['Kitchen', 'Bedroom'], fake_calls
    assert ('found', {'index': 3}) in events and events[-1][1]['index'] == 6, events

    # Failure of a normal step ends the run.
    events = await collect(tools, {'plan': [step('no_such_tool'), nav('Kitchen')]})
    assert events[-1] == ('failed', {'index': 0}), events

    # Patrol: repeat loops until Stop.
    app.STOP.clear()
    fake_calls.clear()
    seen = []

    async def patrol():
        async for e, p in app.execute(tools, {'plan': [nav('Kitchen'), nav('Bedroom')], 'repeat': True}):
            seen.append(e)
            if seen.count('loop') == 2:
                app.STOP.set()
    await asyncio.wait_for(patrol(), 10)
    assert seen[-1] == 'stopped' and len(fake_calls) >= 4, (seen, fake_calls)

    # Face agent: offline fails fast; online, a polled message gets its spoken reply.
    msg = step('message_person', {'message': 'Could someone buy milk?', 'timeout_s': 10})
    assert (await app.call_tool({'message_person': (None, app.MESSAGE_TOOL)}, 'message_person', msg['args']))['text'].startswith('Face agent offline')
    app.face_seen = time.monotonic()
    tools, status = await app.discover()
    assert 'message_person' in tools and status[-1]['online'], status[-1]

    async def head():  # what the face agent does: poll, then answer
        polled = await app.face_inbox()
        assert polled['text'] == 'Could someone buy milk?' and 'expires' not in polled, polled
        await app.face_outbox({'text': 'Sure, I will get it', 'reply_to': polled['id']})
    head_task = asyncio.create_task(head())
    events = await collect(tools, {'plan': [msg]})
    await head_task
    assert events[-1][1]['ok'] and events[-1][1]['text'] == 'Reply: Sure, I will get it', events

    # A timed-out message is never spoken later.
    app.SPEAK_SLACK_S = 0
    assert (await app.message_person('anyone?', True, .05))['text'].startswith('No reply')
    assert app.FACE_INBOX.qsize() == 1 and not app.PENDING

    # Approval: a plan from the browser is checked before anything reaches the robot, and runs are logged.
    for bad in ({'plan': [step('rm_rf')]}, {'plan': [{'tool': 'navigate_to_region', 'args': 'Kitchen'}]},
                {'plan': [nav('Kitchen')] * 41}):
        try:
            app.validate_plan(tools, bad)
            raise AssertionError(f'accepted {bad}')
        except ValueError:
            pass
    app.LOG = Path(tempfile.mkdtemp()) / 'tasks.jsonl'
    plan = app.validate_plan(tools, {'reply': 'ok', 'plan': [nav('Kitchen'), step('get_camera_image')], 'extra': 1})
    lines = [line async for line in app.run_events(tools, plan, 'picture please')]
    assert any(line.startswith('event: result') for line in lines)
    logged = [json.loads(line) for line in app.LOG.read_text().splitlines()]
    assert [e['kind'] for e in logged] == ['run', 'result', 'result', 'outcome'], logged
    assert logged[2]['images'] == 1 and logged[-1]['outcome'] == 'done', logged

    # The offline mock robot looks like Kuro: three servers, and the bottle search stops in the Bedroom.
    app.SERVERS = [f'http://127.0.0.1:{p}/mcp' for p in (8100, 8101, 8102)]
    tools, status = await app.discover()
    assert [s['online'] for s in status[:3]] == [True, True, True], status
    assert {'navigate_to_region', 'detect_object', 'get_camera_image', 'pick_object', 'get_robot_pose'} <= set(tools)
    mock_robot.NAV_SECONDS = 0
    search = {'plan': [x for room in ('Kitchen', 'Bedroom', 'Entrance')
                       for x in (nav(room), step('detect_object', {'object_description': 'my bottle'}, True))],
              'on_found': [step('get_detection_image')]}
    events = await collect(tools, search)
    assert ('found', {'index': 3}) in events and events[-1][1]['images'][0].startswith('data:image/svg+xml'), events[-2:]

    # Status page: the map files parse, the pose moves while driving, and recent tasks come from the log.
    app.MAP_DIR = Path(tempfile.mkdtemp())
    mock_robot.write_mock_map(app.MAP_DIR)
    info = await app.map_info()
    assert info['available'] and info['has_image'] and info['resolution'] == .05 and info['origin'] == [-1.0, -2.0], info
    assert [w['name'] for w in info['waypoints']] == mock_robot.REGIONS and info['waypoints'][0]['x'] == 5.8, info
    assert (app.MAP_DIR / 'map.pgm').read_bytes().startswith(b'P5\n160 120\n255\n')
    mock_robot.NAV_SECONDS = 2  # slow enough that the mid-drive pose is read mid-drive on the Jetson too
    drive = asyncio.create_task(app.call_tool(tools, 'navigate_to_region', {'region': 'Entrance'}))
    await asyncio.sleep(.3)
    middle = (await app.robot_details())['pose']
    assert (await drive)['ok']
    end = await app.robot_details()
    assert 0.3 < middle['x'] < 2.9 and end['pose']['x'] == 0.3 and end['pose']['y'] == 0.0, (middle, end)
    assert end['battery']['percent'] < 87 and end['vision']['neck_view'] == 'idle_view', end
    app.BATTERY_FILE = app.LOG.parent / 'battery-start'
    now = time.time()
    app.BATTERY_FILE.write_text(str(now - 60))  # swapped a minute ago, so after boot even on a freshly booted Jetson
    assert abs(app.battery_estimate(now)['percent'] - 100 * (1 - 60 / (app.BATTERY_HOURS * 3600))) < .1
    assert (await app.battery_reset())['percent'] > 99.9
    assert (await app.recent_tasks(5))[0] == {'time': logged[-1]['time'], 'request': 'picture please', 'outcome': 'done'}
    await household_checks(tools)
    print('ok')


async def household_checks(tools):
    from datetime import datetime, timedelta
    from fastapi import HTTPException

    # Logins: first run makes an admin once; PINs hashed; five wrong PINs lock; cookies can't be forged.
    assert (await app.people())['setup']
    try:
        await app.setup({'name': 'Kevin', 'pin': '1234', 'code': 'guess'})
        raise AssertionError('setup without the code')
    except HTTPException as exc:
        assert exc.status_code == 401
    kevin = hh.public(hh.read_session((await app.setup({'name': 'Kevin', 'pin': '1234', 'code': hh.setup_code()})).headers['set-cookie'].split('=', 1)[1].split(';')[0]))
    assert kevin['name'] == 'Kevin' and kevin['admin'], kevin
    try:
        await app.setup({'name': 'Eve', 'pin': '0000'})
        raise AssertionError('setup ran twice')
    except HTTPException as exc:
        assert exc.status_code == 403
    mom = hh.add_user({'name': 'Mom', 'pin': '4321', 'aliases': 'mum, mother', 'room': 'Bedroom'})
    assert '4321' not in (hh.DATA / 'users.json').read_text()
    assert hh.check_pin(mom['id'], '4321')[0]['name'] == 'Mom'
    for _ in range(5):
        assert hh.check_pin(mom['id'], '0000')[0] is None
    assert 'Try again' in hh.check_pin(mom['id'], '4321')[1]  # locked even with the right PIN
    hh.failures.clear()
    token = hh.make_session(mom['id'])
    assert hh.read_session(token)['name'] == 'Mom' and hh.read_session(token[:-1] + 'x') is None
    assert hh.read_session(token.replace(mom['id'], kevin['id'])) is None
    assert hh.read_session(hh.make_session(mom['id'], now=time.time() - 31 * 86400)) is None
    assert hh.resolve(' MUM ')['name'] == 'Mom' and hh.resolve('dad') is None

    # stop_if_success only counts on search steps: a flagged drive must not end the run before the picture.
    flag = lambda tool, args: {'tool': tool, 'args': args, 'note': '', 'stop_if_success': True}
    flagged = app.validate_plan(tools, {'reply': '', 'plan': [flag('navigate_to_region', {'region': 'Bedroom'}),
                                                             flag('get_camera_image', {})], 'on_found': []})
    assert [s['stop_if_success'] for s in flagged['plan']] == [False, False], flagged

    # A time with no steps becomes a reminder sent to the person asking.
    raw = {'reply': 'I will remind you at 2 pm.', 'repeat': False, 'plan': [], 'on_found': [], 'on_not_found': [],
           'schedule': {'at': '2026-12-06T14:00:00', 'daily': False}}
    fixed = app.finish_plan(raw, kevin, [{'role': 'user', 'content': 'remind me to buy milk at 2pm'}])
    search = {**raw, 'schedule': {'at': '', 'daily': False}, 'plan': [{'tool': 'find_person', 'args_json': '{"name": "mother"}', 'note': '', 'stop_if_success': True}]}
    hh.update_user(mom['id'], {'face_name': 'Mom Lee'})
    searched = app.finish_plan(search, kevin, [])['plan']  # rebuilt: every room, usual room first, enrolled name
    assert [s['args'].get('region') for s in searched[::2]][0] == 'Bedroom' and len(searched) == 2 * len(app.REGIONS.split(','))
    assert {s['args']['name'] for s in searched[1::2]} == {'Mom Lee'} and all(s['stop_if_success'] for s in searched[1::2])
    hh.update_user(mom['id'], {'face_name': 'Mom'})
    assert fixed['plan'][0]['tool'] == 'send_to_user' and fixed['plan'][0]['args'] == {'person': 'Kevin', 'message': 'Reminder: remind me to buy milk at 2pm'}

    # The planner is told who is asking and who lives here.
    prompt = app.system_prompt(tools, kevin)
    assert 'talking with Kevin' in prompt and '- Mom | mum, mother | Bedroom | Mom' in prompt, prompt[-600:]

    # The head link needs the token once one is configured.
    app.FACE_TOKEN = 'robot-secret'
    for headers, ok in (({}, False), ({'x-kuro-token': 'nope'}, False), ({'x-kuro-token': 'robot-secret'}, True)):
        request = type('R', (), {'headers': headers})()
        try:
            app.require_face(request)
            assert ok, headers
        except HTTPException:
            assert not ok, headers
    app.FACE_TOKEN = ''
    # No token: only the robot LAN, never the Funnel proxy on 127.0.0.1.
    for host, ok in (('192.168.10.12', True), ('127.0.0.1', False)):
        request = type('R', (), {'headers': {}, 'client': type('C', (), {'host': host})()})()
        try:
            app.require_face(request)
            assert ok, host
        except HTTPException:
            assert not ok, host

    # Robot -> one person: only Kevin's inbox gets it; unknown names go to everyone, marked.
    await app.face_outbox({'text': 'Buy milk', 'to': 'kevin'})
    await app.face_outbox({'text': 'Dinner', 'to': 'Grandpa'})
    assert [m['text'] for m in hh.inbox(kevin['id'])] == ['Buy milk', '(for Grandpa) Dinner']
    assert [m['text'] for m in hh.inbox(mom['id'], unread=True)] == ['(for Grandpa) Dinner']
    hh.mark_read(mom['id'], {m['id'] for m in hh.inbox(mom['id'])})
    assert hh.inbox(mom['id'], unread=True) == [] and len(hh.inbox(kevin['id'], unread=True)) == 2

    # Web user -> another user's inbox, signed with the sender.
    app.SENDER.set(mom)
    assert (await app.call_tool(tools, 'send_to_user', {'person': 'Kevin', 'message': 'Come home'}))['ok']
    assert hh.inbox(kevin['id'])[-1]['from_name'] == 'Mom'

    # Reminder: at its time Kuro searches for Mom (Kitchen miss, Bedroom hit) and tells her; Kevin gets the outcome.
    app.SERVERS = [f'http://127.0.0.1:{p}/mcp' for p in (8100, 8101, 8102)]
    mock_robot.NAV_SECONDS = 0
    tools, _ = await app.discover()
    app.face_seen = -1e9  # head offline: message_person fails, and Kevin is told so
    step = lambda tool, args={}, stop=False: {'tool': tool, 'args': args, 'note': '', 'stop_if_success': stop}
    plan = {'reply': 'At 08:00', 'plan': [step('navigate_to_region', {'region': 'Kitchen'}), step('find_person', {'name': 'Mom'}, True),
                                          step('navigate_to_region', {'region': 'Bedroom'}), step('find_person', {'name': 'Mom'}, True)],
            'on_found': [step('send_to_user', {'person': 'Mom', 'message': 'Kevin reminds you to take your meds'})],
            'schedule': {'at': (datetime.now() + timedelta(minutes=5)).strftime('%Y-%m-%dT%H:%M'), 'daily': True}}
    plan = app.validate_plan(tools, plan)
    reminder = app.schedule_plan(kevin, 'remind mum to take her meds', plan)
    assert hh.due() == [] and hh.due(datetime.now() + timedelta(minutes=6))[0]['id'] == reminder['id']
    await app.run_reminder(reminder, now=datetime.fromisoformat(reminder['at']))
    assert mock_robot.state['region'] == 'Bedroom'
    note = hh.inbox(kevin['id'])[-1]['text']
    assert note.startswith('Reminder "remind mum to take her meds": Sent to Mom'), note
    assert hh.inbox(mom['id'])[-1]['text'] == 'Kevin reminds you to take your meds'
    assert hh.reminders()[0]['at'] > reminder['at']  # daily: moved to tomorrow
    # Mom not at home: Kevin hears where Kuro looked.
    mock_robot.PEOPLE['Mom'] = 'Entrance'
    await app.run_reminder(hh.reminders()[0], now=datetime.fromisoformat(hh.reminders()[0]['at']))
    assert 'Could not find Mom at home (looked in Kitchen, Bedroom).' in hh.inbox(kevin['id'])[-1]['text'], hh.inbox(kevin['id'])[-1]
    # ...and with a fallback, the message goes to her phone instead.
    before = len(hh.inbox(mom['id']))
    fallback = {**plan, 'schedule': {'at': '', 'daily': False},
                'on_not_found': [step('send_to_user', {'person': 'Mom', 'message': 'Kevin reminds you to take your meds'})]}
    events = await collect(tools, app.validate_plan(tools, fallback))
    assert ('not_found', {}) in events and events[-1][1]['ok'] and len(hh.inbox(mom['id'])) == before + 1, events[-3:]
    results = [(p['index'], p) for e, p in events if e == 'result']
    assert app.summarize_run(app.validate_plan(tools, fallback), results, 'done').endswith('so it was sent to their phone instead.')
    # Kuro was off for hours: reported as missed, not run late.
    hh.remove_reminder(hh.reminders()[0]['id'])
    late = hh.add_reminder(kevin['id'], 'late one', plan, (datetime.now() + timedelta(minutes=1)).strftime('%Y-%m-%dT%H:%M'), False)
    await app.run_reminder(late, now=datetime.now() + timedelta(hours=3))
    assert hh.inbox(kevin['id'])[-1]['text'].startswith('Missed reminder') and hh.reminders() == []


if __name__ == '__main__':
    server = uvicorn.Server(uvicorn.Config(fake.streamable_http_app(), port=PORT, log_level='warning'))
    threading.Thread(target=server.run, daemon=True).start()
    mocks = [uvicorn.Server(uvicorn.Config(m.streamable_http_app(), port=p, log_level='warning'))
             for p, m in mock_robot.make_servers().items()]
    for s in mocks:
        threading.Thread(target=s.run, daemon=True).start()
    while not (server.started and all(s.started for s in mocks)):
        time.sleep(.05)
    asyncio.run(main())
