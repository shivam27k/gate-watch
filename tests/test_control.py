from datetime import datetime, timedelta, timezone

import pytest

from gatewatch.control import Controller
from gatewatch.store import Store

IST = timezone(timedelta(hours=5, minutes=30))
OWNER, MEMBER, STRANGER = "1", "2", "9"


class FakeTG:
    def __init__(self):
        self.sent, self.broadcasts, self.callbacks, self.photos = [], [], [], []
        self.files = {}
        self.menus = {}     # chat id (None = everyone else) -> command names shown in Telegram's menu

    def set_commands(self, commands, chat_id=None):
        self.menus[None if chat_id is None else str(chat_id)] = [c for c, _ in commands]

    def clear_commands(self, chat_id):
        self.menus.pop(str(chat_id), None)

    def send(self, chat_id, text, buttons=None):
        self.sent.append((str(chat_id), text, buttons))

    def send_text(self, text):
        self.broadcasts.append(text)

    def send_photo_bytes(self, chat_id, jpg, caption, buttons=None):
        self.photos.append((str(chat_id), caption, buttons))

    def answer_callback(self, cid):
        self.callbacks.append(cid)

    def download(self, file_id):
        return self.files.get(file_id, b"")

    def to(self, chat_id):
        return [t for c, t, _ in self.sent if c == str(chat_id)]


class Clock:
    def __init__(self):
        self.now = datetime(2026, 12, 1, 10, 0, tzinfo=IST)

    def __call__(self):
        return self.now


@pytest.fixture
def env(tmp_path):
    store = Store(str(tmp_path / "s.db"))
    store.add_member(MEMBER)
    store.upsert_camera({"name": "car", "channel": 1, "dwell_s": 5, "zone": []})
    store.upsert_camera({"name": "gate", "channel": 3, "dwell_s": 0, "zone": []})
    tg, clock = FakeTG(), Clock()
    return Controller(tg, store, OWNER, clock), tg, store, clock


def say(ctl, who, text, **kw):
    ctl.handle({"chat_id": who, "name": "Name", "text": text, "photo_file_id": None,
                "callback_id": None, **kw})


# --- strangers ---------------------------------------------------------------
def test_stranger_gets_their_id_owner_not_pinged_and_rate_limited(env):
    ctl, tg, store, clock = env
    say(ctl, STRANGER, "hi")
    assert "9" in tg.to(STRANGER)[0] and "owner" in tg.to(STRANGER)[0].lower()
    assert tg.to(OWNER) == [] and tg.broadcasts == []
    say(ctl, STRANGER, "hello again")
    assert len(tg.to(STRANGER)) == 1                      # within 10 minutes: silent
    clock.now += timedelta(minutes=11)
    say(ctl, STRANGER, "hello")
    assert len(tg.to(STRANGER)) == 2
    say(ctl, STRANGER, "pause")                           # strangers can do nothing
    assert store.paused_until() is None


# --- members and owner-only commands -----------------------------------------
@pytest.mark.parametrize("cmd", ["allow 5", "removemember 2", "members", "reporttime 11:00",
                                 "schedule 22:00-06:00", "schedule car 00:00-06:00"])
def test_member_cannot_use_owner_commands(env, cmd):
    ctl, tg, store, _ = env
    say(ctl, MEMBER, cmd)
    assert "owner" in tg.to(MEMBER)[-1].lower()
    assert store.members() == [MEMBER] and store.get_setting("schedule") is None
    assert store.camera("car")["schedule"] is None and store.get_setting("report_time") is None


def test_owner_adds_member_with_nickname_and_removes_by_id_or_nickname(env):
    ctl, tg, store, _ = env
    say(ctl, OWNER, "allow 5")                                   # nickname is required
    assert not store.is_member("5") and "nickname" in tg.to(OWNER)[-1].lower()
    say(ctl, OWNER, "allow 5 Mom")
    assert store.member("5")["nickname"] == "mom" and "mom" in tg.to("5")[-1].lower()
    assert "added" in tg.to(OWNER)[-1].lower()
    say(ctl, "5", "status")
    assert tg.to("5")[-1]
    say(ctl, OWNER, "allow abc kid")
    assert not store.is_member("abc") and "id" in tg.to(OWNER)[-1].lower()
    say(ctl, OWNER, "removemember mom")                          # by nickname
    assert not store.is_member("5")
    say(ctl, OWNER, "allow 5 mom")
    say(ctl, OWNER, "removemember 5")                            # by id
    assert not store.is_member("5")
    say(ctl, OWNER, "removemember nobody")
    assert "nobody" in tg.to(OWNER)[-1]


