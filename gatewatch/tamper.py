"""Notice when a camera is moved, turned away or covered, and keep its zone lined up.

"Home" is what the camera saw when its zone was drawn. Every few seconds the current picture is
matched against home (ORB features + a homography):

  same     the view hasn't moved                          -> the zone you drew is used as is
  shifted  same scene, but the camera points elsewhere    -> the zone is moved along with the view
  lost     the usual view can't be found any more         -> watch the whole picture instead
  blind    the picture is black or blank (covered)        -> watch the whole picture instead

A change only counts once it has lasted several checks in a row, so a truck or a person in front of
the lens doesn't trigger it. The zone is always worked out from home, so putting the camera back
where it was restores the zone you drew, with no redrawing.

Light: a night picture doesn't match a noon one, even from the same spot. But light changes slowly
and a camera move is sudden. When none of the stored home pictures fits the current light, the
picture from the previous check (seconds old) is used instead, chained back to home. If that shows
nothing moved, the current picture is kept as one more home picture (dawn, noon, dusk, night...),
so after a day or two every light has a home picture and checks are anchored straight to home.
Each home picture remembers how it sits relative to the original, so a camera turned a little at a
time still adds up to "moved". The latest picture is also kept on disk so a restart carries on.
"""
import json
import logging
import os

import cv2
import numpy as np

log = logging.getLogger("gatewatch")

WORK_W = 640            # pictures are compared at this width
OSD_BAND = 0.11         # ignore the top and bottom strips: the NVR prints the date/time/name there,
                        # and that text stays put when the camera moves
MIN_INLIERS = 40        # fewer matching points than this = not found (bogus matches score ~25)
STRONG = 80             # a match this good is trusted to say the camera moved; a weaker one may only
                        # confirm that it hasn't (real same-place matches score 100-2000)
SAME_SHIFT = 0.03       # view moved less than this (fraction of the picture) = same
MOVED_SHIFT = 0.05      # view moved at least this = shifted (in between keeps the current state)
ADJUST_SHIFT = 0.03     # while shifted, re-line the zone if the view moves this much more
SNAP_SHIFT = 0.01       # a learned picture this close to home is stored as exactly home
MAX_REFS = 16           # home pictures kept per camera (the original is never dropped)
LEARN_GAP_S = 600       # look for a new light to remember at most this often
RECENT_MAX_AGE_S = 1800  # the previous check's picture is only trusted if it's this fresh
RECENT_SAVE_S = 120     # also keep it on disk this often, so a restart picks up where it left off
GRID = [(x, y) for x in (0.2, 0.5, 0.8) for y in (0.25, 0.5, 0.75)]   # where movement is measured
IDENTITY = np.eye(3)


# ---- pictures ---------------------------------------------------------------
def prep(frame):
    """Grey, fixed width, contrast evened out."""
    g = frame if frame.ndim == 2 else cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    h, w = g.shape
    g = cv2.resize(g, (WORK_W, max(1, round(h * WORK_W / w))), interpolation=cv2.INTER_AREA)
    return cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(g)


def is_blind(gray):
    """True if the picture is (nearly) black or featureless: lens covered, sprayed, or no picture."""
    return float(gray.mean()) < 14 or float(gray.std()) < 7


def features(gray):
    h, w = gray.shape
    mask = np.zeros_like(gray)
    mask[int(h * OSD_BAND):int(h * (1 - OSD_BAND)), :] = 255
    kp, desc = cv2.ORB_create(nfeatures=2000, fastThreshold=12).detectAndCompute(gray, mask)
    return {"pts": np.float32([k.pt for k in kp]), "desc": desc, "size": (w, h)}


def _scale(w, h):
    return np.array([[w, 0, 0], [0, h, 0], [0, 0, 1]], dtype=np.float64)


