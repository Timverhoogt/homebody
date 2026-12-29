"""No hardware: stale callbacks must not recover camera, wake, text or home authority."""

import asyncio
import base64
import json
import threading
from dataclasses import replace
from unittest.mock import AsyncMock, Mock

import pytest
from test_everyday_tools import call, make_tools, run_with_ha
from test_live_presence import created, everyday_relay, finish, view_runtime
from test_live_transport import collect, delta
from test_live_voice import FakeLiveSession

from companion.everyday_manifest import local_tool_specs
from companion.live_transport import LiveSessionState, LiveTranscript, LiveTurn, live_turn
from companion.look_intent import confirms_plan
from companion.reachy_agent_broker import BrokerValidationError
from homebody.everyday_runtime import EverydayCallbackScope
from homebody.live_client import LiveBridgeSession


@pytest.mark.parametrize("words", ["", "Please do not start live video. Tell me the time.",
                                   "Kijk niet mee", "Explain 'kijk even mee'", "look at this",
                                   "Kun je meekijken als ik dat ooit vraag?", "Tell me when it boils.",
                                   "Zeg het als het water kookt.", "Kijk even mee, zeg ik altijd tegen hem.",
                                   "Kijk eens naar links", "Hij wil met me meekijken", "If I ask, look along with me",
                                   "Kijk even mee. Doe alle lampen uit.", "Kijk mee en doe de lamp aan",
                                   "Kijk even mee. Nee, laat maar."])
def test_live_view_needs_its_own_affirmative_request(words):
    assert EverydayCallbackScope(transcript=words).refusal("start_reachy_live_view", {})


@pytest.mark.parametrize("words", [
    "Kijk even met me mee.", "Kijk even mee met me", "Kun je even meekijken?", "Wil je even met me meekijken?",
    "Reachy, kijk even mee. Zeg het als de kaart blauw wordt.", "kijk even mee \u2014 zeg het als het kookt",
    "Kijk mee terwijl ik deze kast in elkaar zet.", "Look along with me please.", "Can you watch along with me?",
    "Look along with me, and tell me when it boils.", "Kijk even mee .Zeg het als de pasta klaar is",
])
def test_natural_requests_start_live_view(words):
    assert not EverydayCallbackScope(transcript=words).refusal("start_reachy_live_view", {})


@pytest.mark.parametrize("words", ["Ja, doe maar.", "Ja graag", "Ja, graag!", "ja", "Okay is goed", "Yes, go ahead.",
                                   "Sure", "Prima, doe maar", "Yes please."])
def test_a_natural_yes_confirms_the_offered_plan(words):
    assert confirms_plan(words)


@pytest.mark.parametrize("words", ["", "Ja, maar niet de keuken.", "Nee", "Ja, morgen.", "Ja als het donker is",
                                   "Doe maar niet", "Yes but dimmer", "Ja doe de voordeur open", "Zeker niet"])
def test_a_changed_or_conditional_answer_is_not_a_yes(words):
    assert not confirms_plan(words)


def test_whole_home_overview_keeps_every_device_within_the_result_limit():
    from types import SimpleNamespace

    from companion.everyday_tools import bounded_result_content

    names = {f"light.device_{n}": f"Lamp met een lange naam {n}" for n in range(29)}

    async def states(args, http):
        return {"entities": [{"entity_id": e, "state": "on" if n % 3 else "off", "attributes": {"brightness": 200}}
                             for n, e in enumerate(args["entity_ids"])]}, None, 1.0

    tools = make_tools("http://127.0.0.1:1")
    tools.broker = SimpleNamespace(_home_status=states)
    tools._read_entities = lambda: frozenset(names)
    tools._names_for = lambda entity: (names[entity],)
    content = bounded_result_content(asyncio.run(tools.home_status([], None)))
    assert all(name in content for name in names.values()) and '"complete"' in content


