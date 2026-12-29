from __future__ import annotations

import json
import threading
import time
from dataclasses import replace

import httpx
import numpy as np
import pytest
from fastapi.testclient import TestClient
from test_gate_1r_3_realtime_lifecycle import make_runtime as make_realtime_runtime

import homebody.main as main_module
from homebody.config import AppConfig
from homebody.local_vision import LocalVisionClient, LocalVisionError
from homebody.main import Homebody
from homebody.realtime_client import RealtimeEvent
from homebody.voice_realtime import camera_call_purpose

JPEG = b"\xff\xd8fake-jpeg\xff\xd9"


def vision_client(handler) -> LocalVisionClient:  # type: ignore[no-untyped-def]
    return LocalVisionClient("http://jetson.local:11434/v1/", "qwen2.5vl:3b", transport=httpx.MockTransport(handler))


def test_describe_sends_one_inline_image_and_returns_only_text() -> None:
    seen: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url == "http://jetson.local:11434/v1/chat/completions"
        seen.append(json.loads(request.content))
        content = " A red\n mug. "
        return httpx.Response(200, json={"model": "qwen2.5vl:3b", "choices": [{"message": {"content": content}}]})

    with vision_client(handler) as client:
        result = client.describe(JPEG, "What is on the desk?")

    assert result["answer"] == "A red mug."
    assert result["model"] == "qwen2.5vl:3b"
    payload = seen[0]
    assert payload["model"] == "qwen2.5vl:3b"
    user = payload["messages"][1]["content"]  # type: ignore[index]
    assert user[0] == {"type": "text", "text": "What is on the desk?"}
    assert user[1]["image_url"]["url"].startswith("data:image/jpeg;base64,")


def test_describe_accepts_content_parts_and_rejects_empty_or_failed_answers() -> None:
    responses = iter(
        [
            httpx.Response(200, json={"choices": [{"message": {"content": [{"type": "text", "text": "A plant"}]}}]}),
            httpx.Response(200, json={"choices": [{"message": {"content": ""}}]}),
            httpx.Response(404, text="model 'qwen2.5vl:3b' not found, try pulling it first"),
        ]
    )
    with vision_client(lambda request: next(responses)) as client:
        assert client.describe(JPEG, "?")["answer"] == "A plant"
        with pytest.raises(LocalVisionError, match="empty answer"):
            client.describe(JPEG, "?")
        with pytest.raises(LocalVisionError, match="HTTP 404.*try pulling"):
            client.describe(JPEG, "?")
        with pytest.raises(LocalVisionError, match="1 MB"):
            client.describe(b"x" * 1_000_001, "?")


def test_unreachable_server_is_reported_plainly() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Connection refused")

    with vision_client(handler) as client:
        with pytest.raises(LocalVisionError, match="not reachable"):
            client.health()


def test_health_reports_whether_the_model_is_pulled() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [{"id": "gemma3:4b"}, {"id": "qwen2.5vl:3b"}]})

    with vision_client(handler) as client:
        health = client.health()

    assert health["model_listed"] is True and health["models"] == ["gemma3:4b", "qwen2.5vl:3b"]


class FakeVision:
    def __init__(self, answer: str = "A blue notebook", error: str = "") -> None:
        self.answer = answer
        self.error = error
        self.questions: list[str] = []

    def __enter__(self) -> FakeVision:
        return self

    def __exit__(self, *_exc: object) -> None:
        pass

    def describe(self, jpeg: bytes, question: str, *, is_current=None) -> dict[str, object]:
        self.questions.append(question)
        if self.error:
            raise LocalVisionError(self.error)
        return {"answer": self.answer, "model": "qwen2.5vl:3b", "latency_ms": 840}


def vision_config(**overrides: object) -> AppConfig:
    values: dict[str, object] = {"local_vision_enabled": True, "camera_enabled": True}
    values.update(overrides)
    return AppConfig(**values)  # type: ignore[arg-type]