@pytest.mark.parametrize("nick", ["my mom", "12345", "owner", "x" * 21, "café"])
def test_bad_nicknames_rejected(env, nick):
    ctl, tg, store, _ = env
    say(ctl, OWNER, f"allow 5 {nick}")
    assert not store.is_member("5") and tg.to(OWNER)[-1]


def test_nicknames_are_unique_and_case_insensitive(env):
    ctl, tg, store, _ = env
    say(ctl, OWNER, "allow 5 mom")
    say(ctl, OWNER, "allow 6 MOM")
    assert not store.is_member("6") and "already" in tg.to(OWNER)[-1].lower()
    say(ctl, OWNER, "allow 5 someone")                           # already a member under another nickname
    assert store.member("5")["nickname"] == "mom" and "rename" in tg.to(OWNER)[-1].lower()
    say(ctl, OWNER, "allow 6 dad")
    say(ctl, OWNER, "rename dad mom")
    assert store.member("6")["nickname"] == "dad"
    say(ctl, OWNER, "rename dad papa")
    assert store.member("6")["nickname"] == "papa"


def test_members_list_shows_nicknames_and_admins(env):
    ctl, tg, store, _ = env
    say(ctl, OWNER, "allow 5 mom")
    say(ctl, OWNER, "admin 7 dad")
    text = tg.to(OWNER)[-1]
    say(ctl, OWNER, "members")
    text = tg.to(OWNER)[-1]
    assert "mom" in text and "5" in text and "dad" in text and "admin" in text.lower() and MEMBER in text


def test_owner_cannot_be_removed_or_renamed(env):
    ctl, tg, store, _ = env
    say(ctl, OWNER, "removemember 1")
    assert "owner" in tg.to(OWNER)[-1].lower()
    say(ctl, OWNER, "allow 1 boss")
    assert not store.is_member("1") and "owner" in tg.to(OWNER)[-1].lower()


def test_stranger_name_is_offered_as_a_hint(env):
    ctl, tg, store, _ = env
    ctl.handle({"chat_id": "9", "name": "Bob", "text": "hi", "photo_file_id": None, "callback_id": None})
    say(ctl, OWNER, "allow 9")
    assert "Bob" in tg.to(OWNER)[-1]


# --- the command registry keeps menus, buttons and /help in sync ----------------
import re as _re

from gatewatch.control import REGISTRY, commands_for


def test_every_handler_is_registered_and_every_entry_has_a_handler():
    handlers = {n[4:] for n in dir(Controller) if n.startswith("cmd_")}
    assert handlers == {c.name for c in REGISTRY}, "add new commands to REGISTRY (and vice versa)"


def test_registry_entries_are_valid_for_telegram():
    names = [c.name for c in REGISTRY]
    assert len(names) == len(set(names))
    for c in REGISTRY:
        assert _re.fullmatch(r"[a-z0-9_]{1,32}", c.name) and 0 < len(c.desc) <= 256
        assert c.level in ("all", "staff", "owner")


def test_help_follows_the_registry_per_role(env):
    ctl, tg, store, _ = env
    say(ctl, OWNER, "help")
    owner_help = "\n" + tg.to(OWNER)[-1]
    say(ctl, MEMBER, "help")
    member_help = "\n" + tg.to(MEMBER)[-1]
    for name, _desc in commands_for("owner"):
        assert f"\n/{name} " in owner_help                      # one line per command
    assert "\n/status " in member_help
    assert "\n/allow " not in member_help and "\n/admin " not in member_help
    assert "\n/myname " in owner_help and "\n/myname " not in member_help


