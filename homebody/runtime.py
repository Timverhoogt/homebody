"""Wake-to-speech runtime for Homebody."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path

import numpy as np

from .agent_audit import AgentAuditLog
from .agent_session import AgentSessionMixin
from .announcements import Announcement as Announcement  # re-exported for existing imports
from .announcements import AnnouncementsMixin
from .audio import (
    NoiseFloor,
    mono_float32,
    resample_linear,
)
from .companion import CompanionMixin
from .config import AppConfig, load_config
from .everyday_runtime import EverydayRuntimeMixin
from .hermes_client import HermesBridgeClient
from .home_assistant import HermesHomeAssistantProvider, HomeAssistantBridge
from .kids_acknowledgements import output_quarantined
from .kids_runtime import KidsModeMixin
from .live_presence import RecentConversation
from .live_reports import LiveReportsMixin
from .live_view import LiveViewMixin
from .manual_control import ManualControlMixin
from .motion import VoiceMotion
from .playback_gate import PlaybackGate
from .power import PowerMixin, wake_with_backend_recovery
from .presence import PresenceObservation
from .proactive import ProactiveMixin
from .realtime_client import RealtimeBridgeSession
from .robot_tools import (
    ReachyRobotActions,
)
from .safety_gate import (
    ROBOT_ACTION_POLICY,
    SafetyGate,
)
from .show_and_tell_runtime import ShowAndTellMixin
from .vision_runtime import VisionMixin
from .vision_runtime import doa_yaw_degrees as doa_yaw_degrees  # re-exported for existing imports
from .voice_ha import HomeAssistantVoiceMixin
from .voice_live import LiveVoiceMixin
from .voice_pipeline import PipelineVoiceMixin
from .voice_realtime import (  # re-exported for existing imports
    PowerModeToolCall as PowerModeToolCall,
)
from .voice_realtime import (
    RealtimePlayback as RealtimePlayback,
)
from .voice_realtime import RealtimeVoiceMixin
from .voice_realtime import (
    completed_camera_call_id as completed_camera_call_id,
)
from .voice_realtime import (
    completed_power_mode_call as completed_power_mode_call,
)
from .voice_realtime import (
    realtime_audio_item_id as realtime_audio_item_id,
)
from .voice_realtime import (
    realtime_response_id as realtime_response_id,
)
from .voice_timing import VoiceTimings
from .voice_workspace import VoiceWorkspace, VoiceWorkspaceMixin
from .wakeword import WAKE_PROMPT as _WAKE_PROMPT
from .wakeword import HeyHermesSpotter, ensure_kws_model

_LOGGER = logging.getLogger(__name__)
# A failed voice turn stops suppressing proactive behaviour after this long back at wake.
_TURN_ERROR_GRACE_SECONDS = 60.0
_WAKE_PHRASES_TEXT = "Hey Homebody · Hey Hermes · Okay Nabu · Hey Reachy"


@dataclass(slots=True)
class RuntimeStatus:
    state: str = "starting"
    detail: str = ""
    wake_word: str = _WAKE_PHRASES_TEXT
    transcript: str = ""
    response_preview: str = ""
    last_error: str = ""
    bridge_healthy: bool = False
    model_ready: bool = False
    turns_completed: int = 0
    stt_provider: str = ""
    # Categorical, server-derived: "local" only when the bridge confirmed Hermes-host STT.
    stt_locality: str = "unknown"
    # Categorical robot|host|cloud|unknown; verified only by this turn's actual receipt.
    stt_processing_location: str = "unknown"
    stt_processing_verified: bool = False
    tts_provider: str = ""
    audio_rms: float = 0.0
    audio_peak: float = 0.0
    audio_frames_processed: int = 0
    power_mode: str = "standby"
    meeting_seconds_remaining: int = 0
    interruptions: int = 0
    camera_captures: int = 0
    camera_last_error: str = ""
    local_vision_answers: int = 0
    local_vision_last_latency_ms: int = 0
    local_vision_last_error: str = ""
    face_tracking_active: bool = False
    # "off", "requested" (command sent; the daemon owns tracking and its health is not observable here)
    # or "command_failed". Never "running": a sent command does not prove the daemon tracker works.
    face_tracking_state: str = "off"
    # Offline check of the pinned face model in this app user's HF cache (the daemon's may differ).
    face_model_app_cache: str = "unchecked"
    doa_angle_degrees: float | None = None
    gesture_detection_active: bool = False
    gesture_detected: str = "none"
    gesture_confidence: float = 0.0
    gesture_frames_processed: int = 0
    gesture_reactions: int = 0
    gesture_last_action: str = ""
    gesture_last_error: str = ""
    gesture_accelerator: str = ""
    robot_actions: int = 0
    last_robot_action: str = ""
    robot_action_last_error: str = ""
    announcement_busy: bool = False
    announcement_queue_depth: int = 0
    announcement_current_preview: str = ""
    announcement_last_text: str = ""
    announcement_last_error: str = ""
    announcement_provider: str = ""
    announcements_completed: int = 0


class _RuntimeSafetyProbe:
    """Read the runtime state that safety rules need, each value under its own existing lock."""

    def __init__(self, runtime: HermesVoiceRuntime) -> None:
        self._runtime = runtime

    def runtime_ready(self) -> bool:
        runtime = self._runtime
        return not runtime.stop_event.is_set() and runtime._control_ready.is_set() and runtime._audio_ready

    def power_mode(self) -> str:
        return self._runtime._effective_power_mode()

    def privacy_requested(self) -> bool:
        return self._runtime._privacy_requested.is_set()

    def motors_confirmed(self) -> bool:
        return self._runtime._motors_enabled is True

    def kids_engaged(self) -> bool:
        runtime = self._runtime
        with runtime._kids_lock:
            return runtime._kids_active or runtime._kids_locked

    def kids_session_active(self) -> bool:
        runtime = self._runtime
        with runtime._kids_lock:
            return runtime._kids_active

    def agent_profile_active(self) -> bool:
        runtime = self._runtime
        with runtime._agent_lock:
            return runtime._capability_profile == "agent"

    def camera_control_active(self) -> bool:
        runtime = self._runtime
        with runtime._camera_control_lock:
            return runtime._camera_control_session_live_locked()

    def announcement_active(self) -> bool:
        return self._runtime._announcement_active.is_set()

    def voice_activity_busy(self) -> bool:
        return self._runtime._voice_activity_lock.locked()

    def status(self) -> tuple[str, str]:
        runtime = self._runtime
        with runtime._status_lock:
            return runtime._status.state, runtime._status.last_error

    def face_tracking_active(self) -> bool:
        return self._runtime._face_tracking_active

    def actions_ready(self) -> bool:
        return self._runtime._actions is not None

    def robot_busy(self) -> bool:
        actions = self._runtime._actions
        return actions is not None and bool(actions.busy or actions.pending_count)


class HermesVoiceRuntime(
    EverydayRuntimeMixin,
    KidsModeMixin,
    ShowAndTellMixin,
    AnnouncementsMixin,
    ManualControlMixin,
    CompanionMixin,
    ProactiveMixin,
    AgentSessionMixin,
    VoiceWorkspaceMixin,
    VisionMixin,
    HomeAssistantVoiceMixin,
    RealtimeVoiceMixin,
    LiveVoiceMixin,
    LiveViewMixin,
    LiveReportsMixin,
    PipelineVoiceMixin,
    PowerMixin,
):
    """Own microphone capture and serialize voice turns through Hermes."""

    def __init__(
        self,
        robot: object,
        stop_event: threading.Event,
        *,
        config_loader: Callable[[], AppConfig] = load_config,
        assets_directory: Path | None = None,
        agent_audit: AgentAuditLog | None = None,
        preferences_path: Path | None = None,
    ) -> None:
        # Learned initiative preferences persist only when the app supplies a path; tests and
        # tooling keep them in memory.
        self._preferences_path = preferences_path
        self.robot = robot
        self._playback = PlaybackGate(lambda: self.robot.media)
        self.stop_event = stop_event
        self.config_loader = config_loader
        self.assets = assets_directory or Path(__file__).resolve().parent / "assets"
        self._agent_audit = agent_audit
        self._status = RuntimeStatus()
        self._status_lock = threading.RLock()
        self._turn_error: tuple[str, float] | None = None
        self._noise = NoiseFloor()
        self._sample_rate = 16000
        self._output_sample_rate = 48000
        self._motion: VoiceMotion | None = None
        self._actions: ReachyRobotActions | None = None
        self._spotter: HeyHermesSpotter | None = None
        self._last_wake_at = 0.0
        self._button_wake_deadline = 0.0
        self._automatic_wake: tuple[int, float, threading.Event] | None = None
        self._taken_wake: tuple[int, float, threading.Event] | None = None
        self._init_power_state()
        self._motor_transition_lock = threading.RLock()
        self._privacy_requested = threading.Event()
        self._conversation_stop_requested = threading.Event()
        # Every stop request advances this generation. A wake-started turn records it, so a
        # later "awake" transition that clears the event can never resume a stopped turn.
        self._conversation_stop_generation = 0
        self._update_stop_generation = 0
        self._update_fold_thread = None
        self._turn_stop_generation = 0
        # Stop generation of the wake turn currently running with confirmed, unfolded torque.
        self._voice_turn_awake_generation: int | None = None
        self._robot_stt = None  # owned on-robot ASR client, created on the first robot-routed turn
        self._conversation_stop_generation_lock = threading.Lock()
        self._init_vision_state()
        self._init_manual_control_state()
        self._recording = False
        self._playback_stopped_for_privacy = False
        self._voice_activity_lock = threading.Lock()
        self._init_announcement_state()
        self._voice_activity_generation = 0
        self._init_proactive_state()
        self._init_companion_state()
        self._audio_ready = False
        self._runtime_started = False
        self._control_ready = threading.Event()
        self._home_assistant_bridge: HomeAssistantBridge | None = None
        self._home_assistant_error = ""
        self._init_kids_state()
        self._init_show_tell_state()
        self._safety_gate = SafetyGate(_RuntimeSafetyProbe(self))
        self._init_agent_session_state()
        self._voice_workspace = VoiceWorkspace()
        self._voice_timings = VoiceTimings()
        self._init_everyday_state()
        self._init_live_view_state()
        self._init_live_reports_state()
        self._recent_conversation = RecentConversation()
        from .speaker_volume import SpeakerVolume

        self._speaker = SpeakerVolume()

    def speaker_volume(self) -> dict[str, object]:
        with self._motor_transition_lock, self._kids_lock:
            self._require_speaker_access()
            return self._speaker.read()

    def _require_speaker_access(self, *, agent: bool = False) -> None:
        if self.stop_event.is_set():
            raise RuntimeError("Reachy is stopping; speaker controls are unavailable")
        if not self.control_ready:
            raise RuntimeError("Reachy is still starting up")
        if self._kids_active or self._kids_locked:
            raise RuntimeError("Speaker controls are unavailable during a supervised child session")
        if agent and (self.privacy_active() or self._effective_power_mode() in {"meeting", "sleep"}):
            raise RuntimeError("Reachy is private or in Meeting/Sleep; agent speaker changes are unavailable")

    def set_speaker_volume(
        self,
        *,
        volume: int | None = None,
        muted: bool | None = None,
        agent: bool = False,
    ) -> dict[str, object]:
        # Serialize with Kids/power/update admission. This only touches the playback
        # mixer: it never starts media, a voice turn, a test sound or a motor transition.
        with self._motor_transition_lock, self._kids_lock:
            self._require_speaker_access(agent=agent)
            return self._speaker.set(volume=volume, muted=muted)

    def _publish_stop(self, *, physical: bool = False) -> int:
        """Publish cancellation before waiting for Kids, motion or any teardown."""
        with self._conversation_stop_generation_lock:
            self._conversation_stop_generation += 1
            # The install's own Standby transition tears down voice. A Stop from any
            # other thread still invalidates the pending install, even mid-fold.
            if physical or getattr(self, "_update_fold_thread", None) is not threading.current_thread():
                self._update_stop_generation = self._conversation_stop_generation
            self._button_wake_deadline = 0.0
            self._automatic_wake = None
            self._conversation_stop_requested.set()
            return self._conversation_stop_generation

    def _request_conversation_stop(self) -> int:
        """Stop the current voice turn; only a newly accepted wake may start another."""
        generation = self._publish_stop()
        recent = getattr(self, "_recent_conversation", None)
        if recent is not None:  # Stop, privacy, Kids, power and profile changes also forget and stop looking
            recent.clear()
            self.stop_live_view()
            with self._report_lock:
                self._pending_report = ("", 0.0)
        self._stop_face_follow()  # the lease bound the old generation, so nothing can resume it
        teardown = getattr(self, "_companion_teardown", None)
        if callable(teardown):
            # Stop/privacy/power/Kids/profile all pass here: held look/offer callbacks bound to older
            # generations are rejected and private look/offer text leaves RAM.
            teardown("stop")
        show_tell_stop = getattr(self, "_show_tell_stop_requested", None)
        if callable(show_tell_stop):
            show_tell_stop()  # clears Show and Tell work/context; never the Owner's saved setting
        if hasattr(self, "_everyday_lock"):
            self._revoke_everyday_actions()
        client = getattr(self, "_robot_stt", None)
        cancel = getattr(client, "cancel", None)
        if callable(cancel):
            cancel(release=self._privacy_requested.is_set())
        return generation

    def _accept_wake_turn(self, ticket=None) -> bool:
        """Begin a new wake-started turn that earlier stop requests no longer cancel."""
        with self._conversation_stop_generation_lock:
            if ticket is not None and not self._automatic_wake_current(ticket):
                return False
            self._conversation_stop_requested.clear()
            self._turn_stop_generation = self._conversation_stop_generation
            return True

    def _turn_stop_requested(self) -> bool:
        """Return whether the wake-started turn was stopped, even if the event was cleared since."""
        if self._conversation_stop_requested.is_set():
            return True
        with self._conversation_stop_generation_lock:
            generation = getattr(self, "_typed_stop_generation", None)
            if generation is None:
                generation = self._turn_stop_generation
            return generation != self._conversation_stop_generation

    def _standby_wake_turn_awake(self) -> bool:
        """An admitted Standby wake turn is physically Awake: torque confirmed, head unfolded.

        Bound to that turn's stop generation, so any Stop/End/privacy/power change ends it at once.
        Never true while idle, folded, unconfirmed or stopped; it changes no power transition.
        """
        generation = self._voice_turn_awake_generation
        if (
            generation is None
            or self._motors_enabled is not True
            or self._head_safely_folded
            or self.stop_event.is_set()
            or self._privacy_requested.is_set()
        ):
            return False
        with self._conversation_stop_generation_lock:
            return generation == self._conversation_stop_generation

    def privacy_active(self) -> bool:
        """True while privacy mode holds the microphone and camera off (read by agent access)."""
        return self._privacy_requested.is_set()

    def status(self) -> dict[str, object]:
        with self._status_lock:
            payload = asdict(self._status)
        # Browser status is a low-trust polling surface. Conversation bodies
        # never belong in it, even briefly while a turn is in flight.
        payload.pop("transcript", None)
        payload.pop("response_preview", None)
        payload["robot_action_busy"] = bool(self._actions and self._actions.pending_count)
        payload["motors_enabled"] = self._motors_enabled
        payload["head_safely_folded"] = self._head_safely_folded
        with self._camera_control_lock:
            payload["camera_control_active"] = self._camera_control_session_live_locked()
        payload["announcement_queue_depth"] = self._announcement_queue.qsize()
        if self._home_assistant_bridge is not None:
            payload["home_assistant"] = self._home_assistant_bridge.status()
        else:
            payload["home_assistant"] = {
                "enabled": bool(self.config_loader().home_assistant_enabled),
                "ready": False,
                "connected": False,
                "error": self._home_assistant_error,
            }
        config = self.config_loader()
        payload["presence"] = self._presence.public_status(enabled=config.proactive_presence_enabled)
        initiative_status = self._initiative.public_status(self._initiative_settings(config))
        initiative_status["speech_enabled"] = bool(
            config.initiative_policy_enabled and config.contextual_offers_enabled
        )
        payload["initiative"] = initiative_status
        payload["contextual_offer"] = self._contextual_offers.public_status(
            enabled=config.initiative_policy_enabled and config.contextual_offers_enabled
        )
        payload["shared_physical_context"] = self._presentation_public_status(config)
        payload["companion"] = self.companion_public_status(config)
        payload["live_view"] = self.live_view_status()
        with self._agent_lock:
            payload["agent"] = self._agent_status_unlocked()
        # Read before _kids_lock: the gate snapshots that lock itself (categorical booleans only).
        show_tell = (
            self._show_tell_public()
            if hasattr(self, "_show_tell_gate")
            else {
                "camera_approved": False,
                "enabled": False,
                "session": False,
                "available": False,
                "looking": False,
                "queued": False,
            }
        )
        with self._kids_lock:
            remaining = max(0, int(self._kids_ends_at - time.monotonic())) if self._kids_active else 0
            kids_payload = {
                "active": self._kids_active,
                "locked": self._kids_locked,
                "remaining_seconds": remaining,
                "profile": self._kids_profile.public_dict() if self._kids_profile else None,
                "turns_completed": (
                    max(0, int(payload["turns_completed"]) - self._kids_turns_at_start) if self._kids_active else 0
                ),
                "last_end_reason": self._kids_last_end_reason,
                "last_fold_succeeded": self._kids_last_fold_succeeded,
                "tool_policy": (
                    "voice-state-motion-only"
                    if self._kids_active and self._kids_profile and self._kids_profile.motion_enabled
                    else "no-tools"
                ),
                "camera_enabled": False,
                "camera_active": self._kids_camera_active,
                "host": self._kids_host_public(),
                "show_and_tell": show_tell,
            }
            payload["kids_mode"] = kids_payload
            if self._kids_locked:
                locality = payload.get("stt_locality")
                return {
                    "state": payload.get("state", "waiting_for_wake_word"),
                    # Only a safe categorical enum; never a provider, model, path or error.
                    "stt_locality": locality if locality in {"local", "cloud"} else "unknown",
                    "stt_processing_location": (
                        location
                        if (location := payload.get("stt_processing_location")) in {"robot", "host", "cloud"}
                        else "unknown"
                    ),
                    "stt_processing_verified": payload.get("stt_processing_verified") is True,
                    "power_mode": payload.get("power_mode", "standby"),
                    "motors_enabled": self._motors_enabled,
                    "head_safely_folded": self._head_safely_folded,
                    "kids_mode": kids_payload,
                }
        return payload

    def update_guard(self) -> Callable[[], None]:
        """Capture before discovery. Never let an old confirmation outlive Stop or privacy."""
        with self._conversation_stop_generation_lock:
            generation = self._update_stop_generation

        def check() -> None:
            with self._conversation_stop_generation_lock:
                if generation != self._update_stop_generation:
                    raise ValueError("Update cancelled by Stop or another power request")
            if (not self.control_ready or self.stop_event.is_set() or self._privacy_requested.is_set()
                    or self._native_sleep_uncertain or self._power_mode not in {"awake", "standby"}):
                raise ValueError("Reachy is not ready for update Standby")
            if self._radio is not None and self._radio.thread.is_alive():
                raise ValueError("Stop the radio before installing the update")

        return check

    def _standby_for_update(self, check: Callable[[], None]) -> None:
        from .updates import require_idle

        status = self.status()
        require_idle(status)
        if status.get("power_mode") != self._power_mode:
            raise ValueError("Wait for the current power transition to finish")
        check()
        if self._power_mode == "standby":
            return  # require_safe below must still pass; never retry an uncertain fold.
        if (self._power_mode != "awake" or status.get("motors_enabled") is not True
                or status.get("head_safely_folded") is not False):
            raise ValueError("Update requires verified Awake or folded Standby")
        self._update_fold_thread = threading.current_thread()
        try:
            if not self._wake_pose_is_ready():
                raise ValueError("Reachy's measured pose or torque does not match Awake")
            check()  # a physical Stop may have arrived during the blocking pose read
            self.set_power_mode("standby", standby_check=check)
        except RuntimeError as exc:
            raise ValueError("Could not verify Standby. Check Reachy's power status before retrying.") from exc
        finally:
            self._update_fold_thread = None

    def reserve_update(self, enqueue: Callable[[], object], *, standby: Callable[[], None] | None = None) -> object:
        """Optionally enter Standby, then journal one owner-approved job before quiescing.

        Motor transitions serialize wake/Kids admission. The voice slot is acquired nonblocking
        (voice paths may own it before acquiring the motor lock). Shutdown wins all later wakes.
        """
        from .updates import require_safe

        with self._motor_transition_lock:
            if not self._voice_activity_lock.acquire(blocking=False):
                raise ValueError("Update cannot start while voice activity is active")
            try:
                with self._kids_lock:
                    if not self.control_ready or self.stop_event.is_set():
                        raise ValueError("Runtime is not ready for an update")
                    if standby is not None:
                        self._standby_for_update(standby)
                    require_safe(self.status())
                    job = enqueue()
                    self._control_ready.clear()
                    self.stop_event.set()
                    return job
            finally:
                self._voice_activity_lock.release()

    @property
    def control_ready(self) -> bool:
        """Return whether external controls may begin hardware transitions."""
        return self._control_ready.is_set()

    def _new_bridge_client(self, config: AppConfig) -> HermesBridgeClient:
        """Create a bridge client; feature mixins call this so tests can patch one name."""
        return HermesBridgeClient(config)

    def _new_realtime_session(self, *args: object, **kwargs: object) -> RealtimeBridgeSession:
        """Create a Realtime session; feature mixins call this so tests can patch one name."""
        return RealtimeBridgeSession(*args, **kwargs)  # type: ignore[arg-type]

    def _before_robot_action(self) -> None:
        self._safety_gate.require(ROBOT_ACTION_POLICY)
        self._head_safely_folded = False
        self._yield_face_follow("robot_action")
        if self._motion is not None:
            self._motion.suspend()

    def _after_robot_action(self) -> None:
        if self._privacy_requested.is_set() or self._effective_power_mode() in {"meeting", "sleep"}:
            return
        if self._motion is not None:
            self._motion.resume()
            if self._presence_action_active.is_set():
                return
            state = str(self.status().get("state") or "")
            if state == "speaking":
                self._motion.speaking()
            elif state in {"thinking", "transcribing", "synthesizing", "looking"}:
                self._motion.thinking()
            elif state == "listening":
                self._motion.listening()
            else:
                self._motion.idle()
        # Resumes only for the still-current turn's lease; a late callback after Stop/End stays off.
        self._resume_face_follow("robot_action")

    def _on_robot_action_result(self, name: str, result: dict[str, object]) -> None:
        if name == "acknowledge_presence":
            self._presence_action_active.clear()
            succeeded = result.get("ok") is True
            reason = (
                "acknowledgement_cancelled" if result.get("error") == "Robot action was cancelled" else "motion_failed"
            )
            self._presence.complete_acknowledgement(succeeded=succeeded, reason=reason)
            if (
                not succeeded
                and self._motion is not None
                and self._effective_power_mode() == "awake"
                and self._motors_enabled is True
                and not self._privacy_requested.is_set()
            ):
                self._motion.resume()
            return
        with self._status_lock:
            self._status.last_robot_action = name
            if result.get("ok"):
                self._status.robot_actions += 1
                self._status.robot_action_last_error = ""
            else:
                self._status.robot_action_last_error = str(result.get("error") or "Robot action failed")

    def _expire_turn_error(self) -> None:
        """Clear a failed voice turn's error once Reachy has been back at wake for a while.

        last_error suppresses presence, presentation and offers; a transient turn failure
        (for example one bridge timeout) should not silence them until the next good wake.
        Errors from other sources, such as power transitions, are left untouched.
        """
        if self._turn_error is None:
            return
        message, clear_at = self._turn_error
        if time.monotonic() < clear_at:
            return
        self._turn_error = None
        with self._status_lock:
            if self._status.last_error == message:
                self._status.last_error = ""

    def _set_status(self, state: str, detail: str = "", **updates: object) -> None:
        with self._status_lock:
            self._status.state = state
            self._status.detail = detail
            for key, value in updates.items():
                if hasattr(self._status, key):
                    setattr(self._status, key, value)

    def run(self) -> None:
        if self.config_loader().setup_pending:
            # No model downloads, actions workers or media admission during first run.
            # Finishing setup only saves readiness; Control Stop/Start is the explicit
            # listening admission. A late setup response can never start this run.
            self._set_status(
                "setup_required", "Continue Homebody setup, then Stop and Start the app to enable listening"
            )
            self.stop_event.wait()
            return
        try:
            self._runtime_started = True
            self._control_ready.clear()
            self._set_status("starting", "Preparing the local wake-word model")
            config = self.config_loader()
            self._motion = VoiceMotion(self.robot, enabled=config.motion_enabled, playback=self._playback)
            self._actions = ReachyRobotActions(
                self.robot,
                self.stop_event,
                before_action=self._before_robot_action,
                after_action=self._after_robot_action,
                on_result=self._on_robot_action_result,
            )
            self._actions.start()
            model_directory = ensure_kws_model()
            self._spotter = HeyHermesSpotter(
                model_directory,
                self.assets / "keywords.txt",
                score=config.wake_keyword_score,
                threshold=config.wake_keyword_threshold,
            )
            self._set_status("starting", "Starting Reachy audio", model_ready=True)

            self.robot.media.start_recording()
            self._recording = True
            self.robot.media.start_playing()
            time.sleep(0.8)
            detected_rate = int(self.robot.media.get_input_audio_samplerate())
            if detected_rate <= 0:
                raise RuntimeError("Reachy audio input did not report a valid sample rate")
            self._sample_rate = detected_rate
            output_rate = int(self.robot.media.get_output_audio_samplerate())
            if output_rate > 0:
                self._output_sample_rate = output_rate
            self._audio_ready = True
            self._announcement_worker = threading.Thread(
                target=self._run_announcement_worker,
                name="homebody-announcements",
                daemon=True,
            )
            self._announcement_worker.start()
            _LOGGER.info(
                "Homebody audio ready: input=%s Hz output=%s Hz",
                self._sample_rate,
                self._output_sample_rate,
            )
            self._head_safely_folded = self._read_head_safely_folded()
            self._apply_power_mode()
            self._control_ready.set()
            self._gesture_stop_requested.clear()
            self._gesture_worker = threading.Thread(
                target=self._run_gesture_worker,
                name="homebody-gestures",
                daemon=True,
            )
            self._gesture_worker.start()
            if config.home_assistant_enabled:
                try:
                    provider = HermesHomeAssistantProvider(self, config_loader=self.config_loader)
                    self._home_assistant_bridge = HomeAssistantBridge(provider, config=config)
                    self._home_assistant_bridge.start()
                    self._home_assistant_error = ""
                    _LOGGER.info(
                        "Home Assistant ESPHome bridge ready as %s on port %s",
                        self._home_assistant_bridge.identity.name,
                        config.home_assistant_port,
                    )
                except Exception as exc:
                    self._home_assistant_error = str(exc)
                    self._home_assistant_bridge = None
                    _LOGGER.exception("Home Assistant bridge did not start; Hermes voice remains available")

        except BaseException:
            # A failed start (wake model download, audio rate, ...) must not leave the actions
            # thread, recording, playback, or announcement worker running.
            self._teardown_runtime()
            self._runtime_started = False
            raise
        try:
            self._listen_for_wake_word()
        finally:
            self._teardown_runtime()

    def _teardown_runtime(self) -> None:
        """Stop every runtime worker and media stream; safe after a partial start."""
        self._stop_radio()
        self._voice_workspace.clear()
        robot_stt, self._robot_stt = getattr(self, "_robot_stt", None), None
        if robot_stt is not None:
            robot_stt.close()  # kills the owned worker; reaping never blocks teardown
        bridge, self._home_assistant_bridge = self._home_assistant_bridge, None
        if bridge is not None:
            try:
                bridge.close()
            except Exception:
                _LOGGER.exception("Home Assistant bridge did not close cleanly")
        self._control_ready.clear()
        self._set_status("stopping")
        with self._kids_lock:
            kids_timer, self._kids_timer = self._kids_timer, None
            kids_warning_timer, self._kids_warning_timer = self._kids_warning_timer, None
            self._kids_active = False
        if kids_timer is not None:
            kids_timer.cancel()
        if kids_warning_timer is not None:
            kids_warning_timer.cancel()
        self._audio_ready = False
        self._cancel_announcements(clear_queue=True)
        self._gesture_stop_requested.set()
        gesture_worker = self._gesture_worker
        if gesture_worker is not None and gesture_worker.is_alive():
            gesture_worker.join(timeout=5.0)
            if gesture_worker.is_alive():
                _LOGGER.warning("Gesture worker did not exit before camera teardown")
        worker = self._announcement_worker
        if worker is not None and worker.is_alive():
            worker.join(timeout=5.0)
            if worker.is_alive():
                _LOGGER.warning("Announcement worker did not exit before media teardown")
        with self._status_lock:
            self._status.announcement_current_preview = ""
            self._status.announcement_last_text = ""
        self._end_face_follow()
        if self._actions is not None:
            self._actions.close()
        try:
            if self._recording:
                self.robot.media.stop_recording()
                self._recording = False
        except Exception:
            _LOGGER.debug("Audio recording was already stopped", exc_info=True)
        try:
            self.robot.media.stop_playing()
        except Exception:
            _LOGGER.debug("Audio playback was already stopped", exc_info=True)
        if self._motion is not None:
            try:
                self._motion.close()
            except Exception:
                _LOGGER.exception("Could not disable voice wobbling after audio teardown")

    def _listen_for_wake_word(self) -> None:
        assert self._spotter is not None
        while not self.stop_event.is_set():
            try:
                config = self._kids_voice_config(self.config_loader())
            except Exception as exc:
                self._set_status("configuration_error", str(exc), last_error=str(exc))
                self.stop_event.wait(1.0)
                continue

            mode = self._effective_power_mode()
            with self._status_lock:
                applied_mode = self._status.power_mode
            if mode != applied_mode:
                self._reconcile_power_mode()
            if mode in {"meeting", "sleep"}:
                remaining = 0
                if mode == "meeting":
                    with self._power_lock:
                        remaining = max(0, int(self._meeting_until - time.monotonic()))
                with self._status_lock:
                    current_state = self._status.state
                    self._status.meeting_seconds_remaining = remaining
                if current_state != mode:
                    self._set_status(
                        mode,
                        "Voice is disabled in Meeting" if mode == "meeting" else "Voice is disabled in Sleep",
                        power_mode=mode,
                        meeting_seconds_remaining=remaining,
                    )
                self.stop_event.wait(0.25)
                continue
            if self._announcement_active.is_set():
                self.stop_event.wait(0.05)
                continue
            if self._presentation_window_active():
                self.stop_event.wait(0.05)
                continue

            if not config.voice_connection_configured and not config.home_assistant_assist_enabled:
                self._set_status("waiting_for_configuration", "Open the app settings and configure the Hermes bridge")
                self.stop_event.wait(1.0)
                continue

            detail = "Local wake detection only" if mode == "standby" else _WAKE_PROMPT
            self._expire_turn_error()
            with self._status_lock:
                standby_fold_error = self._standby_fold_error if mode == "standby" else ""
                # A richer error already published for this fault (for example a failed Awake
                # plus its recovery fold) is kept rather than narrowed to the fold message.
                held_error = self._status.last_error or standby_fold_error
            if standby_fold_error:
                # The last fold left torque enabled or unverified. Keep that guidance visible
                # instead of resetting to the idle prompt on every audio frame.
                self._set_status("power_transition_error", self._standby_fold_detail(), last_error=held_error)
            else:
                self._set_status("waiting_for_wake_word", detail)
            # A parent's Kids Start opens the first turn once its greeting has finished playing.
            first_listen = self._take_kids_first_listen(config.kids_session_id) if config.kids_mode_enabled else None
            keyword = "kids_start" if first_listen is not None else ""
            if not keyword:
                frame = self._read_16k_frame()
                if frame is None:
                    continue
                if config.doa_enabled:
                    try:
                        self._sample_doa()
                    except Exception:
                        _LOGGER.debug("Could not sample local wake DOA", exc_info=True)
                rms = float(np.sqrt(np.mean(np.square(frame), dtype=np.float64)))
                peak = float(np.max(np.abs(frame))) if frame.size else 0.0
                with self._status_lock:
                    self._status.audio_rms = rms
                    self._status.audio_peak = peak
                    self._status.audio_frames_processed += 1
                self._noise.update(frame)
                keyword = self._spotter.accept(frame, 16000)
                if not keyword and self._take_button_wake():
                    keyword = "button"
                if not keyword:
                    continue
            if self._presentation_window_active():
                self._spotter.reset()
                continue
            now = time.monotonic()
            # The cooldown filters repeated spoken detections; a button press or Start is deliberate.
            if keyword not in {"button", "kids_start"} and now - self._last_wake_at < config.wake_cooldown_seconds:
                continue
            self._last_wake_at = now
            _LOGGER.info("Wake word detected: %s", keyword)
            with self._announcement_state_lock:
                wake_activity_generation = self._voice_activity_generation
                announcement_active = self._announcement_current is not None
            if announcement_active:
                _LOGGER.debug("Ignoring wake word while an announcement owns the voice channel")
                continue
            try:
                self._radio_voice_begin()  # Drain radio before native wake/earcon can use the speaker.
            except RuntimeError as exc:
                self._set_status("waiting_for_wake_word", str(exc))
                continue
            with self._motor_transition_lock:
                if self._privacy_requested.is_set() or self._effective_power_mode() in {"meeting", "sleep"}:
                    continue
                if output_quarantined(self):
                    # Before motor admission or turn acceptance; any first-listen ticket is dropped.
                    self._set_status("waiting_for_wake_word", "Audio output is busy; try again shortly")
                    continue
                if first_listen is not None:
                    # Automatic Start never overrides a Stop/End that happened after consumption.
                    if not self._admit_kids_first_listen(first_listen):
                        _LOGGER.info("Discarding stale Kids first-listen after Stop/End")
                        continue
                elif keyword == "button":
                    if not self._accept_wake_turn(self._taken_wake):
                        continue
                else:
                    self._accept_wake_turn()
                try:
                    wake_with_backend_recovery(self, allow_recovery=keyword != "kids_start")
                except RuntimeError as exc:
                    self._set_status("power_transition_error", str(exc), last_error=str(exc))
                    self._signal_error()
                    continue
                if self._privacy_requested.is_set() or self._effective_power_mode() in {"meeting", "sleep"}:
                    self._report_automatic_fold(*self._fold_head_before_torque_release())
                    continue
                with self._conversation_stop_generation_lock:
                    turn_stop_generation = self._turn_stop_generation
            follow_lease = None
            try:
                with self._voice_activity_lock:
                    with self._announcement_state_lock:
                        stale_wake = (
                            self._voice_activity_generation != wake_activity_generation
                            or self._announcement_current is not None
                        )
                    if (
                        stale_wake
                        or self.stop_event.is_set()
                        or self._privacy_requested.is_set()
                        or self._effective_power_mode() in {"meeting", "sleep"}
                        or self._motors_enabled is not True
                    ):
                        _LOGGER.info("Discarding stale wake after announcement/power arbitration")
                        continue
                    # Before the session publication below: a Standby wake's broker context must
                    # describe this turn's real, Awake hardware state (Everyday/Live read fences).
                    self._voice_turn_awake_generation = turn_stop_generation
                    self.cancel_agent_work("session_changed")
                    self._orient_to_voice(config)
                    self.observe_presence(
                        PresenceObservation(source="voice", occupied=True, attentive=True),
                        allow_acknowledgement=False,
                    )
                    # Everyday and every Kids activity: the saved Owner setting, bound to this turn.
                    follow_lease = self._begin_face_follow(config, turn_stop_generation)
                    self._run_selected_voice_conversation(config, keyword)
            except Exception as exc:
                _LOGGER.exception("Homebody voice turn failed")
                self._set_status("error", str(exc), last_error=str(exc))
                self._turn_error = (str(exc), time.monotonic() + _TURN_ERROR_GRACE_SECONDS)
                self._signal_error()
                self.stop_event.wait(0.4)
            finally:
                self._voice_turn_awake_generation = None
                self._end_face_follow(follow_lease)
                self._spotter.reset()
                if self._motion is not None:
                    self._motion.idle()
                if self._effective_power_mode() == "standby":
                    # A failed fold leaves torque enabled or unknown; report it like set_power_mode.
                    # A Kids End/expiry may already have folded this turn's torque: reuse only a
                    # measured release with no enable since, so one End never sleeps twice.
                    self._report_automatic_fold(*self._fold_unless_released())

                self._radio_resume_idle()

    def _run_selected_voice_conversation(self, config: AppConfig, keyword: str) -> None:
        self._radio_voice_begin()
        try:
            self._run_selected_voice_with_radio_paused(config, keyword)
        finally:
            self._radio_voice_end()

    def _run_selected_voice_with_radio_paused(self, config: AppConfig, keyword: str) -> None:
        """Route locked child sessions before every adult conversation provider."""
        if output_quarantined(self):
            # Common gate for every engine and mode: no earcon, session, playback or microphone
            # while an old Kids filler push is still blocked in the SDK. It does not touch stop state.
            self._set_status("waiting_for_wake_word", "Audio output is busy; try again shortly")
            return
        if config.kids_mode_enabled:
            self._run_conversation(config)
        elif config.home_assistant_assist_enabled:
            try:
                self._run_home_assistant_conversation(config, keyword)
            finally:
                self._stop_home_assistant_voice_if_active()
        elif config.conversation_mode == "realtime":
            self._run_realtime_conversation(config)
        elif config.conversation_mode == "live":
            self._run_live_conversation(config)
        else:
            self._run_conversation(config)

    def voice_timings(self) -> list[dict[str, object]]:
        """Owner diagnostics: text-free latency marks for the last turns (RAM only)."""
        return self._voice_timings.snapshot()

    def stop_speaking(self) -> dict[str, object]:
        """End the voice turn and invalidate late results, keeping native project work.

        The voice loops flush their own playback when they observe the stop request.
        """
        return self.cancel_agent_work("speech_stopped")

    def _clear_streamed_audio(self) -> None:
        """Flush Realtime appsrc output without stopping microphone capture."""
        self._playback.clear()

    def _read_16k_frame(self) -> np.ndarray | None:
        raw = self.robot.media.get_audio_sample()
        if raw is None:
            time.sleep(0.002)
            return None
        normalized = mono_float32(raw)
        return resample_linear(normalized, self._sample_rate, 16000)

    def _discard_audio(self, seconds: float) -> None:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline and not self.stop_event.is_set():
            self._read_16k_frame()

    def _play_asset(self, name: str) -> None:
        if self._privacy_requested.is_set() or self._effective_power_mode() in {"meeting", "sleep"}:
            return
        path = self.assets / name
        if path.exists():
            self._playback.play_sound(str(path))

    def _signal_error(self) -> None:
        self._play_asset("error.wav")
        if self._motion is not None:
            self._motion.error()
