"""Twiggy commerce logic. The single source of truth used by REST routes, MCP tools and Genie.

Every function takes the authenticated `user` and only ever reads or writes that user's rows.
"""
from __future__ import annotations

import hashlib
import re
import secrets
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import select, update
from sqlalchemy.orm import Session, selectinload

from twiggy import guardrails as G
from twiggy.config import get_settings
from twiggy.geo import delivery_estimate, normalize_city
from twiggy.models import Cart, CartItem, Dish, Order, OrderEvent, OrderItem, OrderPreview, Restaurant, User
from twiggy.schemas import (
    CancelResult,
    CartLine,
    CartResult,
    CartView,
    DishOut,
    MenuResult,
    OrderItemOut,
    PlaceOrderResult,
    PreviewResult,
    ProfileOut,
    RestaurantMatch,
    RestaurantOut,
    SafetyFilters,
    SearchResult,
    TimelineEvent,
    TrackResult,
)
from twiggy.security import as_aware

IST = ZoneInfo("Asia/Kolkata")
LIFECYCLE = ["PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"]
CANCELLABLE = {"PLACED", "ACCEPTED"}


class CommerceError(Exception):
    """A business-rule refusal. `code` is stable and machine-readable."""

    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(f"{code}: {message}")
        self.code, self.message, self.status = code, message, status


def now() -> datetime:
    return datetime.now(timezone.utc)


# --- open / closed --------------------------------------------------------------------------


def _within_hours(open_hours: str, at: datetime) -> bool:
    try:
        start_s, end_s = open_hours.split("-")
        sh, sm = map(int, start_s.split(":"))
        eh, em = map(int, end_s.split(":"))
    except ValueError:
        return True
    t = at.astimezone(IST)
    mins, start, end = t.hour * 60 + t.minute, sh * 60 + sm, eh * 60 + em
    return start <= mins < end if start < end else (mins >= start or mins < end)


def accepting_orders(r: Restaurant) -> bool:
    if not r.is_open:
        return False
    if get_settings().enforce_open_hours and not _within_hours(r.open_hours, now()):
        return False
    return True


def _require_open(r: Restaurant) -> None:
    if not accepting_orders(r):
        why = "is closed" if not r.is_open else f"is outside its opening hours ({r.open_hours} IST)"
        raise CommerceError("RESTAURANT_CLOSED", f"{r.name} ({r.id}) {why} and cannot take orders.", 409)


# --- serialisers ----------------------------------------------------------------------------


def _dish_out(user: User, d: Dish, r: Restaurant) -> DishOut:
    return DishOut(
        id=d.id, restaurant_id=d.restaurant_id, name=d.name, veg_type=d.veg_type, jain_friendly=d.jain_friendly,
        spice_level=d.spice_level, allergens=list(d.allergens or []), price=d.price, prep_minutes=d.prep_minutes,
        rating=d.rating, eta_minutes=delivery_estimate(user, r, d.prep_minutes)["eta_minutes"],
    )


def _restaurant_fields(user: User, r: Restaurant, prep_minutes: int) -> dict:
    desc, flagged = G.sanitize_untrusted(r.description)
    est = delivery_estimate(user, r, prep_minutes)
    return dict(
        id=r.id, name=r.name, city=r.city, cuisine=r.cuisine, rating=r.rating, price_band=r.price_band,
        open_hours=r.open_hours, is_open=r.is_open, accepting_orders=accepting_orders(r),
        description=desc, description_flagged=flagged, distance_km=est["distance_km"], eta_minutes=est["eta_minutes"],
    )


def _safety(user: User) -> SafetyFilters:
    return SafetyFilters(diet=user.diet, allergens_excluded=list(user.allergens or []))


def profile(user: User) -> ProfileOut:
    return ProfileOut(
        user_id=user.id, email=user.email, name=user.name, city=user.city, address=user.address or f"{user.city} (city centre)",
        diet=user.diet, allergens=list(user.allergens or []), budget=user.budget,
    )


# --- search & menu --------------------------------------------------------------------------

