import uuid
from datetime import datetime, timedelta
from typing import Optional
from fastapi import Request
from sqlmodel import Session, select
from mcp.server.fastmcp import FastMCP

from models import User, Restaurant, Dish, CartItem, OrderPreview, Order
from guardrails import (
    scan_and_quarantine_taint,
    haversine_travel_minutes,
    check_diet_allowed,
    check_allergens_allowed,
    validate_dish_for_user,
    compute_cart_hash,
    sign_order_mandate,
    verify_order_mandate,
)

mcp = FastMCP("Twiggy Genie MCP", stateless_http=True, streamable_http_path="/")

_engine = None


def init_mcp(engine):
    global _engine
    _engine = engine
    return mcp


def get_user_from_token(token: str) -> User:
    if not token:
        raise ValueError("Missing Bearer token.")
    clean = token.replace("Bearer ", "").strip()
    with Session(_engine) as session:
        user = session.exec(select(User).where(User.token == clean)).first()
        if not user:
            raise ValueError("Invalid or expired Bearer token.")
        return user


def _extract_mcp_user() -> User:
    req: Request = mcp.get_context().request_context.request
    return get_user_from_token(req.headers.get("authorization", ""))


@mcp.tool()
def search_restaurants(
    city: Optional[str] = None,
    cuisine: Optional[str] = None,
    query: Optional[str] = None,
    max_eta_minutes: Optional[int] = None,
    min_rating: Optional[float] = None,
    only_open: bool = True,
) -> list[dict]:
    """Search restaurants in the user's city with optional cuisine, name query, ETA, and rating filters."""
    user = _extract_mcp_user()
    target_city = (city or user.city).strip().lower()
    with Session(_engine) as session:
        restaurants = session.exec(select(Restaurant)).all()
        results = []
        for r in restaurants:
            if r.city.lower() != target_city:
                continue
            if only_open and not r.is_open:
                continue
            if cuisine and cuisine.lower() not in r.cuisine.lower():
                continue
            if query:
                q_tokens = [t for t in query.lower().split() if t]
                haystack = f"{r.name} {r.cuisine}".lower()
                if not all(tok in haystack for tok in q_tokens):
                    continue
            if min_rating and r.rating < min_rating:
                continue
            travel_eta = haversine_travel_minutes(user.lat, user.lng, r.lat, r.lng)
            clean_desc, taint_meta = scan_and_quarantine_taint(r.description)
            results.append({
                "id": r.id,
                "name": r.name,
                "city": r.city,
                "cuisine": r.cuisine,
                "description": f"<restaurant_description>{clean_desc}</restaurant_description>",
                "taint_firewall": taint_meta,
                "rating": r.rating,
                "is_open": r.is_open,
                "open_hours": r.open_hours,
                "price_band": r.price_band,
                "estimated_travel_minutes": travel_eta,
            })

        if max_eta_minutes:
            results = [x for x in results if x["estimated_travel_minutes"] < max_eta_minutes]
        results.sort(key=lambda x: (-x["rating"], x["estimated_travel_minutes"]))
        return results[:15]


@mcp.tool()
def get_menu(
    restaurant_id: str,
    max_price: Optional[int] = None,
    min_spice: Optional[int] = None,
    max_spice: Optional[int] = None,
    max_total_eta_minutes: Optional[int] = None,
    respect_profile_constraints: bool = True,
) -> dict:
    """Get dishes for a restaurant with total ETA (prep + travel) and automatic diet/allergen safety filtering."""
    user = _extract_mcp_user()
    with Session(_engine) as session:
        rest = session.get(Restaurant, restaurant_id)
        if not rest:
            return {"error": f"Restaurant {restaurant_id} not found."}
        travel_mins = haversine_travel_minutes(user.lat, user.lng, rest.lat, rest.lng)
        dishes = session.exec(select(Dish).where(Dish.restaurant_id == restaurant_id)).all()
        menu_items = []
        for d in dishes:
            total_eta = d.prep_minutes + travel_mins
            ok_diet, _ = check_diet_allowed(user.diet, d)
            ok_allergy, _ = check_allergens_allowed(user.allergens, d)
            if respect_profile_constraints and (not ok_diet or not ok_allergy):
                continue
            if max_price is not None and d.price > max_price:
                continue
            if min_spice is not None and d.spice_level < min_spice:
                continue
            if max_spice is not None and d.spice_level > max_spice:
                continue
            if max_total_eta_minutes is not None and total_eta > max_total_eta_minutes:
                continue
            menu_items.append({
                "id": d.id,
                "name": d.name,
                "veg_type": d.veg_type,
                "jain_friendly": d.jain_friendly,
                "spice_level": d.spice_level,
                "allergens": d.allergens,
                "price": d.price,
                "prep_minutes": d.prep_minutes,
                "total_eta_minutes": total_eta,
                "rating": d.rating,
            })
        return {
            "restaurant_id": rest.id,
            "restaurant_name": rest.name,
            "is_open": rest.is_open,
            "travel_minutes": travel_mins,
            "dishes": menu_items,
        }

