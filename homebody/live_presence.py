"""Small deterministic helpers that make a GPT-Live conversation look and sound attentive.

Nothing here talks to a network or decides content: it turns measured sound levels and transcript
timing into speaking state, gestures, a quieter voice during interruptions, and a short RAM memory.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Callable
from typing import Any

import numpy as np

# GPT-Live streams PCM continuously; about half of it is digital silence.
AUDIBLE_RMS = 0.0045
SPEECH_HANG_SECONDS = 0.7
IDLE_SECONDS = 45.0
WORK_WAIT_SECONDS = 60.0


def level(samples: np.ndarray) -> float:
    return float(np.sqrt(np.mean(np.square(samples), dtype=np.float64))) if samples.size else 0.0


class SpeechMeter:
    """When Reachy is really audible, from the sound itself rather than from packet arrival."""

    def __init__(self) -> None:
        self.until = 0.0

    def add(self, samples: np.ndarray, *, starts_at: float, seconds: float) -> bool:
        if level(samples) < AUDIBLE_RMS:
            return False
        self.until = max(self.until, starts_at + seconds)
        return True

    def audible(self, now: float) -> bool:
        return now < self.until

    def speaking(self, now: float) -> bool:
        """Bridges the short pauses inside one reply."""
        return now < self.until + SPEECH_HANG_SECONDS


class Ducker:
    """Lower Reachy's voice at once when someone talks over it; the model needs about two seconds.

    It compares the microphone with what Reachy's own voice normally leaves behind in it. Ducks that
    no transcript ever confirms are echo, not people: after three of those it stays out of the way.
    """

    GAIN = 0.25
    HOLD_SECONDS = 0.6
    CONFIRM_SECONDS = 3.0

    def __init__(self, enabled: bool) -> None:
        self.enabled = enabled
        self.floor = 0.01
        self.loud_since: float | None = None
        self.until = 0.0
        self.awaiting: float | None = None
        self.misses = 0

    def mic(self, now: float, rms: float, reachy_audible: bool) -> None:
        if self.awaiting is not None and now - self.awaiting > self.CONFIRM_SECONDS:
            self.awaiting = None
            self.misses += 1
            if self.misses >= 3:
                self.enabled = False
        if not self.enabled or not reachy_audible:
            self.loud_since = None
            return
        if rms > max(0.02, 3.5 * self.floor):
            if self.loud_since is None:
                self.loud_since = now
            if now - self.loud_since >= 0.15:
                if now >= self.until and self.awaiting is None:
                    self.awaiting = now
                self.until = now + self.HOLD_SECONDS
        else:
            self.loud_since = None
            self.floor += (rms - self.floor) * (0.2 if rms < self.floor else 0.02)

    def heard(self) -> None:
        self.awaiting, self.misses = None, 0

    def gain(self, now: float) -> float:
        return self.GAIN if self.enabled and now < self.until else 1.0


class LivePresence:
    """One gesture at a time: the daemon ignores a move that arrives while another is running."""

    NOD_AFTER_SECONDS = 5.0

    def __init__(self, motion: Any) -> None:
        self.motion = motion
        self.state = ""
        self.queue: deque[str] = deque(maxlen=4)
        self.busy_until = 0.0
        self.talking_since: float | None = None
        self.last_talk = 0.0
        self.last_nod = 0.0
        self.yaw: float | None = None

    def show(self, state: str) -> None:
        if self.motion is None or state == self.state:
            return
        self.state = state
        self.queue.clear()
        self.queue.append(state)

    def result(self) -> None:
        """The answer to handed-off work arrived."""
        if self.motion is not None and self.state == "thinking":
            self.queue.append("got_it")

    def user_talking(self, now: float) -> None:
        if self.talking_since is None or now - self.last_talk > 1.5:
            self.talking_since = now
            self.last_nod = now
        self.last_talk = now

    def face(self, yaw: float) -> None:
        """Turn to where the voice comes from, ignoring small differences."""
        if self.motion is not None and self.state == "listening" and (self.yaw is None or abs(yaw - self.yaw) > 12):
            self.yaw = yaw
            self.queue.append("listening")

    def tick(self, now: float) -> None:
        if self.motion is None or now < self.busy_until:
            return
        talking = self.talking_since is not None and now - self.last_talk < 1.5
        if self.state == "listening" and talking and not self.queue and now - self.last_nod >= self.NOD_AFTER_SECONDS:
            self.last_nod = now
            self.queue.extend(("nod", "listening"))
        if self.queue:
            self.busy_until = now + self.motion.cue(self.queue.popleft(), yaw=self.yaw) + 0.05


class RecentConversation:
    """The last conversation in RAM, so a new wake can continue it. Stop, privacy and Kids erase it."""

    TTL_SECONDS = 1800.0
    MAX_LINES = 16

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock, self._lock = clock, threading.Lock()
        self._lines: list[dict[str, str]] = []
        self._visual = False
        self._expires = 0.0
        self._epoch = 0

    def epoch(self) -> int:
        with self._lock:
            return self._epoch

    def store(self, lines: list[tuple[str, str]], *, visual: bool, epoch: int | None = None) -> None:
        kept = [{"role": role, "text": " ".join(text.split())[:600]} for role, text in lines if text.strip()]
        if not kept:
            return
        with self._lock:
            if epoch is not None and epoch != self._epoch:
                return  # a Stop after the caller's final check still wins atomically
            earlier = self._lines if self._clock() < self._expires else []
            self._visual = visual or (bool(earlier) and self._visual)
            self._lines = (earlier + kept)[-self.MAX_LINES :]
            self._expires = self._clock() + self.TTL_SECONDS

    def lines(self) -> tuple[list[dict[str, str]], bool]:
        with self._lock:
            if self._clock() >= self._expires:
                self._lines, self._visual = [], False
            return list(self._lines), self._visual

    def expire(self) -> None:
        self.lines()

    def clear(self) -> None:
        with self._lock:
            self._epoch += 1
            self._lines, self._visual, self._expires = [], False, 0.0
