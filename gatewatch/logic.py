from urllib.parse import quote


def point_in_polygon(pt, poly):
    """Ray casting."""
    x, y = pt
    inside = False
    n = len(poly)
    for i in range(n):
        x1, y1 = poly[i]
        x2, y2 = poly[(i + 1) % n]
        if (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / (y2 - y1) + x1:
            inside = not inside
    return inside


def bottom_center(box):
    x1, y1, x2, y2 = box
    return ((x1 + x2) / 2, y2)


class Trigger:
    """Fires once a person has been in the zone for `frames_needed` consecutive frames
    and for at least `dwell_s` seconds (brief misses up to `gap_s` don't reset the
    dwell), then stays quiet for `cooldown_s` seconds."""

    def __init__(self, frames_needed=3, cooldown_s=120, dwell_s=0, gap_s=0):
        self.frames_needed = frames_needed
        self.cooldown_s = cooldown_s
        self.dwell_s = dwell_s
        self.gap_s = gap_s
        self._streak = 0
        self._since = None
        self._last_seen = None
        self._last_fired = None

    def update(self, in_zone, now):
        if not in_zone:
            if self._last_seen is None or now - self._last_seen > self.gap_s:
                self._streak = 0
                self._since = None
            return False
        if self._since is None:
            self._since = now
        self._last_seen = now
        self._streak += 1
        if self._streak < self.frames_needed or now - self._since < self.dwell_s:
            return False
        if self._last_fired is not None and now - self._last_fired < self.cooldown_s:
            return False
        self._last_fired = now
        self._streak = 0
        self._since = None
        return True


class StreamPicker:
    """Picks one stream URL and sticks with it.

    Many NVRs send only one stream per camera (HD or SD, never both), so the URLs are tried
    once each, in order, and the first one that gives pictures is kept: brief drops just
    reconnect to it. If the chosen stream fails `give_up_after` reconnects in a row (the NVR
    was switched to the other stream, say), the URLs are checked once more. `all_failed` is
    set when a whole round found nothing; the caller then waits a few minutes before the next."""

    def __init__(self, urls, give_up_after=3):
        self.urls = list(urls)
        self.n = give_up_after
        self._i = 0
        self._fails = 0
        self.chosen = None
        self.all_failed = False

    @property
    def current(self):
        return self.chosen if self.chosen is not None else self.urls[self._i]

    def report(self, ok):
        """Report whether the last connection to `current` gave pictures. Returns True when
        a stream has just been chosen."""
        self.all_failed = False
        if self.chosen is None:
            if ok:
                self.chosen, self._fails = self.urls[self._i], 0
                return True
            self._i = (self._i + 1) % len(self.urls)
            self.all_failed = self._i == 0
            return False
        if ok:
            self._fails = 0
            return False
        self._fails += 1
        if self._fails >= self.n and len(self.urls) > 1:
            self.chosen, self._i, self._fails = None, 0, 0
        return False


def stream_label(url):
    """'SD' or 'HD' for an NVR stream URL (subtype 0 is the main, full-resolution stream)."""
    if "subtype=0" in url:
        return "HD"
    return "SD" if "subtype=" in url else "its stream"


def rtsp_url(host, user, password, channel, subtype=1):
    return (
        f"rtsp://{quote(user, safe='')}:{quote(password, safe='')}@{host}:554"
        f"/cam/realmonitor?channel={channel}&subtype={subtype}"
    )
