import cv2
import numpy as np
import pytest

from gatewatch.tamper import MAX_REFS, ViewGuard, compare, is_blind, move_zone, prep, shift_of

W, H = 1280, 720
ZONE = [(0.3, 0.5), (0.7, 0.5), (0.7, 0.9), (0.3, 0.9)]


def scene(seed=1, w=W * 2, h=H * 2):
    """A big textured 'world' the camera looks at part of."""
    rng = np.random.default_rng(seed)
    img = np.full((h, w, 3), 90, np.uint8)
    for _ in range(400):
        x, y = int(rng.integers(0, w)), int(rng.integers(0, h))
        c = tuple(int(v) for v in rng.integers(0, 255, 3))
        if rng.random() < 0.5:
            cv2.rectangle(img, (x, y), (x + int(rng.integers(10, 120)), y + int(rng.integers(10, 120))), c, -1)
        else:
            cv2.circle(img, (x, y), int(rng.integers(5, 60)), c, -1)
    return img


def view(world, dx=0, dy=0, angle=0.0, osd=True):
    """What a camera pointing at (center + dx, dy) sees. The NVR's date/time is printed on top."""
    hw, hh = world.shape[1] / 2, world.shape[0] / 2
    M = cv2.getRotationMatrix2D((hw + dx, hh + dy), angle, 1.0)
    M[0, 2] -= hw + dx - W / 2
    M[1, 2] -= hh + dy - H / 2
    out = cv2.warpAffine(world, M, (W, H))
    if osd:
        cv2.putText(out, "2026-12-02 02:47:13", (20, 50), cv2.FONT_HERSHEY_SIMPLEX, 1.4, (255, 255, 255), 3)
        cv2.putText(out, "CAM 01", (W - 200, H - 30), cv2.FONT_HERSHEY_SIMPLEX, 1.2, (255, 255, 255), 3)
    return out


WORLD = scene()


def test_same_view_is_found_with_no_shift():
    found = compare(prep(view(WORLD)), prep(view(WORLD)))
    assert found is not None
    assert shift_of(found[0]) < 0.005


def test_moved_camera_is_measured_and_zone_follows():
    home, moved = view(WORLD), view(WORLD, dx=160, dy=60)        # camera turned right and down
    Hn, _ = compare(prep(home), prep(moved))
    assert shift_of(Hn) == pytest.approx(np.hypot(160 / W, 60 / H), abs=0.01)
    z = move_zone(ZONE, Hn)
    assert z[0][0] == pytest.approx(0.3 - 160 / W, abs=0.01)    # scene slides left when the camera turns right
    assert z[0][1] == pytest.approx(0.5 - 60 / H, abs=0.015)


def test_date_overlay_does_not_hide_a_move():
    # the timestamp is identical in both pictures; if it were matched it would say "nothing moved"
    Hn, _ = compare(prep(view(WORLD)), prep(view(WORLD, dx=120)))
    assert shift_of(Hn) > 0.05


def test_different_scene_is_not_found():
    assert compare(prep(view(WORLD)), prep(view(scene(seed=7)))) is None


def test_covered_lens_is_blind():
    assert is_blind(prep(np.zeros((H, W, 3), np.uint8)))
    assert is_blind(prep(np.full((H, W, 3), 128, np.uint8)))
    assert not is_blind(prep(view(WORLD)))


def test_zone_moved_out_of_view_is_none():
    shift = np.array([[1, 0, 0.9], [0, 1, 0], [0, 0, 1]], dtype=np.float64)
    assert move_zone(ZONE, shift) is None


# ---- the guard with real pictures ---------------------------------------------

def run(guard, frames, start=0, zone=ZONE):
    events, t = [], start
    for f in frames:
        events += guard.check(f, t, zone)
        t += 10
    return events, t


def test_guard_learns_home_then_stays_quiet(tmp_path):
    g = ViewGuard("car", str(tmp_path))
    events, _ = run(g, [view(WORLD)] * 6)
    assert events == []
    assert g.zone(ZONE) == ZONE
    assert (tmp_path / "car-0.png").exists()


