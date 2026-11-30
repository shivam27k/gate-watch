from datetime import datetime, timedelta, timezone

from gatewatch.main import daily_report_tick, watch
from gatewatch.store import Store

IST = timezone(timedelta(hours=5, minutes=30))
SQUARE = [[0.0, 0.0], [1.0, 0.0], [1.0, 1.0], [0.0, 1.0]]


class Frame:
    """A fake picture 100x100 with the detector's answer attached."""
    shape = (100, 100, 3)

    def __init__(self, box=None):
        self.box = box


IN = Frame((40, 20, 60, 80))        # feet at (50, 80): inside the zone
OUT = Frame((240, 20, 260, 80))     # far outside
NONE = Frame(None)


class FakeTG:
    def __init__(self, fail=False):
        self.photos, self.texts, self.fail = [], [], fail

    def send_photo(self, path, caption):
        if self.fail:
            raise RuntimeError("net down")
        self.photos.append(caption)

    def send_text(self, text):
        self.texts.append(text)


class FakeStream:
    def __init__(self, frames):
        self.frames = list(frames)

    def read(self):
        f = self.frames.pop(0)
        if isinstance(f, Exception):
            raise f
        return f


class FakeDet:
    def person_boxes(self, frame):
        return [frame.box] if frame.box else []


def make_clock(start=None, step=0.5):
    t = [start or datetime(2026, 12, 1, 3, 0, tzinfo=IST)]

    def clock():
        t[0] += timedelta(seconds=step)
        return t[0]
    return clock


def setup(tmp_path, name="gate", dwell_s=0, **cam):
    store = Store(str(tmp_path / "s.db"))
    store.upsert_camera({"name": name, "channel": 1, "dwell_s": dwell_s, "zone": SQUARE, **cam})
    return store


def go(tmp_path, frames, store=None, tg=None, name="gate", provider=None, **kw):
    store = store or setup(tmp_path, name)
    tg = tg or FakeTG()
    watch(FakeStream(frames), FakeDet(), tg, store, provider or (lambda: store.camera(name)),
          make_clock(**kw), lambda *a: None, name=name, max_iters=len(frames), sleep=lambda s: None)
    return tg, store


def test_three_in_zone_frames_alert_once(tmp_path):
    tg, store = go(tmp_path, [IN] * 6)
    assert len(tg.photos) == 1 and "Person detected at gate" in tg.photos[0]
    assert [e[2] for e in store.events_since(0)] == ["gate"]


def test_outside_zone_no_alert(tmp_path):
    tg, _ = go(tmp_path, [OUT] * 6)
    assert tg.photos == []


def test_stream_error_does_not_stop_loop(tmp_path):
    tg, _ = go(tmp_path, [IN, RuntimeError("drop"), IN, IN, IN])
    assert len(tg.photos) == 1


def test_paused_no_alert(tmp_path):
    store = setup(tmp_path)
    store.set_paused_until(-1)
    tg, _ = go(tmp_path, [IN] * 6, store=store)
    assert tg.photos == []


def test_pause_that_has_expired_does_not_block(tmp_path):
    store = setup(tmp_path)
    store.set_paused_until(datetime(2026, 12, 1, 2, 0, tzinfo=IST).timestamp())   # an hour before the clock
    tg, _ = go(tmp_path, [IN] * 6, store=store)
    assert len(tg.photos) == 1


def test_outside_watch_hours_no_alert_inside_hours_alert(tmp_path):
    store = setup(tmp_path)
    store.set_setting("schedule", "22:00-06:00")
    tg, _ = go(tmp_path, [IN] * 6, store=store, start=datetime(2026, 12, 1, 12, 0, tzinfo=IST))
    assert tg.photos == []
    tg, _ = go(tmp_path, [IN] * 6, store=store)                       # 03:00 is inside 22:00-06:00
    assert len(tg.photos) == 1


def test_camera_hours_override_the_main_hours(tmp_path):
    store = setup(tmp_path, schedule="always")
    store.set_setting("schedule", "22:00-06:00")
    tg, _ = go(tmp_path, [IN] * 6, store=store, start=datetime(2026, 12, 1, 12, 0, tzinfo=IST))
    assert len(tg.photos) == 1


def test_disabled_camera_no_alert(tmp_path):
    store = setup(tmp_path, enabled=False)
    tg, _ = go(tmp_path, [IN] * 6, store=store)
    assert tg.photos == []


def test_telegram_failure_still_logs_event(tmp_path):
    tg, store = go(tmp_path, [IN] * 4, tg=FakeTG(fail=True))
    assert len(store.events_since(0)) == 1


def test_dwell_needs_five_seconds(tmp_path):
    # 0.5 s per frame: 8 frames ~ 4 s -> no alert; 14 frames ~ 7 s -> alert
    tg, _ = go(tmp_path, [IN] * 8, store=setup(tmp_path, "car", dwell_s=5), name="car")
    assert tg.photos == []
    tg, _ = go(tmp_path, [IN] * 14, store=setup(tmp_path, "car", dwell_s=5), name="car")
    assert len(tg.photos) == 1 and "car" in tg.photos[0]


def test_camera_removed_while_running_stops_the_loop(tmp_path):
    store = setup(tmp_path)
    calls = []

    def provider():
        calls.append(1)
        return store.camera("gate") if len(calls) <= 2 else None

    frames = [IN] * 10
    stream = FakeStream(frames)
    watch(stream, FakeDet(), FakeTG(), store, provider, make_clock(), lambda *a: None,
          name="gate", max_iters=10, sleep=lambda s: None)
    assert len(stream.frames) == 8              # stopped after two frames, no crash


def test_zone_edit_applies_live(tmp_path):
    store = setup(tmp_path)
    left = {**store.camera("gate"), "zone": [[0, 0], [0.2, 0], [0.2, 1], [0, 1]]}
    n = []

    def provider():
        n.append(1)
        return store.camera("gate") if len(n) <= 3 else left       # zone moved away from the person

    tg = FakeTG()
    watch(FakeStream([IN] * 8), FakeDet(), tg, store, provider, make_clock(), lambda *a: None,
          name="gate", max_iters=8, sleep=lambda s: None)
    assert len(tg.photos) == 1                                      # alerted before the edit, not after


# --- daily report ---------------------------------------------------------------
def test_daily_report_sent_once_at_default_time(tmp_path):
    store = Store(str(tmp_path / "s.db"))
    tg = FakeTG()
    noon = datetime(2026, 12, 1, 12, 0, tzinfo=IST)
    daily_report_tick(tg, store, noon)
    daily_report_tick(tg, store, noon + timedelta(seconds=30))
    assert sum("Daily report" in t for t in tg.texts) == 1


def test_daily_report_uses_custom_time_and_states_pause(tmp_path):
    store = Store(str(tmp_path / "s.db"))
    store.set_setting("report_time", "18:30")
    store.set_paused_until(-1)
    tg = FakeTG()
    daily_report_tick(tg, store, datetime(2026, 12, 1, 12, 0, tzinfo=IST))
    assert tg.texts == []
    daily_report_tick(tg, store, datetime(2026, 12, 1, 18, 30, tzinfo=IST))
    assert len(tg.texts) == 1 and "Paused" in tg.texts[0]
