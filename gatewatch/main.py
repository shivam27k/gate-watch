import logging
import os
import threading
import time
from datetime import datetime

from .logic import Trigger, bottom_center, point_in_polygon
from .report import IST, build_report, report_due
from .schedule import ALWAYS, camera_window, parse_hhmm, watching
from .services import Services, stream_urls
from .summary import global_window, state_summary

log = logging.getLogger("gatewatch")
STALL_OWNER_S = 60   # the owner hears first
DETECTOR_ALERT_S = 60
STALL_ALERT_S = 300  # tell everyone if a camera gives no frames for this long
WHOLE_FRAME = [(0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0)]


def _safe(fn, *a):
    try:
        fn(*a)
    except Exception:
        log.exception("send failed")


def _cam_window(cam):
    try:
        return camera_window(cam["schedule"])
    except ValueError:
        return None


def save_view(frame, zone, path):
    """Picture for a tamper message: the frame, with the zone in yellow if there is one."""
    import cv2
    from .zonemap import draw_zone
    cv2.imwrite(path, draw_zone(frame, zone) if zone else frame)


def _tamper_message(name, kind):
    from .tamper import MESSAGES
    return MESSAGES[kind].format(cam=name)


def watch(stream, detector, tg, store, cfg_provider, clock, save_snapshot, name="camera",
          snapshot_dir="snapshots", max_iters=None, sleep=time.sleep, guard=None, save_view=save_view,
          owner_photo=None, owner_text=None, beat=None, alarm=None):
    """One camera's loop. `cfg_provider()` returns the camera's current settings, or None
    once the camera has been removed (the loop then ends). Settings are re-read every frame,
    so zone, stay time, hours and pause changes apply immediately.

    `guard` (a tamper.ViewGuard) notices the camera being moved or covered: it keeps the zone lined
    up with the view, and while the usual view is lost the whole picture is watched. The `tamper`
    setting switches it: "on", "test" (only the owner gets notes, via `owner_photo(path, caption)`,
    and the zone is left alone) or "off"."""
    trigger, trigger_dwell = None, None
    told = {"all": "same", "owner": "same"}     # camera-view state last reported to everyone / the owner
    last_frame_at = None
    stall_reported = owner_stall = False
    det_failing_since, det_reported = None, False
    i = 0
    while max_iters is None or i < max_iters:
        i += 1
        if beat:
            beat()
        cam = cfg_provider()
        if cam is None:
            return
        now = clock()
        ts = now.timestamp()
        try:
            frame = stream.read()
        except Exception:
            log.exception("%s: stream read failed", name)
            frame = None
        if frame is None:
            if last_frame_at is None:
                last_frame_at = ts
            if owner_text and ts - last_frame_at >= STALL_OWNER_S and not owner_stall:
                owner_stall = True
                _safe(owner_text, f"⚠️ No picture from '{name}' for a minute. Still trying.")
            if ts - last_frame_at >= STALL_ALERT_S and not stall_reported:
                stall_reported = True
                _safe(tg.send_text, f"Camera '{name}' has been unreachable for 5 minutes.")
            sleep(0.5)
            continue
        last_frame_at = ts
        if stall_reported:
            stall_reported = False
            _safe(tg.send_text, f"Camera '{name}' is back.")
        elif owner_stall:
            _safe(owner_text, f"✅ '{name}' is back.")
        owner_stall = False

        mode = store.get_setting("tamper", "test") if guard is not None else "off"
        if mode != "off":
            _guard_tick(guard, frame, ts, now, cam, store, tg, name, snapshot_dir, save_view, told,
                        owner_photo if mode == "test" else None, mode == "test", alarm=alarm)

        dwell = cam["dwell_s"] or 0
        if trigger is None or dwell != trigger_dwell:
            trigger, trigger_dwell = Trigger(3, 120, dwell_s=dwell, gap_s=2 if dwell else 0), dwell
        active = watching(now, store.paused_until(), global_window(store), _cam_window(cam), cam["enabled"])
        if not active or len(cam["zone"]) < 3:
            trigger.update(False, ts)
            sleep(0.5)
            continue

        try:
            boxes = detector.person_boxes(frame)
        except Exception:
            log.exception("%s: detector failed", name)
            if det_failing_since is None:
                det_failing_since = ts
            if owner_text and not det_reported and ts - det_failing_since >= DETECTOR_ALERT_S:
                det_reported = True
                _safe(owner_text, f"⚠️ Person detection on '{name}' keeps failing. I can't alert for it right now.")
            sleep(0.5)
            continue
        if det_reported:
            _safe(owner_text, f"✅ Person detection on '{name}' works again.")
        det_failing_since, det_reported = None, False
        h, w = frame.shape[:2]
        norm_zone = guard.zone(cam["zone"]) if mode == "on" else cam["zone"]
        whole = norm_zone is None
        zone = [(x * w, y * h) for x, y in (WHOLE_FRAME if whole else norm_zone)]
        in_zone = [b for b in boxes if point_in_polygon(bottom_center(b), zone)]
        if trigger.update(bool(in_zone), ts):
            path = os.path.join(snapshot_dir, f"{name}_{int(ts)}.jpg")
            try:
                save_snapshot(frame, in_zone, zone, path)
            except Exception:
                log.exception("%s: snapshot failed", name)
            _safe(store.add_event, ts, path, name)
            caption = (f"Person detected at {name} — {now.astimezone(IST).strftime('%H:%M:%S')}"
                       + (" (camera is off its usual view, so I'm watching the whole picture)" if whole else ""))
            if alarm is None:
                _safe(tg.send_photo, path, caption)
            else:
                if alarm.auto:
                    _safe(alarm.start, f"person at {name}", True)
                _safe(tg.send_photo, path, caption, alarm_buttons(alarm))
        sleep(0.5)