@pytest.mark.parametrize("words", ["", "Kijk even mee.", "Watch this with me!", "Start live video."])
def test_only_fresh_dashboard_or_direct_voice_grant_can_start_once(monkeypatch, words):
    monkeypatch.setattr("homebody.live_view.shrink_jpeg", lambda b: b)
    r, _, session, _, _ = view_runtime()
    closed = threading.Event()
    fence = replace(r.everyday_tool_fence(closed), live=True)
    r._attach_live_session(session, closed)
    if words:
        r._observe_view_words(closed, words)
    else:
        r.request_live_view()
    scope = r._view_callback_scope(words, threading.Event())

    def start():
        return r.execute_everyday_callback("start_reachy_live_view", {}, fence=fence, scope=scope)["ok"]

    try:
        assert start() and not start()
        r.stop_live_view()
        assert not start()
    finally:
        closed.set()
        r.stop_live_view()


def test_cancelled_dashboard_request_cannot_be_replayed():
    r, _, session, sent, _ = view_runtime()
    closed = threading.Event()
    fence = replace(r.everyday_tool_fence(closed), live=True)
    r._attach_live_session(session, closed)
    r.request_live_view()
    scope = r._view_callback_scope("", threading.Event())
    r.stop_live_view()
    r._capture_camera_jpeg = Mock(return_value=b"jpeg")
    try:
        assert not r.execute_everyday_tool("start_reachy_live_view", {}, fence=fence)["ok"]
        assert not r.execute_everyday_callback("start_reachy_live_view", {}, fence=fence, scope=scope)["ok"]
        assert sent == ["start"] and not r._capture_camera_jpeg.called
    finally:
        r.stop_live_view()
        closed.set()


@pytest.mark.parametrize("purpose", ["view", "report"])
def test_stop_discards_automatic_wake_and_payload(purpose):
    r, *_ = view_runtime(initiative_quiet_hours_enabled=False)
    if purpose == "view":
        r.request_live_view()
    else:
        assert r.give_report("job-123", text="answer") == "opening"
    r._request_conversation_stop()
    assert not r._take_button_wake()
    assert not r._take_job_report() and not r._take_live_view_request()


@pytest.mark.parametrize("purpose", ["view", "report"])
def test_late_sleep_cannot_be_woken_by_dashboard_or_report(purpose):
    r, *_ = view_runtime(initiative_quiet_hours_enabled=False)
    r.set_power_mode = Mock()
    modes = iter(["awake"] * (1 if purpose == "view" else 2))
    r._effective_power_mode = lambda: next(modes, "sleep")
    try:
        if purpose == "view":
            r.request_live_view()
        else:
            r.give_report("job-123", text="answer")
    except RuntimeError:
        pass
    assert not r.set_power_mode.called and not r._take_button_wake()


def live_harness():
    r, config, *_ = view_runtime(live_memory_enabled=True)
    r._play_asset = r._clear_streamed_audio = r._discard_audio = Mock()
    r._set_status = r._workspace_event = r._schedule_companion_timer = Mock()
    r._recent_conversation.store([("user", "secret words")], visual=False)
    return r, config


@pytest.mark.parametrize("phase", ["discard", "socket"])
def test_stop_before_start_never_sends_prior_conversation(monkeypatch, phase):
    r, config = live_harness()
    config.bridge_url = "https://example.test"
    socket = Mock()
    session = LiveBridgeSession(config)
    session.wait_started = lambda: []
    r._new_live_session = lambda *a, **kw: session
    if phase == "discard":
        r._discard_audio = lambda _: r._request_conversation_stop()

    def connect(*a, **kw):
        if phase == "socket":
            r._request_conversation_stop()
        return socket

    monkeypatch.setattr("homebody.live_client.connect", connect)
    monkeypatch.setattr(session, "_receive_loop", lambda: None)
    r._run_live_conversation(config)
    assert not any(json.loads(args[0][0])["type"] == "session.start" for args in socket.send.call_args_list)
    assert r._recent_conversation.lines() == ([], False)


