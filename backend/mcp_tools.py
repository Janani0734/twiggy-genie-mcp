import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import Request
from sqlmodel import Session, select
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

from models import (
    User, Restaurant, Dish, CartItem,
    CartSwitchRequest, OrderPreview, Order,
)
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


mcp = FastMCP(
    "Twiggy Genie MCP",
    stateless_http=True,
    streamable_http_path="/",
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[
            "twiggy-genie-mcp-zc93.onrender.com",
            "twiggy-genie-mcp-zc93.onrender.com:*",
            "127.0.0.1:*",
            "localhost:*",
        ],
    ),
)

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
    max_total_budget: Optional[int] = None,
    min_spice: Optional[int] = None,
    max_total_eta_minutes: Optional[int] = None,
    jain_only: bool = False,
) -> list[dict]:
    """Search restaurants in the user's city; jain_only=True requires an eligible dataset-marked Jain dish."""
    user = _extract_mcp_user()
    target_city = (city or user.city).strip().lower()
    print(
        "SEARCH DEBUG:",
        "user_city=", user.city,
        "requested_city=", target_city,
        "user_lat=", user.lat,
        "user_lng=", user.lng,
        flush=True,
    )

    # Meal words describe the request, not the restaurant's name or cuisine.
    # Keep meaningful terms (e.g. "paneer biryani") for actual dish matching.
    import re

    query_tokens = re.findall(r"[a-z0-9]+", (query or "").lower())
    vegetarian_requested = any(t in {"veg", "vegetarian", "veggie"} for t in query_tokens)
    meal_requested = any(t in {"dinner", "lunch"} for t in query_tokens)
    search_tokens = [
        t for t in query_tokens
        if t not in {
            "veg", "vegetarian", "veggie", "dinner", "lunch", "breakfast",
            "food", "foods", "meal", "meals", "dish", "dishes",
            "something", "order", "please", "suggest", "recommend", "me",
            "for", "a", "an", "the", "under", "within", "rupees", "rs",
        } and not t.isdigit()
    ]

    with Session(_engine) as session:
        restaurants = session.exec(select(Restaurant)).all()
        dishes_by_restaurant = {}
        for dish in session.exec(select(Dish)).all():
            dishes_by_restaurant.setdefault(dish.restaurant_id, []).append(dish)

        results = []
        needs_dish_filter = (
            max_total_budget is not None
            or min_spice is not None
            or max_total_eta_minutes is not None
            or jain_only
            or vegetarian_requested
            or meal_requested
            or bool(search_tokens)
        )

        for r in restaurants:
            if r.city.lower() != target_city:
                continue
            if only_open and not r.is_open:
                continue
            if cuisine and cuisine.lower() not in r.cuisine.lower():
                continue
            if min_rating is not None and r.rating < min_rating:
                continue

            travel_eta = haversine_travel_minutes(user.lat, user.lng, r.lat, r.lng)
            if max_eta_minutes is not None and travel_eta >= max_eta_minutes:
                continue

            eligible_dishes = []
            if needs_dish_filter:
                for dish in dishes_by_restaurant.get(r.id, []):
                    diet_ok, _ = check_diet_allowed(user.diet, dish)
                    allergy_ok, _ = check_allergens_allowed(user.allergens, dish)
                    if not diet_ok or not allergy_ok:
                        continue
                    if vegetarian_requested and str(dish.veg_type).lower() not in (
                        "veg", "vegetarian", "pure_veg", "pure veg"
                    ):
                        continue
                    if jain_only and not dish.jain_friendly:
                        continue
                    if min_spice is not None and dish.spice_level < min_spice:
                        continue
                    total_eta = dish.prep_minutes + travel_eta
                    if max_total_eta_minutes is not None and total_eta > max_total_eta_minutes:
                        continue
                    if meal_requested and any(
                        word in dish.name.lower() for word in SNACK_KEYWORDS
                    ):
                        continue
                    # Match specific food terms against the same eligible dish;
                    # restaurant name/cuisine may also provide context.
                    searchable = f"{r.name} {r.cuisine} {dish.name}".lower()
                    if search_tokens and not all(t in searchable for t in search_tokens):
                        continue
                    total_price = dish.price + _calc_delivery_fee(dish.price)
                    if max_total_budget is not None and total_price > max_total_budget:
                        continue
                    eligible_dishes.append({
                        "dish_id": dish.id,
                        "dish_name": dish.name,
                        "unit_price": dish.price,
                        "delivery_fee": _calc_delivery_fee(dish.price),
                        "total_with_fee": total_price,
                        "total_eta_minutes": total_eta,
                    })
                if not eligible_dishes:
                    continue

            clean_desc, taint_meta = scan_and_quarantine_taint(r.description)
            result = {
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
            }
            if needs_dish_filter:
                eligible_dishes.sort(key=lambda d: (d["total_with_fee"], d["total_eta_minutes"]))
                result["matching_dish_count"] = len(eligible_dishes)
                result["matching_dishes"] = eligible_dishes[:3]
            results.append(result)

        results.sort(
            key=lambda x: (
                -x.get("matching_dish_count", 0),
                -x["rating"],
                x["estimated_travel_minutes"],
            )
        )
        return results[:15]


