"""Fixed presets decoded locally for Reachy or an explicitly selected Bluetooth speaker.

No microphone, camera, motor, shell command, arbitrary URL or system default sink.
GStreamer is optional: unsupported hosts fail explicitly, without installing anything.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from collections.abc import Callable
from contextlib import contextmanager

import numpy as np

STATIONS = {
    "lofi": ("laut.fm Lofi", "https://stream.laut.fm/lofi"),
    "npo_radio_2": ("NPO Radio 2", "https://icecast.omroep.nl/radio2-bb-mp3"),
}
# Software scheduling targets, not measurements of the opaque hardware queue.
_RESERVE_SECONDS = 0.12

_LOGGER = logging.getLogger(__name__)
_ERRORS = {
    "decoder_unavailable": "Radio needs the optional GStreamer audio decoder on this robot",
    "decoder_start_failed": "Radio decoder could not start",
    "stream_decode_failed": "Radio stream ended or could not be decoded",
    "stream_timeout": "Radio stream timed out",
    "invalid_audio": "Radio decoder returned invalid audio",
    "output_failed": "Radio could not enqueue audio on Reachy's speaker",
    "bluetooth_failed": "Bluetooth speaker unavailable. Check its power and input or choose Reachy.",
    "cleanup_failed": "Radio audio cleanup failed",
    "startup_timeout": "Radio stream did not become ready in time",
}


class RadioFailure(RuntimeError):
    """Only fixed diagnostic codes/text cross the status and log boundaries."""

    def __init__(self, code: str):
        self.code = code if code in _ERRORS else "stream_decode_failed"
        super().__init__(_ERRORS[self.code])


class GstRadioDecoder:
    def __init__(self, sample_rate: int, station: str, *, channels: int = 1):
        try:
            import gi

            gi.require_version("Gst", "1.0")
            from gi.repository import Gst
        except (ImportError, ValueError) as exc:
            raise RadioFailure("decoder_unavailable") from exc
        Gst.init(None)
        self.gst = Gst
        self.pipeline = Gst.parse_launch(
            'uridecodebin uri="' + STATIONS[station][1] + '" ! audioconvert ! audioresample ! '
            f"audio/x-raw,format=F32LE,rate={sample_rate},channels={channels},layout=interleaved ! "
            # Let our sample-count clock pace playback. Backpressure, not dropping,
            # preserves PCM continuity when decoding briefly outruns consumption.
            "appsink name=radio_sink emit-signals=false sync=false max-buffers=4 drop=false"
        )
        self.sink = self.pipeline.get_by_name("radio_sink")
        if self.pipeline.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
            self.close()
            raise RadioFailure("decoder_start_failed")

    def read(self) -> np.ndarray | None:
        sample = self.sink.emit("try-pull-sample", 100_000_000)
        if sample is None:
            message = self.pipeline.get_bus().pop_filtered(self.gst.MessageType.ERROR | self.gst.MessageType.EOS)
            if message is not None:
                raise RadioFailure("stream_decode_failed")
            return None
        buffer = sample.get_buffer()
        # Copy before releasing the GStreamer sample; never retain a mapped native buffer.
        return np.frombuffer(buffer.extract_dup(0, buffer.get_size()), dtype="<f4").copy()

    def close(self) -> None:
        self.pipeline.set_state(self.gst.State.NULL)


class RadioPlayer:
    """Single bounded worker. Pause drains/clears its own output before voice may start.

    Stop is nonblocking: an opaque SDK push may finish late, but the worker then clears
    it before relinquishing ownership. New playback/voice refuses while that push is held.
    """

    def __init__(self, playback, sample_rate: int, *, allowed: Callable[[], bool],
                 station: str = "lofi", output: str = "reachy", decoder_factory=None):
        if station not in STATIONS:
            raise ValueError("Unsupported radio station")
        self.station_id = station
        self.output = output
        self.external = output != "reachy"
        self.playback, self.sample_rate = playback, sample_rate
        self.allowed, self.decoder_factory = allowed, decoder_factory or GstRadioDecoder
        self.lock = threading.RLock()
        self._gain = 0.5  # Preserve the built-in level and the original Bluetooth default.
        self.push_lock = threading.Lock()
        self.cancelled = threading.Event()
        self.ready = threading.Event()
        # A decoder-ready event is not permission to send new PCM. Keep this
        # independent of voice pause/resume until the original caller commits.
        self._pending: threading.Event | None = None
        self.paused = True
        self._playback_generation = 0
        self.state = "connecting"
        self.error = ""
        self.error_code = ""
        self.enqueued = 0
        self.dirty = False
        self.thread = threading.Thread(target=self._run, name="homebody-radio", daemon=True)

    def set_bluetooth_volume(self, volume: int) -> None:
        if not self.external or type(volume) is not int or not 0 <= volume <= 100:
            raise ValueError("Invalid Bluetooth radio volume")
        with self.lock:
            self._gain = volume / 100

    def begin(self) -> threading.Event:
        """Publish the worker before releasing admission, without waiting for audio."""
        ticket = self.ready
        self._pending = ticket
        self.thread.start()
        return ticket

    def start(self) -> dict:
        ticket = self.begin()
        with self.tuning(ticket) as result:
            self.confirm_station(ticket)
            return result

    def request_station(self, station: str) -> threading.Event:
        """Change the source, not speaker ownership. Never wait under runtime locks."""
        with self.lock:
            if station not in STATIONS:
                raise ValueError("Unsupported radio station")
            if self.cancelled.is_set() or self.error or self._pending is not None or not self.ready.is_set():
                raise RuntimeError("Radio is busy or stopped")
            if station != self.station_id:
                self._playback_generation += 1
                self.station_id = station
                self.ready = threading.Event()
                self._pending = self.ready
                self.state = "connecting"
                self.enqueued = 0
            return self.ready

    @contextmanager
    def tuning(self, ticket: threading.Event):
        """Abandon only an uncommitted source, never a later tune or unchanged playback."""
        try:
            yield self.wait_ready(ticket)
        finally:
            with self.lock:
                if self._pending is ticket:
                    self.stop()

    def confirm_station(self, ticket: threading.Event) -> None:
        with self.lock:
            if ticket is not self.ready or not ticket.is_set() or self.cancelled.is_set() or self.error:
                raise RuntimeError("Radio request was stopped or replaced")
            self._pending = None

    def wait_ready(self, ticket: threading.Event) -> dict:
        received = ticket.wait(8)
        with self.lock:
            if self.error:
                raise RuntimeError(self.error)
            if ticket is not self.ready or self.cancelled.is_set():
                raise RuntimeError("Radio request was stopped or replaced")
            if not received:
                self._fail("startup_timeout")
                self.stop()
                raise RadioFailure("startup_timeout")
            return self.status()

    def status(self) -> dict:
        with self.lock:
            return {
                "station": STATIONS[self.station_id][0],
                "station_id": self.station_id,
                "state": self.state,
                "paused_for_voice": self.paused,
                "player_enqueued": self.enqueued > 0,
                "audible_verified": False,
                "error": self.error,
                "error_code": self.error_code,
            }

    def _fail(self, code: str) -> None:
        failure = RadioFailure(code)
        with self.lock:
            self.error_code = failure.code
            self.error = str(failure)
            self.state = "failed"
        _LOGGER.warning("Radio failure category=%s", failure.code)

    def pause(self) -> None:
        with self.lock:
            self.paused = True
            self._playback_generation += 1
        _LOGGER.info("Radio playback paused for voice")
        if not self.push_lock.acquire(timeout=2):
            raise RuntimeError("Radio output is still in flight; try again shortly")
        try:
            if self.dirty:
                try:
                    self.playback.clear()
                except Exception as exc:
                    if not self.external:
                        # Keep queued SDK audio pending for the next pause or Stop.
                        raise
                    self.dirty = False  # Close the failed transport; don't repeat an unacknowledged Drop.
                    self._fail("bluetooth_failed")
                    self.stop()
                    raise RadioFailure("bluetooth_failed") from exc
                self.dirty = False
        finally:
            self.push_lock.release()

    def resume(self) -> None:
        with self.lock:
            if not self.cancelled.is_set():
                if self.paused:
                    self._playback_generation += 1
                self.paused = False
                _LOGGER.info("Radio playback resumed")

    def stop(self) -> None:
        if not self.cancelled.is_set():
            _LOGGER.info("Radio stop requested")
        self.cancelled.set()
        with self.lock:
            self.ready.set()  # Release a waiter even during a blocked native call.
            if not self.error:
                self.state = "stopping" if self.thread.is_alive() else "stopped"
        # The producer owns cleanup, including a push which returns after Stop.
        # Never call an opaque SDK clear on the caller's Stop thread.

    def _run(self) -> None:
        decoder = None
        queued_until = None
        pacing_generation = None
        pending = deque()
        pending_samples = 0
        prefill = True
        speaker = None
        stage = "bluetooth_failed" if self.external else "decoder_start_failed"
        try:
            if self.external:
                from .bluetooth_radio import open_speaker

                speaker = open_speaker(self.output, lambda: not self.cancelled.is_set() and self.allowed())
                self.playback, self.sample_rate = speaker, speaker.rate
            # Count interleaved samples, but pace and validate in complete frames.
            channels = 2 if self.external else 1
            per_second = self.sample_rate * channels
            step = max(1, self.sample_rate // 25) * channels
            _LOGGER.info("Radio connecting (sample_rate=%d)", self.sample_rate)
            opened = None
            while not self.cancelled.is_set():
                if not self.allowed():
                    self.cancelled.set()
                    break
                with self.lock:
                    generation = self._playback_generation
                    paused = self.paused or self._pending is not None
                    ticket, station = self.ready, self.station_id
                if opened is not ticket:
                    if decoder is not None:
                        # Only this worker opens/closes sources. Never clear a voice owner's audio.
                        stage = "cleanup_failed"
                        with self.push_lock:
                            if self.dirty:
                                self.playback.clear()
                                self.dirty = False
                        previous, decoder = decoder, None
                        previous.close()
                    if self.cancelled.is_set() or not self.allowed():
                        self.cancelled.set()
                        break
                    stage = "decoder_start_failed"
                    if self.external:
                        decoder = self.decoder_factory(self.sample_rate, station, channels=channels)
                    else:
                        decoder = self.decoder_factory(self.sample_rate, station)
                    opened = ticket
                    last_sample = time.monotonic()
                    if self.cancelled.is_set():
                        break
                if generation != pacing_generation:
                    pending.clear()
                    pending_samples = 0
                    queued_until = None
                    prefill = True
                    pacing_generation = generation
                if (
                    paused
                    or pending_samples < step
                    or (prefill and pending_samples / per_second < _RESERVE_SECONDS)
                ):
                    stage = "stream_decode_failed"
                    try:
                        samples = decoder.read()
                    except Exception:
                        if ticket is not self.ready:
                            continue  # Failure from a retired station.
                        raise
                    if ticket is not self.ready:
                        continue
                    now = time.monotonic()
                    if samples is None or not samples.size:
                        if now - last_sample > 8:
                            raise RadioFailure("stream_timeout")
                        continue
                    last_sample = now
                    if samples.size > per_second or samples.size % channels or not np.isfinite(samples).all():
                        raise RadioFailure("invalid_audio")
                    with self.lock:
                        if ticket is not self.ready or self.cancelled.is_set():
                            continue
                        if self.paused or not self.enqueued:
                            self.state = "ready"
                        current = generation == self._playback_generation
                    if not ticket.is_set():
                        _LOGGER.info("Radio stream decoded and ready")
                        ticket.set()  # Decoder readiness is not acoustic acceptance.
                    if not current:
                        continue
                    if paused:
                        # Consume/discard while voice owns the speaker. No old PCM
                        # is retained for a later resume; avoid a busy decoder loop.
                        self.cancelled.wait(min(samples.size / per_second, 0.04))
                        continue
                    pending.extend(samples[offset : offset + step] for offset in range(0, samples.size, step))
                    pending_samples += samples.size
                    # The deque is bounded by the reserve plus one validated <=1 s
                    # decoder buffer. Actually collect PCM, not merely sleep.
                    if pending_samples < step or (prefill and pending_samples / per_second < _RESERVE_SECONDS):
                        continue
                prefill = False
                now = time.monotonic()
                if queued_until is not None and now > queued_until + 0.001:
                    _LOGGER.info("Radio rebuffering after producer stall")
                    queued_until = None
                    prefill = True
                    continue  # Refill instead of an unbounded catch-up burst.
                delay = max(0.0, queued_until - _RESERVE_SECONDS - now) if queued_until is not None else 0.0
                # Wait outside speaker ownership: pause/clear remains responsive.
                if self.cancelled.wait(delay):
                    break
                with self.push_lock:
                    with self.lock:
                        gain = self._gain
                        play = (
                            not self.paused and not self.cancelled.is_set() and generation == self._playback_generation
                            and self._pending is None
                        )
                    if not play:
                        continue
                    if self.allowed():
                        stage = "output_failed"
                        # Decoder fragments need not align to sends. Coalesce even
                        # a tiny first/restart fragment into a full <=40 ms chunk;
                        # otherwise one SDK call can outlast that fragment's audio.
                        parts = []
                        remaining = step
                        while remaining:
                            fragment = pending.popleft()
                            take = min(remaining, fragment.size)
                            parts.append(fragment[:take])
                            if take < fragment.size:
                                pending.appendleft(fragment[take:])
                            remaining -= take
                        chunk = parts[0] if len(parts) == 1 else np.concatenate(parts)
                        pending_samples -= chunk.size
                        self.dirty = True
                        sent_at = time.monotonic()
                        pcm = np.clip(chunk, -1, 1) * gain
                        if speaker is None:
                            self.playback.push_audio_sample(pcm)
                        else:
                            stage = "bluetooth_failed"
                            speaker.push(pcm, lambda t=ticket: self.cancelled.is_set() or self.paused
                                         or t is not self.ready)
                        queued_until = max(sent_at, queued_until or sent_at) + chunk.size / per_second
                        with self.lock:
                            if (ticket is not self.ready or self.cancelled.is_set()
                                    or generation != self._playback_generation):
                                continue
                            if not self.enqueued:
                                _LOGGER.info("Radio first PCM enqueued (audibility_unverified=true)")
                            self.enqueued += chunk.size
                            self.state = "playing"

        except Exception as exc:
            if not (self.external and self.cancelled.is_set()):
                self._fail(exc.code if isinstance(exc, RadioFailure) else stage)
        finally:
            self.ready.set()
            with self.push_lock:
                if self.dirty:
                    try:
                        self.playback.clear()
                    except Exception:
                        self._fail("bluetooth_failed" if self.external else "cleanup_failed")
                    finally:
                        self.dirty = False
                if speaker is not None:
                    try:
                        speaker.close()
                    except Exception:
                        self._fail("cleanup_failed")
            if decoder is not None:
                try:
                    decoder.close()
                except Exception:
                    self._fail("cleanup_failed")
            with self.lock:
                if not self.error:
                    self.state = "stopped"
            _LOGGER.info("Radio worker exited (state=%s samples_enqueued=%d)", self.state, self.enqueued)
