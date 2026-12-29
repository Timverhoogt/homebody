from __future__ import annotations

import asyncio
import importlib.util
import json
import threading
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from homebody.config import AppConfig
from homebody.ispy import validate_ispy_target
from homebody.kids_mode import (
    KidsProfile,
    build_kids_prompt,
    kids_greeting,
)
from homebody.runtime import HermesVoiceRuntime

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "homebody" / "static"


class FakeMedia:
    pass


class FakeRobot:
    def __init__(self) -> None:
        self.media = FakeMedia()
        self.cancel_calls = 0

    def cancel_move(self) -> None:
        self.cancel_calls += 1


def test_kids_profile_is_bounded_and_prompt_has_core_safeguards() -> None:
    profile = KidsProfile(
        nickname="  Sam  ",
        age_band="4-6",
        activity="story",
        language="nl",
        duration_minutes=15,
        motion_enabled=False,
    )

    prompt = build_kids_prompt(profile)
    assert profile.nickname == "Sam"
    assert "Dutch" in prompt
    assert "aged 4-6" in prompt
    assert "Never ask for or repeat a full name" in prompt
    assert "Do not suggest" in prompt and "keeping secrets" in prompt
    assert "Camera access is disabled" in prompt
    assert "trusted grown-up" in prompt
    assert "Current activity:" in prompt
    assert kids_greeting(profile).startswith("Hoi Sam.")  # Dutch profile, Dutch greeting


def test_ispy_requires_fresh_narrow_camera_consent() -> None:
    with pytest.raises(ValueError, match="Camera opt-in"):
        KidsProfile(activity="ispy")
    profile = KidsProfile(activity="ispy", camera_consent=True, language="nl")
    assert profile.public_dict()["camera_active"] is False
    assert "camera_consent" not in profile.public_dict()
    assert "daarna gaat de camera uit" in kids_greeting(profile)
    assert "camera turns off" in kids_greeting(replace(profile, language="en"))


def test_locked_kids_voice_always_bypasses_home_assistant_assist(monkeypatch: pytest.MonkeyPatch) -> None:
    robot = SimpleNamespace(media=FakeMedia())
    runtime = HermesVoiceRuntime(robot, threading.Event())
    with runtime._kids_lock:
        runtime._kids_active = True
        runtime._kids_locked = True
        runtime._kids_profile = KidsProfile(activity="ispy", camera_consent=True, language="nl")
        runtime._kids_session_id = "kids-" + "a" * 32
        runtime._kids_ends_at = 10_000.0

    child_config = runtime._kids_voice_config(
        AppConfig(home_assistant_enabled=True, home_assistant_assist_enabled=True, conversation_mode="realtime")
    )
    assert child_config.kids_mode_enabled is True
    assert child_config.home_assistant_assist_enabled is False
    assert child_config.conversation_mode == "pipeline"

    routes: list[str] = []
    monkeypatch.setattr(runtime, "_run_conversation", lambda _config: routes.append("kids"))
    monkeypatch.setattr(
        runtime,
        "_run_home_assistant_conversation",
        lambda _config, _keyword: routes.append("home_assistant"),
    )
    monkeypatch.setattr(runtime, "_run_realtime_conversation", lambda _config: routes.append("realtime"))

    # Defence in depth: even a future config regression that re-enables Assist
    # must not let a locked child utterance reach the adult provider.
    runtime._run_selected_voice_conversation(
        replace(child_config, home_assistant_assist_enabled=True),
        "Hey Hermes",
    )
    assert routes == ["kids"]


def test_ispy_target_filter_rejects_child_sensitive_and_unclear_objects() -> None:
    candidate = {
        "object_name": "wooden chair",
        "colour": "blue",
        "category": "furniture",
        "location": "beside the table",
        "frame_index": 1,
        "bbox": [0.2, 0.2, 0.3, 0.4],
        "confidence": 0.91,
        "stable": True,
        "visible_frame_count": 2,
        "hints_en": ["You can sit on it"],
        "hints_nl": ["Je kunt erop zitten"],
    }
    assert validate_ispy_target(candidate).clue("nl").endswith("blauw.")
    assert validate_ispy_target({**candidate, "colour": " Gray "}).colour == "grey"
    for name in ("person", "medicine", "phone", "document"):
        assert validate_ispy_target({**candidate, "object_name": name}).object_name == name
    assert validate_ispy_target({**candidate, "confidence": 0.5}).confidence == 0.5
    assert validate_ispy_target({**candidate, "bbox": [0.01, 0.01, 0.05, 0.05]}).bbox == (0.01, 0.01, 0.05, 0.05)
    with pytest.raises(ValueError):
        validate_ispy_target({**candidate, "bbox": [0.01, 0.01, -0.05, 0.05]})
    with pytest.raises(ValueError, match="frame"):
        validate_ispy_target({**candidate, "frame_index": 3})


