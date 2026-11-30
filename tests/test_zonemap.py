import cv2
import numpy as np
import pytest

from gatewatch.zonemap import ZoneMapError, zone_from_outline

W, H = 640, 360
TRUE = [(100, 200), (300, 120), (520, 160), (560, 320), (120, 340)]


def scene(draw=True, distractor=False, thickness=4):
    img = np.full((H, W, 3), 110, np.uint8)
    cv2.rectangle(img, (30, 30), (200, 90), (70, 90, 60), -1)
    if distractor:
        cv2.rectangle(img, (580, 20), (610, 60), (30, 30, 230), -1)   # red bucket
    if draw:
        cv2.polylines(img, [np.array(TRUE, np.int32)], True, (36, 28, 237), thickness)  # BGR red
    return img


def iou(a, b):
    ma = np.zeros((H, W), np.uint8)
    mb = np.zeros((H, W), np.uint8)
    cv2.fillPoly(ma, [np.array([(x * W, y * H) for x, y in a], np.int32)], 1)
    cv2.fillPoly(mb, [np.array([(x * W, y * H) for x, y in b], np.int32)], 1)
    return (ma & mb).sum() / (ma | mb).sum()


NORM_TRUE = [(x / W, y / H) for x, y in TRUE]


def test_closed_outline_recovered():
    z = zone_from_outline(scene())
    assert 3 <= len(z) <= 40 and iou(z, NORM_TRUE) > 0.9
    assert all(0 <= x <= 1 and 0 <= y <= 1 for x, y in z)


def test_ignores_red_object_elsewhere():
    z = zone_from_outline(scene(distractor=True))
    assert iou(z, NORM_TRUE) > 0.9


def test_open_stroke_is_closed_by_chord():
    img = scene(draw=False)
    cv2.polylines(img, [np.array(TRUE, np.int32)], False, (36, 28, 237), 4)  # not closed
    assert iou(zone_from_outline(img), NORM_TRUE) > 0.8


def test_no_outline_raises():
    with pytest.raises(ZoneMapError):
        zone_from_outline(scene(draw=False))


def test_tiny_scribble_raises():
    img = scene(draw=False)
    cv2.line(img, (10, 10), (30, 14), (36, 28, 237), 3)
    with pytest.raises(ZoneMapError):
        zone_from_outline(img)
