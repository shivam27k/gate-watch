# Gate Watch

A small self-hosted watcher for IP cameras. It reads your camera's RTSP stream, looks for **people inside an area you draw**, and sends a **Telegram** alert with a snapshot. Once a day it tells you whether anything was seen.

- Runs on any always-on home machine (a spare PC, mini PC or home server) in Docker. No cloud, no subscription.
- Person detection uses YOLOv8n on the CPU (about 2 frames per second per camera).
- Several cameras, each with its own zone and rule.
- Family members can be added from inside the bot.

> This is a convenience tool, not a certified alarm system. Cameras, Wi-Fi, power and AI can all fail. Don't rely on it alone for anything important.

## What it does

| Feature | Detail |
|---|---|
| Zone alert | Alert when a person's feet are inside your zone for 3 frames in a row |
| Dwell rule | Optional `dwell_s`: only alert if the person *stays* that many seconds (good for a car: ignore passers-by, catch someone lingering) |
| Snapshot | The alert photo has the zone and the detected person outlined |
| Cooldown | One alert per camera per 2 minutes, so one visitor is not 30 messages |
| Daily report | 12:00 India time (IST) by default, covering the previous 24 hours: "nothing detected" or a list of detections by camera, plus whether watching is paused or limited to certain hours. Change it with `/reporttime` |
| Camera down | A message if a camera sends no video for 5 minutes, and another when it's back |
| Camera moved or covered | An alert if someone turns a camera away, knocks it or covers it. The zone follows a moved camera, and comes back by itself when the camera is put back: see [Moved or covered cameras](#moved-or-covered-cameras) |
| Streams | Checks once whether the NVR sends a camera in SD or HD and stays on that one (many NVRs send only one). If it stops, it checks the other; if neither answers it retries every 30 seconds. The owner hears after 1 minute, everyone after 5 |
| Reliability | Alerts are saved and retried until Telegram accepts them (owner first; late ones say so). It restarts itself if it gets stuck, and tells the owner about outages and time it was off. Set `HEARTBEAT_URL` in `.env` to ping an outside service every minute, which can warn you if the whole server or internet goes down |
| Alarm | Plays a Spotify song at full volume on a speaker in the house (an Echo, say) and keeps it going until someone stops it from Telegram. Automatic when you're away (`/alarm auto on`), or only on command: see [Alarm](#alarm) |
| Control from Telegram | Menu, pause/resume, watch hours, add family, redraw zones, scan for and add cameras: see [Controlling it from Telegram](#controlling-it-from-telegram) |

All times are India time (a fixed UTC+5:30 offset). To use another timezone, change `IST` in `gatewatch/schedule.py` and `gatewatch/report.py`.

## How it works

```
 camera / NVR --RTSP--> gate-watch (Docker) --> Telegram (you + family)
                          |-- YOLOv8n person detector
                          |-- your zones (cameras.json)
                          '-- SQLite log (daily report, arm state, members)
```

A person counts as "in the zone" when the **bottom-centre of their detection box** (roughly their feet) is inside your polygon. That is why zones should be drawn on the floor, see [Mapping a tight zone](#mapping-a-tight-zone).

## Requirements

- An always-on machine on the same network as the camera, with Docker and Docker Compose.
- A camera or NVR that serves **RTSP**. Dahua-based cameras (including CP Plus) work out of the box. Anything else works if you give it its RTSP URL (see [Other cameras](#other-cameras)).
- A Telegram account.
- About 2 GB of disk for the image and 1.5 GB of RAM.

## Setup

### 1. Get the code

```bash
git clone https://github.com/shivam27k/gate-watch.git
cd gate-watch
mkdir -p data
```

### 2. Create a Telegram bot

1. In Telegram, open **@BotFather**, send `/newbot`, pick a name and a username ending in `bot`.
2. Copy the **token** it gives you. Treat it like a password.
3. Open your new bot and send it `/start`.
4. Find your chat id: open `https://api.telegram.org/bot<TOKEN>/getUpdates` in a browser and look for `"chat":{"id":123456789`. That number is your chat id.

### 3. Configure

```bash
cp .env.example .env
```

Edit `.env` with the camera address and login, your bot token and your chat id. Never commit this file (it is in `.gitignore`).

### 4. Build

```bash
docker compose build
```

The first build downloads PyTorch (CPU) and takes a while.

### 5. Find which channel is which camera

An NVR has numbered channels. Grab a test frame from each so you can see which is which:

```bash
docker compose run --rm gatewatch python scripts/grab_frame.py 1 2 3 4
```

This writes `data/frame_ch1.jpg`, `data/frame_ch2.jpg`, and so on. Open them and note which camera is on which channel.

### 6. Draw your zones

Follow [Mapping a tight zone](#mapping-a-tight-zone) below, then put the result in `data/cameras.json`. Start from the example:

```bash
cp cameras.example.json data/cameras.json
```

### 7. Check the zones, then run

```bash
docker compose run --rm gatewatch python scripts/preview_zone.py data/cameras.json car data/frame_ch1.jpg data/preview_car.jpg
```

Open `data/preview_car.jpg` and confirm the yellow area is where you meant. Then:

```bash
docker compose up -d
docker compose logs -f
```

You should get a "Watch started" message on Telegram. Walk into a zone to test it, and walk outside to check it stays quiet.

## Mapping a tight zone

The zone is what keeps the alerts useful. A tight zone around exactly the area you care about means no alerts for the street, neighbours or passing cars.

**The one rule: draw the floor, not the person.** The program checks the person's *feet*, so draw the patch of ground where a person would stand: in front of the car door, across the gateway, on the doorstep. A zone drawn at head height in the picture will miss people or trigger from behind it.

### Easiest: draw it in Telegram

Once the bot is running, use `/zone <camera>` and draw a red outline on the picture it sends (see [Redrawing a zone from Telegram](#redrawing-a-zone-from-telegram)). The two options below are for the first setup, before the bot is running.

### Using the zone picker (no install)

1. Open [`tools/zone-picker.html`](tools/zone-picker.html) in any web browser (double-click the file).
2. Choose a frame, for example `data/frame_ch1.jpg`.
3. Fill in a **name** (used in alerts, e.g. `car`), the **channel** number, and **stay seconds** (0 = alert immediately).
4. Click the corners of the area, going around it in order. The yellow shape updates as you click. **Undo point** and **Clear** fix mistakes.
5. Click **Copy JSON** and paste the block into the list in `data/cameras.json`.

Everything runs in your browser. The image is not uploaded anywhere.

### What `cameras.json` looks like

```json
[
  { "name": "car",  "channel": 1, "dwell_s": 5, "zone": [[0.20,0.55],[0.75,0.55],[0.80,0.95],[0.15,0.95]] },
  { "name": "gate", "channel": 2, "dwell_s": 0, "zone": [[0.05,0.50],[0.45,0.50],[0.50,0.98],[0.02,0.98]] }
]
```

Zone points are fractions of the picture (0 to 1, left to right and top to bottom), so they keep working if you change the stream resolution. Use **3 or more** points.

### Tips for good zones

- **Make it a bit bigger than the object.** For a car, draw from about 1 metre out around the car, not exactly along its edge, so a person reaching for a door handle is inside it.
- **Keep it off the pavement/road** unless you want passers-by to trigger it.
- **Use `dwell_s` for things people pass near**: 5 seconds works for a parked car. Use `0` for a gate or door where any entry should alert.
- **Check at night.** Infrared mode changes the picture, so test with a night frame if possible.
- **A person standing at the very edge** may flicker in and out; the 3-frame rule absorbs most of this. Move the edge outward if it bothers you.
- **Look at your alert snapshots.** They show the zone and the detected person, so you can see exactly why it fired and adjust.

`data/cameras.json` only seeds the first start. If you edit it later, delete `data/gatewatch.db` first (this also clears history, members and report state), or change settings from Telegram instead.

## Controlling it from Telegram

Send `/menu` to your bot for buttons, or type the commands. Anyone approved can use the first group; the second group is for the owner (the chat id in `.env`) only.

| Anyone approved | |
|---|---|
| `/status` | what's watching, pause state, hours, detections in the last 24 h |
| `/pause`, `/pause 2h`, `/pause 30m`, `/pause until 06:00` | stop alerts for a while (or until resumed); everyone is told who paused |
| `/resume` | start watching again |
| `/cameras` | list cameras and their settings |

| Owner and admins | |
|---|---|
| `/schedule 22:00-06:00` | only watch between those hours (overnight is fine) |
| `/schedule always` | watch 24 hours |
| `/schedule car 00:00-06:00`, `/schedule car always`, `/schedule car default` | hours for one camera (`default` = follow the main hours) |
| `/dwell car 5` | alert only after a person has stayed in the zone N seconds (0 = immediately) |
| `/reporttime 18:30` | when the daily report goes out |
| `/tamper on`, `/tamper test`, `/tamper off` | alerts when a camera is moved or covered (starts in `test`, see below) |
| `/zone car` | redraw a camera's zone (see below) |
| `/scan` | look for new cameras and add them (see below) |
| `/removecam car` | stop watching a camera (asks you to confirm) |
| `/allow <id> <nickname>`, `/removemember <id or nickname>`, `/rename <id or nickname> <new nickname>`, `/members` | who gets alerts |

| Owner only | |
|---|---|
| `/admin <id or nickname> [nickname]` | make someone an admin (a new person needs a nickname too) |
| `/removeadmin <id or nickname>` | take admin away; they stay a member |
| `/myname shivam` | set your own nickname (used in alerts, pause messages and `/members`) |

### The menu

Telegram's **Menu** button (next to the text box) lists every command you're allowed to use, so people only see what applies to them: members see the everyday commands, admins also see the settings commands, and the owner sees everything. `/menu` shows the same things as tap-able buttons; buttons for commands that need more detail (like adding a member) reply with how to use them. The list updates itself when someone is added, promoted, demoted or removed.

### Adding family

The bot is not open to everyone: it sends photos from your home. Someone who messages the bot gets a reply with **their own chat ID** and a request to share it with you. You are not notified, so strangers can't spam you. To approve them, send `/allow 123456789 mom`. The nickname is required: it's how you and the bot recognise them (alerts and pause messages say "Paused by mom"). They get every alert and can use the "anyone approved" commands.

**Nicknames** are lowercase letters, numbers, `-` or `_` (up to 20 characters), can't be only digits, and must be unique. Anywhere a command takes a person you can use either their chat ID or their nickname, for example `/removemember mom`.

### Admins

The owner (the chat ID in `.env`) can make people admins with `/admin 123456789 dad` (or `/admin mom` for someone already added). Admins can do everything the owner can (settings, zones, cameras, adding and removing members) except make or remove admins, and they can't change the owner or other admins. Only the owner can undo it, with `/removeadmin dad`.

### Redrawing a zone from Telegram

1. Send `/zone car`. The bot replies with a current picture from that camera.
2. Open the picture in Telegram, use the pencil (draw) tool, draw a **closed red line around the area** (the floor where people would stand), and send it back. Don't crop it.
3. The bot reads your red outline, sends back a preview with the zone shaded yellow, and asks you to confirm. Tap the green button and the new zone is live immediately.

If the line isn't closed, is too thin, or the picture was cropped, the bot tells you and keeps the old zone.

### Adding a new camera

Send `/scan`. The bot checks every channel on your NVR and every other device on your network that serves video, using the same login as your NVR. For each camera it hasn't seen before it sends a snapshot with an **Add this camera** button. Tap it, then: give the camera a name, draw its zone (as above), and choose when it should alert (immediately, or after 5 or 10 seconds). It starts watching straight away.

Limits: a standalone camera not on the NVR is found only if it uses the same URL scheme and login as the NVR (Dahua/CP Plus). Other cameras need their RTSP URL in the config (see [Other cameras](#other-cameras)).

### Moved or covered cameras

A burglar's first move is often to turn the camera away. Gate Watch remembers what each camera normally sees (its view when the zone was drawn) and compares every 10 seconds:

| What happened | What you get |
|---|---|
| Camera nudged or turned, but still sees most of the same scene | "⚠️ The car camera has been moved", with a picture of the new view and the zone **shifted to match it**. Detection carries on in the right place. |
| Turned away completely | "⚠️ … moved or turned away". Until it's back, **anyone anywhere in the picture** triggers an alert, since the zone means nothing any more. |
| Covered, sprayed or blacked out | "⚠️ … picture has gone black or blank". Same whole-picture watching. |
| Put back where it was | "✅ … back to its usual view. Your zone is restored". **No redrawing needed.** If it's back roughly but not exactly, the zone is shifted to fit. |

A change has to last about 40 seconds before it counts, so a person standing in front of the lens or a truck parking doesn't set it off. Tamper alerts go out even outside watch hours (a camera being moved is suspicious at any time) but not while paused. If a camera is moved while paused, you get one message when watching resumes.

**Day and night:** a camera's night picture looks nothing like its noon picture. Gate Watch follows the light as it changes (light changes slowly, a camera move is sudden) and keeps up to 16 "home" pictures per camera for different times of day, in `data/views/`.

**Test mode first.** It starts in `/tamper test`: only the owner gets a note saying what it *would* have said, and nothing else changes. Leave it like that for a night or two. If it stays quiet (or only speaks up when a camera really moved), send `/tamper on`. `/tamper off` turns it off.

If you re-aim a camera on purpose, redraw its zone with `/zone`. The new view becomes its home.

### Alarm

Gate Watch can sound an alarm in the house: a Spotify song of your choice, on repeat, at 100% volume, on any Spotify Connect speaker (an Amazon Echo works). Needs **Spotify Premium**.

| You send | What happens |
|---|---|
| `/alarm auto on` | Nobody home: a person in a zone during watch hours, or a moved or covered camera (once `/tamper on`), sets the alarm off by itself |
| `/alarm auto off` | Someone home: it only sounds when the owner or an admin sends `/alarm now` (or taps 🚨 under an alert) |
| `/alarm stop` | Anyone approved can stop it (also the 🔕 button under alerts). Nothing else stops it |

Saying "Alexa, stop", turning it down or unplugging the speaker doesn't count: it is checked every 30 seconds, started again, and the owner is told. It also keeps going after a restart.

**Setup (once):**
1. At [developer.spotify.com/dashboard](https://developer.spotify.com/dashboard), create an app (Web API), with Redirect URI `http://127.0.0.1:8888/callback`. Note its Client ID and Client secret.
2. On a computer with a browser: `python scripts/spotify_login.py <client id> <client secret>`, press Agree. It writes `spotify.env`.
3. Copy its three `SPOTIFY_...` lines into the server's `.env` and restart: `docker compose up -d`.
4. In Telegram: `/alarm song <Spotify link>` (Share > Copy link), then `/alarm speaker` and pick the speaker. If the Echo isn't listed, say "Alexa, play Spotify" to it once.
5. Try it: `/alarm now`, then `/alarm stop`.

### Where settings live

`cameras.json` is read **once**, the first time the program starts, to create the cameras. After that the settings (zones, stay times, hours, members) live in the database in `data/gatewatch.db` and you change them from Telegram.

## Other cameras

For a camera that is not Dahua/CP Plus, give the full RTSP URL in `cameras.json`:

```json
{ "name": "porch", "url": "rtsp://user:pass@192.168.1.50:554/stream1", "zone": [[0.1,0.5],[0.9,0.5],[0.9,0.95],[0.1,0.95]] }
```

Find your camera's RTSP URL in its manual or on a site like iSpyConnect's camera database. Passwords with special characters must be URL-encoded (`@` becomes `%40`). The URL here lives in `data/`, which is git-ignored. To grab test frames from such a camera, use any tool that can save a still from RTSP (for example `ffmpeg -i <url> -frames:v 1 data/frame.jpg`).

## Tuning

| Want | Change |
|---|---|
| Fewer false alarms | Tighten the zone; raise `conf` in `gatewatch/detector.py` (default 0.5); use `dwell_s` |
| Faster alerts | Lower `Trigger(3, ...)` frame count in `gatewatch/main.py` |
| Less CPU | Edit `cpus` in `docker-compose.yml`; the loop runs about 2 frames per second |
| Different cooldown | `cooldown_s` default 120 in `gatewatch/logic.py` |

## Troubleshooting

- **No frames / "unreachable" message:** check the IP, login and that the camera is on the same network. Test the stream with VLC using the same RTSP URL.
- **It worked, then stopped ("unreachable"):** the camera's IP address probably changed because your router handed out a new one. Reserve a fixed address for the camera/NVR in your router's DHCP settings ("address reservation" or "static lease") so it never moves, then set `NVR_HOST` to it. To find it again, scan your network for port 554 (RTSP).
- **Digest/401 errors:** wrong password, or the camera locked the account after too many tries.
- **Nothing alerts:** run `preview_zone.py` and check the zone covers the floor where people stand; check the bot is `arm`ed (`status`).
- **Container restarts:** `docker compose logs gatewatch`.
- **No Telegram messages:** you must send `/start` to the bot once before it can message you.

## Security notes

- `.env` and `data/` hold your camera password, bot token and snapshots. Keep them private; they are git-ignored.
- If a token or password leaks, revoke the token in @BotFather (`/revoke`) and change the camera password.
- No ports are opened; the container only makes outbound connections (to your camera and to Telegram).

## Development

```bash
pip install pytest
python -m pytest
```

**Adding a bot command:** write a `cmd_<name>` method on `Controller` in `gatewatch/control.py` and add one row for it to `REGISTRY` in the same file (description, who may use it, button label). The Telegram menu, `/menu` buttons, `/help` and the permission checks are all generated from `REGISTRY`, and a test fails if a command and its row don't match, so the menus can't drift out of date.

The decision logic (zone test, dwell, cooldown, commands, report, moved-camera states) is covered by unit tests with fake cameras and a fake Telegram. The view matcher in `gatewatch/tamper.py` is tested on synthetic scenes (moved, turned away, covered, the NVR's date stamp that doesn't move with the camera). The RTSP reader, the YOLO model and real Telegram calls are not covered by tests.

## Limitations

- It detects *a person in a place*, not intent. "Tampering" with a car is approximated by "someone stayed in the zone".
- Night, rain, heavy shadows and very small or distant people reduce accuracy.
- Moved-camera detection needs some fixed detail in view (walls, gates, poles). A camera looking at a blank wall or open sky can't tell whether it moved. Right after a restart that followed a long outage, a lighting it has never seen can read as "turned away" until it settles.
- If the host loses power or Wi-Fi it can't alert you. A missing daily report is your hint.

## License

MIT