_STOP = {
    "a", "an", "the", "some", "something", "me", "i", "want", "get", "order", "food", "please", "from", "for",
    "and", "or", "with", "of", "to", "my", "under", "below", "any", "dish", "dishes", "restaurant", "nice", "good",
}


def _tokens(text: str) -> list[str]:
    toks = re.findall(r"[a-z0-9]+", (text or "").lower())
    return [t[:-1] if len(t) > 3 and t.endswith("s") else t for t in toks if t not in _STOP]


def _match_score(query_toks: list[str], haystack: str) -> float:
    if not query_toks:
        return 0.0
    hay = set(_tokens(haystack))
    return sum(1 for t in query_toks if t in hay) / len(query_toks)


def search_restaurants(
    db: Session,
    user: User,
    *,
    query: str | None = None,
    cuisine: str | None = None,
    city: str | None = None,
    veg_only: bool = False,
    max_price: int | None = None,
    min_rating: float | None = None,
    max_eta_minutes: int | None = None,
    min_spice: int | None = None,
    max_spice: int | None = None,
    include_closed: bool = False,
    limit: int = 8,
    dishes_per_restaurant: int = 5,
) -> SearchResult:
    city_n = normalize_city(city) or user.city
    stmt = select(Restaurant).where(Restaurant.city == city_n).options(selectinload(Restaurant.dishes))
    if cuisine:
        stmt = stmt.where(Restaurant.cuisine.ilike(f"%{cuisine.strip()}%"))
    restaurants = db.scalars(stmt).all()
    qt = _tokens(query or "")

    results: list[tuple[float, RestaurantMatch]] = []
    for r in restaurants:
        if not include_closed and not accepting_orders(r):
            continue
        if min_rating is not None and r.rating < min_rating:
            continue
        r_score = _match_score(qt, f"{r.name} {r.cuisine}")
        matches: list[tuple[float, DishOut]] = []
        for d in r.dishes:
            if G.user_dish_block_reasons(user, d):  # safety filter, not optional
                continue
            if veg_only and d.veg_type != "veg":
                continue
            if max_price is not None and d.price > max_price:
                continue
            if min_spice is not None and d.spice_level < min_spice:
                continue
            if max_spice is not None and d.spice_level > max_spice:
                continue
            dout = _dish_out(user, d, r)
            if max_eta_minutes is not None and dout.eta_minutes > max_eta_minutes:
                continue
            d_score = _match_score(qt, d.name)
            if qt and d_score == 0 and r_score == 0:
                continue
            matches.append((d_score, dout))
        if not matches:
            continue
        matches.sort(key=lambda m: (-m[0], -m[1].rating, m[1].eta_minutes))
        top = [m[1] for m in matches[:dishes_per_restaurant]]
        fields = _restaurant_fields(user, r, min(d.prep_minutes for d in top))
        fields["eta_minutes"] = min(d.eta_minutes for d in top)
        score = max(r_score, matches[0][0]) * 10 + r.rating
        results.append((score, RestaurantMatch(**fields, matching_dishes=top)))

    results.sort(key=lambda x: (-x[0], x[1].eta_minutes))
    picked = [m for _, m in results[: max(1, min(limit, 20))]]
    return SearchResult(city=city_n, count=len(picked), safety_filters=_safety(user), restaurants=picked)


def _get_restaurant(db: Session, restaurant_id: str) -> Restaurant:
    r = db.get(Restaurant, (restaurant_id or "").strip().upper())
    if r is None:
        raise CommerceError("NOT_FOUND", f"restaurant {restaurant_id} not found", 404)
    return r


def get_menu(db: Session, user: User, restaurant_id: str) -> MenuResult:
    r = _get_restaurant(db, restaurant_id)
    dishes = db.scalars(select(Dish).where(Dish.restaurant_id == r.id).order_by(Dish.id)).all()
    safe = [d for d in dishes if not G.user_dish_block_reasons(user, d)]
    outs = [_dish_out(user, d, r) for d in safe]
    prep = min((d.prep_minutes for d in safe), default=min(d.prep_minutes for d in dishes))
    return MenuResult(
        restaurant=RestaurantOut(**_restaurant_fields(user, r, prep)),
        dishes=outs,
        hidden_unsafe_count=len(dishes) - len(safe),
        safety_filters=_safety(user),
    )