def test_stop_immediately_before_memory_store_is_final():
    r, config = live_harness()
    session = FakeLiveSession([])
    r._new_live_session = lambda *a, **kw: session
    r._live_loop = lambda *a, **kw: r._live_lines.append(("user", "private"))
    store = r._recent_conversation.store

    def interrupted(*a, **kw):
        r._request_conversation_stop()
        store(*a, **kw)

    r._recent_conversation.store = interrupted
    r._run_live_conversation(config)
    assert r._recent_conversation.lines() == ([], False)


@pytest.mark.parametrize("purpose", ["view", "report"])
def test_stop_after_wake_ticket_consumption_prevents_admission(purpose):
    r, *_ = view_runtime(initiative_quiet_hours_enabled=False)
    if purpose == "view":
        r.request_live_view()
    else:
        r.give_report("job-123", text="answer")
    assert r._take_button_wake()
    ticket = r._taken_wake
    r.stop_live_view() if purpose == "view" else r._request_conversation_stop()
    assert not r._accept_wake_turn(ticket)


def planner(name, args):
    provider = Mock(name="planner")
    provider.name = "openai-codex"
    provider.model.return_value = "test"
    function = {"name": name, "arguments": json.dumps(args)}
    provider.complete = AsyncMock(side_effect=[
        {"choices": [{"message": {"tool_calls": [{"id": "one", "function": function}]}}]},
        {"choices": [{"message": {"content": "Done"}}]},
    ])
    return provider


def test_host_rejects_live_view_despite_planner_and_prior_words():
    async def check(tools, ha, http):
        name = "start_reachy_live_view"
        execute = AsyncMock(return_value={"ok": True})
        answer = await tools.answer("Earlier: start live video", http=http, provider=planner(name, {}),
                                    key="fake", device_id="dev", generation=7, local_tools=local_tool_specs([name]),
                                    local_executor=execute,
                                    consent_text="Please do not start live video. Tell me the time.")
        assert not answer["tools"][0]["ok"] and not execute.called

    run_with_ha(check)


@pytest.mark.parametrize("case", ["yes", "closed", "different", "expired", "newer", "declined", "not_delivered",
                                  "no_evidence", "revised", "reconnected", "during_read", "overlap"])
def test_plan_requires_separate_matching_confirmation(case):
    async def check(tools, ha, http):
        steps = [{"name": "desk light", "action": "turn_on"}, {"name": "kettle", "action": "turn_on"}]
        provider = planner("home_plan", {"steps": steps, "confirmed": True})
        state = LiveSessionState(revision=1, transcript=LiveTranscript())
        first = LiveTurn(state, 1)
        first.text = "Make it cosy"
        first.offset_ms = 500
        state.transcript.observe(delta("user", 0, 500, first.text))
        state.transcript.consume(500)
        result = await tools.answer(first.text, http=http, provider=provider, key="fake", device_id="dev",
                                    generation=1, turn=first, consent_text=first.text)
        assert "desk light" in result["text"] and "kettle" in result["text"] and not ha.calls
        if case == "overlap":
            state.transcript.observe(delta("user", 600, 700, "ye"))
        if case != "not_delivered":
            first.publish_plan()
        if case == "expired":
            state.plan = replace(state.plan, published_at=state.plan.published_at - 100)
        if case == "reconnected":
            state.transcript.rebase()
        state.revision += 1
        second = LiveTurn(state, 2)
        second.text = "No, not that" if case == "declined" else "yes"
        second.offset_ms = state.transcript.base_ms + 900
        if case != "no_evidence":
            state.transcript.observe(delta("user", 600, 900, second.text))
        state.transcript.consume(second.offset_ms)
        if case == "revised":
            state.transcript.observe(delta("user", 600, 900, "no"))
        if case == "during_read":
            original = tools.broker.actions._state

            async def corrected(*args):
                state.transcript.observe(delta("user", 600, 900, "no"))
                return await original(*args)

            tools.broker.actions._state = corrected
        if case == "closed":
            state.closed.set()
        if case == "newer":
            state.revision += 1

        async def answer():
            return await tools.answer(second.text, http=http, provider=provider, key="fake", device_id="dev",
                                      generation=2 if case == "different" else 1, turn=second,
                                      consent_text=second.text)

        if case in {"closed", "different", "expired", "newer"}:
            with pytest.raises(BrokerValidationError):
                await answer()
        else:
            await answer()
        assert len(ha.calls) == (2 if case == "yes" else 0)
        assert not state.plan and not second.offered_plan

    run_with_ha(check)


