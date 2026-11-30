import logging
import os
import threading
import time

from .logic import Rotator

os.environ.setdefault("OPENCV_FFMPEG_CAPTURE_OPTIONS", "rtsp_transport;tcp")
log = logging.getLogger("gatewatch")


class Stream:
    """Background thread keeps the newest frame; read() returns it once, or None.

    `urls` is tried in order (lighter streams first, main stream last); if the current one
    keeps failing, the next is used. Failed opens give up after ~8 seconds. close() stops it."""

    def __init__(self, urls, name="camera"):
        self.name = name
        self._rot = Rotator([urls] if isinstance(urls, str) else urls)
        self._frame = None
        self._lock = threading.Lock()
        self._stop = False
        threading.Thread(target=self._loop, daemon=True).start()

    def close(self):
        self._stop = True

    def _loop(self):
        import cv2
        backoff = 1
        last_url = None
        while not self._stop:
            url = self._rot.current
            if url != last_url:
                if last_url is not None:
                    log.warning("%s: switching to another stream", self.name)
                last_url = url
            cap = cv2.VideoCapture(url, cv2.CAP_FFMPEG, [
                cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 8000, cv2.CAP_PROP_READ_TIMEOUT_MSEC, 8000])
            got = False
            while cap.isOpened() and not self._stop:
                ok, frame = cap.read()
                if not ok:
                    break
                got = True
                backoff = 1
                with self._lock:
                    self._frame = frame
            cap.release()
            self._rot.report(got)
            time.sleep(backoff)
            backoff = min(backoff * 2, 15)

    def read(self):
        with self._lock:
            f, self._frame = self._frame, None
        return f
