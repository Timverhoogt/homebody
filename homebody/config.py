"""Persistent configuration for the Homebody app."""

from __future__ import annotations

import ipaddress
import json
import os
import re
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from urllib.parse import urlparse

_CONFIG_LOCK = threading.RLock()
_CONFIG_ENV = "HOMEBODY_CONFIG"
# Pre-rename (Reachy Mini Hermes) override, still honoured so existing robots keep their settings.
_LEGACY_CONFIG_ENV = "REACHY_MINI_HERMES_CONFIG"
# Disclosure revision of the one-time household setup; a new revision needs a new Owner approval.
HOUSEHOLD_SETUP_VERSION = 1


def default_config_path() -> Path:
    """Return a user-writable path that survives package upgrades."""
    for env in (_CONFIG_ENV, _LEGACY_CONFIG_ENV):
        override = os.getenv(env, "").strip()
        if override:
            return Path(override).expanduser()
    data = Path.home() / ".local" / "share"
    path = data / "homebody" / "config.json"
    legacy = data / "reachy_mini_hermes" / "config.json"
    # Use a pre-rename config in place rather than copying a file that holds the bridge token.
    if not path.exists() and legacy.exists():
        return legacy
    return path


# Built-in GPT-Live voices offered for English and Dutch; designed voices use their voice_ id.
LIVE_VOICES = frozenset({
    "marin", "cedar", "pearl", "quartz", "ripple", "halo", "vesper", "willow", "stone",
    "gleam", "meridian", "beacon", "delta", "cinder",
})


