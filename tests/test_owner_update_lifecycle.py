"""Regression gates for SDK-retained lifecycle states and final live-worker admission."""
import hashlib
import json
import os
import shutil
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from test_update_daemon import deployment as deployment
from test_update_daemon import folded
from test_updates import manifest, wheel

from homebody import update_api, update_daemon, update_worker, updates
from homebody.runtime import HermesVoiceRuntime


class SDKLifecycle:
    """Hardware-free SDK 1.9.0 semantics: DONE retained, STOPPING not stoppable."""
    def __init__(self, state="done", stop_race=None):
        self.state = state
        self.stop_race = stop_race
        self.calls = []
        self.polls = 0

    def api(self, path, post=False):
        self.calls.append((path, post))
        if path.endswith("state/full"):
            return folded()
        if not post:
            self.polls += 1
            if self.state == "stopping" and self.polls >= 3:
                self.state = "done"
            return None if self.state is None else {"info": {"name": "reachy_mini_homebody"}, "state": self.state}
        if path.endswith("stop-current-app"):
            if self.stop_race:
                self.state, self.stop_race = self.stop_race, None
            if self.state in {None, "done", "stopping"}:
                httpx.Response(400, request=httpx.Request("POST", "http://localhost" + path)).raise_for_status()
            self.state = None
        else:
            if self.state not in {None, "done"}:
                httpx.Response(400, request=httpx.Request("POST", "http://localhost" + path)).raise_for_status()
            self.state = "running"
        return None


@pytest.mark.parametrize("state", ["done", "stopping", "running", "starting", "error", None])
def test_daemon_stop_handles_the_sdk_retained_status(deployment, state):
    driver = update_daemon.DaemonSlots(deployment[0])
    sdk = SDKLifecycle(state)
    driver.api = sdk.api
    driver.stop()
    assert sdk.state in {None, "done"}
    assert sum(post for _, post in sdk.calls) == (0 if state in {None, "done", "stopping"} else 1)
    driver.start()
    assert sdk.state == "running"


@pytest.mark.parametrize("state", ["done", "stopping"])
def test_clean_exit_or_existing_stop_wins_stop_post_race(deployment, state):
    driver = update_daemon.DaemonSlots(deployment[0])
    sdk = SDKLifecycle("running", stop_race=state)
    driver.api = sdk.api
    driver.stop()
    driver.start()
    assert sdk.state == "running"


def test_stopping_has_a_bounded_wait_and_no_duplicate_stop(deployment, monkeypatch):
    driver = update_daemon.DaemonSlots(deployment[0])
    sdk = SDKLifecycle("stopping")
    sdk.polls = -100
    driver.api = sdk.api
    clock = iter((0, 20, 40, 60))
    monkeypatch.setattr(update_daemon, "time", SimpleNamespace(monotonic=lambda: next(clock), sleep=lambda _: None))
    with pytest.raises(ValueError, match="did not stop"):
        driver.stop()
    assert not any(post for _, post in sdk.calls)


@pytest.mark.parametrize("phase,state", [("queued", "done"), ("queued", "stopping"),
                                         ("stopping", "stopping"), ("starting", "done")])
def test_real_job_recovers_with_sdk_done_and_stopping(deployment, tmp_path, phase, state):
    value, _ = deployment
    driver = update_daemon.DaemonSlots(value)
    driver.python = sys.executable
    driver.preflight = lambda: None
    prior = driver.current.resolve()
    (prior / "homebody/__init__.py").write_text('__version__ = "0.4.0"\n')
    sdk = SDKLifecycle(state)
    driver.api = sdk.api
    def healthy(identity: dict, deadline: float = 90) -> bool:
        path = driver.current / "homebody/release.json"
        version = json.loads(path.read_text())["version"] if path.exists() else "0.4.0"
        return sdk.state == "running" and version == identity["version"]
    driver.healthy = healthy
    artifact = wheel(tmp_path, "0.5.0")
    m = {**manifest(), "python": "3.11,3.12", "size": artifact.stat().st_size,
         "sha256": hashlib.sha256(artifact.read_bytes()).hexdigest()}
    store = updates.Store(Path(value["state"]))
    store.enqueue(m, "0.4.0", [])
    if phase != "queued":
        store.change(phase, prior=str(prior), prior_identity={"version": "0.4.0", "release_id": None, "commit": None})
        if phase == "starting":
            new = driver.slots / "interrupted"
            driver.install(artifact, new)
            driver.switch(new)
    update_worker.run_job(store, driver, download=lambda destination: shutil.copyfile(artifact, destination))
    assert store.read()["job"]["state"] == ("succeeded" if phase == "queued" else "rolled_back")
    assert sdk.state == "running"
    assert (driver.current.resolve() == prior) is (phase != "queued")