def test_menu_buttons_follow_the_registry_per_role(env):
    ctl, tg, store, _ = env
    store.add_member("7", "dad", admin=True)

    def labels(who):
        say(ctl, who, "menu")
        return [b[0] for row in tg.sent[-1][2] for b in row]
    owner, admin, member = labels(OWNER), labels("7"), labels(MEMBER)
    want = lambda lvl: sorted(c.label for c in REGISTRY if c.label and c.level in lvl)
    assert sorted(owner) == want(("all", "staff", "owner"))
    assert sorted(admin) == want(("all", "staff"))
    assert sorted(member) == want(("all",))


def test_every_menu_button_works_even_without_arguments(env):
    ctl, tg, store, _ = env
    for c in REGISTRY:
        if not c.label:
            continue
        before = len(tg.sent) + len(tg.photos) + len(tg.broadcasts)
        say(ctl, OWNER, c.press)
        assert len(tg.sent) + len(tg.photos) + len(tg.broadcasts) > before, f"{c.press} did nothing"
        ctl.flows.clear()
        store.set_paused_until(None)


def test_telegram_menus_are_per_role_and_follow_membership_changes(env):
    ctl, tg, store, _ = env
    ctl.refresh_menus()
    assert tg.menus[None] == ["start"]                                   # people not yet approved
    assert tg.menus[OWNER] == [n for n, _ in commands_for("owner")] and "admin" in tg.menus[OWNER]
    assert tg.menus[MEMBER] == [n for n, _ in commands_for("member")]
    assert "status" in tg.menus[MEMBER] and "allow" not in tg.menus[MEMBER]
    say(ctl, OWNER, "allow 5 mom")
    assert tg.menus["5"] == [n for n, _ in commands_for("member")]
    say(ctl, OWNER, "admin mom")
    assert "allow" in tg.menus["5"] and "admin" not in tg.menus["5"]
    say(ctl, OWNER, "removeadmin mom")
    assert "allow" not in tg.menus["5"]
    say(ctl, OWNER, "removemember mom")
    assert "5" not in tg.menus                                           # back to the default menu


# --- the owner's own nickname --------------------------------------------------
def test_owner_sets_own_nickname_used_in_messages(env):
    ctl, tg, store, _ = env
    say(ctl, OWNER, "myname Shivam")
    assert store.get_setting("owner_nick") == "shivam" and "shivam" in tg.to(OWNER)[-1].lower()
    say(ctl, OWNER, "pause 1h")
    assert "Paused by shivam" in tg.broadcasts[-1]
    say(ctl, OWNER, "members")
    assert "shivam" in tg.to(OWNER)[-1].lower().split("\n")[0]       # first line names the owner


def test_owner_nickname_is_validated_and_unique(env):
    ctl, tg, store, _ = env
    say(ctl, OWNER, "allow 5 mom")
    say(ctl, OWNER, "myname mom")                                    # taken by a member
    assert store.get_setting("owner_nick") is None and "already" in tg.to(OWNER)[-1].lower()
    say(ctl, OWNER, "myname my boss")
    assert store.get_setting("owner_nick") is None
    say(ctl, OWNER, "myname shivam")
    say(ctl, OWNER, "allow 6 shivam")                                # now taken by the owner
    assert not store.is_member("6") and "already" in tg.to(OWNER)[-1].lower()
    say(ctl, OWNER, "removemember shivam")
    assert "owner" in tg.to(OWNER)[-1].lower()
    say(ctl, OWNER, "admin shivam")
    assert "owner" in tg.to(OWNER)[-1].lower() and not store.is_admin("1")


def test_only_the_owner_can_set_the_owner_nickname(env):
    ctl, tg, store, _ = env
    say(ctl, OWNER, "admin 7 dad")
    for who in (MEMBER, "7"):
        say(ctl, who, "myname boss")
        assert "owner" in tg.to(who)[-1].lower()
    assert store.get_setting("owner_nick") is None


