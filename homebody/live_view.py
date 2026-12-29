"""Live view ("kijk even mee"): a visible, bounded camera stream inside one GPT-Live conversation.

Only an adult Everyday conversation can start it, by asking or from the paired dashboard. Frames go
from this robot to the owner's host and on to the speech provider while it is on; nothing is stored
here. Stop, privacy, Kids Mode, a camera or permission change and a ten-minute limit all end it.
"""

from __future__ import annotations

import base64
import logging
import threading
import time
from typing import Any

import numpy as np

_LOGGER = logging.getLogger("homebody.runtime")
LIMIT_SECONDS = 600.0
FRAME_INTERVAL_SECONDS = 0.4
LOST_CAMERA_SECONDS = 6.0
MAX_WIDTH = 960
_WAKE_WINDOW_SECONDS = 15.0


def shrink_jpeg(jpeg: bytes) -> bytes:
    """The provider resizes frames anyway; keep the home network and host light."""
    import cv2

    image = cv2.imdecode(np.frombuffer(jpeg, dtype=np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        raise ValueError("Camera frame could not be decoded")
    height, width = image.shape[:2]
    if width > MAX_WIDTH:
        image = cv2.resize(image, (MAX_WIDTH, round(height * MAX_WIDTH / width)), interpolation=cv2.INTER_AREA)
    ok, encoded = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 78])
    if not ok:
        raise ValueError("Camera frame could not be encoded")
    return encoded.tobytes()


class LiveViewMixin:
    def _init_live_view_state(self) -> None:
        self._live_view_lock = threading.RLock()
        self._live_view_stop: threading.Event | None = None
        self._live_view_until = 0.0
        self._live_view_requested_until = 0.0
        self._live_session: Any = None
        self._live_session_closed: threading.Event | None = None

    def _attach_live_session(self, session: Any, closed: threading.Event | None) -> None:
        with self._live_view_lock:
            self._live_session, self._live_session_closed = session, closed

    def _live_view_blocked(self) -> str:
        from .everyday_runtime import natural_camera_requests

        config = self.config_loader()
        if not config.live_view_enabled or not natural_camera_requests(config):
            return "Live view is off in Reachy settings"
        if config.conversation_mode != "live" or config.live_model != "gpt-live-1.2":
            return "Live view needs the GPT-Live 1.2 voice engine"
        with self._kids_lock:
            if self._kids_active or self._kids_locked:
                return "Live view is unavailable during Kids Mode"
        if self._capability_profile != "conversation":
            return "Live view belongs to Everyday"
        if self._privacy_requested.is_set() or self._effective_power_mode() in {"meeting", "sleep"}:
            return "Live view is blocked by privacy mode"
        return ""

    def live_view_status(self) -> dict[str, object]:
        with self._live_view_lock:
            active = self._live_view_stop is not None and not self._live_view_stop.is_set()
            remaining = max(0.0, self._live_view_until - time.monotonic()) if active else 0.0
            starting = not active and time.monotonic() < self._live_view_requested_until
        return {"active": active, "starting": starting, "seconds_remaining": int(remaining),
                "blocked_reason": self._live_view_blocked()}

    def _begin_live_view(self, fence: Any) -> dict[str, object]:
        """Admit the camera stream for the current conversation; called through the Everyday tool gate."""
        blocked = self._live_view_blocked()
        if blocked:
            raise RuntimeError(blocked)
        with self._live_view_lock:
            session, closed = self._live_session, self._live_session_closed
            if session is None or closed is None or closed.is_set():
                raise RuntimeError("Live view needs an open voice conversation")
            if self._live_view_stop is not None and not self._live_view_stop.is_set():
                return {"ok": True, "live_view": True}
            stop = threading.Event()
            self._live_view_stop = stop
            self._live_view_until = time.monotonic() + LIMIT_SECONDS + 15  # the host's limit comes first
            self._live_view_requested_until = 0.0

        def current() -> None:
            if stop.is_set() or closed.is_set() or time.monotonic() >= self._live_view_until:
                raise RuntimeError("Live view ended")
            self._require_everyday_current(fence)
            if self._live_view_blocked():
                raise RuntimeError("Live view permission changed")

        threading.Thread(target=self._stream_live_view, args=(session, stop, current), name="homebody-live-view",
                         daemon=True).start()
        return {"ok": True, "live_view": True}

    def _stream_live_view(self, session: Any, stop: threading.Event, current: Any) -> None:
        last_frame = time.monotonic()
        reason = "ended"
        try:
            while not stop.is_set():
                started = time.monotonic()
                try:
                    current()
                except RuntimeError:
                    break
                try:
                    frame = shrink_jpeg(self._capture_camera_jpeg(adult_current=current))
                    current()  # nothing captured before a Stop is sent after it
                    session.send_video_frame(base64.b64encode(frame).decode("ascii"))
                    last_frame = time.monotonic()
                except Exception as exc:
                    if time.monotonic() - last_frame > LOST_CAMERA_SECONDS:
                        _LOGGER.warning("Live view lost the camera (%s)", type(exc).__name__)
                        reason = "camera"
                        break
                stop.wait(max(0.02, FRAME_INTERVAL_SECONDS - (time.monotonic() - started)))
        finally:
            stop.set()
            session.send_live_view_stopped(reason)

    def stop_live_view(self) -> dict[str, object]:
        with self._live_view_lock:
            self._live_view_requested_until = 0.0
            stop = self._live_view_stop
            if stop is not None:
                stop.set()
        return {"ok": True, "active": False}

    def request_live_view(self) -> dict[str, object]:
        """The paired owner's button: join the open conversation, or open one that starts looking."""
        blocked = self._live_view_blocked()
        if blocked:
            raise RuntimeError(blocked)
        with self._live_view_lock:
            session, closed = self._live_session, self._live_session_closed
            self._live_view_requested_until = time.monotonic() + _WAKE_WINDOW_SECONDS
        if session is not None and closed is not None and not closed.is_set():
            session.send_live_view_start()
        else:
            self.request_button_wake()
        return {"ok": True, "starting": True}

    def _take_live_view_request(self) -> bool:
        with self._live_view_lock:
            return time.monotonic() < self._live_view_requested_until
