# Bot Upgrade Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans (owner chose native execution). Steps use checkbox syntax.

**Goal:** Control the watcher entirely from Telegram: menu, pause/resume, watch hours, members, redo zones, scan/add cameras, report time.

**Architecture:** Camera settings and bot settings live in SQLite (`Store`). A pure `Controller` turns incoming updates into replies using small service interfaces (frame grab, scan), so it is testable with fakes. Camera threads read their settings from the store every loop, so changes apply live; a manager starts/stops threads when cameras are added/removed.

**Tech Stack:** Python 3.12, sqlite3, OpenCV, requests, pytest.

**Spec:** `docs/bot-upgrade-design.md`

## Global Constraints
- Times are India time (UTC+5:30, fixed offset). Overnight windows (22:00-06:00) must work.
- Owner = `TG_CHAT_ID`. Only the owner may: set schedule/report time, zone, dwell, scan/add, remove cameras, allow/remove members, list members. Members: status, pause, resume, cameras (view), menu, help.
- Strangers get one reply with their own chat id and "share this with the owner"; the owner is never pinged; at most one reply per stranger per 10 minutes. Private chats only.
- No secrets in logs or messages. Changes take effect without restart.
- Camera names: 1-20 chars of `a-z 0-9 _ -`, unique, lowercase.

## Review Focus
- Overnight window across midnight and exactly at the boundaries (`22:00-06:00` at 06:00 and 22:00).
- Pause that expires while the process runs; `pause 2h` vs `pause until 06:00` when 06:00 has already passed today (means tomorrow).
- Red outline photo is JPEG-compressed / wrong aspect: clear error, zone unchanged.
- Camera removed while its thread runs: thread stops, no crash.
- Two people mid-conversation: state is per chat; a member can never trigger owner-only flows.
- Daily report still sent while paused/outside hours, and says so.

---

### Task 1: Schedule logic (`gatewatch/schedule.py`)
**Files:** Create `gatewatch/schedule.py`, `tests/test_schedule.py`
**Produces:** `parse_window(text: str) -> tuple[int,int] | None` ("always"/"24h"/"" -> None; "22:00-06:00" -> (1320, 360)); `in_window(window, now: datetime) -> bool` (None = always True; start==end invalid -> ValueError); `parse_duration(text: str, now: datetime) -> datetime | None` ("2h", "30m", "until 06:00" -> next 06:00; "" -> None meaning indefinite); `watching(now, paused_until: float | None, global_window, cam_window, cam_enabled: bool) -> bool` (paused_until -1 = indefinite; cam_window None falls back to global).
- [ ] Write tests: window boundaries (start inclusive, end exclusive) both normal and overnight; `parse_duration` variants incl. past-today "until"; `watching` combinations incl. paused, disabled, per-camera override.
- [ ] Run -> FAIL; implement; run -> PASS.

### Task 2: Store settings, cameras, members, config version
**Files:** Modify `gatewatch/store.py`, `tests/test_store.py`
**Produces:** `get_setting(k, default=None)`, `set_setting(k, v)`; `paused_until() -> float | None`, `set_paused_until(v: float | None)`; `cameras() -> list[dict]`, `camera(name) -> dict | None`, `upsert_camera(cam: dict)`, `remove_camera(name)`, `import_cameras_if_empty(list[dict])`; camera dict keys `name, channel, host, url, dwell_s, zone, schedule, enabled`; `config_version() -> int` (bumps on any camera change); `is_member(id)`.
- [ ] Tests: CRUD round-trip with zone list preserved; `config_version` bumps; import only when empty; pause persists across a new `Store`.
- [ ] Implement; PASS. `get_armed/set_armed` removed in favour of pause (update older tests).

