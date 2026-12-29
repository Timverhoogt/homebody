"""Web answers that read pages, and the shared shopping list. Local fixtures only; no provider or home."""

import asyncio
from types import SimpleNamespace

import pytest
from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer

from companion import everyday_host
from companion.everyday_tools import EverydayConfig
from companion.live_budget import LiveBudget


class Redirect:
    """Send the fixed provider URL to a local fixture and keep what was sent."""

    def __init__(self, http, base):
        self.http, self.base, self.sent = http, base, None

    def post(self, url, **kwargs):
        assert url == "https://api.openai.com/v1/responses" and kwargs["allow_redirects"] is False
        self.sent = kwargs
        return self.http.post(self.base, **kwargs)


def lookup(payload, *, status=200, current=lambda: True, usage=None):
    async def main():
        async def handler(request):
            return web.json_response(payload, status=status)

        app = web.Application()
        app.router.add_post("/", handler)
        config = SimpleNamespace(search_provider="openai", web_api_key="k", web_timeout_seconds=3.0,
                                 timezone_name="Europe/Amsterdam", search_api_key="")
        async with TestServer(app) as server, ClientSession() as http:
            redirect = Redirect(http, server.make_url("/"))
            result = await everyday_host.public_search(config, "Wat is het nieuws?", redirect, current, usage)
            return result, redirect.sent

    return asyncio.run(main())


def message(text, *urls):
    return {"type": "message", "content": [{"type": "output_text", "text": text, "annotations": [
        {"type": "url_citation", "url": url, "title": "<b>Title</b>"} for url in urls]}]}


def test_answer_is_speakable_with_public_sources_and_counted_in_the_budget():
    budget = LiveBudget()
    payload = {"usage": {"input_tokens": 10_000, "output_tokens": 100}, "output": [
        {"type": "web_search_call"}, {"type": "web_search_call"},
        message("**Drie** dingen ([nos.nl](https://nos.nl/a?utm_source=x)).", "https://nos.nl/a", "https://nos.nl/a",
                "http://192.168.1.5/admin", "https://nu.nl/b"),
    ]}
    result, sent = lookup(payload, usage=budget.add_text)
    assert result["ok"] and result["answer"].startswith("Drie dingen") and "http" not in result["answer"]
    assert [s["url"] for s in result["sources"]] == ["https://nos.nl/a", "https://nu.nl/b"] and result["untrusted"]
    assert sent["json"]["store"] is False and "Today is" in sent["json"]["instructions"]
    assert budget.spent() == pytest.approx(0.02105)


def test_consulted_pages_are_the_sources_when_the_answer_has_no_citations():
    payload = {"output": [{"type": "web_search_call", "action": {"type": "search", "sources": [
        {"type": "url", "url": "https://nos.nl/a"}, {"type": "url", "url": "http://localhost/x"}]}},
        {"type": "web_search_call", "action": None}, message("Nieuws.")]}
    result, sent = lookup(payload)
    assert [s["url"] for s in result["sources"]] == ["https://nos.nl/a"]
    assert sent["json"]["include"] == ["web_search_call.action.sources"]


@pytest.mark.parametrize("payload,status", [({}, 200), ({"output": "bad"}, 200), ({"output": [message("")]}, 200),
                                            ({"error": {"message": "sk-secret"}}, 500)])
def test_empty_or_failed_lookup_is_honest(payload, status):
    result, _ = lookup(payload, status=status)
    assert result["ok"] is False and "sk-" not in str(result)


def test_result_after_the_conversation_ended_is_refused():
    states = iter([True, False])
    with pytest.raises(everyday_host.ActionValidationError):
        lookup({"output": [message("Late.")]}, current=lambda: next(states))


def test_configuration_is_explicit():
    env = {"REACHY_EVERYDAY_SEARCH_PROVIDER": "openai", "OPENAI_API_KEY": "k",
           "REACHY_EVERYDAY_LIST_ENTITY": "todo.shopping_list"}
    config = EverydayConfig.from_env(lambda name: env.get(name, ""))
    assert config.web_api_key == "k" and config.list_entity == "todo.shopping_list" and "'k'" not in repr(config)
    env = {"REACHY_EVERYDAY_SEARCH_PROVIDER": "brave", "OPENAI_API_KEY": "k"}
    brave = EverydayConfig.from_env(lambda name: env.get(name, ""))
    assert brave.web_api_key == "" and brave.list_entity == ""  # a paid lookup is never an implicit fallback
    with pytest.raises(ValueError):
        EverydayConfig.from_env(lambda name: "lock.front" if name.endswith("LIST_ENTITY") else "")


def with_list(test, *, stuck=False):
    async def main():
        items = [{"uid": "1", "summary": "Melk", "status": "needs_action"},
                 {"uid": "2", "summary": "Kaas", "status": "completed"}]
        calls = []

        async def service(request):
            body, name = await request.json(), request.match_info["name"]
            assert body["entity_id"] == "todo.shopping_list"
            if name == "get_items":
                return web.json_response({"service_response": {"todo.shopping_list": {"items": items}}})
            calls.append((name, body["item"]))
            if not stuck and name == "add_item":
                items.append({"uid": str(len(items) + 1), "summary": body["item"], "status": "needs_action"})
            elif not stuck:
                next(i for i in items if i["uid"] == body["item"])["status"] = body["status"]
            return web.json_response([])

        app = web.Application()
        app.router.add_post("/api/services/todo/{name}", service)
        async with TestServer(app) as server, ClientSession() as http:
            from companion.reachy_agent_actions import AgentActionService

            actions = SimpleNamespace(config=SimpleNamespace(hass_url=str(server.make_url("")).rstrip("/")),
                                      _headers=lambda: {})
            actions._call = lambda *args: AgentActionService._call(actions, *args)
            tools = SimpleNamespace(config=SimpleNamespace(list_entity="todo.shopping_list"),
                                    broker=SimpleNamespace(actions=actions))

            async def use(action, *wanted, current=lambda: True):
                arguments = {"action": action, "items": list(wanted)}
                return await everyday_host.shopping_list(tools, arguments, http, current)

            await test(use, calls)

    asyncio.run(main())


def test_shopping_list_reads_adds_and_checks_off_with_readback():
    async def test(use, calls):
        assert (await use("read"))["items"] == ["Melk"]
        added = await use("add", "eieren", "melk", "eieren", "Kaas")
        assert added["verified"] and added["added"] == ["eieren", "Kaas"] and added["already_on_list"] == ["melk"]
        checked = await use("check_off", "MELK", "bananen")
        assert checked["checked_off"] == ["MELK"] and checked["not_on_list"] == ["bananen"]
        assert calls == [("add_item", "eieren"), ("add_item", "Kaas"), ("update_item", "1")]
        assert not (await use("add"))["ok"]
        calls.clear()
        stopped = await use("add", "brood", current=lambda: False)
        assert not calls and not stopped["ok"] and stopped["not_confirmed"] == ["brood"]

    with_list(test)


def test_shopping_list_never_claims_an_unconfirmed_change():
    async def test(use, calls):
        result = await use("add", "brood")
        assert calls and result["ok"] is False and result["verified"] is False and result["added"] == []

    with_list(test, stuck=True)
