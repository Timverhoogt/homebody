"""Reachy Mini App SDK entry point for Homebody."""

from __future__ import annotations

import json
import logging
import secrets
import socket
import threading
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

from fastapi import FastAPI, Header, HTTPException, Request, Response
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator, model_validator
from reachy_mini import ReachyMini, ReachyMiniApp
from starlette.concurrency import run_in_threadpool

from .agent_audit import AgentAuditLog
from .agent_connection import AgentConnectionMonitor
from .agent_setup import (
    AgentSetup,
    SetupError,
    bridge_file,
    bridge_manifest,
    probe_bridge,
    render_guide,
    robot_url,
    setup_message,
)
from .bluetooth import BluetoothGamepadService
from .config import AppConfig, config_transaction, default_config_path, load_config, merge_config, save_config
from .contextual_offers import ContextualOffer
from .gpio_buttons import ButtonEvent, ButtonName, GpioButtonService
from .hermes_client import HermesBridgeClient, HermesBridgeError
from .household import HouseholdSetupRequest, household_revocation, household_status, household_updates
from .kids_mode import LANGUAGE_NAMES, SESSION_VOICE_LANGUAGES, KidsProfile
from .kids_runtime import ISpyInputUnavailable, valid_kids_voice_proof
from .local_vision import LocalVisionClient, LocalVisionError
from .mcp_oauth import OAuthError, OAuthServer
from .mcp_public import PublicAgentListener, build_public_app
from .mcp_server import PROTOCOL_VERSIONS, McpServer, new_token, token_digest, token_matches
from .native_workspace_api import install_native_workspace_routes
from .onboarding import register as register_onboarding
from .owner_auth import OwnerStore, default_owner_path, install_owner_auth, owner_authenticated
from .owner_media import install_owner_media
from .platform_info import host
from .presence import PresenceObservation
from .robot_stt import RobotSttClient
from .robot_tools import robot_control_options
from .runtime import HermesVoiceRuntime
from .show_and_tell_runtime import ShowAndTellUnavailable
from .speaker_api import register as register_speaker
from .update_api import register as register_updates
from .updates import installed_identity

_LOGGER = logging.getLogger(__name__)
_STATIC_DIR = Path(__file__).resolve().parent / "static"


class SettingsUpdate(BaseModel):
    """A deliberately bounded settings payload for the app UI."""

    bridge_url: str | None = Field(default=None, max_length=2048)
    api_key: str | None = Field(default=None, max_length=4096)
    current_api_key: str | None = Field(default=None, max_length=4096)
    model: str | None = Field(default=None, max_length=200)
    conversation_mode: str | None = Field(default=None, max_length=32)
    language: str | None = Field(default=None, max_length=12)
    stt_provider: str | None = Field(default=None, max_length=64)
    stt_model: str | None = Field(default=None, max_length=200)
    stt_robot_fallback: str | None = Field(default=None, max_length=8)
    tts_provider: str | None = Field(default=None, max_length=64)
    tts_model: str | None = Field(default=None, max_length=200)
    tts_voice: str | None = Field(default=None, max_length=200)
    system_prompt: str | None = Field(default=None, max_length=16000)
    continuous_conversation: bool | None = None
    conversation_timeout_seconds: float | None = Field(default=None, ge=30, le=3600)
    initial_speech_timeout_seconds: float | None = Field(default=None, ge=1, le=30)
    max_utterance_seconds: float | None = Field(default=None, ge=1, le=120)
    end_silence_seconds: float | None = Field(default=None, ge=0.1, le=5)
    vad_min_rms: float | None = Field(default=None, ge=0.001, le=0.5)
    vad_noise_multiplier: float | None = Field(default=None, ge=1, le=20)
    wake_keyword_score: float | None = Field(default=None, ge=0, le=10)
    wake_keyword_threshold: float | None = Field(default=None, ge=0.01, le=1)
    wake_cooldown_seconds: float | None = Field(default=None, ge=0.5, le=30)
    motion_enabled: bool | None = None
    barge_in_enabled: bool | None = None
    camera_enabled: bool | None = None
    camera_feed_enabled: bool | None = None
    camera_controls_enabled: bool | None = None
    camera_controls_handedness: Literal["left", "right"] | None = None
    face_tracking_enabled: bool | None = None
    face_tracking_weight: float | None = Field(default=None, ge=0, le=1)
    doa_enabled: bool | None = None
    proactive_presence_enabled: bool | None = None
    presence_acknowledgement_enabled: bool | None = None
    presence_acknowledgement_cooldown_seconds: float | None = Field(default=None, ge=30, le=3600)
    initiative_policy_enabled: bool | None = None
    initiative_mode: Literal["quiet", "balanced", "engaged"] | None = None
    initiative_quiet_hours_enabled: bool | None = None
    initiative_quiet_hours_start: str | None = Field(default=None, pattern=r"^\d{2}:\d{2}$")
    initiative_quiet_hours_end: str | None = Field(default=None, pattern=r"^\d{2}:\d{2}$")
    initiative_hourly_budget: int | None = Field(default=None, ge=1, le=10)
    initiative_daily_budget: int | None = Field(default=None, ge=1, le=30)
    initiative_topic_cooldown_seconds: float | None = Field(default=None, ge=60, le=86400)
    initiative_duplicate_window_seconds: float | None = Field(default=None, ge=30, le=3600)
    initiative_dismissal_backoff_seconds: float | None = Field(default=None, ge=60, le=86400)
    contextual_offers_enabled: bool | None = None
    contextual_offer_response_window_seconds: float | None = Field(default=None, ge=5, le=30)
    shared_physical_context_enabled: bool | None = None
    presentation_window_seconds: float | None = Field(default=None, ge=5, le=30)
    robot_tools_enabled: bool | None = None
    home_assistant_enabled: bool | None = None
    home_assistant_controls_enabled: bool | None = None
    home_assistant_camera_enabled: bool | None = None
    home_assistant_assist_enabled: bool | None = None
    home_assistant_port: int | None = Field(default=None, ge=1024, le=65535)
    # Only acknowledgement ("") is accepted; assistant_mode itself changes via /api/agent/profile.
    assistant_mode_notice: Literal[""] | None = None
    live_model: str | None = Field(default=None, max_length=80)
    live_voice: str | None = Field(default=None, max_length=90)
    live_session_timeout_seconds: float | None = Field(default=None, ge=30, le=900)
    live_speech_eagerness: Literal["low", "medium", "high"] | None = None
    live_idle_timeout_seconds: float | None = Field(default=None, ge=15, le=300)
    live_ducking_enabled: bool | None = None
    live_memory_enabled: bool | None = None
    live_view_enabled: bool | None = None
    realtime_semantic_eagerness: str | None = Field(default=None, max_length=12)
    realtime_model: str | None = Field(default=None, max_length=200)
    realtime_voice: str | None = Field(default=None, max_length=64)
    realtime_reasoning_effort: str | None = Field(default=None, max_length=32)
    local_vision_enabled: bool | None = None
    look_provider: Literal["openai", "local"] | None = None
    local_vision_url: str | None = Field(default=None, max_length=2048)
    local_vision_model: str | None = Field(default=None, max_length=200)
    local_ai_accelerator: Literal["auto", "cpu"] | None = None
    mcp_enabled: bool | None = None
    mcp_vision_enabled: bool | None = None
    mcp_oauth_enabled: bool | None = None
    mcp_public_url: str | None = Field(default=None, max_length=300)
    mcp_public_bind: str | None = Field(default=None, max_length=64)
    mcp_public_port: int | None = Field(default=None, ge=1024, le=65535)


def _authorize_credential_change(current: AppConfig, merged: AppConfig, provided: str | None) -> None:
    """Require the existing bridge key before the unauthenticated UI can redirect or replace it.

    Without this, any LAN client could swap in its own key (unlocking bearer-protected
    routes such as the camera snapshot) or point the bridge URL at a host it controls
    and receive the real key on the next authenticated bridge call.
    """
    if owner_authenticated.get() or not current.api_key:
        return
    if (
        merged.bridge_url == current.bridge_url
        and merged.api_key == current.api_key
        # Camera frames go to the vision server, so redirecting it is as sensitive as the bridge.
        and merged.local_vision_url == current.local_vision_url
        # Publishing agent sign-in to the internet is an owner decision.
        and merged.mcp_public_url == current.mcp_public_url
        and merged.mcp_oauth_enabled == current.mcp_oauth_enabled
        and merged.mcp_public_bind == current.mcp_public_bind
        and merged.mcp_public_port == current.mcp_public_port
    ):
        return
    if not provided or not secrets.compare_digest(provided.strip(), current.api_key):
        raise HTTPException(
            status_code=403,
            detail="Enter the current API key to change the bridge URL, API key, vision server URL or agent sign-in",
        )


class PresenceSignalRequest(BaseModel):
    """One identity-free signal from an explicitly trusted local integration."""

    model_config = ConfigDict(extra="forbid")

    source: Literal["home_assistant", "trusted_sensor"]
    occupied: StrictBool
    attentive: StrictBool = False
    direction_degrees: float | None = Field(default=None, ge=-60, le=60)
    confidence: float = Field(default=1.0, ge=0, le=1)
    # Source health, separate from occupancy transitions: a heartbeat says "still this state";
    # unavailable says "I cannot read the sensor" (occupancy becomes unknown, never empty).
    heartbeat: StrictBool = False
    unavailable: StrictBool = False
    unavailable_reason: str = Field(default="", max_length=64, pattern=r"^[A-Za-z0-9_ .:-]*$")

    @field_validator("direction_degrees", "confidence", mode="before")
    @classmethod
    def require_json_number(cls, value: object) -> object:
        if value is None:
            return value
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("presence values must be JSON numbers")
        return value


class ContextualOfferRequest(BaseModel):
    """One pre-rendered offer from an explicitly allowlisted local context source."""

    model_config = ConfigDict(extra="forbid")

    source: Literal["calendar", "reminder", "timer", "home_assistant", "weather", "project"]
    topic: str = Field(pattern=r"^[a-z0-9][a-z0-9_.-]{0,47}$")
    confidence: float = Field(ge=0, le=1)
    fingerprint: str = Field(pattern=r"^[A-Za-z0-9_.:-]{1,64}$")
    text: str = Field(min_length=1, max_length=180)
    accepted_text: str = Field(min_length=1, max_length=240)
    private_detail: str = Field(default="", max_length=240)
    source_revision: str = Field(default="", pattern=r"^(?:|[a-f0-9]{32})$")

    @field_validator("confidence", mode="before")
    @classmethod
    def require_offer_number(cls, value: object) -> object:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("contextual offer confidence must be a JSON number")
        return value


class ContextualOfferResponseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token: int = Field(ge=1)
    response: Literal["yes", "no", "later"]


class CompanionLookRequest(BaseModel):
    """One explicit visual request from the owner's phone; it authorizes exactly one capture."""

    model_config = ConfigDict(extra="forbid")

    question: str = Field(min_length=1, max_length=500)


class CompanionHomeAssistantEnrollment(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,31}$")
    label: str = Field(min_length=1, max_length=48)
    entity_id: str = Field(pattern=r"^[a-z_]+\.[a-z0-9_]+$")
    condition: Literal["state_equals"] = "state_equals"
    value: str = Field(min_length=1, max_length=32)
    offer_text: str = Field(min_length=1, max_length=180)
    accepted_text: str = Field(min_length=1, max_length=240)
    min_interval_seconds: int = Field(default=3600, ge=300, le=86400)


class CompanionCalendarEnrollment(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,31}$")
    label: str = Field(min_length=1, max_length=48)
    calendar_entity_id: str = Field(pattern=r"^calendar\.[a-z0-9_]+$")
    lead_minutes: int = Field(default=10, ge=1, le=120)
    disclosure: Literal["private", "spoken"] = "private"


