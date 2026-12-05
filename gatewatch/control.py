"""The bot's brain: turns a Telegram update into replies and settings changes.

Pure logic over a `tg` client (send, send_text, send_photo_bytes, answer_callback, download)
and a `Store`, so it can be tested with fakes."""
import logging
import re
from collections import namedtuple

from .scan import name_error, new_streams
from .schedule import ALWAYS, parse_duration, parse_hhmm, parse_window
from .summary import fmt_time, state_summary
from .zonemap import ZoneMapError, aspect_ok, zone_from_jpeg

log = logging.getLogger("gatewatch")
STRANGER_REPLY_GAP_S = 600

STAFF = ("owner", "admin")   # roles that may change settings
VIEW_NOTES = {"shifted": "has been moved (zone shifted to follow it)",
              "lost": "is off its usual view (watching the whole picture)",
              "blind": "shows a black or blank picture (covered?)"}
RESERVED_NICKS = {"owner", "admin", "me", "all"}

# One row per command: this is the single source of truth for Telegram's menu button, the in-chat
# buttons, /help and who may use what. A test fails if a cmd_* handler and a row don't match, so a new
# command can't be forgotten here.
#   level: "all" = any approved person, "staff" = owner or admin, "owner" = owner only
#   label: text of the button in /menu (None = no button)    press: what the button sends
#   hidden: leave out of Telegram's menu and /help (aliases)
Cmd = namedtuple("Cmd", "name desc level label press hidden")


def _c(name, desc, level="all", label=None, press=None, hidden=False):
    return Cmd(name, desc, level, label, press or name, hidden)


REGISTRY = [
    _c("menu", "Show the menu buttons"),
    _c("status", "What's happening now", label="Status"),
    _c("pause", "Pause watching, e.g. /pause 2h or /pause until 06:00", label="Pause 1h", press="pause 1h"),
    _c("resume", "Start watching again", label="Resume"),
    _c("cameras", "List cameras and their settings", label="Cameras"),
    _c("alarm", "The alarm: /alarm stop, /alarm now, /alarm auto on or off", label="Alarm"),
    _c("schedule", "Show watch hours (owner/admin can set them: /schedule 22:00-06:00)", label="Watch hours"),
    _c("help", "What I can do", label="Help"),
    _c("start", "Show the menu buttons", hidden=True),
    _c("arm", "Same as /resume", hidden=True),
    _c("disarm", "Same as /pause", hidden=True),
    _c("reporttime", "Daily report time, e.g. /reporttime 18:30", "staff", "Report time"),
    _c("zone", "Redraw a camera's zone", "staff", "Redraw zone"),
    _c("scan", "Look for new cameras and add them", "staff", "Scan for cameras"),
    _c("dwell", "How long a person must stay before an alert: /dwell car 5", "staff", "Stay time"),
    _c("tamper", "Alerts when a camera is moved or covered: /tamper on, test or off", "staff",
       "Moved-camera alerts"),
    _c("removecam", "Stop watching a camera", "staff", "Remove camera"),
    _c("members", "Who gets alerts", "staff", "Members"),
    _c("allow", "Add someone: /allow <chat id> <nickname>", "staff", "Add member"),
    _c("removemember", "Remove someone (chat id or nickname)", "staff", "Remove member"),
    _c("rename", "Change a nickname: /rename <person> <new nickname>", "staff", "Rename member"),
    _c("admin", "Make someone an admin: /admin <person> [nickname]", "owner", "Make admin"),
    _c("removeadmin", "Take admin away (they stay a member)", "owner", "Remove admin"),
    _c("myname", "Set your own nickname: /myname shivam", "owner", "My nickname"),
]
STAFF_ONLY = {c.name for c in REGISTRY if c.level == "staff"}
OWNER_STRICT = {c.name for c in REGISTRY if c.level == "owner"}   # only the owner (e.g. making admins)


def _allowed(level, role):
    return role == "owner" or (level == "all" and role in ("member", "admin")) \
        or (level == "staff" and role in STAFF)


def commands_for(role):
    """[(name, description)] for Telegram's menu and /help, for someone with this role."""
    if role == "stranger":
        return [("start", "Get your chat ID so the owner can add you")]
    return [(c.name, c.desc) for c in REGISTRY if not c.hidden and _allowed(c.level, role)]