@mcp.tool()
def get_menu(
    restaurant_id: str,
    max_price: Optional[int] = None,
    min_spice: Optional[int] = None,
    max_spice: Optional[int] = None,
    max_total_eta_minutes: Optional[int] = None,
    respect_profile_constraints: bool = True,
    jain_only: bool = False,
) -> dict:
    """Get dishes for a restaurant with total ETA (prep + travel) and automatic diet/allergen safety filtering."""
    user = _extract_mcp_user()

    with Session(_engine) as session:
        rest = session.get(Restaurant, restaurant_id)
        if not rest:
            return {"error": f"Restaurant {restaurant_id} not found."}

        travel_mins = haversine_travel_minutes(
            user.lat, user.lng, rest.lat, rest.lng
        )
        dishes = session.exec(
            select(Dish).where(Dish.restaurant_id == restaurant_id)
        ).all()

        menu_items = []
        for d in dishes:
            total_eta = d.prep_minutes + travel_mins

            ok_diet, _ = check_diet_allowed(user.diet, d)
            ok_allergy, _ = check_allergens_allowed(user.allergens, d)

            if respect_profile_constraints and (not ok_diet or not ok_allergy):
                continue
            if jain_only and not d.jain_friendly:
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
NON_MEAL_CUISINES = (
    "dessert", "bakery", "beverage", "ice cream", "mithai", "sweet",
)
SNACK_KEYWORDS = (
    "vada", "dabeli", "samosa", "pakora", "chaat", "idli", "poha", "upma",
    "sandwich", "cake", "ice cream", "rasmalai", "gulab jamun", "kheer",
    "tea", "coffee", "juice",
)


def _calc_delivery_fee(subtotal: int) -> int:
    return 0 if subtotal >= 500 else DELIVERY_FEE_FLAT


def as_utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def plan_meal(
    max_budget: Optional[int] = None,
    max_eta_minutes: Optional[int] = None,
    min_spice: Optional[int] = None,
    max_spice: Optional[int] = None,
    spicy_only: bool = False,
    cuisine: Optional[str] = None,
    jain_only: bool = False,
    meal_type: Optional[str] = None,
    num_items: int = 1,
) -> list[dict]:
    """Read-only constraint solver: finds top diet-safe, allergen-free, deduplicated dishes matching budget (incl. fee), ETA, spice, and meal type."""
    user = _extract_mcp_user()
    budget_cap = max_budget if max_budget is not None else user.budget
    effective_min_spice = max(min_spice or 0, 3) if spicy_only else min_spice

    if num_items < 1:
        num_items = 1

    with Session(_engine) as session:
        in_cart_ids = {
            ci.dish_id
            for ci in session.exec(
                select(CartItem).where(CartItem.user_id == user.id)
            ).all()
        }

        restaurants = {}
        for r in session.exec(select(Restaurant)).all():
            if r.city.lower() != user.city.lower() or not r.is_open:
                continue
            if cuisine and cuisine.lower() not in r.cuisine.lower():
                continue
            if meal_type in ("dinner", "lunch") and any(
                k in r.cuisine.lower() for k in NON_MEAL_CUISINES
            ):
                continue
            restaurants[r.id] = r

        dishes = session.exec(select(Dish)).all()
        raw_candidates = []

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

            travel = haversine_travel_minutes(
                user.lat, user.lng, rest.lat, rest.lng
            )
            total_eta = d.prep_minutes + travel

            if max_eta_minutes is not None and total_eta > max_eta_minutes:
                continue
            if effective_min_spice is not None and d.spice_level < effective_min_spice:
                continue
            if max_spice is not None and d.spice_level > max_spice:
                continue
            if meal_type in ("dinner", "lunch") and any(
                kw in d.name.lower() for kw in SNACK_KEYWORDS
            ):
                continue

            subtotal = d.price * num_items
            fee = _calc_delivery_fee(subtotal)
            grand_total = subtotal + fee

            if grand_total > budget_cap:
                continue

            raw_candidates.append({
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
            })

        raw_candidates.sort(
            key=lambda x: (
                -x["rating"],
                x["total_eta_minutes"],
                x["total_with_fee"],
            )
        )

        deduped = []
        seen_names = set()

        for c in raw_candidates:
            key = (c["restaurant_id"], c["dish_name"].strip().lower())
            if key in seen_names:
                continue

            seen_names.add(key)
            deduped.append(c)

        if not deduped:
            return [{
                "no_matches": True,
                "message": (
                    "No open, diet-safe, allergen-free dishes matched "
                    "all requested filters (cuisine, budget, ETA, spice)."
                ),
            }]

        return deduped[:6]

