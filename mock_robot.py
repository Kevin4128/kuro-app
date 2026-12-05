"""Offline stand-in for Kuro: its three MCP servers plus a fake face agent, for developing without the robot.

    python3 mock_robot.py            # nav :8100, human :8101, vision :8102, face agent -> http://127.0.0.1:7861
Type a line and press Enter to send it to the web chat as if someone asked Kuro to; start it with @Name to address one person.
Tool names and arguments mirror the real servers (robot-base :8000/:8002, Jetson :8001).
"""
import argparse
import asyncio
import math
import json
import os
import threading
import time
import urllib.request
from pathlib import Path
from html import escape
from typing import Any, Literal

import uvicorn
from mcp.server.fastmcp import FastMCP, Image

REGIONS = ['Kitchen', 'Cabinet', 'LivingRoom_receptionist', 'Bedroom', 'Entrance', 'inspect']
POSES = {'Kitchen': (5.8, 2.8), 'Cabinet': (4.9, 0.4), 'LivingRoom_receptionist': (2.5, -0.7),
         'Bedroom': (2.9, 1.7), 'Entrance': (0.3, 0.0), 'inspect': (1.5, 1.0)}
OBJECTS = {'Kitchen': ['apple', 'red cup', 'can'], 'Cabinet': ['cereal box'], 'LivingRoom_receptionist': ['remote', 'cushion'],
           'Bedroom': ['water bottle', 'book'], 'Entrance': ['umbrella'], 'inspect': []}
ROOM_COLOURS = {'Kitchen': '#ffe7b8', 'Cabinet': '#e6dccb', 'LivingRoom_receptionist': '#d9f0e3', 'Bedroom': '#e3e4fb',
                'Entrance': '#f3e1e6', 'inspect': '#e9eef3'}
NAV_SECONDS = 2.0
PEOPLE = {'Kevin': 'LivingRoom_receptionist', 'Mom': 'Bedroom'}  # enrolled faces and where they are
state = {'region': 'Entrance', 'pose': [*POSES['Entrance'], 0.0], 'detection': None, 'neck': 'idle_view', 'holding': None,
         'battery': 87.0}
# The mock floor plan: 8 m x 6 m at 5 cm per pixel, origin at (-1, -2) in the map frame.
MAP_RES, MAP_ORIGIN, MAP_W, MAP_H = 0.05, (-1.0, -2.0), 160, 120
WALLS = [((-0.8, -1.8), (6.8, -1.8)), ((6.8, -1.8), (6.8, 3.8)), ((6.8, 3.8), (-0.8, 3.8)), ((-0.8, 3.8), (-0.8, -1.8)),
         ((4.0, -1.8), (4.0, 0.0)), ((4.0, 1.2), (4.0, 3.8)), ((1.6, 1.0), (1.6, 3.8)), ((1.6, 1.0), (2.2, 1.0)),
         ((3.4, 1.0), (4.0, 1.0))]