class CompanionEnrollmentRequest(BaseModel):
    """Owner-selected sources (at most one of each); the host validates against its own allowlists."""

    model_config = ConfigDict(extra="forbid")

    home_assistant: list[CompanionHomeAssistantEnrollment] = Field(default_factory=list, max_length=1)
    calendar: list[CompanionCalendarEnrollment] = Field(default_factory=list, max_length=1)


InitiativeCategory = Literal[
    "presence", "calendar", "reminder", "timer", "home_assistant", "weather", "project", "presentation"
]


class InitiativePreferenceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    category: InitiativeCategory
    disabled: StrictBool


class InitiativePreferenceResetRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    category: InitiativeCategory | None = None


class RobotActionRequest(BaseModel):
    action: str = Field(min_length=1, max_length=32)
    value: str = Field(min_length=1, max_length=32)


class RobotNudgeRequest(BaseModel):
    axis: str = Field(min_length=1, max_length=32)
    delta: float = Field(default=0.0, ge=-60, le=60)


class CameraControlMoveRequest(BaseModel):
    session_id: str = Field(pattern=r"^camera-[0-9a-f]{32}$")
    sequence: int = Field(ge=1, le=2_147_483_647)
    pan: float = Field(ge=-1.0, le=1.0)
    tilt: float = Field(ge=-1.0, le=1.0)

    @field_validator("pan", "tilt", mode="before")
    @classmethod
    def require_json_number(cls, value: object) -> object:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("camera control values must be JSON numbers")
        return value


class CameraControlSessionRequest(BaseModel):
    session_id: str = Field(pattern=r"^camera-[0-9a-f]{32}$")
    sequence: int = Field(ge=1, le=2_147_483_647)


class BluetoothDeviceRequest(BaseModel):
    address: str = Field(pattern=r"^[0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5}$")


class BluetoothScanRequest(BaseModel):
    seconds: int = Field(default=12, ge=5, le=30)


class GamepadEnabledRequest(BaseModel):
    enabled: bool


class AgentSetupStartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    backend: Literal["hermes", "openclaw"]
    mcp: StrictBool = False
    current_api_key: str = Field(default="", max_length=4096)


_AGENT_SETUP_MAX_BODY_BYTES = 16 * 1024
# What a device without an Owner session (the agent's own machine) may see of the setup status.
_AGENT_SETUP_PUBLIC_STATUS = frozenset({"state", "backend", "agent", "mcp", "expires_in"})


class McpTokenRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    current_api_key: str = Field(default="", max_length=4096)


class McpOAuthDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    current_api_key: str = Field(default="", max_length=4096)
    pending_id: str = Field(min_length=1, max_length=64)


_MCP_MAX_BODY_BYTES = 64 * 1024


def _public_host(config: AppConfig) -> str:
    return urlparse(config.mcp_public_url).netloc.lower() if config.mcp_public_url else ""


def _arrived_on_public_host(request: Request, config: AppConfig) -> bool:
    public = _public_host(config)
    if not public:
        return False
    hosts = {request.headers.get("host", "").lower(), request.headers.get("x-forwarded-host", "").lower()}
    return public in hosts


def _same_origin(origin: str, request: Request) -> bool:
    """MCP over HTTP must reject foreign browser origins (DNS-rebinding protection)."""
    host = request.headers.get("host", "")
    return origin.rstrip("/").split("://", 1)[-1] == host


class VisionQuestionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question: str = Field(default="What do you see?", min_length=1, max_length=300)


class LocalVisionTestRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    local_vision_url: str | None = Field(default=None, max_length=2048)
    local_vision_model: str | None = Field(default=None, max_length=200)
    current_api_key: str | None = Field(default=None, max_length=4096)


class GpioButtonsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: StrictBool
    green_pin: int | None = Field(default=17, ge=0, le=1023)
    red_pin: int | None = Field(default=None, ge=0, le=1023)
    long_press_seconds: float = Field(default=2.0, ge=0.5, le=10.0)


class PowerRequest(BaseModel):
    mode: str
    duration_minutes: float = Field(default=60, ge=1, le=480)


class ConfirmationRequest(BaseModel):
    confirm: str


class AnnouncementRequest(BaseModel):
    text: str = Field(min_length=1, max_length=15_000)
    provider: str = Field(default="", max_length=32)
    model: str = Field(default="", max_length=120)
    voice: str = Field(default="", max_length=120)
    behavior: str = Field(default="wake_and_return", max_length=32)
    repeat: int = Field(default=1, ge=1, le=10)
    pause_seconds: float = Field(default=1.0, ge=0, le=60)


class AnnouncementStopRequest(BaseModel):
    clear_queue: bool = True


class ISpyGuessRequest(BaseModel):
    model_config = {"extra": "forbid"}
    text: str = Field(min_length=1, max_length=80)
    token: str = Field(pattern=r"^[0-9a-f]{32}$")


class KidsModeRequest(BaseModel):
    nickname: str = Field(default="", max_length=32)
    age_band: str = Field(default="7-9", pattern=r"^(4-6|7-9|10-12)$")
    activity: str = Field(default="buddy", pattern=r"^(buddy|story|quiz|riddles|calm|ispy)$")
    language: str = Field(default="en", pattern=r"^(en|nl|es|de|fr|it|pt)$")
    duration_minutes: int = Field(default=30, ge=15, le=60)
    motion_enabled: bool = True
    camera_consent: bool = False
    host: bool = False


class KidsHostSelectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    activity: str = Field(pattern=r"^(buddy|story|quiz|riddles|calm|ispy)$")
    camera_consent: bool = False


class ShowAndTellSettingRequest(BaseModel):
    """Owner's persistent Show and Tell opt-out; effective only within Camera access for AI."""

    model_config = ConfigDict(extra="forbid")

    enabled: StrictBool


class AgentProfileRequest(BaseModel):
    profile: Literal["conversation", "agent"]
    # Explicit Workspace -> Everyday switch: keep approved native work running, hide its display.
    preserve_work: bool = False


class AgentApprovalRequest(BaseModel):
    capability_id: str = Field(min_length=1, max_length=96, pattern=r"^[a-z][a-z0-9_]+$")
    arguments: dict[str, object]


class AgentPendingApprovalRequest(BaseModel):
    draft_id: str = Field(pattern=r"^draft-[0-9a-f]{24}$")


class AgentRunPreviewRequest(BaseModel):
    goal: str = Field(min_length=1, max_length=2_000)


class AgentRunRequest(BaseModel):
    run_id: str = Field(pattern=r"^run-[0-9a-f]{24}$")
    step_id: str = Field(default="", pattern=r"^(?:|step-[1-5])$")


class AgentReminderDeliveryRequest(BaseModel):
    item_id: str = Field(pattern=r"^(timer|reminder)-[0-9a-f]{16}$")
    text: str = Field(min_length=1, max_length=2_000)


class AgentReportRequest(BaseModel):
    """One finished background job (text) or one fixed project milestone (notice), never both."""

    model_config = ConfigDict(extra="forbid")
    item_id: str = Field(pattern=r"^(job|project)-[0-9a-f]{16}$")
    text: str = Field(default="", max_length=1_500)
    notice: Literal["", "approval", "ready", "unverified", "failed"] = ""

    @model_validator(mode="after")
    def require_one(self) -> AgentReportRequest:
        if bool(self.text.strip()) == bool(self.notice):
            raise ValueError("Send a result text or a milestone")
        return self


