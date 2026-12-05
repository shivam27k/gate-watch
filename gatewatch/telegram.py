import json
import logging
import time

import requests

log = logging.getLogger("gatewatch")
OUTAGE_S = 60       # tell the owner about outages at least this long, once they are over


def _markup(buttons):
    """buttons: [[(label, callback_data), ...], ...]"""
    if not buttons:
        return None
    return json.dumps({"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in buttons]})


class Telegram:
    """`recipients` is a callable returning the chat ids that get alerts."""

    def __init__(self, token, recipients):
        self.token = token
        self.base = f"https://api.telegram.org/bot{token}"
        self.recipients = recipients
        self.offset = 0
        self.outbox = None          # set: alerts are saved and retried until delivered
        self.last_ok = time.time()
        self._failed = False
        self.on_outage = None       # called with (start, end) once a longer outage is over

    def _post(self, method, **kw):
        for attempt in range(3):
            try:
                r = requests.post(f"{self.base}/{method}", timeout=30, **kw)
                if r.ok:
                    self._reached()
                    return r.json()
                log.warning("telegram %s -> HTTP %s", method, r.status_code)
                if 400 <= r.status_code < 500 and r.status_code != 429:
                    return None            # our mistake (bad chat, bad markup): retrying won't help
            except requests.RequestException as e:
                self._failed = True
                log.warning("telegram %s failed: %s", method, type(e).__name__)  # no URL: it holds the token
            time.sleep(2 ** attempt)
        return None

    def _reached(self):
        now, start, failed = time.time(), self.last_ok, self._failed
        self.last_ok, self._failed = now, False
        if failed and now - start >= OUTAGE_S and self.on_outage:
            try:
                self.on_outage(start, now)
            except Exception:
                log.exception("outage note failed")

    def deliver(self, chat_id, text, jpg=None, buttons=None):
        """One try at sending. "ok"; "refused" (this chat or message will never work); or "retry"."""
        method = "sendPhoto" if jpg else "sendMessage"
        data = {"chat_id": str(chat_id), ("caption" if jpg else "text"): text}
        if buttons:
            data["reply_markup"] = _markup(buttons)
        kw = {"files": {"photo": ("frame.jpg", jpg, "image/jpeg")}} if jpg else {}
        try:
            r = requests.post(f"{self.base}/{method}", timeout=(10, 30), data=data, **kw)
        except requests.RequestException as e:
            self._failed = True
            log.warning("telegram %s failed: %s; will retry", method, type(e).__name__)
            return "retry"
        if r.ok:
            self._reached()
            return "ok"
        log.warning("telegram %s -> HTTP %s", method, r.status_code)
        return "refused" if r.status_code in (400, 403, 413) else "retry"

    # --- sending -----------------------------------------------------------
    def send(self, chat_id, text, buttons=None):
        data = {"chat_id": str(chat_id), "text": text}
        if buttons:
            data["reply_markup"] = _markup(buttons)
        return self._post("sendMessage", data=data)

    def send_text(self, text):
        if self.outbox:
            return self.outbox.add(self.recipients(), text)
        for cid in self.recipients():
            self.send(cid, text)

    def send_photo_bytes(self, chat_id, jpg, caption, buttons=None):
        data = {"chat_id": str(chat_id), "caption": caption}
        if buttons:
            data["reply_markup"] = _markup(buttons)
        return self._post("sendPhoto", data=data, files={"photo": ("frame.jpg", jpg, "image/jpeg")})

    def send_photo(self, path, caption, buttons=None):
        """Alert photo to everyone who should get alerts."""
        if self.outbox:
            return self.outbox.add(self.recipients(), caption, path, buttons)
        try:
            jpg = open(path, "rb").read()
        except OSError:
            jpg = None
        for cid in self.recipients():
            if jpg is None or self.send_photo_bytes(cid, jpg, caption, buttons) is None:
                self.send(cid, caption, buttons)           # photo missing or failed: still tell them

    def answer_callback(self, callback_id):
        self._post("answerCallbackQuery", data={"callback_query_id": callback_id})

    def set_commands(self, commands, chat_id=None):
        """Telegram's menu button. With chat_id, only that chat sees this list; otherwise it's the default."""
        data = {"commands": json.dumps([{"command": c, "description": d} for c, d in commands])}
        if chat_id is not None:
            data["scope"] = json.dumps({"type": "chat", "chat_id": int(chat_id)})
        self._post("setMyCommands", data=data)

    def clear_commands(self, chat_id):
        """Remove a chat's own menu so it falls back to the default one."""
        self._post("deleteMyCommands", data={"scope": json.dumps({"type": "chat", "chat_id": int(chat_id)})})

    # --- receiving ---------------------------------------------------------
    def poll_updates(self):
        res = self._post("getUpdates", data={"offset": self.offset, "timeout": 0,
                                             "allowed_updates": json.dumps(["message", "callback_query"])})
        out = []
        for u in (res or {}).get("result", []):
            self.offset = u["update_id"] + 1
            cq = u.get("callback_query")
            if cq:
                msg = cq.get("message") or {}
                if msg.get("chat", {}).get("type") == "private":
                    out.append({"chat_id": str(msg["chat"]["id"]), "name": cq["from"].get("first_name", "someone"),
                                "text": cq.get("data", ""), "photo_file_id": None, "callback_id": cq["id"]})
                continue
            m = u.get("message") or {}
            if m.get("chat", {}).get("type") != "private":
                continue
            file_id = None
            if m.get("photo"):
                file_id = m["photo"][-1]["file_id"]              # largest size
            elif str(m.get("document", {}).get("mime_type", "")).startswith("image/"):
                file_id = m["document"]["file_id"]
            if not (m.get("text") or m.get("caption") or file_id):
                continue
            out.append({"chat_id": str(m["chat"]["id"]), "name": m.get("from", {}).get("first_name", "someone"),
                        "text": m.get("text") or m.get("caption") or "", "photo_file_id": file_id,
                        "callback_id": None})
        return out

    def download(self, file_id):
        res = self._post("getFile", data={"file_id": file_id})
        path = ((res or {}).get("result") or {}).get("file_path")
        if not path:
            return None
        try:
            r = requests.get(f"https://api.telegram.org/file/bot{self.token}/{path}", timeout=30)
            return r.content if r.ok else None
        except requests.RequestException as e:
            log.warning("telegram download failed: %s", type(e).__name__)
            return None
