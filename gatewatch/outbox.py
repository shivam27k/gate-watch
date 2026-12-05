"""Alerts that must arrive: every message is saved to the database first and kept until Telegram
accepts it, so an internet outage or a restart delays alerts instead of losing them."""
import json
import logging
import sqlite3
import threading
import time
from datetime import datetime

from .report import IST

log = logging.getLogger("gatewatch")
LATE_S = 60                 # say so when a message goes out this late
MEMBER_KEEP_S = 86400       # members: drop messages older than a day. The owner's are never dropped.
TEXT_FIRST_TRIES = 2        # a photo that failed this often: send the words on their own meanwhile


class Outbox:
    """`tg.deliver(chat_id, text, jpg)` returns "ok", "retry" or "refused"."""

    def __init__(self, path, tg, owner, clock=time.time):
        self.path, self.tg, self.owner, self.clock = path, tg, str(owner), clock
        self.wake = threading.Event()
        self.beat = time.monotonic()
        with self._c() as c:
            c.execute("CREATE TABLE IF NOT EXISTS outbox (id INTEGER PRIMARY KEY AUTOINCREMENT, created REAL, "
                      "chat_id TEXT, text TEXT, path TEXT, tries INTEGER DEFAULT 0, next_try REAL DEFAULT 0)")
            if "buttons" not in {r[1] for r in c.execute("PRAGMA table_info(outbox)")}:
                c.execute("ALTER TABLE outbox ADD COLUMN buttons TEXT")

    def _c(self):
        return sqlite3.connect(self.path, timeout=10)

    def add(self, chat_ids, text, path=None, buttons=None):
        now = self.clock()
        b = json.dumps(buttons) if buttons else None
        rows = [(now, cid, text, path, b) for cid in dict.fromkeys(str(c) for c in chat_ids)]
        try:
            with self._c() as c:
                c.executemany("INSERT INTO outbox (created, chat_id, text, path, buttons) VALUES (?, ?, ?, ?, ?)", rows)
        except sqlite3.Error:                       # disk full or similar: at least try right now
            log.exception("could not save an alert; sending it directly")
            for cid in dict.fromkeys(str(c) for c in chat_ids):
                self.tg.deliver(cid, text, self._jpg(path), buttons)
        self.wake.set()

    def pending(self):
        with self._c() as c:
            return c.execute("SELECT COUNT(*) FROM outbox").fetchone()[0]

    @staticmethod
    def _jpg(path):
        if not path:
            return None
        try:
            with open(path, "rb") as f:
                return f.read()
        except OSError:
            return None

    def send_next(self):
        """Try the most urgent waiting message (the owner's first). False when nothing is due."""
        now = self.clock()
        with self._c() as c:
            c.execute("DELETE FROM outbox WHERE chat_id<>? AND created<?", (self.owner, now - MEMBER_KEEP_S))
            row = c.execute("SELECT id, created, chat_id, text, path, tries, buttons FROM outbox WHERE next_try<=? "
                            "ORDER BY chat_id<>?, id LIMIT 1", (now, self.owner)).fetchone()
        if row is None:
            return False
        rid, created, cid, text, path, tries, b = row
        buttons = json.loads(b) if b else None
        if now - created >= LATE_S:
            text = f"⏰ Late, from {datetime.fromtimestamp(created, IST).strftime('%d %b %H:%M:%S')}:\n" + text
        jpg = self._jpg(path)
        res = self.tg.deliver(cid, text, jpg, buttons)
        if res == "refused" and jpg is not None:
            res = self.tg.deliver(cid, text, None, buttons)  # the photo was the problem
        with self._c() as c:
            if res == "retry":
                c.execute("UPDATE outbox SET tries=tries+1, next_try=? WHERE id=?",
                          (now + min(5 * 2 ** min(tries, 4), 60), rid))
                if jpg is not None and tries + 1 == TEXT_FIRST_TRIES:
                    c.execute("INSERT INTO outbox (created, chat_id, text, buttons) VALUES (?, ?, ?, ?)",
                              (created, cid, row[3] + "\n(photo follows when the connection allows)", b))
            else:
                if res == "refused":
                    log.error("Telegram refused a message for one chat; dropped")
                c.execute("DELETE FROM outbox WHERE id=?", (rid,))
        return True

    def run(self):
        while True:
            self.beat = time.monotonic()
            try:
                if self.send_next():
                    continue
            except Exception:
                log.exception("outbox failed; will retry")
            self.wake.wait(1)
            self.wake.clear()

    def start(self):
        threading.Thread(target=self.run, daemon=True).start()
