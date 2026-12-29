"""Authenticated Live radio commands with a loopback provider, no real audio or robot."""

import pytest
from aiohttp.test_utils import TestServer
from test_everyday_local_transport import run_host
from test_everyday_workspace_bridge import HEADERS, ctx
from test_live_transport import FakeLive, collect, delta

from companion import live_transport


@pytest.mark.parametrize("words,tool,args", [
    ("Play the radio on the Bluetooth speaker", "start_reachy_radio", {"output": "bluetooth"}),
    ("Zet NPO Radio 2 aan via bluetooth", "start_reachy_radio", {"output": "bluetooth", "station": "npo_radio_2"}),
    ("Turn on the radio", "start_reachy_radio", {}),
    ("Zet NPO Radio 2 aan", "start_reachy_radio", {"station": "npo_radio_2"}),
    ("Play lo-fi radio", "start_reachy_radio", {"station": "lofi"}),
    ("Dans mee", "set_reachy_radio_dance", {"mode": "gentle"}),
    ("Stop dancing", "set_reachy_radio_dance", {"mode": "still"}),
    ("Turn off the radio", "stop_reachy_radio", {}),
])
def test_exact_live_radio_request_is_local_and_single(monkeypatch, words, tool, args):
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic")

    async def test(bridge, client, module):
        async def script(ws, received):
            await ws.send_json(delta("user", 0, 500, words))
            await ws.send_json({
                "type": "session.delegation.created", "offset_ms": 500,
                "delegation": {"id": "del-1", "target": "client"},
            })

        fake = FakeLive(script)
        async with TestServer(fake.app()) as upstream:
            real_serve = live_transport.serve_live

            async def relay(request, **kwargs):
                url = str(upstream.make_url("/v1/live/sessions")).replace("http", "ws", 1)
                return await real_serve(request, upstream_url=url, **kwargs)

            async def forbidden(*args, **kwargs):
                pytest.fail("Exact radio command reached the planner")

            monkeypatch.setitem(bridge.live.__func__.__globals__, "serve_live", relay)
            bridge.everyday.answer = forbidden
            bridge.everyday_llm = object()
            bridge._everyday_key = lambda: "unused"
            events = []
            async with client.ws_connect("/v1/live", headers=HEADERS) as ws:
                await ws.send_json({
                    "type": "session.start", "assistant_mode": "everyday", "model": "gpt-live-1.2",
                    "voice": "cedar", "agent_context": ctx(27, "conversation"),
                    "local_tools": ["start_reachy_radio", "stop_reachy_radio", "set_reachy_radio_dance"],
                })
                await collect(ws, events, lambda e: e["type"] == "everyday.tool_call")
                call = events[-1]
                assert (call["name"], call["arguments"]) == (tool, args)
                await ws.send_json({
                    "type": "everyday.tool_result", "call_id": call["call_id"], "result": {"ok": True},
                })
                await collect(ws, events, lambda e: e.get("state") == "answered")
                await ws.send_json({"type": "session.close"})
                await collect(ws, events, lambda e: e["type"] == "session.closed")
            assert sum(e["type"] == "everyday.tool_call" for e in events) == 1
            assert not any(e["type"].startswith("everyday.") for e in fake.received)
            assert fake.received[0]["session"]["audio"]["output"] == {"voice": "cedar"}

    run_host(test)
