"""The alarm: a song on a Spotify Connect speaker (an Echo, say) at full volume, on repeat, until
someone stops it from Telegram.

Settings (in the store):
  alarm_auto    "on": person in a zone (or a moved camera, if /tamper on) inside watch hours sets it off
  alarm_song    a Spotify track or playlist link
  alarm_device  the speaker's name as Spotify shows it (e.g. "Hall Echo")
  alarm_ringing "1" while it should be sounding; survives restarts
Talking to the speaker ("Alexa, stop") or unplugging it doesn't count as stopping: it is checked
every CHECK_S seconds and started again, and the owner is told."""
import base64
import logging
import re
import threading
import time

import requests

log = logging.getLogger("gatewatch")
CHECK_S = 30
API = "https://api.spotify.com/v1"


def spotify_uri(link):
    """'https://open.spotify.com/track/ID?si=..' or 'spotify:track:ID' -> 'spotify:track:ID', else None."""
    m = re.search(r"(track|playlist|album)[/:]([A-Za-z0-9]{10,})", link or "")
    return f"spotify:{m.group(1)}:{m.group(2)}" if m else None


class Spotify:
    """Just the Web API calls the alarm needs. Needs Spotify Premium for playback control."""

    def __init__(self, client_id, client_secret, refresh_token):
        self.cid, self.secret, self.refresh = client_id, client_secret, refresh_token
        self._token, self._expires = None, 0.0

    def _auth(self):
        if self._token and time.time() < self._expires - 60:
            return self._token
        basic = base64.b64encode(f"{self.cid}:{self.secret}".encode()).decode()
        r = requests.post("https://accounts.spotify.com/api/token", timeout=15,
                          headers={"Authorization": f"Basic {basic}"},
                          data={"grant_type": "refresh_token", "refresh_token": self.refresh})
        r.raise_for_status()
        j = r.json()
        self._token, self._expires = j["access_token"], time.time() + j.get("expires_in", 3600)
        if j.get("refresh_token"):
            self.refresh = j["refresh_token"]
        return self._token

    def _call(self, method, path, **kw):
        r = requests.request(method, API + path, timeout=15,
                             headers={"Authorization": f"Bearer {self._auth()}"}, **kw)
        if r.status_code >= 400:
            raise RuntimeError(f"Spotify {method} {path.split('?')[0]} -> HTTP {r.status_code}")
        return r.json() if r.content else None

    def devices(self):
        return (self._call("GET", "/me/player/devices") or {}).get("devices", [])

    def state(self):
        return self._call("GET", "/me/player") or {}

    def play(self, device_id, uri):
        body = {"context_uri": uri} if ":track:" not in uri else {"uris": [uri]}
        self._call("PUT", f"/me/player/play?device_id={device_id}", json=body)
        self._call("PUT", f"/me/player/volume?volume_percent=100&device_id={device_id}")
        self._call("PUT", f"/me/player/repeat?state={'track' if ':track:' in uri else 'context'}"
                          f"&device_id={device_id}")

    def pause(self, device_id=None):
        self._call("PUT", "/me/player/pause" + (f"?device_id={device_id}" if device_id else ""))


