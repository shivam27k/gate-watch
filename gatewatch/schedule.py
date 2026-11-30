"""Watch hours, pause durations and the "should this camera be watching now" decision.

All clock times are India time (UTC+5:30, no daylight saving)."""
import re
from datetime import datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))
ALWAYS = (0, 1440)  # a per-camera "watch 24 hours" override (None means "follow the global hours")

_ALWAYS_WORDS = {"", "always", "24h", "24/7", "all", "off"}
_HHMM = r"(\d{1,2}):(\d{2})"


def _minutes(h, m):
    h, m = int(h), int(m)
    if not (0 <= h < 24 and 0 <= m < 60):
        raise ValueError(f"not a valid time: {h}:{m:02d}")
    return h * 60 + m


def parse_hhmm(text):
    """'18:30' -> minutes since midnight."""
    m = re.fullmatch(_HHMM, text.strip())
    if not m:
        raise ValueError("use HH:MM, for example 12:00")
    return _minutes(m[1], m[2])


def camera_window(spec):
    """A camera's stored schedule: None = follow the main hours; 'always' = 24 hours; else a window."""
    if spec is None:
        return None
    w = parse_window(spec)
    return ALWAYS if w is None else w


def describe_window(window):
    if window is None or window == ALWAYS:
        return "24 hours"
    s, e = window
    return f"{s // 60:02d}:{s % 60:02d}-{e // 60:02d}:{e % 60:02d}"


def parse_window(text):
    """'22:00-06:00' -> (1320, 360); 'always'/'24h'/'' -> None (watch all day)."""
    t = text.strip().lower()
    if t in _ALWAYS_WORDS:
        return None
    m = re.fullmatch(_HHMM + r"\s*(?:-|–|to)\s*" + _HHMM, t)
    if not m:
        raise ValueError("use HH:MM-HH:MM, for example 22:00-06:00, or 'always'")
    start, end = _minutes(m[1], m[2]), _minutes(m[3], m[4])
    if start == end:
        raise ValueError("start and end must be different (use 'always' for 24 hours)")
    return (start, end)


def in_window(window, now):
    """Start inclusive, end exclusive; a window with start > end runs overnight."""
    if window is None:
        return True
    cur = now.astimezone(IST)
    minute = cur.hour * 60 + cur.minute
    start, end = window
    return start <= minute < end if start < end else (minute >= start or minute < end)


def parse_duration(text, now):
    """'2h', '30m' or 'until 06:00' -> the moment the pause ends. '' -> None (until resumed)."""
    t = text.strip().lower()
    if not t:
        return None
    m = re.fullmatch(r"(\d+)\s*(m|min|mins|h|hr|hrs)", t)
    if m:
        n = int(m[1])
        return now + (timedelta(minutes=n) if m[2].startswith("m") else timedelta(hours=n))
    m = re.fullmatch(r"until\s+" + _HHMM, t)
    if m:
        minute = _minutes(m[1], m[2])
        cur = now.astimezone(IST)
        target = cur.replace(hour=minute // 60, minute=minute % 60, second=0, microsecond=0)
        return target if target > cur else target + timedelta(days=1)
    raise ValueError("use a length like 2h or 30m, or 'until 06:00'")


def watching(now, paused_until, global_window, cam_window, cam_enabled):
    """paused_until: epoch seconds, -1 = until resumed, None = not paused."""
    if not cam_enabled:
        return False
    if paused_until is not None and (paused_until == -1 or paused_until > now.timestamp()):
        return False
    return in_window(cam_window if cam_window is not None else global_window, now)
