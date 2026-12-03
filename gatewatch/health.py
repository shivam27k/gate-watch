"""Notices the watcher itself getting stuck (Docker then restarts it) and reports time it was off."""
import logging
import os
import threading
import time
from datetime import datetime

from .report import IST

log = logging.getLogger("gatewatch")
OFF_NOTICE_S = 60


def hhmm(ts):
    return datetime.fromtimestamp(ts, IST).strftime("%d %b %H:%M:%S")


def off_notice(alive_at, now):
    """Text for the owner if the watcher was off for a while, else None."""
    if not alive_at or now - float(alive_at) < OFF_NOTICE_S:
        return None
    return (f"⚠️ I was off from {hhmm(float(alive_at))} to {hhmm(now)} (IST). "
            "Nothing was watched during that time.")


def outage_notice(start, end):
    return (f"🌐 I couldn't reach Telegram from {hhmm(start)} to {hhmm(end)} (IST). "
            "Any alerts from then are being sent now, marked late.")


class Watchdog:
    """`beats()` gives {part: (last sign of life, seconds allowed)} on the monotonic clock."""

    def __init__(self, beats, ping_url="", die=lambda: os._exit(1), tell=None):
        self.beats, self.ping_url, self.die, self.tell = beats, ping_url, die, tell

    def stuck(self, now):
        return [n for n, (at, limit) in self.beats().items() if now - at > limit]

    def check(self, now):
        bad = self.stuck(now)
        if bad:
            log.error("stuck: %s; restarting", ", ".join(bad))
            try:
                if self.tell:           # saved now, sent after the restart
                    self.tell(f"🔁 I got stuck ({', '.join(bad)}), so I restarted myself.")
            except Exception:
                log.exception("restart note failed")
            self.die()
        return not bad

    def run(self):
        import requests
        last_ping = 0.0
        while True:
            time.sleep(10)
            try:
                ok = self.check(time.monotonic())
            except Exception:
                log.exception("watchdog check failed")
                continue
            if ok and self.ping_url and time.monotonic() - last_ping >= 60:
                last_ping = time.monotonic()
                try:
                    requests.get(self.ping_url, timeout=8)
                except requests.RequestException:
                    pass            # the service at the other end raises the alarm

    def start(self):
        threading.Thread(target=self.run, daemon=True).start()