def test_ispy_camera_capture_requires_live_consented_generation() -> None:
    class FrameMedia:
        def __init__(self) -> None:
            self.calls = 0

        def get_frame_jpeg(self) -> bytes | None:
            self.calls += 1
            return None if self.calls == 1 else b"jpeg"

    robot = SimpleNamespace(media=FrameMedia())
    runtime = HermesVoiceRuntime(robot, threading.Event())
    profile = KidsProfile(activity="ispy", camera_consent=True)
    with runtime._kids_lock:
        runtime._kids_active = True
        runtime._kids_locked = True
        runtime._kids_profile = profile
        runtime._kids_generation = 7
        runtime._kids_camera_active = True
    assert runtime.status()["kids_mode"]["camera_active"] is True  # type: ignore[index]
    assert runtime._capture_camera_jpeg(kids_generation=7) == b"jpeg"
    with runtime._kids_lock:
        runtime._kids_camera_active = False
    with pytest.raises(RuntimeError, match="cancelled"):
        runtime._capture_camera_jpeg(kids_generation=7)


def test_cancelled_ispy_start_does_not_overwrite_parent_stop_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = HermesVoiceRuntime(FakeRobot(), threading.Event())
    runtime._audio_ready = True
    profile = KidsProfile(activity="ispy", camera_consent=True)

    def cancelled_start(_generation: int, _profile: KidsProfile):
        runtime.stop_kids_mode(reason="parent", fold=False)
        raise RuntimeError("I Spy camera capture was cancelled")

    monkeypatch.setattr(runtime, "_prepare_ispy_round", cancelled_start)
    with pytest.raises(RuntimeError, match="cancelled"):
        runtime.start_kids_mode(profile, greet=False)

    status = runtime.status()["kids_mode"]
    assert status["active"] is False  # type: ignore[index]
    assert status["last_end_reason"] == "parent"  # type: ignore[index]


def test_ispy_both_picker_roles_use_the_base_motor(monkeypatch: pytest.MonkeyPatch) -> None:
    class CameraMedia:
        def __init__(self) -> None:
            self.calls = 0

        def get_frame_jpeg(self) -> bytes:
            self.calls += 1
            return b"jpeg"

    class MotionRobot:
        def __init__(self) -> None:
            self.media = CameraMedia()
            self.targets: list[dict[str, object]] = []

        def goto_target(self, **kwargs: object) -> None:
            self.targets.append(kwargs)

    candidate = {
        "object_name": "chair",
        "colour": "blue",
        "category": "furniture",
        "location": "beside the table",
        "frame_index": 1,
        "bbox": [0.2, 0.2, 0.3, 0.4],
        "confidence": 0.91,
        "stable": True,
        "visible_frame_count": 3,
        "hints_en": ["You can sit on it"],
        "hints_nl": ["Je kunt erop zitten"],
    }

    class Selector:
        def select_ispy_target(self, frames, **_kwargs):
            assert frames == [b"jpeg"] * 5
            return validate_ispy_target(candidate, frame_count=5)

        def cancel_ispy_session(self, _session_id: str) -> None:
            raise AssertionError("current round must not be cancelled")

    robot = MotionRobot()
    runtime = HermesVoiceRuntime(robot, threading.Event())
    profile = KidsProfile(activity="ispy", camera_consent=True)
    with runtime._kids_lock:
        runtime._kids_active = True
        runtime._kids_locked = True
        runtime._kids_profile = profile
        runtime._kids_generation = 4
        runtime._kids_ends_at = time.monotonic() + profile.duration_minutes * 60
        runtime._kids_session_id = "kids-" + "f" * 32

    def confirm_awake(*_args, **_kwargs):
        runtime._power_mode = "awake"
        runtime._motors_enabled = True
        runtime._head_safely_folded = False

    monkeypatch.setattr(runtime, "set_power_mode", confirm_awake)

    runtime._prepare_ispy_round(4, profile, client=Selector())  # type: ignore[arg-type]
    search_base_degrees = [round(float(np.degrees(target["body_yaw"]))) for target in robot.targets[:9]]
    assert search_base_degrees == [0, -60, -120, -60, 0, 60, 120, 60, 0]
    assert all(
        abs(right - left) <= 60 for left, right in zip(search_base_degrees, search_base_degrees[1:], strict=False)
    )
    assert robot.media.calls == 6  # readiness frame precedes the five search viewpoints
    assert runtime.status()["kids_mode"]["camera_active"] is False  # type: ignore[index]

    runtime._perform_ispy_player_guess_motion(4)
    player_guess_target = robot.targets[9]
    assert round(float(np.degrees(player_guess_target["body_yaw"]))) == -12
    assert not np.array_equal(player_guess_target["head"], np.eye(4))
    assert player_guess_target["duration"] == 1.5
    assert robot.media.calls == 6  # player-picker motion never re-enables or reads the camera

    with pytest.raises(RuntimeError, match="cancelled"):
        runtime._perform_ispy_player_guess_motion(3)
    assert len(robot.targets) == 10


