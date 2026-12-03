import logging
import os
import threading
import time

from .logic import StreamPicker, stream_label

os.environ.setdefault("OPENCV_FFMPEG_CAPTURE_OPTIONS", "rtsp_transport;tcp")
log = logging.getLogger("gatewatch")
FRAME_GAP_S = 0.2
RETRY_ALL_S = 30  # when no stream answers, wait this long before checking them all again


class Stream:
    """Background thread keeps the newest frame; read() returns it once, or None.

    `urls` is checked once, in order (lighter stream first, main stream last); the first one
    that gives pictures is kept and reconnected to after drops (see StreamPicker). Failed opens
    give up after ~8 seconds. close() stops it."""

    def __init__(self, urls, name="camera"):
        self.name = name
        self._rot = StreamPicker([urls] if isinstance(urls, str) else urls)
        self._frame = None
        self._lock = threading.Lock()
        self._stop = False
        self.beat = time.monotonic()    # last sign of life from the reader thread
        threading.Thread(target=self._loop, daemon=True).start()

    def close(self):
        self._stop = True

    def _loop(self):
        import cv2
        backoff = 1
        while not self._stop:
            self.beat = time.monotonic()
            url = self._rot.current
            cap = cv2.VideoCapture(url, cv2.CAP_FFMPEG, [
                cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 8000, cv2.CAP_PROP_READ_TIMEOUT_MSEC, 8000])
            got, taken = False, 0.0
            while cap.isOpened() and not self._stop:
                # every picture has to be decoded, but only a few a second are worth converting
                ok = cap.grab()
                self.beat = now = time.monotonic()
                if ok and got and now - taken < FRAME_GAP_S:
                    continue
                frame = None
                if ok:
                    ok, frame = cap.retrieve()
                if not ok:
                    break
                taken = now
                if not got:             # first picture on this connection
                    got = True
                    backoff = 1
                    if self._rot.report(True):
                        log.info("%s: using the %s stream", self.name, stream_label(url))
                with self._lock:
                    self._frame = frame
            cap.release()
            if got:
                time.sleep(1)           # it worked and then dropped: just reconnect
                continue
            was_chosen = self._rot.chosen
            self._rot.report(False)
            if was_chosen is not None and self._rot.chosen is None:
                log.warning("%s: the %s stream has stopped; checking which stream the NVR sends now",
                            self.name, stream_label(was_chosen))
            if self._rot.all_failed:
                log.warning("%s: no stream is answering; trying again in %d seconds",
                            self.name, RETRY_ALL_S)
                self._sleep(RETRY_ALL_S)
                backoff = 1
                continue
            if was_chosen is None:
                backoff = 1             # still choosing: try the next stream straight away
            time.sleep(backoff)
            backoff = min(backoff * 2, 15)

    def _sleep(self, seconds):
        end = time.time() + seconds
        while not self._stop and time.time() < end:
            self.beat = time.monotonic()
            time.sleep(1)

    def read(self):
        with self._lock:
            f, self._frame = self._frame, None
        return f
