"""Shared calendars, read-only. A local fake Home Assistant; no real calendar."""

import asyncio
import json
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer

from companion import everyday_host
from companion.everyday_tools import EverydayConfig, bounded_result_content

ZONE = ZoneInfo("Europe/Amsterdam")
NOW = datetime(2026, 12, 29, 16, 30, tzinfo=ZONE)
FAMILY = [
    {"summary": "Zwemles", "start": {"dateTime": "2026-12-30T14:30:00+00:00"},
     "end": {"dateTime": "2026-12-30T15:15:00+00:00"}, "location": "Zwembad", "description": "PIN 1234", "uid": "u"},
    {"summary": "Vakantie", "start": {"date": "2026-12-28"}, "end": {"date": "2027-01-02"}},
    {"summary": "Verjaardag oma", "start": {"date": "2026-12-30"}, "end": {"date": "2026-12-31"}},
    {"summary": "broken", "start": {}, "end": None}, "not an event",
]


def ask(calendars, *, status=None, current=lambda: True, now=NOW, **args):
    asked = []

    async def main():
        async def events(request):
            entity = request.match_info["entity"]
            asked.append((entity, request.query["start"], request.query["end"]))
            return web.json_response(calendars[entity], status=(status or {}).get(entity, 200))

        app = web.Application()
        app.router.add_get("/api/calendars/{entity}", events)  # GET only: any write would be a 404/405
        async with TestServer(app) as server, ClientSession() as http:
            actions = SimpleNamespace(config=SimpleNamespace(hass_url=str(server.make_url("")).rstrip("/")),
                                      _headers=lambda: {})
            tools = SimpleNamespace(config=SimpleNamespace(calendars={e: e.split(".")[1].title() for e in calendars}),
                                    broker=SimpleNamespace(actions=actions), _zone=lambda: ZONE,
                                    clock=now.timestamp)
            return await everyday_host.read_calendar(tools, {"start_day": "today", "days": 1, **args}, http, current)

    return asyncio.run(main()), asked


def test_reads_local_days_in_order_without_notes():
    result, asked = ask({"calendar.family": FAMILY}, start_day="tomorrow")
    assert asked == [("calendar.family", "2026-12-30T00:00:00+01:00", "2026-12-31T00:00:00+01:00")]
    assert [i["title"] for i in result["items"]] == ["Vakantie", "Verjaardag oma", "Zwemles"]
    assert result["items"][0]["last_day"] == "Friday 2027-01-01" and "last_day" not in result["items"][1]
    assert result["items"][2] == {"title": "Zwemles", "day": "Wednesday 2026-12-30", "from": "15:30", "until": "16:15",
                                  "place": "Zwembad", "calendar": "Family"}
    assert "1234" not in json.dumps(result) and result["untrusted"] and result["now"].startswith("Tuesday")


def test_find_and_same_event_in_two_calendars():
    result, _ = ask({"calendar.family": FAMILY, "calendar.tim": FAMILY[:1]}, days=366, find=["swimming", "zwemLES"])
    assert [i["title"] for i in result["items"]] == ["Zwemles"] and result["total"] == 1
    assert "another name" in ask({"calendar.family": FAMILY}, days=366, find=["tandarts"])[0]["note"]


def test_a_silent_calendar_is_never_an_empty_day():
    result, _ = ask({"calendar.family": [], "calendar.tim": []}, status={"calendar.tim": 500})
    assert result["ok"] and result["not_checked"] == ["Tim"] and result["items"] == []
    result, _ = ask({"calendar.family": []}, status={"calendar.family": 401})
    assert result["ok"] is False and "items" not in result
    assert ask({})[0]["ok"] is False


def test_clock_change_bad_dates_and_ended_conversation():
    _, asked = ask({"calendar.family": []}, start_day="2027-03-28")
    assert asked[0][1:] == ("2027-03-28T00:00:00+01:00", "2027-03-29T00:00:00+02:00")
    for bad in ("maandag", "2026-13-01", "9999-12-31"):
        result, asked = ask({"calendar.family": FAMILY}, start_day=bad)
        assert result["ok"] is False and not asked
    with pytest.raises(everyday_host.ActionValidationError):
        ask({"calendar.family": FAMILY}, current=lambda: False)


def test_long_periods_stay_valid_and_say_so():
    many = [{**FAMILY[2], "summary": f"Afspraak {n}"} for n in range(80)]
    result, _ = ask({"calendar.family": many}, days=31)
    shown = json.loads(bounded_result_content(result))
    assert shown == result and result["total"] == 80 and 5 < len(shown["items"]) < 80
    assert result["incomplete"] and result["nothing_known_after"] == "Wednesday 2026-12-30"
    assert "incomplete" not in ask({"calendar.family": FAMILY}, days=31)[0]


def test_only_named_calendars_can_be_configured():
    def load(value):
        return EverydayConfig.from_env(lambda name: value if name == "REACHY_EVERYDAY_CALENDARS" else "").calendars

    assert load("") == {} and load('{"calendar.family": " Family "}') == {"calendar.family": "Family"}
    for bad in ('["calendar.family"]', '{"light.hall": "Hall"}', '{"calendar.a/../b": "x"}', '{"calendar.a": ""}'):
        with pytest.raises(ValueError):
            load(bad)
