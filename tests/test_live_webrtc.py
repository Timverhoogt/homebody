"""The host's GPT-Live video connection against a loopback WebRTC peer; optional host dependency."""

import asyncio
import io
import json

import pytest
from aiohttp import ClientSession, WSMsgType, web
from aiohttp.test_utils import TestServer

pytest.importorskip("aiortc")
from PIL import Image  # noqa: E402

from companion.live_webrtc import RtcStartError, RtcUpstream  # noqa: E402


def jpeg(color):
    out = io.BytesIO()
    Image.new("RGB", (641, 481), color).save(out, "JPEG")
    return out.getvalue()


def test_audio_video_events_and_hide_over_a_real_peer_connection():
    async def main():
        from aiortc import RTCPeerConnection, RTCSessionDescription

        seen = {"frames": [], "events": [], "auth": "", "session": None}
        peers = []

        async def provider(request):
            body = await request.json()
            seen["auth"], seen["session"] = request.headers["Authorization"], body["session"]
            pc = RTCPeerConnection()
            peers.append(pc)

            @pc.on("track")
            def on_track(track):
                async def read():
                    while True:
                        frame = await track.recv()
                        if track.kind == "video":
                            seen["frames"].append(frame.to_ndarray(format="rgb24")[200, 300].tolist())

                asyncio.ensure_future(read())

            @pc.on("datachannel")
            def on_channel(channel):
                channel.send(json.dumps({"type": "session.started"}))

                @channel.on("message")
                def on_message(raw):
                    seen["events"].append(json.loads(raw)["type"])

            await pc.setRemoteDescription(RTCSessionDescription(body["transport"]["sdp"], "offer"))
            await pc.setLocalDescription(await pc.createAnswer())
            return web.json_response({"transport": {"sdp": pc.localDescription.sdp}}, status=201)

        app = web.Application()
        app.router.add_post("/live", provider)
        async with TestServer(app) as server, ClientSession() as http:
            link = RtcUpstream(http, "k", str(server.make_url("/live")))
            await link.start({"model": "gpt-live-1.2", "audio": {"format": {}, "output": {"voice": "cedar"}}})
            first = await link.receive(timeout=10)
            assert first.type == WSMsgType.TEXT and json.loads(first.data)["type"] == "session.started"
            assert seen["auth"] == "Bearer k" and "format" not in seen["session"]["audio"]
            for _ in range(15):
                link.show(jpeg((200, 20, 20)))
                await asyncio.sleep(0.1)
            assert seen["frames"] and seen["frames"][-1][0] > 140 and seen["frames"][-1][1] < 90
            link.hide()
            await asyncio.sleep(0.4)
            count = len(seen["frames"])
            await asyncio.sleep(0.6)
            assert len(seen["frames"]) == count  # nothing more is sent after the view stops
            await link.send_json({"type": "session.close"})
            await asyncio.sleep(0.2)
            assert seen["events"] == ["session.close"]
            await link.close()
            assert link.closed
            for pc in peers:
                await pc.close()

        async def refuse(request):
            return web.json_response({"error": {"message": "sk-secret"}}, status=403)

        app = web.Application()
        app.router.add_post("/live", refuse)
        async with TestServer(app) as server, ClientSession() as http:
            with pytest.raises(RtcStartError) as error:
                await RtcUpstream(http, "k", str(server.make_url("/live"))).start(
                    {"model": "m", "audio": {"output": {}}})
            assert error.value.status == 403 and "sk-" not in str(error.value)

    asyncio.run(main())