def alarm_buttons(alarm):
    return [[("🔕 Stop alarm", "alarm stop")]] if alarm.ringing else [[("🚨 Sound alarm", "alarm now")]]


def _guard_tick(guard, frame, ts, now, cam, store, tg, name, snapshot_dir, save_view, told,
                owner_photo=None, test=False, alarm=None):
    """Run the tamper check and report changes. Tamper alerts ignore watch hours (a camera being
    moved is worth knowing about at any time) but respect pause and a disabled camera.
    In test mode only the owner hears about it (or nobody, without `owner_photo`)."""
    try:
        events = guard.check(frame, ts, cam["zone"])
    except Exception:
        log.exception("%s: view check failed", name)
        return
    for ev in events:
        log.warning("%s: camera view %s%s", name, ev["kind"], " (test mode)" if test else "")
    who = "owner" if test else "all"
    if not watching(now, store.paused_until(), ALWAYS, ALWAYS, cam["enabled"]):
        return                              # told later, once watching again
    if not events and guard.state != told[who] and guard.state != "same" and guard.pending is None:
        # moved while paused, or alerts just switched on: one catch-up warning
        z = guard.zone(cam["zone"])
        events = [{"kind": "moved" if guard.state == "shifted" and z else
                   ("lost" if guard.state == "shifted" else guard.state), "zone": z}]
    for ev in events:
        if ev["kind"] == "restored" and told[who] == "same":
            continue                        # nobody was told it had moved
        path = os.path.join(snapshot_dir, f"{name}_view_{int(ts)}.jpg")
        try:
            save_view(frame, ev["zone"], path)
        except Exception:
            log.exception("%s: view picture failed", name)
        text = _tamper_message(name, ev["kind"])
        if not test and alarm is not None and ev["kind"] in ("moved", "lost", "blind") and alarm.auto \
                and watching(now, store.paused_until(), global_window(store), _cam_window(cam), cam["enabled"]):
            _safe(alarm.start, f"the {name} camera was moved or covered", True)
        if not test:
            _safe(tg.send_photo, path, text, *([alarm_buttons(alarm)] if alarm is not None else []))
        elif owner_photo is not None:
            _safe(owner_photo, path, "🧪 Test mode, only you see this. Nothing was changed. I would have said:\n\n"
                  + text + "\n\nIf that's a false alarm, leave test mode on and report it. "
                  "Once it's been quiet for a night or two, send /tamper on.")
    told[who] = guard.state