def test_runtime_answers_locally_and_records_status() -> None:
    runtime = make_realtime_runtime()
    vision = FakeVision()
    runtime._new_local_vision_client = lambda config: vision  # type: ignore[method-assign]
    runtime.camera_snapshot = lambda: JPEG  # type: ignore[method-assign]

    result = runtime.describe_camera_view("What is that?", config=vision_config())

    assert result["answer"] == "A blue notebook"
    assert vision.questions == ["What is that?"]
    status = runtime.status()
    assert status["local_vision_answers"] == 1 and status["local_vision_last_latency_ms"] == 840


@pytest.mark.parametrize(
    ("config", "message"),
    [
        (vision_config(local_vision_enabled=False), "Local vision is turned off"),
        (vision_config(camera_enabled=False), "Camera access is disabled"),
    ],
)
def test_runtime_refuses_when_local_vision_or_camera_is_off(config: AppConfig, message: str) -> None:
    runtime = make_realtime_runtime()
    runtime.camera_snapshot = lambda: pytest.fail("no frame may be captured")  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match=message):
        runtime.describe_camera_view("?", config=config)


def test_runtime_respects_privacy_modes_before_capturing() -> None:
    runtime = make_realtime_runtime()
    runtime._power_mode = "sleep"
    runtime._privacy_requested.set()
    runtime._new_local_vision_client = lambda config: pytest.fail("no model call in privacy")  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="privacy"):
        runtime.describe_camera_view("?", config=vision_config())


def test_runtime_reports_vision_server_errors() -> None:
    runtime = make_realtime_runtime()
    runtime._new_local_vision_client = lambda config: FakeVision(error="Local vision server is not reachable")  # type: ignore[method-assign]
    runtime.camera_snapshot = lambda: JPEG  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="not reachable"):
        runtime.describe_camera_view("?", config=vision_config())

    assert runtime.status()["local_vision_last_error"] == "Local vision server is not reachable"


def test_camera_call_purpose_reads_the_tool_arguments() -> None:
    payload = {"item": {"arguments": json.dumps({"purpose": "  read the   label on the box "})}}

    assert camera_call_purpose(payload) == "read the label on the box"
    assert camera_call_purpose({"item": {"arguments": "not json"}}) == ""