USAGE_PAUSE = "Use /pause, /pause 2h, /pause 30m or /pause until 06:00."
USAGE_SCHEDULE = ("Set watch hours like /schedule 22:00-06:00 (HH:MM-HH:MM, overnight is fine), "
                  "or /schedule always for 24 hours. For one camera: /schedule car 00:00-06:00, "
                  "/schedule car always, /schedule car default.")

class Controller:
    def __init__(self, tg, store, owner_id, clock, services=None, background=None, view_state=None, alarm=None):
        self.alarm = alarm
        self._raw = ""     # the message as typed (links are case-sensitive; commands are lowercased)
        self.tg, self.store, self.owner = tg, store, str(owner_id)
        self.view_state = view_state or (lambda name: "same")   # camera name -> same/shifted/lost/blind
        self.clock, self.services = clock, services
        self._bg = background or (lambda fn: fn())    # run slow jobs (scans) off the main loop
        self._stranger_last = {}
        self._stranger_names = {}   # chat id -> Telegram name, shown as a hint when the owner approves them
        self.flows = {}     # per-chat conversations (zone drawing, adding a camera)
        self.scanned = {}   # (host, channel) -> stream found by the last scan

    # ------------------------------------------------------------------ entry
    def handle(self, u):
        cid = str(u["chat_id"])
        if u.get("callback_id"):
            self.tg.answer_callback(u["callback_id"])
        role = self._role(cid)
        if role == "stranger":
            self._stranger_names[cid] = u.get("name") or ""
            return self._stranger(cid)
        text = (u.get("text") or "").strip()
        row = self.store.member(cid) if role != "owner" else None
        nick = self.store.get_setting("owner_nick") if role == "owner" else (row and row["nickname"])
        name = nick or u.get("name") or "Someone"                           # nickname beats Telegram name
        if self._flow(cid, u):
            return
        self._raw = text
        cmd, args = self._parse(text)
        handler = getattr(self, f"cmd_{cmd}", None) if cmd else None
        if handler is None:
            return self.tg.send(cid, "I didn't get that. Send /menu to see what I can do.")
        if cmd in OWNER_STRICT and role != "owner":
            return self.tg.send(cid, "That's for the owner only.")
        if (cmd in STAFF_ONLY or (cmd == "schedule" and args)) and role not in STAFF:
            return self.tg.send(cid, "That's for the owner or an admin only.")
        handler(cid, name, args, role)

    def _role(self, cid):
        if cid == self.owner:
            return "owner"
        if self.store.is_admin(cid):
            return "admin"
        return "member" if self.store.is_member(cid) else "stranger"

    @staticmethod
    def _parse(text):
        parts = text.lstrip("/").lower().split()
        if not parts:
            return None, []
        return parts[0].split("@")[0], parts[1:]

    def _stranger(self, cid):
        now = self.clock().timestamp()
        last = self._stranger_last.get(cid)
        if last is not None and now - last < STRANGER_REPLY_GAP_S:
            return
        self._stranger_last[cid] = now
        self.tg.send(cid, f"Hi! Your chat ID is {cid}. Please share it with the owner so they can add you. "
                          "You won't get any alerts until they do.")

    # --------------------------------------------------------------- commands
    def cmd_start(self, cid, name, args, role):
        self.cmd_menu(cid, name, args, role)

    def cmd_menu(self, cid, name, args, role):
        buttons = [(c.label, c.press) for c in REGISTRY if c.label and _allowed(c.level, role)]
        rows = [buttons[i:i + 3] for i in range(0, len(buttons), 3)]
        self.tg.send(cid, "What would you like to do? Buttons for things that need more detail "
                          "(like adding a member) show you how to use them.", rows)

    def cmd_help(self, cid, name, args, role):
        lines = [f"/{n} - {d}" for n, d in commands_for(role)]
        self.tg.send(cid, "I watch your cameras and alert you when a person is in a watched area.\n\n"
                          + "\n".join(lines))

    # Telegram's own menu button (the list that appears next to the text box) ---------
    def refresh_menus(self):
        """Set Telegram's command menu for everyone: a short default for people not yet approved,
        and a full per-role list for the owner, admins and members."""
        try:
            self.tg.set_commands(commands_for("stranger"))
            self.tg.set_commands(commands_for("owner"), chat_id=self.owner)
            for r in self.store.member_rows():
                self._menu_for(r["chat_id"])
        except Exception:
            log.exception("could not update Telegram's menu")

    def _menu_for(self, chat_id):
        try:
            self.tg.set_commands(commands_for(self._role(str(chat_id))), chat_id=chat_id)
        except Exception:
            log.exception("could not update Telegram's menu for one person")

    def cmd_status(self, cid, name, args, role):
        n = len(self.store.events_since(self.clock().timestamp() - 86400))
        self.tg.send(cid, state_summary(self.store, self.clock()) + f"\nDetections in the last 24h: {n}."
                     + self._view_notes())

    def _view_notes(self):
        """A warning line for each camera that has been moved, turned away or covered."""
        notes = [f"\n⚠️ The {c['name']} camera {VIEW_NOTES[st]}." for c in self.store.cameras()
                 if (st := self.view_state(c["name"])) in VIEW_NOTES]
        return "\n" + "".join(notes) if notes else ""

    def cmd_cameras(self, cid, name, args, role):
        buttons = None
        if role in STAFF:
            buttons = [[(f"Redraw {c['name']}", f"zone {c['name']}"), (f"Remove {c['name']}", f"removecam {c['name']}")]
                       for c in self.store.cameras()]
        self.tg.send(cid, state_summary(self.store, self.clock()) + self._view_notes(), buttons)

    # cameras: dwell, remove, redraw zone ------------------------------------
    def cmd_dwell(self, cid, name, args, role):
        cam = self.store.camera(args[0]) if args else None
        if cam is None or len(args) < 2 or not args[1].isdigit() or int(args[1]) > 600:
            return self.tg.send(cid, "Use /dwell car 5 (a camera name, then seconds from 0 to 600; "
                                     "0 means alert immediately).")
        cam["dwell_s"] = int(args[1])
        self.store.upsert_camera(cam)
        self.tg.send(cid, f"{cam['name']} will now alert after a person stays {cam['dwell_s']} seconds."
                     if cam["dwell_s"] else f"{cam['name']} will now alert immediately.")

    def cmd_removecam(self, cid, name, args, role):
        cam = self.store.camera(args[0]) if args else None
        if cam is None:
            return self.tg.send(cid, "Use /removecam followed by a camera name. See /cameras.")
        if len(args) > 1 and args[1] == "yes":
            self.store.remove_camera(cam["name"])
            return self.tg.send(cid, f"Removed {cam['name']}. It is no longer watched.")
        self.tg.send(cid, f"Remove {cam['name']}? It will stop being watched.",
                     [[(f"Yes, remove {cam['name']}", f"removecam {cam['name']} yes"), ("Cancel", "cancel")]])

    def cmd_zone(self, cid, name, args, role):
        cams = self.store.cameras()
        if not args and len(cams) != 1:
            return self.tg.send(cid, "Which camera?", [[(c["name"], f"zone {c['name']}")] for c in cams])
        cam = cams[0] if not args else self.store.camera(args[0])
        if cam is None:
            return self.tg.send(cid, f"I don't know a camera called '{args[0]}'. Try /cameras.")
        self._start_draw(cid, cam, new=None)

    # drawing flow --------------------------------------------------------------
    def _start_draw(self, cid, cam, new):
        jpg = self.services.frame_jpeg(cam) if self.services else None
        if jpg is None:
            return self.tg.send(cid, f"I can't get a picture from {cam['name']} right now. "
                                     "Check that it's online and try again.")
        self.tg.send_photo_bytes(
            cid, jpg, f"Draw a closed red line around the area to watch on {cam['name']}, then send the picture "
                      "back to me. Draw on this picture and don't crop it. /cancel to stop.",
            [[("Cancel", "cancel")]])
        self.flows[cid] = {"mode": "draw", "camera": cam["name"], "new": new,
                           "aspect": self.services.frame_aspect(cam)}

    def _flow_cam(self, flow):
        return flow["new"] or self.store.camera(flow["camera"])

    def _flow(self, cid, u):
        """Handles conversation steps. Returns True if the message was consumed."""
        flow = self.flows.get(cid)
        text = (u.get("text") or "").strip().lower().lstrip("/")
        file_id = u.get("photo_file_id")
        if text == "cancel":
            self.flows.pop(cid, None)
            self.tg.send(cid, "Cancelled." if flow else "Nothing to cancel.")
            return True
        if text.startswith("add:"):
            return self._add_pressed(cid, text)
        if flow is None:
            if text.startswith(("zone:", "dwellset:")):
                self.tg.send(cid, "That button has expired. Start again with /zone or /scan.")
                return True
            if file_id:
                self.tg.send(cid, "I wasn't expecting a picture. Use /zone to redraw a camera's area.")
                return True
            return False
        if file_id and flow["mode"] in ("draw", "confirm"):
            return self._on_drawing(cid, flow, file_id) or True
        if flow["mode"] == "draw":
            if self._is_command(text):
                return False
            self.tg.send(cid, "Please send the picture with your red outline, or /cancel.")
            return True
        if flow["mode"] == "confirm":
            if text == "zone:ok":
                self._apply_zone(cid, flow)
                return True
            if self._is_command(text):
                return False
            self.tg.send(cid, "Tap the green button to use this area, send a new drawing, or /cancel.")
            return True
        if flow["mode"] == "name":
            if self._is_command(text):
                return False
            err = name_error(text, [c["name"] for c in self.store.cameras()])
            if err:
                self.tg.send(cid, err)
                return True
            flow["new"]["name"] = text
            self.flows.pop(cid, None)           # _start_draw re-creates the flow if the camera answers
            self._start_draw(cid, flow["new"], new=flow["new"])
            return True
        if flow["mode"] == "dwell":
            if text.startswith("dwellset:") and text[9:].isdigit():
                self._save_new_camera(cid, flow, int(text[9:]))
                return True
            if self._is_command(text):
                return False
            self.tg.send(cid, "Tap one of the buttons above to choose when it should alert, or /cancel.")
            return True
        return False

    # scan and add a camera ----------------------------------------------------
    def cmd_scan(self, cid, name, args, role):
        if not self.services:
            return self.tg.send(cid, "Scanning isn't available right now.")
        self.tg.send(cid, "Looking for cameras on your network. This can take up to a minute...")
        self._bg(lambda: self._do_scan(cid))

    def _do_scan(self, cid):
        try:
            found = self.services.scan()
        except Exception:
            log.exception("scan failed")
            return self.tg.send(cid, "The scan failed. Try again in a minute.")
        new = new_streams(self.store.cameras(), found, self.services.nvr_host)
        self.scanned = {(f["host"], int(f["channel"])): f for f in new}
        if not new:
            return self.tg.send(cid, f"No new cameras found. {len(self.store.cameras())} already set up "
                                     "(see /cameras). If you just plugged one in, give it a minute to start.")
        self.tg.send(cid, f"Found {len(new)} new camera(s). Tap Add on the ones you want.")
        for f in new:
            cam = {"name": f["label"], "host": f["host"], "channel": f["channel"]}
            jpg = self.services.frame_jpeg(cam)
            caption = f"New camera: {f['label']}"
            buttons = [[("➕ Add this camera", f"add:{f['host']}:{f['channel']}")]]
            if jpg is None:
                self.tg.send(cid, caption + " (I couldn't get a picture from it yet)", buttons)
            else:
                self.tg.send_photo_bytes(cid, jpg, caption, buttons)

    def _add_pressed(self, cid, text):
        if self._role(cid) not in STAFF:
            self.tg.send(cid, "That's for the owner or an admin only.")
            return True
        try:
            _, host, channel = text.split(":")
            item = self.scanned.get((host, int(channel)))
        except ValueError:
            item = None
        if item is None:
            self.tg.send(cid, "That button has expired. Run /scan again.")
            return True
        self.flows[cid] = {"mode": "name", "camera": None,
                           "new": {"host": host, "channel": int(channel), "label": item["label"]}}
        self.tg.send(cid, "What should this camera be called? Use letters, numbers, - or _ (for example: porch).")
        return True

    def _finish_new_camera_zone(self, cid, flow):
        flow["mode"] = "dwell"
        self.tg.send(cid, f"When should {flow['new']['name']} alert?",
                     [[("Immediately", "dwellset:0"), ("After 5 seconds", "dwellset:5"),
                       ("After 10 seconds", "dwellset:10")]])

    def _save_new_camera(self, cid, flow, dwell):
        new = flow["new"]
        host = None if new["host"] == self.services.nvr_host else new["host"]   # None = follow the NVR setting
        self.store.upsert_camera({"name": new["name"], "channel": new["channel"], "host": host,
                                  "dwell_s": dwell, "zone": flow["zone"], "schedule": None, "enabled": True})
        self.flows.pop(cid, None)
        self.tg.send(cid, f"Now watching {new['name']}, "
                          + ("alerting immediately" if not dwell else f"alerting after {dwell} seconds")
                          + ". It's live, no restart needed.")

    def _is_command(self, text):
        parts = text.split()
        return bool(parts) and hasattr(self, f"cmd_{parts[0].split('@')[0]}")

    def _on_drawing(self, cid, flow, file_id):
        try:
            zone, (w, h) = zone_from_jpeg(self.tg.download(file_id))
        except ZoneMapError as e:
            return self.tg.send(cid, str(e))
        if flow.get("aspect") and not aspect_ok(w, h, *flow["aspect"]):
            return self.tg.send(cid, "That picture is a different shape from the camera's view. Please draw on "
                                     "the picture I sent you and don't crop it.")
        overlay = self.services.overlay_jpeg(self._flow_cam(flow), zone)
        flow.update(mode="confirm", zone=zone)
        caption = "Is this the area you want watched? The yellow part is the zone."
        buttons = [[("✅ Use this area", "zone:ok"), ("❌ Cancel", "cancel")]]
        if overlay is None:
            self.tg.send(cid, caption, buttons)
        else:
            self.tg.send_photo_bytes(cid, overlay, caption, buttons)

    def _apply_zone(self, cid, flow):
        cam = self._flow_cam(flow)
        if flow["new"] is None:
            cam["zone"] = flow["zone"]
            self.store.upsert_camera(cam)
            self.flows.pop(cid, None)
            return self.tg.send(cid, f"Zone updated for {cam['name']}. It's live now.")
        self._finish_new_camera_zone(cid, flow)

    # pause / resume ---------------------------------------------------------
    def cmd_pause(self, cid, name, args, role):
        now = self.clock()
        try:
            until = parse_duration(" ".join(args), now)
        except ValueError:
            return self.tg.send(cid, USAGE_PAUSE)
        self.store.set_paused_until(-1 if until is None else until.timestamp())
        when = "until someone sends /resume" if until is None else f"until {fmt_time(until.timestamp())} (IST)"
        self.tg.send_text(f"Paused by {name} {when}.")

    def cmd_resume(self, cid, name, args, role):
        self.store.set_paused_until(None)
        self.tg.send_text(f"Watching resumed by {name}.")

    def cmd_disarm(self, cid, name, args, role):
        self.cmd_pause(cid, name, [], role)

    def cmd_arm(self, cid, name, args, role):
        self.cmd_resume(cid, name, args, role)

    # schedule / report time --------------------------------------------------
    def cmd_schedule(self, cid, name, args, role):
        if not args:
            presets = [[("24 hours", "schedule always"), ("10pm-6am", "schedule 22:00-06:00"),
                        ("12am-6am", "schedule 00:00-06:00")]] if role in STAFF else None
            return self.tg.send(cid, state_summary(self.store, self.clock())
                                + ("\n\n" + USAGE_SCHEDULE if role in STAFF else ""), presets)
        cam = self.store.camera(args[0])
        if cam is not None or (len(args) > 1 and not args[0][:1].isdigit() and args[0] not in ("always", "24h", "off")):
            if cam is None:
                return self.tg.send(cid, f"I don't know a camera called '{args[0]}'. Try /cameras.")
            spec = " ".join(args[1:]) or "default"
            if spec == "default":
                value = None
            else:
                try:
                    value = "always" if parse_window(spec) is None else spec.replace(" ", "")
                except ValueError:
                    return self.tg.send(cid, USAGE_SCHEDULE)
            cam["schedule"] = value
            self.store.upsert_camera(cam)
        else:
            spec = " ".join(args)
            try:
                window = parse_window(spec)
            except ValueError:
                return self.tg.send(cid, USAGE_SCHEDULE)
            self.store.set_setting("schedule", "" if window is None else spec.replace(" ", ""))
        self.tg.send(cid, "Done.\n" + state_summary(self.store, self.clock()))

    def cmd_reporttime(self, cid, name, args, role):
        current = self.store.get_setting("report_time", "12:00")
        if not args:
            return self.tg.send(cid, f"The daily report goes out at {current} (India time). "
                                     "Change it with /reporttime 18:30.")
        try:
            m = parse_hhmm(args[0])
        except ValueError:
            return self.tg.send(cid, "Use HH:MM, for example /reporttime 12:00.")
        self.store.set_setting("report_time", f"{m // 60:02d}:{m % 60:02d}")
        self.tg.send(cid, f"The daily report will now go out at {m // 60:02d}:{m % 60:02d} (India time).")

    # alarm -------------------------------------------------------------------
    def cmd_alarm(self, cid, name, args, role):
        a = self.alarm
        if a is None:
            return self.tg.send(cid, "There's no alarm on this setup.")
        sub = args[0] if args else ""
        staff = role in STAFF
        if sub in ("stop", "off", "silence"):
            a.stop(name)
            return self.tg.send(cid, "Stopping the alarm." if a.ready else "The alarm is off.")
        if sub in ("now", "on", "ring", "start"):
            if not staff:
                return self.tg.send(cid, "Only the owner or an admin can set the alarm off. Ask them, or call.")
            missing = a.missing()
            if missing:
                return self.tg.send(cid, "The alarm can't sound yet:\n" + "\n".join(missing))
            a.start(f"set off by {name}")
            return
        if sub == "auto":
            if not staff:
                return self.tg.send(cid, "That's for the owner or an admin only.")
            if len(args) < 2 or args[1] not in ("on", "off"):
                return self.tg.send(cid, "Use /alarm auto on (nobody home) or /alarm auto off (someone home).")
            self.store.set_setting("alarm_auto", args[1])
            if args[1] == "on":
                note = "\n\n⚠️ It can't sound yet:\n" + "\n".join(a.missing()) if a.missing() else ""
                return self.tg.send(cid, "Automatic alarm ON: a person in a zone during watch hours (or a moved "
                                         "camera, if /tamper on) sets it off, until someone sends /alarm stop." + note)
            return self.tg.send(cid, "Automatic alarm OFF: it only sounds when the owner or an admin sends /alarm now.")
        if sub == "song":
            if not staff:
                return self.tg.send(cid, "That's for the owner or an admin only.")
            from .alarm import spotify_uri
            raw = self._raw.split()
            link = raw[2] if len(raw) > 2 else ""
            if not spotify_uri(link):
                return self.tg.send(cid, "Send /alarm song followed by a Spotify track or playlist link "
                                         "(Share > Copy link in Spotify).")
            self.store.set_setting("alarm_song", link)
            return self.tg.send(cid, "Alarm song saved.")
        if sub == "speaker":
            if not staff:
                return self.tg.send(cid, "That's for the owner or an admin only.")
            if not a.ready:
                return self.tg.send(cid, "Spotify isn't connected yet.")
            try:
                names = [d["name"] for d in a.spotify.devices()]
            except Exception as e:
                return self.tg.send(cid, f"Couldn't ask Spotify for speakers ({e}).")
            if len(args) > 1 and args[1].isdigit() and int(args[1]) < len(names):
                self.store.set_setting("alarm_device", names[int(args[1])])
                return self.tg.send(cid, f"The alarm will play on '{names[int(args[1])]}'.")
            if not names:
                return self.tg.send(cid, "Spotify can't see any speaker right now. Say 'Alexa, play Spotify' to the "
                                         "Echo once (so it shows up), then send /alarm speaker again.")
            return self.tg.send(cid, "Which speaker should the alarm play on?",
                                [[(n, f"alarm speaker {i}")] for i, n in enumerate(names)])
        # no or unknown sub-command: show where things stand
        lines = ["🚨 The alarm is SOUNDING (" + (self.store.get_setting("alarm_reason") or "") + ")."
                 if a.ringing else "The alarm is quiet.",
                 "Automatic: " + ("ON (nobody home)" if a.auto else "OFF (it only sounds when told to)") + ".",
                 f"Speaker: {self.store.get_setting('alarm_device') or 'not chosen'}.",
                 "Song: " + ("set" if self.store.get_setting("alarm_song") else "not set") + "."]
        lines += [f"⚠️ {m}" for m in a.missing()]
        if a.ringing:
            buttons = [[("🔕 Stop alarm", "alarm stop")]]
        elif staff:
            buttons = [[("🚨 Sound it now", "alarm now")],
                       [("Auto ON (away)", "alarm auto on"), ("Auto OFF (home)", "alarm auto off")]]
        else:
            buttons = None
        self.tg.send(cid, "\n".join(lines) + ("\n\nOwner/admin: /alarm song <link>, /alarm speaker." if staff else ""),
                     buttons)

    TAMPER_MODES = {
        "on": "ON: everyone is alerted if a camera is moved, turned away or covered, and the zone follows "
              "the camera when it's moved.",
        "test": "TEST: only the owner gets a note saying what I would have alerted, and nothing is changed. "
                "Good for a night or two, to check it doesn't cry wolf.",
        "off": "OFF: I don't check whether cameras have been moved.",
    }

    def cmd_tamper(self, cid, name, args, role):
        current = self.store.get_setting("tamper", "test")
        if not args:
            return self.tg.send(cid, f"Moved-camera alerts are {self.TAMPER_MODES[current]}\n\n"
                                     "Change with /tamper on, /tamper test or /tamper off.",
                                [[("On", "tamper on"), ("Test", "tamper test"), ("Off", "tamper off")]])
        mode = {"observe": "test", "trial": "test"}.get(args[0], args[0])
        if mode not in self.TAMPER_MODES:
            return self.tg.send(cid, "Use /tamper on, /tamper test or /tamper off.")
        self.store.set_setting("tamper", mode)
        self.tg.send(cid, f"Moved-camera alerts are now {self.TAMPER_MODES[mode]}")

    # members ---------------------------------------------------------------
    def _owner_nick(self):
        return (self.store.get_setting("owner_nick") or "").lower()

    def _is_owner_ref(self, ref):
        ref = ref.lower()
        return ref == self.owner or (bool(self._owner_nick()) and ref == self._owner_nick())

    def _nick_error(self, nick, except_id=None, for_owner=False):
        """None if `nick` is a usable, unique nickname (the owner's counts too), else what's wrong with it."""
        if not re.fullmatch(r"[a-z0-9_-]{1,20}", nick):
            return "Nicknames use lowercase letters, numbers, - or _, up to 20 characters (for example: mom)."
        if nick.isdigit():
            return "A nickname can't be only numbers: it could be mistaken for a chat ID."
        if nick in RESERVED_NICKS:
            return f"'{nick}' is reserved. Pick another nickname."
        if self.store.nickname_taken(nick, except_id) or (not for_owner and nick == self._owner_nick()):
            return f"There's already someone called {nick}. Nicknames must be unique."
        return None

    def cmd_myname(self, cid, name, args, role):
        nick = " ".join(args).lower()
        if not nick:
            return self.tg.send(cid, "Use /myname followed by a nickname, for example /myname shivam. "
                                     + (f"Right now I call you {self._owner_nick()}." if self._owner_nick()
                                        else "Right now I use your Telegram name."))
        err = self._nick_error(nick, for_owner=True)
        if err:
            return self.tg.send(cid, err)
        self.store.set_setting("owner_nick", nick)
        self.tg.send(cid, f"Got it, I'll call you {nick}.")

    @staticmethod
    def _label(row):
        return f"{row['nickname']} ({row['chat_id']})" if row["nickname"] else row["chat_id"]

    def cmd_allow(self, cid, name, args, role):
        if not args or not args[0].isdigit():
            return self.tg.send(cid, "Use /allow <chat id> <nickname>, for example /allow 123456789 mom. "
                                     "They get their chat ID by sending the bot a message.")
        target = args[0]
        if target == self.owner:
            return self.tg.send(cid, "That's the owner, who already has full access.")
        existing = self.store.member(target)
        if existing:
            return self.tg.send(cid, f"{self._label(existing)} is already added. "
                                     "Use /rename to change the nickname.")
        nick = " ".join(args[1:]).lower()
        if not nick:
            hint = self._stranger_names.get(target)
            return self.tg.send(cid, f"Give them a nickname so you can recognise them, for example: "
                                     f"/allow {target} mom" + (f" (their Telegram name is {hint})" if hint else ""))
        err = self._nick_error(nick)
        if err:
            return self.tg.send(cid, err)
        self.store.add_member(target, nick)
        self._menu_for(target)
        self.tg.send(target, f"You've been added as {nick}. You'll now get alerts. Send /menu to see what you can do.")
        self.tg.send(cid, f"Added {nick} ({target}). I've told them.")

    def _target(self, cid, role, args, action):
        """Resolve a person (chat id or nickname) for remove/rename. Returns the row, or None after replying."""
        ref = args[0] if args else ""
        if not ref:
            self.tg.send(cid, f"Use /{action} followed by their chat ID or nickname. See /members.")
            return None
        if self._is_owner_ref(ref):
            self.tg.send(cid, "That's the owner and can't be changed here.")
            return None
        row = self.store.member(ref)
        if row is None:
            self.tg.send(cid, f"I don't know anyone called '{ref}'. See /members.")
            return None
        if row["admin"] and role != "owner":
            self.tg.send(cid, "Only the owner can change an admin.")
            return None
        return row

    def cmd_removemember(self, cid, name, args, role):
        row = self._target(cid, role, args, "removemember")
        if row:
            self.store.remove_member(row["chat_id"])
            try:
                self.tg.clear_commands(row["chat_id"])           # back to the default menu
            except Exception:
                log.exception("could not reset Telegram's menu")
            self.tg.send(cid, f"Removed {self._label(row)}. They no longer get alerts.")

    def cmd_rename(self, cid, name, args, role):
        row = self._target(cid, role, args, "rename")
        if not row:
            return
        nick = " ".join(args[1:]).lower()
        err = self._nick_error(nick, except_id=row["chat_id"]) if nick else "Use /rename <person> <new nickname>."
        if err:
            return self.tg.send(cid, err)
        self.store.set_nickname(row["chat_id"], nick)
        self.tg.send(cid, f"{self._label(row)} is now called {nick}.")

    def cmd_members(self, cid, name, args, role):
        rows = self.store.member_rows()
        lines = [f"- {r['nickname'] or 'no nickname'} ({r['chat_id']})" + (" - admin" if r["admin"] else "")
                 for r in rows]
        owner = f"{self._owner_nick()} ({self.owner})" if self._owner_nick() else self.owner
        self.tg.send(cid, f"Owner: {owner}\n" + ("\n".join(lines) if lines else "No other members yet.")
                     + "\n\nAdd: /allow <id> <nickname>. Remove: /removemember <id or nickname>. "
                       "Rename: /rename <id or nickname> <new nickname>.")

    # admins (owner only) ---------------------------------------------------------
    def cmd_admin(self, cid, name, args, role):
        ref = args[0] if args else ""
        if not ref:
            return self.tg.send(cid, "Use /admin <chat id or nickname>. For someone not added yet, "
                                     "give a nickname too: /admin 123456789 dad.")
        if self._is_owner_ref(ref):
            return self.tg.send(cid, "That's the owner, who already has full access.")
        row = self.store.member(ref)
        if row is None:
            if not ref.isdigit():
                return self.tg.send(cid, f"I don't know anyone called '{ref}'. See /members.")
            nick = " ".join(args[1:]).lower()
            if not nick:
                hint = self._stranger_names.get(ref)
                return self.tg.send(cid, f"Give them a nickname too: /admin {ref} dad"
                                         + (f" (their Telegram name is {hint})" if hint else ""))
            err = self._nick_error(nick)
            if err:
                return self.tg.send(cid, err)
            self.store.add_member(ref, nick, admin=True)
            row = self.store.member(ref)
        elif row["admin"]:
            return self.tg.send(cid, f"{self._label(row)} is already an admin.")
        else:
            self.store.set_admin(row["chat_id"], True)
        self._menu_for(row["chat_id"])
        self.tg.send(row["chat_id"], "You're now an admin. You can change settings, add people and manage "
                                     "cameras. Send /help to see everything.")
        self.tg.send(cid, f"{self._label(row)} is now an admin.")

    def cmd_removeadmin(self, cid, name, args, role):
        row = self.store.member(args[0]) if args else None
        if row is None or not row["admin"]:
            return self.tg.send(cid, "That person isn't an admin. See /members.")
        self.store.set_admin(row["chat_id"], False)
        self._menu_for(row["chat_id"])
        self.tg.send(row["chat_id"], "You're no longer an admin, but you still get alerts.")
        self.tg.send(cid, f"{self._label(row)} is no longer an admin. They stay a member; "
                          "use /removemember to remove them completely.")
