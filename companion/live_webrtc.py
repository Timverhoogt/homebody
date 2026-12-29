"""Host-side WebRTC connection to GPT-Live with the relay's WebSocket interface.

GPT-Live takes video over WebRTC only. ``RtcUpstream`` looks like the provider WebSocket the relay
already speaks to (``send_json``, ``receive``, async iteration, ``closed``), so transcripts,
delegation, Stop and close keep one implementation. Microphone PCM goes out as an audio track,
JPEG frames as a video track, and the model's speech comes back as the same PCM16/24 kHz deltas.
The API key stays on this host and frames are never written to disk.
"""

from __future__ import annotations

import asyncio
import base64
import fractions
import json
import logging
import time
from types import SimpleNamespace
from typing import Any

from aiohttp import ClientSession, WSMsgType

_LOGGER = logging.getLogger(__name__)
LIVE_HTTP_URL = "https://api.openai.com/v1/live/sessions"
IN_RATE = 24000
FRAME_SAMPLES = IN_RATE // 50  # 20 ms
_FRAME_BYTES = FRAME_SAMPLES * 2
_MAX_MIC_BYTES = IN_RATE * 2 * 3 // 10  # never lag more than 300 ms behind the room
VIDEO_FPS = 4
MAX_JPEG_BYTES = 600_000


def available() -> bool:
    try:
        import aiortc  # noqa: F401
        import av  # noqa: F401
    except ImportError:
        return False
    return True


class RtcStartError(RuntimeError):
    def __init__(self, status: int) -> None:
        super().__init__("Live video session was not accepted")
        self.status = status