def match(fa, fb):
    """Find picture a inside picture b. Returns (H, inliers) with H mapping a's 0..1 coordinates to
    b's, or None if a can't be found in b."""
    if fa["desc"] is None or fb["desc"] is None or len(fa["pts"]) < MIN_INLIERS or len(fb["pts"]) < MIN_INLIERS:
        return None
    pairs = cv2.BFMatcher(cv2.NORM_HAMMING).knnMatch(fa["desc"], fb["desc"], k=2)
    good = [p[0] for p in pairs if len(p) == 2 and p[0].distance < 0.75 * p[1].distance]
    if len(good) < MIN_INLIERS:
        return None
    src = fa["pts"][[m.queryIdx for m in good]].reshape(-1, 1, 2)
    dst = fb["pts"][[m.trainIdx for m in good]].reshape(-1, 1, 2)
    H, mask = cv2.findHomography(src, dst, cv2.RANSAC, 4.0)
    if H is None or mask is None or int(mask.sum()) < MIN_INLIERS:
        return None
    Hn = np.linalg.inv(_scale(*fb["size"])) @ H @ _scale(*fa["size"])
    Hn /= Hn[2, 2]
    # a real camera move keeps the picture roughly the same size and the right way up
    area = abs(cv2.contourArea(np.float32(warp_points(Hn, [(0, 0), (1, 0), (1, 1), (0, 1)]))))
    if not 0.4 < area < 2.5 or np.linalg.det(Hn[:2, :2]) <= 0:
        return None
    return Hn, int(mask.sum())


def compare(home_gray, cur_gray):
    """Convenience: match two grey pictures."""
    return match(features(home_gray), features(cur_gray))


# ---- geometry -----------------------------------------------------------------
def warp_points(H, pts):
    """Apply a homography to [(x, y), ...] (normalised 0..1 coordinates)."""
    arr = np.array(pts, dtype=np.float64).reshape(-1, 1, 2)
    return [tuple(p) for p in cv2.perspectiveTransform(arr, H).reshape(-1, 2)]


def shift_of(H):
    """How far (fraction of the picture) points moved under H, on average."""
    moved = warp_points(H, GRID)
    return float(np.mean([np.hypot(a[0] - b[0], a[1] - b[1]) for a, b in zip(GRID, moved)]))


def zone_area(zone):
    return abs(cv2.contourArea(np.float32(zone))) if len(zone) >= 3 else 0.0


def move_zone(zone, H):
    """The zone as it now sits in the picture, clipped to the frame. None if (almost) all of it
    has moved out of view."""
    moved = [(min(1.0, max(0.0, x)), min(1.0, max(0.0, y))) for x, y in warp_points(H, zone)]
    if zone_area(moved) < 0.3 * zone_area(zone):
        return None
    return [(round(x, 4), round(y, 4)) for x, y in moved]


def _norm(H):
    return H / H[2, 2]


