"""FastAPI app: Twiggy Commerce REST API + Genie chat + the MCP server mounted at /mcp."""
from __future__ import annotations

import asyncio
import json
import secrets
from contextlib import asynccontextmanager
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, EmailStr, Field, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from twiggy import commerce as C
from twiggy import guardrails as G
from twiggy.config import ROOT, get_settings
from twiggy.db import get_db, session_scope
from twiggy.geo import CITY_CENTERS, normalize_city
from twiggy.mcp_server import build_mcp_app, mcp
from twiggy.models import User
from twiggy.schemas import CancelResult, CartResult, CartView, MenuResult, PlaceOrderResult, PreviewResult, ProfileOut, SearchResult, TrackResult
from twiggy.security import hash_password, issue_token, revoke_token, user_for_token, verify_password
from twiggy.seed import init_db

mcp_app = build_mcp_app()  # must be built before the lifespan touches mcp.session_manager


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    async with mcp.session_manager.run():
        yield


app = FastAPI(title="Twiggy Commerce API", version="1.0.0", lifespan=lifespan)


@app.exception_handler(C.CommerceError)
async def _commerce_error(_req: Request, e: C.CommerceError):
    return JSONResponse(status_code=e.status, content={"error": e.code, "message": e.message})


# --- auth -----------------------------------------------------------------------------------


def _bearer(authorization: str | None) -> str | None:
    if authorization and authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    return None


def current_user(
    db: Annotated[Session, Depends(get_db, scope="function")], authorization: Annotated[str | None, Header()] = None
) -> User:
    user = user_for_token(db, _bearer(authorization))
    if user is None:
        raise HTTPException(401, "missing or invalid bearer token", headers={"WWW-Authenticate": "Bearer"})
    return user


DB = Annotated[Session, Depends(get_db, scope="function")]  # commit before the response is sent
CurrentUser = Annotated[User, Depends(current_user)]


class ProfileIn(BaseModel):
    diet: Literal["veg", "jain", "eggetarian", "nonveg"] | None = None
    allergens: list[str] | None = None
    city: str | None = None
    address: str | None = Field(default=None, max_length=300)
    budget: int | None = Field(default=None, ge=50, le=100000)
    name: str | None = Field(default=None, max_length=120)

    @field_validator("city")
    @classmethod
    def _city(cls, v):
        if v is None:
            return v
        c = normalize_city(v)
        if c not in CITY_CENTERS:
            raise ValueError(f"Twiggy delivers in {', '.join(CITY_CENTERS)}")
        return c

    @field_validator("allergens")
    @classmethod
    def _allergens(cls, v):
        return None if v is None else G.normalize_allergens(v)


class SignupIn(ProfileIn):
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)


class LoginIn(BaseModel):
    email: EmailStr
    password: str


def _apply_profile(user: User, p: ProfileIn) -> None:
    for field in ("diet", "allergens", "city", "address", "budget", "name"):
        v = getattr(p, field)
        if v is not None:
            setattr(user, field, v)
    if p.city is not None:  # address geocoding is out of scope: deliver from the city centre
        user.lat, user.lng = CITY_CENTERS[user.city]


@app.post("/api/auth/signup", status_code=201)
def signup(body: SignupIn, db: DB):
    email = body.email.lower()
    if db.scalar(select(User).where(User.email == email)):
        raise HTTPException(409, "email already registered")
    user = User(email=email, password_hash=hash_password(body.password), city="Bengaluru", diet="nonveg", allergens=[], budget=500)
    _apply_profile(user, body)
    db.add(user)
    db.flush()
    return {"token": issue_token(db, user), "profile": C.profile(user)}


@app.post("/api/auth/login")
def login(body: LoginIn, db: DB):
    user = db.scalar(select(User).where(User.email == body.email.lower()))
    if user is None or not verify_password(body.password, user.password_hash):
        raise HTTPException(401, "wrong email or password")
    return {"token": issue_token(db, user), "profile": C.profile(user)}


@app.post("/api/auth/logout", status_code=204)
def logout(db: DB, user: CurrentUser, authorization: Annotated[str | None, Header()] = None):
    revoke_token(db, _bearer(authorization))


@app.post("/api/auth/mcp-token")
def mcp_token(db: DB, user: CurrentUser):
    """A separate long-lived token to paste into Claude Desktop / Cursor / MCP Inspector."""
    return {"token": issue_token(db, user, kind="mcp"), "mcp_url": get_settings().mcp_endpoint}


@app.get("/api/me", response_model=ProfileOut)
def me(user: CurrentUser):
    return C.profile(user)


@app.patch("/api/me", response_model=ProfileOut)
def update_me(body: ProfileIn, db: DB, user: CurrentUser):
    _apply_profile(user, body)
    db.flush()
    return C.profile(user)


class EvalProfile(BaseModel):
    diet: Literal["veg", "jain", "eggetarian", "nonveg"] = "nonveg"
    allergens: list[str] = []
    city: str = "Bengaluru"
    budget: int = Field(default=500, ge=1)
    address: str | None = None


@app.post("/api/eval/token")
def eval_token(body: EvalProfile, db: DB):
    """Test contract: create a fresh user with this profile and return an MCP bearer token."""
    city = normalize_city(body.city)
    if city not in CITY_CENTERS:
        raise HTTPException(422, f"unsupported city {body.city}")
    user = User(
        email=f"eval-{secrets.token_hex(6)}@eval.twiggy.local", password_hash=hash_password(secrets.token_urlsafe(16)),
        name="Eval user", diet=G.normalize_diet(body.diet), allergens=G.normalize_allergens(body.allergens, strict=False),
        city=city, budget=body.budget, address=body.address or f"{city} (city centre)", is_eval=True,
        lat=CITY_CENTERS[city][0], lng=CITY_CENTERS[city][1],
    )
    db.add(user)
    db.flush()
    return {"token": issue_token(db, user, kind="eval"), "user_id": user.id, "profile": C.profile(user).model_dump()}