@pytest.fixture
def admission(tmp_path, monkeypatch):
    root = tmp_path / "state"
    service = update_api.UpdateService(tmp_path / "catalog")
    value = {"state": str(root), "current": str(Path(update_api.__file__).resolve().parent.parent)}
    monkeypatch.setattr(update_api, "configured_path", lambda: tmp_path / "updater.json")
    monkeypatch.setattr(update_api, "config", lambda _: value)
    updates.atomic_json(root / "worker.json", {"pid": os.getpid(), "heartbeat": time.time()})
    updates.atomic_json(service.root / "catalog.json", {"available": manifest(), "notes": []})
    monkeypatch.setattr(update_api, "installed_identity", lambda: {"version": "0.4.0"})
    runtime = object.__new__(HermesVoiceRuntime)
    runtime._motor_transition_lock = threading.RLock()
    runtime._voice_activity_lock = threading.Lock()
    runtime._kids_lock = threading.RLock()
    runtime.stop_event = threading.Event()
    runtime._control_ready = threading.Event()
    runtime._control_ready.set()
    runtime.status = lambda: {"state": "waiting_for_wake_word", "power_mode": "standby", "motors_enabled": False,
        "head_safely_folded": True, "robot_action_busy": False, "camera_control_active": False,
        "announcement_busy": False, "announcement_queue_depth": 0,
        "kids_mode": {"active": False, "locked": False}, "last_error": ""}
    return root, service, runtime


@pytest.fixture
def standby_install(admission, monkeypatch):
    root, service, runtime = admission
    ready = runtime.status()
    status = {**ready, "power_mode": "awake", "motors_enabled": True, "head_safely_folded": False,
              "face_tracking_active": False, "gesture_detection_active": False,
              "agent": {"current_task": "", "pending_approval": False}}
    runtime.status = lambda: dict(status)
    runtime._privacy_requested = threading.Event()
    runtime._native_sleep_uncertain = False
    runtime._radio = None
    runtime._power_mode = "awake"
    runtime._wake_pose_is_ready = Mock(return_value=True)
    runtime._conversation_stop_generation_lock = threading.Lock()
    runtime._conversation_stop_requested = threading.Event()
    runtime._conversation_stop_generation = 0
    runtime._update_stop_generation = 0
    runtime._stop_face_follow = Mock()
    runtime._show_tell_stop_requested = Mock()
    runtime._companion_teardown = Mock()
    order = []

    def fold(mode, *, standby_check):
        assert mode == "standby" and runtime.control_ready and not runtime.stop_event.is_set()
        assert service.store().read()["job"] is None
        order.append("fold")
        runtime._request_conversation_stop()  # Standby's own voice teardown is not a user Stop.
        standby_check()
        status.update(ready)
        runtime._power_mode = mode

    runtime.set_power_mode = Mock(side_effect=fold)
    driver = Mock()
    driver.preflight_standby.side_effect = lambda: order.append("target")
    driver.check_manifest.side_effect = lambda _: order.append("manifest")
    driver.verify_standby.side_effect = lambda: order.append("physical")
    monkeypatch.setattr(update_api, "discover", lambda _: {"available": manifest(), "notes": []})
    monkeypatch.setattr(update_api, "driver_for", lambda _: driver)
    request = update_api.InstallRequest(confirm="INSTALL", release_id=42, standby=True)
    return SimpleNamespace(service=service, runtime=runtime, request=request, status=status, ready=ready,
                           root=root, driver=driver, order=order, fold=fold)


def test_standby_cannot_run_without_owner_authority(standby_install):
    s = standby_install
    with pytest.raises(ValueError, match="Owner"):
        s.service.install(s.request, s.runtime)
    assert not s.runtime.set_power_mode.called and s.service.store().read()["job"] is None


def test_stop_while_waiting_for_journal_prevents_install(standby_install, monkeypatch):
    s = standby_install
    store = s.service.store()
    transaction = store.transaction

    def delayed():
        s.runtime._request_conversation_stop()
        return transaction()

    monkeypatch.setattr(store, "transaction", delayed)
    monkeypatch.setattr(s.service, "store", lambda: store)
    with pytest.raises(ValueError, match="Stop"):
        s.service.install(s.request, s.runtime, require_owner=lambda: None)
    assert s.order[-1] == "physical" and s.runtime.control_ready
    assert store.read()["job"] is None and not s.runtime.stop_event.is_set()