def test_guard_alerts_once_when_moved_and_restores_when_put_back(tmp_path):
    g = ViewGuard("car", str(tmp_path), confirm=3)
    _, t = run(g, [view(WORLD)])
    ev, t = run(g, [view(WORLD, dx=200)] * 2, t)
    assert ev == []                                    # not yet: could be someone in front of the lens
    ev, t = run(g, [view(WORLD, dx=200)] * 3, t)
    assert [e["kind"] for e in ev] == ["moved"]
    assert g.zone(ZONE)[0][0] == pytest.approx(0.3 - 200 / W, abs=0.01)
    ev, t = run(g, [view(WORLD, dx=8)] * 3, t)         # put back (nearly) where it was
    assert [e["kind"] for e in ev] == ["restored"]
    assert g.zone(ZONE) == ZONE


def test_guard_watches_whole_picture_when_view_lost(tmp_path):
    g = ViewGuard("gate", str(tmp_path), confirm=3)
    _, t = run(g, [view(WORLD)])
    ev, t = run(g, [view(scene(seed=3))] * 3, t)
    assert [e["kind"] for e in ev] == ["lost"]
    assert g.zone(ZONE) is None
    ev, t = run(g, [np.zeros((H, W, 3), np.uint8)] * 3, t)
    assert [e["kind"] for e in ev] == ["blind"]
    ev, _ = run(g, [view(WORLD)] * 3, t)
    assert [e["kind"] for e in ev] == ["restored"]


def test_brief_blockage_is_ignored(tmp_path):
    g = ViewGuard("car", str(tmp_path), confirm=3)
    frames = [view(WORLD), np.zeros((H, W, 3), np.uint8), np.zeros((H, W, 3), np.uint8), view(WORLD)]
    ev, _ = run(g, frames + [view(WORLD)] * 3)
    assert ev == []


def test_checks_are_spaced_out(tmp_path):
    g = ViewGuard("car", str(tmp_path), every_s=10)
    g.check(view(WORLD), 0, ZONE)
    calls = []
    g._status = lambda *a: calls.append(1) or ("same", None)
    for t in range(1, 10):
        g.check(view(WORLD), t, ZONE)
    assert calls == []


def test_redrawn_zone_makes_current_view_home(tmp_path):
    g = ViewGuard("car", str(tmp_path), confirm=3)
    _, t = run(g, [view(WORLD)])
    run(g, [view(WORLD, dx=200)] * 3, t)
    assert g.state == "shifted"
    new_zone = [(0.1, 0.1), (0.5, 0.1), (0.5, 0.5)]
    assert g.check(view(WORLD, dx=200), t + 100, new_zone) == []
    assert g.state == "same" and g.zone(new_zone) == new_zone


def test_home_survives_restart_but_not_a_zone_change(tmp_path):
    g = ViewGuard("car", str(tmp_path))
    run(g, [view(WORLD)])
    g2 = ViewGuard("car", str(tmp_path), confirm=3)
    ev, _ = run(g2, [view(WORLD, dx=200)] * 3)         # moved while we were restarting
    assert [e["kind"] for e in ev] == ["moved"]
    g3 = ViewGuard("car", str(tmp_path))
    g3.check(view(WORLD, dx=200), 0, [(0.1, 0.1), (0.5, 0.1), (0.5, 0.5)])
    assert g3.state == "same"                          # different zone on disk -> start over from now


# ---- the guard's logic, with a fake matcher -------------------------------------
# A "picture" is (scene, light, dx). Pictures of different scenes, or with light more than one step
# apart (noon vs night), don't match. Otherwise the match says the camera moved by the dx difference.

def fake_match(a, b):
    if a[0] != b[0] or abs(a[1] - b[1]) > 1:
        return None
    strength = 500 if a[1] == b[1] else 100           # same light matches best
    return np.array([[1, 0, (b[2] - a[2]) / 100], [0, 1, 0], [0, 0, 1]], dtype=np.float64), strength


def fake_guard(confirm=3):
    return ViewGuard("cam", "unused", confirm=confirm, prep=lambda f: f, features=lambda g: g,
                     match=fake_match, blind=lambda g: g[0] == "black", persist=False)