def write_mock_map(folder):
    """A Nav2-style map (P5 pgm + yaml) and a wp_map_tools waypoints.xml, like the files on robot-base ~/maps."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    pixels = bytearray([254]) * (MAP_W * MAP_H)

    def cell(x, y):
        return int((x - MAP_ORIGIN[0]) / MAP_RES), MAP_H - 1 - int((y - MAP_ORIGIN[1]) / MAP_RES)
    for (x0, y0), (x1, y1) in WALLS:
        for t in range(400):
            cx, cy = cell(x0 + (x1 - x0) * t / 399, y0 + (y1 - y0) * t / 399)
            for dx in (0, 1):
                if 0 <= cx + dx < MAP_W and 0 <= cy < MAP_H:
                    pixels[cy * MAP_W + cx + dx] = 0
    (folder / 'map.pgm').write_bytes(b'P5\n%d %d\n255\n' % (MAP_W, MAP_H) + bytes(pixels))
    (folder / 'map.yaml').write_text(f'image: map.pgm\nmode: trinary\nresolution: {MAP_RES}\n'
                                     f'origin: [{MAP_ORIGIN[0]}, {MAP_ORIGIN[1]}, 0]\nnegate: 0\noccupied_thresh: 0.65\nfree_thresh: 0.25\n')
    points = ''.join(f'<Waypoint><Name>{n}</Name><Pos_x>{x}</Pos_x><Pos_y>{y}</Pos_y><Pos_z>0</Pos_z>'
                     f'<Ori_x>0</Ori_x><Ori_y>0</Ori_y><Ori_z>0</Ori_z><Ori_w>1</Ori_w></Waypoint>' for n, (x, y) in POSES.items())
    (folder / 'waypoints.xml').write_text(f'<?xml version="1.0"?>\n<Waterplus>{points}</Waterplus>\n')


def scene_svg(title, items, highlight=None):
    """A drawn 'camera frame' of the current room; browsers show image/svg+xml data URLs directly."""
    room = state['region']
    boxes = ''.join(
        f'<g><rect x="{60 + i * 170}" y="250" width="140" height="110" rx="12" fill="{"#f28fa6" if item == highlight else "#ffffff"}" '
        f'stroke="#1d2b4f" stroke-width="3"/><text x="{130 + i * 170}" y="312" font-size="18" text-anchor="middle">{escape(item)}</text></g>'
        for i, item in enumerate(items))
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="640" height="420" viewBox="0 0 640 420" font-family="sans-serif" fill="#1d2b4f">'
            f'<rect width="640" height="420" fill="{ROOM_COLOURS.get(room, "#eee")}"/><rect y="360" width="640" height="60" fill="#c9b79c"/>'
            f'<text x="24" y="44" font-size="26" font-weight="700">{escape(title)}</text>'
            f'<text x="24" y="74" font-size="15">mock camera · {escape(room)} · {time.strftime("%H:%M:%S")}</text>{boxes}</svg>').encode()


def matches(description, item):
    words = [w for w in description.lower().replace('the ', ' ').replace('a ', ' ').split() if len(w) > 2]
    return any(w.rstrip('s') in item for w in words)


def make_servers():
    nav = FastMCP('mock region navigation', stateless_http=True, json_response=True, log_level='WARNING')
    human = FastMCP('mock human vision', stateless_http=True, json_response=True, log_level='WARNING')
    vision = FastMCP('mock Jetson object vision', stateless_http=True, json_response=True, log_level='WARNING')

    # --- robot-base navigation (:8000 on Kuro) ---
    @nav.tool()
    async def navigate_to_region(region: str) -> dict[str, Any]:
        """Navigate to a named waypoint loaded from XML by wp_map_tools; no object search or approach."""
        if region not in REGIONS:
            return {'success': False, 'code': 'INVALID_REGION', 'message': f'Unknown waypoint {region!r}', 'regions': REGIONS}
        (x0, y0, _), (x1, y1) = state['pose'], POSES[region]
        yaw = math.atan2(y1 - y0, x1 - x0) if (x0, y0) != (x1, y1) else state['pose'][2]
        steps = 20
        for i in range(1, steps + 1):  # drive in a straight line so the map dot visibly moves
            state['pose'] = [x0 + (x1 - x0) * i / steps, y0 + (y1 - y0) * i / steps, yaw]
            state['battery'] = max(5.0, state['battery'] - .02)
            await asyncio.sleep(NAV_SECONDS / steps)
        state['region'] = region
        return {'success': True, 'status': 'arrived', 'region': region}

    @nav.tool()
    def get_robot_pose() -> dict[str, Any]:
        """Read the current localized pose; no motion."""
        x, y, yaw = state['pose']
        return {'success': True, 'x': round(x, 3), 'y': round(y, 3), 'yaw': round(yaw, 3), 'frame_id': 'map', 'region': state['region']}

    @nav.tool()
    async def rotate_in_place() -> dict[str, Any]:
        """Rotate counterclockwise through one full 360-degree turn using Nav2 Spin."""
        for i in range(1, 21):
            state['pose'][2] = (state['pose'][2] + math.pi / 10) % (2 * math.pi)
            await asyncio.sleep(NAV_SECONDS / 20)
        return {'success': True, 'status': 'rotated'}

    @nav.tool()
    def cancel_navigation() -> dict[str, Any]:
        """Cancel the active navigation or rotation operation. Safe to call when idle."""
        return {'success': True, 'cancelled': True}

    @nav.tool()
    def follow_person(enabled: bool = True) -> dict[str, Any]:
        """Turn person following on or off."""
        return {'success': True, 'following': enabled}

    @nav.tool()
    def find_person(name: str) -> dict[str, Any]:
        """Find an enrolled person by name in the current camera view; no movement."""
        known = next((n for n in PEOPLE if n.lower() == name.strip().lower()), None)
        if not known:
            return {'success': False, 'code': 'UNKNOWN_IDENTITY', 'message': f'{name} is not enrolled'}
        return {'success': PEOPLE[known] == state['region'], 'name': known, 'region': state['region']}

    # --- robot-base human vision (:8002 on Kuro) ---
    @human.tool()
    def detect_objects(object: str = '', color: str = '') -> dict[str, Any]:
        """Read fresh candidate detections with optional class/color filters. Does not prove object absence."""
        found = [o for o in OBJECTS[state['region']] if not object or matches(f'{color} {object}', o)]
        return {'success': True, 'detections': [{'label': o} for o in found]}

    @human.tool()
    def list_enrolled_identities() -> dict[str, Any]:
        """Read all enrolled ID/name metadata in the current recognizer session."""
        return {'success': True, 'identities': [{'identity_id': i, 'name': n} for i, n in enumerate(PEOPLE, 1)]}

    # --- Jetson object vision (:8001 on Kuro) ---
    @vision.tool()
    async def detect_object(object_description: str) -> dict[str, Any]:
        """Detect one object, e.g. 'a can' or 'the red cup on the left'. Return map position and TF name."""
        await asyncio.sleep(min(1, NAV_SECONDS))
        hit = next((o for o in OBJECTS[state['region']] if matches(object_description, o)), None)
        state['detection'] = hit and (state['region'], hit)
        if not hit:
            return {'success': False, 'message': f'No {object_description} visible in {state["region"]}'}
        x, y = POSES[state['region']]
        return {'success': True, 'label': hit, 'tf_name': hit.replace(' ', '_'), 'map_position': {'x': x + .4, 'y': y, 'z': .75}}

    @vision.tool()
    def get_detection_image() -> Image:
        """Return the last successful detection's cropped image."""
        if not state['detection']:
            raise ValueError('No successful detection crop is available yet')
        region, item = state['detection']
        return Image(data=scene_svg(f'Detected: {item}', OBJECTS[region], highlight=item), format='svg+xml')

    @vision.tool()
    def get_camera_image() -> Image:
        """Return the latest full head RGB camera frame (what Kuro currently sees). No motion."""
        return Image(data=scene_svg(state['region'], OBJECTS[state['region']]), format='svg+xml')

    @vision.tool()
    async def pick_object(item_name: str, request_id: str = '') -> dict[str, Any]:
        """Physically pick up one item. Use only for an explicit pickup."""
        await asyncio.sleep(2)
        if not any(matches(item_name, o) for o in OBJECTS[state['region']]):
            return {'success': False, 'message': f'{item_name} is not reachable here'}
        state['holding'] = item_name
        return {'success': True, 'message': f'Picked up {item_name} (mock)'}

    @vision.tool()
    def cancel_pick(request_id: str = '') -> dict[str, Any]:
        """Request cancellation of Auto Pick."""
        return {'success': True, 'cancelled': True}

    @vision.tool()
    def cancel_arm_motion() -> dict[str, Any]:
        """Request cancellation of an owned arm/lift motion."""
        return {'success': True, 'cancelled': True}

    @vision.tool()
    def set_neck_view(view: Literal['idle_view', 'front_view', 'table_view']) -> dict[str, Any]:
        """Move neck to idle_view 0°, front_view 25°, or table_view 44°."""
        state['neck'] = view
        return {'success': True, 'accepted': view}

    @vision.tool()
    async def wait_for_neck(view: Literal['idle_view', 'front_view', 'table_view']) -> dict[str, Any]:
        """Wait up to 20 seconds for measured arrival at the last accepted neck view."""
        await asyncio.sleep(.5)
        return {'success': state['neck'] == view, 'view': state['neck']}

    @vision.tool()
    def get_status() -> dict[str, Any]:
        """Check the vision service and the last crop without inference."""
        return {'success': True, 'mock': True, 'region': state['region'], 'holding': state['holding'], 'neck_view': state['neck']}

    @nav.tool()
    def get_battery() -> dict[str, Any]:
        """Mock only: battery charge. Kuro has no battery tool yet."""
        return {'success': True, 'percent': round(state['battery'], 1), 'charging': False}

    return {8100: nav, 8101: human, 8102: vision}