def daily_report_tick(tg, store, now):
    """Send the daily report once the (settable) report time has passed."""
    try:
        minutes = parse_hhmm(store.get_setting("report_time", "12:00"))
    except ValueError:
        minutes = 12 * 60
    if report_due(now, store.last_report_date(), minutes // 60, minutes % 60):
        text = build_report(store.events_since(now.timestamp() - 86400), now)
        tg.send_text(text + "\n\n" + state_summary(store, now))
        store.set_last_report_date(now.astimezone(IST).strftime("%Y-%m-%d"))


class CameraManager:
    """Starts a watcher thread for every camera in the store; threads for removed cameras end themselves."""

    def __init__(self, store, tg, detector, cfg, save_snapshot, alarm=None):
        self.store, self.tg, self.detector, self.cfg, self.save_snapshot = store, tg, detector, cfg, save_snapshot
        self.alarm = alarm
        self.threads = {}
        self.beats = {}             # camera name -> last sign of life of its watcher
        self.streams = {}
        self.guards = {}            # camera name -> ViewGuard, for /status

    def _owner_photo(self, path, caption):
        self.tg.outbox.add([self.cfg.tg_chat_id], caption, path)

    def _owner_text(self, text):
        self.tg.outbox.add([self.cfg.tg_chat_id], text)

    def signs_of_life(self):
        out = {f"{n} watcher": (t, 180) for n, t in list(self.beats.items())}
        out.update({f"{n} stream": (s.beat, 180) for n, s in list(self.streams.items())})
        return out

    def view_state(self, name):
        g = self.guards.get(name)
        return g.state if g else "same"

    def sync(self):
        self.threads = {n: t for n, t in self.threads.items() if t.is_alive()}
        for cam in self.store.cameras():
            if cam["name"] not in self.threads:
                t = threading.Thread(target=self._run, args=(cam["name"],), daemon=True)
                self.threads[cam["name"]] = t
                t.start()

    def _run(self, name):
        from .stream import Stream
        cam = self.store.camera(name)
        if cam is None:
            return
        from .tamper import ViewGuard
        stream = self.streams[name] = Stream(stream_urls(cam, self.cfg), name=name)
        guard = self.guards[name] = ViewGuard(name, self.cfg.views_dir)
        try:
            watch(stream, self.detector, self.tg, self.store, lambda: self.store.camera(name),
                  lambda: datetime.now(IST), self.save_snapshot, name=name, snapshot_dir=self.cfg.snapshot_dir,
                  guard=guard, owner_photo=self._owner_photo, owner_text=self._owner_text,
                  beat=lambda: self.beats.__setitem__(name, time.monotonic()), alarm=self.alarm)
        except Exception:
            log.exception("%s: watcher crashed; will restart", name)
        finally:
            stream.close()
            self.beats.pop(name, None)
            self.streams.pop(name, None)


def main():
    import json

    from .config import Config
    from .alarm import Alarm, Spotify
    from .control import Controller
    from .health import Watchdog, off_notice, outage_notice
    from .outbox import Outbox
    from .detector import Detector, save_snapshot
    from .store import Store
    from .telegram import Telegram

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cfg = Config.from_env()
    os.makedirs(cfg.snapshot_dir, exist_ok=True)
    store = Store(cfg.db_path)
    if os.path.exists(cfg.cameras_file):
        store.import_cameras_if_empty(json.load(open(cfg.cameras_file)))
    tg = Telegram(cfg.tg_token, lambda: [cfg.tg_chat_id, *store.members()])
    outbox = tg.outbox = Outbox(cfg.db_path, tg, cfg.tg_chat_id)
    tg.on_outage = lambda a, b: outbox.add([cfg.tg_chat_id], outage_notice(a, b))
    outbox.start()
    note = off_notice(store.get_setting("alive_at"), time.time())
    if note:
        outbox.add([cfg.tg_chat_id], note)
    spotify = (Spotify(cfg.spotify_client_id, cfg.spotify_client_secret, cfg.spotify_refresh_token)
               if cfg.spotify_client_id and cfg.spotify_client_secret and cfg.spotify_refresh_token else None)
    alarm = Alarm(store, spotify, tell_owner=lambda t: outbox.add([cfg.tg_chat_id], t), tell_all=tg.send_text)
    alarm.start_thread()
    manager = CameraManager(store, tg, Detector(), cfg, save_snapshot, alarm=alarm)
    controller = Controller(tg, store, cfg.tg_chat_id, lambda: datetime.now(IST), services=Services(cfg, store),
                            background=lambda fn: threading.Thread(target=fn, daemon=True).start(),
                            view_state=manager.view_state, alarm=alarm)
    manager.sync()                      # start watching before anything that needs the internet
    main_beat = [time.monotonic()]
    Watchdog(lambda: {"control loop": (main_beat[0], 600), "outbox": (outbox.beat, 300), "alarm": (alarm.beat, 300),
                      **manager.signs_of_life()}, cfg.heartbeat_url,
             tell=lambda text: outbox.add([cfg.tg_chat_id], text)).start()
    threading.Thread(target=_safe, args=(controller.refresh_menus,), daemon=True).start()          # Telegram's menu button, tailored to each person's role
    tg.send_text("Watch started for: " + (", ".join(c["name"] for c in store.cameras()) or "no cameras yet")
                 + ". Send /menu to control me.")
    last_poll = last_alive = 0.0
    while True:
        now = time.time()
        main_beat[0] = time.monotonic()
        if now - last_alive >= 15:
            last_alive = now
            _safe(store.set_setting, "alive_at", now)
        if now - last_poll >= 2:
            last_poll = now
            try:
                for u in tg.poll_updates():
                    try:
                        controller.handle(u)
                    except Exception:
                        log.exception("handling an update failed")
                daily_report_tick(tg, store, datetime.now(IST))
            except Exception:
                log.exception("control loop failed")
        _safe(manager.sync)
        time.sleep(0.5)


if __name__ == "__main__":
    main()