@mcp.tool()
def view_cart() -> dict:
    """Return the current user's cart with totals and ETA."""
    user = _extract_mcp_user()

    with Session(_engine) as session:
        cart_items = session.exec(
            select(CartItem).where(CartItem.user_id == user.id)
        ).all()

        if not cart_items:
            return {
                "items": [],
                "restaurant_id": None,
                "subtotal": 0,
                "delivery_fee": 0,
                "total_amount": 0,
                "eta_minutes": 0,
                "within_user_budget": True,
            }

        items = []
        subtotal = 0
        max_eta = 0
        restaurant_id = None

        for ci in cart_items:
            dish = session.get(Dish, ci.dish_id)
            if not dish:
                continue

            rest = session.get(Restaurant, dish.restaurant_id)
            if not rest:
                continue

            travel = haversine_travel_minutes(
                user.lat, user.lng, rest.lat, rest.lng
            )
            eta = dish.prep_minutes + travel
            line_total = dish.price * ci.quantity

            subtotal += line_total
            max_eta = max(max_eta, eta)
            restaurant_id = rest.id

            items.append({
                "dish_id": dish.id,
                "dish_name": dish.name,
                "restaurant_id": rest.id,
                "restaurant_name": rest.name,
                "quantity": ci.quantity,
                "unit_price": dish.price,
                "line_total": line_total,
                "veg_type": dish.veg_type,
                "jain_friendly": dish.jain_friendly,
                "allergens": dish.allergens,
                "spice_level": dish.spice_level,
                "eta_minutes": eta,
            })

        fee = _calc_delivery_fee(subtotal)
        total = subtotal + fee

        return {
            "items": items,
            "restaurant_id": restaurant_id,
            "subtotal": subtotal,
            "delivery_fee": fee,
            "total_amount": total,
            "eta_minutes": max_eta,
            "within_user_budget": total <= user.budget,
        }


def clear_cart() -> dict:
    """Clear all items from the user's cart after the user explicitly confirms switching restaurants."""
    user = _extract_mcp_user()

    with Session(_engine) as session:
        for item in session.exec(
            select(CartItem).where(CartItem.user_id == user.id)
        ).all():
            session.delete(item)
        session.commit()

    return view_cart()