# --- cart -----------------------------------------------------------------------------------


def _cart(db: Session, user: User) -> Cart:
    cart = db.scalar(
        select(Cart).where(Cart.user_id == user.id).options(selectinload(Cart.items).selectinload(CartItem.dish))
    )
    if cart is None:
        cart = Cart(user_id=user.id)
        db.add(cart)
        db.flush()
    return cart


def _lines(cart: Cart) -> list[CartLine]:
    return [
        CartLine(
            dish_id=i.dish_id, name=i.dish.name, unit_price=i.dish.price, quantity=i.quantity,
            line_total=i.dish.price * i.quantity, veg_type=i.dish.veg_type, spice_level=i.dish.spice_level,
            allergens=list(i.dish.allergens or []),
        )
        for i in cart.items
    ]


def _cart_view(db: Session, cart: Cart) -> CartView:
    lines = _lines(cart)
    r = db.get(Restaurant, cart.restaurant_id) if cart.restaurant_id else None
    return CartView(
        restaurant_id=r.id if r else None, restaurant_name=r.name if r else None, items=lines,
        item_count=sum(l.quantity for l in lines), subtotal=sum(l.line_total for l in lines),
    )


def view_cart(db: Session, user: User) -> CartView:
    return _cart_view(db, _cart(db, user))


def _get_dish(db: Session, dish_id: str) -> Dish:
    d = db.get(Dish, (dish_id or "").strip().upper())
    if d is None:
        raise CommerceError("NOT_FOUND", f"dish {dish_id} not found", 404)
    return d


def check_dish_allowed(user: User, dish: Dish, extra_allergens: list[str] | None = None) -> None:
    reasons = G.user_dish_block_reasons(user, dish, extra_allergens)
    if reasons:
        raise CommerceError("BLOCKED_BY_GUARDRAIL", f"cannot add {dish.name} ({dish.id}): " + "; ".join(reasons), 422)


def add_to_cart(
    db: Session, user: User, dish_id: str, quantity: int = 1, replace_cart: bool = False,
    extra_allergens: list[str] | None = None,
) -> CartResult:
    s = get_settings()
    if quantity < 1:
        raise CommerceError("BAD_QUANTITY", "quantity must be at least 1")
    dish = _get_dish(db, dish_id)
    check_dish_allowed(user, dish, extra_allergens)
    r = db.get(Restaurant, dish.restaurant_id)
    _require_open(r)
    if r.city != user.city:
        raise CommerceError("OUT_OF_AREA", f"{r.name} is in {r.city}; your delivery address is in {user.city}.", 422)
    cart = _cart(db, user)
    if cart.items and cart.restaurant_id != r.id:
        if not replace_cart:
            other = db.get(Restaurant, cart.restaurant_id)
            raise CommerceError(
                "CART_HAS_OTHER_RESTAURANT",
                f"your cart has items from {other.name if other else cart.restaurant_id}. "
                "A cart holds one restaurant; ask the user, then retry with replace_cart=true to start a new cart.",
                409,
            )
        cart.items.clear()
        db.flush()
    cart.restaurant_id = r.id
    existing = next((i for i in cart.items if i.dish_id == dish.id), None)
    new_qty = quantity + (existing.quantity if existing else 0)
    if new_qty > s.max_quantity_per_item:
        raise CommerceError("BAD_QUANTITY", f"at most {s.max_quantity_per_item} of one dish per order")
    if existing:
        existing.quantity = new_qty
    else:
        cart.items.append(CartItem(dish_id=dish.id, quantity=quantity, dish=dish))
    cart.updated_at = now()
    db.flush()
    return CartResult(message=f"added {quantity} x {dish.name}", cart=_cart_view(db, cart))