class FakeFace:
    """Talks to the web chat the way the real head's web_chat.py does: long-poll the inbox, post replies."""

    def __init__(self, web, reply):
        self.web, self.reply = web.rstrip('/'), reply
        self.headers = {'X-Kuro-Token': os.environ['KURO_FACE_TOKEN']} if os.getenv('KURO_FACE_TOKEN') else {}

    def post(self, text, reply_to=None, to=''):
        body = json.dumps({'text': text, 'reply_to': reply_to, 'to': to}).encode()
        request = urllib.request.Request(self.web + '/api/face/outbox', body, {'Content-Type': 'application/json', **self.headers})
        urllib.request.urlopen(request, timeout=5).close()

    def poll_forever(self):
        while True:
            try:
                with urllib.request.urlopen(urllib.request.Request(self.web + '/api/face/inbox', headers=self.headers), timeout=35) as response:
                    body = response.read() if response.status == 200 else b''
                if body:
                    message = json.loads(body)
                    print(f'\n[face] says aloud: "Message from the web chat: {message["text"]}"', flush=True)
                    time.sleep(2)
                    if message.get('wait_for_reply', True):
                        print(f'[face] person replies: "{self.reply}"', flush=True)
                        self.post(self.reply, message['id'])
                    else:
                        self.post('Kuro said the message aloud.', message['id'])
            except Exception:
                time.sleep(2)  # web chat not up yet


