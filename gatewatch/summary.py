"""Plain-language description of what the watcher is doing right now."""
from datetime import datetime

from .schedule import IST, camera_window, describe_window, parse_window, watching


def global_window(store):
    try:
        return parse_window(store.get_setting("schedule", "") or "")
    except ValueError:
        return None


def fmt_time(ts):
    return datetime.fromtimestamp(ts, IST).strftime("%H:%M on %d %b")


def state_summary(store, now):
    pu = store.paused_until()
    if pu == -1:
        head = "Paused until someone sends /resume."
    elif pu is not None and pu > now.timestamp():
        head = f"Paused until {fmt_time(pu)} (IST)."
    else:
        head = "Watching is on."
    gw = global_window(store)
    lines = [head, f"Main watch hours: {describe_window(gw)} (India time)."]
    for cam in store.cameras():
        try:
            cw = camera_window(cam["schedule"])
        except ValueError:
            cw = None
        if not cam["enabled"]:
            state = "turned off"
        elif watching(now, pu, gw, cw, True):
            state = "watching now"
        else:
            state = "not watching right now"
        hours = "main hours" if cw is None else describe_window(cw)
        alert = "alerts immediately" if not cam["dwell_s"] else f"alerts after {cam['dwell_s']}s"
        lines.append(f"- {cam['name']}: {state}, {alert}, hours: {hours}")
    return "\n".join(lines)