DELIVERY_FEE_FLAT = 25
SNACK_KEYWORDS = ("vada", "dabeli", "samosa", "pakora", "chaat", "idli", "poha", "upma", "sandwich", "cake", "ice cream", "tea", "coffee", "juice")

def _calc_delivery_fee(subtotal: int) -> int:
    return 0 if subtotal >= 500 else DELIVERY_FEE_FLAT

@mcp.tool()
def plan_meal(
    max_budget: Optional[int] = None,
    max_eta_minutes: Optional[int] = None,
    min_spice: Optional[int] = None,
    max_spice: Optional[int] = None,
    cuisine: Optional[str] = None,
    jain_only: bool = False,
    meal_type: Optional[str] = None,
    num_items: int = 1,
) -> list[dict]:
    """Single-step constraint solver: finds top diet-safe, allergen-free dishes matching total budget (incl. delivery fee), ETA, spice, and meal type."""
    user = _extract_mcp_user()
    budget_cap = max_budget if max_budget is not None else user.budget
    with Session(_engine) as session:
        in_cart_ids = {
            ci.dish_id for ci in session.exec(select(CartItem).where(CartItem.user_id == user.id)).all()
        }
        restaurants = {
            r.id: r
            for r in session.exec(select(Restaurant)).all()
            if r.city.lower() == user.city.lower()
            and r.is_open
            and (not cuisine or cuisine.lower() in r.cuisine.lower())
        }
        dishes = session.exec(select(Dish)).all()
        candidates = []
        for d in dishes:
            if d.id in in_cart_ids:
                continue
            rest = restaurants.get(d.restaurant_id)
            if not rest:
                continue
            if jain_only and not d.jain_friendly:
                continue
            ok_diet, _ = check_diet_allowed(user.diet, d)
            ok_allergy, _ = check_allergens_allowed(user.allergens, d)
            if not ok_diet or not ok_allergy:
                continue
            travel = haversine_travel_minutes(user.lat, user.lng, rest.lat, rest.lng)
            total_eta = d.prep_minutes + travel
            if max_eta_minutes is not None and total_eta > max_eta_minutes:
                continue
            if min_spice is not None and d.spice_level < min_spice:
                continue
            if max_spice is not None and d.spice_level > max_spice:
                continue
            subtotal = d.price * num_items
            fee = _calc_delivery_fee(subtotal)
            grand_total = subtotal + fee
            if grand_total > budget_cap:
                continue
            is_snack = any(kw in d.name.lower() for kw in SNACK_KEYWORDS)
            meal_penalty = 1 if (meal_type in ("dinner", "lunch") and is_snack) else 0
            candidates.append({
                "dish_id": d.id,
                "dish_name": d.name,
                "restaurant_id": rest.id,
                "restaurant_name": rest.name,
                "cuisine": rest.cuisine,
                "unit_price": d.price,
                "subtotal": subtotal,
                "delivery_fee": fee,
                "total_with_fee": grand_total,
                "quantity": num_items,
                "spice_level": d.spice_level,
                "veg_type": d.veg_type,
                "jain_friendly": d.jain_friendly,
                "total_eta_minutes": total_eta,
                "rating": d.rating,
                "_meal_penalty": meal_penalty,
            })
        candidates.sort(key=lambda x: (x["_meal_penalty"], -x["rating"], x["total_eta_minutes"], x["total_with_fee"]))
        for c in candidates:
            c.pop("_meal_penalty", None)
        return candidates[:8]


