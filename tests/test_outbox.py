from gatewatch.health import Watchdog, off_notice
from gatewatch.outbox import Outbox
from gatewatch.telegram import Telegram
import gatewatch.telegram as T


class TG:
    def __init__(self):
        self.mode, self.sent, self.tried = "ok", [], []

    def deliver(self, cid, text, jpg=None, buttons=None):
        self.tried.append((cid, bool(jpg)))
        res = self.mode(cid, jpg) if callable(self.mode) else self.mode
        if res == "ok":
            self.sent.append((cid, text, bool(jpg)))
        return res


def make(tmp_path, tg=None):
    now = [1000000.0]
    tg = tg or TG()
    return Outbox(str(tmp_path / "db"), tg, "1", clock=lambda: now[0]), tg, now


def drain(box):
    while box.send_next():
        pass


def test_owner_first_and_once_each(tmp_path):
    box, tg, _ = make(tmp_path)
    box.add(["2", "3", "1", "1"], "hi")
    drain(box)
    assert [s[0] for s in tg.sent] == ["1", "2", "3"] and box.pending() == 0


def test_outage_and_restart_lose_nothing(tmp_path):
    box, tg, now = make(tmp_path)
    pic = tmp_path / "a.jpg"; pic.write_bytes(b"x")
    tg.mode = "retry"
    box.add(["1", "2"], "Person at gate", str(pic))
    for _ in range(20):
        drain(box); now[0] += 60
    box2, tg2, now2 = make(tmp_path)                # restart
    now2[0] = now[0]
    drain(box2)
    photos = [s for s in tg2.sent if s[2]]
    assert [p[0] for p in photos] == ["1", "2"] and all("Late, from" in p[1] for p in photos)
    assert len([s for s in tg2.sent if not s[2]]) == 2      # words-only copy, once per person
    assert box2.pending() == 0


def test_words_get_through_when_photos_cannot(tmp_path):
    box, tg, now = make(tmp_path)
    pic = tmp_path / "a.jpg"; pic.write_bytes(b"x")
    tg.mode = lambda cid, jpg: "retry" if jpg else "ok"
    box.add(["1"], "Person at gate", str(pic))
    for _ in range(4):
        drain(box); now[0] += 10
    assert tg.sent and "Person at gate" in tg.sent[0][1] and box.pending() == 1


def test_blocked_member_does_not_hold_up_others_and_missing_photo_sends_text(tmp_path):
    box, tg, _ = make(tmp_path)
    tg.mode = lambda cid, jpg: "refused" if cid == "2" else "ok"
    box.add(["1", "2", "3"], "hi", str(tmp_path / "gone.jpg"))
    drain(box)
    assert [(s[0], s[2]) for s in tg.sent] == [("1", False), ("3", False)] and box.pending() == 0


def test_only_members_old_messages_expire(tmp_path):
    box, tg, now = make(tmp_path)
    box.add(["1", "2"], "hi")
    now[0] += 3 * 86400
    drain(box)
    assert [s[0] for s in tg.sent] == ["1"]


def test_deliver_results_and_outage_note(monkeypatch):
    tg, notes = Telegram("t", lambda: []), []
    tg.on_outage = lambda a, b: notes.append(b - a)
    clock = [100.0]
    monkeypatch.setattr(T.time, "time", lambda: clock[0])
    tg.last_ok = 100.0
    code = [200]

    class R:
        ok = property(lambda s: s.status_code == 200)
        status_code = property(lambda s: code[0])

    def post(*a, **k):
        if code[0] == 0:
            raise T.requests.ConnectionError()
        return R()
    monkeypatch.setattr(T.requests, "post", post)
    for c, want in [(200, "ok"), (403, "refused"), (401, "retry"), (429, "retry"), (502, "retry"), (0, "retry")]:
        code[0] = c
        assert tg.deliver("1", "x") == want
    clock[0] = 300.0; code[0] = 200
    tg.deliver("1", "x"); tg.deliver("1", "x")
    assert notes == [200.0]


def test_watchdog_restarts_only_when_stuck():
    died, told = [], []
    w = Watchdog(lambda: {"a": (100, 180)}, die=lambda: died.append(1), tell=told.append)
    assert w.check(200) and not died
    assert not told and not w.check(300) and died and "stuck (a)" in told[0]


def test_off_notice():
    assert off_notice(None, 1000) is None and off_notice("980", 1000) is None
    assert "I was off" in off_notice("100", 1000)
