import asyncio
import json
import hashlib
import os
import secrets
import uuid
from contextlib import asynccontextmanager
from typing import Optional, List
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Header, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlmodel import SQLModel, Session, create_engine, select
from sqlmodel import Session, select, func

from models import User, Restaurant, Dish, CartItem, Order, CITY_COORDS
from guardrails import haversine_travel_minutes
from seed import seed_database
from agent import run_genie_turn
from mcp_tools import init_mcp, get_user_from_token
from mcp_tools import _calc_delivery_fee

load_dotenv()

DATABASE_URL = os.getenv(
    "DATABASE_URL",
    f"sqlite:///{(Path(__file__).resolve().parent / 'twiggy.db').as_posix()}",
)
connect_args = {"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {}
engine = create_engine(DATABASE_URL, connect_args=connect_args)
mcp = init_mcp(engine)

STATUS_FLOW = ["PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"]


async def order_lifecycle_worker():
    while True:
        await asyncio.sleep(12)
        with Session(engine) as session:
            active_orders = session.exec(
                select(Order).where(Order.status.notin_(["DELIVERED", "CANCELLED"]))
            ).all()
            for order in active_orders:
                if order.status in STATUS_FLOW:
                    idx = STATUS_FLOW.index(order.status)
                    if idx + 1 < len(STATUS_FLOW):
                        order.status = STATUS_FLOW[idx + 1]
                        session.add(order)
            session.commit()


@asynccontextmanager
async def lifespan(app: FastAPI):
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        seed_database(session)
    task = asyncio.create_task(order_lifecycle_worker())
    async with mcp.session_manager.run():
        yield
    task.cancel()


app = FastAPI(title="Twiggy Genie API & MCP", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


def _hash_pw(pw: str) -> str:
    return hashlib.sha256(pw.encode()).hexdigest()


def _auth_user(authorization: str = Header(default="")) -> User:
    try:
        return get_user_from_token(authorization)
    except ValueError as e:
        raise HTTPException(status_code=401, detail=str(e))


class SignupRequest(BaseModel):
    email: str
    password: str
    city: str = "Bengaluru"
    address: str = "12 MG Road, Bengaluru"
    diet: str = "veg"
    allergens: List[str] = Field(default_factory=list)
    budget: int = 500


class LoginRequest(BaseModel):
    email: str
    password: str


class ProfileUpdateRequest(BaseModel):
    city: Optional[str] = None
    address: Optional[str] = None
    diet: Optional[str] = None
    allergens: Optional[List[str]] = None
    budget: Optional[int] = None


class EvalTokenRequest(BaseModel):
    diet: str = "veg"
    allergens: List[str] = Field(default_factory=list)
    city: str = "Bengaluru"
    budget: int = 500
    


class ChatRequest(BaseModel):
    message: str
    history: List[dict] = Field(default_factory=list)


@app.post("/api/auth/signup")
def signup(payload: SignupRequest):
    city_clean = payload.city.strip().title()
    lat, lng = CITY_COORDS.get(city_clean, CITY_COORDS["Bengaluru"])
    with Session(engine) as session:
        if session.exec(select(User).where(User.email == payload.email.lower().strip())).first():
            raise HTTPException(status_code=400, detail="Email already registered.")
        token = f"twg_{secrets.token_urlsafe(24)}"
        user = User(
            email=payload.email.lower().strip(),
            password_hash=_hash_pw(payload.password),
            token=token,
            city=city_clean,
            address=payload.address,
            lat=lat,
            lng=lng,
            diet=payload.diet.lower().strip(),
            allergens=[a.lower().strip() for a in payload.allergens],
            budget=payload.budget,
        )
        session.add(user)
        session.commit()
        session.refresh(user)
        return {"token": user.token, "profile": user.model_dump(exclude={"password_hash", "token"})}


@app.post("/api/auth/login")
def login(payload: LoginRequest):
    with Session(engine) as session:
        user = session.exec(select(User).where(User.email == payload.email.lower().strip())).first()
        if not user or user.password_hash != _hash_pw(payload.password):
            raise HTTPException(status_code=401, detail="Invalid email or password.")
        return {"token": user.token, "profile": user.model_dump(exclude={"password_hash", "token"})}


@app.get("/api/profile")
def get_profile(authorization: str = Header(default="")):
    user = _auth_user(authorization)
    return user.model_dump(exclude={"password_hash", "token"})


@app.put("/api/profile")
def update_profile(payload: ProfileUpdateRequest, authorization: str = Header(default="")):
    auth_u = _auth_user(authorization)
    with Session(engine) as session:
        user = session.get(User, auth_u.id)
        if payload.city:
            user.city = payload.city.strip().title()
            user.lat, user.lng = CITY_COORDS.get(user.city, CITY_COORDS["Bengaluru"])
        if payload.address is not None:
            user.address = payload.address
        if payload.diet is not None:
            user.diet = payload.diet.lower().strip()
        if payload.allergens is not None:
            user.allergens = [a.lower().strip() for a in payload.allergens]
        if payload.budget is not None:
            user.budget = payload.budget
        session.add(user)
        session.commit()
        session.refresh(user)
        return user.model_dump(exclude={"password_hash", "token"})


@app.post("/api/eval/token")
def create_eval_token(payload: EvalTokenRequest):
    """Creates an isolated user with exact profile and returns bearer token for automated evals."""
    city_clean = payload.city.strip().title()
    lat, lng = CITY_COORDS.get(city_clean, CITY_COORDS["Bengaluru"])
    token = f"twg_{secrets.token_urlsafe(24)}"
    user = User(
        email=f"eval_{uuid.uuid4().hex[:10]}@twiggy.test",
        password_hash="eval_user",
        token=token,
        city=city_clean,
        address=f"100 Main Street, {city_clean}",
        lat=lat,
        lng=lng,
        diet=payload.diet.lower().strip(),
        allergens=[a.lower().strip() for a in payload.allergens],
        budget=payload.budget,
    )
    with Session(engine) as session:
        session.add(user)
        session.commit()
    return {"token": token}


@app.get("/api/cart")
def rest_cart(authorization: str = Header(default="")):
    user = _auth_user(authorization)
    with Session(engine) as session:
        items = session.exec(select(CartItem).where(CartItem.user_id == user.id)).all()
        if not items:
            return {"items": list(), "subtotal": 0, "eta_minutes": 0, "delivery_address": user.address}
        rest = session.get(Restaurant, items[0].restaurant_id)
        travel = haversine_travel_minutes(user.lat, user.lng, rest.lat, rest.lng)
        detailed = list()
        subtotal = 0
        max_prep = 0
        for ci in items:
            d = session.get(Dish, ci.dish_id)
            subtotal += d.price * ci.quantity
            max_prep = max(max_prep, d.prep_minutes)
            detailed.append({
                "dish_id": d.id,
                "name": d.name,
                "quantity": ci.quantity,
                "unit_price": d.price,
                "line_total": d.price * ci.quantity,
            })
        return {"restaurant_name": rest.name, "items": detailed, "subtotal": subtotal, "eta_minutes": max_prep + travel}


class CartQuantityRequest(BaseModel):
    quantity: int = Field(ge=0, le=10)


@app.delete("/api/cart")
def clear_cart(authorization: str = Header(default="")):
    user = _auth_user(authorization)
    with Session(engine) as session:
        items = session.exec(select(CartItem).where(CartItem.user_id == user.id)).all()
        for item in items:
            session.delete(item)
        session.commit()
    return {"success": True, "removed_items": len(items)}


@app.delete("/api/cart/items/{dish_id}")
def remove_cart_item(dish_id: str, authorization: str = Header(default="")):
    user = _auth_user(authorization)
    with Session(engine) as session:
        items = session.exec(select(CartItem).where(CartItem.user_id == user.id, CartItem.dish_id == dish_id)).all()
        if not items:
            raise HTTPException(status_code=404, detail="Dish not in your cart")
        for item in items:
            session.delete(item)
        session.commit()
    return {"success": True}


@app.put("/api/cart/items/{dish_id}")
def update_cart_quantity(dish_id: str, payload: CartQuantityRequest, authorization: str = Header(default="")):
    user = _auth_user(authorization)
    with Session(engine) as session:
        items = session.exec(select(CartItem).where(CartItem.user_id == user.id, CartItem.dish_id == dish_id)).all()
        if not items:
            raise HTTPException(status_code=404, detail="Dish not in your cart")
        if payload.quantity == 0:
            for item in items:
                session.delete(item)
        else:
            # Keep the existing dish ID and its exact dataset price.
            for item in items[1:]:
                session.delete(item)
            items[0].quantity = payload.quantity
            session.add(items[0])
        session.commit()
    return {"success": True, "quantity": payload.quantity}


@app.get("/api/orders")
def rest_orders(authorization: str = Header(default="")):
    user = _auth_user(authorization)
    with Session(engine) as session:
        orders = session.exec(select(Order).where(Order.user_id == user.id).order_by(Order.created_at.desc())).all()
        return [o.model_dump() for o in orders]

@app.get("/api/orders/stream")
async def stream_orders(token: str = ""):
    """Real-time SSE stream for Live Order Tracker (G3)."""
    user = get_user_from_token(token)
    async def event_gen():
        last_payload = ""
        while True:
            with Session(engine) as session:
                orders = session.exec(
                    select(Order).where(Order.user_id == user.id).order_by(Order.created_at.desc())
                ).all()
                payload = json.dumps([o.model_dump() for o in orders], default=str)
                if payload != last_payload:
                    last_payload = payload
                    yield f"data: {payload}\n\n"
            await asyncio.sleep(2)
    return StreamingResponse(event_gen(), media_type="text/event-stream")


@app.post("/api/chat/stream")
async def chat_stream(payload: ChatRequest, request: Request, authorization: str = Header(default="")):
    user = _auth_user(authorization)
    clean_token = authorization.replace("Bearer ", "").strip()
    mcp_url = "http://127.0.0.1:" + os.getenv("PORT", "7860") + "/mcp"

    with Session(engine) as session:
        past_orders = session.exec(
            select(Order).where(Order.user_id == user.id, Order.status != "CANCELLED").order_by(Order.created_at.desc()).limit(3)
        ).all()
        summary_parts = list()
        for o in past_orders:
            rest = session.get(Restaurant, o.restaurant_id)
            dish_names = ", ".join(
                str(i.get("name") or i.get("dish_name") or i.get("dish_id") or "Unknown dish")
                for i in o.items_snapshot
            )
            summary_parts.append(f"{rest.name if rest else o.restaurant_id}: {dish_names}")
        past_summary = " | ".join(summary_parts)

    profile_dict = user.model_dump(exclude={"password_hash", "token"})
    return StreamingResponse(
        run_genie_turn(
            mcp_url=mcp_url,
            bearer_token=clean_token,
            user_profile=profile_dict,
            past_orders_summary=past_summary,
            history=payload.history,
            user_message=payload.message,
        ),
        media_type="text/event-stream",
    )


@app.get("/health")
def health():
    return {"status": "ok"}
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
app.mount("/static", StaticFiles(directory="static"), name="static")

@app.get("/")
def serve_ui():
    return FileResponse("static/index.html")


@app.get("/api/stats")
def get_catalog_stats():
    with Session(engine) as session:
        restaurants = session.exec(select(Restaurant)).all()
        dishes_count = session.exec(select(func.count(Dish.id))).one()
        cities_count = len({r.city for r in restaurants})
        return {
            "restaurants": len(restaurants),
            "dishes": int(dishes_count),
            "cities": cities_count,
        }

@app.get("/api/menu/browse")
def browse_safe_menu(
    city: str = "Bengaluru",
    diet: str = "veg",
    allergens: str = "",
    max_budget: int = 500,
    cuisine: str = "",
    search: str = "",
    limit: int = 24,
):
    allergen_set = {a.strip().lower() for a in allergens.split(",") if a.strip()}
    d_norm = diet.lower().strip()
    with Session(engine) as session:
        rests = {r.id: r for r in session.exec(select(Restaurant).where(Restaurant.city == city, Restaurant.is_open == True)).all()}
        if not rests:
            return []
        dishes = session.exec(select(Dish).where(Dish.restaurant_id.in_(list(rests.keys())))).all()
        safe_items = []
        for dish in dishes:
            rest = rests[dish.restaurant_id]
            if cuisine and rest.cuisine.lower() != cuisine.lower():
                continue
            if search and not any(
                search.lower() in value.lower()
                for value in (dish.name, rest.name, rest.cuisine)
            ):
                continue
            if d_norm == "jain" and not dish.jain_friendly:
                continue
            if d_norm == "veg" and dish.veg_type != "veg":
                continue
            if d_norm == "eggetarian" and dish.veg_type not in ("veg", "egg"):
                continue
            dish_allergens = {a.lower().strip() for a in (dish.allergens or [])}
            if allergen_set & dish_allergens:
                continue
            delivery_fee = _calc_delivery_fee(dish.price)
            total_with_fee = dish.price + delivery_fee
            if total_with_fee > max_budget:
                continue
            safe_items.append({
                "dish_id": dish.id,
                "dish_name": dish.name,
                "restaurant_name": rest.name,
                "cuisine": rest.cuisine,
                "rating": rest.rating,
                "price": dish.price,
                "delivery_fee": delivery_fee,
                "total_with_fee": total_with_fee,
                "prep_minutes": dish.prep_minutes,
                "spice_level": dish.spice_level,
                "jain": bool(dish.jain_friendly),
                "veg_type": dish.veg_type,
                "restaurant_id": rest.id,
            })
        safe_items.sort(key=lambda x: (-x["rating"], x["total_with_fee"]))
        return safe_items[:max(1, min(limit, 120))]
app.mount("/mcp", mcp.streamable_http_app())