# --- admins ------------------------------------------------------------------
def test_admins_can_manage_but_not_other_admins(env):
    ctl, tg, store, _ = env
    say(ctl, OWNER, "admin 7 dad")                               # new id + nickname -> member and admin
    assert store.is_admin("7") and store.member("dad")["chat_id"] == "7" and tg.to("7")
    say(ctl, OWNER, "admin 2")                                   # promote the existing member (MEMBER = "2")
    assert store.is_admin("2")
    say(ctl, "7", "allow 8 kid")                                 # admin adds a member
    assert store.is_member("8")
    say(ctl, "7", "schedule 22:00-06:00")                        # and changes settings
    assert store.get_setting("schedule") == "22:00-06:00"
    say(ctl, "7", "admin 8")                                     # but cannot make admins
    assert not store.is_admin("8") and "owner" in tg.to("7")[-1].lower()
    say(ctl, "7", "removeadmin 2")
    assert store.is_admin("2")
    say(ctl, "7", "removemember 2")                              # cannot remove another admin
    assert store.is_member("2") and "owner" in tg.to("7")[-1].lower()
    say(ctl, "7", "rename 2 bob")
    assert store.member("2")["nickname"] != "bob"


def test_owner_demotes_admin_who_stays_a_member(env):
    ctl, tg, store, _ = env
    say(ctl, OWNER, "admin 7 dad")
    say(ctl, OWNER, "removeadmin dad")
    assert store.is_member("7") and not store.is_admin("7")
    say(ctl, "7", "allow 8 kid")                                 # lost admin powers
    assert not store.is_member("8")


def test_members_cannot_use_admin_commands(env):
    ctl, tg, store, _ = env
    for cmd in ("admin 5 x", "removeadmin 2", "rename 2 zed", "allow 5 x"):
        say(ctl, MEMBER, cmd)
        assert "owner" in tg.to(MEMBER)[-1].lower()
    assert store.members() == [MEMBER]


def test_admins_get_alert_recipients_and_nickname_in_broadcasts(env):
    ctl, tg, store, _ = env
    say(ctl, OWNER, "allow 5 mom")
    say(ctl, "5", "pause 1h")
    assert "mom" in tg.broadcasts[-1]                            # nickname instead of Telegram name
    say(ctl, OWNER, "admin 7 dad")
    assert "7" in store.members() and "5" in store.members()


# --- pause / resume ----------------------------------------------------------
def test_pause_for_duration_then_resume_and_aliases(env):
    ctl, tg, store, clock = env
    say(ctl, MEMBER, "pause 2h")
    assert store.paused_until() == (clock.now + timedelta(hours=2)).timestamp()
    assert "Paused" in tg.broadcasts[-1]
    say(ctl, MEMBER, "resume")
    assert store.paused_until() is None and "resumed" in tg.broadcasts[-1].lower()
    say(ctl, OWNER, "disarm")
    assert store.paused_until() == -1
    say(ctl, OWNER, "arm")
    assert store.paused_until() is None
    say(ctl, OWNER, "pause")
    assert store.paused_until() == -1


def test_bad_pause_text_changes_nothing(env):
    ctl, tg, store, _ = env
    say(ctl, OWNER, "pause soon")
    assert store.paused_until() is None and "2h" in tg.to(OWNER)[-1]


# --- schedule / report time --------------------------------------------------
def test_global_and_camera_schedules(env):
    ctl, tg, store, _ = env
    say(ctl, OWNER, "schedule 22:00-06:00")
    assert store.get_setting("schedule") == "22:00-06:00" and "22:00" in tg.to(OWNER)[-1]
    say(ctl, OWNER, "schedule car 00:00-06:00")
    assert store.camera("car")["schedule"] == "00:00-06:00"
    say(ctl, OWNER, "schedule gate always")
    assert store.camera("gate")["schedule"] == "always"
    say(ctl, OWNER, "schedule car default")
    assert store.camera("car")["schedule"] is None
    say(ctl, OWNER, "schedule always")
    assert store.get_setting("schedule") == ""
    say(ctl, OWNER, "schedule nonsense")
    assert store.get_setting("schedule") == "" and "HH:MM" in tg.to(OWNER)[-1]
    say(ctl, OWNER, "schedule nocam 00:00-06:00")
    assert "camera" in tg.to(OWNER)[-1].lower()


def test_report_time(env):
    ctl, tg, store, _ = env
    say(ctl, OWNER, "reporttime 18:30")
    assert store.get_setting("report_time") == "18:30"
    say(ctl, OWNER, "reporttime 25:99")
    assert store.get_setting("report_time") == "18:30"


