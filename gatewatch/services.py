"""The bot's hands: grabbing pictures from cameras and scanning for new ones."""
import logging

from .logic import rtsp_url
from .scan import scan_streams
from .zonemap import draw_zone

log = logging.getLogger("gatewatch")
MAX_WIDTH = 1280


def stream_urls(cam, cfg, order=(1, 2, 0)):
    """URLs to try for a camera. Default: lighter streams first (low CPU), full-resolution last."""
    if cam.get("url"):
        return [cam["url"]]
    host = cam.get("host") or cfg.nvr_host
    return [rtsp_url(host, cfg.nvr_user, cfg.nvr_pass, cam["channel"], subtype=s) for s in order]


def grab_frame(urls, timeout_ms=8000):
    import cv2
    for url in urls:
        cap = cv2.VideoCapture(url, cv2.CAP_FFMPEG, [
            cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, timeout_ms, cv2.CAP_PROP_READ_TIMEOUT_MSEC, timeout_ms])
        frame = None
        try:
            if cap.isOpened():
                for _ in range(3):          # skip the first frame, which is often a stale keyframe
                    ok, f = cap.read()
                    if ok:
                        frame = f
        finally:
            cap.release()
        if frame is not None:
            return frame
    return None


class Services:
    def __init__(self, cfg, store):
        self.cfg, self.store = cfg, store
        self.nvr_host = cfg.nvr_host
        self._size = {}

    def _grab(self, cam):
        # a still for drawing on: prefer the sharp main stream, fall back to the lighter ones
        frame = grab_frame(stream_urls(cam, self.cfg, order=(0, 1, 2)))
        if frame is not None:
            self._size[cam["name"]] = (frame.shape[1], frame.shape[0])
        return frame

    @staticmethod
    def _jpeg(frame):
        import cv2
        h, w = frame.shape[:2]
        if w > MAX_WIDTH:
            frame = cv2.resize(frame, (MAX_WIDTH, int(h * MAX_WIDTH / w)))
        ok, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 88])
        return buf.tobytes() if ok else None

    def frame_jpeg(self, cam):
        frame = self._grab(cam)
        return None if frame is None else self._jpeg(frame)

    def overlay_jpeg(self, cam, zone):
        frame = self._grab(cam)
        return None if frame is None else self._jpeg(draw_zone(frame, zone))

    def frame_aspect(self, cam):
        return self._size.get(cam["name"])

    def scan(self):
        return scan_streams(self.cfg.nvr_host, self.cfg.nvr_user, self.cfg.nvr_pass)