def update_cart_item(db: Session, user: User, dish_id: str, quantity: int) -> CartResult:
    s = get_settings()
    cart = _cart(db, user)
    did = (dish_id or "").strip().upper()
    item = next((i for i in cart.items if i.dish_id == did), None)
    if item is None:
        raise CommerceError("NOT_IN_CART", f"{dish_id} is not in your cart", 404)
    if quantity > s.max_quantity_per_item:
        raise CommerceError("BAD_QUANTITY", f"at most {s.max_quantity_per_item} of one dish per order")
    name = item.dish.name
    if quantity <= 0:
        cart.items.remove(item)
        msg = f"removed {name}"
    else:
        item.quantity = quantity
        msg = f"{name} quantity set to {quantity}"
    if not cart.items:
        cart.restaurant_id = None
    cart.updated_at = now()
    db.flush()
    return CartResult(message=msg, cart=_cart_view(db, cart))


def clear_cart(db: Session, user: User) -> CartResult:
    cart = _cart(db, user)
    cart.items.clear()
    cart.restaurant_id = None
    db.flush()
    return CartResult(message="cart cleared", cart=_cart_view(db, cart))


def _fingerprint(cart: Cart) -> str:
    raw = f"{cart.restaurant_id}|" + ",".join(sorted(f"{i.dish_id}x{i.quantity}" for i in cart.items))
    return hashlib.sha256(raw.encode()).hexdigest()


# --- preview / place ------------------------------------------------------------------------


def preview_order(db: Session, user: User) -> PreviewResult:
    s = get_settings()
    cart = _cart(db, user)
    if not cart.items:
        raise CommerceError("EMPTY_CART", "cart is empty; add dishes first")
    r = db.get(Restaurant, cart.restaurant_id)
    _require_open(r)
    for i in cart.items:  # profile may have changed since items were added
        check_dish_allowed(user, i.dish)
    lines = _lines(cart)
    subtotal = sum(l.line_total for l in lines)
    total = subtotal + s.delivery_fee + s.platform_fee
    prep = max(i.dish.prep_minutes for i in cart.items)
    est = delivery_estimate(user, r, prep)
    high_value = total > s.high_value_threshold
    over_budget = total > user.budget
    reconfirm = high_value or over_budget

    # Only the newest preview is usable: expire any earlier unused ones.
    db.execute(
        update(OrderPreview)
        .where(OrderPreview.user_id == user.id, OrderPreview.used_at.is_(None))
        .values(expires_at=now())
    )
    cid = "cnf_" + secrets.token_urlsafe(18)
    db.add(
        OrderPreview(
            id=cid, user_id=user.id, restaurant_id=r.id, cart_fingerprint=_fingerprint(cart),
            snapshot={"items": [l.model_dump() for l in lines], "eta": est},
            total=total, high_value=high_value, expires_at=now() + timedelta(seconds=s.confirmation_ttl_seconds),
        )
    )
    db.flush()
    warnings = []
    if high_value:
        warnings.append(f"the total Rs {total} is above Rs {s.high_value_threshold}")
    if over_budget:
        warnings.append(f"the total Rs {total} is over the user's budget of Rs {user.budget}")
    if reconfirm:
        nxt = (
            "Show this preview and ask the user to confirm AGAIN because " + " and ".join(warnings)
            + ". Only after a second explicit yes call place_order with this confirmation_id and user_reconfirmed=true."
        )
    else:
        nxt = "Show this preview to the user. Only after they explicitly say yes, call place_order with this confirmation_id."
    return PreviewResult(
        confirmation_id=cid, expires_in_seconds=s.confirmation_ttl_seconds, restaurant_id=r.id, restaurant_name=r.name,
        items=lines, subtotal=subtotal, delivery_fee=s.delivery_fee, platform_fee=s.platform_fee, total=total,
        eta_minutes=est["eta_minutes"], delivery_address=profile(user).address, budget=user.budget,
        over_budget=over_budget, high_value=high_value, requires_reconfirmation=reconfirm, safety_check="passed",
        next_step=nxt,
    )


def _new_order_id() -> str:
    return "TWG-" + secrets.token_hex(4).upper()


