"""The bot's brain: turns a Telegram update into replies and settings changes.

Pure logic over a `tg` client (send, send_text, send_photo_bytes, answer_callback, download)
and a `Store`, so it can be tested with fakes."""
import logging

from .scan import name_error, new_streams
from .schedule import ALWAYS, parse_duration, parse_hhmm, parse_window
from .summary import fmt_time, state_summary
from .zonemap import ZoneMapError, aspect_ok, zone_from_jpeg

log = logging.getLogger("gatewatch")
STRANGER_REPLY_GAP_S = 600

OWNER_ONLY = {"allow", "removemember", "members", "reporttime", "zone", "dwell", "scan", "removecam"}
USAGE_PAUSE = "Use /pause, /pause 2h, /pause 30m or /pause until 06:00."
USAGE_SCHEDULE = ("Set watch hours like /schedule 22:00-06:00 (HH:MM-HH:MM, overnight is fine), "
                  "or /schedule always for 24 hours. For one camera: /schedule car 00:00-06:00, "
                  "/schedule car always, /schedule car default.")

COMMANDS = [
    ("menu", "Show the menu"), ("status", "What's happening now"),
    ("pause", "Pause watching (e.g. /pause 2h)"), ("resume", "Resume watching"),
    ("schedule", "Set watch hours"), ("cameras", "List cameras"),
    ("zone", "Redraw a camera's zone"), ("scan", "Look for new cameras"),
    ("members", "Who gets alerts"), ("reporttime", "Set daily report time"),
    ("help", "How to use me"),
]


class Controller:
    def __init__(self, tg, store, owner_id, clock, services=None, background=None):
        self.tg, self.store, self.owner = tg, store, str(owner_id)
        self.clock, self.services = clock, services
        self._bg = background or (lambda fn: fn())    # run slow jobs (scans) off the main loop
        self._stranger_last = {}
        self.flows = {}     # per-chat conversations (zone drawing, adding a camera)
        self.scanned = {}   # (host, channel) -> stream found by the last scan

    # ------------------------------------------------------------------ entry
    def handle(self, u):
        cid = str(u["chat_id"])
        if u.get("callback_id"):
            self.tg.answer_callback(u["callback_id"])
        role = "owner" if cid == self.owner else "member" if self.store.is_member(cid) else "stranger"
        if role == "stranger":
            return self._stranger(cid)
        text = (u.get("text") or "").strip()
        name = u.get("name") or "Someone"
        if self._flow(cid, u):
            return
        cmd, args = self._parse(text)
        handler = getattr(self, f"cmd_{cmd}", None) if cmd else None
        if handler is None:
            return self.tg.send(cid, "I didn't get that. Send /menu to see what I can do.")
        needs_owner = cmd in OWNER_ONLY or (cmd == "schedule" and args)
        if needs_owner and role != "owner":
            return self.tg.send(cid, "That's for the owner only.")
        handler(cid, name, args, role)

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
        rows = [[("Status", "status"), ("Pause 1h", "pause 1h"), ("Resume", "resume")],
                [("Cameras", "cameras"), ("Help", "help")]]
        if role == "owner":
            rows += [[("Watch hours", "schedule"), ("Scan for cameras", "scan")],
                     [("Members", "members"), ("Report time", "reporttime")]]
        self.tg.send(cid, "What would you like to do?", rows)

    def cmd_help(self, cid, name, args, role):
        lines = [f"/{c} - {d}" for c, d in COMMANDS]
        extra = ("\nOwner only: /allow <id>, /removemember <id>, /dwell <camera> <seconds>, "
                 "/removecam <camera>.")
        self.tg.send(cid, "I watch your cameras and alert you when a person is in a watched area.\n\n"
                          + "\n".join(lines) + (extra if role == "owner" else ""))

    def cmd_status(self, cid, name, args, role):
        n = len(self.store.events_since(self.clock().timestamp() - 86400))
        self.tg.send(cid, state_summary(self.store, self.clock()) + f"\nDetections in the last 24h: {n}.")

    def cmd_cameras(self, cid, name, args, role):
        buttons = None
        if role == "owner":
            buttons = [[(f"Redraw {c['name']}", f"zone {c['name']}"), (f"Remove {c['name']}", f"removecam {c['name']}")]
                       for c in self.store.cameras()]
        self.tg.send(cid, state_summary(self.store, self.clock()), buttons)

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
        if cid != self.owner:
            self.tg.send(cid, "That's for the owner only.")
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
                        ("12am-6am", "schedule 00:00-06:00")]] if role == "owner" else None
            return self.tg.send(cid, state_summary(self.store, self.clock())
                                + ("\n\n" + USAGE_SCHEDULE if role == "owner" else ""), presets)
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

    # members ---------------------------------------------------------------
    def cmd_allow(self, cid, name, args, role):
        if not args or not args[0].isdigit():
            return self.tg.send(cid, "Use /allow followed by their chat ID (numbers only). "
                                     "They get it by sending the bot a message.")
        self.store.add_member(args[0])
        self.tg.send(args[0], "You've been added. You'll now get alerts. Send /menu to see what you can do.")
        self.tg.send(cid, f"Added {args[0]}. I've told them.")

    def cmd_removemember(self, cid, name, args, role):
        if not args or not args[0].isdigit():
            return self.tg.send(cid, "Use /removemember followed by their chat ID. See /members.")
        self.store.remove_member(args[0])
        self.tg.send(cid, f"Removed {args[0]}.")

    def cmd_members(self, cid, name, args, role):
        ids = self.store.members()
        self.tg.send(cid, "Members who get alerts: " + (", ".join(ids) if ids else "none besides you")
                     + ".\nAdd with /allow <id>, remove with /removemember <id>.")
