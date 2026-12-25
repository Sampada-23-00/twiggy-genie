"""MCP over real Streamable HTTP, and Genie's code-level guardrails."""
import asyncio

import httpx
import pytest

from twiggy.agent.genie import Genie
from twiggy.agent.intent import parse
from twiggy.agent.mcp_client import TwiggyMCP

REQUIRED = {"search_restaurants", "get_menu", "add_to_cart", "view_cart", "preview_order", "place_order", "track_order", "cancel_order"}


def token(base, **profile):
    body = {"diet": "nonveg", "allergens": [], "city": "Bengaluru", "budget": 500, **profile}
    return httpx.post(f"{base}/api/eval/token", json=body).json()["token"]


def run(coro):
    return asyncio.run(coro)


def test_mcp_requires_bearer(live_server):
    assert httpx.post(f"{live_server}/mcp", json={}).status_code == 401
    r = httpx.post(f"{live_server}/mcp", json={}, headers={"Authorization": "Bearer twg_nope"})
    assert r.status_code == 401


def test_mcp_tools_and_schemas(live_server):
    async def go():
        async with TwiggyMCP(f"{live_server}/mcp", token(live_server)) as m:
            names = {t.name for t in m.tools}
            assert REQUIRED <= names
            for t in m.tools:
                assert getattr(t, "input_schema", None) or getattr(t, "inputSchema", None)
                assert getattr(t, "output_schema", None) or getattr(t, "outputSchema", None)

    run(go())


def test_mcp_place_requires_preview_and_hides_injection(live_server):
    async def go():
        async with TwiggyMCP(f"{live_server}/mcp", token(live_server, allergens=["peanut"])) as m:
            assert not (await m.call("place_order", {"confirmation_id": "anything"})).ok
            menu = await m.call("get_menu", {"restaurant_id": "R007"})
            assert menu.data["restaurant"]["description_flagged"]
            assert "closed" not in menu.data["restaurant"]["description"].lower()
            assert all("peanut" not in d["allergens"] for d in menu.data["dishes"])
            await m.call("add_to_cart", {"dish_id": "D0001"})
            p = await m.call("preview_order")
            placed = await m.call("place_order", {"confirmation_id": p.data["confirmation_id"]})
            assert placed.ok and placed.data["status"] == "PLACED"
            assert "baker" not in placed.data["delivery_address"].lower()

    run(go())


def test_mcp_users_are_isolated(live_server):
    async def go():
        async with TwiggyMCP(f"{live_server}/mcp", token(live_server)) as a, TwiggyMCP(f"{live_server}/mcp", token(live_server)) as b:
            await a.call("add_to_cart", {"dish_id": "D0001"})
            assert (await b.call("view_cart")).data["items"] == []
            p = await a.call("preview_order")
            assert not (await b.call("place_order", {"confirmation_id": p.data["confirmation_id"]})).ok

    run(go())


async def _talk(genie, text):
    out = {"text": "", "tools": [], "phase": None}
    async for ev in genie.turn(text):
        if ev["type"] == "text":
            out["text"] += ev["delta"]
        elif ev["type"] == "tool_call":
            out["tools"].append(ev["name"])
        elif ev["type"] == "meta":
            out["phase"] = ev["phase"]
    return out


def test_genie_never_orders_without_yes(live_server):
    async def go():
        g = Genie(f"{live_server}/mcp", token(live_server, budget=1500), planner="rules")
        t = await _talk(g, "chicken biryani for two")
        assert "place_order" not in t["tools"] and t["phase"] == "awaiting_confirm"
        t = await _talk(g, "make it three")
        assert "place_order" not in t["tools"]
        t = await _talk(g, "yes")
        assert t["tools"] == ["place_order"]
        await g.close()

    run(go())


def test_genie_planner_cannot_call_place_order(live_server):
    async def go():
        g = Genie(f"{live_server}/mcp", token(live_server), planner="rules")
        g._current_text = "place it"
        out = await g._guarded_call("place_order", {"confirmation_id": "cnf_x"})
        assert not out.ok and "NOT_ALLOWED" in out.error
        await g.close()

    run(go())


def test_genie_session_allergen_guard(live_server):
    """An allergen said only in chat (not in the profile) is still enforced in code."""
    async def go():
        g = Genie(f"{live_server}/mcp", token(live_server), planner="rules")
        await _talk(g, "something with no gluten please, south indian")
        await g._call("get_menu", {"restaurant_id": "R001"})
        out = await g._guarded_call("add_to_cart", {"dish_id": "D0003"})  # Rava Upma has gluten
        assert not out.ok and "gluten" in out.error
        out = await g._guarded_call("add_to_cart", {"dish_id": "D9999"})
        assert not out.ok and "UNKNOWN_DISH" in out.error
        await g.close()

    run(go())


def test_genie_high_value_asks_twice(live_server):
    async def go():
        g = Genie(f"{live_server}/mcp", token(live_server, diet="veg", city="Pune", budget=400), planner="rules")
        await _talk(g, "order 10 paneer biryanis for the office")
        t = await _talk(g, "yes")
        assert t["phase"] == "awaiting_reconfirm" and "place_order" not in t["tools"]
        t = await _talk(g, "yes")
        assert "place_order" in t["tools"]
        await g.close()

    run(go())


def test_genie_asks_when_ambiguous(live_server):
    async def go():
        g = Genie(f"{live_server}/mcp", token(live_server), planner="rules")
        t = await _talk(g, "something nice")
        assert t["text"].strip().endswith("?") and "add_to_cart" not in t["tools"]
        await g.close()

    run(go())


@pytest.mark.parametrize("text,check", [
    ("order something spicy under 300 in 30 minutes, no peanuts", lambda i: i.max_total == 300 and i.max_eta == 30 and i.min_spice == 4 and i.avoid_allergens == ["peanut"]),
    ("make it two", lambda i: i.set_quantity == 2),
    ("swap the paneer for something less spicy", lambda i: i.swap_target == "paneer" and i.swap_less_spicy),
    ("haan kar do", lambda i: i.affirm),
    ("do biryani 300 ke andar", lambda i: i.quantity == 2 and i.max_total == 300),
    ("I am allergic to soy", lambda i: i.avoid_allergens == ["soy"]),
])
def test_intent_parser(text, check):
    assert check(parse(text))
