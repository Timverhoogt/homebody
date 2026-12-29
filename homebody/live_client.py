"""Synchronous Reachy client for the bridge's GPT-Live (preview) relay.

Reuses the Realtime session's bounded, audio-shedding event queue. Audio is sent only after
the bridge forwards ``session.started``; samples are whole little-endian PCM16 at 24 kHz.
"""

from __future__ import annotations

import base64
import json
import queue
import threading
import time
from dataclasses import asdict
from urllib.parse import urlparse, urlunparse

import numpy as np
from websockets.exceptions import ConnectionClosedOK
from websockets.sync.client import connect

from .everyday_runtime import configured_local_tools, natural_camera_requests
from .realtime_client import RealtimeBridgeError, RealtimeBridgeSession, RealtimeEvent

_START_TIMEOUT_SECONDS = 15.0
# Only public protocol vocabulary is permitted, never arbitrary upstream strings.
_SAFE_CODES = frozenset({
    "invalid_api_key", "insufficient_quota", "rate_limit_exceeded", "model_not_found",
    "invalid_request_error", "authentication_error", "permission_denied", "server_error",
    "billing_hard_limit_reached", "billing_not_active", "unsupported_model",
    "session.created", "session.updated", "session.started", "error", "unknown",
    "invalid_json", "binary", "ping", "pong", "closing", "closed", "close",
})


def _safe_detail(value: object) -> str:
    if isinstance(value, str) and value in _SAFE_CODES:
        return value
    # HTTP status and WebSocket close codes are bounded protocol integers.
    if type(value) is int or (isinstance(value, str) and value.isascii() and value.isdecimal()):
        text = str(value)
        if len(text) <= 4 and (100 <= int(text) <= 599 or 1000 <= int(text) <= 4999):
            return str(int(text))
    return "unknown"

_SAFE_CATEGORIES = frozenset({
    "blocked", "provider_error", "provider_closed", "unexpected_event", "provider_frame",
    "provider_handshake", "timeout", "provider_unreachable", "invalid_session", "unexpected", "monthly_limit",
})


def bridge_error_text(payload: dict[str, object], default: str) -> str:
    """Bridge's fixed error text plus its text-free category/detail when both are well-formed."""
    text = str(payload.get("error") or default)
    category, detail = payload.get("category"), payload.get("detail") or ""
    if isinstance(category, str) and category in _SAFE_CATEGORIES:
        if detail:
            return f"{text} (category={category}, detail={_safe_detail(detail)})"
        return f"{text} (category={category})"
    return text


def live_url(bridge_url: str) -> str:
    parsed = urlparse(bridge_url)
    scheme = "wss" if parsed.scheme == "https" else "ws"
    return urlunparse((scheme, parsed.netloc, parsed.path.rstrip("/") + "/v1/live", "", "", ""))