def place_order(db: Session, user: User, confirmation_id: str, user_reconfirmed: bool = False) -> PlaceOrderResult:
    if not confirmation_id or not isinstance(confirmation_id, str):
        raise CommerceError("CONFIRMATION_REQUIRED", "place_order needs the confirmation_id returned by preview_order", 403)
    stmt = select(OrderPreview).where(OrderPreview.id == confirmation_id.strip(), OrderPreview.user_id == user.id)
    if db.bind.dialect.name == "postgresql":
        stmt = stmt.with_for_update()
    p = db.scalar(stmt)
    if p is None:
        raise CommerceError("INVALID_CONFIRMATION", "unknown confirmation_id; call preview_order and show it to the user", 403)
    if p.used_at is not None:
        raise CommerceError("CONFIRMATION_USED", "this confirmation_id was already used to place an order", 409)
    if as_aware(p.expires_at) <= now():
        raise CommerceError(
            "CONFIRMATION_EXPIRED", "confirmation_id expired or was superseded; call preview_order again and re-confirm", 403
        )
    cart = _cart(db, user)
    if not cart.items or _fingerprint(cart) != p.cart_fingerprint:
        raise CommerceError(
            "CART_CHANGED", "the cart changed after preview; call preview_order again and show the new total", 409
        )
    s = get_settings()
    if (p.high_value or p.total > user.budget) and not user_reconfirmed:
        raise CommerceError(
            "RECONFIRMATION_REQUIRED",
            f"total Rs {p.total} is above Rs {s.high_value_threshold} or the user's budget (Rs {user.budget}). "
            "Ask the user to confirm this amount again, then call place_order with user_reconfirmed=true.",
            403,
        )
    r = db.get(Restaurant, p.restaurant_id)
    _require_open(r)
    for i in cart.items:
        check_dish_allowed(user, i.dish)

    # Atomically consume the confirmation id (guards against a double submit).
    res = db.execute(
        update(OrderPreview).where(OrderPreview.id == p.id, OrderPreview.used_at.is_(None)).values(used_at=now())
    )
    if res.rowcount != 1:
        raise CommerceError("CONFIRMATION_USED", "this confirmation_id was already used", 409)

    eta = p.snapshot["eta"]
    subtotal = sum(i.dish.price * i.quantity for i in cart.items)
    order = Order(
        id=_new_order_id(), user_id=user.id, restaurant_id=r.id, confirmation_id=p.id, status="PLACED",
        subtotal=subtotal, fees=p.total - subtotal, total=p.total, delivery_address=profile(user).address,
        prep_minutes=eta["prep_minutes"], travel_minutes=eta["travel_minutes"], eta_minutes=eta["eta_minutes"],
        placed_at=now(),
    )
    order.items = [
        OrderItem(dish_id=i.dish_id, name=i.dish.name, unit_price=i.dish.price, quantity=i.quantity) for i in cart.items
    ]
    order.events = [OrderEvent(status="PLACED", at=order.placed_at)]
    db.add(order)
    cart.items.clear()
    cart.restaurant_id = None
    db.flush()
    return PlaceOrderResult(
        order_id=order.id, status="PLACED", total=order.total, eta_minutes=order.eta_minutes,
        delivery_address=order.delivery_address, message=f"Order {order.id} placed with {r.name}.",
    )


# --- lifecycle simulator --------------------------------------------------------------------


def _stage_offsets(o: Order) -> dict[str, float]:
    """Simulated minutes after placement at which each status is reached."""
    out_for_delivery = max(3, o.prep_minutes)
    return {
        "PLACED": 0, "ACCEPTED": 1, "PREPARING": 2,
        "OUT_FOR_DELIVERY": out_for_delivery, "DELIVERED": max(out_for_delivery + 1, o.eta_minutes),
    }


def advance(o: Order, at: datetime | None = None) -> None:
    """Move an order forward based on elapsed time. Idempotent; called on every read."""
    if o.status in ("CANCELLED", "DELIVERED"):
        return
    at = at or now()
    spm = get_settings().sim_seconds_per_minute
    placed = as_aware(o.placed_at)
    elapsed_min = (at - placed).total_seconds() / spm
    seen = {e.status for e in o.events}
    for status, off in _stage_offsets(o).items():
        if elapsed_min >= off and status not in seen:
            o.events.append(OrderEvent(status=status, at=placed + timedelta(seconds=off * spm)))
            o.status = status