def test_player_picker_gesture_failure_does_not_suppress_speech(monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = HermesVoiceRuntime(FakeRobot(), threading.Event())

    def fail(_generation: int) -> None:
        raise TimeoutError("Task did not complete in time")

    monkeypatch.setattr(runtime, "_perform_ispy_player_guess_motion", fail)
    assert runtime._try_ispy_player_guess_motion(4) is False


def test_locked_child_status_exposes_only_readiness_and_clears_private_runtime_text() -> None:
    config = AppConfig(
        bridge_url="http://private-bridge.example:8643",
        api_key="secret",
        system_prompt="private normal-mode prompt",
        instance_id="private-instance",
    )
    assert config.child_status_dict() == {
        "configured": True,
        "api_key_configured": True,
    }

    runtime = HermesVoiceRuntime(FakeRobot(), threading.Event())
    runtime._kids_locked = True
    with runtime._status_lock:
        runtime._status.detail = "private detail with bridge URL"
        runtime._status.transcript = "private child words"
        runtime._status.response_preview = "private answer"
        runtime._status.stt_provider = "private-stt"
        runtime._status.tts_provider = "private-tts"
        runtime._status.camera_last_error = "private camera error"
        runtime._status.last_robot_action = "private prior action"
        runtime._status.robot_action_last_error = "private robot error"
        runtime._status.announcement_current_preview = "Hi Sam"
        runtime._status.announcement_last_text = "Hi Sam"
        runtime._status.announcement_last_error = "private provider error"
        runtime._status.announcement_provider = "private-provider"
        runtime._status.last_error = "private bridge URL"
    status = runtime.status()
    assert set(status) == {
        "state",
        "stt_locality",  # categorical enum only
        "stt_processing_location",  # robot | host | cloud | unknown only
        "stt_processing_verified",  # boolean only
        "power_mode",
        "motors_enabled",
        "head_safely_folded",
        "kids_mode",
    }
    assert status["stt_locality"] in {"local", "cloud", "unknown"}
    assert (status["stt_processing_location"], status["stt_processing_verified"]) == ("unknown", False)
    serialized = str(status)
    for private_value in (
        "private detail",
        "private child words",
        "private answer",
        "private-stt",
        "private-tts",
        "private camera error",
        "private prior action",
        "private robot error",
        "Hi Sam",
        "private provider error",
        "private-provider",
        "private bridge URL",
    ):
        assert private_value not in serialized


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"age_band": "13-15"}, "age band"),
        ({"activity": "internet"}, "activity"),
        ({"language": "sv"}, "language"),
        ({"duration_minutes": 10}, "duration"),
        ({"duration_minutes": 90}, "duration"),
        ({"nickname": "x" * 33}, "nickname"),
    ],
)
def test_kids_profile_rejects_unbounded_values(kwargs: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError, match=f"(?i){message}"):
        KidsProfile(**kwargs)