def frames(light_from, light_to, dx=0, scene_name="yard", repeat=1):
    step = 1 if light_to >= light_from else -1
    return [(scene_name, light, dx) for light in range(light_from, light_to + step, step) for _ in range(repeat)]


def test_light_changing_through_the_day_is_not_an_alarm():
    g = fake_guard()
    ev, _ = run(g, frames(0, 10, repeat=70))          # slow dusk: light 0 -> 10 over ~2 hours
    assert ev == [] and g.state == "same"
    assert len(g.refs) > 1                             # it kept pictures of the new light


def test_after_learning_the_night_a_restart_at_night_is_fine():
    g = fake_guard()
    run(g, frames(0, 10, repeat=70))
    g.recent = None                                    # as after a restart: no previous picture
    ev, _ = run(g, [("yard", 10, 0)] * 5, start=10 ** 6)
    assert ev == [] and g.state == "same"


def test_sudden_turn_at_night_is_caught_even_with_learned_pictures():
    g = fake_guard()
    _, t = run(g, frames(0, 10, repeat=70))
    ev, _ = run(g, [("yard", 10, 20)] * 3, t)
    assert [e["kind"] for e in ev] == ["moved"]


def test_slow_pan_in_small_steps_still_adds_up_to_moved():
    g = fake_guard()
    # turned 1% every check, through changing light, so nothing ever matches the original directly
    pan = [("yard", i // 5, i) for i in range(30)]
    ev, _ = run(g, pan)
    assert "moved" in [e["kind"] for e in ev]


def test_turned_completely_away_is_lost():
    g = fake_guard()
    _, t = run(g, [("yard", 0, 0)] * 2)
    ev, _ = run(g, [("street", 0, 0)] * 3, t)
    assert [e["kind"] for e in ev] == ["lost"]


def test_weak_match_claiming_a_big_move_is_ignored():
    def match(a, b):          # night picture vs day picture: only a weak, bogus "match" far off
        if a == b:
            return np.eye(3), 900
        return np.array([[1, 0, 0.2], [0, 1, 0.1], [0, 0, 1]], dtype=np.float64), 30
    g = ViewGuard("cam", "unused", confirm=3, prep=lambda f: f, features=lambda g: g, match=match,
                  blind=lambda g: False, persist=False)
    run(g, ["night"])
    g.recent = None
    ev, _ = run(g, ["day"] * 3, start=10 ** 6)
    assert [e["kind"] for e in ev] == ["lost"]          # not "moved" with a made-up zone


def test_stored_pictures_are_capped_and_the_original_kept():
    g = fake_guard()
    run(g, frames(0, 60, repeat=70))
    assert len(g.refs) <= MAX_REFS
    assert g.refs[0]["gray"] == ("yard", 0, 0)


def test_restart_continues_from_the_last_saved_picture(tmp_path):
    def match(a, b):          # stands in for "night and day don't match": only near-identical pictures do
        return (np.eye(3), 900) if float(np.abs(a.astype(int) - b.astype(int)).mean()) <= 1 else None
    kw = dict(confirm=3, prep=lambda f: f, features=lambda g: g, match=match, blind=lambda g: False)
    day, dusk = np.full((4, 4), 200, np.uint8), np.full((4, 4), 199, np.uint8)
    night = np.full((4, 4), 198, np.uint8)
    g = ViewGuard("car", str(tmp_path), **kw)
    run(g, [day, dusk, night])                        # night matches dusk, dusk matched day
    g2 = ViewGuard("car", str(tmp_path), **kw)        # restarted a minute later, still night
    ev, _ = run(g2, [night] * 4, start=200)
    assert ev == [] and g2.state == "same"
    assert len(g2.refs) == 2                          # ...and it now remembers the night as home too
    g3 = ViewGuard("car", str(tmp_path), **kw)        # long gap, in a light it has never seen: can't vouch
    ev, _ = run(g3, [np.full((4, 4), 150, np.uint8)] * 4, start=10 ** 6)
    assert [e["kind"] for e in ev] == ["lost"]