def test_physical_stop_during_measured_pose_wins_before_kids_lock(standby_install):
    s = standby_install
    r = s.runtime
    r._kids_active = r._kids_locked = False
    r.cancel_agent_work = lambda _: r._request_conversation_stop()
    r.cancel_contextual_offer = r.stop_presentation_window = r.stop_announcements = Mock()
    r.stop_manual_robot_action = Mock()
    entered = threading.Event()
    stop = threading.Thread(target=r.physical_stop)
    lock = r._kids_lock

    class ObservedLock:
        def __enter__(self):
            if threading.current_thread() is stop:
                entered.set()
            lock.acquire()

        def __exit__(self, *_):
            lock.release()

    r._kids_lock = ObservedLock()

    def pose():
        stop.start()
        assert entered.wait(2)
        return True

    r._wake_pose_is_ready = pose
    try:
        with pytest.raises(ValueError, match="Stop"):
            s.service.install(s.request, r, require_owner=lambda: None)
    finally:
        stop.join(2)
    assert not stop.is_alive() and not r.set_power_mode.called
    assert s.service.store().read()["job"] is None and not r.stop_event.is_set()


def test_install_prepares_standby_once_then_checks_hardware(standby_install):
    s = standby_install
    s.service.check()
    assert s.order == []
    job = s.service.install(s.request, s.runtime, require_owner=lambda: None)
    assert s.order == ["target", "manifest", "fold", "physical"]
    assert job["state"] == "queued" and job == s.service.store().read()["job"]
    assert s.runtime.stop_event.is_set() and not s.runtime.control_ready


def test_install_in_verified_standby_checks_hardware_without_another_fold(standby_install):
    s = standby_install
    s.status.update(s.ready)
    s.runtime._power_mode = "standby"
    s.service.install(s.request, s.runtime, require_owner=lambda: None)
    assert s.order == ["target", "manifest", "physical"]


@pytest.mark.parametrize("reason", ["legacy", "wrong_release", "changed", "unsupported", "busy", "kids", "radio",
    "error", "sleep", "meeting", "camera", "tracking", "voice", "pending", "privacy", "unknown", "unsafe_standby",
    "worker", "owner", "stop", "blocked", "late", "uncertain", "manifest", "active_job", "drift"])
def test_unsafe_install_never_moves(standby_install, monkeypatch, reason):
    s = standby_install
    if reason == "legacy":
        s.request = update_api.InstallRequest(confirm="INSTALL", release_id=42)
    elif reason == "wrong_release":
        s.request.release_id = 43
    elif reason == "changed":
        monkeypatch.setattr(update_api, "discover", lambda _: {"available": None, "notes": []})
    elif reason == "unsupported":
        s.driver.preflight_standby.side_effect = ValueError("unsupported")
    elif reason == "busy":
        s.status["robot_action_busy"] = True
    elif reason == "kids":
        s.status["kids_mode"]["locked"] = True
    elif reason == "radio":
        s.runtime._radio = Mock()
        s.runtime._radio.thread.is_alive.return_value = True
    elif reason == "error":
        s.status["last_error"] = "fault"
    elif reason in {"sleep", "meeting"}:
        s.status["power_mode"] = reason
    elif reason == "camera":
        s.status["camera_control_active"] = True
    elif reason == "tracking":
        s.status["face_tracking_active"] = True
    elif reason == "voice":
        s.runtime._voice_activity_lock.acquire()
    elif reason == "pending":
        s.status["agent"]["pending_approval"] = True
    elif reason == "privacy":
        s.runtime._privacy_requested.set()
    elif reason == "unknown":
        s.status["motors_enabled"] = None
    elif reason == "unsafe_standby":
        s.status["power_mode"] = s.runtime._power_mode = "standby"
    elif reason == "worker":
        s.driver.check_manifest.side_effect = lambda _: (s.root / "worker.json").unlink()
    elif reason == "stop":
        s.driver.check_manifest.side_effect = lambda _: s.runtime._request_conversation_stop()
    elif reason == "blocked":
        s.request.confirm = "CHECK"
    elif reason == "late":
        clock = SimpleNamespace(monotonic=lambda: 0, time=time.time)
        monkeypatch.setattr(update_api, "time", clock)
        s.driver.check_manifest.side_effect = lambda _: setattr(clock, "monotonic", lambda: 60)
    elif reason == "uncertain":
        s.runtime._native_sleep_uncertain = True
    elif reason == "drift":
        s.runtime._wake_pose_is_ready.return_value = False
    elif reason == "manifest":
        s.driver.check_manifest.side_effect = ValueError("unsupported")
    elif reason == "active_job":
        s.service.store().enqueue(manifest(), "0.4.0", [])

    def require_owner():
        if reason == "owner" and "manifest" in s.order:
            raise ValueError("revoked")

    prior = s.service.store().read()["job"]
    with pytest.raises(ValueError):
        s.service.install(s.request, s.runtime, require_owner=require_owner)
    assert not s.runtime.set_power_mode.called and s.runtime.control_ready
    assert s.service.store().read()["job"] == prior and not s.runtime.stop_event.is_set()


