"""GPT-Live (preview) relay: the robot speaks to the bridge, the bridge to OpenAI Live.

Credentials and delegation stay on the host. Live has no response/audio-done marker, so no
Realtime events are synthesized: the robot's playback queue owns the audible state. Live sends
only ``delegation.id`` and ``offset_ms`` for a client task, so the request is rebuilt from
bounded, RAM-only transcript deltas with corrections, late-delivery grace and task revisions.

Only a fixed allowlist of provider events reaches the robot. Backend answers go to
``session.commentary.append`` (spoken, verified result) or ``session.thinking.append``
(facts, e.g. a superseded result); ``session.instructions.append`` carries only fixed bridge
policy text, never model, user or tool output.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import json
import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

from aiohttp import ClientError, ClientSession, ClientTimeout, WSMsgType, WSServerHandshakeError, web

try:
    from companion.everyday_manifest import (
        EVERYDAY_TURN_TIMEOUT_SECONDS,
        LocalExecutor,
        LocalToolTransport,
        validate_local_tool_names,
    )
    from companion.live_budget import BudgetExceeded, LiveBudget
    from companion.live_prompt import (
        LIVE_EAGERNESS,
        VIEW_OFF,
        VIEW_ON,
        live_instructions,
        recent_lines,
        session_input,
        speech_chunks,
        voice_setting,
    )
    from companion.live_webrtc import LIVE_HTTP_URL, MAX_JPEG_BYTES, RtcStartError, RtcUpstream
    from companion.live_webrtc import available as live_view_available
    from companion.look_intent import requests_live_view, says_it_stopped_looking, stop_is_about_looking
except ModuleNotFoundError:
    from everyday_manifest import (
        EVERYDAY_TURN_TIMEOUT_SECONDS,
        LocalExecutor,
        LocalToolTransport,
        validate_local_tool_names,
    )
    from live_budget import BudgetExceeded, LiveBudget
    from live_prompt import (
        LIVE_EAGERNESS,
        VIEW_OFF,
        VIEW_ON,
        live_instructions,
        recent_lines,
        session_input,
        speech_chunks,
        voice_setting,
    )
    from live_webrtc import LIVE_HTTP_URL, MAX_JPEG_BYTES, RtcStartError, RtcUpstream
    from live_webrtc import available as live_view_available
    from look_intent import requests_live_view, says_it_stopped_looking, stop_is_about_looking

_LOGGER = logging.getLogger(__name__)
_TURN_CURRENT: ContextVar[Callable[[], bool]] = ContextVar("live_turn_current", default=lambda: True)
_TURN: ContextVar[LiveTurn | None] = ContextVar("live_turn", default=None)
_LOOK_RECALL: ContextVar[bool] = ContextVar("live_look_recall", default=False)


def current_live_turn() -> bool:
    """Original delegation revision shared by host tools as well as local RPCs."""
    return _TURN_CURRENT.get()()


def live_turn() -> LiveTurn | None:
    """The delegated request being answered, when several may run at once; None for other callers."""
    return _TURN.get()


def live_look_recall_available() -> bool:
    """This approved Live turn follows an earlier look whose description is withheld from planning."""
    return _LOOK_RECALL.get()


LIVE_URL = "wss://api.openai.com/v1/live/sessions"
LIVE_MODELS = frozenset({"gpt-live-1", "gpt-live-1.1", "gpt-live-1.2"})
MAX_DELEGATIONS = 64
# Live bounds each append to 500 tokens; 480 UTF-8 bytes stays under that even at one byte/token.
MAX_APPEND_BYTES = 480
MAX_INPUT_AUDIO_BYTES = 96_000
INPUT_SAMPLE_RATE = 24_000
TRANSCRIPT_GRACE_SECONDS = 0.8
# After looking, "Stop" may be the first word of "stop looking". The camera ends at once; only the end of
# the conversation waits this long for the rest of the sentence.
STOP_HOLD_SECONDS = 1.8
STOP_HOLD_MORE_SECONDS = 1.2  # words are still arriving
STOP_HOLD_MAX_SECONDS = 4.0
CLOSE_GRACE_SECONDS = 2.0
_MAX_MESSAGE_BYTES = 2 * 1024 * 1024
_FORWARDED = frozenset(
    {"session.output_audio.delta", "session.input_transcript.delta", "session.output_transcript.delta"}
)

MAX_PARALLEL_TURNS = 3
# How long an older request waits, before acting, for a newer one to say whether it replaces it.
SETTLE_SECONDS = 4.0
# After the person's last word, how long a new sentence may still become a correction.
STILL_TALKING_SECONDS = 1.5
LIVE_VIEW_SECONDS = 600.0
LIVE_VIEW_TOOLS = frozenset({"start_reachy_live_view", "stop_reachy_live_view"})


def utf8_clip(text: str, limit: int = MAX_APPEND_BYTES) -> str:
    """Clip to ``limit`` bytes on a character boundary (never a broken multi-byte sequence)."""
    encoded = text.encode("utf-8")
    if len(encoded) <= limit:
        return text
    return encoded[:limit].decode("utf-8", errors="ignore")


def event(kind: str, **fields: object) -> dict[str, object]:
    return {"type": kind, "event_id": uuid.uuid4().hex, **fields}


@dataclass(slots=True)
class _Segment:
    role: str
    start_ms: int
    end_ms: int
    text: str


def unpunctuated(text: str) -> str:
    return " ".join(re.sub(r"[.,!…]+(?=\s|$)", " ", text).split())


class LiveTranscript:
    """Bounded transcript evidence keyed by audio time, so corrections replace, not duplicate."""

    def __init__(self, limit: int = 240) -> None:
        self.limit = limit
        self.segments: dict[tuple[str, int], _Segment] = {}
        self.consumed_ms = -1
        self.base_ms = 0
        self.input_samples = 0
        self.last_user_ms = -1
        self.user_heard_at = 0.0
        self.changed = asyncio.Event()

    def observe(self, payload: dict[str, Any]) -> None:
        kind = payload.get("type")
        if kind not in {"session.input_transcript.delta", "session.output_transcript.delta"}:
            return
        start, end = payload.get("start_ms"), payload.get("end_ms")
        text = str(payload.get("delta") or "")[:1000]
        if type(start) is not int or type(end) is not int or end < start or not text:
            return
        start, end = start + self.base_ms, end + self.base_ms
        role = "user" if kind == "session.input_transcript.delta" else "assistant"
        # A revised fragment that spans earlier ones replaces them (correction/dedupe).
        for key in [
            k
            for k, s in self.segments.items()
            if s.role == role and start <= s.start_ms and s.end_ms <= end and k != (role, start)
        ]:
            del self.segments[key]
        self.segments[(role, start)] = _Segment(role, start, end, text)
        if role == "user":
            # Corrections and bounded eviction must never roll back the observed timeline.
            self.last_user_ms = max(self.last_user_ms, end)
            self.user_heard_at = time.monotonic()
        while len(self.segments) > self.limit:
            del self.segments[min(self.segments, key=lambda k: self.segments[k].start_ms)]
        self.changed.set()

    def user_end_ms(self) -> int:
        return max((s.end_ms for s in self.segments.values() if s.role == "user"), default=-1)

    def _utterances(self, *, after: int, until: int) -> list[tuple[str, str]]:
        ordered = sorted(
            (s for s in self.segments.values() if after < s.start_ms <= until),
            key=lambda s: (s.start_ms, s.end_ms),
        )
        merged: list[tuple[str, str]] = []
        for segment in ordered:
            if merged and merged[-1][0] == segment.role:
                merged[-1] = (segment.role, merged[-1][1] + segment.text)
            else:
                merged.append((segment.role, segment.text))
        return [(role, " ".join(text.split())) for role, text in merged if text.strip()]

    def user_words(self, after: int) -> str:
        """Everything the person said since ``after``, without the pauses a transcript writes as punctuation."""
        newest = max(self.user_end_ms(), after)
        return unpunctuated(
            " ".join(text for role, text in self._utterances(after=after, until=newest) if role == "user")
        )

    def request(self, offset_ms: int) -> tuple[str, str]:
        """Return ``(current user request, bounded earlier context)`` for one delegation."""
        latest = self._utterances(after=self.consumed_ms, until=offset_ms)
        current = [text for role, text in latest if role == "user"]
        # What Reachy said since the last request is what "that one" or "the ingredients" refers to.
        earlier = self._utterances(after=-1, until=self.consumed_ms) + [u for u in latest if u[0] == "assistant"]
        lines: list[str] = []
        for role, text in reversed(earlier[-5:]):
            line = f"{role}: {text[:1400]}"
            if sum(map(len, lines)) + len(line) > 3000:
                break
            lines.append(line)
        return " ".join(current)[-2000:], "\n".join(reversed(lines))

    def consume(self, offset_ms: int) -> None:
        self.consumed_ms = max(self.consumed_ms, offset_ms)

    def rebase(self) -> None:
        """A replacement provider session restarts its clock at zero; keep one increasing timeline."""
        self.base_ms = max([self.consumed_ms, *(s.end_ms for s in self.segments.values())], default=0) + 1000
        self.input_samples = 0

    def recent(self, count: int = 10) -> list[tuple[str, str]]:
        newest = max((s.end_ms for s in self.segments.values()), default=-1)
        return [(role, text[-400:]) for role, text in self._utterances(after=-1, until=newest)[-count:]]

    def clear(self) -> None:
        self.segments.clear()


async def wait_for_transcript(transcript: LiveTranscript, offset_ms: int, grace: float) -> None:
    """Delegation may arrive before its last user delta; wait (bounded) for coverage."""
    deadline = asyncio.get_running_loop().time() + grace
    while transcript.user_end_ms() < offset_ms:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            return
        transcript.changed.clear()
        try:
            await asyncio.wait_for(transcript.changed.wait(), remaining)
        except TimeoutError:
            return


def _never_look(_text: str, *, engaged: bool = False) -> bool:
    return False


def _no_control(_text: str) -> str | None:
    return None


def _no_action(_text: str) -> tuple[str, dict] | None:
    return None


@dataclass(frozen=True, slots=True)
class _PlanOffer:
    published_at: float
    proposal: tuple
    base_ms: int
    consumed_ms: int
    after_ms: int


class LiveTurn:
    """One delegated request. Several run side by side; only a real correction retires an older one.

    The model answering the newer request decides whether it replaces the older one. Until it has
    decided, the older request may still read, but waits before it changes anything.
    """

    def __init__(self, state: LiveSessionState, revision: int) -> None:
        self.state, self.revision = state, revision
        # A proposal belongs to this socket and only the very next delegation can answer it.
        self.offered_plan, state.plan = state.plan, None
        self.proposed_plan = None
        self.text = ""
        self.offset_ms = 0
        self.settled = asyncio.Event()
        self.superseded = False

    def current(self) -> bool:
        return not self.state.closed.is_set() and not self.superseded

    def publish_plan(self) -> None:
        transcript = self.state.transcript
        if transcript is None or not self.proposed_plan or not self.current() or self.state.revision != self.revision:
            return
        # Snapshot *after* sending the proposal. Both transcription and delegation can lag
        # behind the microphone, so neither arrival order alone is evidence of a fresh reply.
        audio_ms = transcript.base_ms + transcript.input_samples * 1000 // INPUT_SAMPLE_RATE
        self.state.plan = _PlanOffer(
            time.monotonic(), self.proposed_plan, transcript.base_ms, transcript.consumed_ms,
            max(self.offset_ms, transcript.consumed_ms, transcript.last_user_ms, audio_ms),
        )

    def confirmation_current(self, offer: _PlanOffer, words: str) -> bool:
        """Check the complete reply again after awaits, including any revised fragments."""
        transcript = self.state.transcript
        if (transcript is None or transcript.base_ms != offer.base_ms or self.text != words
                or transcript.consumed_ms != self.offset_ms or transcript.last_user_ms > self.offset_ms):
            return False
        parts = [s for s in transcript.segments.values() if s.role == "user" and s.start_ms > offer.consumed_ms]
        if not parts or any(s.start_ms <= offer.after_ms for s in parts):
            return False
        reply = transcript._utterances(after=offer.consumed_ms, until=self.offset_ms)
        return " ".join(text for role, text in reply if role == "user") == words

    def _older(self) -> list[LiveTurn]:
        return [t for t in self.state.turns if t.revision < self.revision and t.text and not t.superseded]

    def pending_texts(self) -> list[str]:
        return [turn.text[:300] for turn in self._older()]

    def settle(self) -> None:
        self.settled.set()

    def replace_earlier(self) -> int:
        older = self._older()
        for turn in older:
            turn.superseded = True
        self.settle()
        return len(older)

    async def ready_to_act(self) -> bool:
        """Wait (bounded) while the person is still talking or a newer request is being understood.

        False when this request was replaced, so "turn on the kitchen... no wait, the office" acts once.
        """
        clock = time.monotonic
        deadline = clock() + SETTLE_SECONDS
        while self.current() and clock() < deadline:
            newer = [t for t in self.state.turns if t.revision > self.revision]
            waiting = [t for t in newer if not t.settled.is_set()]
            transcript = self.state.transcript
            if waiting:
                event, limit = waiting[0].settled, deadline - clock()
            elif not newer and transcript is not None and transcript.user_end_ms() > self.offset_ms + 300:
                limit = min(deadline, transcript.user_heard_at + STILL_TALKING_SECONDS) - clock()
                if limit <= 0:
                    break
                event = asyncio.Event()  # a new request appears in ``turns``; look again shortly
                limit = min(limit, 0.1)
            else:
                break
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(event.wait(), max(0.01, limit))
        return self.current()


@dataclass(slots=True)
class LiveSessionState:
    look_request: Callable[..., bool] = _never_look
    control_intent: Callable[[str], str | None] = _no_control
    action_intent: Callable[[str], tuple[str, dict] | None] = _no_action
    # The latest look answer: only ever given to the vision path (a fresh look's question or a
    # follow-up), never to action planning.
    last_look_text: str = ""
    look_timeout: float = 45.0
    look_engaged: bool = False
    # Household-approved natural camera requests: the Everyday model may choose one fenced look.
    natural_camera: bool = False
    # A spoken "stop looking"/"camera off" prevails for the rest of this session.
    camera_stopped: bool = False
    look_waiters: dict[str, Any] = field(default_factory=dict)
    closed: asyncio.Event = field(default_factory=asyncio.Event)
    seen: set[str] = field(default_factory=set)
    revision: int = 0
    plan: _PlanOffer | None = None
    delegations: int = 0
    turns: list[LiveTurn] = field(default_factory=list)
    transcript: LiveTranscript | None = None
    # Live view: the person's visible, bounded "look along" session.
    view_until: float = 0.0
    view_opening: bool = False
    view_asked_off: float = float("-inf")  # when the person's words, or Reachy's own claim, ended the view
    stop_held: bool = False  # a bare "Stop" is waiting for the rest of its sentence
    stop_done: float = float("-inf")


class AudioCarry:
    """Keep PCM16 frames whole: carry an odd trailing byte into the next chunk."""

    def __init__(self) -> None:
        self.pending = b""

    def push(self, raw: bytes) -> bytes:
        data = self.pending + raw
        cut = len(data) - (len(data) % 2)
        self.pending = data[cut:]
        return data[:cut]


@dataclass(frozen=True, slots=True)
class DelegationResult:
    """A backend reply with its truthful delegation state: ``answered``, ``not_ready`` (setup needed) or
    ``failed`` (fixed text says nothing is confirmed)."""

    text: str
    state: str = "answered"


class DelegationFailure(Exception):
    """A categorical, text-free failure: ``category`` is logged, ``spoken`` is fixed bridge text."""

    def __init__(self, category: str, spoken: str) -> None:
        super().__init__(category)
        self.category, self.spoken = category, spoken


_CATEGORY = frozenset("abcdefghijklmnopqrstuvwxyz_")
_UNVERIFIED = "The backend could not safely verify a result. Nothing is confirmed."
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


class LiveStartRejected(RuntimeError):
    """The provider did not answer ``session.start`` with ``session.started``; text-free."""

    def __init__(self, category: str, detail: str) -> None:
        super().__init__("Live session was not accepted")
        self.category, self.detail = category, detail


def _start_rejection(message, upstream) -> LiveStartRejected:
    if message.type == WSMsgType.TEXT:
        try:
            payload = json.loads(message.data)
        except ValueError:
            return LiveStartRejected("provider_frame", "invalid_json")
        kind = payload.get("type") if isinstance(payload, dict) else None
        if kind == "error":
            error = payload.get("error") if isinstance(payload.get("error"), dict) else {}
            return LiveStartRejected("provider_error", _safe_detail(error.get("code") or error.get("type")))
        return LiveStartRejected("unexpected_event", _safe_detail(kind))
    if message.type in {WSMsgType.CLOSE, WSMsgType.CLOSING, WSMsgType.CLOSED}:
        code = upstream.close_code if upstream.close_code is not None else message.data
        return LiveStartRejected("provider_closed", _safe_detail(code))
    return LiveStartRejected("provider_frame", _safe_detail(message.type.name.lower()))


def _failure(exc: BaseException) -> tuple[str, str, str]:
    """``(category, detail, robot message)`` for a relay that ended before or outside a clean close."""
    if isinstance(exc, PermissionError):
        return "blocked", "", "Live is blocked in the current state"
    if isinstance(exc, LiveStartRejected):
        return exc.category, exc.detail, "Live provider did not accept the session"
    if isinstance(exc, BudgetExceeded):
        return "monthly_limit", "", "The monthly voice limit is reached"
    if isinstance(exc, (WSServerHandshakeError, RtcStartError)):
        return "provider_handshake", _safe_detail(exc.status), "Live provider did not accept the session"
    if isinstance(exc, TimeoutError):
        return "timeout", "", "Live transport unavailable or session invalid"
    if isinstance(exc, (ClientError, OSError)):
        return "provider_unreachable", "", "Live transport unavailable or session invalid"
    if isinstance(exc, ValueError):
        return "invalid_session", "", "Live transport unavailable or session invalid"
    return "unexpected", "", "Live transport unavailable or session invalid"

Answer = Callable[[str, str], Awaitable["str | DelegationResult"]]


LOOK_RESULT_TIMEOUT_SECONDS = 45.0
_LOOK_FAILED = "Reachy could not take the requested look right now. Nothing was done."
_LOOK_TOOL_FAILED = "No fresh camera frame was available, so nothing was seen. Do not describe the view."
_CONTROL_MODES = {"sleep": "Sleep", "standby": "Standby"}
_CONTROL_UNAVAILABLE = "That control is not available in this conversation. Nothing was changed."
_ACTION_DONE = {
    "set_reachy_volume": "Okay, the volume is changed.",
    "start_reachy_radio": "The radio is ready. Starting it on the selected speaker.",
    "stop_reachy_radio": "The radio is stopping.",
    "dance_reachy": "Okay.",
    "move_reachy_head": "Okay.",
    "express_reachy_emotion": "Okay.",
}
_ACTION_FAILED = "That did not work, so nothing is confirmed."
# Fixed bridge text (never image-derived) for action planning after a look.
_EARLIER_LOOK_HINT = (
    "Reachy looked at something earlier in this conversation; that description is withheld here. "
    "For a question about what was shown earlier call recall_reachy_look; call capture_reachy_camera "
    "when a fresh view is needed."
)
_VIEW_ACTIVE = "Live view is on. Answer from what you see in the current live view yourself."
_VIEW_ENDED = {
    "time": "Tell the person, in their language, that ten minutes of looking along are over and the camera is off.",
    "camera": "Tell the person, in their language, that you lost the camera picture and are no longer watching.",
}
Startup = Callable[[dict[str, Any]], Awaitable[tuple[str, str]]]
Deliver = Callable[[str], Awaitable[bool]]


_no_look = _never_look


async def serve_live(
    request: web.Request,
    *,
    key: str,
    answer: Callable[[dict[str, Any]], Answer],
    allowed: Callable[[dict[str, Any]], Awaitable[bool]],
    upstream_url: str = LIVE_URL,
    connect_timeout: float = 10.0,
    started_timeout: float = 15.0,
    transcript_grace: float = TRANSCRIPT_GRACE_SECONDS,
    look_request: Callable[..., bool] = _no_look,
    look_timeout: float = LOOK_RESULT_TIMEOUT_SECONDS,
    answer_with_local: Callable[[dict[str, Any], LocalExecutor], Answer] | None = None,
    control_intent: Callable[[str], str | None] = _no_control,
    action_intent: Callable[[str], tuple[str, dict] | None] = _no_action,
    startup: Startup | None = None,
    register: Callable[[Deliver], Callable[[], None]] | None = None,
    budget: LiveBudget | None = None,
    voices: dict[str, dict[str, str]] | None = None,
    webrtc_url: str = LIVE_HTTP_URL,
) -> web.WebSocketResponse:
    """Relay one robot Live session. ``answer(config)`` returns the narrow backend for its mode;
    ``allowed(config)`` re-checks Kids/generation/authorization and ends the session when false.

    ``look_request(text, engaged=...)`` is the narrow visual-intent classifier: when the person's own
    delegated words are a deliberate look request, the robot is asked (``bridge.look_request``) to take
    one fenced look and answer with text (``client.look_result``). No frame, tool or project session is
    involved; the text is appended as the delegation result like any other backend reply.

    ``control_intent(text)`` classifies the same trusted user words (input transcript, never model
    output) as a direct Stop/Stop-looking/Standby/Sleep command; it runs before any visual routing.

    ``startup(config)`` returns ``(facts, opening)`` for the session's first context. ``register``
    receives a function that speaks a finished background job into this conversation.
    """
    client = web.WebSocketResponse(heartbeat=20, max_msg_size=_MAX_MESSAGE_BYTES)
    await client.prepare(request)
    state = LiveSessionState()
    state.look_request = look_request
    state.control_intent = control_intent
    state.action_intent = action_intent
    state.look_timeout = look_timeout
    transcript = state.transcript = LiveTranscript()
    tasks: set[asyncio.Task[None]] = set()
    try:
        first = await client.receive(timeout=10)
        config = json.loads(first.data) if first.type == WSMsgType.TEXT else {}
        if not isinstance(config, dict) or config.get("type") != "session.start":
            raise ValueError("session.start required")
        # The original wire context must remain fixed for this socket's lifetime.
        config = json.loads(json.dumps(config))
        if config.get("assistant_mode") == "everyday":
            validate_local_tool_names(config.get("local_tools", []))
        model, voice = config.get("model"), config.get("voice")
        eagerness = config.get("speech_eagerness", "medium")
        if model not in LIVE_MODELS or eagerness not in LIVE_EAGERNESS:
            raise ValueError("unsupported Live model or reply timing")
        voice_value, voice_prompt = voice_setting(voice, voices or {})
        recent = recent_lines(config.get("recent_conversation"))
        timeout = float(config.get("timeout_seconds", 300))
        if not 30 <= timeout <= 900:
            raise ValueError("invalid Live timeout")
        if not await allowed(config):
            raise PermissionError("Live session is not allowed in the current state")
        budget = budget or LiveBudget()
        budget.require()
        backend = answer(config)
        await _relay(
            client,
            config,
            key,
            backend,
            allowed,
            state,
            transcript,
            tasks,
            upstream_url,
            connect_timeout,
            started_timeout,
            timeout,
            transcript_grace,
            {"model": str(model), "speech_eagerness": str(eagerness), "voice": voice_value,
             "voice_prompt": voice_prompt, "recent": recent},
            answer_with_local,
            startup=startup,
            register=register,
            budget=budget,
            webrtc_url=webrtc_url,
        )
    except Exception as exc:
        # Category and sanitized detail only: provider messages can quote keys or the request.
        category, detail, message = _failure(exc)
        _LOGGER.warning(
            "Live relay ended (%s category=%s%s)", type(exc).__name__, category, f" detail={detail}" if detail else ""
        )
        if not client.closed:
            await client.send_json({"type": "bridge.error", "error": message, "category": category, "detail": detail})
    finally:
        state.closed.set()
        state.plan = None
        transcript.clear()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if not client.closed:
            await client.close()
    return client


async def _relay(
    client,
    config,
    key,
    backend,
    allowed,
    state,
    transcript,
    tasks,
    upstream_url,
    connect_timeout,
    started_timeout,
    timeout,
    transcript_grace,
    voice,
    answer_with_local=None,
    *,
    startup=None,
    register=None,
    budget=None,
    webrtc_url=LIVE_HTTP_URL,
) -> None:
    send_lock = asyncio.Lock()
    carry = AudioCarry()
    local = LocalToolTransport(
        config.get("local_tools", []) if config.get("assistant_mode") == "everyday" else [], client.send_json
    )
    # Everyday requests run side by side; other backends keep one at a time, newest wins.
    parallel = bool(local.names) and answer_with_local is not None
    slots = asyncio.Semaphore(MAX_PARALLEL_TURNS if parallel else 1)
    robot_lock = asyncio.Lock()  # the robot performs one local action at a time
    active_turn: ContextVar[tuple[LiveTurn, float]] = ContextVar("live_local_turn")
    # (delegation id, the person's own current words) for a model-selected look in this turn.
    look_turn: ContextVar[tuple[str, str]] = ContextVar("live_look_turn")
    state.natural_camera = (
        config.get("camera_natural") is True
        and "capture_reachy_camera" in local.names
        and answer_with_local is not None
    )
    live_view = (
        state.natural_camera
        and voice["model"] == "gpt-live-1.2"
        and LIVE_VIEW_TOOLS <= set(local.names)
        and live_view_available()
    )
    robot_look_ref: list[Callable[..., Awaitable[DelegationResult]]] = []
    view_ref: list[Callable[..., Awaitable[Any]]] = []

    def viewing() -> bool:
        return state.view_until > 0

    async def local_execute(name: str, arguments: dict) -> dict:
        turn, deadline = active_turn.get()

        def current() -> bool:
            return turn.current() and not client.closed

        if not current() or not await allowed(config):
            raise PermissionError("stale Live operation")
        if name == "stop_reachy_camera" and (viewing() or state.view_opening):
            await view_ref[1]("asked")  # end the view here too, without waiting for the robot to report it
        if name in LIVE_VIEW_TOOLS:
            if name == "stop_reachy_live_view":
                return await view_ref[1]("asked")
            if not requests_live_view(look_turn.get()[1]):
                return {"ok": False, "verified": False, "error": "Ask explicitly for live video first."}
            if state.camera_stopped:
                return {"ok": False, "verified": False, "error": "The camera was turned off in this conversation."}
            return await view_ref[0]()
        if name in {"capture_reachy_camera", "recall_reachy_look"} and viewing():
            return {"ok": True, "live_view": True, "text": _VIEW_ACTIVE}
        if name == "capture_reachy_camera" and state.natural_camera:
            # The model chose to look; the robot's own fenced one-frame look runs with the person's
            # words as the question. Only its bounded text answer returns; the frame never leaves.
            identifier, words = look_turn.get()
            if state.camera_stopped:
                return {"ok": False, "verified": False, "error": "The camera was turned off in this conversation."}
            # "Does it look better with this jacket?": the vision path may see the earlier look answer
            # so references keep their meaning; action planning never does.
            question = (
                f"{words} (Earlier look, for reference only: {state.last_look_text})"
                if state.last_look_text
                else words
            )
            try:
                seen = await robot_look_ref[0](identifier, question)
            except DelegationFailure:
                return {"ok": False, "verified": False, "error": _LOOK_TOOL_FAILED}
            if not current() or not await allowed(config):
                raise PermissionError("stale Live result")
            return {"ok": True, "fresh_frame": True, "text": seen.text}
        if name == "recall_reachy_look":
            # Bridge-only, tool-free follow-up from the earlier look; no new frame is taken.
            identifier, words = look_turn.get()
            if not (state.natural_camera and state.look_engaged) or state.camera_stopped:
                return {"ok": False, "verified": False, "error": "No earlier look is available."}
            try:
                seen = await robot_look_ref[0](identifier, words, follow_up=True)
            except DelegationFailure:
                return {"ok": False, "verified": False, "error": "The earlier look is no longer available."}
            if not current() or not await allowed(config):
                raise PermissionError("stale Live result")
            return {"ok": True, "from_earlier_look": True, "text": seen.text}
        # Without household approval a look keeps the rest of the session tool-free (legacy scope).
        if state.look_engaged and not state.natural_camera and name != "stop_reachy_camera":
            raise PermissionError("looking together is tool-free")
        async with robot_lock:
            result = await local.execute(name, arguments, deadline=deadline, current=current)
        if not current() or not await allowed(config):
            raise PermissionError("stale Live result")
        return result

    if local.names and answer_with_local is not None:
        backend = answer_with_local(config, local_execute)
    usage = {"seconds": 0, "video_seconds": 0}

    def session_config(*, opening: str = "", context: str = "", view: bool = False) -> dict[str, Any]:
        workspace = config.get("assistant_mode") == "workspace"
        history = transcript.recent() or voice["recent"]
        items = session_input(history if not workspace else [], context, opening)
        return {
            "model": voice["model"],
            "instructions": live_instructions(
                local=parallel,
                natural_camera=state.natural_camera,
                workspace=workspace,
                live_view=live_view and not view,
                viewing=view,
                voice_prompt=voice["voice_prompt"],
            ),
            "store": False,
            "audio": {"format": {"type": "audio/pcm", "rate": INPUT_SAMPLE_RATE}, "output": {"voice": voice["voice"]}},
            "delegation": {"type": "client"},
            "speech_eagerness": voice["speech_eagerness"],
            **({"input": items} if items else {}),
        }

    async def wait_started(connection) -> None:
        if isinstance(connection, RtcUpstream):
            # Over WebRTC other informational events may come before session.started.
            async with asyncio.timeout(started_timeout):
                while True:
                    message = await connection.receive()
                    kind = json.loads(message.data).get("type") if message.type == WSMsgType.TEXT else None
                    if kind == "session.started":
                        return
                    if kind in {None, "error", "session.closed"}:
                        raise _start_rejection(message, connection)
        started = await connection.receive(timeout=started_timeout)
        try:
            payload = json.loads(started.data) if started.type == WSMsgType.TEXT else {}
        except ValueError:
            payload = {}
        if not isinstance(payload, dict) or payload.get("type") != "session.started":
            raise _start_rejection(started, connection)

    facts, opening = await startup(config) if startup is not None else ("", "")
    async with ClientSession(timeout=ClientTimeout(total=None, connect=connect_timeout)) as http:
        async with http.ws_connect(
            upstream_url, headers={"Authorization": f"Bearer {key}"}, max_msg_size=_MAX_MESSAGE_BYTES, heartbeat=20
        ) as first_upstream:
            # Live view replaces this provider connection inside the same robot conversation.
            link = SimpleNamespace(upstream=first_upstream, ids=set(), ended=asyncio.Event())
            retired: set[asyncio.Task[None]] = set()

            async def send(payload: dict[str, object], *, to=None) -> bool:
                async with send_lock:
                    target = to or link.upstream
                    if state.closed.is_set() or target.closed:
                        return False
                    await target.send_json(payload)
                    return True

            await send(event("session.start", session=session_config(opening=opening, context=facts)))
            await wait_started(first_upstream)
            await client.send_json({"type": "session.started"})

            async def append(kind: str, delegation_id: str | None, content: str) -> bool:
                # A delegation belongs to the provider session that created it.
                known = delegation_id if delegation_id in link.ids else None
                if kind == "session.commentary.append":
                    chunks = speech_chunks(content, MAX_APPEND_BYTES)
                else:
                    chunks = [utf8_clip(content)]
                for chunk in chunks:
                    if not await send(event(kind, delegation_id=known, content=chunk)):
                        return False
                return bool(chunks)

            async def robot_look(identifier: str, question: str, *, follow_up: bool = False) -> DelegationResult:
                """Ask the robot for one fenced look; its text answer (or categorical failure) is the result."""
                future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
                state.look_waiters[identifier] = future
                # Once visual data can enter this cloud session, no subsequent delegation may
                # inherit project/home tools. Stop + a fresh wake is the deliberate exit.
                state.look_engaged = True
                try:
                    kind = "bridge.look_follow_up_request" if follow_up else "bridge.look_request"
                    await client.send_json(
                        {"type": kind, "delegation_id": identifier, "question": utf8_clip(question, 500)}
                    )
                    async with asyncio.timeout(state.look_timeout):
                        result = await future
                except TimeoutError as exc:
                    raise DelegationFailure("look_timeout", _LOOK_FAILED) from exc
                finally:
                    state.look_waiters.pop(identifier, None)
                text = result.get("text")
                if isinstance(text, str) and text.strip():
                    state.look_engaged = True
                    if not follow_up:
                        state.last_look_text = utf8_clip(" ".join(text.split()), 300)
                    return DelegationResult(utf8_clip(text, 1200), "answered")
                raise DelegationFailure("look_failed", _LOOK_FAILED)

            robot_look_ref.append(robot_look)

            def cancel_looks() -> None:
                # A pending look never answers after a control: its waiter is cancelled silently.
                for waiter in list(state.look_waiters.values()):
                    if not waiter.done():
                        waiter.cancel()

            async def rest_of_stop(since: int) -> bool:
                """True when a bare "Stop" turns out to be the start of "stop looking"."""
                clock = asyncio.get_running_loop().time
                began, words = clock(), transcript.user_words(since)
                deadline = began + STOP_HOLD_SECONDS
                state.stop_held = True
                try:
                    while not state.closed.is_set() and not client.closed:
                        heard = transcript.user_words(since)
                        if state.control_intent(heard) == "stop_looking" or stop_is_about_looking(heard):
                            transcript.consume(transcript.user_end_ms())
                            state.stop_done = clock()
                            return True
                        if heard != words:
                            words = heard
                            deadline = min(max(deadline, clock() + STOP_HOLD_MORE_SECONDS),
                                           began + STOP_HOLD_MAX_SECONDS)
                        remaining = deadline - clock()
                        if remaining <= 0:
                            return False
                        transcript.changed.clear()
                        try:
                            await asyncio.wait_for(transcript.changed.wait(), remaining)
                        except TimeoutError:
                            pass
                    return False
                finally:
                    state.stop_held = False

            async def control(identifier: str, action: str, since: int) -> None:
                """A direct spoken control from the person's own words; never queued behind a turn."""
                cancel_looks()
                watched = viewing() or state.view_opening
                if action == "stop" and (watched or state.look_engaged):
                    if watched:
                        await end_view_now()
                    if await rest_of_stop(since):
                        action = "stop_looking"
                if action == "stop":
                    await client.send_json({"type": "bridge.conversation_stop"})
                    state.closed.set()  # no late commentary, look, relisten or wake from this socket
                    return
                if action == "stop_looking":
                    just_ended = asyncio.get_running_loop().time() - state.view_asked_off < 10
                    if viewing() or state.view_opening or just_ended:
                        # Ends the live view only: a later "kijk mee" in this conversation may start again.
                        if viewing() or state.view_opening:
                            await view_ref[1]("asked")
                        await append("session.commentary.append", identifier, "I stopped looking; the camera is off.")
                        await client.send_json({"type": "bridge.delegation", "state": "answered"})
                        return
                    state.camera_stopped = True
                    if "stop_reachy_camera" not in local.names:
                        await append("session.commentary.append", identifier, _CONTROL_UNAVAILABLE)
                        await client.send_json({"type": "bridge.delegation", "state": "failed"})
                        return
                    name, arguments = "stop_reachy_camera", {}
                else:
                    if "set_reachy_power_mode" not in local.names:
                        await append("session.commentary.append", identifier, _CONTROL_UNAVAILABLE)
                        await client.send_json({"type": "bridge.delegation", "state": "failed"})
                        return
                    name, arguments = "set_reachy_power_mode", {"mode": action}
                await client.send_json({"type": "bridge.delegation", "state": "started"})

                def current() -> bool:
                    return not state.closed.is_set() and not client.closed

                try:
                    if not await allowed(config):
                        raise PermissionError("not allowed")
                    result = await local.execute(
                        name,
                        arguments,
                        deadline=asyncio.get_running_loop().time() + EVERYDAY_TURN_TIMEOUT_SECONDS,
                        current=current,
                    )
                except asyncio.CancelledError:
                    raise
                except PermissionError:
                    state.closed.set()
                    return
                except Exception as exc:
                    _LOGGER.warning("Live control failed (category=unexpected %s)", type(exc).__name__)
                    result = {"ok": False}
                if state.closed.is_set():
                    return
                if action in _CONTROL_MODES:
                    if result.get("verified") is True and result.get("mode") == action:
                        # Standby/Sleep already ended the robot's turn and folded it: say nothing late.
                        state.closed.set()
                        return
                    spoken = f"I could not switch to {_CONTROL_MODES[action]}. Nothing is confirmed."
                    outcome = "failed"
                elif result.get("ok") is True:
                    spoken, outcome = "Okay, I stopped looking. The camera stays off in this conversation.", "answered"
                else:
                    spoken, outcome = "I could not confirm the camera stopped. Nothing is confirmed.", "failed"
                await append("session.commentary.append", identifier, spoken)
                await client.send_json({"type": "bridge.delegation", "state": outcome})

            async def direct_action(identifier: str, turn: LiveTurn, name: str, arguments: dict) -> None:
                await client.send_json({"type": "bridge.delegation", "state": "started"})

                def current() -> bool:
                    return turn.current() and not client.closed

                try:
                    if not await allowed(config):
                        raise PermissionError("not allowed")
                    async with robot_lock:
                        result = await local.execute(
                            name,
                            dict(arguments),
                            deadline=asyncio.get_running_loop().time() + EVERYDAY_TURN_TIMEOUT_SECONDS,
                            current=current,
                        )
                except asyncio.CancelledError:
                    raise
                except PermissionError:
                    state.closed.set()
                    return
                except Exception as exc:
                    _LOGGER.warning("Live direct action failed (category=unexpected %s)", type(exc).__name__)
                    result = {"ok": False}
                if state.closed.is_set() or not current():
                    return
                done = result.get("ok") is True
                spoken = _ACTION_DONE.get(name, "Okay.") if done else _ACTION_FAILED
                if not done and name in {"start_reachy_radio", "stop_reachy_radio"} and result.get("error"):
                    spoken += " Reason: " + " ".join(str(result["error"]).split())[:160]
                await append("session.commentary.append", identifier, spoken)
                await client.send_json({"type": "bridge.delegation", "state": "answered" if done else "failed"})

            async def delegate(identifier: str, offset_ms: int, turn: LiveTurn) -> None:
                try:
                    await run_turn(identifier, offset_ms, turn)
                finally:
                    turn.settle()
                    if turn in state.turns:
                        state.turns.remove(turn)

            async def superseded(identifier: str, note: str) -> None:
                await append("session.thinking.append", identifier, note)
                await client.send_json({"type": "bridge.delegation", "state": "superseded"})

            async def end_view_now() -> None:
                if viewing() or state.view_opening:
                    state.view_asked_off = asyncio.get_running_loop().time()
                    await view_ref[1]("asked")

            async def run_turn(identifier: str, offset_ms: int, turn: LiveTurn) -> None:
                await wait_for_transcript(transcript, offset_ms, transcript_grace)
                since = transcript.consumed_ms
                text, context = transcript.request(offset_ms)
                if state.stop_held or (not text and asyncio.get_running_loop().time() - state.stop_done < 3):
                    turn.settle()
                    await superseded(identifier, "This belongs to the stop request that is already being handled.")
                    return
                transcript.consume(offset_ms)
                turn.text, turn.offset_ms = text, offset_ms
                carry_over = voice["recent"] and not state.look_engaged and config.get("recent_visual") is not True
                if not context and carry_over:
                    # "Turn it off again" just after a new wake: earlier words are context, never the request.
                    context = "\n".join(f"{role}: {line}" for role, line in voice["recent"][-4:])[-1200:]
                action = None
                if text and not state.closed.is_set():
                    # A pause inside "Stop. Looking" is written as a full stop, not a new sentence.
                    action = state.control_intent(text) or state.control_intent(unpunctuated(text))
                if action is not None:
                    # Before the backend slots and any visual routing: Stop is never delayed by a look.
                    turn.settle()
                    await control(identifier, action, since)
                    return
                direct = state.action_intent(text) if text and local.names else None
                if direct is not None and direct[0] in local.names and (
                    state.look_engaged or direct[0] in {
                        "set_reachy_radio_dance", "start_reachy_radio", "stop_reachy_radio"
                    }
                ):
                    # After a look, a short direct command in the person's own words runs as said,
                    # without any model planning; the robot re-checks it against its own transcript.
                    turn.settle()
                    await direct_action(identifier, turn, *direct)
                    return
                async with slots:
                    if state.closed.is_set():
                        return
                    if turn.superseded:
                        await superseded(identifier, "Superseded by a newer request; not executed.")
                        return
                    if not text:
                        if turn.pending_texts():
                            # One sentence can produce two delegations; its words are already being handled.
                            await superseded(identifier, "Already being handled with the earlier request.")
                            return
                        await append(
                            "session.commentary.append",
                            identifier,
                            "I didn't catch the request completely. Ask the user to repeat it.",
                        )
                        await client.send_json({"type": "bridge.delegation", "state": "clarify"})
                        return
                    await client.send_json({"type": "bridge.delegation", "state": "started"})
                    outcome = "answered"
                    try:
                        if not await allowed(config):
                            raise PermissionError("not allowed")
                        tokens = [
                            (active_turn, active_turn.set(
                                (turn, asyncio.get_running_loop().time() + EVERYDAY_TURN_TIMEOUT_SECONDS)
                            )),
                            (_TURN_CURRENT, _TURN_CURRENT.set(lambda: turn.current() and not client.closed)),
                            (_TURN, _TURN.set(turn if parallel else None)),
                            (look_turn, look_turn.set((identifier, text))),
                            (_LOOK_RECALL, _LOOK_RECALL.set(
                                state.natural_camera and state.look_engaged and not state.camera_stopped
                                and not viewing()
                            )),
                        ]
                        try:
                            if viewing() and state.look_request(text, engaged=False):
                                await append("session.thinking.append", identifier, _VIEW_ACTIVE)
                                await client.send_json({"type": "bridge.delegation", "state": "answered"})
                                return
                            if not state.camera_stopped and state.look_request(text, engaged=state.look_engaged):
                                turn.settle()
                                reply = await robot_look(identifier, text)
                            elif state.look_engaged and not state.natural_camera:
                                reply = await robot_look(identifier, text, follow_up=True)
                            elif parallel:
                                # After a look, earlier context can carry image-derived text: the model
                                # then sees only the person's current words plus a fixed note, so images
                                # authorize nothing; the vision path keeps the reference meaning.
                                hint = "" if state.camera_stopped or viewing() else _EARLIER_LOOK_HINT
                                earlier = (hint if state.natural_camera else "") if state.look_engaged else context
                                async with asyncio.timeout(EVERYDAY_TURN_TIMEOUT_SECONDS):
                                    reply = await backend(text, earlier)
                            else:
                                # Legacy and Workspace retain their existing backend budgets.
                                reply = await backend(text, context)
                        finally:
                            for variable, token in reversed(tokens):
                                variable.reset(token)
                        if not await allowed(config):
                            raise PermissionError("not allowed")
                        if isinstance(reply, DelegationResult):
                            result = reply.text
                            outcome = reply.state if reply.state in {"answered", "not_ready", "failed"} else "failed"
                        else:
                            result = str(reply)
                    except asyncio.CancelledError:
                        raise
                    except PermissionError:
                        if turn.superseded and not state.closed.is_set():
                            await superseded(identifier, "Replaced by the person's correction; not completed.")
                            return
                        state.closed.set()
                        return
                    except DelegationFailure as exc:
                        category = exc.category if set(exc.category) <= _CATEGORY else "unknown"
                        _LOGGER.warning("Live delegation failed (category=%s)", category[:48])
                        result, outcome = exc.spoken, "failed"
                    except Exception as exc:
                        if turn.superseded and not state.closed.is_set():
                            # Its own fence refused late work after a correction: expected, not a failure.
                            await superseded(identifier, "Replaced by the person's correction; not completed.")
                            return
                        # Never log exception text/body/URL; only bounded HTTP status
                        # metadata may accompany the class name.
                        status = getattr(exc, "http_status", None)
                        if type(status) is int and 100 <= status <= 599:
                            _LOGGER.warning(
                                "Live delegation failed (category=provider_http status=%d %s)",
                                status, type(exc).__name__,
                            )
                        else:
                            _LOGGER.warning("Live delegation failed (category=unexpected %s)", type(exc).__name__)
                        result, outcome = _UNVERIFIED, "failed"
                    if state.closed.is_set():
                        return  # late result after Stop/privacy: never revive speech
                    if turn.superseded:
                        await superseded(identifier, "Result for a superseded request: " + result)
                        return
                    delivered = await append("session.commentary.append", identifier, result)
                    if delivered and outcome == "answered":
                        turn.publish_plan()
                    # Only a verified backend reply is "answered"; setup and failure are reported as such.
                    await client.send_json({"type": "bridge.delegation", "state": outcome})

            async def stop_view(reason: str) -> dict[str, Any]:
                """End the live view at once; the conversation continues with sound only."""
                was_on = viewing()
                state.view_until, state.view_opening = 0.0, False
                hide = getattr(link.upstream, "hide", None)
                if callable(hide):
                    hide()
                if not client.closed:
                    await client.send_json({"type": "bridge.live_view", "state": "ended", "reason": reason})
                if was_on:
                    await append("session.instructions.append", None, VIEW_OFF)
                    if reason in _VIEW_ENDED:
                        await append("session.commentary.append", None, _VIEW_ENDED[reason])
                return {"ok": True, "live_view": False, "text": "Live view has stopped; the camera is off."}

            async def start_view() -> dict[str, Any]:
                """Move this conversation to a WebRTC session that receives the robot's camera."""
                refused = {"ok": False, "verified": False}
                if not live_view:
                    return {**refused, "error": "Live view is not enabled for this household."}
                if viewing() or state.view_opening:
                    return {"ok": True, "live_view": True, "text": "Live view is already on."}
                budget.require()
                state.view_opening = True
                fresh = None
                try:
                    # The robot's own permission, privacy and Kids checks come first.
                    async with robot_lock:
                        admitted = await local.execute(
                            "start_reachy_live_view", {},
                            deadline=asyncio.get_running_loop().time() + 10,
                            current=lambda: state.view_opening and not state.closed.is_set() and not client.closed,
                        )
                    if admitted.get("ok") is not True:
                        state.view_opening = False
                        return {**refused, "error": str(admitted.get("error") or "Live view was refused.")[:200]}
                    if isinstance(link.upstream, RtcUpstream):
                        await append("session.instructions.append", None, VIEW_ON)
                        if not state.view_opening or state.closed.is_set():  # stopped while reopening
                            await append("session.instructions.append", None, VIEW_OFF)
                            raise PermissionError("live view was stopped")
                    else:
                        fresh = RtcUpstream(http, key, webrtc_url)
                        await fresh.start(session_config(view=True, context=facts))
                        await wait_started(fresh)
                        if not state.view_opening or state.closed.is_set():
                            raise PermissionError("live view was stopped")
                        previous, link.upstream, link.ids = link.upstream, fresh, set()
                        fresh = None
                        transcript.rebase()
                        carry.pending = b""
                        read(link.upstream)
                        closing = asyncio.create_task(retire(previous))
                        retired.add(closing)
                        closing.add_done_callback(retired.discard)
                except Exception as exc:
                    if fresh is not None:
                        await fresh.close()
                    _LOGGER.warning("Live view could not start (category=%s)", _failure(exc)[0])
                    if not state.closed.is_set():
                        await stop_view("failed")
                    if isinstance(exc, PermissionError) and state.closed.is_set():
                        raise
                    return {**refused, "error": "Live view could not start. The camera is off."}
                state.view_opening = False
                state.look_engaged = True  # image-derived words never reach action planning
                state.view_until = asyncio.get_running_loop().time() + LIVE_VIEW_SECONDS
                await client.send_json({"type": "bridge.live_view", "state": "started", "seconds": LIVE_VIEW_SECONDS})
                return {
                    "ok": True, "live_view": True,
                    "text": "Live view is on for at most ten minutes. Say in one short sentence that you are looking "
                    "along, in the person's language.",
                }

            view_ref.extend([start_view, stop_view])

            async def deliver(text: str) -> bool:
                """Speak one finished background result in this conversation."""
                if state.closed.is_set() or client.closed or not await allowed(config):
                    return False
                await append("session.commentary.append", None, text)
                return not state.closed.is_set()

            async def retire(connection) -> None:
                """Close a replaced provider session; its reader keeps collecting final usage."""
                try:
                    await connection.send_json(event("session.close"))
                    await asyncio.sleep(CLOSE_GRACE_SECONDS)
                except (ConnectionError, RuntimeError):
                    pass
                finally:
                    await connection.close()

            def read(connection) -> None:
                task = asyncio.create_task(receive_provider(connection))
                tasks.add(task)
                task.add_done_callback(tasks.discard)

            async def receive_provider(connection) -> None:
                counted = {"seconds": 0, "video_seconds": 0}
                began = asyncio.get_running_loop().time()
                try:
                    async for message in connection:
                        if message.type != WSMsgType.TEXT:
                            return
                        payload = json.loads(message.data)
                        if not isinstance(payload, dict):
                            continue
                        kind = payload.get("type")
                        snapshot = payload.get("usage")
                        if kind in {"session.usage.updated", "session.closed"} and isinstance(snapshot, dict):
                            # Cumulative snapshots, never increments.
                            for name in counted:
                                value = snapshot.get(name)
                                if type(value) in {int, float} and value >= counted[name]:
                                    counted[name] = value
                        if connection is not link.upstream:
                            if kind == "session.closed":
                                return
                            continue  # a replaced session may finish, but never speaks or acts
                        if kind == "session.closed":
                            return
                        await provider_event(kind, payload)
                except (ValueError, ConnectionError) as exc:
                    _LOGGER.warning("Live provider stream ended (%s)", type(exc).__name__)
                finally:
                    if not counted["seconds"]:
                        counted["seconds"] = asyncio.get_running_loop().time() - began
                    for name, value in counted.items():
                        usage[name] += value
                    if connection is link.upstream:
                        link.ended.set()

            async def provider_event(kind: object, payload: dict[str, Any]) -> None:
                transcript.observe(payload)
                if (viewing() or state.view_opening) and str(kind).endswith("_transcript.delta"):
                    # Never keep watching after being asked to stop, or after saying so, even when GPT-Live
                    # answers by itself instead of handing the request over.
                    role, words = (transcript.recent(1) or [("", "")])[0]
                    if (says_it_stopped_looking(words) if role == "assistant"
                            else state.control_intent(unpunctuated(words)) == "stop_looking"):
                        await end_view_now()
                if kind == "session.delegation.created":
                    delegation = payload.get("delegation") or {}
                    identifier = delegation.get("id") if isinstance(delegation, dict) else None
                    nested = delegation.get("offset_ms") if isinstance(delegation, dict) else None
                    offset = payload.get("offset_ms", nested)
                    if (
                        not isinstance(identifier, str)
                        or not identifier
                        or identifier in state.seen
                        or delegation.get("target") != "client"
                        or type(offset) is not int
                    ):
                        return
                    state.seen.add(identifier)
                    link.ids.add(identifier)
                    state.delegations += 1
                    if state.delegations > MAX_DELEGATIONS:
                        await append(
                            "session.commentary.append",
                            identifier,
                            "The task limit for this conversation is reached. Nothing was done.",
                        )
                        return
                    state.revision += 1
                    turn = LiveTurn(state, state.revision)
                    if not parallel:
                        for older in state.turns:  # one at a time: a newer request replaces an unanswered one
                            older.superseded = True
                    state.turns.append(turn)
                    task = asyncio.create_task(delegate(identifier, offset + transcript.base_ms, turn))
                    tasks.add(task)
                    task.add_done_callback(tasks.discard)
                elif kind == "session.output_audio.delta":
                    raw = payload.get("delta", payload.get("audio"))
                    try:
                        pcm = carry.push(base64.b64decode(str(raw or ""), validate=True))
                    except (binascii.Error, ValueError):
                        return
                    if pcm:
                        await client.send_json({"type": kind, "delta": base64.b64encode(pcm).decode("ascii")})
                elif kind in _FORWARDED:
                    await client.send_json(
                        {k: payload[k] for k in ("type", "delta", "start_ms", "end_ms") if k in payload}
                    )
                elif kind == "error":
                    error = payload.get("error") if isinstance(payload.get("error"), dict) else {}
                    _LOGGER.warning("Live provider error (%s)", str(error.get("code") or "unknown")[:60])
                    await client.send_json({"type": "bridge.warning", "error": "Live reported an error"})

            async def receive_client() -> None:
                async for message in client:
                    if message.type != WSMsgType.TEXT:
                        return
                    payload = json.loads(message.data)
                    kind = payload.get("type") if isinstance(payload, dict) else None
                    if kind == "session.close":
                        return
                    if kind == "client.look_result":
                        identifier = payload.get("delegation_id")
                        waiter = state.look_waiters.get(identifier) if isinstance(identifier, str) else None
                        if waiter is not None and not waiter.done():
                            waiter.set_result({"text": payload.get("text"), "error": payload.get("error")})
                        continue  # unknown or late results are dropped, never spoken
                    if kind == "client.video_frame":
                        show = getattr(link.upstream, "show", None)
                        encoded = payload.get("jpeg")
                        if viewing() and callable(show) and isinstance(encoded, str):
                            try:
                                raw = base64.b64decode(encoded, validate=True)
                                if 0 < len(raw) <= MAX_JPEG_BYTES:
                                    show(raw)
                            except Exception as exc:  # one undecodable frame must not end the conversation
                                _LOGGER.debug("Dropped a camera frame (%s)", type(exc).__name__)
                        continue  # frames outside an active live view are discarded unseen
                    if kind == "client.live_view_start":
                        starting = asyncio.create_task(open_requested_view())
                        tasks.add(starting)
                        starting.add_done_callback(tasks.discard)
                        continue
                    if kind == "client.live_view_stopped":
                        if viewing() or state.view_opening:
                            await stop_view("camera" if payload.get("reason") == "camera" else "button")
                        continue
                    if kind == "everyday.tool_result":
                        if state.closed.is_set() or not await allowed(config):
                            raise PermissionError("stale Live result")
                        call_id = payload.get("call_id")
                        late = local.pending.get(call_id) if isinstance(call_id, str) else None
                        if late is not None and not late.done() and not local.current_checks[call_id]():
                            late.set_result({})  # a corrected request: its own fence refuses this result
                            continue
                        local.receive(payload)
                        continue  # robot RPC results never go to the speech provider
                    if kind != "session.input_audio.append" or not isinstance(payload.get("audio"), str):
                        raise ValueError("unsupported Live client event")
                    try:
                        raw = base64.b64decode(payload["audio"], validate=True)
                    except (binascii.Error, ValueError):
                        continue
                    if not raw or len(raw) > MAX_INPUT_AUDIO_BYTES or len(raw) % 2:
                        continue  # robot frames are whole PCM16 samples; drop malformed chunks
                    transcript.input_samples += len(raw) // 2
                    await send({"type": kind, "audio": payload["audio"]})

            async def boundary() -> None:
                deadline = asyncio.get_running_loop().time() + timeout
                while not state.closed.is_set():
                    now = asyncio.get_running_loop().time()
                    if viewing():
                        if now >= state.view_until:
                            await stop_view("time")
                        # The view has its own limit; leave time to finish the conversation after it.
                        deadline = max(deadline, now + 60)
                    if now >= deadline or not await allowed(config):
                        return
                    await asyncio.sleep(0.1)

            async def provider_ended() -> None:
                await link.ended.wait()

            async def open_requested_view() -> None:
                try:
                    result = await start_view()
                except (BudgetExceeded, PermissionError):
                    result = {"ok": False, "error": "Live view could not start. The camera is off."}
                await append("session.commentary.append", None, str(result.get("text") or result.get("error")))

            read(first_upstream)
            unregister = register(deliver) if register is not None else None
            if config.get("live_view_start") is True:
                opener = asyncio.create_task(open_requested_view())
                tasks.add(opener)
                opener.add_done_callback(tasks.discard)
            pumps = [asyncio.create_task(fn()) for fn in (provider_ended, receive_client, boundary)]
            try:
                await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
            finally:
                if unregister is not None:
                    unregister()
                state.closed.set()  # reject late delegation callbacks before cloud close
                state.view_until = 0.0
                hide = getattr(link.upstream, "hide", None)
                if callable(hide):
                    hide()  # no frame leaves after the conversation ends
                local.close()
                for task in tasks | set(pumps) | retired:
                    task.cancel()
                await asyncio.gather(*tasks, *pumps, *retired, return_exceptions=True)
                final = await _finalize(link.upstream, client)
                if link.upstream is not first_upstream:
                    await link.upstream.close()
                # The reader already counted the last snapshot; the close receipt may add a little.
                budget.add_live(
                    seconds=max(usage["seconds"], final.get("seconds", 0)),
                    video_seconds=max(usage["video_seconds"], final.get("video_seconds", 0)),
                )


async def _finalize(upstream, client) -> dict[str, int]:
    """Graceful, bounded cloud close; returns the provider's final usage when it was confirmed."""
    if upstream.closed:
        return {}
    try:
        await upstream.send_json(event("session.close"))
        async with asyncio.timeout(CLOSE_GRACE_SECONDS):
            while True:
                message = await upstream.receive()
                if message.type != WSMsgType.TEXT:
                    return {}
                payload = json.loads(message.data)
                if isinstance(payload, dict) and payload.get("type") == "session.closed":
                    usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
                    numbers = {k: v for k, v in usage.items() if type(v) is int}
                    _LOGGER.info("Live session closed; usage %s", numbers)
                    if not client.closed:
                        await client.send_json({"type": "session.closed"})
                    return numbers
    except (TimeoutError, ConnectionError, RuntimeError) as exc:
        _LOGGER.info("Live close was not confirmed (%s)", type(exc).__name__)
    return {}