class Alarm:
    """`spotify` may be None (not set up). `tell_owner(text)` and `tell_all(text)` queue messages."""

    def __init__(self, store, spotify, tell_owner, tell_all, clock=time.time):
        self.store, self.spotify = store, spotify
        self.tell_owner, self.tell_all, self.clock = tell_owner, tell_all, clock
        self._lock = threading.Lock()
        self._problem = None        # last problem told to the owner, so it isn't repeated every check
        self.beat = time.monotonic()

    # --- state ---------------------------------------------------------------
    @property
    def ready(self):
        return self.spotify is not None

    @property
    def ringing(self):
        return self.store.get_setting("alarm_ringing", "") == "1"

    @property
    def auto(self):
        return self.store.get_setting("alarm_auto", "off") == "on"

    def missing(self):
        """What still has to be set before it can ring, as a list of plain sentences."""
        out = []
        if not self.ready:
            out.append("Spotify isn't connected yet (see the README, 'Alarm').")
        if not spotify_uri(self.store.get_setting("alarm_song")):
            out.append("No song set: send /alarm song followed by a Spotify link.")
        if not self.store.get_setting("alarm_device"):
            out.append("No speaker chosen: send /alarm speaker to pick one.")
        return out

    # --- starting and stopping --------------------------------------------------
    def start(self, reason, by_auto=False):
        """Set it off (if not already). Returns False if it can't ring (not set up)."""
        with self._lock:
            if self.ringing:
                return True
            self.store.set_setting("alarm_ringing", "1")
            self.store.set_setting("alarm_reason", reason)
            self._problem = None
        self.tell_all(f"🚨 ALARM ON: {reason}." + (" (automatic)" if by_auto else "")
                      + "\nIt keeps sounding until someone sends /alarm stop.")
        threading.Thread(target=self._safe_check, daemon=True).start()
        return not self.missing()

    def stop(self, by):
        with self._lock:
            was = self.ringing
            self.store.set_setting("alarm_ringing", "")
        if was:
            self.tell_all(f"🔕 Alarm stopped by {by}.")
        if self.ready:
            try:
                self.spotify.pause(self._device_id())
            except Exception as e:
                log.warning("alarm: pause failed: %s", e)
                return False
        return was

    # --- keeping it going -----------------------------------------------------
    def _device_id(self):
        want = (self.store.get_setting("alarm_device") or "").lower()
        for d in self.spotify.devices():
            if want and d.get("name", "").lower() == want:
                return d["id"]
        return None

    def _problem_once(self, text):
        if self._problem != text:
            self._problem = text
            self.tell_owner(text)

    def check(self):
        """While ringing: make sure the song is playing on the speaker, loud; restart it if not."""
        if not self.ringing:
            return
        missing = self.missing()
        if missing:
            return self._problem_once("⚠️ The alarm should be sounding but it isn't set up:\n" + "\n".join(missing))
        uri = spotify_uri(self.store.get_setting("alarm_song"))
        try:
            dev = self._device_id()
            if dev is None:
                return self._problem_once(
                    f"⚠️ The alarm should be sounding, but Spotify can't see the speaker "
                    f"'{self.store.get_setting('alarm_device')}'. Is it unplugged or offline? I keep trying.")
            st = self.state_playing(dev, uri)
            if st == "ok":
                if self._problem:
                    self.tell_owner("✅ The alarm is sounding on the speaker.")
                self._problem = None
                return
            if not self.ringing:            # stopped from Telegram while we were checking
                return
            self.spotify.play(dev, uri)
            if st == "stopped":
                self.tell_owner("⚠️ Someone stopped the alarm at the speaker (not from Telegram). "
                                "I've started it again.")
            log.info("alarm: started on the speaker (%s)", st)
            self._problem = None
        except Exception as e:
            log.warning("alarm: %s", e)
            self._problem_once(f"⚠️ The alarm should be sounding but Spotify isn't responding ({e}). I keep trying.")

    def state_playing(self, dev, uri):
        """'ok' if our song plays on our speaker at full volume; 'stopped' if it was ours but stopped
        or quieter; 'other' otherwise (not started yet, other music, other speaker)."""
        st = self.spotify.state()
        device = st.get("device") or {}
        ours = device.get("id") == dev and (
            (st.get("context") or {}).get("uri") == uri or (st.get("item") or {}).get("uri") == uri)
        if not ours:
            return "other"
        if st.get("is_playing") and (device.get("volume_percent") or 100) >= 100:
            return "ok"
        return "stopped"

    def _safe_check(self):
        try:
            with self._lock:
                self.check()
        except Exception:
            log.exception("alarm check failed")

    def run(self):
        while True:
            self.beat = time.monotonic()
            self._safe_check()
            time.sleep(CHECK_S)

    def start_thread(self):
        threading.Thread(target=self.run, daemon=True).start()