### Task 3: Telegram client + Controller core
**Files:** Modify `gatewatch/telegram.py`; Create `gatewatch/control.py`, `tests/test_control.py`
**Interfaces:** Telegram gains `poll_updates() -> list[Update]` (dict: chat_id, name, text, photo_file_id, callback_id, callback_data), `send(chat_id, text, buttons=None)`, `send_photo_bytes(chat_id, jpg, caption, buttons=None)`, `answer_callback(id)`, `download(file_id) -> bytes`, `set_commands(list)`, existing `send_text`/`send_photo` broadcast kept.
**Produces:** `class Controller(tg, store, owner_id, clock, services)`; `handle(update)` implementing: menu/start/help, status, pause/resume (+ arm/disarm aliases), schedule (global and per camera, presets by buttons), cameras, members/allow/removemember, reporttime, stranger reply with rate limit, role checks.
- [ ] Tests (fake tg): stranger reply includes their id and owner gets nothing; second message within 10 min gets no reply; member cannot `allow`/`schedule`; owner `allow 9` then 9 can `status`; `pause 2h` sets paused_until and `resume` clears; `schedule 22:00-06:00` stored, bad text gives usage; `reporttime 12:00`; `status` text mentions paused/hours.
- [ ] Implement; PASS.

### Task 4: Live config in the watcher + report
**Files:** Modify `gatewatch/main.py`, `gatewatch/report.py`, `tests/test_main.py`, `tests/test_report.py`
**Produces:** `watch(..., cfg_provider)` where provider returns the camera dict or None (None stops the thread); zone scaled per frame; Trigger rebuilt when `dwell_s` changes; alerts only when `schedule.watching(...)`; `report_due(now, last_sent, hour=12, minute=0)`; report text appends current state; `CameraManager` starts/stops threads when `config_version()` changes. `main()` imports cameras.json once and registers bot commands.
- [ ] Tests: provider returning None ends the loop; paused/out-of-hours/disabled produce no alert; dwell change takes effect; report due at custom time; report states "paused"/"hours".
- [ ] Implement; PASS.

### Task 5: Redo a zone from a drawn picture
**Files:** Modify `gatewatch/zonemap.py`, `gatewatch/control.py`; Create `gatewatch/frames.py`; Test `tests/test_control.py`, `tests/test_zonemap.py`
**Interfaces:** services: `frame_jpeg(camera: dict) -> bytes | None`, `overlay_jpeg(camera: dict, zone) -> bytes | None`. `zonemap.draw_zone(frame, zone) -> ndarray`, `aspect_ok(w1,h1,w2,h2,tol=0.06) -> bool`.
- [ ] Tests: `/zone car` sends a frame and enters "await drawing"; sending a valid outline replies with overlay + Confirm/Cancel; Confirm updates the camera zone; bad picture keeps old zone and explains; wrong aspect rejected; member cannot start it.
- [ ] Implement; PASS.

### Task 6: Scan and add cameras
**Files:** Create `gatewatch/scan.py`; Modify `gatewatch/control.py`; Test `tests/test_scan.py`, `tests/test_control.py`
**Produces:** `new_streams(configured: list[dict], found: list[dict]) -> list[dict]` (found/configured identified by `(host, channel)`, configured default host = NVR host); `valid_camera_name(name, existing) -> str | None`; services `scan() -> list[dict]` (NVR channels 1-16 + LAN hosts with port 554 open excluding the NVR; each probed with the same login). Add flow: Add button -> name -> draw zone -> confirm -> stay time buttons -> `upsert_camera`.
- [ ] Tests: diff ignores already-configured; name validation (case, length, duplicates, characters); full add flow with fakes ends with a stored camera and live message.
- [ ] Implement; PASS.

### Task 7: Deploy and verify
- [ ] Full test suite green; rebuild image; restart on the server; owner sends `/menu`, `/status`, `/cameras`, `/pause 1m`, `/resume`, `/schedule`; run `/zone` and `/scan` once live; check logs and CPU.
- [ ] Update README (commands, zone flow, scan) and push to the public repo; scan for secrets first.
