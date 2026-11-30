import logging
import os
import threading
import time
from datetime import datetime

from .logic import Trigger, bottom_center, point_in_polygon
from .report import IST, build_report, report_due
from .schedule import camera_window, parse_hhmm, watching
from .services import Services, stream_urls
from .summary import global_window, state_summary

log = logging.getLogger("gatewatch")
STALL_ALERT_S = 300  # tell everyone if a camera gives no frames for this long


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


def watch(stream, detector, tg, store, cfg_provider, clock, save_snapshot, name="camera",
          snapshot_dir="snapshots", max_iters=None, sleep=time.sleep):
    """One camera's loop. `cfg_provider()` returns the camera's current settings, or None
    once the camera has been removed (the loop then ends). Settings are re-read every frame,
    so zone, stay time, hours and pause changes apply immediately."""
    trigger, trigger_dwell = None, None
    last_frame_at = None
    stall_reported = False
    i = 0
    while max_iters is None or i < max_iters:
        i += 1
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
            if ts - last_frame_at >= STALL_ALERT_S and not stall_reported:
                stall_reported = True
                _safe(tg.send_text, f"Camera '{name}' has been unreachable for 5 minutes.")
            sleep(0.5)
            continue
        last_frame_at = ts
        if stall_reported:
            stall_reported = False
            _safe(tg.send_text, f"Camera '{name}' is back.")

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
            sleep(0.5)
            continue
        h, w = frame.shape[:2]
        zone = [(x * w, y * h) for x, y in cam["zone"]]
        in_zone = [b for b in boxes if point_in_polygon(bottom_center(b), zone)]
        if trigger.update(bool(in_zone), ts):
            path = os.path.join(snapshot_dir, f"{name}_{int(ts)}.jpg")
            try:
                save_snapshot(frame, in_zone, zone, path)
            except Exception:
                log.exception("%s: snapshot failed", name)
            store.add_event(ts, path, name)
            _safe(tg.send_photo, path,
                  f"Person detected at {name} — {now.astimezone(IST).strftime('%H:%M:%S')}")
        sleep(0.5)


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

    def __init__(self, store, tg, detector, cfg, save_snapshot):
        self.store, self.tg, self.detector, self.cfg, self.save_snapshot = store, tg, detector, cfg, save_snapshot
        self.threads = {}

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
        stream = Stream(stream_urls(cam, self.cfg), name=name)
        try:
            watch(stream, self.detector, self.tg, self.store, lambda: self.store.camera(name),
                  lambda: datetime.now(IST), self.save_snapshot, name=name, snapshot_dir=self.cfg.snapshot_dir)
        except Exception:
            log.exception("%s: watcher crashed; will restart", name)
        finally:
            stream.close()


def main():
    import json

    from .config import Config
    from .control import Controller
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
    controller = Controller(tg, store, cfg.tg_chat_id, lambda: datetime.now(IST), services=Services(cfg, store),
                            background=lambda fn: threading.Thread(target=fn, daemon=True).start())
    controller.refresh_menus()          # Telegram's menu button, tailored to each person's role
    manager = CameraManager(store, tg, Detector(), cfg, save_snapshot)
    manager.sync()
    tg.send_text("Watch started for: " + (", ".join(c["name"] for c in store.cameras()) or "no cameras yet")
                 + ". Send /menu to control me.")
    last_poll = 0.0
    while True:
        now = time.time()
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
        manager.sync()
        time.sleep(0.5)


if __name__ == "__main__":
    main()