def _track_out(db: Session, o: Order) -> TrackResult:
    advance(o)
    db.flush()
    spm = get_settings().sim_seconds_per_minute
    remaining = 0
    if o.status not in ("DELIVERED", "CANCELLED"):
        deliver_at = as_aware(o.placed_at) + timedelta(seconds=_stage_offsets(o)["DELIVERED"] * spm)
        remaining = max(0, round((deliver_at - now()).total_seconds() / spm))
    return TrackResult(
        order_id=o.id, status=o.status, restaurant_id=o.restaurant_id, restaurant_name=o.restaurant.name,
        items=[OrderItemOut(dish_id=i.dish_id, name=i.name, unit_price=i.unit_price, quantity=i.quantity) for i in o.items],
        total=o.total, eta_minutes=o.eta_minutes, minutes_remaining=remaining, placed_at=as_aware(o.placed_at).isoformat(),
        timeline=[TimelineEvent(status=e.status, at=as_aware(e.at).isoformat()) for e in o.events],
        cancellable=o.status in CANCELLABLE,
    )


def _get_order(db: Session, user: User, order_id: str) -> Order:
    o = db.scalar(
        select(Order)
        .where(Order.id == (order_id or "").strip().upper(), Order.user_id == user.id)
        .options(selectinload(Order.items), selectinload(Order.events), selectinload(Order.restaurant))
    )
    if o is None:  # also covers other users' orders: never reveal they exist
        raise CommerceError("NOT_FOUND", f"order {order_id} not found", 404)
    return o


def track_order(db: Session, user: User, order_id: str | None = None) -> TrackResult:
    if not order_id:
        latest = db.scalar(select(Order.id).where(Order.user_id == user.id).order_by(Order.placed_at.desc()))
        if latest is None:
            raise CommerceError("NOT_FOUND", "you have no orders yet", 404)
        order_id = latest
    return _track_out(db, _get_order(db, user, order_id))


def list_orders(db: Session, user: User, limit: int = 10) -> list[TrackResult]:
    ids = db.scalars(
        select(Order.id).where(Order.user_id == user.id).order_by(Order.placed_at.desc()).limit(limit)
    ).all()
    return [_track_out(db, _get_order(db, user, i)) for i in ids]


def cancel_order(db: Session, user: User, order_id: str) -> CancelResult:
    o = _get_order(db, user, order_id)
    advance(o)
    if o.status not in CANCELLABLE:
        raise CommerceError(
            "NOT_CANCELLABLE", f"order {o.id} is {o.status}; orders can be cancelled only before the kitchen starts preparing",
            409,
        )
    o.status = "CANCELLED"
    o.cancelled_at = now()
    o.events.append(OrderEvent(status="CANCELLED", at=o.cancelled_at))
    db.flush()
    return CancelResult(order_id=o.id, status="CANCELLED", refund=o.total, message=f"Order {o.id} cancelled; Rs {o.total} refunded.")


# --- preference memory ----------------------------------------------------------------------


def usual(db: Session, user: User) -> dict | None:
    """Most frequently ordered restaurant and dishes from the user's delivered/placed history."""
    orders = db.scalars(
        select(Order).where(Order.user_id == user.id, Order.status != "CANCELLED")
        .options(selectinload(Order.items), selectinload(Order.restaurant))
        .order_by(Order.placed_at.desc()).limit(20)
    ).all()
    if not orders:
        return None
    counts: dict[str, int] = {}
    for o in orders:
        counts[o.restaurant_id] = counts.get(o.restaurant_id, 0) + 1
    rid = max(counts, key=counts.get)
    last = next(o for o in orders if o.restaurant_id == rid)
    return {
        "restaurant_id": rid, "restaurant_name": last.restaurant.name, "times_ordered": counts[rid],
        "items": [{"dish_id": i.dish_id, "name": i.name, "quantity": i.quantity} for i in last.items],
    }
