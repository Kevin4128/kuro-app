# Kuro Command Chat

Chat website for Kuro (Team Black Ping): OpenAI turns a plain request into a task plan,
which runs on Kuro's MCP servers. Results and camera pictures come back into the chat.

- `app.py`: FastAPI backend (tool discovery, OpenAI planner, MCP executor over SSE)
- `static/index.html`: the whole UI (poster theme, expressive Kuro face)
- `test_executor.py`: self-check against a fake MCP server (`python3 test_executor.py`)
- `robot-patches/`: changes made on the robot itself
  - `jetson-vision-get_camera_image.patch`: Jetson `~/vision/src/object_vision/object_vision/mcp_server.py`
  - `face-agent/`: head `cutiepie@192.168.10.12:~/face-agent`. `web_chat.py` goes in `scripts/`, `test_web_chat.py` in `test/`,
    and `chat.py-webchat.patch` is applied to `scripts/chat.py` (backup on the head: `chat.py.before-webchat-20261204`)

## Talking to the face agent
- Web → robot: the planner's `message_person` tool. Kuro says "Message from the web chat: …"; the next thing someone
  says within the reply window comes back as the reply.
- Robot → web: ask Kuro to "tell the web chat …"; its `send_to_web_chat` tool posts it and it appears as "From the robot".
- The head long-polls `GET /api/face/inbox` and posts to `/api/face/outbox` (env `KURO_CHAT_URL`, default http://192.168.10.13:7860).
  Restart the head with `systemctl --user restart face-agent` (whole head stack, about 1 min).

## Where it runs
Jetson `usern@100.92.219.104`, folder `~/kuro-chat`, port 7860. It needs the Jetson
because only the Jetson can reach both robot-base (192.168.10.10:8000, :8002) and its own vision server (192.168.10.13:8001).
The OpenAI key comes from the Jetson's environment (`~/.config/environment.d/60-openai.conf`).

## Develop locally (no robot needed)
```bash
./dev.sh          # mock Kuro (nav :8100, human :8101, vision :8102) + web chat on http://localhost:7861
```
- `mock_robot.py` serves the real tool names with a small fixed world (the water bottle is in the Bedroom, an apple in the Kitchen) and drawn SVG camera pictures.
- Its fake face agent answers `message_person` after 2 s. Type a line in the `dev.sh` terminal to send it to the web chat as a message from the robot.
- `python3 test_executor.py` runs the executor, approval, task log and mock robot checks.

## Public test address (Tailscale Funnel)
`./dev.sh` on the laptop, then (Windows PowerShell, once) `tailscale funnel --bg 7861` serves it at
https://kuro-dev.tail2a54c.ts.net, the Android app's default address. Turn it off with `tailscale funnel --https=443 off`.
On a fresh install the first sign-in asks for the **setup code** printed by the server (also in `data-dev/setup-code`).
The robot head's link needs `KURO_FACE_TOKEN` on the server and the same value as `KURO_CHAT_TOKEN` on the head;
`dev.sh` makes one in `data-dev/face-token` for the mock head. To use the Jetson later, change the server address in the app.

## Features
- **Household sign-in**: everyone picks their name and enters a 4-digit PIN (stays signed in for 30 days). The first person to open a fresh install sets themselves up as admin; admins add people under **Household** (name, PIN, nicknames like "mum", usual room, name in Kuro's face recognition). Data lives in `data/` (`KURO_DATA`): users, inbox, reminders, and the session secret.
- **Messages to people**: "remind Mom to take her meds" from a phone makes Kuro search Mom's usual room and then the others with face recognition, tell her who sent it, and report back. "Tell Kevin dinner is ready" goes to Kevin's inbox. When someone at home says "remind Kevin to buy milk", the face agent addresses it to Kevin only (needs the updated head patch in `robot-patches/face-agent`).
- **Reminders**: "at 8 pm", "in 10 minutes", "every day at 9" are scheduled instead of run; they are listed in the sidebar with ✕ to cancel, and the outcome goes to the inbox. A reminder more than 2 h late (Jetson off) is reported as missed.
- **Phone notifications**: the Android app checks the inbox every ~15 min in the background and shows a notification per new message.
- **Ask before running** (switch under the message box, on by default): the plan waits for **Run task**. Steps can be removed with ✕ first. The server checks every tool again before anything reaches the robot.
- **Kuro now** (sidebar): the latest picture, room, pose and current step. **Refresh view** calls `get_robot_pose` and `get_camera_image`.
- **Voice input**: the mic button records in the browser and transcribes with `TRANSCRIBE_MODEL` (default `gpt-4o-mini-transcribe`). Browsers only allow the mic on `https://` or `localhost`. On the Jetson, run `sudo tailscale serve --bg 7860` once, then use the `https://<jetson>.<tailnet>.ts.net` address.
- **Robot status page** (Full robot status in the sidebar): the map with Kuro's live position (updated every second), waypoint buttons that drive Kuro there after one confirmation, a live camera view (about 2 frames/s while open), battery, held object, neck, systems health and recent tasks.
  The map comes from `maps/` (`KURO_MAP_DIR`): `map.yaml` + its image and `waypoints.xml` from robot-base `~/maps`. The Jetson shows a drawn, simplified map of the arena: `python3 cute_map.py <robot-base ~/map/adjustedfield_clean.yaml> maps/` writes `map.png` + `map.yaml` in the same map frame (re-trace `PLAN` in `cute_map.py` if the arena is remapped). A raw Nav2 `map.pgm` also works. The status page reloads the map each time it opens, and shows Kuro's pose once it is set with 2D Pose Estimate in RViz. Kuro has no battery tool, so the battery is a timer: `BATTERY_HOURS` (default 2) counted down from the Jetson's boot or the last **Battery swapped** click, whichever is later. A real `get_battery` tool replaces it automatically.
- **Task log**: every plan, approval, step result and outcome is appended to `logs/tasks.jsonl` (`KURO_LOG`). Pictures are counted, not stored.

## Android app (`android/`)
A small native shell (plain Java, no libraries) that shows this site in a WebView. UI changes only need the Jetson
redeployed, not a new APK.
- Server address: `http://100.92.219.104:7860/` by default. Change it under **Server address** in the menu, or with
  **Change server** on the "Can't reach Kuro" screen. The phone needs Tailscale connected.
- Voice: plain http isn't a secure context, so the browser mic is off in the WebView. The app records with the
  phone's mic instead (`window.KuroAndroid`, AAC in mp4) and the page posts it to `api/transcribe` as usual.
- The Android back button closes the photo viewer, the menu, the waypoint confirmation and the status page, in that order, before leaving the app.
- Build (JDK 21 + SDK under `~/Android/Sdk`, see `~/android-env.sh`):
  ```bash
  source ~/android-env.sh && cd android && ./gradlew assembleRelease   # app/build/outputs/apk/release/app-release.apk
  ```
  Release signing uses `android/keystore/` (`kuro-release.jks` + `keystore.properties`). Back it up: updates
  to an installed app must be signed with the same key. Without it the release APK is built unsigned.
- Install: copy the APK to the phone and open it (allow "install unknown apps"), or `adb install -r app-release.apk`.

## Deploy to the Jetson
```bash
rsync -a --exclude .venv --exclude android --exclude dist --exclude logs --exclude .env --exclude __pycache__ --exclude data --exclude data-dev --exclude mock_map --exclude .git ./ usern@100.92.219.104:kuro-chat/
ssh usern@100.92.219.104 'systemctl --user stop kuro-chat; ~/kuro-chat/deploy/install.sh'   # once: makes it a boot service
ssh usern@100.92.219.104 'systemctl --user restart kuro-chat'                               # after later updates
```
`install.sh` creates the venv if missing, installs `deploy/kuro-chat.service` as a user service and tells you if `sudo loginctl enable-linger usern` is still needed for it to start at boot.

Deployed 2026-12-05: the Jetson runs this version with the real map in `~/kuro-chat/maps`, and the head runs the `to` patch (backups `scripts/*.before-to-20261205`).