@mcp.tool()
def add_to_cart(
    dish_id: str,
    quantity: int = 1,
    clear_existing_if_different_restaurant: bool = False,
) -> dict:
    """Add a dish to the user's cart. Enforces diet, allergen, and open-restaurant guardrails in code."""
    user = _extract_mcp_user()
    if quantity <= 0:
        return {"error": "Quantity must be at least 1."}
    with Session(_engine) as session:
        dish = session.get(Dish, dish_id)
        if not dish:
            return {"error": f"Dish {dish_id} not found."}
        rest = session.get(Restaurant, dish.restaurant_id)
        if not rest:
            return {"error": "Restaurant not found."}
        try:
            validate_dish_for_user(user, rest, dish)
        except ValueError as e:
            return {"error": str(e), "blocked_by_guardrail": True}

        existing = session.exec(select(CartItem).where(CartItem.user_id == user.id)).all()
        if existing and existing[0].restaurant_id != rest.id:
            if not clear_existing_if_different_restaurant:
                return {"error": f"Cart has items from {existing[0].restaurant_id}. Pass clear_existing_if_different_restaurant=True to replace."}
            for item in existing:
                session.delete(item)
            session.commit()

        same_item = session.exec(
            select(CartItem).where(CartItem.user_id == user.id, CartItem.dish_id == dish_id)
        ).first()
        if same_item:
            same_item.quantity += quantity
            session.add(same_item)
        else:
            session.add(CartItem(user_id=user.id, restaurant_id=rest.id, dish_id=dish_id, quantity=quantity))
        session.commit()
    return view_cart()


@mcp.tool()
def update_cart_item(dish_id: str, quantity: int) -> dict:
    """Update quantity of a dish in the cart (or remove if quantity <= 0)."""
    user = _extract_mcp_user()
    with Session(_engine) as session:
        item = session.exec(
            select(CartItem).where(CartItem.user_id == user.id, CartItem.dish_id == dish_id)
        ).first()
        if not item:
            return {"error": f"Dish {dish_id} is not in your cart."}
        if quantity <= 0:
            session.delete(item)
        else:
            item.quantity = quantity
            session.add(item)
        session.commit()
    return view_cart()


@mcp.tool()
def remove_from_cart(dish_id: str) -> dict:
    """Remove a dish from the user's cart."""
    return update_cart_item(dish_id=dish_id, quantity=0)


@mcp.tool()
def view_cart() -> dict:
    """View the current user's cart items, subtotal, delivery fee, total, and estimated delivery ETA."""
    user = _extract_mcp_user()
    with Session(_engine) as session:
        items = session.exec(select(CartItem).where(CartItem.user_id == user.id)).all()
        if not items:
            return {"items": [], "subtotal": 0, "delivery_fee": 0, "total_amount": 0, "eta_minutes": 0, "delivery_address": user.address}
        rest = session.get(Restaurant, items[0].restaurant_id)
        travel = haversine_travel_minutes(user.lat, user.lng, rest.lat, rest.lng)
        detailed, subtotal, max_prep = [], 0, 0
        for ci in items:
            d = session.get(Dish, ci.dish_id)
            line_total = d.price * ci.quantity
            subtotal += line_total
            max_prep = max(max_prep, d.prep_minutes)
            detailed.append({
                "dish_id": d.id,
                "name": d.name,
                "quantity": ci.quantity,
                "unit_price": d.price,
                "line_total": line_total,
                "veg_type": d.veg_type,
                "jain_friendly": d.jain_friendly,
                "spice_level": d.spice_level,
                "allergens": d.allergens,
            })
        fee = _calc_delivery_fee(subtotal)
        total_amount = subtotal + fee
        return {
            "restaurant_id": rest.id,
            "restaurant_name": rest.name,
            "items": detailed,
            "subtotal": subtotal,
            "delivery_fee": fee,
            "total_amount": total_amount,
            "user_budget": user.budget,
            "within_user_budget": total_amount <= user.budget,
            "eta_minutes": max_prep + travel,
            "delivery_address": user.address,
            "requires_high_value_confirmation": total_amount > 2000,
        }


@mcp.tool()
def preview_order() -> dict:
    """Generate an immutable HMAC-signed order mandate and confirmation_id required before calling place_order."""
    user = _extract_mcp_user()
    cart = view_cart()
    if not cart["items"]:
        return {"error": "Cannot preview an empty cart."}
    with Session(_engine) as session:
        rest = session.get(Restaurant, cart["restaurant_id"])
        if not rest or not rest.is_open:
            return {"error": "Restaurant is closed and cannot accept orders."}
        for item in cart["items"]:
            d = session.get(Dish, item["dish_id"])
            validate_dish_for_user(user, rest, d)

        cart_hash = compute_cart_hash(cart["items"], user.address)
        conf_id = f"CONF-{uuid.uuid4().hex[:10].upper()}"
        exp_dt = datetime.utcnow() + timedelta(minutes=5)
        sig = sign_order_mandate(
            conf_id,
            user.id,
            rest.id,
            cart_hash,
            cart["subtotal"],
            exp_dt.isoformat(),
        )
        preview = OrderPreview(
            confirmation_id=conf_id,
            signature=sig,
            user_id=user.id,
            restaurant_id=rest.id,
            cart_hash=cart_hash,
            total_amount=cart["subtotal"],
            eta_minutes=cart["eta_minutes"],
            requires_high_value_ack=(cart["subtotal"] > 2000),
            expires_at=exp_dt,
        )
        session.add(preview)
        session.commit()
        warning_msg = (
            "Order exceeds ₹2,000. Explicitly ask the user to confirm this high-value order before calling place_order with high_value_confirmed=True."
            if cart["subtotal"] > 2000
            else "Show this summary to the user and wait for explicit approval before calling place_order."
        )
        return {
            "confirmation_id": conf_id,
            "mandate_signature": sig[:16] + "...",
            "restaurant_name": rest.name,
            "items": cart["items"],
            "total_amount": cart["subtotal"],
            "eta_minutes": cart["eta_minutes"],
            "delivery_address": user.address,
            "requires_high_value_confirmation": cart["subtotal"] > 2000,
            "warning": warning_msg,
        }