# ---- per-camera state ---------------------------------------------------------
class ViewGuard:
    """`check()` is called with every frame; it returns events to tell people about.
    `zone()` gives the zone to use right now."""

    def __init__(self, name, ref_dir, every_s=10, confirm=4,
                 prep=prep, features=features, match=match, blind=is_blind, persist=True):
        self.name, self.dir, self.every, self.confirm = name, ref_dir, every_s, confirm
        self._prep, self._features, self._match, self._blind = prep, features, match, blind
        self.persist = persist
        self.state, self.H = "same", None          # H: home -> now, while shifted
        self.refs = []                             # [{"gray", "feats", "H": home -> that picture, "file"}]
        self.recent = None                         # last located picture: {"feats", "H", "at"}
        self.zone_key = None
        self.pending, self.pending_n = None, 0
        self.adjust_n = 0
        self.last_check, self.last_learn, self.last_recent_save = -1e18, -1e18, -1e18
        self._loaded = False

    # ---- storage ---------------------------------------------------------
    def _meta_path(self):
        return os.path.join(self.dir, f"{self.name}.json")

    def _write_meta(self, home_zone):
        if not self.persist:
            return
        meta = {"zone": [list(p) for p in home_zone],
                "refs": [{"file": r["file"], "H": r["H"].tolist()} for r in self.refs]}
        if self.recent is not None and self.recent.get("saved"):
            meta["recent"] = {"file": f"{self.name}-recent.png", "H": self.recent["H"].tolist(),
                              "at": self.recent["at"]}
        json.dump(meta, open(self._meta_path(), "w"))

    def _save_recent(self, gray, now, home_zone):
        if not self.persist or now - self.last_recent_save < RECENT_SAVE_S:
            return
        self.last_recent_save = now
        os.makedirs(self.dir, exist_ok=True)
        cv2.imwrite(os.path.join(self.dir, f"{self.name}-recent.png"), gray)
        self.recent["saved"] = True
        self._write_meta(home_zone)

    def _load(self, home_zone):
        self._loaded = True
        if not self.persist:
            return
        try:
            meta = json.load(open(self._meta_path()))
        except (OSError, ValueError):
            return
        if [list(p) for p in meta.get("zone", [])] != [list(p) for p in home_zone]:
            return                     # zone was redrawn while we were stopped: the pictures are stale
        for r in meta.get("refs", []):
            gray = cv2.imread(os.path.join(self.dir, r["file"]), cv2.IMREAD_GRAYSCALE)
            if gray is not None:
                self.refs.append({"gray": gray, "feats": self._features(gray),
                                  "H": np.array(r["H"], dtype=np.float64), "file": r["file"]})
        if self.refs:
            self.zone_key = self._key(home_zone)
        rec = meta.get("recent")
        gray = cv2.imread(os.path.join(self.dir, rec["file"]), cv2.IMREAD_GRAYSCALE) if rec else None
        if gray is not None:
            self.recent = {"feats": self._features(gray), "H": np.array(rec["H"], dtype=np.float64),
                           "at": rec["at"], "saved": True}

    def _add_ref(self, gray, feats, H, home_zone):
        if len(self.refs) >= MAX_REFS:             # drop the oldest learned one; never the original
            self._delete(self.refs.pop(1))
        n = 0
        used = {r["file"] for r in self.refs}
        while f"{self.name}-{n}.png" in used:
            n += 1
        ref = {"gray": gray, "feats": feats, "H": H, "file": f"{self.name}-{n}.png"}
        if self.persist:
            os.makedirs(self.dir, exist_ok=True)
            cv2.imwrite(os.path.join(self.dir, ref["file"]), gray)
        self.refs.append(ref)
        self._write_meta(home_zone)

    def _delete(self, ref):
        if self.persist:
            try:
                os.remove(os.path.join(self.dir, ref["file"]))
            except OSError:
                pass

    def _reset(self, gray, feats, now, home_zone):
        """New zone drawn (or first run): what the camera sees now becomes home."""
        for r in self.refs:
            self._delete(r)
        self.refs = []
        self._add_ref(gray, feats, IDENTITY.copy(), home_zone)
        self.zone_key = self._key(home_zone)
        self.state, self.H, self.pending, self.pending_n = "same", None, None, 0
        self.recent = {"feats": feats, "H": IDENTITY.copy(), "at": now}

    @staticmethod
    def _key(zone):
        return tuple(tuple(p) for p in zone)

    # ---- the zone to use right now ---------------------------------------
    def zone(self, home_zone):
        """Zone for the current view: the drawn one, the moved one, or None = watch the whole picture."""
        if self.state == "same" or self.zone_key != self._key(home_zone):
            return home_zone
        if self.state == "shifted" and self.H is not None:
            return move_zone(home_zone, self.H)
        return None

    # ---- checking ----------------------------------------------------------
    def check(self, frame, now, home_zone):
        if now - self.last_check < self.every or len(home_zone) < 3:
            return []
        self.last_check = now
        if not self._loaded:
            self._load(home_zone)
        gray = self._prep(frame)
        if self.zone_key != self._key(home_zone) or not self.refs:
            self._reset(gray, self._features(gray), now, home_zone)
            log.info("%s: saved this view as home", self.name)
            return []

        status, H = self._status(gray, now, home_zone)
        if status == self.state:
            self.pending, self.pending_n = None, 0
            return self._maybe_adjust(H, home_zone) if status == "shifted" and H is not None else []

        if status == self.pending:
            self.pending_n += 1
        else:
            self.pending, self.pending_n = status, 1
        if self.pending_n < self.confirm:
            return []
        before, self.state, self.pending, self.pending_n = self.state, status, None, 0
        self.H, self.adjust_n = (H if status == "shifted" else None), 0
        if status == "same":
            return [{"kind": "restored", "zone": home_zone, "before": before}]
        if status == "shifted":
            z = self.zone(home_zone)        # None: turned so far the zone is out of view
            return [{"kind": "moved" if z else "lost", "zone": z, "before": before}]
        return [{"kind": status, "zone": None, "before": before}]

    def _try(self, ref, feats):
        """(H home -> now, inliers) through one stored picture, or None. A weak match that claims a
        big move is ignored: that's what bogus matches look like."""
        found = self._match(ref["feats"], feats)
        if found is None:
            return None
        H = _norm(found[0] @ ref["H"])
        if found[1] < STRONG and shift_of(_norm(found[0])) >= SAME_SHIFT:
            return None
        return H, found[1]

    def _locate(self, feats, now):
        """Where is home in this picture? Returns (H home -> now or None, matched only via the recent picture).

        1. a stored home picture that matches strongly (anchored: no error builds up);
        2. else the previous check's picture (seconds old, same light) chained to home: a light we
           haven't stored yet, or a camera that was just turned;
        3. else the best weak home match, which can only ever say "same" (see _try)."""
        weak = None
        for i, ref in enumerate(self.refs):
            r = self._try(ref, feats)
            if r is None:
                continue
            if r[1] >= STRONG:
                if i > 1:                   # most recently matched light next after the original
                    self.refs.insert(1, self.refs.pop(i))
                return r[0], False
            if weak is None or r[1] > weak[1]:
                weak = r
        rec = self.recent
        if rec is not None and now - rec["at"] <= RECENT_MAX_AGE_S:
            r = self._try(rec, feats)
            if r is not None and r[1] >= STRONG:
                return r[0], True
        return (weak[0], False) if weak else (None, False)

    def _status(self, gray, now, home_zone):
        if self._blind(gray):
            return "blind", None
        feats = self._features(gray)
        H, via_recent = self._locate(feats, now)
        if H is None:
            return "lost", None
        self.recent = {"feats": feats, "H": H, "at": now}
        self._save_recent(gray, now, home_zone)
        s = shift_of(H)
        if via_recent and s < SAME_SHIFT and self.state == "same" and now - self.last_learn >= LEARN_GAP_S:
            # no stored picture fits this light, but we followed it here without a jump: remember it.
            # A barely-there offset is measurement noise; storing it as zero stops error building up.
            self.last_learn = now
            self._add_ref(gray, feats, IDENTITY.copy() if s < SNAP_SHIFT else H, home_zone)
            log.info("%s: learned a new home picture (%d kept)", self.name, len(self.refs))
        if s < SAME_SHIFT:
            return "same", H
        if s >= MOVED_SHIFT:
            return "shifted", H
        return ("shifted" if self.state == "shifted" else "same"), H

    def _maybe_adjust(self, H, home_zone):
        """Still moved, but to a different spot than before (someone is re-aiming it)."""
        if shift_of(_norm(H @ np.linalg.inv(self.H))) < ADJUST_SHIFT:
            self.adjust_n = 0
            return []
        self.adjust_n += 1
        if self.adjust_n < self.confirm:
            return []
        self.H, self.adjust_n = H, 0
        z = self.zone(home_zone)
        return [{"kind": "adjusted" if z else "lost", "zone": z, "before": "shifted"}]


MESSAGES = {
    "moved": ("⚠️ The {cam} camera has been moved. I've shifted the zone to match the new view "
              "(yellow). Put the camera back and I'll restore your zone by myself. "
              "If the yellow area is wrong, send /zone {cam}."),
    "adjusted": "↔️ The {cam} camera moved again. Zone lined up with the new view (yellow).",
    "lost": ("⚠️ The {cam} camera has been moved or turned away. I can't find its usual view. "
             "Until it's back I'll alert on anyone anywhere in the picture."),
    "blind": ("⚠️ The {cam} camera's picture has gone black or blank. It may be covered. "
              "I'll alert on anyone in the picture until it clears."),
    "restored": "✅ The {cam} camera is back to its usual view. Your zone is restored.",
}