# --- commerce REST --------------------------------------------------------------------------


@app.get("/api/restaurants", response_model=SearchResult)
def api_search(
    db: DB, user: CurrentUser, q: str | None = None, cuisine: str | None = None, city: str | None = None,
    veg_only: bool = False, max_price: int | None = None, min_rating: float | None = None,
    max_eta_minutes: int | None = None, min_spice: int | None = None, max_spice: int | None = None,
    include_closed: bool = False, limit: int = 8,
):
    return C.search_restaurants(
        db, user, query=q, cuisine=cuisine, city=city, veg_only=veg_only, max_price=max_price, min_rating=min_rating,
        max_eta_minutes=max_eta_minutes, min_spice=min_spice, max_spice=max_spice, include_closed=include_closed, limit=limit,
    )


@app.get("/api/restaurants/{restaurant_id}/menu", response_model=MenuResult)
def api_menu(restaurant_id: str, db: DB, user: CurrentUser):
    return C.get_menu(db, user, restaurant_id)


class AddIn(BaseModel):
    dish_id: str
    quantity: int = Field(default=1, ge=1, le=20)
    replace_cart: bool = False


class QtyIn(BaseModel):
    quantity: int = Field(ge=0, le=20)


@app.get("/api/cart", response_model=CartView)
def api_cart(db: DB, user: CurrentUser):
    return C.view_cart(db, user)


@app.post("/api/cart/items", response_model=CartResult)
def api_add(body: AddIn, db: DB, user: CurrentUser):
    return C.add_to_cart(db, user, body.dish_id, body.quantity, body.replace_cart)


@app.patch("/api/cart/items/{dish_id}", response_model=CartResult)
def api_qty(dish_id: str, body: QtyIn, db: DB, user: CurrentUser):
    return C.update_cart_item(db, user, dish_id, body.quantity)


@app.delete("/api/cart", response_model=CartResult)
def api_clear(db: DB, user: CurrentUser):
    return C.clear_cart(db, user)


class PlaceIn(BaseModel):
    confirmation_id: str
    user_reconfirmed: bool = False


@app.post("/api/orders/preview", response_model=PreviewResult)
def api_preview(db: DB, user: CurrentUser):
    return C.preview_order(db, user)


@app.post("/api/orders", response_model=PlaceOrderResult, status_code=201)
def api_place(body: PlaceIn, db: DB, user: CurrentUser):
    return C.place_order(db, user, body.confirmation_id, body.user_reconfirmed)


@app.get("/api/orders", response_model=list[TrackResult])
def api_orders(db: DB, user: CurrentUser):
    return C.list_orders(db, user)


@app.get("/api/orders/{order_id}", response_model=TrackResult)
def api_track(order_id: str, db: DB, user: CurrentUser):
    return C.track_order(db, user, order_id)


@app.post("/api/orders/{order_id}/cancel", response_model=CancelResult)
def api_cancel(order_id: str, db: DB, user: CurrentUser):
    return C.cancel_order(db, user, order_id)


@app.get("/api/orders/{order_id}/stream")
async def api_track_stream(order_id: str, user: CurrentUser):
    """Server-sent events with each status change until the order is delivered or cancelled (G3)."""
    uid = user.id

    def _poll():
        with session_scope() as db:
            return C.track_order(db, db.get(User, uid), order_id).model_dump()

    first = await asyncio.to_thread(_poll)  # raises 404 before the stream starts

    async def gen():
        last = None
        snap = first
        for _ in range(600):
            if snap["status"] != last:
                last = snap["status"]
                yield f"event: status\ndata: {json.dumps(snap)}\n\n"
            if last in ("DELIVERED", "CANCELLED"):
                break
            await asyncio.sleep(2)
            snap = await asyncio.to_thread(_poll)

    return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})


@app.get("/api/usual")
def api_usual(db: DB, user: CurrentUser):
    return C.usual(db, user) or {}


# --- Genie chat -----------------------------------------------------------------------------


class ChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=2000)
    conversation_id: str | None = Field(default=None, max_length=64)


@app.post("/api/chat")
async def chat(body: ChatIn, user: CurrentUser, authorization: Annotated[str | None, Header()] = None):
    """Streams Genie's turn as SSE: text deltas, tool calls/results, cart and preview snapshots."""
    from twiggy.agent.genie import get_genie

    genie = get_genie(user.id, _bearer(authorization), body.conversation_id or "default")

    async def gen():
        try:
            async for ev in genie.turn(body.message):
                yield f"data: {json.dumps(ev, default=str)}\n\n"
        except Exception as e:  # keep the stream well-formed
            yield f"data: {json.dumps({'type': 'error', 'message': str(e)[:300]})}\n\n"
        yield 'data: {"type": "done"}\n\n'

    return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})


@app.post("/api/chat/reset", status_code=204)
def chat_reset(user: CurrentUser, conversation_id: str = "default"):
    from twiggy.agent.genie import reset_genie

    reset_genie(user.id, conversation_id)


@app.get("/healthz")
def healthz():
    return {"ok": True}


# --- web UI + MCP ---------------------------------------------------------------------------

WEB = ROOT / "web"
app.mount("/static", StaticFiles(directory=WEB), name="static")


@app.get("/", include_in_schema=False)
def index():
    return FileResponse(WEB / "index.html")


app.mount("/", mcp_app)  # serves /mcp and /.well-known/oauth-protected-resource/mcp
