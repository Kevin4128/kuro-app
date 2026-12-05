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
    app.SERVERS = [f'http://127.0.0.1:{PORT}/mcp', 'http://127.0.0.1:1/mcp']  # second one is offline
    tools, status = await app.discover()
    assert set(tools) == {'navigate_to_region', 'detect_object', 'get_camera_image'}, tools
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
    # Robot messages are kept for pages that connect later; replies are not.
    await app.face_outbox({'text': 'Reminder: buy milk'})
    assert [m['text'] for m in app.RECENT][-1] == 'Reminder: buy milk' and all(not m['reply_to'] for m in app.RECENT)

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
    mock_robot.NAV_SECONDS = .6
    drive = asyncio.create_task(app.call_tool(tools, 'navigate_to_region', {'region': 'Entrance'}))
    await asyncio.sleep(.3)
    middle = (await app.robot_details())['pose']
    assert (await drive)['ok']
    end = await app.robot_details()
    assert 0.3 < middle['x'] < 2.9 and end['pose']['x'] == 0.3 and end['pose']['y'] == 0.0, (middle, end)
    assert end['battery']['percent'] < 87 and end['vision']['neck_view'] == 'idle_view', end
    app.BATTERY_FILE = app.LOG.parent / 'battery-start'
    app.BATTERY_FILE.write_text(str(time.time() + 1e6 - 3600))  # swapped an hour before 'now' below
    assert abs(app.battery_estimate(time.time() + 1e6)['percent'] - 50) < 1
    assert (await app.battery_reset())['percent'] > 99.9
    assert (await app.recent_tasks(5))[0] == {'time': logged[-1]['time'], 'request': 'picture please', 'outcome': 'done'}
    print('ok')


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
