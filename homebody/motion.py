"""Small, safe motions used as voice-state indicators."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from typing import Any, Protocol

import numpy as np
from reachy_mini.utils import create_head_pose

from .playback_gate import PlaybackGate

_LOGGER = logging.getLogger(__name__)


class VoiceRobot(Protocol):
    """Reachy motion methods used by the voice-state animator."""

    def goto_target(self, **kwargs: object) -> object: ...

    def enable_wobbling(self) -> None: ...

    def disable_wobbling(self) -> None: ...

    media: Any
    client: Any


class VoiceMotion:
    """Express voice state without a competing real-time motor loop."""

    def __init__(self, robot: VoiceRobot, *, enabled: bool = True, playback: PlaybackGate | None = None) -> None:
        self.robot = robot
        self.enabled = enabled
        self._wobbling = False
        self._daemon_wobbling = False
        self._suspended = False
        self._power_suspended = False
        self._lock = playback.lock if playback is not None else threading.RLock()
        self._playback = playback
        self._wobble_generation = 0
        self._cue_task: Any = None
        self._radio_gain: float | None = None  # None = speech owns the output.
        self._radio_allowed: Callable[[], bool] | None = None

    def suspend(self) -> None:
        """Yield the head to an explicit robot action while preserving voice audio."""
        with self._lock:
            self._set_wobbling(False)
            self._suspended = True

    def resume(self) -> None:
        with self._lock:
            self._suspended = False

    def prepare_sleep(self, stop_playback: Callable[[], None]) -> None:
        """Fence late cues, stop playback, then safely remove its wobbler.

        SDK 1.9 dereferences the wobbler twice in its GStreamer callback. Do not
        clear it until stop_playing has stopped the playback pipelines. Keep a
        separate power fence: an old action's resume() must not undo Sleep.
        """
        with self._lock:
            self._power_suspended = True
            self._wobble_generation += 1
        # SDK pipeline teardown may wait for a callback on another thread. That callback
        # must be able to acquire our lock, observe the fence and return; holding it here
        # creates a teardown/callback lock cycle. The runtime serializes power transitions.
        stop_playback()
        if self._playback is not None:
            self._playback.confirm_stopped()
        self.close()

    def awake(self) -> None:
        """Re-admit voice cues only after the runtime confirms a new wake."""
        with self._lock:
            self._power_suspended = False
            self._suspended = False

    def fence_motor_recovery(self) -> None:
        """Retire old cues locally, without sending a pose or resetting media."""
        with self._lock:
            self._power_suspended = True
            self._suspended = True
            self._wobble_generation += 1
            # Keep the SDK callback non-null; the next fresh speaking generation
            # replaces it instead of reusing the retired callback's lease.
            self._wobbling = self._daemon_wobbling = False

    def _set_wobbling(self, enabled: bool) -> None:
        """Enable once; disable only after playback teardown, not between cues."""
        with self._lock:
            if (
                not self.enabled
                or self._suspended
                or self._power_suspended
                or (self._wobbling and (self._daemon_wobbling or self._radio_gain is not None))
                or (self._playback is not None and self._playback.blocked)
            ):
                return
            # SDK 1.9's GStreamer callback reads the wobbler concurrently.
            # Clearing it during live playback can make its second read None.
            # Sleep and shutdown explicitly quiesce playback before close().
            if not enabled:
                return
            try:
                from reachy_mini.io.protocol import SetWobblingCmd

                # Use the public media API with an emission fence, not the
                # unguarded closure in ReachyMini.enable_wobbling().
                if not self._wobbling:
                    generation = self._wobble_generation
                    self.robot.media.enable_wobbling(lambda offsets: self._emit_offsets(offsets, generation))
                    self._wobbling = True
                # The radio only uses the guarded local callback. Do not turn on
                # daemon-side motion when the first output happens to be radio.
                if self._radio_gain is None:
                    self.robot.client.send_command(SetWobblingCmd(enabled=True))
                    self._daemon_wobbling = True
            except Exception as exc:
                _LOGGER.warning("Could not change Reachy voice wobbling: %s", exc)

    def set_radio_motion(self, mode: str, allowed: Callable[[], bool] | None = None) -> None:
        """Change the local audio tap, never wake, pose, or tear down SDK callbacks."""
        gain = {"still": 0.0, "gentle": 0.35, "groovy": 0.8}[mode]
        with self._lock:
            if self._radio_gain and not gain:
                self._emit_offsets((0.0,) * 6, self._wobble_generation)
            self._radio_gain = gain
            self._radio_allowed = allowed
            if gain and allowed is not None and allowed():
                self._set_wobbling(True)

    def _emit_offsets(self, offsets: tuple[float, ...], generation: int) -> None:
        """Fence even an SDK callback that already passed HeadWobbler._fire's check."""
        from reachy_mini.io.protocol import SetSpeechOffsetsCmd

        with self._lock:
            if (
                not self.enabled or self._suspended or self._power_suspended
                or generation != self._wobble_generation
                or (self._playback is not None and self._playback.blocked)
            ):
                return
            if self._radio_gain is not None:
                if not self._radio_gain or self._radio_allowed is None or not self._radio_allowed():
                    return
                offsets = tuple(value * self._radio_gain for value in offsets)
            try:
                self.robot.client.send_command(SetSpeechOffsetsCmd(offsets=list(offsets)))
            except ConnectionError:
                pass  # Never retry an offset after losing ownership.

    def close(self) -> None:
        """Disable wobbling after the owner has stopped all audio callbacks."""
        with self._lock:
            self._wobble_generation += 1
            if not self._wobbling:
                return
            self.robot.disable_wobbling()
            self._wobbling = self._daemon_wobbling = False

    def _pose(
        self,
        *,
        pitch: float = 0.0,
        roll: float = 0.0,
        yaw: float = 0.0,
        right_antenna: float = 0.0,
        left_antenna: float = 0.0,
        duration: float = 0.35,
    ) -> None:
        with self._lock:
            if (
                not self.enabled
                or self._suspended
                or self._power_suspended
                or (self._playback is not None and self._playback.blocked)
            ):
                return
            try:
                head = create_head_pose(pitch=pitch, roll=roll, yaw=yaw, degrees=True)
                antennas = np.deg2rad(np.asarray([right_antenna, left_antenna], dtype=np.float64))
                self.robot.goto_target(head=head, antennas=antennas, duration=duration)
            except Exception as exc:
                _LOGGER.warning("Could not apply Reachy voice pose: %s", exc)

    def listening(self) -> None:
        self._set_wobbling(False)
        self._pose(pitch=-5.0, yaw=5.0, right_antenna=18.0, left_antenna=-18.0)

    def orient_to_sound(self, yaw_degrees: float) -> None:
        """Briefly turn toward the locally measured wake-phrase direction."""
        self._set_wobbling(False)
        self._pose(yaw=yaw_degrees, right_antenna=12.0, left_antenna=-12.0, duration=0.5)

    def thinking(self) -> None:
        self._set_wobbling(False)
        self._pose(pitch=-2.0, roll=6.0, right_antenna=8.0, left_antenna=-22.0, duration=0.45)

    def speaking(self) -> None:
        with self._lock:
            self._radio_gain = self._radio_allowed = None
        self._pose(pitch=3.0, roll=-2.0, right_antenna=20.0, left_antenna=-20.0, duration=0.3)
        self._set_wobbling(True)

    # (head pitch, roll, extra yaw, right antenna, left antenna, seconds)
    _CUES = {
        "listening": (-5.0, 3.0, 0.0, 18.0, -18.0, 0.35),
        "nod": (5.0, 3.0, 0.0, 14.0, -14.0, 0.25),
        "thinking": (-6.0, 8.0, 8.0, 8.0, -26.0, 0.45),
        "got_it": (4.0, 0.0, 0.0, 34.0, -34.0, 0.22),
        "speaking": (3.0, -2.0, 0.0, 20.0, -20.0, 0.3),
        "watching": (0.0, 0.0, 0.0, 42.0, -42.0, 0.4),
    }

    def cue(self, name: str, *, yaw: float | None = None) -> float:
        """Start one conversation gesture without waiting for it; returns its duration.

        ``goto_target`` waits for the motors while this class holds the playback lock, which would
        interrupt Reachy's own voice. Callers must leave the returned time between cues.
        """
        pitch, roll, turn, right, left, duration = self._CUES[name]
        if name == "speaking":
            with self._lock:
                self._radio_gain = self._radio_allowed = None
        with self._lock:
            if (
                not self.enabled or self._suspended or self._power_suspended
                or (self._playback is not None and self._playback.blocked)
            ):
                return duration
            try:
                from reachy_mini.io.protocol import GotoTaskRequest

                client = self.robot.client
                if self._cue_task is not None:  # release the finished task's bookkeeping
                    client.wait_for_task_completion(self._cue_task, timeout=0.0)
                    self._cue_task = None
                head = create_head_pose(pitch=pitch, roll=roll, yaw=(yaw or 0.0) + turn, degrees=True)
                antennas = np.deg2rad(np.asarray([right, left], dtype=np.float64))
                self._cue_task = client.send_task_request(GotoTaskRequest(
                    head=np.asarray(head, dtype=np.float64).flatten().tolist(), antennas=antennas.tolist(),
                    duration=duration, method="minjerk", body_yaw=None,
                ))
            except Exception as exc:
                self._cue_task = None
                _LOGGER.debug("Skipped a conversation gesture (%s)", type(exc).__name__)
        if name == "speaking":
            self._set_wobbling(True)
        return duration

    def idle(self) -> None:
        self._set_wobbling(False)
        self._pose(duration=0.45)

    def error(self) -> None:
        self._set_wobbling(False)
        self._pose(pitch=5.0, roll=-7.0, right_antenna=-8.0, left_antenna=8.0, duration=0.35)
