import json
import sqlite3

CAMERA_DEFAULTS = {"channel": None, "host": None, "url": None, "dwell_s": 0,
                   "zone": [], "schedule": None, "enabled": True}


class Store:
    def __init__(self, path):
        self.path = path
        with self._c() as c:
            c.execute("CREATE TABLE IF NOT EXISTS events (ts REAL, snapshot TEXT, camera TEXT DEFAULT '')")
            c.execute("CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT)")
            c.execute("CREATE TABLE IF NOT EXISTS members (chat_id TEXT PRIMARY KEY, nickname TEXT, "
                      "is_admin INTEGER DEFAULT 0)")
            cols = {r[1] for r in c.execute("PRAGMA table_info(members)")}   # databases from older versions
            if "nickname" not in cols:
                c.execute("ALTER TABLE members ADD COLUMN nickname TEXT")
            if "is_admin" not in cols:
                c.execute("ALTER TABLE members ADD COLUMN is_admin INTEGER DEFAULT 0")
            c.execute("CREATE TABLE IF NOT EXISTS cameras (name TEXT PRIMARY KEY, data TEXT)")

    def _c(self):
        return sqlite3.connect(self.path, timeout=10)

    # --- generic settings -------------------------------------------------
    def get_setting(self, k, default=None):
        with self._c() as c:
            r = c.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
        return r[0] if r else default

    def set_setting(self, k, v):
        with self._c() as c:
            c.execute("INSERT OR REPLACE INTO kv VALUES (?, ?)", (k, str(v)))

    def paused_until(self):
        v = self.get_setting("paused_until")
        return None if v in (None, "") else float(v)

    def set_paused_until(self, value):
        self.set_setting("paused_until", "" if value is None else value)

    def last_report_date(self):
        return self.get_setting("last_report")

    def set_last_report_date(self, d):
        self.set_setting("last_report", d)

    # --- events ----------------------------------------------------------
    def add_event(self, ts, snapshot_path, camera=""):
        with self._c() as c:
            c.execute("INSERT INTO events VALUES (?, ?, ?)", (ts, snapshot_path, camera))

    def events_since(self, ts):
        with self._c() as c:
            return [(r[0], r[1], r[2]) for r in c.execute(
                "SELECT ts, snapshot, camera FROM events WHERE ts >= ? ORDER BY ts", (ts,))]

    # --- members ---------------------------------------------------------
    def add_member(self, chat_id, nickname=None, admin=False):
        with self._c() as c:
            c.execute("INSERT OR IGNORE INTO members (chat_id, nickname, is_admin) VALUES (?, ?, ?)",
                      (str(chat_id), nickname, 1 if admin else 0))

    def remove_member(self, chat_id):
        with self._c() as c:
            c.execute("DELETE FROM members WHERE chat_id=?", (str(chat_id),))

    def member_rows(self):
        with self._c() as c:
            return [{"chat_id": r[0], "nickname": r[1], "admin": bool(r[2])}
                    for r in c.execute("SELECT chat_id, nickname, is_admin FROM members ORDER BY rowid")]

    def members(self):
        """Chat ids of everyone approved (admins included)."""
        return [r["chat_id"] for r in self.member_rows()]

    def is_member(self, chat_id):
        return str(chat_id) in self.members()

    def member(self, ref):
        """Look a person up by chat id or by nickname (case-insensitive)."""
        ref = str(ref).strip().lower()
        for r in self.member_rows():
            if r["chat_id"] == ref or (r["nickname"] and r["nickname"].lower() == ref):
                return r
        return None

    def is_admin(self, chat_id):
        return any(r["admin"] and r["chat_id"] == str(chat_id) for r in self.member_rows())

    def set_admin(self, chat_id, admin):
        with self._c() as c:
            c.execute("UPDATE members SET is_admin=? WHERE chat_id=?", (1 if admin else 0, str(chat_id)))

    def set_nickname(self, chat_id, nickname):
        with self._c() as c:
            c.execute("UPDATE members SET nickname=? WHERE chat_id=?", (nickname, str(chat_id)))

    def nickname_taken(self, nickname, except_id=None):
        nick = nickname.strip().lower()
        return any(r["nickname"] and r["nickname"].lower() == nick and r["chat_id"] != str(except_id)
                   for r in self.member_rows())

    # --- cameras ---------------------------------------------------------
    def config_version(self):
        return int(self.get_setting("config_version", 0))

    def _bump(self, c):
        r = c.execute("SELECT v FROM kv WHERE k='config_version'").fetchone()
        c.execute("INSERT OR REPLACE INTO kv VALUES ('config_version', ?)", (str(int(r[0]) + 1 if r else 1),))

    @staticmethod
    def _load(name, data):
        cam = {**CAMERA_DEFAULTS, **json.loads(data)}
        cam["name"] = name
        return cam

    def cameras(self):
        with self._c() as c:
            return [self._load(n, d) for n, d in c.execute("SELECT name, data FROM cameras ORDER BY rowid")]

    def camera(self, name):
        with self._c() as c:
            r = c.execute("SELECT name, data FROM cameras WHERE name=?", (name,)).fetchone()
        return self._load(*r) if r else None

    def upsert_camera(self, cam):
        data = json.dumps({k: v for k, v in cam.items() if k != "name"})
        with self._c() as c:
            if c.execute("SELECT 1 FROM cameras WHERE name=?", (cam["name"],)).fetchone():
                c.execute("UPDATE cameras SET data=? WHERE name=?", (data, cam["name"]))
            else:
                c.execute("INSERT INTO cameras (name, data) VALUES (?, ?)", (cam["name"], data))
            self._bump(c)

    def remove_camera(self, name):
        with self._c() as c:
            c.execute("DELETE FROM cameras WHERE name=?", (name,))
            self._bump(c)

    def import_cameras_if_empty(self, cams):
        if not self.cameras():
            for cam in cams:
                self.upsert_camera(cam)
