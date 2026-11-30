# Bot upgrade: design (draft for approval)

## Intent
Run the whole system from Telegram, so the owner can change anything while away from home
without SSH: pause, set watch hours, add family, redraw zones, find and add new cameras.

## Who can do what
| Role | Can |
|---|---|
| Owner (chat id in `.env`) | everything |
| Approved member | receive alerts; `status`, `pause`, `resume`, view cameras |
| Anyone else | gets a reply with their own chat id and "share this with the owner". The owner is **not** pinged. |

Only the owner can approve people, so a stranger cannot spam or add themselves.

## Features
1. **Menu.** `/menu` (and the Telegram command menu) shows buttons: Status, Pause/Resume, Schedule, Cameras, Scan, Members, Report time. Everything is also available as a typed command.
2. **Pause / resume.** `/pause` (until resumed), `/pause 2h`, `/pause until 06:00`; `/resume`. Everyone is told who paused it. `arm`/`disarm` stay as aliases.
3. **Watch hours.** `/schedule always` (24h), `/schedule 22:00-06:00` (overnight is fine), `/schedule off`-style windows; global default plus an optional override per camera (`/schedule car 00:00-06:00`, `/schedule car default`). Times are India time. Outside the hours the camera is not watched and sends no alerts.
4. **Members.** Owner: `/allow <id>`, `/remove <id>`, `/members`, or the "Add member" button (asks for the id).
5. **Redo a zone.** `/zone <camera>`: the bot sends a current picture from that camera; the owner draws a closed red line on it (Telegram's draw tool) and sends it back; the bot reads the outline, shows the zone drawn on a fresh frame, and asks Confirm / Cancel. On confirm it takes effect immediately. A picture that doesn't look like the camera's frame is rejected with a clear message.
6. **Add cameras.** `/scan` looks for live video streams that aren't set up yet: every NVR channel (1-16) and any other device on the home network that answers on the camera port, using the same login. For each new one it sends a snapshot with an "Add" button. Adding asks for a name, then the red-outline drawing, then "alert immediately or after N seconds" (buttons). It then starts watching without a restart. `/cameras` lists all; `/remove <camera>` deletes one; `/dwell <camera> <seconds>` changes the stay time.
7. **Report time.** `/reporttime 12:00`.

## Technical decisions
- Camera settings (zone, stay time, schedule, enabled) move from `cameras.json` into the SQLite store so the bot can change them; `cameras.json` is imported once on first start. Changes apply live: each camera thread re-reads its settings.
- Zones come from the red-outline reader (`gatewatch/zonemap.py`, already built and tested).
- A camera's stream falls back from the low-resolution to the main stream if the first stops answering (already built).
- Handlers are plain functions over fakes for testing: command parsing, durations (`2h`, `until 06:00`), schedule windows (including overnight), permissions, camera store CRUD, scan result diffing. The RTSP scan and real Telegram calls are tested only in a live run.

## Non-goals
Face recognition; detecting "tampering" as an action; scanning outside the home network; any cloud service or API key.

## Risks
- Telegram compresses photos; the red-line reader allows for that, but a faint or thin line may need redrawing (the bot says so).
- A pause or schedule that is set wrong leaves the home unwatched. The bot always replies with the resulting state, and the 12:00 report says whether watching was paused or limited to certain hours.
- A watcher that is paused or outside its hours still sends the daily report.
