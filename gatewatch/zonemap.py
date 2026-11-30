"""Turn a picture with a hand-drawn red outline into a zone polygon.

The owner draws a red line around the area on a screenshot of the camera and sends it.
`zone_from_outline` returns the polygon as fractions of the picture (0..1), which is what
cameras.json stores.
"""
from collections import deque

import cv2
import numpy as np

MIN_DIAG_FRAC = 0.25     # the outline must span at least this much of the picture diagonal
MIN_AREA_FRAC = 0.01     # and enclose at least this much of the picture
MAX_POINTS = 40
ENCLOSED_FRAC = 0.75     # share of a region's boundary that must be red line (not picture edge)


class ZoneMapError(ValueError):
    """The picture does not contain a usable red outline."""


def _red_mask(img):
    h, s, v = cv2.split(cv2.cvtColor(img, cv2.COLOR_BGR2HSV))
    return ((((h <= 8) | (h >= 172)) & (s >= 110) & (v >= 110))).astype(np.uint8) * 255


def _outline_wall(mask):
    """Boolean mask of the biggest red stroke (small gaps closed). Small red objects are ignored."""
    n, labels, stats, _ = cv2.connectedComponentsWithStats(
        cv2.dilate(mask, np.ones((5, 5), np.uint8)), connectivity=8)
    best, best_d = None, 0.0
    for i in range(1, n):
        d = float(stats[i, cv2.CC_STAT_WIDTH] ** 2 + stats[i, cv2.CC_STAT_HEIGHT] ** 2) ** 0.5
        if d > best_d:
            best, best_d = i, d
    h, w = mask.shape
    if best is None or best_d < MIN_DIAG_FRAC * (w * w + h * h) ** 0.5:
        raise ZoneMapError("I can't see a red outline. Draw a closed red line around the area and resend.")
    return labels == best


def _pick_region(wall):
    h, w = wall.shape
    n, labels, stats, _ = cv2.connectedComponentsWithStats((~wall).astype(np.uint8), connectivity=4)
    best = None
    for i in range(1, n):
        area = int(stats[i, cv2.CC_STAT_AREA])
        if area < MIN_AREA_FRAC * h * w:
            continue
        reg = labels == i
        ring = cv2.dilate(reg.astype(np.uint8), np.ones((3, 3), np.uint8)).astype(bool) & ~reg
        red_adj = int((ring & wall).sum())
        edge = int(reg[0].sum() + reg[-1].sum() + reg[:, 0].sum() + reg[:, -1].sum())
        frac = red_adj / (red_adj + edge) if red_adj + edge else 0.0
        cand = (frac, -area, i)
        if best is None or cand > best:
            best = cand
    if best and best[0] >= ENCLOSED_FRAC:
        return labels == best[2]
    return None


def _stroke_ends(wall):
    """The two ends of an open stroke: farthest pixels apart along the stroke (BFS twice)."""
    pts = set(zip(*np.nonzero(wall)))

    def farthest(start):
        seen, q, last = {start}, deque([start]), start
        while q:
            last = q.popleft()
            y, x = last
            for dy in (-1, 0, 1):
                for dx in (-1, 0, 1):
                    nb = (y + dy, x + dx)
                    if nb in pts and nb not in seen:
                        seen.add(nb)
                        q.append(nb)
        return last

    a = farthest(next(iter(pts)))
    return a, farthest(a)


def aspect_ok(w1, h1, w2, h2, tol=0.06):
    """True if two pictures have (nearly) the same shape, so fractions mean the same thing in both."""
    return abs((w1 / h1) / (w2 / h2) - 1) <= tol


def zone_from_jpeg(data):
    """Bytes of an image file -> (zone, (width, height))."""
    img = cv2.imdecode(np.frombuffer(data or b"", np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        raise ZoneMapError("I couldn't read that picture. Send it as a photo or an image file.")
    h, w = img.shape[:2]
    return zone_from_outline(img), (w, h)


def draw_zone(frame, zone):
    """A copy of `frame` with the zone shaded and outlined in yellow."""
    h, w = frame.shape[:2]
    poly = np.array([[x * w, y * h] for x, y in zone], np.int32)
    shade = frame.copy()
    cv2.fillPoly(shade, [poly], (0, 255, 255))
    out = cv2.addWeighted(shade, 0.25, frame, 0.75, 0)
    cv2.polylines(out, [poly], True, (0, 255, 255), max(2, w // 400))
    return out


def zone_from_outline(img):
    """img: BGR picture with a red outline. Returns [(x, y), ...] as fractions of width/height."""
    h, w = img.shape[:2]
    wall = _outline_wall(_red_mask(img))
    region = _pick_region(wall)
    if region is None:  # not closed: join the two ends of the stroke with a straight line
        (ay, ax), (by, bx) = _stroke_ends(wall)
        closed = wall.astype(np.uint8) * 255
        cv2.line(closed, (int(ax), int(ay)), (int(bx), int(by)), 255, 5)
        region = _pick_region(closed > 0)
    if region is None:
        raise ZoneMapError("The red outline isn't closed. Close the loop and resend.")
    cnts, _ = cv2.findContours(region.astype(np.uint8), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    cnt = max(cnts, key=cv2.contourArea)
    peri = cv2.arcLength(cnt, True)
    eps = 0.003 * peri
    poly = cv2.approxPolyDP(cnt, eps, True)
    while len(poly) > MAX_POINTS:
        eps *= 1.3
        poly = cv2.approxPolyDP(cnt, eps, True)
    if len(poly) < 3 or cv2.contourArea(poly) < MIN_AREA_FRAC * w * h:
        raise ZoneMapError("That outline is too small. Draw it bigger and resend.")
    return [(round(float(x) / w, 4), round(float(y) / h, 4)) for x, y in poly.reshape(-1, 2)]