def test_runtime_kids_mode_forces_moderated_pipeline_and_removes_private_tools() -> None:
    robot = FakeRobot()
    runtime = HermesVoiceRuntime(robot, threading.Event())
    runtime._audio_ready = True
    profile = KidsProfile(activity="quiz", duration_minutes=15, motion_enabled=True)
    config = AppConfig(
        conversation_mode="realtime",
        camera_enabled=True,
        camera_feed_enabled=True,
        face_tracking_enabled=True,
        doa_enabled=True,
    )

    status = runtime.start_kids_mode(profile, greet=False)
    effective = runtime._kids_voice_config(config)

    assert status["active"] is True
    assert status["locked"] is True
    public_profile = status["profile"]
    assert isinstance(public_profile, dict)
    assert "nickname" not in public_profile
    assert status["tool_policy"] == "voice-state-motion-only"
    assert effective.conversation_mode == "pipeline"
    assert effective.kids_mode_enabled is True
    assert effective.kids_session_id.startswith("kids-")
    session_token = effective.kids_session_id.removeprefix("kids-")
    assert len(session_token) == 32
    assert set(session_token) <= set("0123456789abcdef")
    assert effective.kids_age_band == "7-9"
    assert effective.kids_activity == "quiz"
    assert effective.camera_enabled is False
    assert effective.camera_feed_enabled is False
    # Local face following reuses the saved Owner setting (daemon-local, no AI camera upload);
    # Kids motion-off and a saved "off" both keep it off.
    assert effective.face_tracking_enabled is True
    assert runtime._kids_voice_config(replace(config, face_tracking_enabled=False)).face_tracking_enabled is False
    assert effective.doa_enabled is False
    assert effective.agent_tools_enabled is False
    assert effective.power_tools_enabled is False
    assert effective.robot_tools_enabled is False
    assert effective.continuous_conversation is True
    assert effective.system_prompt != config.system_prompt
    assert runtime._kids_session_is_current(effective.kids_session_id) is True
    assert runtime._kids_session_is_current("kids-stale") is False
    current_generation = runtime._kids_generation
    runtime._expire_kids_mode(current_generation - 1)
    assert runtime.status()["kids_mode"]["active"] is True  # type: ignore[index]

    stopped = runtime.stop_kids_mode(fold=False)
    assert robot.cancel_calls == 1
    assert stopped["active"] is False
    assert stopped["locked"] is False
    assert stopped["profile"] is None
    assert stopped["last_end_reason"] == "parent"
    assert stopped["last_fold_succeeded"] is None


def test_runtime_generated_kids_session_id_passes_real_bridge_handler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "test-openai-key")
    runtime = HermesVoiceRuntime(FakeRobot(), threading.Event())
    runtime._audio_ready = True
    runtime.start_kids_mode(KidsProfile(activity="quiz", duration_minutes=15), greet=False)
    effective = runtime._kids_voice_config(AppConfig())

    bridge_path = ROOT / "companion" / "hermes_reachy_bridge.py"
    spec = importlib.util.spec_from_file_location("runtime_session_bridge", bridge_path)
    assert spec and spec.loader
    bridge_module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bridge_module)
    bridge = bridge_module.Bridge(api_key="secret", hermes_url="http://127.0.0.1:8642", profile=None)

    async def moderation_clear(_text: str, _key: str) -> bool:
        return False

    monkeypatch.setattr(bridge, "_moderation_flagged", moderation_clear)

    class Upstream:
        status = 200

        async def json(self, **_kwargs) -> dict[str, object]:
            return {"choices": [{"message": {"content": "Bridge accepted this session."}}]}

    class Context:
        async def __aenter__(self) -> Upstream:
            return Upstream()

        async def __aexit__(self, *_args) -> None:
            return None

    class Http:
        def post(self, *_args, **_kwargs) -> Context:
            return Context()

    class Request:
        headers = {"Authorization": "Bearer secret"}

        async def json(self) -> dict[str, object]:
            return {
                "input": "Hello",
                "session_id": effective.kids_session_id,
                "profile": {"age_band": "7-9", "activity": "quiz", "language": "en"},
            }

    bridge.http = Http()
    response = asyncio.run(bridge.kids_chat(Request()))
    payload = json.loads(response.text)
    assert payload["text"] == "Bridge accepted this session."
    assert payload["speech_approval"]
    assert payload["fallback_speech_approval"]
    runtime.stop_kids_mode(fold=False)