def serve(port, server):
    uvicorn.Server(uvicorn.Config(server.streamable_http_app(), host='127.0.0.1', port=port, log_level='warning')).run()


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--web', default='http://127.0.0.1:7861', help='Kuro Command Chat URL for the fake face agent')
    parser.add_argument('--reply', default='Sure, I can do that.', help="the fake person's spoken reply")
    parser.add_argument('--map-dir', default=str(Path(__file__).with_name('mock_map')), help='where to write the mock floor plan')
    args = parser.parse_args()
    write_mock_map(args.map_dir)
    for port, server in make_servers().items():
        threading.Thread(target=serve, args=(port, server), daemon=True).start()
    face = FakeFace(args.web, args.reply)
    threading.Thread(target=face.poll_forever, daemon=True).start()
    print('Mock Kuro: nav :8100, human :8101, vision :8102. Type a line to send it to the web chat as the robot.', flush=True)
    try:
        while True:
            line = input().strip()
            to = ''
            if line.startswith('@'):  # "@Kevin buy milk" = the face agent's send_to_web_chat(to='Kevin')
                to, _, line = line[1:].partition(' ')
            if line:
                face.post(line.strip(), to=to)
                print(f'[face] sent to the web chat{" for " + to if to else ""}.', flush=True)
    except EOFError:  # no stdin (started in the background): keep serving until killed
        try:
            threading.Event().wait()
        except KeyboardInterrupt:
            pass
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
