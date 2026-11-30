from gatewatch.store import Store


def test_events_roundtrip_and_filter(tmp_path):
    s = Store(str(tmp_path / "s.db"))
    s.add_event(100.0, "a.jpg", "car")
    s.add_event(200.0, "b.jpg", "gate")
    assert s.events_since(150.0) == [(200.0, "b.jpg", "gate")]


def test_last_report_date_persists(tmp_path):
    p = str(tmp_path / "s.db")
    Store(p).set_last_report_date("2026-11-23")
    assert Store(p).last_report_date() == "2026-11-23"


def test_settings_and_pause_persist(tmp_path):
    p = str(tmp_path / "s.db")
    s = Store(p)
    assert s.get_setting("x") is None and s.get_setting("x", "d") == "d"
    s.set_setting("schedule", "22:00-06:00")
    assert s.paused_until() is None
    s.set_paused_until(1234.5)
    s2 = Store(p)
    assert s2.get_setting("schedule") == "22:00-06:00" and s2.paused_until() == 1234.5
    s2.set_paused_until(None)
    assert Store(p).paused_until() is None
    s2.set_paused_until(-1)
    assert Store(p).paused_until() == -1


def test_members(tmp_path):
    s = Store(str(tmp_path / "s.db"))
    s.add_member("9")
    s.add_member(9)                     # same person, int form
    assert s.members() == ["9"] and s.is_member(9) and not s.is_member("5")
    s.remove_member("9")
    assert s.members() == []


def test_member_nicknames_admins_and_lookup(tmp_path):
    s = Store(str(tmp_path / "s.db"))
    s.add_member("5", "mom")
    s.add_member("6", "dad", admin=True)
    assert s.member("5")["nickname"] == "mom" and s.member("MOM")["chat_id"] == "5"   # by id or nickname
    assert s.member("nobody") is None
    assert s.is_admin("6") and not s.is_admin("5") and not s.is_admin("99")
    assert [(r["chat_id"], r["nickname"], r["admin"]) for r in s.member_rows()] == [("5", "mom", False), ("6", "dad", True)]
    assert s.members() == ["5", "6"]
    s.set_admin("5", True)
    s.set_nickname("5", "mum")
    assert s.is_admin("5") and s.member("mum")["chat_id"] == "5" and s.member("mom") is None
    assert s.nickname_taken("DAD") and s.nickname_taken("mum") and not s.nickname_taken("mum", except_id="5")
    assert not s.nickname_taken("kid")


def test_old_database_without_nickname_columns_still_works(tmp_path):
    import sqlite3
    p = str(tmp_path / "old.db")
    c = sqlite3.connect(p)
    c.execute("CREATE TABLE members (chat_id TEXT PRIMARY KEY)")
    c.execute("INSERT INTO members VALUES ('7')")
    c.commit()
    c.close()
    s = Store(p)
    assert s.members() == ["7"] and s.member("7")["nickname"] is None and not s.is_admin("7")
    s.set_nickname("7", "gran")
    assert s.member("gran")["chat_id"] == "7"


def test_camera_crud_keeps_zone_and_order(tmp_path):
    s = Store(str(tmp_path / "s.db"))
    zone = [[0.1, 0.2], [0.9, 0.2], [0.5, 0.9]]
    s.upsert_camera({"name": "car", "channel": 1, "dwell_s": 5, "zone": zone})
    s.upsert_camera({"name": "gate", "channel": 3, "zone": zone})
    s.upsert_camera({"name": "car", "channel": 1, "dwell_s": 8, "zone": zone})   # update keeps position
    cams = s.cameras()
    assert [c["name"] for c in cams] == ["car", "gate"]
    car = s.camera("car")
    assert car["dwell_s"] == 8 and car["zone"] == zone
    assert car["enabled"] is True and car["schedule"] is None and car["host"] is None   # defaults
    s.remove_camera("car")
    assert s.camera("car") is None and [c["name"] for c in s.cameras()] == ["gate"]


def test_config_version_bumps_on_camera_changes_only(tmp_path):
    s = Store(str(tmp_path / "s.db"))
    v0 = s.config_version()
    s.set_setting("a", "b")
    assert s.config_version() == v0
    s.upsert_camera({"name": "car", "channel": 1, "zone": []})
    v1 = s.config_version()
    assert v1 > v0
    s.remove_camera("car")
    assert s.config_version() > v1


def test_import_cameras_only_when_empty(tmp_path):
    s = Store(str(tmp_path / "s.db"))
    s.import_cameras_if_empty([{"name": "car", "channel": 1, "zone": []}])
    s.import_cameras_if_empty([{"name": "other", "channel": 2, "zone": []}])
    assert [c["name"] for c in s.cameras()] == ["car"]