# --- status, menu, buttons ---------------------------------------------------
def test_status_describes_pause_hours_and_cameras(env):
    ctl, tg, store, clock = env
    store.set_setting("schedule", "22:00-06:00")
    store.set_paused_until(-1)
    say(ctl, MEMBER, "status")
    text = tg.to(MEMBER)[-1]
    assert "Paused" in text and "22:00" in text and "car" in text and "gate" in text


def test_menu_has_buttons_and_owner_gets_extras(env):
    ctl, tg, _, _ = env
    say(ctl, MEMBER, "menu")
    member_labels = [b[0] for row in tg.sent[-1][2] for b in row]
    say(ctl, OWNER, "/menu")
    owner_labels = [b[0] for row in tg.sent[-1][2] for b in row]
    assert "Status" in member_labels and len(owner_labels) > len(member_labels)


def test_button_press_is_a_command_and_is_acknowledged(env):
    ctl, tg, store, _ = env
    say(ctl, OWNER, "schedule 22:00-06:00", callback_id="cb1")
    assert tg.callbacks == ["cb1"] and store.get_setting("schedule") == "22:00-06:00"


def test_unknown_command_gets_a_hint(env):
    ctl, tg, _, _ = env
    say(ctl, OWNER, "dance")
    assert "/menu" in tg.to(OWNER)[-1]


# --- dwell and removing cameras ----------------------------------------------
def test_dwell_and_removecam(env):
    ctl, tg, store, _ = env
    say(ctl, OWNER, "dwell car 10")
    assert store.camera("car")["dwell_s"] == 10
    say(ctl, OWNER, "dwell car lots")
    assert store.camera("car")["dwell_s"] == 10 and "seconds" in tg.to(OWNER)[-1]
    say(ctl, MEMBER, "dwell car 0")
    assert store.camera("car")["dwell_s"] == 10
    say(ctl, OWNER, "removecam gate")                       # first asks to confirm
    assert store.camera("gate") is not None and tg.sent[-1][2]
    say(ctl, OWNER, "removecam gate yes")
    assert store.camera("gate") is None
    say(ctl, MEMBER, "removecam car yes")
    assert store.camera("car") is not None


# --- redo a zone from a drawn picture ----------------------------------------
import cv2
import numpy as np


def drawn(w=1280, h=720, outline=True):
    img = np.full((h, w, 3), 110, np.uint8)
    if outline:
        pts = np.array([(w * .2, h * .5), (w * .7, h * .4), (w * .8, h * .9), (w * .25, h * .95)], np.int32)
        cv2.polylines(img, [pts], True, (36, 28, 237), 5)
    return cv2.imencode(".jpg", img)[1].tobytes()


class FakeServices:
    nvr_host = "10.0.0.5"

    def __init__(self, ok=True, found=None):
        self.ok = ok
        self.found = found or []

    def scan(self):
        return self.found

    def frame_jpeg(self, cam):
        return b"frame" if self.ok else None

    def overlay_jpeg(self, cam, zone):
        return b"overlay"

    def frame_aspect(self, cam):
        return (1280, 720)


@pytest.fixture
def zenv(tmp_path):
    store = Store(str(tmp_path / "s.db"))
    store.upsert_camera({"name": "car", "channel": 1, "dwell_s": 5, "zone": [[0, 0], [1, 0], [1, 1]]})
    store.upsert_camera({"name": "gate", "channel": 3, "dwell_s": 0, "zone": [[0, 0], [1, 0], [1, 1]]})
    tg = FakeTG()
    return Controller(tg, store, OWNER, Clock(), services=FakeServices()), tg, store


def photo(ctl, who, file_id):
    say(ctl, who, "", photo_file_id=file_id)


def test_member_cannot_start_zone_flow(zenv):
    ctl, tg, store = zenv
    say(ctl, MEMBER, "zone car")
    assert tg.photos == [] and "owner" in tg.to(MEMBER)[-1].lower()