def test_kids_fold_failure_is_reported_without_false_success(monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = HermesVoiceRuntime(FakeRobot(), threading.Event())
    runtime._audio_ready = True
    runtime.start_kids_mode(KidsProfile(duration_minutes=15), greet=False)

    def fail_fold(*_args, **_kwargs):
        raise RuntimeError("motor controller unavailable")

    monkeypatch.setattr(runtime, "set_power_mode", fail_fold)
    with pytest.raises(RuntimeError, match="motor controller unavailable"):
        runtime.stop_kids_mode(reason="time_limit", fold=True)
    status = runtime.status()["kids_mode"]
    assert status["active"] is False  # type: ignore[index]
    assert status["last_fold_succeeded"] is False  # type: ignore[index]
    assert "fold_failed" in status["last_end_reason"]  # type: ignore[operator,index]


def test_runtime_pushes_kids_pcm_chunks_directly_to_reachy_audio() -> None:
    pushed: list[np.ndarray] = []

    class StreamingMedia:
        def push_audio_sample(self, sample: np.ndarray) -> None:
            pushed.append(sample.copy())

    robot = SimpleNamespace(media=StreamingMedia())
    runtime = HermesVoiceRuntime(robot, threading.Event())
    runtime._output_sample_rate = 24000

    class StreamingClient:
        last_tts_provider = "elevenlabs-flash-stream"
        config = SimpleNamespace(kids_mode_enabled=False, kids_session_id="")

        @staticmethod
        def iter_kids_speech(_text: str, *, should_stop=None):
            assert should_stop is not None
            yield b"\x00"
            yield b"\x00\xff\x7f"

    interrupted = runtime._play_kids_stream(StreamingClient(), "Hello", barge_in=False)  # type: ignore[arg-type]

    assert interrupted is False
    assert pushed
    samples = np.concatenate(pushed)
    assert samples.shape == (2,)
    assert samples[0] == pytest.approx(0.0)
    assert samples[1] > 0.99


def test_player_picker_stream_preserves_explicit_base_gesture() -> None:
    class StreamingMedia:
        @staticmethod
        def push_audio_sample(_sample: np.ndarray) -> None:
            pass

    class Motion:
        def __init__(self) -> None:
            self.speaking_calls = 0

        def speaking(self) -> None:
            self.speaking_calls += 1

    class StreamingClient:
        last_tts_provider = "elevenlabs-flash-stream"
        config = SimpleNamespace(kids_mode_enabled=False, kids_session_id="")

        @staticmethod
        def iter_kids_speech(_text: str, *, should_stop=None):
            assert should_stop is not None
            yield b"\x00\x00"

    runtime = HermesVoiceRuntime(SimpleNamespace(media=StreamingMedia()), threading.Event())
    runtime._output_sample_rate = 24000
    motion = Motion()
    runtime._motion = motion  # type: ignore[assignment]

    runtime._play_kids_stream(
        StreamingClient(),  # type: ignore[arg-type]
        "Is it a lamp?",
        barge_in=False,
        animate_motion=False,
    )

    assert motion.speaking_calls == 0


def test_kids_stream_stop_cancels_while_network_producer_is_active() -> None:
    import time

    class StreamingMedia:
        def push_audio_sample(self, _sample: np.ndarray) -> None:
            pass

        def clear_player(self) -> None:
            pass

    runtime = HermesVoiceRuntime(SimpleNamespace(media=StreamingMedia()), threading.Event())
    runtime._output_sample_rate = 24000

    class SlowClient:
        last_tts_provider = "elevenlabs-flash-stream"
        config = SimpleNamespace(kids_mode_enabled=False, kids_session_id="")

        @staticmethod
        def iter_kids_speech(_text: str, *, should_stop=None):
            assert should_stop is not None
            yield b"\x00\x00" * 1200
            while not should_stop():
                time.sleep(0.01)

    timer = threading.Timer(0.05, runtime._conversation_stop_requested.set)
    timer.start()
    started = time.monotonic()
    try:
        assert runtime._play_kids_stream(SlowClient(), "Hello", barge_in=False) is False  # type: ignore[arg-type]
    finally:
        timer.cancel()
    assert time.monotonic() - started < 1.0


def test_kids_stream_rejects_work_from_replaced_session() -> None:
    runtime = HermesVoiceRuntime(SimpleNamespace(media=SimpleNamespace()), threading.Event())
    with runtime._kids_lock:
        runtime._kids_active = True
        runtime._kids_session_id = "kids-current"

    class StaleClient:
        config = SimpleNamespace(kids_mode_enabled=True, kids_session_id="kids-old")
        last_tts_provider = ""

        @staticmethod
        def iter_kids_speech(_text: str, *, should_stop=None):
            raise AssertionError("stale session must be rejected before opening the stream")
            yield b""  # pragma: no cover

    assert runtime._play_kids_stream(StaleClient(), "Hello", barge_in=False) is False  # type: ignore[arg-type]


def test_kids_tab_has_activities_direct_controls_disclosures_and_end_button() -> None:
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    main = (STATIC / "main.js").read_text(encoding="utf-8")
    style = (STATIC / "style.css").read_text(encoding="utf-8")
    backend = (ROOT / "homebody" / "main.py").read_text(encoding="utf-8")

    assert 'data-tab="kids"' in html
    assert 'data-panel="kids"' in html
    for activity in ("buddy", "story", "quiz", "riddles", "calm", "ispy"):
        assert f'data-kids-activity="{activity}"' in html
    assert 'id="kids-ispy-camera-consent"' in html
    assert 'id="kids-age-band"' in html
    assert 'id="kids-duration"' in html
    assert 'id="kids-motion-enabled"' in html
    assert 'id="kids-stop-button"' in html
    assert "parent PIN" not in html
    assert "parent_pin" not in main
    assert "/api/kids/parent/" not in backend
    assert "Stay nearby." in html
    assert "go to your configured AI providers" in html
    assert "cannot reach files, messages or home controls" in html
    assert 'fetch("/api/kids/start"' in main
    assert 'fetch("/api/kids/stop"' in main
    assert 'kidsCameraActive ? "Camera search"' in main
    assert '$("kids-stop-button").disabled = !kidsActive || kidsEndPending;' in main
    assert "homebody-kids-profile" in main
    persisted_profile = main.split(
        'window.localStorage.setItem("homebody-kids-profile"',
        1,
    )[1].split(";", 1)[0]
    assert "camera_consent" not in persisted_profile
    assert "enabled: !kidsActive" in main
    assert ".kids-activities" in style
    assert 'post("/api/kids/start")' in backend
    assert 'post("/api/kids/stop")' in backend


def test_kids_static_assets_advance_pwa_cache_together() -> None:
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    worker = (STATIC / "service-worker.js").read_text(encoding="utf-8")
    assert "homebody-shell-v" in worker
    # Companion card assets advance with the shell revision.
    for asset in ("style.css", "camera.js", "main.js", "companion.js"):
        assert f"/static/{asset}?v=130" in html
        assert f'"/static/{asset}?v=130"' in worker


def test_runtime_reports_kids_session_start_replacement_and_end_to_bridge() -> None:
    runtime = HermesVoiceRuntime(FakeRobot(), threading.Event())
    runtime._audio_ready = True
    reported: list[tuple[str, bool]] = []
    runtime._notify_bridge_kids_session_async = (  # type: ignore[method-assign]
        lambda session_id, active: reported.append((session_id, active))
    )

    runtime.start_kids_mode(KidsProfile(activity="quiz", duration_minutes=15), greet=False)
    first = runtime._kids_session_id
    runtime.start_kids_mode(KidsProfile(activity="riddles", duration_minutes=15), greet=False)
    second = runtime._kids_session_id
    runtime.stop_kids_mode(fold=False)

    assert first != second
    assert reported == [(first, True), (first, False), (second, True), (second, False)]


def test_kids_bridge_calls_use_the_runtime_client_factory(monkeypatch: pytest.MonkeyPatch) -> None:
    created: list[object] = []

    class RecordingClient:
        def __init__(self, config: object) -> None:
            created.append(config)
            self.states: list[tuple[str, bool]] = []

        def set_kids_session_state(self, session_id: str, *, active: bool) -> None:
            self.states.append((session_id, active))

        def close(self) -> None:
            pass

    monkeypatch.setattr("homebody.runtime.HermesBridgeClient", RecordingClient)
    runtime = HermesVoiceRuntime(FakeRobot(), threading.Event())

    runtime._notify_bridge_kids_session("kids-" + "e" * 32, True)

    assert len(created) == 1