@dataclass(slots=True)
class AppConfig:
    """Runtime settings. Secrets are only exposed through ``redacted_dict``."""

    bridge_url: str = "http://127.0.0.1:8643"
    api_key: str = ""
    # Independent household transport. Empty pair retains the legacy shared bridge.
    household_url: str = ""
    household_api_key: str = ""
    household_connection_enabled: bool = False
    model: str = "hermes-agent"
    # Voice engine (transport): pipeline | realtime | live. Independent of the assistant purpose.
    conversation_mode: str = "pipeline"
    # Purpose: everyday (fast, narrow, no Hermes agent) | workspace (explicit project session).
    # Workspace authority itself is the runtime Agent profile and is never restored on boot.
    assistant_mode: str = "everyday"
    # "migrated" when an existing config predates assistant modes; cleared once acknowledged.
    assistant_mode_notice: str = ""
    capability_profile: str = "conversation"
    language: str = "en"
    stt_provider: str = "configured"
    stt_model: str = "base"
    # Only for stt_provider "robot": what to do when the on-robot worker is unavailable.
    stt_robot_fallback: str = "none"
    tts_provider: str = "configured"
    tts_model: str = "eleven_flash_v2_5"
    tts_voice: str = "pNInz6obpgDQGcFmaJgB"
    system_prompt: str = (
        "You are speaking through a Reachy Mini robot. Reply naturally and concisely for speech. "
        "Avoid Markdown tables, long lists, file paths, and MEDIA tags unless the user asks for them."
    )
    continuous_conversation: bool = False
    conversation_timeout_seconds: float = 300.0
    initial_speech_timeout_seconds: float = 5.0
    max_utterance_seconds: float = 20.0
    end_silence_seconds: float = 0.8
    vad_min_rms: float = 0.012
    vad_noise_multiplier: float = 3.0
    wake_keyword_score: float = 1.5
    wake_keyword_threshold: float = 0.25
    wake_cooldown_seconds: float = 2.0
    motion_enabled: bool = True
    radio_dance: str = "still"
    radio_station: str = "lofi"
    radio_output: str = "reachy"
    radio_output_name: str = ""
    radio_bluetooth_volume: int = 50
    barge_in_enabled: bool = True
    # Owner permission for explicit AI looks and bounded camera sessions; never activates media itself.
    camera_enabled: bool = False
    # Kids Chat Show and Tell opt-out: effective only inside the camera_enabled approval above.
    kids_show_and_tell_enabled: bool = True
    # One-time Owner household setup (docs/household-setup.md). 0 means never completed: an upgrade
    # keeps every saved choice and enables nothing. Choices below are inert while camera_enabled is off.
    household_setup_version: int = 0
    household_setup_completed_at: float = 0.0
    # The Everyday model may take one fresh look when a direct request needs it (no magic words).
    camera_natural_requests_enabled: bool = False
    # Grown-up-started Kids I Spy rounds skip the repeated camera prompt; moderation and gates stay.
    kids_ispy_camera_preapproved: bool = False
    camera_feed_enabled: bool = False
    camera_controls_enabled: bool = False
    camera_controls_handedness: str = "right"
    face_tracking_enabled: bool = False
    face_tracking_weight: float = 0.65
    gesture_detection_enabled: bool = False
    doa_enabled: bool = False
    proactive_presence_enabled: bool = False
    presence_acknowledgement_enabled: bool = True
    presence_acknowledgement_cooldown_seconds: float = 120.0
    initiative_policy_enabled: bool = False
    initiative_mode: str = "quiet"
    initiative_quiet_hours_enabled: bool = True
    initiative_quiet_hours_start: str = "22:00"
    initiative_quiet_hours_end: str = "07:00"
    initiative_hourly_budget: int = 2
    initiative_daily_budget: int = 6
    initiative_topic_cooldown_seconds: float = 1800.0
    initiative_duplicate_window_seconds: float = 300.0
    initiative_dismissal_backoff_seconds: float = 3600.0
    contextual_offers_enabled: bool = False
    companion_sources_revision: str = ""
    contextual_offer_response_window_seconds: float = 10.0
    shared_physical_context_enabled: bool = False
    presentation_window_seconds: float = 20.0
    robot_tools_enabled: bool = True
    home_assistant_enabled: bool = False
    home_assistant_controls_enabled: bool = False
    home_assistant_camera_enabled: bool = False
    home_assistant_assist_enabled: bool = False
    home_assistant_port: int = 6053
    # Host-owned continuity settings when replacing an existing telemetry-only bridge.
    home_assistant_device_name: str = ""
    home_assistant_node_name: str = ""
    home_assistant_mac_address: str = ""
    gamepad_enabled: bool = False
    gpio_buttons_enabled: bool = False
    gpio_chip: str = "/dev/gpiochip0"
    gpio_green_pin: int | None = 17
    gpio_red_pin: int | None = None
    gpio_long_press_seconds: float = 2.0
    local_ai_accelerator: str = "auto"
    local_vision_enabled: bool = False
    # Where one requested adult look goes: "openai" is the host's vision provider, "local" the model below.
    # Never a fallback from one to the other.
    look_provider: str = "openai"
    local_vision_url: str = "http://127.0.0.1:11434/v1"
    local_vision_model: str = "qwen2.5vl:3b"
    mcp_enabled: bool = False
    mcp_vision_enabled: bool = False
    mcp_token_sha256: str = ""
    mcp_oauth_enabled: bool = False
    mcp_public_url: str = ""
    # Hosted-agent sign-in is served on its own listener, never on the dashboard port, so a tunnel
    # pointed here can only ever reach /mcp and the OAuth endpoints.
    mcp_public_bind: str = "127.0.0.1"
    mcp_public_port: int = 8043
    agent_tools_enabled: bool = True
    power_tools_enabled: bool = True
    kids_mode_enabled: bool = False
    kids_session_id: str = ""
    kids_age_band: str = ""
    kids_activity: str = ""
    kids_host_enabled: bool = False
    live_model: str = "gpt-live-1"
    live_voice: str = "marin"
    live_speech_eagerness: str = "medium"
    # Close a conversation nobody continues; silence is billed like speech.
    live_idle_timeout_seconds: float = 45.0
    # Lower Reachy's voice at once when someone talks over it.
    live_ducking_enabled: bool = True
    # Continue the last Everyday conversation after a new wake: RAM only, 30 minutes.
    live_memory_enabled: bool = True
    # Owner permission for "kijk even mee": live camera video to the speech provider, on request only.
    live_view_enabled: bool = False
    live_session_timeout_seconds: float = 300.0
    realtime_semantic_eagerness: str = "auto"
    realtime_model: str = "gpt-realtime-2.1"
    realtime_voice: str = "marin"
    realtime_reasoning_effort: str = "low"
    instance_id: str = ""
    # Existing saved installations retain their startup behavior. Only a missing config
    # opts into quiet first run; onboarding never silently resets an established robot.
    setup_pending: bool = False
    setup_step: str = "welcome"
    setup_entry_route: str = "unknown"
    setup_connection_sha256: str = ""
    setup_connection_checked_at: float = 0.0
    setup_check_id: str = ""

    def __post_init__(self) -> None:
        self.bridge_url = self.bridge_url.strip().rstrip("/")
        self.api_key = self.api_key.strip()
        self.household_url = self.household_url.strip().rstrip("/")
        self.household_api_key = self.household_api_key.strip()
        self.model = self.model.strip() or "hermes-agent"
        self.conversation_mode = self.conversation_mode.strip().lower() or "pipeline"
        self.assistant_mode = str(self.assistant_mode).strip().lower() or "everyday"
        self.live_voice = str(self.live_voice).strip().lower() or "marin"
        self.realtime_semantic_eagerness = str(self.realtime_semantic_eagerness).strip().lower() or "auto"
        self.capability_profile = self.capability_profile.strip().lower() or "conversation"
        self.language = self.language.strip() or "en"
        self.stt_provider = self.stt_provider.strip().lower() or "configured"
        self.stt_model = self.stt_model.strip() or "base"
        self.stt_robot_fallback = str(self.stt_robot_fallback).strip().lower() or "none"
        self.tts_provider = self.tts_provider.strip().lower() or "configured"
        self.tts_model = self.tts_model.strip() or "eleven_flash_v2_5"
        self.tts_voice = self.tts_voice.strip() or "pNInz6obpgDQGcFmaJgB"
        self.realtime_model = self.realtime_model.strip() or "gpt-realtime-2.1"
        self.realtime_voice = self.realtime_voice.strip() or "marin"
        self.realtime_reasoning_effort = self.realtime_reasoning_effort.strip().lower() or "low"
        self.camera_controls_handedness = self.camera_controls_handedness.strip().lower() or "right"
        self.local_vision_url = self.local_vision_url.strip().rstrip("/")
        self.mcp_public_url = self.mcp_public_url.strip().rstrip("/")
        self.mcp_public_bind = str(self.mcp_public_bind).strip() or "127.0.0.1"
        self.local_vision_model = self.local_vision_model.strip()
        self.look_provider = str(self.look_provider).strip().lower() or "openai"
        self.kids_session_id = self.kids_session_id.strip()
        self.kids_age_band = self.kids_age_band.strip()
        self.kids_activity = self.kids_activity.strip()
        if not self.instance_id:
            self.instance_id = uuid.uuid4().hex
        self.validate()

    def validate(self) -> None:
        revision = self.companion_sources_revision
        if not isinstance(revision, str) or (
            revision and (len(revision) != 32 or any(c not in "0123456789abcdef" for c in revision))
        ):
            raise ValueError("companion_sources_revision must be empty or 32 lowercase hex characters")
        if self.household_url:
            household = urlparse(self.household_url)
            if (household.scheme not in {"http", "https"} or not household.hostname
                    or household.username or household.password or household.query or household.fragment
                    or (household.scheme == "http" and household.hostname not in {"localhost", "127.0.0.1", "::1"})):
                raise ValueError("household_url requires HTTPS (HTTP only on loopback), without URL credentials")
        if bool(self.household_url) != bool(self.household_api_key):
            raise ValueError("Set both household URL and robot credential, or neither")
        parsed = urlparse(self.bridge_url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("bridge_url must be an absolute http(s) URL")
        if not 0.01 <= float(self.wake_keyword_threshold) <= 1.0:
            raise ValueError("wake_keyword_threshold must be between 0.01 and 1.0")
        if not 0.1 <= float(self.end_silence_seconds) <= 5.0:
            raise ValueError("end_silence_seconds must be between 0.1 and 5.0")
        if not 1.0 <= float(self.max_utterance_seconds) <= 120.0:
            raise ValueError("max_utterance_seconds must be between 1 and 120")
        if not 1.0 <= float(self.initial_speech_timeout_seconds) <= 30.0:
            raise ValueError("initial_speech_timeout_seconds must be between 1 and 30")
        if not 0.001 <= float(self.vad_min_rms) <= 0.5:
            raise ValueError("vad_min_rms must be between 0.001 and 0.5")
        if not 0.0 <= float(self.face_tracking_weight) <= 1.0:
            raise ValueError("face_tracking_weight must be between 0 and 1")
        if not 30.0 <= float(self.presence_acknowledgement_cooldown_seconds) <= 3600.0:
            raise ValueError("presence acknowledgement cooldown must be between 30 and 3600 seconds")
        if self.initiative_mode not in {"quiet", "balanced", "engaged"}:
            raise ValueError("Unsupported initiative mode")
        for value in (self.initiative_quiet_hours_start, self.initiative_quiet_hours_end):
            try:
                hour_text, minute_text = value.split(":", 1)
                valid_time = (
                    len(hour_text) == 2
                    and len(minute_text) == 2
                    and 0 <= int(hour_text) <= 23
                    and 0 <= int(minute_text) <= 59
                )
            except (AttributeError, TypeError, ValueError):
                valid_time = False
            if not valid_time:
                raise ValueError("Initiative quiet hours must use valid HH:MM values")
        if not 1 <= int(self.initiative_hourly_budget) <= 10:
            raise ValueError("Initiative hourly budget must be between 1 and 10")
        if not 1 <= int(self.initiative_daily_budget) <= 30:
            raise ValueError("Initiative daily budget must be between 1 and 30")
        if not 60.0 <= float(self.initiative_topic_cooldown_seconds) <= 86400.0:
            raise ValueError("Initiative topic cooldown must be between 60 and 86400 seconds")
        if not 30.0 <= float(self.initiative_duplicate_window_seconds) <= 3600.0:
            raise ValueError("Initiative duplicate window must be between 30 and 3600 seconds")
        if not 60.0 <= float(self.initiative_dismissal_backoff_seconds) <= 86400.0:
            raise ValueError("Initiative dismissal backoff must be between 60 and 86400 seconds")
        if not 5.0 <= float(self.contextual_offer_response_window_seconds) <= 30.0:
            raise ValueError("Contextual offer response window must be between 5 and 30 seconds")
        if not 5.0 <= float(self.presentation_window_seconds) <= 30.0:
            raise ValueError("Presentation window must be between 5 and 30 seconds")
        if self.stt_provider not in {"configured", "local", "elevenlabs", "robot"}:
            raise ValueError("Unsupported STT provider")
        if self.stt_robot_fallback not in {"none", "host"}:
            raise ValueError("Unsupported robot STT fallback")
        if self.tts_provider not in {"configured", "elevenlabs"}:
            raise ValueError("Unsupported TTS provider")
        if self.conversation_mode not in {"pipeline", "realtime", "live"}:
            raise ValueError("Unsupported conversation mode")
        if self.assistant_mode not in {"everyday", "workspace"}:
            raise ValueError("Unsupported assistant mode")
        if self.assistant_mode_notice not in {"", "migrated"}:
            raise ValueError("Unsupported assistant mode notice")
        if not isinstance(self.radio_output, str) or not re.fullmatch(r"reachy|[a-f0-9]{32}", self.radio_output):
            raise ValueError("Invalid radio speaker")
        name = self.radio_output_name
        if (not isinstance(name, str) or len(name) > 70 or not name.isprintable()
                or (name != "" if self.radio_output == "reachy" else not name.strip())):
            raise ValueError("Invalid Bluetooth speaker name")
        if type(self.radio_bluetooth_volume) is not int or not 0 <= self.radio_bluetooth_volume <= 100:
            raise ValueError("Invalid Bluetooth radio volume")
        if self.radio_station not in ("lofi", "npo_radio_2"):
            raise ValueError("Unsupported radio station")
        if self.radio_dance not in ("still", "gentle", "groovy"):
            raise ValueError("Unsupported radio movement")
        if self.live_model not in ("gpt-live-1", "gpt-live-1.1", "gpt-live-1.2") or not (
            self.live_voice in LIVE_VOICES or re.fullmatch(r"voice_[A-Za-z0-9_-]{4,80}", str(self.live_voice))
        ):
            raise ValueError("Unsupported Live model or voice")
        if self.live_speech_eagerness not in {"low", "medium", "high"}:
            raise ValueError("Live reply timing must be low, medium or high")
        if not 15 <= float(self.live_idle_timeout_seconds) <= 300:
            raise ValueError("Live idle time must be between 15 and 300 seconds")
        if not 30 <= float(self.live_session_timeout_seconds) <= 900:
            raise ValueError("Live session timeout must be between 30 and 900 seconds")
        if self.realtime_semantic_eagerness not in {"auto", "low", "medium", "high"}:
            raise ValueError("Unsupported Realtime semantic eagerness")
        if self.capability_profile not in {"conversation", "agent"}:
            raise ValueError("Unsupported capability profile")
        if self.realtime_reasoning_effort not in {"minimal", "low", "medium", "high", "xhigh"}:
            raise ValueError("Unsupported realtime reasoning effort")
        if self.camera_controls_handedness not in {"left", "right"}:
            raise ValueError("Unsupported camera control handedness")
        version = self.household_setup_version
        if type(version) is not int or not 0 <= version <= HOUSEHOLD_SETUP_VERSION:
            raise ValueError("Unsupported household setup version")
        if not 1024 <= int(self.home_assistant_port) <= 65535:
            raise ValueError("home_assistant_port must be between 1024 and 65535")
        identity = (self.home_assistant_device_name, self.home_assistant_node_name, self.home_assistant_mac_address)
        if any(identity):
            if not all(isinstance(value, str) and value for value in identity):
                raise ValueError("Home Assistant identity requires a name, node name and MAC together")
            if not 1 <= len(self.home_assistant_device_name) <= 64 or any(
                ord(char) < 32 or ord(char) == 127 for char in self.home_assistant_device_name
            ):
                raise ValueError("Home Assistant identity has an invalid device name")
            if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", self.home_assistant_node_name):
                raise ValueError("Home Assistant identity has an invalid node name")
            if not re.fullmatch(r"[0-9a-f]{12}", self.home_assistant_mac_address):
                raise ValueError("Home Assistant identity MAC must be exactly 12 lowercase hexadecimal characters")
        if not re.fullmatch(r"/dev/gpiochip[0-9]{1,2}", str(self.gpio_chip)):
            raise ValueError("gpio_chip must be a /dev/gpiochipN device")
        pins = [pin for pin in (self.gpio_green_pin, self.gpio_red_pin) if pin is not None]
        # Raspberry Pi header pins are BCM 0-27; Jetson header lines sit at higher chip offsets.
        if any(isinstance(pin, bool) or not isinstance(pin, int) or not 0 <= pin <= 1023 for pin in pins):
            raise ValueError("GPIO button pins must be line numbers between 0 and 1023")
        if len(set(pins)) != len(pins):
            raise ValueError("The green and red buttons need different GPIO pins")
        vision = urlparse(str(self.local_vision_url))
        if vision.scheme not in {"http", "https"} or not vision.netloc:
            raise ValueError("local_vision_url must be an absolute http(s) URL")
        if not 1 <= len(str(self.local_vision_model).strip()) <= 200:
            raise ValueError("local_vision_model must be 1-200 characters")
        if self.mcp_token_sha256 and not re.fullmatch(r"[0-9a-f]{64}", str(self.mcp_token_sha256)):
            raise ValueError("mcp_token_sha256 must be a SHA-256 hex digest")
        public = str(self.mcp_public_url).strip()
        if public:
            parsed = urlparse(public)
            https = parsed.scheme == "https"
            local_http = parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1"}
            bare_origin = parsed.netloc and not parsed.query and not parsed.fragment and parsed.path in {"", "/"}
            if not bare_origin or not (https or local_http):
                raise ValueError("mcp_public_url must be an https:// origin such as https://reachy.example.com")
        try:
            ipaddress.ip_address(str(self.mcp_public_bind))
        except ValueError as exc:
            raise ValueError("mcp_public_bind must be an IP address such as 127.0.0.1") from exc
        if not 1024 <= int(self.mcp_public_port) <= 65535 or int(self.mcp_public_port) in {8042, 8000}:
            raise ValueError("mcp_public_port must be 1024-65535 and not the dashboard (8042) or daemon (8000) port")
        if self.mcp_oauth_enabled and not public:
            raise ValueError("Set the public HTTPS address before turning on agent sign-in (OAuth)")
        if self.look_provider not in {"openai", "local"}:
            raise ValueError("look_provider must be 'openai' or 'local'")
        if self.local_ai_accelerator not in {"auto", "cpu"}:
            raise ValueError("local_ai_accelerator must be 'auto' or 'cpu'")
        if not 0.5 <= float(self.gpio_long_press_seconds) <= 10.0:
            raise ValueError("gpio_long_press_seconds must be between 0.5 and 10")
        if self.home_assistant_assist_enabled and not self.home_assistant_enabled:
            raise ValueError("Home Assistant Assist requires the Home Assistant bridge")
        if self.home_assistant_camera_enabled and not self.home_assistant_enabled:
            raise ValueError("Home Assistant camera requires the Home Assistant bridge")
        if self.home_assistant_controls_enabled and not self.home_assistant_enabled:
            raise ValueError("Home Assistant controls require the Home Assistant bridge")
        if self.kids_mode_enabled:
            if self.kids_age_band not in {"4-6", "7-9", "10-12"}:
                raise ValueError("Unsupported Kids Mode age band")
            if self.kids_activity not in {"buddy", "story", "quiz", "riddles", "calm", "ispy"}:
                raise ValueError("Unsupported Kids Mode activity")

    @property
    def voice_connection_configured(self) -> bool:
        if (self.assistant_mode == "everyday" and not self.kids_mode_enabled
                and self.conversation_mode in {"live", "realtime"}):
            return self.household_configured
        return self.configured

    @property
    def household_configured(self) -> bool:
        return bool(self.household_endpoint and self.household_credential)

    @property
    def household_endpoint(self) -> str:
        return self.household_url or self.bridge_url

    @property
    def household_credential(self) -> str:
        return self.household_api_key if self.household_url else self.api_key

    @property
    def configured(self) -> bool:
        return bool(self.bridge_url and self.api_key)

    def child_status_dict(self) -> dict[str, object]:
        """Return only non-sensitive readiness flags during an active Kids session."""
        return {
            "configured": self.configured,
            "api_key_configured": bool(self.api_key),
        }

    def redacted_dict(self) -> dict[str, object]:
        payload = asdict(self)
        payload.pop("radio_dance", None)
        payload.pop("radio_station", None)
        payload.pop("radio_output", None)
        payload.pop("radio_output_name", None)
        payload.pop("radio_bluetooth_volume", None)
        payload.pop("companion_sources_revision", None)
        payload.pop("setup_connection_sha256", None)
        payload.pop("setup_connection_checked_at", None)
        payload.pop("setup_check_id", None)
        payload["api_key"] = "********" if self.api_key else ""
        payload["api_key_configured"] = bool(self.api_key)
        payload.pop("household_api_key", None)
        payload["household_api_key_configured"] = bool(self.household_api_key)
        payload.pop("mcp_token_sha256", None)
        payload["mcp_token_configured"] = bool(self.mcp_token_sha256)
        payload.pop("kids_session_id", None)
        payload.pop("kids_mode_enabled", None)
        payload.pop("kids_age_band", None)
        payload.pop("kids_activity", None)
        payload.pop("kids_host_enabled", None)
        return payload


@contextmanager
def config_transaction() -> Iterator[None]:
    """Hold the config lock across a whole load -> merge -> save so concurrent writers cannot
    overwrite each other's changes. load_config and save_config may be called inside."""
    with _CONFIG_LOCK:
        yield


def load_config(path: Path | None = None) -> AppConfig:
    config_path = path or default_config_path()
    with _CONFIG_LOCK:
        if not config_path.exists():
            return AppConfig(setup_pending=True, motion_enabled=False, robot_tools_enabled=False)
        try:
            payload = json.loads(config_path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("configuration root must be an object")
            allowed = {f.name for f in fields(AppConfig)}
            values = {key: value for key, value in payload.items() if key in allowed}
            if "assistant_mode" not in payload:
                # Saved before Everyday existed: routing changes (Everyday no longer reaches the
                # full Hermes agent), so the UI must say so explicitly until acknowledged.
                values["assistant_mode_notice"] = "migrated"
            if "look_provider" not in payload and payload.get("local_vision_enabled") is True:
                # Saved when local vision meant photos stay home: an update never sends them out by itself.
                values["look_provider"] = "local"
            return AppConfig(**values)
        except Exception as exc:
            raise ValueError(f"Could not load {config_path}: {exc}") from exc


def save_config(config: AppConfig, path: Path | None = None) -> Path:
    config.validate()
    config_path = path or default_config_path()
    with _CONFIG_LOCK:
        config_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = config_path.with_suffix(config_path.suffix + ".tmp")
        temporary.write_text(json.dumps(asdict(config), indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.chmod(temporary, 0o600)
        temporary.replace(config_path)
        os.chmod(config_path, 0o600)
    return config_path


def merge_config(current: AppConfig, updates: dict[str, object]) -> AppConfig:
    """Merge settings while treating a masked API key as "keep existing"."""
    allowed = {f.name for f in fields(AppConfig)}
    payload = asdict(current)
    for key, value in updates.items():
        if key not in allowed or key == "instance_id":
            continue
        if key in {"api_key", "household_api_key"} and isinstance(value, str) and (not value or set(value) == {"*"}):
            continue
        payload[key] = value
    return AppConfig(**payload)
