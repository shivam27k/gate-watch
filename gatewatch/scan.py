"""Finding cameras: which NVR channels and which devices on the home network serve video.

The decision logic (`new_streams`, `name_error`) is pure; the probing functions do network I/O."""
import hashlib
import re
import socket
from concurrent.futures import ThreadPoolExecutor

# Names that would be confused with words the bot already understands.
RESERVED = {"always", "default", "off", "yes", "cancel", "all", "24h", "menu", "start", "help", "status",
            "pause", "resume", "arm", "disarm", "schedule", "cameras", "zone", "dwell", "scan", "removecam",
            "removemember", "members", "allow", "reporttime", "add"}


def new_streams(configured, found, default_host):
    """Found streams that no configured camera already uses. A stream is (host, channel);
    a camera without a host is on the default host (the NVR). Cameras set up by raw URL are ignored."""
    have = set()
    for c in configured:
        if c.get("url") or c.get("channel") is None:
            continue
        have.add((c.get("host") or default_host, int(c["channel"])))
    return [f for f in found if (f["host"], int(f["channel"])) not in have]


def name_error(name, existing):
    """None if `name` is a usable camera name, else a sentence telling the owner what's wrong."""
    if not name:
        return "Please give it a name."
    if len(name) > 20:
        return "That name is too long. Use up to 20 characters."
    if not re.fullmatch(r"[a-z0-9_-]+", name):
        return "Use only lowercase letters, numbers, - or _ (no spaces), for example: porch"
    if name in RESERVED:
        return f"'{name}' is a word I already use. Pick another name."
    if name in existing:
        return f"There's already a camera called {name}. Pick another name."
    return None


# ---------------------------------------------------------------- network probing
def _md5(s):
    return hashlib.md5(s.encode()).hexdigest()


def rtsp_alive(host, user, password, channel, subtype=0, timeout=4.0):
    """True if `host` serves a video stream for `channel` (Dahua/CP Plus URL scheme, digest login)."""
    url = f"rtsp://{host}:554/cam/realmonitor?channel={channel}&subtype={subtype}"
    try:
        with socket.create_connection((host, 554), timeout=timeout) as s:
            s.settimeout(timeout)

            def ask(cseq, auth=""):
                s.sendall(f"DESCRIBE {url} RTSP/1.0\r\nCSeq: {cseq}\r\nAccept: application/sdp\r\n{auth}\r\n".encode())
                return s.recv(8192).decode("latin1")
            first = ask(1)
            m = re.search(r'realm="([^"]+)", nonce="([^"]+)"', first)
            if not m:
                return first.startswith("RTSP/1.0 200") and "m=video" in first
            realm, nonce = m.groups()
            resp = _md5(f"{_md5(f'{user}:{realm}:{password}')}:{nonce}:{_md5(f'DESCRIBE:{url}')}")
            auth = (f'Authorization: Digest username="{user}", realm="{realm}", nonce="{nonce}", '
                    f'uri="{url}", response="{resp}"\r\n')
            second = ask(2, auth)
            return second.startswith("RTSP/1.0 200") and "m=video" in second
    except OSError:
        return False


def port_open(host, port=554, timeout=0.5):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def scan_streams(nvr_host, user, password, channels=range(1, 17)):
    """Every live stream: the NVR's channels, plus any other device on the same /24 answering on 554."""
    found = []
    with ThreadPoolExecutor(4) as ex:
        alive = list(ex.map(lambda ch: rtsp_alive(nvr_host, user, password, ch), channels))
    for ch, ok in zip(channels, alive):
        if ok:
            found.append({"host": nvr_host, "channel": ch, "label": f"NVR channel {ch}"})
    base = ".".join(nvr_host.split(".")[:3])
    others = [f"{base}.{i}" for i in range(1, 255) if f"{base}.{i}" != nvr_host]
    with ThreadPoolExecutor(64) as ex:
        open_hosts = [h for h, ok in zip(others, ex.map(port_open, others)) if ok]
    for h in open_hosts:
        if rtsp_alive(h, user, password, 1):
            found.append({"host": h, "channel": 1, "label": f"Camera at {h}"})
    return found
