import sys
import time
import types

REAL_SLEEP = time.sleep


def fake_cv2(working, opened_log):
    """A cv2 stand-in: URLs in `working` (a set, can change) give a few frames then drop."""
    class Cap:
        def __init__(self, url, *a):
            self.url, self.left = url, 3
            opened_log.append(url)

        def isOpened(self):
            return self.url in working

        def grab(self):
            if self.url not in working or self.left == 0:
                return False
            self.left -= 1
            return True

        def retrieve(self):
            return True, "frame"

        def release(self):
            pass
    return types.SimpleNamespace(VideoCapture=Cap, CAP_FFMPEG=0,
                                 CAP_PROP_OPEN_TIMEOUT_MSEC=0, CAP_PROP_READ_TIMEOUT_MSEC=0)


def run_stream(monkeypatch, working, seconds):
    from gatewatch import stream as st
    opened = []
    monkeypatch.setitem(sys.modules, "cv2", fake_cv2(working, opened))
    monkeypatch.setattr(st.time, "sleep", lambda s: REAL_SLEEP(0.001))
    s = st.Stream(["sd", "hd"], name="t")
    REAL_SLEEP(seconds)
    s.close()
    REAL_SLEEP(0.05)
    return s, opened


def test_hd_only_nvr_checks_sd_once_then_stays_on_hd(monkeypatch):
    s, opened = run_stream(monkeypatch, {"hd"}, 0.3)
    assert opened[0] == "sd" and opened.count("sd") == 1     # SD checked once only
    assert opened.count("hd") > 3 and s._rot.chosen == "hd"  # reconnects stay on HD


def test_switches_when_chosen_stream_stops(monkeypatch):
    from gatewatch import stream as st
    working = {"sd"}
    opened = []
    monkeypatch.setitem(sys.modules, "cv2", fake_cv2(working, opened))
    monkeypatch.setattr(st.time, "sleep", lambda s: REAL_SLEEP(0.001))
    s = st.Stream(["sd", "hd"], name="t")
    REAL_SLEEP(0.1)
    assert s._rot.chosen == "sd" and "hd" not in opened
    working.discard("sd"); working.add("hd")                 # NVR switched to HD
    REAL_SLEEP(0.3)
    s.close()
    assert s._rot.chosen == "hd"


def test_nothing_answering_waits_before_retrying(monkeypatch):
    from gatewatch import stream as st
    monkeypatch.setattr(st, "RETRY_ALL_S", 60)
    s, opened = run_stream(monkeypatch, set(), 0.3)
    assert opened == ["sd", "hd"]                            # one round, then a long wait