@pytest.mark.parametrize("timing", ["before", "delayed_transcript", "after"])
def test_delayed_delegation_cannot_move_a_yes_past_publication(timing):
    tools = make_tools("")
    actions = tools.broker.actions
    actions._state = AsyncMock(return_value={"state": "on"})
    actions._call = AsyncMock()
    plan = [{"name": "desk light", "action": "turn_on"}, {"name": "kettle", "action": "turn_on"}]
    provider = planner("home_plan", {"steps": plan, "confirmed": True})
    held, release, published, completed = (asyncio.Event() for _ in range(4))

    async def reasoner(text, context, execute):
        if text == "Make it cosy":
            held.set()
            await release.wait()
        try:
            result = await tools.answer(text, http=None, provider=provider, key="fake", device_id="dev",
                                        generation=1, turn=live_turn(), consent_text=text)
            return result["text"]
        finally:
            if text == "yes":
                completed.set()

    async def script(ws, received):
        await ws.send_json(delta("user", 0, 500, "Make it cosy"))
        await ws.send_json(created("a", 500))
        await held.wait()
        if timing == "before":
            await ws.send_json(delta("user", 600, 900, "yes"))
        await published.wait()
        if timing != "before":
            await ws.send_json(delta("user", 600, 900, "yes"))
        await ws.send_json(created("b", 900))

    async def steps(ws, events, fake):
        await asyncio.wait_for(held.wait(), 3)
        if timing == "before":
            await collect(ws, events, lambda p: p.get("delta") == "yes")
        if timing == "delayed_transcript":
            # One second of silent PCM has already crossed the relay before the proposal.
            silent_audio = base64.b64encode(bytes(48000)).decode()
            await ws.send_json({"type": "session.input_audio.append", "audio": silent_audio})
            async with asyncio.timeout(3):
                while not any(e["type"] == "session.input_audio.append" for e in fake.received):
                    await asyncio.sleep(0.01)
        release.set()
        await collect(ws, events, lambda p: p.get("state") == "answered")
        assert not actions._call.called
        published.set()
        await asyncio.wait_for(completed.wait(), 3)
        await finish(ws, events)

    everyday_relay(script, steps, reasoner)
    assert actions._call.await_count == (2 if timing == "after" else 0)


def test_model_flag_is_not_consent_even_after_a_proposal():
    async def check(tools, ha, http):
        steps = [{"name": "desk light", "action": "turn_on"}, {"name": "kettle", "action": "turn_on"}]
        for flag in (True, False, True):
            result = await call(tools, http, "home_plan", {"steps": steps, "confirmed": flag})
            assert result["changed"] is False and not ha.calls

    run_with_ha(check)


def test_brightness_readback_must_match_the_actual_level():
    from companion.everyday_host import _apply_step

    async def check(tools, ha, http):
        ha.states["light.desk"].update(state="on", attributes={"brightness": 255})
        step = {"name": "desk light", "entity_id": "light.desk", "action": "turn_on", "brightness": 10}
        result = await _apply_step(tools, step, http, lambda: True)
        assert not result["verified"] and len(ha.calls) == 1

    run_with_ha(check)