class Homebody(ReachyMiniApp):
    """Embodied voice frontend for a user's own agent (Hermes Agent or OpenClaw)."""

    custom_app_url: str | None = "http://0.0.0.0:8042"
    request_media_backend: str | None = "local"

    def __init__(self, running_on_wireless: bool = False) -> None:
        super().__init__(running_on_wireless=running_on_wireless)
        self._runtime: HermesVoiceRuntime | None = None
        self._bluetooth = BluetoothGamepadService(self._handle_gamepad_action)
        self._gamepad_config_lock = threading.Lock()
        self._gpio_buttons = GpioButtonService(self._handle_button_event)
        self._gpio_config_lock = threading.Lock()
        self._mcp = McpServer(lambda: self._runtime)
        self._agent_setup = AgentSetup()
        self._agent_connection = AgentConnectionMonitor()
        self._oauth = OAuthServer(default_config_path().with_name("mcp-oauth.json"))
        self._agent_listener = PublicAgentListener(self._build_public_app)
        self._register_settings_routes()
        if self.settings_app is not None:
            register_onboarding(
                self.settings_app,
                load=lambda: load_config(),
                save=lambda config: save_config(config),
                bridge_factory=lambda config, **kwargs: HermesBridgeClient(config, **kwargs),
            )
            register_updates(self.settings_app, lambda: self._runtime, default_config_path().parent / "updates")
            register_speaker(self.settings_app, lambda: self._runtime)
        if self.settings_app is not None:
            install_owner_auth(self.settings_app, OwnerStore(default_owner_path()))
            install_owner_media(self.settings_app, lambda: self._runtime)

    def _handle_gamepad_action(self, kind: str, action: str, value: str) -> bool:
        """Route controller input through the same safety gates as the Robot tab."""
        if self._runtime is None:
            raise RuntimeError("Voice runtime has not started")
        if kind == "stop":
            result = self._runtime.stop_manual_robot_action()
            if result.get("robot_stopped") is not True:
                raise RuntimeError("Robot action controller did not confirm Stop completion")
            return True
        if kind == "precision":
            self._runtime.queue_precision_robot_action(action, float(value))
            return True
        self._runtime.queue_manual_robot_action(action, value)
        return True

    def _handle_button_event(self, event: ButtonEvent) -> None:
        """Map the physical buttons: red stops or sleeps, green listens/wakes or stands by."""
        runtime = self._runtime
        if runtime is None:
            raise RuntimeError("Voice runtime has not started")
        _LOGGER.info("GPIO %s button %s press", event.button, event.gesture)
        if event.button == "red" and event.gesture == "short":
            # Stop is always honoured, even while starting or Kids-locked.
            runtime.physical_stop()
            return
        if not runtime.control_ready:
            raise RuntimeError("Voice runtime is still starting")
        if event.button == "red":
            try:
                runtime.physical_stop()
            finally:
                runtime.set_power_mode("sleep")
        elif event.gesture == "short":
            runtime.request_button_wake()
        else:
            runtime.set_power_mode("standby")

    def _gpio_status(self, config: AppConfig | None = None) -> dict[str, object]:
        config = config or load_config()
        return {
            **self._gpio_buttons.status(),
            "configured": {
                "enabled": config.gpio_buttons_enabled,
                "chip": config.gpio_chip,
                "green_pin": config.gpio_green_pin,
                "red_pin": config.gpio_red_pin,
                "long_press_seconds": config.gpio_long_press_seconds,
            },
        }

    def _start_gpio_buttons(self, config: AppConfig) -> None:
        if not config.gpio_buttons_enabled:
            self._gpio_buttons.stop()
            return
        pins: dict[ButtonName, int] = {}
        if config.gpio_green_pin is not None:
            pins["green"] = config.gpio_green_pin
        if config.gpio_red_pin is not None:
            pins["red"] = config.gpio_red_pin
        self._gpio_buttons.start(chip=config.gpio_chip, pins=pins, long_press_seconds=config.gpio_long_press_seconds)

    def _register_settings_routes(self) -> None:
        if self.settings_app is None:
            return

        @self.settings_app.exception_handler(RequestValidationError)
        async def child_input_validation_error(request: Request, exc: RequestValidationError):
            if request.url.path == "/api/kids/ispy/guess":
                return JSONResponse(
                    status_code=422,
                    content={"detail": "Enter an I Spy guess of 1–80 characters for the current turn."},
                    headers={"Cache-Control": "no-store"},
                )
            return await request_validation_exception_handler(request, exc)

        @self.settings_app.middleware("http")
        async def lock_management_routes(request: Request, call_next):  # type: ignore[no-untyped-def]
            """Fail closed on management APIs while the child-facing UI is locked."""
            try:
                public_request = _arrived_on_public_host(request, load_config())
            except Exception:
                public_request = False
            # Hosted agents use the separate public listener (mcp_public_port). If a tunnel is pointed
            # at the dashboard port by mistake, nothing here answers it. This is only a backstop: a
            # proxy that rewrites Host is not caught, which is why the public routes live elsewhere.
            if public_request:
                return JSONResponse(status_code=404, content={"detail": "Not found"})
            allowed = {
                "/api/status",
                "/api/owner/session",
                "/api/owner/logout",
                "/api/kids/stop",
                "/api/kids/host/select",
                "/api/kids/show-and-tell/setting",
                "/api/kids/show-and-tell/look-now",
                "/api/kids/ispy/input",
                "/api/kids/ispy/guess",
                "/api/robot/stop",
                "/api/agent/stop",
                "/api/voice/stop",
            }
            runtime = self._runtime
            if (
                request.url.path.startswith("/api/")
                and request.url.path not in allowed
                and runtime is not None
                # The property takes a threading lock also held by Kids lifecycle work.
                # Never park the ASGI loop behind SDK cancellation or a concurrent start.
                and await run_in_threadpool(lambda: runtime.kids_controls_locked)
            ):
                return JSONResponse(
                    status_code=423,
                    content={"detail": "Parent controls are locked while Kids Mode is active"},
                )
            return await call_next(request)

        @self.settings_app.get("/manifest.webmanifest", include_in_schema=False)
        def web_manifest() -> FileResponse:
            return FileResponse(
                _STATIC_DIR / "manifest.webmanifest",
                media_type="application/manifest+json",
                headers={"Cache-Control": "no-cache"},
            )

        @self.settings_app.get("/service-worker.js", include_in_schema=False)
        def service_worker() -> FileResponse:
            return FileResponse(
                _STATIC_DIR / "service-worker.js",
                media_type="application/javascript",
                headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"},
            )

        @self.settings_app.get("/api/status")
        def status() -> dict[str, object]:
            runtime_payload = self._runtime.status() if self._runtime is not None else {"state": "not_started"}
            kids_payload = runtime_payload.get("kids_mode")
            child_locked = isinstance(kids_payload, dict) and kids_payload.get("locked") is True
            try:
                config = load_config()
                config_payload: dict[str, object] = (
                    config.child_status_dict() if child_locked else config.redacted_dict()
                )
                config_error = ""
            except Exception as exc:
                config_payload = {}
                config_error = "Configuration is unavailable" if child_locked else str(exc)
            return {
                "app": "homebody",
                "release": installed_identity(),
                "wake_phrase": "Hey Homebody",
                "wake_phrases": ["Hey Homebody", "Hey Hermes", "Okay Nabu", "Hey Reachy"],
                "config": config_payload,
                "config_error": config_error,
                "runtime": runtime_payload,
                "agent_connection": (
                    {"state": "unknown", "label": "Agent", "detail": "Adult settings are locked.", "fresh_for_ms": 0}
                    if child_locked or config_error
                    else self._agent_connection.snapshot(config)
                ),
                "host": host().as_dict(),
            }

        @self.settings_app.post("/api/presence/signal")
        def presence_signal(
            signal: PresenceSignalRequest,
            authorization: str = Header(default=""),
        ) -> dict[str, object]:
            config = load_config()
            if not config.api_key:
                raise HTTPException(status_code=503, detail="Presence signal authentication is not configured")
            if not secrets.compare_digest(authorization, f"Bearer {config.api_key}"):
                raise HTTPException(status_code=401, detail="Unauthorized")
            if self._runtime is None:
                raise HTTPException(status_code=409, detail="Voice runtime has not started")
            try:
                if signal.unavailable:
                    presence = self._runtime.mark_presence_unavailable(
                        signal.source, signal.unavailable_reason or "source_unavailable"
                    )
                else:
                    presence = self._runtime.observe_presence(
                        PresenceObservation(
                            source=signal.source,
                            occupied=bool(signal.occupied),
                            attentive=bool(signal.attentive),
                            direction_degrees=signal.direction_degrees,
                            confidence=signal.confidence,
                        ),
                        heartbeat=bool(signal.heartbeat),
                    )
            except (ValueError, RuntimeError) as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            return {"ok": True, "presence": presence}

        @self.settings_app.get("/api/initiative/source-state")
        def companion_source_state(authorization: str = Header(default="")) -> dict[str, str]:
            config = load_config()
            if not config.api_key or not secrets.compare_digest(authorization, f"Bearer {config.api_key}"):
                raise HTTPException(status_code=401, detail="Unauthorized")
            return {"source_revision": config.companion_sources_revision}

        @self.settings_app.post("/api/initiative/offers")
        def contextual_offer(
            request: ContextualOfferRequest,
            authorization: str = Header(default=""),
        ) -> dict[str, object]:
            config = load_config()
            if not config.api_key:
                raise HTTPException(status_code=503, detail="Contextual offer authentication is not configured")
            if not secrets.compare_digest(authorization, f"Bearer {config.api_key}"):
                raise HTTPException(status_code=401, detail="Unauthorized")
            if self._runtime is None:
                raise HTTPException(status_code=409, detail="Voice runtime has not started")
            if request.source in {"home_assistant", "calendar"} and (
                not request.source_revision or request.source_revision != config.companion_sources_revision
            ):
                raise HTTPException(
                    status_code=409, detail="Source enrollment changed; re-save sources from the owner dashboard"
                )
            try:
                return self._runtime.submit_contextual_offer(
                    ContextualOffer(
                        source=request.source,
                        topic=request.topic,
                        confidence=request.confidence,
                        fingerprint=request.fingerprint,
                        text=request.text,
                        accepted_text=request.accepted_text,
                        private_detail=request.private_detail,
                        source_revision=request.source_revision,
                    )
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            except RuntimeError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc

        @self.settings_app.post("/api/initiative/offers/respond")
        def contextual_offer_response(
            request: ContextualOfferResponseRequest,
            x_reachy_adult_ui: str = Header(default=""),
        ) -> dict[str, object]:
            if not owner_authenticated.get() and x_reachy_adult_ui != "unlocked":
                raise HTTPException(status_code=403, detail="An unlocked adult UI action is required")
            if self._runtime is None:
                raise HTTPException(status_code=409, detail="Voice runtime has not started")
            try:
                return self._runtime.respond_to_contextual_offer(request.token, request.response)
            except (ValueError, RuntimeError) as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc

        @self.settings_app.post("/api/initiative/preferences")
        def set_initiative_preference(
            request: InitiativePreferenceRequest,
            x_reachy_adult_ui: str = Header(default=""),
        ) -> dict[str, object]:
            if not owner_authenticated.get() and x_reachy_adult_ui != "unlocked":
                raise HTTPException(status_code=403, detail="An unlocked adult UI action is required")
            if self._runtime is None:
                raise HTTPException(status_code=409, detail="Voice runtime has not started")
            preferences = self._runtime.set_initiative_category_disabled(request.category, request.disabled)
            return {"ok": True, "preferences": preferences}

        @self.settings_app.post("/api/initiative/preferences/reset")
        def reset_initiative_preferences(
            request: InitiativePreferenceResetRequest,
            x_reachy_adult_ui: str = Header(default=""),
        ) -> dict[str, object]:
            if not owner_authenticated.get() and x_reachy_adult_ui != "unlocked":
                raise HTTPException(status_code=403, detail="An unlocked adult UI action is required")
            if self._runtime is None:
                raise HTTPException(status_code=409, detail="Voice runtime has not started")
            return {"ok": True, "preferences": self._runtime.reset_initiative_preferences(request.category)}

        @self.settings_app.post("/api/presentation/start")
        def start_presentation(
            x_reachy_adult_ui: str = Header(default=""),
        ) -> dict[str, object]:
            if not owner_authenticated.get() and x_reachy_adult_ui != "unlocked":
                raise HTTPException(status_code=403, detail="An unlocked adult UI action is required")
            if self._runtime is None:
                raise HTTPException(status_code=409, detail="Voice runtime has not started")
            try:
                return {"ok": True, "presentation": self._runtime.start_presentation_window()}
            except RuntimeError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc

        @self.settings_app.post("/api/presentation/stop")
        def stop_presentation(
            x_reachy_adult_ui: str = Header(default=""),
        ) -> dict[str, object]:
            if not owner_authenticated.get() and x_reachy_adult_ui != "unlocked":
                raise HTTPException(status_code=403, detail="An unlocked adult UI action is required")
            if self._runtime is None:
                raise HTTPException(status_code=409, detail="Voice runtime has not started")
            return {
                "ok": True,
                "presentation": self._runtime.stop_presentation_window("user_stopped"),
            }

        def _companion_runtime() -> object:
            # Owner pairing + CSRF come from the owner middleware; Kids lock is enforced here too so a
            # bare runtime stub in tests cannot bypass it.
            if self._runtime is None:
                raise HTTPException(status_code=409, detail="Voice runtime has not started")
            if getattr(self._runtime, "kids_controls_locked", False):
                raise HTTPException(status_code=423, detail="Looking is unavailable while Kids Mode is active")
            return self._runtime

        def _owner_authority(request: Request) -> Callable[[], bool]:
            """Bind the exact paired device that admitted this request; revocation mid-look fails closed.

            A newly paired device is a different id, so it can never adopt an older request's result.
            """
            owner = getattr(request.state, "owner", None) or {}
            device_id = str(owner.get("id") or "")
            store = self.settings_app.state.owner_store

            class BoundOwnerSession:
                identity = device_id

                def __call__(self) -> bool:
                    return bool(device_id) and store.device_active(device_id)

            return BoundOwnerSession()

        @self.settings_app.post("/api/companion/look")
        def companion_look(request: CompanionLookRequest, http_request: Request) -> dict[str, object]:
            runtime = _companion_runtime()
            authority = _owner_authority(http_request)
            try:
                result = runtime.look_at_this(  # type: ignore[attr-defined]
                    request.question, origin="phone", authority=authority
                )
            except (ValueError, RuntimeError) as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            if not authority():
                raise HTTPException(status_code=409, detail="Owner session ended; the answer was discarded")
            return result

        @self.settings_app.post("/api/companion/look/follow-up")
        def companion_look_follow_up(request: CompanionLookRequest, http_request: Request) -> dict[str, object]:
            runtime = _companion_runtime()
            authority = _owner_authority(http_request)
            try:
                result = runtime.follow_up_look(  # type: ignore[attr-defined]
                    request.question, origin="phone", authority=authority
                )
            except (ValueError, RuntimeError) as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            if not authority():
                raise HTTPException(status_code=409, detail="Owner session ended; the answer was discarded")
            return result

        @self.settings_app.get("/api/companion/sources")
        def companion_sources() -> dict[str, object]:
            # Host-owned catalog of already-authorized identifiers; the robot never holds HA credentials.
            _companion_runtime()
            config = load_config()
            if not config.configured:
                return {
                    "ok": True,
                    "available": False,
                    "setup_needed": ["Connect the Hermes bridge in Settings first."],
                    "devices": [],
                    "calendars": [],
                    "enrollment": {"enabled": False},
                }
            client = HermesBridgeClient(config)
            try:
                return {"ok": True, **client.companion_sources()}
            except HermesBridgeError as exc:
                detail = str(exc)
                if "404" in detail or "405" in detail:
                    return {
                        "ok": True,
                        "available": False,
                        "setup_needed": ["Update the Hermes host bridge; it has no companion source catalog yet."],
                        "devices": [],
                        "calendars": [],
                        "enrollment": {"enabled": False},
                    }
                raise HTTPException(
                    status_code=502, detail="The Hermes host did not answer the source catalog"
                ) from exc
            finally:
                client.close()

        @self.settings_app.post("/api/companion/sources")
        def companion_sources_enroll(request: CompanionEnrollmentRequest) -> dict[str, object]:
            runtime = _companion_runtime()
            cancel = getattr(runtime, "cancel_contextual_offer", None)
            config = load_config()
            if not config.configured:
                raise HTTPException(status_code=409, detail="Connect the Hermes bridge in Settings first")
            # Durable local revocation precedes the network call, including ambiguous/time-out delivery.
            config = merge_config(config, {"companion_sources_revision": uuid.uuid4().hex})
            save_config(config)
            runtime._companion_teardown("sources_changed")
            if callable(cancel):
                cancel("sources_changed")
            client = HermesBridgeClient(config)
            try:
                result = client.enroll_companion_sources(
                    {**request.model_dump(), "source_revision": config.companion_sources_revision}
                )
                if callable(cancel):
                    cancel("sources_changed")
                return {"ok": True, **result}
            except HermesBridgeError as exc:
                raise HTTPException(status_code=409, detail=str(exc)[:200]) from exc
            finally:
                client.close()

        @self.settings_app.post("/api/companion/stop")
        def companion_stop() -> dict[str, object]:
            if self._runtime is None:
                raise HTTPException(status_code=409, detail="Voice runtime has not started")
            # Stop stays reachable under Kids lock; it only cancels the companion interaction.
            return self._runtime.companion_stop()  # type: ignore[attr-defined]

        @self.settings_app.get("/api/companion/status")
        def companion_status() -> dict[str, object]:
            runtime = _companion_runtime()
            return {"ok": True, **runtime.companion_owner_status()}  # type: ignore[attr-defined]

        @self.settings_app.post("/api/settings")
        def update_settings(update: SettingsUpdate) -> dict[str, object]:
            try:
                with config_transaction():
                    current = load_config()
                    changes = update.model_dump(exclude_none=True)
                    provided_key = changes.pop("current_api_key", None)
                    merged = merge_config(current, changes)
                    _authorize_credential_change(current, merged, provided_key)
                    path = save_config(merged)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            except OSError as exc:
                _LOGGER.error("Could not save Homebody settings: %s", exc)
                raise HTTPException(status_code=500, detail="Settings could not be saved on Reachy") from exc
            _LOGGER.info("Homebody settings updated at %s (secret values redacted)", path)
            media_fields = (
                "camera_enabled",
                "local_vision_enabled",
                "look_provider",
                "local_vision_url",
                "local_vision_model",
                "bridge_url",
                "api_key",
            )
            if self._runtime is not None and any(getattr(current, k) != getattr(merged, k) for k in media_fields):
                teardown = getattr(self._runtime, "_companion_teardown", None)
                if callable(teardown):
                    teardown("media_settings_changed")
            if self._runtime is not None:
                # Start, stop or move the hosted-agent listener; outside run() nothing listens.
                self._agent_listener.sync(merged)
            if self._runtime is not None and (not merged.camera_feed_enabled or not merged.camera_controls_enabled):
                revoke_camera_control = getattr(self._runtime, "revoke_camera_control", None)
                if callable(revoke_camera_control):
                    revoke_camera_control()
            if self._runtime is not None and not merged.camera_enabled:
                revoke_everyday_camera = getattr(self._runtime, "revoke_everyday_camera", None)
                if callable(revoke_everyday_camera):
                    revoke_everyday_camera()
            if not merged.motion_enabled or not merged.robot_tools_enabled:
                revoke_dance = getattr(self._runtime, "revoke_radio_motion", None)
                if callable(revoke_dance):
                    revoke_dance()
            sync_show_tell = getattr(self._runtime, "show_tell_sync_permission", None)
            if callable(sync_show_tell):
                # A saved camera revoke or Show and Tell opt-out cancels outstanding looks now.
                sync_show_tell(revoke=not merged.camera_enabled or not merged.kids_show_and_tell_enabled)
            if self._runtime is not None and not merged.contextual_offers_enabled:
                cancel_contextual_offer = getattr(self._runtime, "cancel_contextual_offer", None)
                if callable(cancel_contextual_offer):
                    cancel_contextual_offer("contextual_offers_disabled")
            if self._runtime is not None and (not merged.shared_physical_context_enabled or not merged.camera_enabled):
                stop_presentation = getattr(self._runtime, "stop_presentation_window", None)
                if callable(stop_presentation):
                    stop_presentation("shared_physical_context_disabled")
            return {
                "ok": True,
                "config": merged.redacted_dict(),
                "note": (
                    "Connection and conversation settings apply on the next wake. "
                    "Wake-model tuning applies after an app restart."
                ),
            }

        @self.settings_app.post("/api/agent/profile")
        def set_agent_profile(
            update: AgentProfileRequest,
            x_reachy_adult_ui: str = Header(default=""),
        ) -> dict[str, object]:
            if not owner_authenticated.get() and x_reachy_adult_ui != "unlocked":
                raise HTTPException(status_code=403, detail="An unlocked adult UI action is required")
            if self._runtime is None:
                raise HTTPException(status_code=409, detail="Voice runtime has not started")
            try:
                agent = self._runtime.set_capability_profile(
                    update.profile, adult_ui_unlocked=True, park_native=update.preserve_work
                )
                with config_transaction():
                    save_config(
                        merge_config(
                            load_config(),
                            {
                                "capability_profile": update.profile,
                                "assistant_mode": "workspace" if update.profile == "agent" else "everyday",
                                "assistant_mode_notice": "",
                            },
                        )
                    )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            except RuntimeError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            return {"ok": True, "agent": agent}

        @self.settings_app.post("/api/agent/stop")
        def stop_agent() -> dict[str, object]:
            if self._runtime is None:
                raise HTTPException(status_code=409, detail="Voice runtime has not started")
            return {"ok": True, "agent": self._runtime.cancel_agent_work("stopped")}

        @self.settings_app.post("/api/voice/stop")
        def stop_speaking() -> dict[str, object]:
            """Stop speaking: end the voice turn and late results; native project work continues."""
            if self._runtime is None:
                raise HTTPException(status_code=409, detail="Voice runtime has not started")
            return {"ok": True, "agent": self._runtime.stop_speaking()}

        @self.settings_app.get("/api/voice/timings")
        def voice_timings() -> JSONResponse:
            if not owner_authenticated.get():
                raise HTTPException(status_code=401, detail="A paired owner device is required")
            if self._runtime is None:
                raise HTTPException(status_code=409, detail="Voice runtime has not started")
            return JSONResponse({"turns": self._runtime.voice_timings()}, headers={"Cache-Control": "no-store"})

        @self.settings_app.get("/api/everyday/capabilities")
        def everyday_capabilities() -> JSONResponse:
            if not owner_authenticated.get():
                raise HTTPException(status_code=401, detail="A paired owner device is required")
            client = HermesBridgeClient(load_config())
            try:
                payload = client.everyday_capabilities()
            except Exception as exc:
                raise HTTPException(status_code=502, detail="Everyday status is unavailable from the bridge") from exc
            finally:
                client.close()
            if self._runtime is not None:
                local = getattr(self._runtime, "everyday_local_capabilities", None)
                if callable(local):
                    payload["local"] = local()
            return JSONResponse(payload, headers={"Cache-Control": "no-store"})

        @self.settings_app.get("/api/agent/workspace/native-badge")
        def native_work_badge() -> JSONResponse:
            """Status-only running-work badge, available in Everyday without native authority."""
            if not owner_authenticated.get():
                raise HTTPException(status_code=401, detail="A paired owner device is required")
            client = HermesBridgeClient(load_config())
            try:
                payload = client.native_badge()
            except Exception as exc:
                raise HTTPException(status_code=502, detail="Project work status is unavailable") from exc
            finally:
                client.close()
            return JSONResponse(payload, headers={"Cache-Control": "no-store"})

        @self.settings_app.get("/api/agent/capabilities")
        def agent_capabilities() -> dict[str, object]:
            try:
                client = HermesBridgeClient(load_config())
                try:
                    return {"capabilities": client.agent_capabilities()}
                finally:
                    client.close()
            except Exception as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc

        def workspace_runtime() -> HermesVoiceRuntime:
            if not owner_authenticated.get():
                raise HTTPException(status_code=401, detail="A paired owner device is required")
            if self._runtime is None:
                raise HTTPException(status_code=409, detail="Voice runtime has not started")
            return self._runtime

        install_native_workspace_routes(
            self.settings_app,
            workspace_runtime,
            load_config,
            lambda config: HermesBridgeClient(config),
        )

        def workspace_payload(action: str) -> JSONResponse:
            try:
                runtime = workspace_runtime()
                payload = runtime.workspace(action)
                if action == "clear":
                    runtime.clear_native_workspace()
            except RuntimeError as exc:
                raise HTTPException(status_code=423, detail=str(exc)) from exc
            return JSONResponse(payload, headers={"Cache-Control": "no-store"})

        @self.settings_app.get("/api/agent/workspace")
        def agent_workspace() -> JSONResponse:
            return workspace_payload("read")

        @self.settings_app.post("/api/agent/workspace/start")
        def agent_workspace_start() -> JSONResponse:
            return workspace_payload("start")

        @self.settings_app.post("/api/agent/workspace/clear")
        def agent_workspace_clear() -> JSONResponse:
            return workspace_payload("clear")

        @self.settings_app.get("/api/agent/activity")
        def agent_activity(
            x_reachy_adult_ui: str = Header(default=""),
        ) -> dict[str, object]:
            if not owner_authenticated.get() and x_reachy_adult_ui != "unlocked":
                raise HTTPException(status_code=403, detail="An unlocked adult UI action is required")
            if self._runtime is None:
                raise HTTPException(status_code=409, detail="Voice runtime has not started")
            # Timeline reads must remain available while a voice request is active;
            # do not claim the runtime's single owner-request slot just to poll it.
            # The generation check below still prevents private activity crossing a
            # Kids/profile/privacy transition while this request is in flight.
            context = self._runtime.agent_broker_context(explicit_private_intent=True)
            if context.capability_profile != "agent" or context.kids_mode_active:
                raise HTTPException(status_code=423, detail="Agent activity is unavailable")
            request_id = f"agent-activity-{secrets.token_hex(8)}"
            try:
                client = HermesBridgeClient(load_config())
                try:
                    # The bridge may have restarted since the profile was selected.
                    # Re-publish the same authoritative generation before this
                    # read-only poll; equal-generation/equal-state updates do not
                    # cancel the active voice task.
                    client.establish_agent_session(context)
                    activity = client.agent_activity(context, request_id=request_id)
                finally:
                    client.close()
                if not self._runtime.agent_session_is_current(context.session_generation):
                    raise HTTPException(status_code=423, detail="Agent activity became stale")
                return {"activity": activity}
            except HTTPException:
                raise
            except Exception as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc

        @self.settings_app.post("/api/agent/run/preview")
        def preview_agent_run(
            request: AgentRunPreviewRequest,
            x_reachy_adult_ui: str = Header(default=""),
        ) -> dict[str, object]:
            if not owner_authenticated.get() and x_reachy_adult_ui != "unlocked":
                raise HTTPException(status_code=403, detail="An unlocked adult UI action is required")
            if self._runtime is None:
                raise HTTPException(status_code=409, detail="Voice runtime has not started")
            request_id = ""
            context = None
            try:
                request_id, context = self._runtime._begin_agent_request("Agent 0.5 plan preview")
                client = HermesBridgeClient(load_config())
                try:
                    client.establish_agent_session(context)
                    run = client.preview_agent_run(request.goal, context, request_id=request_id)
                finally:
                    client.close()
                if not self._runtime._finish_agent_request(request_id, context.session_generation, succeeded=True):
                    raise HTTPException(status_code=423, detail="Agent run preview became stale")
                self._runtime.record_agent_run_event("previewed", run)
                return {"run": run}
            except RuntimeError as exc:
                raise HTTPException(status_code=423, detail=str(exc)) from exc
            except HTTPException:
                raise
            except Exception as exc:
                if request_id and context is not None:
                    self._runtime._finish_agent_request(request_id, context.session_generation, succeeded=False)
                raise HTTPException(status_code=502, detail=str(exc)) from exc

        def agent_run_action(
            action: str,
            request: AgentRunRequest,
            x_reachy_adult_ui: str,
        ) -> dict[str, object]:
            if not owner_authenticated.get() and x_reachy_adult_ui != "unlocked":
                raise HTTPException(status_code=403, detail="An unlocked adult UI action is required")
            if self._runtime is None:
                raise HTTPException(status_code=409, detail="Voice runtime has not started")
            context = self._runtime.agent_broker_context(explicit_private_intent=True)
            if context.capability_profile != "agent" or context.kids_mode_active:
                raise HTTPException(status_code=423, detail="Agent run control is unavailable")
            try:
                client = HermesBridgeClient(load_config())
                try:
                    run = client.agent_run_action(
                        action,
                        request.run_id,
                        context,
                        step_id=request.step_id,
                    )
                finally:
                    client.close()
            except Exception as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc
            if not self._runtime.agent_session_is_current(context.session_generation):
                raise HTTPException(status_code=423, detail="Agent run result became stale")
            if action != "status":
                self._runtime.record_agent_run_event(action, run)
            return {"run": run}

        @self.settings_app.post("/api/agent/run/current")
        def agent_run_current(
            x_reachy_adult_ui: str = Header(default=""),
        ) -> dict[str, object]:
            if not owner_authenticated.get() and x_reachy_adult_ui != "unlocked":
                raise HTTPException(status_code=403, detail="An unlocked adult UI action is required")
            if self._runtime is None:
                raise HTTPException(status_code=409, detail="Voice runtime has not started")
            context = self._runtime.agent_broker_context(explicit_private_intent=True)
            if context.capability_profile != "agent" or context.kids_mode_active:
                raise HTTPException(status_code=423, detail="Agent run control is unavailable")
            try:
                client = HermesBridgeClient(load_config())
                try:
                    run = client.current_agent_run(context)
                finally:
                    client.close()
            except Exception as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc
            if not self._runtime.agent_session_is_current(context.session_generation):
                raise HTTPException(status_code=423, detail="Agent run result became stale")
            return {"run": run}

        @self.settings_app.post("/api/agent/run/status")
        def agent_run_status(
            request: AgentRunRequest,
            x_reachy_adult_ui: str = Header(default=""),
        ) -> dict[str, object]:
            return agent_run_action("status", request, x_reachy_adult_ui)

        @self.settings_app.post("/api/agent/run/start")
        def agent_run_start(
            request: AgentRunRequest,
            x_reachy_adult_ui: str = Header(default=""),
        ) -> dict[str, object]:
            return agent_run_action("start", request, x_reachy_adult_ui)

        @self.settings_app.post("/api/agent/run/approve")
        def agent_run_approve(
            request: AgentRunRequest,
            x_reachy_adult_ui: str = Header(default=""),
        ) -> dict[str, object]:
            if not request.step_id:
                raise HTTPException(status_code=422, detail="step_id is required for approval")
            return agent_run_action("approve", request, x_reachy_adult_ui)

        @self.settings_app.post("/api/agent/run/pause")
        def agent_run_pause(
            request: AgentRunRequest,
            x_reachy_adult_ui: str = Header(default=""),
        ) -> dict[str, object]:
            return agent_run_action("pause", request, x_reachy_adult_ui)

        @self.settings_app.post("/api/agent/run/resume")
        def agent_run_resume(
            request: AgentRunRequest,
            x_reachy_adult_ui: str = Header(default=""),
        ) -> dict[str, object]:
            return agent_run_action("resume", request, x_reachy_adult_ui)

        @self.settings_app.post("/api/agent/run/cancel")
        def agent_run_cancel(
            request: AgentRunRequest,
            x_reachy_adult_ui: str = Header(default=""),
        ) -> dict[str, object]:
            return agent_run_action("cancel", request, x_reachy_adult_ui)

        @self.settings_app.post("/api/agent/approve")
        def approve_agent_action(
            request: AgentApprovalRequest,
            x_reachy_adult_ui: str = Header(default=""),
        ) -> dict[str, object]:
            """Approve one exact action body; edits require a new approval."""
            if not owner_authenticated.get() and x_reachy_adult_ui != "unlocked":
                raise HTTPException(status_code=403, detail="An unlocked adult UI action is required")
            if self._runtime is None:
                raise HTTPException(status_code=409, detail="Voice runtime has not started")
            context = self._runtime.agent_broker_context(explicit_private_intent=True)
            if context.capability_profile != "agent" or context.kids_mode_active:
                raise HTTPException(status_code=423, detail="Agent approval is unavailable")
            client = HermesBridgeClient(load_config())
            try:
                result = client.approve_agent_action(
                    request.capability_id,
                    request.arguments,
                    context,
                )
            except Exception as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc
            finally:
                client.close()
            if not self._runtime.agent_session_is_current(context.session_generation):
                raise HTTPException(status_code=423, detail="Agent approval became stale")
            return {
                "ok": True,
                "capability_id": result.capability_id,
                "data": result.data,
                "verified": result.side_effect,
            }

        @self.settings_app.get("/api/agent/pending-approval")
        def pending_agent_approval(
            x_reachy_adult_ui: str = Header(default=""),
        ) -> dict[str, object]:
            if not owner_authenticated.get() and x_reachy_adult_ui != "unlocked":
                raise HTTPException(status_code=403, detail="An unlocked adult UI action is required")
            if self._runtime is None:
                raise HTTPException(status_code=409, detail="Voice runtime has not started")
            context = self._runtime.agent_broker_context(explicit_private_intent=True)
            if context.capability_profile != "agent" or context.kids_mode_active:
                raise HTTPException(status_code=423, detail="Agent approval is unavailable")
            client = HermesBridgeClient(load_config())
            try:
                pending = client.pending_agent_approval(context)
            except Exception as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc
            finally:
                client.close()
            if not self._runtime.agent_session_is_current(context.session_generation):
                raise HTTPException(status_code=423, detail="Agent approval became stale")
            return {"pending_approval": pending}

        @self.settings_app.post("/api/agent/approve-pending")
        def approve_pending_agent_action(
            request: AgentPendingApprovalRequest,
            x_reachy_adult_ui: str = Header(default=""),
        ) -> dict[str, object]:
            if not owner_authenticated.get() and x_reachy_adult_ui != "unlocked":
                raise HTTPException(status_code=403, detail="An unlocked adult UI action is required")
            if self._runtime is None:
                raise HTTPException(status_code=409, detail="Voice runtime has not started")
            context = self._runtime.agent_broker_context(explicit_private_intent=True)
            if context.capability_profile != "agent" or context.kids_mode_active:
                raise HTTPException(status_code=423, detail="Agent approval is unavailable")
            client = HermesBridgeClient(load_config())
            try:
                result = client.approve_pending_agent_action(request.draft_id, context)
            except Exception as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc
            finally:
                client.close()
            if not self._runtime.agent_session_is_current(context.session_generation):
                raise HTTPException(status_code=423, detail="Agent approval became stale")
            return {"ok": True, "data": result.get("data"), "verified": True}

        @self.settings_app.post("/api/agent/reminder-delivery")
        def deliver_agent_reminder(
            request: AgentReminderDeliveryRequest,
            authorization: str = Header(default=""),
        ) -> dict[str, object]:
            api_key = load_config().api_key
            if not api_key:
                raise HTTPException(status_code=503, detail="Reminder delivery authentication is not configured")
            if not secrets.compare_digest(authorization, f"Bearer {api_key}"):
                raise HTTPException(status_code=401, detail="Unauthorized")
            if self._runtime is None:
                raise HTTPException(status_code=409, detail="Voice runtime has not started")
            kids = self._runtime.status().get("kids_mode", {})
            if isinstance(kids, dict) and (kids.get("active") or kids.get("locked")):
                raise HTTPException(status_code=423, detail="Reminder delivery is blocked by Kids Mode")
            try:
                queued = self._runtime.queue_announcement(
                    request.text,
                    behavior="voice_only",
                    repeat=1,
                    pause_seconds=0.0,
                )
            except (ValueError, RuntimeError) as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            return {"ok": True, "item_id": request.item_id, "delivery": queued}

        @self.settings_app.post("/api/agent/report")
        def deliver_agent_report(
            request: AgentReportRequest,
            authorization: str = Header(default=""),
        ) -> dict[str, object]:
            api_key = load_config().api_key
            if not api_key:
                raise HTTPException(status_code=503, detail="Report authentication is not configured")
            if not secrets.compare_digest(authorization, f"Bearer {api_key}"):
                raise HTTPException(status_code=401, detail="Unauthorized")
            if self._runtime is None:
                raise HTTPException(status_code=409, detail="Voice runtime has not started")
            try:
                state = self._runtime.give_report(request.item_id, text=request.text.strip(), notice=request.notice)
            except (ValueError, RuntimeError) as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            return {"ok": True, "state": state}

        @self.settings_app.post("/api/live-view/start")
        def start_live_view() -> dict[str, object]:
            if self._runtime is None:
                raise HTTPException(status_code=409, detail="Voice runtime has not started")
            try:
                return self._runtime.request_live_view()
            except RuntimeError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc

        @self.settings_app.post("/api/live-view/stop")
        def stop_live_view() -> dict[str, object]:
            if self._runtime is None:
                raise HTTPException(status_code=409, detail="Voice runtime has not started")
            return self._runtime.stop_live_view()

        @self.settings_app.post("/api/agent-connection/retry")
        def retry_agent_connection() -> dict[str, object]:
            runtime = self._runtime.status() if self._runtime is not None else {}
            if runtime.get("kids_mode", {}).get("locked") is True:
                raise HTTPException(status_code=423, detail="Adult settings are locked")
            self._agent_connection.invalidate()
            return self._agent_connection.snapshot(load_config())

        @self.settings_app.post("/api/test-connection")
        def test_connection(update: SettingsUpdate | None = None) -> dict[str, object]:
            try:
                config: AppConfig = load_config()
                if update is not None:
                    config = merge_config(config, update.model_dump(exclude_none=True))
                if not config.configured:
                    raise HTTPException(
                        status_code=409, detail="Connect your agent first, or enter its bridge URL and API key."
                    )
                client = HermesBridgeClient(config)
                try:
                    health = client.health()
                finally:
                    client.close()
                return {"ok": True, "health": health}
            except HTTPException:
                raise
            except Exception as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc

        @self.settings_app.get("/api/models")
        def models() -> dict[str, object]:
            config = load_config()
            if not config.configured:
                return {
                    "configured": False,
                    "detail": "Connect your agent to load models and voices.",
                    "models": [],
                    "health": {},
                }
            try:
                client = HermesBridgeClient(config)
                try:
                    return {"models": client.models(), "health": client.health()}
                finally:
                    client.close()
            except Exception as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc

        @self.settings_app.get("/api/voice-options")
        def voice_options() -> dict[str, object]:
            config = load_config()
            if not config.configured:
                return {
                    "configured": False,
                    "detail": "Connect your agent to load models and voices.",
                    "stt": [],
                    "tts": [],
                }
            try:
                client = HermesBridgeClient(config)
                try:
                    options = client.voice_options()
                finally:
                    client.close()
            except Exception as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc
            # The on-robot provider is local to Reachy, never a bridge-offered route.
            stt = [
                item for item in options.get("stt") or [] if not (isinstance(item, dict) and item.get("id") == "robot")
            ]
            stt.append(
                {
                    "id": "robot",
                    "label": "On Reachy (on-device)",
                    "models": [],
                    "provisioned": RobotSttClient().provisioned(),
                }
            )
            return {**options, "stt": stt}

        @self.settings_app.post("/api/camera/test")
        def test_camera(request: ConfirmationRequest) -> dict[str, object]:
            if request.confirm.strip().lower() != "camera":
                raise HTTPException(status_code=400, detail="Confirmation must be 'camera'")
            if self._runtime is None:
                raise HTTPException(status_code=409, detail="Voice runtime has not started")
            try:
                return {"ok": True, **self._runtime.test_camera()}
            except RuntimeError as exc:
                raise HTTPException(status_code=503, detail=str(exc)) from exc

        @self.settings_app.post("/api/camera/snapshot")
        def camera_snapshot(
            request: ConfirmationRequest,
            authorization: str = Header(default=""),
        ) -> Response:
            api_key = load_config().api_key
            if not api_key:
                raise HTTPException(status_code=503, detail="Camera snapshot authentication is not configured")
            if not secrets.compare_digest(authorization, f"Bearer {api_key}"):
                raise HTTPException(status_code=401, detail="Unauthorized")
            if request.confirm.strip().lower() != "camera":
                raise HTTPException(status_code=400, detail="Confirmation must be 'camera'")
            if self._runtime is None:
                raise HTTPException(status_code=409, detail="Voice runtime has not started")
            try:
                jpeg = self._runtime.camera_snapshot()
            except RuntimeError as exc:
                raise HTTPException(status_code=503, detail=str(exc)) from exc
            return Response(
                content=jpeg,
                media_type="image/jpeg",
                headers={"Cache-Control": "no-store", "Content-Disposition": "inline"},
            )

        @self.settings_app.post("/mcp", include_in_schema=False)
        async def mcp_endpoint(request: Request) -> Response:
            """Model Context Protocol over Streamable HTTP, answered with plain JSON (stateless)."""
            config = load_config()
            if not config.mcp_enabled or not config.mcp_token_sha256:
                return JSONResponse(status_code=404, content={"detail": "Agent access (MCP) is turned off"})
            origin = request.headers.get("origin", "")
            if origin and not _same_origin(origin, request):
                return JSONResponse(status_code=403, content={"detail": "Cross-origin MCP requests are not allowed"})
            scheme, _, token = request.headers.get("authorization", "").partition(" ")
            # Home network only, with the static token. Hosted agents sign in on the public listener.
            if scheme.lower() != "bearer" or not token_matches(token.strip(), config.mcp_token_sha256):
                return JSONResponse(
                    status_code=401,
                    content={"detail": "A valid Homebody MCP token is required"},
                    headers={"WWW-Authenticate": 'Bearer realm="homebody"'},
                )
            return await self._answer_mcp(request, config)

        @self.settings_app.get("/mcp", include_in_schema=False)
        @self.settings_app.delete("/mcp", include_in_schema=False)
        def mcp_no_stream() -> Response:
            # Stateless server: no server-initiated SSE stream and no sessions to delete.
            return Response(status_code=405, headers={"Allow": "POST"})

        @self.settings_app.get("/api/mcp/status")
        def mcp_status() -> dict[str, object]:
            config = load_config()
            return {
                "ok": True,
                "enabled": config.mcp_enabled,
                "vision_enabled": config.mcp_vision_enabled,
                "token_configured": bool(config.mcp_token_sha256),
                "endpoint_path": "/mcp",
                "oauth_enabled": config.mcp_oauth_enabled,
                "public_url": config.mcp_public_url,
                "public_listener": self._agent_listener.status(),
                "oauth": self._oauth.public_status(),
                **self._mcp.status(),
            }

        def _require_owner(provided: str) -> AppConfig:
            current = load_config()
            if (
                not owner_authenticated.get()
                and current.api_key
                and not secrets.compare_digest(provided.strip(), current.api_key)
            ):
                raise HTTPException(status_code=403, detail="Enter the current API key to manage agent access")
            return current

        # -- agent-led setup: the owner's agent connects itself (see agent_setup.py) -------------------

        @self.settings_app.post("/api/agent-setup/start")
        def agent_setup_start(request: AgentSetupStartRequest, http_request: Request) -> dict[str, object]:
            """Create a one-time setup code and the message the owner pastes to their agent."""
            _require_owner(request.current_api_key)
            code = self._agent_setup.start(request.backend, mcp=request.mcp)
            base = robot_url(http_request.headers.get("host", ""), http_request.url.scheme)
            return {
                "ok": True,
                "code": code,
                "message": setup_message(request.backend, base, code, mcp=request.mcp),
                "guide_url": f"{base}/agent-setup/{request.backend}.md",
                **self._agent_setup.status(),
            }

        @self.settings_app.post("/api/agent-setup/cancel")
        def agent_setup_cancel(request: McpTokenRequest) -> dict[str, object]:
            _require_owner(request.current_api_key)
            self._agent_setup.cancel()
            return {"ok": True, **self._agent_setup.status()}

        @self.settings_app.get("/api/agent-setup/status")
        def agent_setup_status() -> dict[str, object]:
            # The agent checks this from its own machine before pairing, without an Owner session,
            # so guests see only the setup state; the bridge address and errors stay Owner-only.
            status = self._agent_setup.status()
            if not owner_authenticated.get():
                status = {k: v for k, v in status.items() if k in _AGENT_SETUP_PUBLIC_STATUS}
            return status

        @self.settings_app.get("/agent-setup/{backend}.md", include_in_schema=False)
        def agent_setup_guide(backend: str, request: Request) -> PlainTextResponse:
            try:
                guide = render_guide(backend, robot_url(request.headers.get("host", ""), request.url.scheme))
            except FileNotFoundError as exc:
                raise HTTPException(status_code=404, detail="Unknown agent") from exc
            return PlainTextResponse(
                guide, media_type="text/markdown; charset=utf-8", headers={"Cache-Control": "no-store"}
            )

        @self.settings_app.get("/agent-setup/bridge/manifest.json", include_in_schema=False)
        def agent_setup_bridge_manifest() -> dict[str, object]:
            from . import __version__  # noqa: PLC0415

            return {"homebody_version": __version__, "files": bridge_manifest()}

        @self.settings_app.get("/agent-setup/bridge/{name}", include_in_schema=False)
        def agent_setup_bridge_file(name: str) -> FileResponse:
            try:
                path = bridge_file(name)
            except FileNotFoundError as exc:
                raise HTTPException(status_code=404, detail="Not a bridge file") from exc
            return FileResponse(path, media_type="text/plain; charset=utf-8", headers={"Cache-Control": "no-store"})

        @self.settings_app.post("/api/agent-setup/pair")
        async def agent_setup_pair(request: Request) -> JSONResponse:
            """The agent finishes setup: setup code + its bridge address and key. Saved only once verified."""
            body = await request.body()
            if len(body) > _AGENT_SETUP_MAX_BODY_BYTES:
                return JSONResponse(status_code=413, content={"ok": False, "error": "Request too large"})
            try:
                payload = json.loads(body or b"{}")
                if not isinstance(payload, dict):
                    raise SetupError("Send a JSON object")
                code, backend, bridge, key = AgentSetup.validate_pair_request(payload)
                self._agent_setup.redeem(code, backend)
                try:
                    health = await run_in_threadpool(probe_bridge, bridge, key, backend)
                except SetupError as exc:
                    self._agent_setup.record_error(str(exc))
                    raise
                mcp_token = ""
                with config_transaction():
                    current = load_config()
                    changes: dict[str, object] = {"bridge_url": bridge, "api_key": key}
                    if self._agent_setup.status().get("mcp"):
                        mcp_token = new_token()
                        changes.update(mcp_enabled=True, mcp_token_sha256=token_digest(mcp_token))
                    save_config(merge_config(current, changes))
                self._agent_setup.complete(bridge, agent_name=str(payload.get("agent_name") or ""))
            except json.JSONDecodeError:
                return JSONResponse(status_code=400, content={"ok": False, "error": "Send a JSON object"})
            except SetupError as exc:
                return JSONResponse(status_code=exc.status, content={"ok": False, "error": str(exc)})
            except (OSError, ValueError) as exc:
                return JSONResponse(status_code=500, content={"ok": False, "error": f"Could not save: {exc}"})
            _LOGGER.info("Agent setup paired %s at %s", backend, bridge)
            answer: dict[str, object] = {
                "ok": True,
                "message": "Reachy is connected. Say 'Hey Homebody' to talk.",
                "realtime_available": bool(health.get("realtime_available")),
            }
            if mcp_token:
                base = robot_url(request.headers.get("host", ""), request.url.scheme)
                answer["mcp"] = {
                    "url": f"{base}/mcp",
                    "headers": {"Authorization": f"Bearer {mcp_token}"},
                    "note": "Shown once. Store it only in your own MCP configuration.",
                }
            return JSONResponse(answer, headers={"Cache-Control": "no-store"})

        @self.settings_app.post("/api/mcp/token")
        def mcp_create_token(request: McpTokenRequest) -> dict[str, object]:
            """Issue a new MCP token (replacing any old one). It is shown once and stored only as a hash."""
            with config_transaction():
                current = _require_owner(request.current_api_key)
                token = new_token()
                try:
                    save_config(merge_config(current, {"mcp_token_sha256": token_digest(token)}))
                except (OSError, ValueError) as exc:
                    raise HTTPException(status_code=500, detail=f"Could not save the token: {exc}") from exc
            return {"ok": True, "token": token, "endpoint_path": "/mcp"}

        @self.settings_app.post("/api/mcp/token/revoke")
        def mcp_revoke_token(request: McpTokenRequest) -> dict[str, object]:
            with config_transaction():
                current = _require_owner(request.current_api_key)
                try:
                    save_config(merge_config(current, {"mcp_token_sha256": ""}))
                except (OSError, ValueError) as exc:
                    raise HTTPException(status_code=500, detail=f"Could not revoke the token: {exc}") from exc
            return {"ok": True, "token_configured": False}

        @self.settings_app.post("/api/mcp/oauth/approve")
        def mcp_oauth_approve(request: McpOAuthDecisionRequest) -> dict[str, object]:
            """Approve one specific hosted-agent request; its consent page then lets the agent continue."""
            config = _require_owner(request.current_api_key)
            if not (config.mcp_enabled and config.mcp_oauth_enabled):
                raise HTTPException(status_code=409, detail="Turn on agent access and agent sign-in first")
            try:
                self._oauth.owner_decide(request.pending_id, approve=True)
            except OAuthError as exc:
                raise HTTPException(status_code=409, detail=exc.description) from exc
            return {"ok": True, **self._oauth.public_status()}

        @self.settings_app.post("/api/mcp/oauth/deny")
        def mcp_oauth_deny(request: McpOAuthDecisionRequest) -> dict[str, object]:
            _require_owner(request.current_api_key)
            try:
                self._oauth.owner_decide(request.pending_id, approve=False)
            except OAuthError as exc:
                raise HTTPException(status_code=409, detail=exc.description) from exc
            return {"ok": True, **self._oauth.public_status()}

        @self.settings_app.post("/api/mcp/oauth/disconnect")
        def mcp_oauth_disconnect(request: McpTokenRequest) -> dict[str, object]:
            _require_owner(request.current_api_key)
            self._oauth.disconnect_all()
            return {"ok": True, **self._oauth.public_status()}

        @self.settings_app.post("/api/vision/describe")
        def describe_camera_view(
            request: VisionQuestionRequest,
            authorization: str = Header(default=""),
        ) -> dict[str, object]:
            # A description reveals what the camera sees. An owner session
            # authorises it directly; otherwise the raw bridge key is required.
            api_key = load_config().api_key
            if not api_key:
                raise HTTPException(
                    status_code=503,
                    detail="Connect your agent in Settings first. The Ask box uses the bridge API key.",
                )
            if not owner_authenticated.get() and not secrets.compare_digest(authorization, f"Bearer {api_key}"):
                raise HTTPException(
                    status_code=401,
                    detail="Pair this device as Owner, or enter the bridge API key.",
                )
            if self._runtime is None:
                raise HTTPException(status_code=409, detail="Voice runtime has not started")
            try:
                return {"ok": True, **self._runtime.describe_camera_view(request.question)}
            except RuntimeError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc

        @self.settings_app.post("/api/vision/test")
        def test_local_vision(request: LocalVisionTestRequest) -> dict[str, object]:
            # Test the values in the form before they are saved.
            updates = {
                key: value
                for key, value in request.model_dump(exclude={"current_api_key"}).items()
                if value is not None
            }
            current = load_config()
            try:
                config = merge_config(current, updates)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            # Probing an unsaved URL makes Reachy fetch from it, so it needs the same key as saving it.
            _authorize_credential_change(current, config, request.current_api_key)
            try:
                with LocalVisionClient(config.local_vision_url, config.local_vision_model, timeout=10.0) as client:
                    return {"ok": True, **client.health()}
            except LocalVisionError as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc

        @self.settings_app.post("/api/announcements")
        def create_announcement(request: AnnouncementRequest) -> dict[str, object]:
            if self._runtime is None:
                raise HTTPException(status_code=409, detail="Voice runtime has not started")
            try:
                return self._runtime.queue_announcement(
                    request.text,
                    provider=request.provider,
                    model=request.model,
                    voice=request.voice,
                    behavior=request.behavior,
                    repeat=request.repeat,
                    pause_seconds=request.pause_seconds,
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            except RuntimeError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc

        @self.settings_app.post("/api/announcements/stop")
        def stop_announcements(request: AnnouncementStopRequest) -> dict[str, object]:
            if self._runtime is None:
                raise HTTPException(status_code=409, detail="Voice runtime has not started")
            return self._runtime.stop_announcements(clear_queue=request.clear_queue)

        @self.settings_app.post("/api/kids/start")
        def start_kids_mode(request: KidsModeRequest) -> dict[str, object]:
            if self._runtime is None:
                raise HTTPException(status_code=409, detail="Voice runtime has not started")
            config = load_config()
            if not config.configured:
                raise HTTPException(status_code=409, detail="Configure the Hermes bridge first")
            client = HermesBridgeClient(config)
            try:
                try:
                    health = client.health()
                except Exception as exc:
                    raise HTTPException(status_code=502, detail=str(exc)) from exc
            finally:
                client.close()
            if health.get("kids_chat_available") is not True:
                raise HTTPException(
                    status_code=409,
                    detail="Kids Mode requires the private moderated child bridge route",
                )
            if health.get("kids_tts_streaming_available") is not True:
                raise HTTPException(
                    status_code=409,
                    detail="Kids Mode requires ElevenLabs Flash streaming on the private bridge",
                )
            if request.language in SESSION_VOICE_LANGUAGES:
                # Only this language's own voice proof counts; never an English, Dutch or legacy proof.
                proofs = health.get("kids_voice_proofs")
                if not valid_kids_voice_proof(proofs.get(request.language) if isinstance(proofs, dict) else None):
                    name = LANGUAGE_NAMES[request.language]
                    raise HTTPException(
                        status_code=409,
                        detail=f"Kids Mode {name} voice is not configured on the Hermes host",
                    )
            try:
                profile = KidsProfile(**request.model_dump())
                kids_mode = self._runtime.start_kids_mode(profile)
                # Re-read: `config` was loaded before the bridge health check and Kids start.
                with config_transaction():
                    save_config(merge_config(load_config(), {"capability_profile": "conversation"}))
                return {"ok": True, "kids_mode": kids_mode}
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            except RuntimeError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc

        @self.settings_app.post("/api/kids/stop")
        def stop_kids_mode() -> dict[str, object]:
            if self._runtime is None:
                raise HTTPException(status_code=409, detail="Voice runtime has not started")
            try:
                return {
                    "ok": True,
                    "kids_mode": self._runtime.stop_kids_mode(reason="parent", fold=True),
                }
            except RuntimeError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc

        @self.settings_app.post("/api/kids/host/select")
        def kids_host_select(request: KidsHostSelectRequest) -> dict[str, object]:
            # Owner-only caregiver control: choose the next game; only this may grant I Spy camera.
            if self._runtime is None:
                raise HTTPException(status_code=409, detail="Voice runtime has not started")
            try:
                kids_mode = self._runtime.kids_host_select(
                    request.activity,
                    camera_consent=request.camera_consent,
                )
                return {"ok": True, "kids_mode": kids_mode}
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            except RuntimeError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc

        # Explicit Owner-only attachment to the standalone household tool surface.
        # Uses saved host settings; never starts a second robot or Hermes runtime.
        from .household_client import install_household_connection_routes

        install_household_connection_routes(self.settings_app, lambda: self._runtime, load_config)

        # One-time household setup: Owner pairing + same-origin CSRF come from the owner boundary;
        # pairing alone is not consent. Saving never captures, listens or starts a session.
        @self.settings_app.get("/api/household/setup")
        def household_setup_status() -> JSONResponse:
            return JSONResponse(household_status(load_config()), headers={"Cache-Control": "no-store"})

        @self.settings_app.post("/api/household/setup")
        def household_setup_apply(request: HouseholdSetupRequest) -> JSONResponse:
            if getattr(self._runtime, "kids_controls_locked", False):
                raise HTTPException(status_code=423, detail="Household setup is unavailable while Kids Mode is active")
            try:
                updates = household_updates(request)
                with config_transaction():
                    saved = merge_config(load_config(), updates)
                    save_config(saved)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            except OSError as exc:
                raise HTTPException(status_code=500, detail="The household setup could not be saved") from exc
            # Release the config lock before taking the runtime's playback ownership locks.
            if not saved.robot_tools_enabled or not saved.motion_enabled:
                revoke_dance = getattr(self._runtime, "revoke_radio_motion", None)
                if callable(revoke_dance):
                    revoke_dance()
            return JSONResponse(household_status(saved), headers={"Cache-Control": "no-store"})

        def _household_reduce(updates: dict[str, object], failure: str) -> JSONResponse:
            # Reductions are allowed even during Kids Mode. Fail closed in RAM first: a pending look
            # and any preapproved I Spy grant end before the file write can fail.
            if self._runtime is not None:
                for name in ("revoke_everyday_camera", "kids_revoke_preapproved_camera"):
                    revoke = getattr(self._runtime, name, None)
                    if callable(revoke):
                        revoke()
            try:
                with config_transaction():
                    saved = merge_config(load_config(), updates)
                    save_config(saved)
            except (OSError, ValueError) as exc:
                raise HTTPException(status_code=500, detail=failure) from exc
            return JSONResponse(household_status(saved), headers={"Cache-Control": "no-store"})

        @self.settings_app.post("/api/household/revoke")
        def household_setup_revoke() -> JSONResponse:
            return _household_reduce(household_revocation(), "The household revocation could not be saved")

        @self.settings_app.post("/api/household/camera-off")
        def household_camera_off() -> JSONResponse:
            # The explicit global off: every look, window and approval is inert until turned on again.
            return _household_reduce({"camera_enabled": False}, "Camera access could not be turned off")

        # Show and Tell: owner-only caregiver controls (pairing + same-origin CSRF from the owner
        # boundary). Responses are categorical booleans; never a session id, frame or description.
        @self.settings_app.post("/api/kids/show-and-tell/setting")
        def show_tell_setting(request: ShowAndTellSettingRequest) -> JSONResponse:
            # Persistent opt-out; it never widens Camera access for AI and never captures by itself.
            try:
                with config_transaction():
                    save_config(merge_config(load_config(), {"kids_show_and_tell_enabled": request.enabled}))
            except (OSError, ValueError) as exc:
                if not request.enabled and self._runtime is not None:
                    self._runtime.show_tell_sync_permission(revoke=True)  # fail closed in RAM anyway
                raise HTTPException(status_code=500, detail="The Show and Tell setting could not be saved") from exc
            state = (
                self._runtime.show_tell_sync_permission(revoke=not request.enabled)
                if self._runtime is not None and hasattr(self._runtime, "show_tell_sync_permission")
                else {"enabled": request.enabled}
            )
            return JSONResponse(state, headers={"Cache-Control": "no-store"})

        @self.settings_app.post("/api/kids/show-and-tell/look-now")
        def show_tell_look_now() -> JSONResponse:
            if self._runtime is None or not hasattr(self._runtime, "show_tell_look_now"):
                raise HTTPException(status_code=409, detail="Show and Tell is not available")
            try:
                return JSONResponse(self._runtime.show_tell_look_now(), headers={"Cache-Control": "no-store"})
            except ShowAndTellUnavailable as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from None

        @self.settings_app.get("/api/kids/ispy/input")
        def ispy_input_context() -> JSONResponse:
            context = self._runtime.ispy_input_context() if self._runtime else {"available": False, "token": ""}
            return JSONResponse(context, headers={"Cache-Control": "no-store"})

        @self.settings_app.post("/api/kids/ispy/guess")
        def ispy_guess(request: ISpyGuessRequest) -> JSONResponse:
            if not request.text.strip():
                raise HTTPException(status_code=400, detail="Enter an I Spy guess first")
            if self._runtime is None:
                raise HTTPException(status_code=409, detail="I Spy is not active")
            try:
                result = self._runtime.submit_ispy_guess(request.text, request.token)
                return JSONResponse(result, headers={"Cache-Control": "no-store"})
            except ISpyInputUnavailable as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except Exception as exc:
                # Never include a child guess or upstream/provider details in the browser error.
                raise HTTPException(
                    status_code=502, detail="I Spy could not complete this guess. Please try again."
                ) from exc

        @self.settings_app.get("/api/bluetooth/status")
        def bluetooth_status() -> dict[str, object]:
            return {"ok": True, **self._bluetooth.refresh()}

        @self.settings_app.post("/api/bluetooth/scan")
        def bluetooth_scan(request: BluetoothScanRequest) -> dict[str, object]:
            try:
                return {"ok": True, **self._bluetooth.scan(seconds=request.seconds)}
            except (RuntimeError, ValueError) as exc:
                raise HTTPException(status_code=503, detail=str(exc)) from exc

        @self.settings_app.post("/api/bluetooth/pair")
        def bluetooth_pair(request: BluetoothDeviceRequest) -> dict[str, object]:
            try:
                return {"ok": True, **self._bluetooth.pair(request.address)}
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            except RuntimeError as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc

        @self.settings_app.post("/api/bluetooth/connect")
        def bluetooth_connect(request: BluetoothDeviceRequest) -> dict[str, object]:
            try:
                return {"ok": True, **self._bluetooth.connect(request.address)}
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            except RuntimeError as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc

        @self.settings_app.post("/api/bluetooth/disconnect")
        def bluetooth_disconnect(request: BluetoothDeviceRequest) -> dict[str, object]:
            try:
                return {"ok": True, **self._bluetooth.disconnect(request.address)}
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            except RuntimeError as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc

        @self.settings_app.post("/api/bluetooth/remove")
        def bluetooth_remove(request: BluetoothDeviceRequest) -> dict[str, object]:
            try:
                return {"ok": True, **self._bluetooth.remove(request.address)}
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            except RuntimeError as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc

        @self.settings_app.get("/api/gpio/status")
        def gpio_status() -> dict[str, object]:
            try:
                return {"ok": True, **self._gpio_status()}
            except ValueError as exc:
                raise HTTPException(status_code=500, detail=str(exc)) from exc

        @self.settings_app.post("/api/gpio/buttons")
        def gpio_buttons(request: GpioButtonsRequest) -> dict[str, object]:
            updates = {
                "gpio_buttons_enabled": request.enabled,
                "gpio_green_pin": request.green_pin,
                "gpio_red_pin": request.red_pin,
                "gpio_long_press_seconds": request.long_press_seconds,
            }
            with self._gpio_config_lock:
                try:
                    with config_transaction():
                        config = merge_config(load_config(), updates)
                        save_config(config)
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
                except OSError as exc:
                    raise HTTPException(status_code=500, detail=f"Could not persist button setting: {exc}") from exc
                # Persist first: a reboot then matches what the owner chose, even if the lines are busy now.
                self._start_gpio_buttons(config)
                return {"ok": True, **self._gpio_status(config)}

        @self.settings_app.post("/api/bluetooth/gamepad")
        def bluetooth_gamepad(request: GamepadEnabledRequest) -> dict[str, object]:
            with self._gamepad_config_lock:
                try:
                    if request.enabled:
                        status = self._bluetooth.set_gamepad_enabled(True)
                        try:
                            with config_transaction():
                                save_config(merge_config(load_config(), {"gamepad_enabled": True}))
                        except Exception:
                            self._bluetooth.set_gamepad_enabled(False)
                            raise
                    else:
                        # Persist the fail-safe disabled state before stopping the reader.
                        with config_transaction():
                            save_config(merge_config(load_config(), {"gamepad_enabled": False}))
                        status = self._bluetooth.set_gamepad_enabled(False)
                    return {"ok": True, **status}
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
                except RuntimeError as exc:
                    raise HTTPException(status_code=409, detail=str(exc)) from exc
                except OSError as exc:
                    detail = f"Could not persist controller setting: {exc}"
                    raise HTTPException(status_code=500, detail=detail) from exc

        @self.settings_app.get("/api/robot/options")
        def robot_options() -> dict[str, object]:
            return {"ok": True, **robot_control_options()}

        @self.settings_app.post("/api/robot/action")
        def robot_action(request: RobotActionRequest) -> dict[str, object]:
            if self._runtime is None:
                raise HTTPException(status_code=409, detail="Voice runtime has not started")
            try:
                return self._runtime.queue_manual_robot_action(request.action, request.value)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            except RuntimeError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc

        @self.settings_app.get("/api/robot/pose")
        def robot_pose() -> dict[str, object]:
            if self._runtime is None:
                raise HTTPException(status_code=409, detail="Voice runtime has not started")
            try:
                return {"ok": True, "pose": self._runtime.robot_pose()}
            except RuntimeError as exc:
                raise HTTPException(status_code=503, detail=str(exc)) from exc

        @self.settings_app.post("/api/robot/nudge")
        def robot_nudge(request: RobotNudgeRequest) -> dict[str, object]:
            if self._runtime is None:
                raise HTTPException(status_code=409, detail="Voice runtime has not started")
            try:
                return self._runtime.queue_precision_robot_action(request.axis, request.delta)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            except RuntimeError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc

        @self.settings_app.post("/api/camera-control/session")
        def start_camera_control(
            x_reachy_adult_ui: str | None = Header(default=None),
        ) -> dict[str, object]:
            if not owner_authenticated.get() and x_reachy_adult_ui != "unlocked":
                raise HTTPException(status_code=403, detail="An unlocked adult UI action is required")
            if self._runtime is None:
                raise HTTPException(status_code=409, detail="Voice runtime has not started")
            config = load_config()
            try:
                return self._runtime.start_camera_control(
                    camera_feed_enabled=config.camera_feed_enabled,
                    controls_enabled=config.camera_controls_enabled,
                    adult_ui_unlocked=True,
                )
            except RuntimeError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc

        @self.settings_app.post("/api/camera-control/move")
        def move_camera_control(request: CameraControlMoveRequest) -> dict[str, object]:
            if self._runtime is None:
                raise HTTPException(status_code=409, detail="Voice runtime has not started")
            config = load_config()
            if not config.camera_feed_enabled or not config.camera_controls_enabled:
                self._runtime.revoke_camera_control()
                raise HTTPException(status_code=409, detail="Camera movement controls are disabled")
            try:
                return self._runtime.queue_camera_control(
                    request.session_id,
                    request.sequence,
                    request.pan,
                    request.tilt,
                )
            except RuntimeError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc

        @self.settings_app.post("/api/camera-control/center")
        def center_camera_control(request: CameraControlSessionRequest) -> dict[str, object]:
            if self._runtime is None:
                raise HTTPException(status_code=409, detail="Voice runtime has not started")
            config = load_config()
            if not config.camera_feed_enabled or not config.camera_controls_enabled:
                self._runtime.revoke_camera_control()
                raise HTTPException(status_code=409, detail="Camera movement controls are disabled")
            try:
                return self._runtime.center_camera_control(request.session_id, request.sequence)
            except RuntimeError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc

        @self.settings_app.post("/api/camera-control/end")
        def end_camera_control(request: CameraControlSessionRequest) -> dict[str, object]:
            if self._runtime is None:
                raise HTTPException(status_code=409, detail="Voice runtime has not started")
            try:
                return self._runtime.end_camera_control(request.session_id, request.sequence)
            except RuntimeError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc

        @self.settings_app.post("/api/robot/stop")
        def stop_robot_action() -> dict[str, object]:
            if self._runtime is None:
                raise HTTPException(status_code=409, detail="Voice runtime has not started")
            try:
                return self._runtime.stop_manual_robot_action()
            except RuntimeError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc

        @self.settings_app.post("/api/power")
        def power(request: PowerRequest) -> dict[str, object]:
            if self._runtime is None:
                raise HTTPException(status_code=409, detail="Voice runtime has not started")
            if not self._runtime.control_ready:
                raise HTTPException(
                    status_code=409,
                    detail="Voice runtime is still starting; no power transition was attempted",
                )
            try:
                runtime = self._runtime.set_power_mode(
                    request.mode,
                    duration_seconds=request.duration_minutes * 60.0,
                    allow_motor_recovery=True,
                )
                return {"ok": True, "runtime": runtime}
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            except RuntimeError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc

        @self.settings_app.post("/api/app-off")
        def app_off(request: ConfirmationRequest) -> dict[str, object]:
            if request.confirm.strip().lower() != "off":
                raise HTTPException(status_code=400, detail="Confirmation must be 'off'")

            def stop_app() -> None:
                try:
                    # The daemon intentionally holds this response until the app
                    # has exited. Waiting for it from inside the app creates a
                    # shutdown cycle, so dispatch the request and close without
                    # waiting for response headers.
                    with socket.create_connection(("127.0.0.1", 8000), timeout=2.0) as connection:
                        connection.sendall(
                            b"POST /api/apps/stop-current-app HTTP/1.1\r\n"
                            b"Host: 127.0.0.1\r\n"
                            b"Content-Length: 0\r\n"
                            b"Connection: close\r\n\r\n"
                        )
                except Exception:
                    _LOGGER.exception("Could not stop Reachy app")

            timer = threading.Timer(0.4, stop_app)
            timer.daemon = True
            timer.start()
            return {"ok": True, "state": "stopping"}

        @self.settings_app.get("/api/shutdown/readiness")
        def shutdown_readiness() -> dict[str, object]:
            from . import host_shutdown

            if not host().shutdown_supported:
                raise HTTPException(status_code=409, detail="Shutdown is limited to a dedicated robot computer")
            try:
                return host_shutdown.request("CHECK")
            except host_shutdown.ShutdownRefused as exc:
                raise HTTPException(
                    status_code=503, detail=str(exc), headers={"X-Homebody-Shutdown": "refused"}
                ) from exc

        @self.settings_app.post("/api/shutdown", status_code=202)
        def shutdown(request: ConfirmationRequest) -> dict[str, object]:
            if request.confirm.strip().lower() != "shutdown":
                raise HTTPException(status_code=400, detail="Confirmation must be 'shutdown'")
            if not host().shutdown_supported:
                raise HTTPException(
                    status_code=409,
                    detail=f"Reachy will not power off this {host().label}; shut it down from the computer itself",
                )
            from . import host_shutdown

            # Refuse missing provisioning BEFORE folding or stopping anything.
            try:
                host_shutdown.request("CHECK")
            except host_shutdown.ShutdownRefused as exc:
                raise HTTPException(
                    status_code=503, detail=str(exc), headers={"X-Homebody-Shutdown": "refused"}
                ) from exc
            if self._runtime is None or not self._runtime.control_ready:
                raise HTTPException(status_code=409, detail="Runtime not ready; shutdown was not scheduled")
            from .shutdown_runtime import request_host_shutdown

            try:
                receipt = request_host_shutdown(self._runtime, lambda: host_shutdown.request("SCHEDULE"))
            except host_shutdown.ShutdownRefused as exc:
                raise HTTPException(
                    status_code=503, detail=str(exc), headers={"X-Homebody-Shutdown": "refused"}
                ) from exc
            except host_shutdown.ShutdownUnknown as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc
            except (RuntimeError, ValueError) as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            return {"ok": True, **receipt}

    def _build_public_app(self) -> FastAPI:
        """The hosted-agent app served on mcp_public_port; it shares the OAuth store and MCP tools."""
        return build_public_app(
            oauth=self._oauth,
            config_loader=lambda: load_config(),
            answer_mcp=self._answer_mcp,
            same_origin=_same_origin,
        )

    async def _answer_mcp(self, request: Request, config: AppConfig) -> Response:
        """Answer one authorized MCP JSON-RPC request; shared by the home and public listeners."""
        version = request.headers.get("mcp-protocol-version", "")
        body = await request.body()
        if len(body) > _MCP_MAX_BODY_BYTES:
            return JSONResponse(status_code=413, content={"detail": "MCP request is too large"})
        try:
            message = json.loads(body)
        except ValueError:
            return JSONResponse(
                status_code=400,
                content={"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}},
            )
        if isinstance(message, list):
            return JSONResponse(
                status_code=400,
                content={
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32600, "message": "Batches are not supported"},
                },
            )
        # A newer client may send its own latest version on initialize, where the version is still being
        # negotiated in the body. Afterwards it must use the version Homebody chose.
        initializing = isinstance(message, dict) and message.get("method") == "initialize"
        if version and version not in PROTOCOL_VERSIONS and not initializing:
            return JSONResponse(status_code=400, content={"detail": f"Unsupported MCP protocol version {version}"})
        answer = await run_in_threadpool(self._mcp.handle, message, config)
        if answer is None:
            return Response(status_code=202)
        return JSONResponse(answer, headers={"Cache-Control": "no-store"})

    def run(self, reachy_mini: ReachyMini, stop_event: threading.Event) -> None:
        """Run wake detection, gamepad monitoring, and serialized Hermes voice turns."""
        current = load_config()
        if current.capability_profile != "conversation":
            save_config(merge_config(current, {"capability_profile": "conversation"}))
        audit = AgentAuditLog(default_config_path().with_name("agent-audit.jsonl"))
        self._runtime = HermesVoiceRuntime(
            reachy_mini,
            stop_event,
            agent_audit=audit,
            preferences_path=default_config_path().parent / "initiative-preferences.json",
        )
        try:
            startup_config = load_config()
            if startup_config.gamepad_enabled and not startup_config.setup_pending:
                self._bluetooth.set_gamepad_enabled(True)
            if not startup_config.setup_pending:
                self._start_gpio_buttons(startup_config)
                self._agent_listener.sync(startup_config)
            self._runtime.run()
        finally:
            self._agent_listener.close()
            self._gpio_buttons.close()
            self._bluetooth.close()


def run_cli() -> None:
    """Launch the app outside the daemon for development."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    app = Homebody()
    try:
        app.wrapped_run()
    except KeyboardInterrupt:
        app.stop()


if __name__ == "__main__":
    run_cli()