def test_realtime_camera_call_sends_a_local_description_instead_of_the_image(monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = make_realtime_runtime()
    vision = FakeVision(answer="A cup of tea next to a laptop")
    runtime._new_local_vision_client = lambda config: vision  # type: ignore[method-assign]
    runtime._capture_camera_jpeg = lambda **kwargs: JPEG  # type: ignore[method-assign]
    sessions: list[object] = []

    class CameraSession:
        def __init__(self, config: AppConfig, **_kwargs: object) -> None:
            self.results: list[tuple[str, dict[str, object]]] = []
            self.frames: list[str] = []
            self.sent = False
            sessions.append(self)

        def start(self) -> None:
            pass

        def send_audio(self, samples: np.ndarray) -> None:
            pass

        def events(self) -> list[RealtimeEvent]:
            if self.sent:
                if self.results:
                    runtime._request_conversation_stop()
                return []
            self.sent = True
            item = {
                "type": "function_call",
                "name": "capture_reachy_camera",
                "status": "completed",
                "call_id": "call-1",
                "arguments": json.dumps({"purpose": "what is on the table"}),
            }
            return [
                RealtimeEvent(
                    "conversation.item.input_audio_transcription.completed",
                    {"transcript": "Look at this table", "item_id": "user-1"},
                ),
                RealtimeEvent("response.output_item.done", {"item": item}),
            ]

        def send_tool_result(self, call_id: str, result: dict[str, object], **_kwargs: object) -> None:
            self.results.append((call_id, result))

        def send_camera_frame(self, call_id: str, jpeg: bytes) -> None:
            self.frames.append(call_id)

        def send_camera_error(self, call_id: str, message: str) -> None:
            raise AssertionError(message)

        def close(self) -> None:
            pass

    monkeypatch.setattr("homebody.runtime.RealtimeBridgeSession", CameraSession)

    def read_frame() -> np.ndarray:
        time.sleep(0.001)
        return np.zeros(160, dtype=np.float32)

    runtime._read_16k_frame = read_frame  # type: ignore[method-assign]
    config = AppConfig(
        conversation_mode="realtime",
        conversation_timeout_seconds=5.0,
        camera_enabled=True,
        local_vision_enabled=True,
        look_provider="local",
    )
    runtime.config_loader = lambda: config  # type: ignore[method-assign]

    # Holistic companion: the camera call runs through the fenced one-frame look, which the wake loop
    # always enters while owning the voice slot; the test holds it the same way.
    with runtime._voice_activity_lock:
        runtime._run_realtime_conversation(config)

        session = sessions[0]
        deadline = time.monotonic() + 2.0
        while not session.results and time.monotonic() < deadline:  # type: ignore[attr-defined]
            time.sleep(0.01)
    assert session.frames == []  # type: ignore[attr-defined]
    assert session.results == [  # type: ignore[attr-defined]
        (
            "call-1",
            {
                "ok": True,
                "image_attached": False,
                "seen_by": "local_vision",
                "description": "A cup of tea next to a laptop",
            },
        )
    ]
    assert vision.questions == ["Look at this table"]  # the person's words, never model-selected consent


def build_client(monkeypatch: pytest.MonkeyPatch, config: AppConfig) -> tuple[Homebody, TestClient, list]:
    saved: list[AppConfig] = []
    monkeypatch.setattr(main_module, "load_config", lambda: config)
    monkeypatch.setattr(main_module, "save_config", lambda value: saved.append(value))
    app = Homebody(False)
    return app, TestClient(app.settings_app), saved


KEY = {"Authorization": "Bearer sk-secret"}


def test_describe_route_needs_a_runtime_and_maps_refusals(monkeypatch: pytest.MonkeyPatch) -> None:
    app, client, _saved = build_client(monkeypatch, replace(vision_config(), api_key="sk-secret"))

    assert client.post("/api/vision/describe", json={"question": "?"}, headers=KEY).status_code == 409

    class Runtime:
        kids_controls_locked = False

        def describe_camera_view(self, question: str) -> dict[str, object]:
            if question == "fail":
                raise RuntimeError("Local vision is turned off in Reachy settings")
            return {"answer": "A lamp", "model": "m", "latency_ms": 5}

    app._runtime = Runtime()  # type: ignore[assignment]
    assert client.post("/api/vision/describe", json={"question": "What?"}, headers=KEY).json()["answer"] == "A lamp"
    refused = client.post("/api/vision/describe", json={"question": "fail"}, headers=KEY)
    assert refused.status_code == 409 and "turned off" in refused.json()["detail"]
    assert client.post("/api/vision/describe", json={"question": "x" * 301}, headers=KEY).status_code == 422


def test_describe_route_requires_the_bridge_key(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[str] = []

    class Runtime:
        kids_controls_locked = False

        def describe_camera_view(self, question: str) -> dict[str, object]:
            asked.append(question)
            return {"answer": "A room", "model": "m", "latency_ms": 5}

    app, client, _saved = build_client(monkeypatch, replace(vision_config(), api_key="sk-secret"))
    app._runtime = Runtime()  # type: ignore[assignment]
    body = {"question": "Describe the people here"}
    assert client.post("/api/vision/describe", json=body).status_code == 401
    assert client.post("/api/vision/describe", json=body, headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert client.post("/api/vision/describe", json=body, headers={"Authorization": "Bearer "}).status_code == 401
    assert asked == []

    app, client, _saved = build_client(monkeypatch, vision_config())
    app._runtime = Runtime()  # type: ignore[assignment]
    # Without a configured key there is nothing to check against, so the route stays closed.
    assert client.post("/api/vision/describe", json=body, headers={"Authorization": "Bearer "}).status_code == 503
    assert asked == []


def test_camera_snapshot_stays_closed_without_a_configured_key(monkeypatch: pytest.MonkeyPatch) -> None:
    class Runtime:
        kids_controls_locked = False

        def camera_snapshot(self) -> bytes:
            raise AssertionError("snapshot must not be captured")

    app, client, _saved = build_client(monkeypatch, AppConfig(camera_enabled=True))
    app._runtime = Runtime()  # type: ignore[assignment]
    response = client.post("/api/camera/snapshot", json={"confirm": "camera"}, headers={"Authorization": "Bearer "})
    assert response.status_code == 503


def test_vision_test_route_checks_the_form_values_before_saving(monkeypatch: pytest.MonkeyPatch) -> None:
    _app, client, saved = build_client(monkeypatch, AppConfig())
    used: list[tuple[str, str]] = []

    class FakeClient:
        def __init__(self, url: str, model: str, *, timeout: float) -> None:
            used.append((url, model))

        def __enter__(self) -> FakeClient:
            return self

        def __exit__(self, *_exc: object) -> None:
            pass

        def health(self) -> dict[str, object]:
            return {"reachable": True, "model": used[-1][1], "model_listed": True, "models": []}

    monkeypatch.setattr(main_module, "LocalVisionClient", FakeClient)

    ok = client.post(
        "/api/vision/test",
        json={"local_vision_url": "http://192.168.1.40:11434/v1", "local_vision_model": "gemma3:4b"},
    )
    assert ok.status_code == 200 and ok.json()["model_listed"] is True
    assert used == [("http://192.168.1.40:11434/v1", "gemma3:4b")]
    assert client.post("/api/vision/test", json={"local_vision_url": "ftp://x"}).status_code == 400
    assert saved == []


def test_vision_test_route_needs_the_current_key_to_probe_a_new_url(monkeypatch: pytest.MonkeyPatch) -> None:
    saved_url = "http://192.168.1.40:11434/v1"
    _app, client, _saved = build_client(
        monkeypatch, AppConfig(api_key="sk-secret", local_vision_url=saved_url, local_vision_model="gemma3:4b")
    )
    used: list[str] = []

    class FakeClient:
        def __init__(self, url: str, model: str, *, timeout: float) -> None:
            used.append(url)

        def __enter__(self) -> FakeClient:
            return self

        def __exit__(self, *_exc: object) -> None:
            pass

        def health(self) -> dict[str, object]:
            return {"reachable": True, "model": "gemma3:4b", "model_listed": True, "models": []}

    monkeypatch.setattr(main_module, "LocalVisionClient", FakeClient)

    probe = {"local_vision_url": "http://10.0.0.5:8080/internal"}
    assert client.post("/api/vision/test", json=probe).status_code == 403
    assert client.post("/api/vision/test", json={**probe, "current_api_key": "wrong"}).status_code == 403
    assert used == []
    # The saved server can be tested without the key; a new one with it.
    assert client.post("/api/vision/test", json={}).status_code == 200
    assert client.post("/api/vision/test", json={**probe, "current_api_key": "sk-secret"}).status_code == 200
    assert used == [saved_url, "http://10.0.0.5:8080/internal"]


def test_slow_local_vision_does_not_block_the_realtime_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    # Holistic companion: the Realtime camera call now runs through the fenced one-frame look
    # (same orchestration as the phone/Pipeline entries), so the slow part is the local vision client.
    runtime = make_realtime_runtime()
    release = threading.Event()
    sent: list[tuple[str, dict[str, object]]] = []

    class SlowVision:
        def __enter__(self) -> SlowVision:
            return self

        def __exit__(self, *_exc: object) -> None:
            pass

        def describe(self, jpeg: bytes, question: str, *, is_current=None) -> dict[str, object]:
            release.wait(timeout=5.0)
            return {"answer": "A lamp", "model": "m", "latency_ms": 5}

    config = AppConfig(local_vision_enabled=True, look_provider="local", camera_enabled=True)
    runtime.config_loader = lambda: config  # type: ignore[method-assign]
    runtime._new_local_vision_client = lambda _config: SlowVision()  # type: ignore[method-assign]
    runtime._capture_camera_jpeg = lambda **kwargs: JPEG  # type: ignore[method-assign]

    class Session:
        def send_tool_result(self, call_id: str, result: dict[str, object], **_kwargs: object) -> None:
            sent.append((call_id, result))

        def send_camera_error(self, call_id: str, message: str) -> None:
            raise AssertionError(message)

    assert runtime._voice_activity_lock.acquire(blocking=False)  # the Realtime turn owns the voice slot
    try:
        started = time.monotonic()
        runtime._describe_for_realtime(Session(), "call-1", "what is here", config)  # type: ignore[arg-type]
        assert time.monotonic() - started < 0.5
        assert sent == []
        release.set()
        deadline = time.monotonic() + 2.0
        while not sent and time.monotonic() < deadline:
            time.sleep(0.01)
    finally:
        runtime._voice_activity_lock.release()
    assert sent and sent[0][0] == "call-1" and sent[0][1]["description"] == "A lamp"


def test_redirecting_the_vision_server_needs_the_current_key(monkeypatch: pytest.MonkeyPatch) -> None:
    _app, client, saved = build_client(monkeypatch, AppConfig(api_key="sk-secret"))

    redirect = client.post("/api/settings", json={"local_vision_url": "http://attacker.example/v1"})
    assert redirect.status_code == 403
    assert saved == []

    allowed = client.post(
        "/api/settings",
        json={"local_vision_url": "http://jetson.local:11434/v1", "current_api_key": "sk-secret"},
    )
    assert allowed.status_code == 200
    assert saved[-1].local_vision_url == "http://jetson.local:11434/v1"

    toggled = client.post("/api/settings", json={"local_vision_enabled": True, "local_vision_model": "gemma3:4b"})
    assert toggled.status_code == 200


def test_an_update_never_moves_saved_local_looks_to_openai(tmp_path) -> None:
    from homebody.config import load_config, merge_config, save_config

    path = tmp_path / "config.json"
    path.write_text('{"local_vision_enabled": true}')
    saved = load_config(path)
    assert saved.look_provider == "local"
    save_config(merge_config(saved, {"look_provider": "openai"}), path)
    assert load_config(path).look_provider == "openai" and load_config(path).local_vision_enabled
    path.write_text('{"local_vision_enabled": false}')
    assert load_config(path).look_provider == "openai" == AppConfig().look_provider


@pytest.mark.parametrize(
    "updates",
    [
        {"look_provider": "elsewhere"},
        {"local_vision_url": "not-a-url"},
        {"local_vision_url": "file:///etc/passwd"},
        {"local_vision_model": " "},
    ],
)
def test_invalid_local_vision_settings_are_rejected(updates: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        AppConfig(**updates)  # type: ignore[arg-type]


def test_settings_and_camera_card_expose_local_vision() -> None:
    from pathlib import Path

    static = Path(main_module.__file__).parent / "static"
    html = (static / "index.html").read_text(encoding="utf-8")
    script = (static / "main.js").read_text(encoding="utf-8")

    for element in ("local_vision_enabled", "local_vision_url", "local_vision_model", "local_ai_accelerator"):
        assert f'name="{element}"' in html
        assert f'"{element}"' in script
    assert 'id="local-vision-ask"' in html and "/api/vision/describe" in script and "/api/vision/test" in script
    assert "answer.textContent = body.answer" in script
    assert 'id="local-vision-meta"' in html