def decode_jpeg(raw: bytes):
    import av

    codec = av.CodecContext.create("mjpeg", "r")
    frames = codec.decode(av.Packet(raw))
    if not frames:
        raise ValueError("empty camera frame")
    frame = frames[0]
    if not (16 <= frame.width <= 1920 and 16 <= frame.height <= 1080):
        raise ValueError("unsupported camera frame size")
    # H.264 needs even dimensions and 4:2:0.
    return frame.reformat(width=frame.width // 2 * 2, height=frame.height // 2 * 2, format="yuv420p")


def _tracks():
    import av
    from aiortc import MediaStreamTrack

    class MicTrack(MediaStreamTrack):
        kind = "audio"

        def __init__(self) -> None:
            super().__init__()
            self.buffer = bytearray()
            self.index = 0
            self.origin: float | None = None

        def push(self, raw: bytes) -> None:
            self.buffer += raw
            if len(self.buffer) > _MAX_MIC_BYTES:
                del self.buffer[: len(self.buffer) - _MAX_MIC_BYTES]

        async def recv(self):
            now = time.monotonic()
            if self.origin is None:
                self.origin = now
            await asyncio.sleep(max(0.0, self.origin + self.index * 0.02 - now))
            chunk = bytes(self.buffer[:_FRAME_BYTES])
            del self.buffer[:_FRAME_BYTES]
            frame = av.AudioFrame(format="s16", layout="mono", samples=FRAME_SAMPLES)
            frame.planes[0].update(chunk.ljust(_FRAME_BYTES, b"\0"))
            frame.sample_rate = IN_RATE
            frame.pts, frame.time_base = self.index * FRAME_SAMPLES, fractions.Fraction(1, IN_RATE)
            self.index += 1
            return frame

    class ViewTrack(MediaStreamTrack):
        kind = "video"

        def __init__(self) -> None:
            super().__init__()
            self.latest: Any = None
            self.fresh = asyncio.Event()
            self.origin = time.monotonic()
            self.last_sent = 0.0

        def push(self, frame: Any) -> None:
            self.latest = frame
            self.fresh.set()

        async def recv(self):
            # Only real camera frames are sent: a stalled camera must not look like a live still.
            await self.fresh.wait()
            await asyncio.sleep(max(0.0, self.last_sent + 1 / VIDEO_FPS - time.monotonic()))
            self.fresh.clear()
            self.last_sent = time.monotonic()
            frame = self.latest
            frame.pts = int((self.last_sent - self.origin) * 90000)
            frame.time_base = fractions.Fraction(1, 90000)
            return frame

    return MicTrack, ViewTrack


class RtcUpstream:
    """One GPT-Live WebRTC session behind the relay's provider-socket interface."""

    def __init__(self, http: ClientSession, key: str, url: str = LIVE_HTTP_URL) -> None:
        self._http, self._key, self._url = http, key, url
        self._messages: asyncio.Queue[Any] = asyncio.Queue()
        self._pc: Any = None
        self._channel: Any = None
        self._mic: Any = None
        self._view: Any = None
        self._sender: Any = None
        self._speech: asyncio.Task[None] | None = None
        self.closed = False
        self.close_code: int | None = None

    def _put(self, payload: dict[str, Any]) -> None:
        self._messages.put_nowait(SimpleNamespace(type=WSMsgType.TEXT, data=json.dumps(payload)))

    def _ended(self) -> None:
        if not self.closed:
            self.closed = True
            self._messages.put_nowait(SimpleNamespace(type=WSMsgType.CLOSED, data=None))

    async def start(self, session: dict[str, Any], *, timeout: float = 12.0) -> None:
        """Negotiate audio, video and events; ``session.started`` arrives as the first message."""
        from aiortc import RTCConfiguration, RTCPeerConnection, RTCRtpSender, RTCSessionDescription

        mic_type, self._view_type = _tracks()
        # This host opens the connection outward; looking up its public address only adds seconds.
        self._pc = pc = RTCPeerConnection(RTCConfiguration(iceServers=[]))
        self._mic = mic_type()
        try:
            pc.addTrack(self._mic)
            transceiver = pc.addTransceiver("video", direction="sendonly")
            transceiver.setCodecPreferences(
                [c for c in RTCRtpSender.getCapabilities("video").codecs if c.mimeType.lower() == "video/h264"]
            )
            self._sender = transceiver.sender
            self._channel = pc.createDataChannel("oai-events")

            @self._channel.on("message")
            def on_message(raw: Any) -> None:
                try:
                    payload = json.loads(raw)
                except (TypeError, ValueError):
                    return
                # Speech arrives on the media track; ignore any duplicate audio event.
                if isinstance(payload, dict) and payload.get("type") != "session.output_audio.delta":
                    self._put(payload)

            @self._channel.on("close")
            def on_close() -> None:
                self._ended()

            @pc.on("track")
            def on_track(track: Any) -> None:
                if track.kind == "audio" and self._speech is None:
                    self._speech = asyncio.ensure_future(self._receive_speech(track))

            @pc.on("connectionstatechange")
            async def on_state() -> None:
                if pc.connectionState in {"failed", "closed"}:
                    self._ended()

            async with asyncio.timeout(timeout):
                await pc.setLocalDescription(await pc.createOffer())
                config = {k: v for k, v in session.items() if k != "audio"}
                config["audio"] = {"output": session["audio"]["output"]}
                async with self._http.post(
                    self._url,
                    headers={"Authorization": f"Bearer {self._key}"},
                    json={"session": config, "transport": {"type": "webrtc", "sdp": pc.localDescription.sdp}},
                    allow_redirects=False,
                ) as response:
                    if response.status != 201:
                        raise RtcStartError(response.status)
                    answer = await response.json(content_type=None)
                await pc.setRemoteDescription(RTCSessionDescription(answer["transport"]["sdp"], "answer"))
        except BaseException:
            await self.close()
            raise

    async def _receive_speech(self, track: Any) -> None:
        import av

        resampler = av.AudioResampler(format="s16", layout="mono", rate=IN_RATE)
        try:
            while not self.closed:
                frame = await track.recv()
                for out in resampler.resample(frame):
                    raw = bytes(out.planes[0])[: out.samples * 2]
                    self._put({"type": "session.output_audio.delta", "delta": base64.b64encode(raw).decode("ascii")})
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _LOGGER.info("Live video session audio ended (%s)", type(exc).__name__)

    def show(self, raw: bytes) -> None:
        """Send one camera frame. The first frame attaches the video track."""
        if self.closed or self._sender is None:
            return
        frame = decode_jpeg(raw)
        if self._view is None:
            self._view = self._view_type()
            self._sender.replaceTrack(self._view)
        self._view.push(frame)

    def hide(self) -> None:
        """Stop video at once; audio and the conversation continue."""
        view, self._view = self._view, None
        if self._sender is not None and view is not None:
            self._sender.replaceTrack(None)
            view.stop()

    async def send_json(self, payload: dict[str, Any]) -> None:
        if self.closed:
            raise ConnectionError("Live video session is closed")
        if payload.get("type") == "session.input_audio.append":
            self._mic.push(base64.b64decode(payload["audio"]))
            return
        if self._channel is None or self._channel.readyState != "open":
            raise ConnectionError("Live event channel is not open")
        self._channel.send(json.dumps(payload))

    async def receive(self, timeout: float | None = None) -> Any:
        if self.closed and self._messages.empty():
            return SimpleNamespace(type=WSMsgType.CLOSED, data=None)
        if timeout is None:
            return await self._messages.get()
        return await asyncio.wait_for(self._messages.get(), timeout)

    def __aiter__(self) -> RtcUpstream:
        return self

    async def __anext__(self) -> Any:
        message = await self.receive()
        if message.type == WSMsgType.CLOSED:
            raise StopAsyncIteration
        return message

    async def close(self) -> None:
        self.hide()
        self._ended()
        if self._speech is not None:
            self._speech.cancel()
            await asyncio.gather(self._speech, return_exceptions=True)
        if self._pc is not None:
            await self._pc.close()