def test_zone_flow_happy_path(zenv):
    ctl, tg, store = zenv
    store.add_member(MEMBER)
    before = store.camera("car")["zone"]
    say(ctl, OWNER, "zone car")
    assert "red" in tg.photos[-1][1].lower()
    tg.files["p1"] = drawn()
    photo(ctl, OWNER, "p1")
    assert tg.photos[-1][1] and any("zone:ok" in b[1] for row in tg.photos[-1][2] for b in row)
    assert store.camera("car")["zone"] == before                  # nothing changes until confirmed
    say(ctl, OWNER, "zone:ok")
    new = store.camera("car")["zone"]
    assert new != before and len(new) >= 3 and all(0 <= x <= 1 and 0 <= y <= 1 for x, y in new)
    assert "live" in tg.to(OWNER)[-1].lower()
    say(ctl, OWNER, "zone:ok")                                    # stale button
    assert "expired" in tg.to(OWNER)[-1].lower()


def test_zone_flow_rejects_bad_pictures_and_keeps_old_zone(zenv):
    ctl, tg, store = zenv
    before = store.camera("car")["zone"]
    say(ctl, OWNER, "zone car")
    tg.files["none"] = drawn(outline=False)
    photo(ctl, OWNER, "none")
    assert "red" in tg.to(OWNER)[-1].lower() and store.camera("car")["zone"] == before
    tg.files["square"] = drawn(720, 720)
    photo(ctl, OWNER, "square")
    assert "shape" in tg.to(OWNER)[-1].lower() and store.camera("car")["zone"] == before
    say(ctl, OWNER, "hello")                                      # still waiting for the picture
    assert "picture" in tg.to(OWNER)[-1].lower()
    say(ctl, OWNER, "cancel")
    assert "cancel" in tg.to(OWNER)[-1].lower()
    tg.files["p"] = drawn()
    photo(ctl, OWNER, "p")                                        # no flow any more: just a stray picture
    assert store.camera("car")["zone"] == before


def test_zone_without_name_lists_cameras_and_unknown_name_errors(zenv):
    ctl, tg, store = zenv
    say(ctl, OWNER, "zone")
    assert any("zone car" in b[1] for row in tg.sent[-1][2] for b in row)
    say(ctl, OWNER, "zone nocam")
    assert "camera" in tg.to(OWNER)[-1].lower()


# --- scan and add a camera -------------------------------------------------------
def scan_env(tmp_path, found):
    store = Store(str(tmp_path / "s.db"))
    store.upsert_camera({"name": "car", "channel": 1, "zone": [[0, 0], [1, 0], [1, 1]]})
    store.upsert_camera({"name": "gate", "channel": 3, "zone": [[0, 0], [1, 0], [1, 1]]})
    tg = FakeTG()
    return Controller(tg, store, OWNER, Clock(), services=FakeServices(found=found)), tg, store


FOUND = [{"host": "10.0.0.5", "channel": 1, "label": "NVR channel 1"},
         {"host": "10.0.0.5", "channel": 3, "label": "NVR channel 3"},
         {"host": "10.0.0.5", "channel": 4, "label": "NVR channel 4"}]


def test_scan_finds_only_new_cameras_and_offers_add(tmp_path):
    ctl, tg, store = scan_env(tmp_path, FOUND)
    say(ctl, OWNER, "scan")
    assert len(tg.photos) == 1 and "channel 4" in tg.photos[0][1].lower()
    assert any(b[1] == "add:10.0.0.5:4" for row in tg.photos[0][2] for b in row)


def test_scan_with_nothing_new(tmp_path):
    ctl, tg, _ = scan_env(tmp_path, FOUND[:2])
    say(ctl, OWNER, "scan")
    assert tg.photos == [] and "no new" in tg.to(OWNER)[-1].lower()


def test_member_cannot_scan(tmp_path):
    ctl, tg, store = scan_env(tmp_path, FOUND)
    store.add_member(MEMBER)
    say(ctl, MEMBER, "scan")
    assert "owner" in tg.to(MEMBER)[-1].lower() and tg.photos == []