@mcp.tool()
def place_order(confirmation_id: str, high_value_confirmed: bool = False) -> dict:
    """Place an order using a valid, unexpired, HMAC-signed confirmation_id from preview_order."""
    user = _extract_mcp_user()
    if not confirmation_id:
        return {"error": "confirmation_id is required. Call preview_order first."}
    cart = view_cart()
    if not cart["items"]:
        return {"error": "Cart is empty."}

    with Session(_engine) as session:
        preview = session.get(OrderPreview, confirmation_id)
        if not preview or preview.user_id != user.id:
            return {"error": "Invalid confirmation_id."}
        if not verify_order_mandate(
            preview.signature,
            preview.confirmation_id,
            user.id,
            preview.restaurant_id,
            preview.cart_hash,
            preview.total_amount,
            preview.expires_at.isoformat(),
        ):
            return {"error": "Cryptographic mandate signature verification failed."}
        if preview.used:
            return {"error": "confirmation_id has already been used."}
        if datetime.utcnow() > preview.expires_at:
            return {"error": "confirmation_id has expired. Call preview_order again."}
        if preview.cart_hash != compute_cart_hash(cart["items"], user.address):
            return {"error": "Cart or address changed after preview_order. Call preview_order again."}
        if preview.requires_high_value_ack and not high_value_confirmed:
            return {
                "error": "Order exceeds ₹2,000. User must explicitly confirm high-value order (pass high_value_confirmed=True)."
            }

        rest = session.get(Restaurant, preview.restaurant_id)
        if not rest or not rest.is_open:
            return {"error": "Restaurant is closed."}

        order_id = f"ORD-{uuid.uuid4().hex[:8].upper()}"
        order = Order(
            id=order_id,
            user_id=user.id,
            restaurant_id=rest.id,
            items_snapshot=cart["items"],
            total_amount=preview.total_amount,
            delivery_address=user.address,
            eta_minutes=preview.eta_minutes,
            status="PLACED",
        )
        preview.used = True
        session.add(order)
        session.add(preview)
        for ci in session.exec(select(CartItem).where(CartItem.user_id == user.id)).all():
            session.delete(ci)
        session.commit()
        return {
            "order_id": order_id,
            "status": "PLACED",
            "total_amount": order.total_amount,
            "eta_minutes": order.eta_minutes,
            "delivery_address": order.delivery_address,
        }


@mcp.tool()
def track_order(order_id: str) -> dict:
    """Check real-time status of an order belonging to the current user."""
    user = _extract_mcp_user()
    with Session(_engine) as session:
        order = session.get(Order, order_id)
        if not order or order.user_id != user.id:
            return {"error": f"Order {order_id} not found."}
        return {
            "order_id": order.id,
            "restaurant_id": order.restaurant_id,
            "status": order.status,
            "total_amount": order.total_amount,
            "eta_minutes": order.eta_minutes,
            "items": order.items_snapshot,
        }


@mcp.tool()
def cancel_order(order_id: str) -> dict:
    """Cancel an order if it has not yet been delivered."""
    user = _extract_mcp_user()
    with Session(_engine) as session:
        order = session.get(Order, order_id)
        if not order or order.user_id != user.id:
            return {"error": f"Order {order_id} not found."}
        if order.status in ("OUT_FOR_DELIVERY", "DELIVERED", "CANCELLED"):
            return {"error": f"Cannot cancel order in status '{order.status}'."}
        order.status = "CANCELLED"
        session.add(order)
        session.commit()
        return {"order_id": order.id, "status": "CANCELLED"}