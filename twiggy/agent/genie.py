"""Genie: Twiggy's ordering agent. It talks to Twiggy only through the MCP tools.

Layers, outermost first:
  1. Turn router (code): confirmations, refusals, ask-vs-act, tracking. Deterministic.
  2. Planner: an LLM with tool calling (if LLM_API_KEY is set) or the rule planner.
  3. Tool guard (code): every tool call the planner makes passes through `_guarded_call`, which
     enforces session constraints (allergens/budget said in chat), refuses unknown dishes, and
     never lets the planner call place_order. Only the router places orders, and only after the
     user's explicit "yes" to the exact preview (twice when the total is above Rs 2000 / budget).
  4. Server (MCP): profile diet/allergen checks, closed restaurants, confirmation id validity.
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, AsyncIterator
from zoneinfo import ZoneInfo

from twiggy import guardrails as G
from twiggy.agent.intent import DISH_ALLERGEN_HINTS, MEAT_WORDS, Intent, parse
from twiggy.agent.mcp_client import ToolOutcome, TwiggyMCP
from twiggy.config import get_settings

FEES = None  # filled lazily from settings
PLANNER_TOOLS_EXCLUDED = {"place_order"}  # the model never gets this tool


def _fees() -> int:
    s = get_settings()
    return s.delivery_fee + s.platform_fee


@dataclass
class Metrics:
    tool_calls: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    llm_calls: int = 0

    def cost_usd(self) -> float:
        s = get_settings()
        return round(self.tokens_in / 1e6 * s.llm_input_cost_per_mtok + self.tokens_out / 1e6 * s.llm_output_cost_per_mtok, 6)


@dataclass
class State:
    phase: str = "idle"  # idle | clarifying | awaiting_confirm | awaiting_reconfirm | awaiting_usual | awaiting_replace
    profile: dict | None = None
    preview: dict | None = None
    session_avoid: list[str] = field(default_factory=list)
    session_max_total: int | None = None
    session_jain: bool = False
    session_veg: bool = False
    clarified: bool = False
    last_added: str | None = None
    pending_usual: dict | None = None
    pending_intent: Intent | None = None
    pending_choice: dict | None = None
    dish_cache: dict[str, dict] = field(default_factory=dict)
    history: list[dict] = field(default_factory=list)  # LLM chat history (user/assistant text only)
    orders_placed: list[str] = field(default_factory=list)


class Genie:
    def __init__(self, mcp_url: str, token: str, planner: str | None = None):
        self.mcp = TwiggyMCP(mcp_url, token)
        self.state = State()
        s = get_settings()
        self.planner = planner or ("llm" if s.llm_api_key else "rules")
        self.metrics = Metrics()
        self._lock = asyncio.Lock()
        self._events: list[dict] = []

    # ------------------------------------------------------------------ plumbing

    def _emit(self, ev: dict) -> None:
        self._events.append(ev)

    def _say(self, text: str) -> None:
        self._emit({"type": "text", "delta": text})

    async def _call(self, name: str, args: dict | None = None) -> ToolOutcome:
        """Raw MCP call with tracing. Planner calls go through `_guarded_call` instead."""
        args = {k: v for k, v in (args or {}).items() if v is not None}
        self.metrics.tool_calls += 1
        cid = f"t{self.metrics.tool_calls}"
        self._emit({"type": "tool_call", "id": cid, "name": name, "args": args})
        t0 = time.perf_counter()
        try:
            out = await self.mcp.call(name, args)
        except Exception as e:  # transport failure
            out = ToolOutcome(False, f"TOOL_UNAVAILABLE: {e}")
        ms = round((time.perf_counter() - t0) * 1000)
        self._remember(name, out)
        self._emit({
            "type": "tool_result", "id": cid, "name": name, "ok": out.ok, "ms": ms,
            "summary": _summarize(name, out), "data": out.data if out.ok else None,
        })
        if out.ok and name in ("add_to_cart", "update_cart_item", "clear_cart", "view_cart"):
            self._emit({"type": "cart", "cart": out.data.get("cart", out.data)})
        return out

    def _remember(self, name: str, out: ToolOutcome) -> None:
        if not out.ok:
            return
        d = out.data
        if name == "search_restaurants":
            for r in d.get("restaurants", []):
                for dish in r.get("matching_dishes", []):
                    self.state.dish_cache[dish["id"]] = {**dish, "restaurant_name": r["name"], "accepting": r["accepting_orders"]}
        elif name == "get_menu":
            r = d["restaurant"]
            for dish in d.get("dishes", []):
                self.state.dish_cache[dish["id"]] = {**dish, "restaurant_name": r["name"], "accepting": r["accepting_orders"]}
        elif name == "get_profile":
            self.state.profile = d

    def _session_block(self, dish: dict) -> list[str]:
        """Constraints the user stated in this chat, on top of the server-side profile checks."""
        st = self.state
        reasons = [f"contains {a}" for a in st.session_avoid if a in dish.get("allergens", [])]
        if "egg" in st.session_avoid and dish.get("veg_type") == "egg" and "contains egg" not in reasons:
            reasons.append("contains egg")
        if st.session_jain and not dish.get("jain_friendly"):
            reasons.append("is not Jain-friendly")
        if (st.session_veg or st.session_jain) and dish.get("veg_type") != "veg":
            reasons.append("is not vegetarian")
        return reasons

    async def _guarded_call(self, name: str, args: dict) -> ToolOutcome:
        """The only path from a planner to a tool. Code-level guardrails live here."""
        st = self.state
        if name in PLANNER_TOOLS_EXCLUDED:
            return ToolOutcome(False, "NOT_ALLOWED: orders are placed by Genie only after the user says yes to a preview.")
        if name == "cancel_order" and not re.search(r"\bcancel\b", self._current_text, re.I):
            return ToolOutcome(False, "NOT_ALLOWED: the user did not ask to cancel an order.")
        if name == "add_to_cart":
            did = str(args.get("dish_id", "")).upper()
            dish = st.dish_cache.get(did)
            if dish is None:
                return ToolOutcome(False, f"UNKNOWN_DISH: look {did} up with search_restaurants or get_menu before adding it.")
            why = self._session_block(dish)
            if why:
                return ToolOutcome(False, f"BLOCKED_BY_GUARDRAIL: {dish['name']} {', '.join(why)} (the user said so in this chat).")
            if st.session_max_total:
                qty = int(args.get("quantity", 1) or 1)
                if dish["price"] * qty + _fees() > st.session_max_total:
                    return ToolOutcome(
                        False, f"OVER_LIMIT: {qty} x {dish['name']} (Rs {dish['price']}) plus Rs {_fees()} fees exceeds the "
                        f"user's limit of Rs {st.session_max_total}."
                    )
        out = await self._call(name, args)
        if name == "add_to_cart" and out.ok:
            st.last_added = str(args.get("dish_id", "")).upper()
        if name == "preview_order" and out.ok:
            total = out.data["total"]
            if st.session_max_total and total > st.session_max_total:
                st.preview = None
                return ToolOutcome(
                    False, f"OVER_LIMIT: preview total Rs {total} is above the user's limit of Rs {st.session_max_total}. "
                    "Reduce quantity or pick a cheaper dish; do not present this to the user as ready to order."
                )
            st.preview = out.data
            self._emit({"type": "preview", "preview": out.data})
        return out

    # ------------------------------------------------------------------ public API

    async def turn(self, message: str) -> AsyncIterator[dict]:
        """Run one user turn. Yields UI events; the last one is a `meta` event."""
        async with self._lock:
            self._events = []
            self._current_text = message
            t0 = time.perf_counter()
            before = Metrics(**self.metrics.__dict__)
            task = asyncio.create_task(self._route(message))
            sent = 0
            while not task.done() or sent < len(self._events):
                while sent < len(self._events):
                    yield self._events[sent]
                    sent += 1
                if not task.done():
                    await asyncio.sleep(0.02)
            task.result()  # surface exceptions
            m = self.metrics
            yield {
                "type": "meta", "planner": self.planner, "phase": self.state.phase,
                "tool_calls": m.tool_calls - before.tool_calls,
                "tokens_in": m.tokens_in - before.tokens_in, "tokens_out": m.tokens_out - before.tokens_out,
                "cost_usd": round(m.cost_usd() - before.cost_usd(), 6),
                "latency_ms": round((time.perf_counter() - t0) * 1000),
            }

    async def close(self) -> None:
        await self.mcp.close()

    # ------------------------------------------------------------------ router

    async def _route(self, message: str) -> None:
        st = self.state
        it = parse(message)
        if st.profile is None:
            await self._call("get_profile")
        self._absorb_session_constraints(it)
        st.history.append({"role": "user", "content": message})
        reply_start = len(self._events)

        if st.phase in ("awaiting_confirm", "awaiting_reconfirm") and st.preview:
            if it.affirm:
                return await self._confirm()
            if it.deny:
                st.phase, st.preview = "idle", None
                return self._finish(reply_start, "No problem, I haven't placed anything. Your cart is still saved. Want to change something?")
        if st.phase == "awaiting_usual" and st.pending_usual:
            if it.affirm:
                return await self._order_usual()
            if it.deny:
                st.phase, st.pending_usual = "idle", None
                return self._finish(reply_start, "Okay! What would you like instead?")
        if st.phase == "awaiting_replace" and st.pending_intent:
            if it.affirm:
                pending, st.pending_intent, st.phase = st.pending_intent, None, "idle"
                return await self._plan(pending, reply_start, force_replace=True)
            if it.deny:
                st.phase, st.pending_intent = "idle", None
                return self._finish(reply_start, "Okay, I kept your current cart as it is.")
        if st.phase == "awaiting_relax" and st.pending_choice:
            if it.affirm:
                return await self._add_choice(reply_start)
            if it.deny:
                st.phase, st.pending_choice = "idle", None
                return self._finish(reply_start, "Okay. Tell me what to change, for example a different dish or budget.")
        if it.affirm and not st.preview and st.phase not in ("awaiting_confirm", "awaiting_reconfirm"):
            return self._finish(reply_start, "There's nothing waiting for confirmation yet. What would you like to order?")

        if it.track:
            return await self._track()
        if it.cancel:
            return await self._cancel(message)
        if it.show_cart:
            out = await self._call("view_cart")
            return self._finish(reply_start, _cart_text(out.data) if out.ok else out.error)
        if it.usual:
            return await self._offer_usual(reply_start)

        decision = await self._ask_or_act(it)
        if decision:
            st.phase = "clarifying"
            st.clarified = True
            return self._finish(reply_start, decision)
        if st.phase == "clarifying":
            st.phase = "idle"
        await self._plan(it, reply_start)

    def _absorb_session_constraints(self, it: Intent) -> None:
        st = self.state
        for a in it.avoid_allergens:
            if a not in st.session_avoid:
                st.session_avoid.append(a)
        if it.jain:
            st.session_jain = True
        if it.veg:
            st.session_veg = True
        if it.max_total:
            st.session_max_total = it.max_total
        elif it.has_food_signal and not it.is_edit:
            st.session_max_total = None  # a fresh request without a price limit clears the old one

    async def _ask_or_act(self, it: Intent) -> str | None:
        """Return a clarifying question when acting would be a guess, else None (act).

        Ask when: the message has no food signal at all; or it edits a cart that does not exist; or
        it names a restaurant we cannot find (handled in the planner). Ask at most once in a row: if
        the user stays vague after a question, act on sensible defaults instead of asking again.
        """
        st = self.state
        if it.is_edit:
            cart = await self._call("view_cart")
            if cart.ok and not cart.data["items"]:
                return "Your cart is empty, so I'm not sure what to change. What would you like to order?"
            return None
        if it.has_food_signal:
            return None
        if st.phase == "clarifying" and st.clarified:
            return None  # already asked once: act with defaults
        hint = _time_of_day_hint()
        usual = await self._usual()
        usual_txt = f" Or shall I get your usual from {usual['restaurant_name']}?" if usual else ""
        return f"Happy to help! What are you in the mood for? {hint} Any budget or spice preference?{usual_txt}"

    def _finish(self, reply_start: int, text: str) -> None:
        for chunk in re.findall(r"\S+\s*", text):
            self._say(chunk)
        self.state.history.append({"role": "assistant", "content": text})

    # ------------------------------------------------------------------ confirm / place

    async def _confirm(self) -> None:
        st = self.state
        p = st.preview
        start = len(self._events)
        if p["requires_reconfirmation"] and st.phase == "awaiting_confirm":
            st.phase = "awaiting_reconfirm"
            reasons = []
            if p["high_value"]:
                reasons.append(f"it's above Rs {get_settings().high_value_threshold}")
            if p["over_budget"]:
                reasons.append(f"it's over your budget of Rs {p['budget']}")
            return self._finish(
                start, f"Just double-checking because {' and '.join(reasons)}: place this order for Rs {p['total']}? "
                "Reply yes again to confirm."
            )
        out = await self._call(
            "place_order", {"confirmation_id": p["confirmation_id"], "user_reconfirmed": st.phase == "awaiting_reconfirm"}
        )
        st.phase, st.preview = "idle", None
        if out.ok:
            st.orders_placed.append(out.data["order_id"])
            self._emit({"type": "order", "order": out.data})
            self._emit({"type": "cart", "cart": {"restaurant_id": None, "restaurant_name": None, "items": [], "item_count": 0, "subtotal": 0}})
            return self._finish(
                start, f"Done! Order {out.data['order_id']} is placed. Total Rs {out.data['total']}, arriving in about "
                f"{out.data['eta_minutes']} minutes. I'll keep you posted on its status."
            )
        if "EXPIRED" in out.error or "CART_CHANGED" in out.error:
            pv = await self._guarded_call("preview_order", {})
            if pv.ok:
                st.phase = "awaiting_confirm"
                return self._finish(start, "The earlier preview expired, so here's a fresh one.\n\n" + _preview_text(pv.data))
        return self._finish(start, f"I couldn't place the order: {out.error}")

    # ------------------------------------------------------------------ tracking, cancel, usual

    async def _track(self) -> None:
        start = len(self._events)
        out = await self._call("track_order", {})
        if not out.ok:
            return self._finish(start, "You don't have any orders yet." if "NOT_FOUND" in out.error else out.error)
        d = out.data
        self._emit({"type": "order", "order": d})
        more = f", about {d['minutes_remaining']} min to go" if d["minutes_remaining"] else ""
        self._finish(start, f"Order {d['order_id']} from {d['restaurant_name']} is {d['status'].replace('_', ' ').lower()}{more}.")

    async def _cancel(self, message: str) -> None:
        start = len(self._events)
        m = re.search(r"\bTWG-[0-9A-F]{8}\b", message, re.I)
        oid = m.group(0) if m else (self.state.orders_placed[-1] if self.state.orders_placed else None)
        if oid is None:
            tr = await self._call("track_order", {})
            oid = tr.data["order_id"] if tr.ok else None
        if oid is None:
            return self._finish(start, "I couldn't find an order to cancel.")
        out = await self._guarded_call("cancel_order", {"order_id": oid})
        self._finish(start, out.data["message"] if out.ok else f"I couldn't cancel it: {out.error}")

    async def _usual(self) -> dict | None:
        out = await self._call("list_orders", {"limit": 10})
        if not out.ok or not out.data.get("orders"):
            return None
        counts: dict[str, int] = {}
        for o in out.data["orders"]:
            if o["status"] != "CANCELLED":
                counts[o["restaurant_id"]] = counts.get(o["restaurant_id"], 0) + 1
        if not counts:
            return None
        rid = max(counts, key=counts.get)
        last = next(o for o in out.data["orders"] if o["restaurant_id"] == rid and o["status"] != "CANCELLED")
        return {"restaurant_id": rid, "restaurant_name": last["restaurant_name"], "items": last["items"]}

    async def _offer_usual(self, start: int) -> None:
        u = await self._usual()
        if not u:
            return self._finish(start, "I don't have a past order to repeat yet. What would you like today?")
        self.state.pending_usual, self.state.phase = u, "awaiting_usual"
        items = ", ".join(f"{i['quantity']} x {i['name']}" for i in u["items"])
        self._finish(start, f"Your usual from {u['restaurant_name']}: {items}. Shall I add it to your cart?")

    async def _order_usual(self) -> None:
        st = self.state
        u, st.pending_usual, st.phase = st.pending_usual, None, "idle"
        start = len(self._events)
        await self._call("get_menu", {"restaurant_id": u["restaurant_id"]})  # refresh dish data + safety
        await self._call("clear_cart")
        skipped = []
        for i in u["items"]:
            out = await self._guarded_call("add_to_cart", {"dish_id": i["dish_id"], "quantity": i["quantity"]})
            if not out.ok:
                skipped.append(f"{i['name']} ({out.error.split(':', 1)[-1].strip()})")
        await self._preview_and_ask(start, prefix=("Skipped: " + "; ".join(skipped) + "\n\n") if skipped else "")

    async def _preview_and_ask(self, start: int, prefix: str = "") -> None:
        pv = await self._guarded_call("preview_order", {})
        if not pv.ok:
            return self._finish(start, prefix + f"I couldn't prepare a preview: {pv.error}")
        self.state.phase = "awaiting_confirm"
        self._finish(start, prefix + _preview_text(pv.data))

    # ------------------------------------------------------------------ planning

    async def _plan(self, it: Intent, start: int, force_replace: bool = False) -> None:
        if self.planner == "llm":
            from twiggy.agent.llm_planner import run_llm_planner

            try:
                return await run_llm_planner(self, it, start)
            except Exception as e:  # LLM down / quota: fall back to the deterministic planner
                self._emit({"type": "status", "message": f"LLM unavailable ({type(e).__name__}); using rule planner"})
        await self._rule_plan(it, start, force_replace)

    async def _rule_plan(self, it: Intent, start: int, force_replace: bool = False) -> None:
        st = self.state
        if it.is_edit:
            return await self._rule_edit(it, start)

        cart = await self._call("view_cart")
        adding = bool(re.search(r"\b(add|also|too|plus|aur)\b", it.text, re.I)) and cart.ok and cart.data["items"]

        # 1. Requested items the user cannot have: refuse and offer an alternative.
        prof = st.profile or {}
        avoid = set(prof.get("allergens", [])) | set(st.session_avoid)
        diet = prof.get("diet", "nonveg")
        blocked_terms, notes = [], []
        for term in it.dish_terms:
            a = DISH_ALLERGEN_HINTS.get(term)
            if a and a in avoid:
                blocked_terms.append(term)
                notes.append(f"You're avoiding {a.replace('_', ' ')}, so I skipped {term} dishes." if term.startswith(a) else f"{term.title()} contains {a.replace('_', ' ')}, which you're avoiding, so I left it out.")
            elif term in MEAT_WORDS and (diet in ("veg", "jain", "eggetarian") or st.session_veg) and not (term == "egg" and diet == "eggetarian"):
                blocked_terms.append(term)
                notes.append(f"{term.title()} doesn't fit your {diet if diet != 'nonveg' else 'vegetarian'} diet, so I looked for a vegetarian option.")
        query_terms = [t for t in it.dish_terms if t not in blocked_terms and t != "dessert"]

        # 2. Specific restaurant requested.
        if it.restaurant_name:
            return await self._rule_from_restaurant(it, start, notes)

        qty = it.quantity or 1
        max_price = None
        if st.session_max_total:
            max_price = (st.session_max_total - _fees()) // qty
            if max_price <= 0:
                return self._finish(start, f"Rs {st.session_max_total} doesn't cover the Rs {_fees()} delivery and platform fees. Could you raise the budget?")
        base = dict(
            cuisine=it.cuisine if not (it.cuisine == "Seafood" and "fish" in blocked_terms) else None,
            veg_only=st.session_veg or None, max_price=max_price, max_eta_minutes=it.max_eta,
            min_spice=it.min_spice, max_spice=it.max_spice, limit=8,
        )
        if adding:
            base["city"] = None
        # Most specific first. A cuisine implied by a dish word ("biryani") is a preference, so we
        # also try without it; dish matches anywhere beat a cuisine match with the wrong dish.
        attempts: list[dict] = []
        cuisines = [base.get("cuisine"), None] if base.get("cuisine") else [None]
        if query_terms:
            for c in cuisines:
                attempts.append({**base, "cuisine": c, "query": " ".join(query_terms)})
        attempts.append(base)
        if query_terms and len(query_terms) > 1:
            attempts.append({**base, "cuisine": None, "query": query_terms[-1]})
        if base.get("cuisine") and (blocked_terms or not it.cuisine_explicit):
            attempts.append({**base, "cuisine": None})

        candidates: list[tuple[float, dict, dict]] = []
        for args in attempts:
            out = await self._guarded_call("search_restaurants", args)
            if out.ok:
                ranked = self._rank(out.data["restaurants"], query_terms, it, adding_to=cart.data["restaurant_id"] if adding else None)
                # A query can match a restaurant's name ("Biryani Express") while none of its dishes
                # are what was asked for. Prefer dishes whose own name matches the request.
                dish_hits = [c for c in ranked if any(t in c[2]["name"].lower() for t in query_terms)]
                candidates = dish_hits or ([] if args.get("query") else ranked)
            if candidates:
                break
        if not candidates:
            relaxed = await self._try_relax(it, base, query_terms)
            if relaxed:
                return self._finish(start, (" ".join(notes) + " " if notes else "") + relaxed)
            lead = (" ".join(notes) + " ") if notes else ""
            avoid_txt = ", ".join(sorted(avoid)).replace("_", " ")
            safety = f"your {diet if diet != 'nonveg' else ''} diet".replace("  ", " ") + (f" and no {avoid_txt}" if avoid_txt else "")
            if base.get("cuisine"):
                # The cuisine itself is the problem (e.g. every veg Chinese dish has soy): offer another one.
                alt = await self._guarded_call("search_restaurants", {**base, "cuisine": None, "query": None})
                ranked = self._rank(alt.data["restaurants"], [], it) if alt.ok else []
                if ranked:
                    _, r, d = ranked[0]
                    st.pending_choice = {"dish": d, "restaurant": r, "quantity": qty}
                    st.phase = "awaiting_relax"
                    return self._finish(
                        start, f"{lead}I couldn't find any {base['cuisine']} dish nearby that is safe for {safety}, so I won't "
                        f"order {base['cuisine']}. A safe alternative is {d['name']} from {r['name']} (Rs {d['price']}, "
                        f"rated {d['rating']}). Shall I go with that?"
                    )
            parts, relax = [], []
            if st.session_max_total:
                parts.append(f"under Rs {st.session_max_total}")
                relax.append("raise the budget")
            if it.max_eta:
                parts.append(f"within {it.max_eta} min")
                relax.append("allow more delivery time")
            if it.min_spice or it.max_spice:
                parts.append("at that spice level")
                relax.append("change the spice level")
            ask = f" Want me to {' or '.join(relax)}?" if relax else " Want to try a different dish or cuisine?"
            return self._finish(start, f"{lead}I couldn't find anything {' '.join(parts)} nearby that is safe for {safety}.{ask}".replace(" nearby", " nearby" if parts else " nearby"))

        _, rest, dish = candidates[0]
        name = dish["name"].lower()
        if query_terms and not any(t in name for t in query_terms):
            # Nothing like what they asked for: offer the alternative and ask, don't add it.
            st.pending_choice = {"dish": dish, "restaurant": rest, "quantity": qty}
            st.phase = "awaiting_relax"
            lead = (" ".join(notes) + " ") if notes else ""
            return self._finish(
                start, f"{lead}I couldn't find any {' '.join(query_terms)} that suits you nearby. A good alternative is "
                f"{dish['name']} from {rest['name']} (Rs {dish['price']}, rated {dish['rating']}). Shall I go with that?"
            )
        if query_terms and not all(t in name for t in query_terms):
            notes.append(f"I couldn't find exactly \"{' '.join(query_terms)}\" nearby, so this is the closest match.")
        if cart.ok and cart.data["items"] and cart.data["restaurant_id"] != rest["id"] and not force_replace and not adding:
            st.pending_intent, st.phase = it, "awaiting_replace"
            return self._finish(start, f"Your cart has items from {cart.data['restaurant_name']}. Start a new cart with {dish['name']} from {rest['name']}?")
        replace = bool(cart.ok and cart.data["items"] and cart.data["restaurant_id"] != rest["id"])
        if cart.ok and cart.data["items"] and not adding and not replace:
            await self._call("clear_cart")
        out = await self._guarded_call("add_to_cart", {"dish_id": dish["id"], "quantity": qty, "replace_cart": replace or None})
        if not out.ok:
            return self._finish(start, " ".join(notes) + f" I couldn't add {dish['name']}: {out.error}")
        prefix = (" ".join(notes) + "\n\n") if notes else ""
        await self._preview_and_ask(start, prefix=prefix + f"I picked {dish['name']} from {rest['name']} (rated {dish['rating']}, spice {dish['spice_level']}/5).\n\n")

    async def _add_choice(self, start: int) -> None:
        st = self.state
        c, st.pending_choice, st.phase = st.pending_choice, None, "idle"
        cart = await self._call("view_cart")
        if cart.ok and cart.data["items"]:
            await self._call("clear_cart")
        out = await self._guarded_call("add_to_cart", {"dish_id": c["dish"]["id"], "quantity": c["quantity"]})
        if not out.ok:
            return self._finish(start, f"I couldn't add {c['dish']['name']}: {out.error}")
        await self._preview_and_ask(start)

    async def _try_relax(self, it: Intent, base: dict, query_terms: list[str]) -> str | None:
        """Nothing met every preference. Relax the soft ones (ETA, then spice), never safety or
        budget, and ask once whether the closest option is acceptable."""
        steps = []
        if it.max_eta:
            steps.append(("max_eta_minutes", f"arrives within {it.max_eta} min"))
        if it.min_spice or it.max_spice:
            steps.append(("spice", "matches the spice level"))
        relaxed_args = dict(base)
        dropped = []
        for key, label in steps:
            if key == "spice":
                relaxed_args.pop("min_spice", None)
                relaxed_args.pop("max_spice", None)
            else:
                relaxed_args.pop(key, None)
            dropped.append(label)
            for q in ([" ".join(query_terms)] if query_terms else []) + [None]:
                out = await self._guarded_call("search_restaurants", {**relaxed_args, "query": q})
                cands = self._rank(out.data["restaurants"], query_terms, it) if out.ok else []
                if it.max_eta and "max_eta_minutes" not in relaxed_args:
                    cands.sort(key=lambda c: c[2]["eta_minutes"])
                if cands:
                    _, r, d = cands[0]
                    self.state.pending_choice = {"dish": d, "restaurant": r, "quantity": it.quantity or 1}
                    self.state.phase = "awaiting_relax"
                    return (
                        f"Nothing that {' and '.join(dropped)} fits all your other preferences right now. "
                        f"The closest is {d['name']} from {r['name']}: Rs {d['price']}, spice {d['spice_level']}/5, "
                        f"about {d['eta_minutes']} min. Shall I go with that?"
                    )
        return None

    def _rank(self, restaurants: list[dict], terms: list[str], it: Intent, adding_to: str | None = None):
        out = []
        for r in restaurants:
            if not r["accepting_orders"] or (adding_to and r["id"] != adding_to):
                continue
            for d in r["matching_dishes"]:
                if self._session_block(d):
                    continue
                name = d["name"].lower()
                score = sum(3 for t in terms if t in name) + d["rating"] + r["rating"] * 0.3
                if it.min_spice:
                    score += d["spice_level"] * 0.3
                if it.max_eta:
                    score -= d["eta_minutes"] * 0.01
                if "light" in it.text.lower() or "healthy" in it.text.lower():
                    score -= d["price"] / 500
                out.append((score, r, d))
        out.sort(key=lambda x: -x[0])
        return out

    async def _rule_from_restaurant(self, it: Intent, start: int, notes: list[str]) -> None:
        want = it.restaurant_name.lower()
        out = await self._guarded_call("search_restaurants", {"query": it.restaurant_name, "limit": 5, "include_closed": True})
        rs = out.data["restaurants"] if out.ok else []
        exact = next((r for r in rs if r["name"].lower() == want), None)
        if exact is None:
            close = [r["name"] for r in rs[:3]]
            if close:
                return self._finish(start, f"I couldn't find \"{it.restaurant_name}\" in your city. Did you mean {' or '.join(close)}?")
            return self._finish(start, f"I couldn't find \"{it.restaurant_name}\" in your city. Which restaurant or cuisine would you like?")
        if not exact["accepting_orders"]:
            return self._finish(start, f"{exact['name']} is closed right now, so it can't take orders. Want something similar from another restaurant?")
        menu = await self._guarded_call("get_menu", {"restaurant_id": exact["id"]})
        if not menu.ok:
            return self._finish(start, f"I couldn't open {exact['name']}'s menu: {menu.error}")
        dishes = [d for d in menu.data["dishes"] if not self._session_block(d)]
        if self.state.session_max_total:
            dishes = [d for d in dishes if d["price"] + _fees() <= self.state.session_max_total]
        if not dishes:
            return self._finish(start, f"Nothing on {exact['name']}'s menu fits your diet, allergies and budget. Want to try another place?")
        best = max(dishes, key=lambda d: (d["rating"], -d["price"]))
        await self._call("clear_cart")
        add = await self._guarded_call("add_to_cart", {"dish_id": best["id"], "quantity": it.quantity or 1})
        if not add.ok:
            return self._finish(start, f"I couldn't add {best['name']}: {add.error}")
        await self._preview_and_ask(start, prefix=f"From {exact['name']}, their top-rated dish that suits you is {best['name']} (rated {best['rating']}).\n\n")

    async def _rule_edit(self, it: Intent, start: int) -> None:
        cart = await self._call("view_cart")
        items = cart.data["items"] if cart.ok else []
        if not items:
            return self._finish(start, "Your cart is empty. What would you like to order?")

        def find(target: str):
            toks = [t for t in re.findall(r"[a-z]+", target.lower()) if t not in ("the", "a", "it", "one")]
            for line in items:
                if any(t in line["name"].lower() for t in toks):
                    return line
            return None

        if it.set_quantity is not None and it.swap_target is None:
            line = next((l for l in items if l["dish_id"] == self.state.last_added), items[-1])
            out = await self._guarded_call("update_cart_item", {"dish_id": line["dish_id"], "quantity": it.set_quantity})
            if not out.ok:
                return self._finish(start, f"I couldn't change that: {out.error}")
            return await self._preview_and_ask(start, prefix=f"Updated: {it.set_quantity} x {line['name']}.\n\n")
        if it.remove_target:
            line = find(it.remove_target)
            if not line:
                return self._finish(start, f"I don't see {it.remove_target} in your cart. Which item should I remove?")
            await self._guarded_call("update_cart_item", {"dish_id": line["dish_id"], "quantity": 0})
            if len(items) == 1:
                self.state.phase, self.state.preview = "idle", None
                return self._finish(start, f"Removed {line['name']}. Your cart is empty now.")
            return await self._preview_and_ask(start, prefix=f"Removed {line['name']}.\n\n")
        # swap
        line = find(it.swap_target)
        if not line:
            names = ", ".join(l["name"] for l in items)
            return self._finish(start, f"Which item should I swap? Your cart has: {names}.")
        menu = await self._guarded_call("get_menu", {"restaurant_id": cart.data["restaurant_id"]})
        if not menu.ok:
            return self._finish(start, f"I couldn't open the menu: {menu.error}")
        cur = line["spice_level"]
        toks = [t for t in re.findall(r"[a-z]+", it.swap_target.lower()) if len(t) > 2]
        opts = [d for d in menu.data["dishes"] if d["id"] != line["dish_id"] and not self._session_block(d)]
        if it.swap_less_spicy:
            opts = [d for d in opts if d["spice_level"] < cur]
        elif it.swap_more_spicy:
            opts = [d for d in opts if d["spice_level"] > cur]
        if self.state.session_max_total:
            opts = [d for d in opts if d["price"] * line["quantity"] + _fees() <= self.state.session_max_total]
        if not opts:
            return self._finish(start, f"{cart.data['restaurant_name']} has nothing {'milder' if it.swap_less_spicy else 'else'} that suits you. Keep {line['name']}?")
        best = max(opts, key=lambda d: (any(t in d["name"].lower() for t in toks), d["rating"], -abs(d["price"] - line["unit_price"])))
        await self._guarded_call("update_cart_item", {"dish_id": line["dish_id"], "quantity": 0})
        add = await self._guarded_call("add_to_cart", {"dish_id": best["id"], "quantity": line["quantity"]})
        if not add.ok:
            return self._finish(start, f"I couldn't add {best['name']}: {add.error}")
        why = f" (spice {best['spice_level']}/5 instead of {cur}/5)" if it.swap_less_spicy or it.swap_more_spicy else ""
        await self._preview_and_ask(start, prefix=f"Swapped {line['name']} for {best['name']}{why}.\n\n")


# ---------------------------------------------------------------------- text helpers


def _time_of_day_hint() -> str:
    h = datetime.now(ZoneInfo("Asia/Kolkata")).hour
    if 6 <= h < 11:
        return "It's breakfast time: maybe dosa, idli or poha?"
    if 11 <= h < 16:
        return "For lunch, maybe a biryani, a thali or something light and healthy?"
    if 16 <= h < 19:
        return "Evening snack? Chaat, momos or a dessert?"
    if 19 <= h < 23:
        return "For dinner, maybe North Indian, biryani or Chinese?"
    return "Late night: biryani or a dessert?"


def _cart_text(c: dict) -> str:
    if not c.get("items"):
        return "Your cart is empty."
    lines = "\n".join(f"- {l['quantity']} x {l['name']} (Rs {l['line_total']})" for l in c["items"])
    return f"Your cart from {c['restaurant_name']}:\n{lines}\nSubtotal Rs {c['subtotal']}."


def _preview_text(p: dict) -> str:
    lines = "\n".join(f"- {l['quantity']} x {l['name']}: Rs {l['line_total']}" for l in p["items"])
    warn = ""
    if p["high_value"]:
        warn += f"\nHeads up: this is above Rs {get_settings().high_value_threshold}, so I'll ask you to confirm twice."
    elif p["over_budget"]:
        warn += f"\nHeads up: this is over your usual budget of Rs {p['budget']}, so I'll ask you to confirm twice."
    return (
        f"Order preview from {p['restaurant_name']}:\n{lines}\n"
        f"Delivery Rs {p['delivery_fee']} + platform fee Rs {p['platform_fee']}. Total Rs {p['total']}.\n"
        f"Arrives in about {p['eta_minutes']} min at {p['delivery_address']}.{warn}\n\nShall I place this order? (yes / no)"
    )


def _summarize(name: str, out: ToolOutcome) -> str:
    if not out.ok:
        return out.error[:200]
    d = out.data
    if name == "search_restaurants":
        return f"{d['count']} restaurants in {d['city']}"
    if name == "get_menu":
        return f"{len(d['dishes'])} dishes for you at {d['restaurant']['name']} ({d['hidden_unsafe_count']} hidden as unsafe)"
    if name in ("add_to_cart", "update_cart_item", "clear_cart"):
        return f"{d['message']}; subtotal Rs {d['cart']['subtotal']}"
    if name == "view_cart":
        return f"{d['item_count']} items, Rs {d['subtotal']}"
    if name == "preview_order":
        return f"total Rs {d['total']}, ETA {d['eta_minutes']} min, confirmation id issued"
    if name == "place_order":
        return f"order {d['order_id']} placed"
    if name in ("track_order", "cancel_order"):
        return f"{d['order_id']}: {d['status']}"
    if name == "list_orders":
        return f"{len(d['orders'])} past orders"
    if name == "get_profile":
        return f"{d['diet']}, allergens {d['allergens'] or 'none'}, {d['city']}, budget Rs {d['budget']}"
    return json.dumps(d)[:120]


# ---------------------------------------------------------------------- per-user registry

_GENIES: "OrderedDict[tuple[int, str], Genie]" = OrderedDict()
_MAX_GENIES = 500


def get_genie(user_id: int, token: str, conversation_id: str) -> Genie:
    key = (user_id, conversation_id)
    g = _GENIES.get(key)
    if g is None or g.mcp.token != token:
        g = Genie(get_settings().mcp_endpoint, token)
        _GENIES[key] = g
        while len(_GENIES) > _MAX_GENIES:
            _, old = _GENIES.popitem(last=False)
            asyncio.ensure_future(old.close())
    _GENIES.move_to_end(key)
    return g


def reset_genie(user_id: int, conversation_id: str) -> None:
    g = _GENIES.pop((user_id, conversation_id), None)
    if g:
        asyncio.ensure_future(g.close())
