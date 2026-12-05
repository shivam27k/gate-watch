from gatewatch.alarm import Alarm, spotify_uri
from gatewatch.control import Controller
from gatewatch.main import watch
from gatewatch.store import Store
from test_control import MEMBER, OWNER, Clock, FakeTG as CtlTG
from test_main import IN, NONE, FakeDet, FakeGuard, FakeStream, make_clock, setup

SONG = "https://open.spotify.com/track/4uLU6hMCjMI75M1A2tKUQC?si=AbC"
ECHO = {"id": "echo1", "name": "Hall Echo"}


class FakeSpotify:
    """A speaker that plays what it's told; `offline` hides it, `say_stop()` is 'Alexa, stop'."""

    def __init__(self):
        self.offline, self.calls = False, []
        self.st = {}

    def devices(self):
        return [] if self.offline else [ECHO, {"id": "tv", "name": "TV"}]

    def state(self):
        return self.st

    def play(self, dev, uri):
        self.calls.append(("play", dev, uri))
        self.st = {"device": {"id": dev, "volume_percent": 100}, "item": {"uri": uri}, "is_playing": True}

    def pause(self, dev=None):
        self.calls.append(("pause", dev))
        if self.st:
            self.st["is_playing"] = False

    def say_stop(self):
        self.st["is_playing"] = False


def make_alarm(tmp_path, spotify="fake", song=SONG, device="Hall Echo"):
    store = Store(str(tmp_path / "a.db"))
    if song:
        store.set_setting("alarm_song", song)
    if device:
        store.set_setting("alarm_device", device)
    owner, everyone = [], []
    sp = FakeSpotify() if spotify == "fake" else spotify
    a = Alarm(store, sp, owner.append, everyone.append)
    return a, sp, store, owner, everyone


def test_spotify_links():
    assert spotify_uri(SONG) == "spotify:track:4uLU6hMCjMI75M1A2tKUQC"
    assert spotify_uri("https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M") == \
        "spotify:playlist:37i9dQZF1DXcBWIGoYBM5M"
    assert spotify_uri("hello") is None


def test_rings_loud_and_keeps_ringing_until_stopped_from_telegram(tmp_path):
    a, sp, store, owner, everyone = make_alarm(tmp_path)
    assert a.start("person at gate", by_auto=True)
    a.check()
    assert sp.calls[-1] == ("play", "echo1", "spotify:track:4uLU6hMCjMI75M1A2tKUQC") and "ALARM ON" in everyone[0]
    sp.say_stop()                                   # "Alexa, stop" doesn't count
    a.check()
    assert sp.calls[-1][0] == "play" and "stopped the alarm at the speaker" in owner[-1]
    n = len(sp.calls)
    a.check()
    assert len(sp.calls) == n                       # already playing: left alone
    a.stop("mom")
    assert sp.calls[-1] == ("pause", "echo1") and "stopped by mom" in everyone[-1] and not a.ringing
    a.check()
    assert sp.calls[-1][0] == "pause"               # no restart once stopped properly


def test_survives_a_restart(tmp_path):
    a, sp, store, *_ = make_alarm(tmp_path)
    a.start("x")
    b = Alarm(store, sp, lambda t: None, lambda t: None)    # new process, same database
    assert b.ringing


def test_unplugged_speaker_is_reported_once_and_retried(tmp_path):
    a, sp, store, owner, _ = make_alarm(tmp_path)
    sp.offline = True
    a.start("x")
    a.check(); a.check()
    assert len([m for m in owner if "can't see the speaker" in m]) == 1
    sp.offline = False
    a.check()
    assert sp.calls[-1][0] == "play"


def test_not_set_up_says_what_is_missing(tmp_path):
    a, _, _, owner, _ = make_alarm(tmp_path, spotify=None, song=None, device=None)
    assert a.start("x") is False and len(a.missing()) == 3
    a.check()
    assert "isn't set up" in owner[0]


def ctl(tmp_path):
    a, sp, store, owner, everyone = make_alarm(tmp_path)
    store.add_member(MEMBER)
    tg = CtlTG()
    c = Controller(tg, store, OWNER, Clock(), alarm=a)
    say = lambda who, text: c.handle({"chat_id": who, "text": text})
    return c, a, sp, store, tg, say, everyone


def test_commands_and_who_may_use_them(tmp_path):
    c, a, sp, store, tg, say, everyone = ctl(tmp_path)
    say(MEMBER, "/alarm now")
    assert not a.ringing and "Only the owner or an admin" in tg.to(MEMBER)[-1]
    say(MEMBER, "/alarm auto on")
    assert not a.auto
    say(OWNER, "/alarm auto on")
    assert a.auto
    say(OWNER, "/alarm now")
    assert a.ringing
    say(MEMBER, "alarm stop")                       # the button on an alert
    assert not a.ringing and "stopped by" in everyone[-1]


def test_song_keeps_its_case_and_speaker_is_picked_by_button(tmp_path):
    c, a, sp, store, tg, say, _ = ctl(tmp_path)
    say(OWNER, "/alarm song " + SONG)
    assert store.get_setting("alarm_song") == SONG
    say(OWNER, "/alarm speaker")
    assert tg.sent[-1][2] == [[("Hall Echo", "alarm speaker 0")], [("TV", "alarm speaker 1")]]
    say(OWNER, "alarm speaker 1")
    assert store.get_setting("alarm_device") == "TV"


class PhotoTG:
    def __init__(self):
        self.photos, self.texts = [], []

    def send_photo(self, path, caption, buttons=None):
        self.photos.append((caption, buttons))

    def send_text(self, text):
        self.texts.append(text)


def run_watch(tmp_path, alarm, frames, store=None, guard=None, schedule=None):
    store = store or setup(tmp_path)
    if schedule:
        store.set_setting("schedule", schedule)
    store.set_setting("tamper", "on")
    tg = PhotoTG()
    watch(FakeStream(frames), FakeDet(), tg, store, lambda: store.camera("gate"), make_clock(), lambda *a: None,
          name="gate", snapshot_dir=str(tmp_path), max_iters=len(frames), sleep=lambda s: None,
          guard=guard, save_view=lambda *a: None, alarm=alarm)
    return tg


def test_person_sets_it_off_only_when_automatic(tmp_path):
    a, sp, store, *_ = make_alarm(tmp_path)
    tg = run_watch(tmp_path, a, [IN] * 4)
    assert not a.ringing and tg.photos[0][1] == [[("🚨 Sound alarm", "alarm now")]]
    store.set_setting("alarm_auto", "on")
    (tmp_path / "b").mkdir()
    tg = run_watch(tmp_path / "b", a, [IN] * 4)
    assert a.ringing and tg.photos[0][1] == [[("🔕 Stop alarm", "alarm stop")]]


def test_moved_camera_sets_it_off_only_inside_watch_hours(tmp_path):
    a, sp, store, *_ = make_alarm(tmp_path)
    store.set_setting("alarm_auto", "on")
    moved = lambda: FakeGuard([([{"kind": "blind", "zone": None}], "blind", None)])
    run_watch(tmp_path, a, [NONE], guard=moved(), schedule="09:00-10:00")     # it's 03:00
    assert not a.ringing
    (tmp_path / "b").mkdir()
    run_watch(tmp_path / "b", a, [NONE], guard=moved(), schedule="22:00-06:00")
    assert a.ringing