@pytest.mark.parametrize("reason", ["fold", "pose", "torque", "sdk", "stop", "worker", "owner", "privacy"])
def test_unverified_or_cancelled_standby_never_queues(standby_install, reason):
    s = standby_install

    def fold(mode, *, standby_check):
        if reason == "fold":
            raise RuntimeError("could not fold")
        s.fold(mode, standby_check=standby_check)
        if reason == "pose":
            s.status["head_safely_folded"] = False
        if reason == "torque":
            s.status["motors_enabled"] = True
        if reason == "stop":
            stop = threading.Thread(target=s.runtime._request_conversation_stop)
            stop.start()
            stop.join(timeout=1)
            assert not stop.is_alive()
        if reason == "privacy":
            s.runtime._privacy_requested.set()

    def require_owner():
        if reason == "owner" and "physical" in s.order:
            raise ValueError("revoked")

    s.runtime.set_power_mode.side_effect = fold
    if reason == "sdk":
        s.driver.verify_standby.side_effect = ValueError("SDK distance")
    if reason == "worker":
        s.driver.verify_standby.side_effect = lambda: (s.root / "worker.json").unlink()
    with pytest.raises(ValueError):
        s.service.install(s.request, s.runtime, require_owner=require_owner)
    s.runtime.set_power_mode.assert_called_once()
    assert s.runtime.set_power_mode.call_args.args == ("standby",)
    assert s.service.store().read()["job"] is None
    assert s.runtime.control_ready and not s.runtime.stop_event.is_set()


@pytest.mark.parametrize("phase", ["discover", "preflight", "manifest", "reservation"])
def test_worker_dying_during_install_checks_never_quiesces_runtime(admission, monkeypatch, phase):
    root, service, runtime = admission
    def stale():
        updates.atomic_json(root / "worker.json", {"pid": os.getpid(), "heartbeat": time.time()-60})
    def discover(_):
        if phase == "discover":
            stale()
        return {"available": manifest(), "notes": []}
    driver = Mock()
    if phase == "preflight":
        driver.preflight.side_effect = stale
    if phase == "manifest":
        driver.check_manifest.side_effect = lambda _: stale()
    monkeypatch.setattr(update_api, "discover", discover)
    monkeypatch.setattr(update_api, "driver_for", lambda _: driver)
    if phase == "reservation":
        reserve = runtime.reserve_update
        def deferred(enqueue):
            stale()
            return reserve(enqueue)
        runtime.reserve_update = deferred
    with pytest.raises(ValueError, match="updater|unavailable"):
        service.install(update_api.InstallRequest(confirm="INSTALL", release_id=42), runtime)
    assert not runtime.stop_event.is_set() and runtime.control_ready
    assert service.store().read()["job"] is None


def test_fresh_heartbeat_with_a_dead_pid_is_not_available(admission):
    root, service, _ = admission
    updates.atomic_json(root / "worker.json", {"pid": 99999999, "heartbeat": time.time()})
    assert service.supported()[0] is False


@pytest.mark.parametrize("status", [400, 401, 500])
def test_unexpected_stop_error_is_not_a_successful_race(deployment, status):
    driver = update_daemon.DaemonSlots(deployment[0])
    sdk = SDKLifecycle("running")
    def api(path, post=False):
        if post:
            httpx.Response(status, request=httpx.Request("POST", "http://localhost"+path)).raise_for_status()
        return sdk.api(path, post)
    driver.api = api
    with pytest.raises(httpx.HTTPStatusError):
        driver.stop()
    assert sdk.state == "running"


def test_start_waits_for_in_progress_stop_without_duplicating_it(deployment):
    driver = update_daemon.DaemonSlots(deployment[0])
    sdk = SDKLifecycle("stopping")
    driver.api = sdk.api
    driver.start()
    assert sdk.state == "running"
    assert [path for path, post in sdk.calls if post] == ["/api/apps/start-app/reachy_mini_homebody"]


@pytest.mark.parametrize("heartbeat", [None, [], "bad", {},
    {"pid": True, "heartbeat": 0}, {"pid": -1, "heartbeat": 0},
    {"pid": 1, "heartbeat": "bad"}])
def test_malformed_worker_availability_fails_closed(admission, heartbeat):
    root, service, _ = admission
    updates.atomic_json(root / "worker.json", heartbeat)
    assert service.supported()[0] is False