def test_add_camera_full_flow(tmp_path):
    ctl, tg, store = scan_env(tmp_path, FOUND)
    say(ctl, OWNER, "scan")
    say(ctl, OWNER, "add:10.0.0.5:4")
    assert "called" in tg.to(OWNER)[-1].lower()
    say(ctl, OWNER, "car")                                          # duplicate name
    assert store.camera("porch") is None and "already" in tg.to(OWNER)[-1].lower()
    say(ctl, OWNER, "my camera")                                    # invalid name
    assert "letters" in tg.to(OWNER)[-1].lower()
    say(ctl, OWNER, "Porch")                                        # capitals are fine, we lowercase
    assert "red" in tg.photos[-1][1].lower()
    tg.files["d"] = drawn()
    photo(ctl, OWNER, "d")
    say(ctl, OWNER, "zone:ok")
    assert store.camera("porch") is None                            # not saved until the stay time is chosen
    assert any(b[1] == "dwellset:5" for row in tg.sent[-1][2] for b in row)
    say(ctl, OWNER, "dwellset:5")
    cam = store.camera("porch")
    assert cam["channel"] == 4 and cam["host"] is None and cam["dwell_s"] == 5 and len(cam["zone"]) >= 3
    assert cam["enabled"] is True and "watching" in tg.to(OWNER)[-1].lower()
    assert ctl.flows == {}


def test_add_camera_on_another_host_keeps_its_host_and_can_be_cancelled(tmp_path):
    ctl, tg, store = scan_env(tmp_path, FOUND + [{"host": "10.0.0.9", "channel": 1, "label": "10.0.0.9"}])
    say(ctl, OWNER, "scan")
    say(ctl, OWNER, "add:10.0.0.9:1")
    say(ctl, OWNER, "cancel")
    assert ctl.flows == {} and len(store.cameras()) == 2
    say(ctl, OWNER, "add:10.0.0.9:1")
    say(ctl, OWNER, "shed")
    tg.files["d"] = drawn()
    photo(ctl, OWNER, "d")
    say(ctl, OWNER, "zone:ok")
    say(ctl, OWNER, "dwellset:0")
    assert store.camera("shed")["host"] == "10.0.0.9" and store.camera("shed")["dwell_s"] == 0


def test_stale_add_button_expires(tmp_path):
    ctl, tg, store = scan_env(tmp_path, FOUND)
    say(ctl, OWNER, "add:10.0.0.5:4")                               # no scan was done
    assert "expired" in tg.to(OWNER)[-1].lower() and ctl.flows == {}


def test_zone_when_camera_unreachable(tmp_path):
    store = Store(str(tmp_path / "s.db"))
    store.upsert_camera({"name": "car", "channel": 1, "zone": []})
    tg = FakeTG()
    ctl = Controller(tg, store, OWNER, Clock(), services=FakeServices(ok=False))
    say(ctl, OWNER, "zone car")
    assert "picture" in tg.to(OWNER)[-1].lower() and tg.photos == [] and ctl.flows == {}


def test_status_and_cameras_flag_a_moved_camera(env):
    ctl, tg, store, _ = env
    states = {"car": "shifted", "gate": "same"}
    ctl.view_state = lambda n: states[n]
    ctl.handle({"chat_id": OWNER, "text": "/status"})
    assert "car camera has been moved" in tg.to(OWNER)[-1] and "gate camera" not in tg.to(OWNER)[-1]
    states["car"] = "blind"
    ctl.handle({"chat_id": MEMBER, "text": "/cameras"})
    assert "black or blank" in tg.to(MEMBER)[-1]
    states["car"] = "same"
    ctl.handle({"chat_id": OWNER, "text": "/status"})
    assert "⚠️" not in tg.to(OWNER)[-1]


def test_tamper_mode_shown_and_set_by_staff_only(env):
    ctl, tg, store, _ = env
    ctl.handle({"chat_id": OWNER, "text": "/tamper"})
    assert "TEST" in tg.to(OWNER)[-1]                 # starts in test mode
    ctl.handle({"chat_id": MEMBER, "text": "/tamper on"})
    assert store.get_setting("tamper", "test") == "test"
    ctl.handle({"chat_id": OWNER, "text": "/tamper on"})
    assert store.get_setting("tamper") == "on" and "ON" in tg.to(OWNER)[-1]
    ctl.handle({"chat_id": OWNER, "text": "/tamper loud"})
    assert store.get_setting("tamper") == "on" and "Use /tamper" in tg.to(OWNER)[-1]