@mcp.tool()
def add_to_cart(
    dish_id: str,
    quantity: int = 1,
    require_jain: bool = False,
) -> dict:
    """Add a dish to the user's cart. Enforces diet, Jain-override, allergen, open-restaurant, and single-restaurant cart guardrails in code."""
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

        if require_jain and not dish.jain_friendly:
            return {
                "error": f"Diet violation: '{dish.name}' is not Jain-friendly.",
                "blocked_by_guardrail": True,
            }

        try:
            validate_dish_for_user(user, rest, dish)
        except ValueError as e:
            return {"error": str(e), "blocked_by_guardrail": True}

        existing_items = session.exec(
            select(CartItem).where(CartItem.user_id == user.id)
        ).all()

        if existing_items:
            first_dish = session.get(Dish, existing_items[0].dish_id)
            if first_dish and first_dish.restaurant_id != dish.restaurant_id:
                current_rest = session.get(
                    Restaurant, first_dish.restaurant_id
                )
                return {
                    "needs_cart_switch_confirmation": True,
                    "current_restaurant_id": current_rest.id,
                    "current_restaurant_name": current_rest.name,
                    "new_restaurant_id": rest.id,
                    "new_restaurant_name": rest.name,
                    "message": (
                        f"Cart already has items from {current_rest.name}. "
                        "Ask the user before clearing the cart and switching."
                    ),
                }

        item = session.exec(
            select(CartItem).where(
                CartItem.user_id == user.id,
                CartItem.dish_id == dish.id,
            )
        ).first()

        if item:
            item.quantity += quantity
            session.add(item)
        else:
            session.add(
               CartItem(
                user_id=user.id,
                restaurant_id=rest.id,
                dish_id=dish.id,
                quantity=quantity,
               )
            )

        session.commit()

    return view_cart()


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
            if not d:
                return {"error": f"Dish {item['dish_id']} not found."}
            try:
                validate_dish_for_user(user, rest, d)
            except ValueError as e:
                return {"error": str(e), "blocked_by_guardrail": True}

        cart_hash = compute_cart_hash(cart["items"], user.address)
        conf_id = f"CONF-{uuid.uuid4().hex[:10].upper()}"
        exp_dt = datetime.now(timezone.utc) + timedelta(minutes=5)

        sig = sign_order_mandate(
            conf_id,
            user.id,
            rest.id,
            cart_hash,
            cart["total_amount"],
            exp_dt.isoformat(),
        )

        preview = OrderPreview(
            confirmation_id=conf_id,
            signature=sig,
            user_id=user.id,
            restaurant_id=rest.id,
            cart_hash=cart_hash,
            total_amount=cart["total_amount"],
            eta_minutes=cart["eta_minutes"],
            requires_high_value_ack=(cart["total_amount"] > 2000),
            expires_at=exp_dt,
        )

        session.add(preview)
        session.commit()

        effective_diet = (
            "jain"
            if all(i["jain_friendly"] for i in cart["items"])
            else user.diet
        )

        warning_msg = (
            "Order exceeds ₹2,000. Explicitly ask the user to confirm this high-value order before calling place_order with high_value_confirmed=True."
            if cart["total_amount"] > 2000
            else "Show this summary to the user and wait for explicit approval before calling place_order."
        )

        return {
            "confirmation_id": conf_id,
            "mandate_signature": sig[:16] + "...",
            "restaurant_name": rest.name,
            "items": cart["items"],
            "subtotal": cart["subtotal"],
            "delivery_fee": cart["delivery_fee"],
            "total_amount": cart["total_amount"],
            "within_user_budget": cart["within_user_budget"],
            "effective_diet": effective_diet,
            "eta_minutes": cart["eta_minutes"],
            "delivery_address": user.address,
            "requires_high_value_confirmation": cart["total_amount"] > 2000,
            "warning": warning_msg,
        }


@mcp.tool()
def place_order(
    confirmation_id: str,
    high_value_confirmed: bool = False,
) -> dict:
    """Place an order using a valid, unexpired, HMAC-signed confirmation_id from preview_order."""
    user = _extract_mcp_user()

    if not confirmation_id:
        return {
            "error": "confirmation_id is required. Call preview_order first."
        }

    cart = view_cart()
    if not cart["items"]:
        return {"error": "Cart is empty."}

    with Session(_engine) as session:
        preview = session.get(OrderPreview, confirmation_id)

        if not preview or preview.user_id != user.id:
            return {"error": "Invalid confirmation_id."}

        exp_aware = as_utc(preview.expires_at)

        if not verify_order_mandate(
            preview.signature,
            preview.confirmation_id,
            user.id,
            preview.restaurant_id,
            preview.cart_hash,
            preview.total_amount,
            exp_aware.isoformat(),
        ):
            return {
                "error": "Cryptographic mandate signature verification failed."
            }

        if preview.used:
            return {"error": "confirmation_id has already been used."}

        if datetime.now(timezone.utc) > exp_aware:
            return {
                "error": "confirmation_id has expired. Call preview_order again."
            }

        if preview.cart_hash != compute_cart_hash(
            cart["items"], user.address
        ):
            return {
                "error": "Cart or address changed after preview_order. Call preview_order again."
            }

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

        for ci in session.exec(
            select(CartItem).where(CartItem.user_id == user.id)
        ).all():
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
            return {
                "error": f"Cannot cancel order in status '{order.status}'."
            }

        order.status = "CANCELLED"
        session.add(order)
        session.commit()

        return {"order_id": order.id, "status": "CANCELLED"}