class LiveBridgeSession(RealtimeBridgeSession):
    """One GPT-Live session through the bridge; no OpenAI credential on the robot."""

    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]
        self._carry = b""
        self.start_options: dict[str, object] = {}
        self.start_current = lambda: True
        self.started = threading.Event()

    def start(self) -> None:
        everyday = self.assistant_mode == "everyday"
        endpoint = self.config.household_endpoint if everyday else self.config.bridge_url
        credential = self.config.household_credential if everyday else self.config.api_key
        try:
            self._socket = connect(
                live_url(endpoint),
                additional_headers={
                    "Authorization": f"Bearer {credential}",
                    "X-Reachy-Device-Id": self.config.instance_id,
                },
                open_timeout=10,
                close_timeout=3,
                ping_interval=20,
                max_size=2 * 1024 * 1024,
            )
            payload = json.dumps({
                "type": "session.start",
                "model": self.config.live_model,
                "voice": self.config.live_voice,
                "timeout_seconds": self.config.live_session_timeout_seconds,
                "assistant_mode": self.assistant_mode,
                "local_tools": configured_local_tools(self.config, live_conversation=True) if everyday else [],
                # Household approval for model-selected one-frame looks; the robot still fences each look.
                "camera_natural": self.assistant_mode == "everyday" and natural_camera_requests(self.config),
                "language": self.config.language,
                "speech_eagerness": self.config.live_speech_eagerness,
                # Recent RAM-only conversation, a requested live view or a finished job to report.
                **(self.start_options if everyday else {}),
                "agent_context": asdict(self.agent_context) if self.agent_context is not None else {},
            })
            # Opening the socket may take ten seconds. Never send a pre-Stop snapshot after it.
            if not self.start_current():
                self.close()
                return
            self._socket.send(payload)
        except Exception as exc:
            self.close()
            raise RealtimeBridgeError(f"Could not open Live session: {exc}") from exc
        self._receiver = threading.Thread(target=self._receive_loop, name="reachy-live-events", daemon=True)
        self._receiver.start()

    def _remote_closed(self) -> None:
        self.started.clear()
        if not self._closed.is_set():
            self._closed.set()
            self._enqueue(RealtimeEvent("session.closed", {"type": "session.closed"}))

    def _receive_loop(self) -> None:
        try:
            super()._receive_loop()
        finally:
            # Normal websocket iterator EOF has no provider session.closed event.
            # Retire microphone sending too; abnormal bridge.error stays queued first.
            self._remote_closed()

    def send_look_result(self, delegation_id: str, *, text: str = "", error: str = "") -> None:
        """Answer one bridge look request with text only; no frame ever enters the Live session."""
        socket = self._socket
        if socket is None or not delegation_id:
            return
        payload: dict[str, object] = {"type": "client.look_result", "delegation_id": delegation_id[:96]}
        if text:
            payload["text"] = " ".join(text.split())[:1200]
        else:
            payload["error"] = (error or "failed")[:48]
        try:
            socket.send(json.dumps(payload))
        except Exception as exc:
            raise RealtimeBridgeError(f"Could not send the look result: {exc}") from exc

    def wait_started(self, timeout: float = _START_TIMEOUT_SECONDS) -> list[RealtimeEvent]:
        """Block until the bridge confirms ``session.started``; return any events seen meanwhile."""
        deadline = time.monotonic() + timeout
        seen: list[RealtimeEvent] = []
        while time.monotonic() < deadline:
            try:
                item = self._events.get(timeout=0.05)
            except queue.Empty:
                continue
            if item.type == "session.started":
                self.started.set()
                return seen
            if item.type in {"bridge.error", "session.closed"}:
                raise RealtimeBridgeError(bridge_error_text(item.payload, "Live session was not accepted"))
            seen.append(item)
        raise RealtimeBridgeError("Live session did not start in time")

    @staticmethod
    def pcm16(samples_24k: np.ndarray) -> bytes:
        clipped = np.clip(np.asarray(samples_24k, dtype=np.float32), -1.0, 1.0)
        return (clipped * 32767.0).astype("<i2", copy=False).tobytes()

    def send_audio(self, samples_24k: np.ndarray) -> None:
        if self._closed.is_set():
            return
        socket = self._socket
        if socket is None:
            raise RealtimeBridgeError("Live session is not connected")
        if not self.started.is_set():
            return  # never stream before the provider accepted the session
        pcm = self.pcm16(samples_24k)
        if not pcm:
            return
        try:
            socket.send(
                json.dumps(
                    {
                        "type": "session.input_audio.append",
                        "audio": base64.b64encode(pcm).decode("ascii"),
                    }
                )
            )
        except ConnectionClosedOK:
            # The peer can close between the receive-side check and this send.
            self._remote_closed()
        except Exception as exc:
            raise RealtimeBridgeError(f"Could not stream microphone audio: {exc}") from exc

    def audio_samples(self, event: RealtimeEvent) -> np.ndarray:  # type: ignore[override]
        """Decode one output delta, carrying an odd trailing byte so samples never shift."""
        encoded = str(event.payload.get("delta") or "")
        if not encoded:
            return np.empty(0, dtype=np.float32)
        data = self._carry + base64.b64decode(encoded)
        cut = len(data) - (len(data) % 2)
        self._carry = data[cut:]
        return np.frombuffer(data[:cut], dtype="<i2").astype(np.float32) / 32768.0

    def send_everyday_result(self, call_id: str, result: dict[str, object]) -> None:
        if self._socket is None or self._closed.is_set():
            return
        payload = json.dumps({"type": "everyday.tool_result", "call_id": call_id, "result": result})
        if len(payload.encode()) > 16_000:
            raise RealtimeBridgeError("Everyday tool result exceeded its bound")
        self._socket.send(payload)

    def _send_control(self, payload: dict[str, object]) -> None:
        socket = self._socket
        if socket is None or self._closed.is_set() or not self.started.is_set():
            return
        try:
            socket.send(json.dumps(payload))
        except ConnectionClosedOK:
            self._remote_closed()

    def send_video_frame(self, jpeg_base64: str) -> None:
        self._send_control({"type": "client.video_frame", "jpeg": jpeg_base64})

    def send_live_view_start(self) -> None:
        self._send_control({"type": "client.live_view_start"})

    def send_live_view_stopped(self, reason: str) -> None:
        try:
            self._send_control({"type": "client.live_view_stopped", "reason": reason})
        except Exception:
            pass  # the host also stops on its own limit and when this connection closes

    def close(self) -> None:
        self._closed.set()
        socket, self._socket = self._socket, None
        if socket is not None:
            try:
                socket.send(json.dumps({"type": "session.close"}))
            except Exception:
                pass
            try:
                socket.close()
            except Exception:
                pass
        if self._receiver is not None and self._receiver is not threading.current_thread():
            self._receiver.join(timeout=1.0)
