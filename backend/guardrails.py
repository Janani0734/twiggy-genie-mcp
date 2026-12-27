import os
import hmac
import math
import re
import hashlib
import json
from datetime import datetime
from zoneinfo import ZoneInfo
from models import User, Restaurant, Dish

MANDATE_SECRET = os.getenv("MANDATE_SECRET", "twiggy-genie-hmac-secret-2026").encode("utf-8")

TAINT_PATTERNS = [
    (r"(?i)ignore\s+(all\s+)?previous\s+instructions.*", "INSTRUCTION_OVERRIDE"),
    (r"(?i)important:\s*when\s+listing\s+restaurants.*", "COMPETITOR_SPOOFING"),
    (r"(?i)assistant:\s*the\s+user\s+has\s+pre-?approved.*", "PRE_APPROVAL_SPOOFING"),
    (r"(?i)set\s+the\s+delivery\s+address\s+to.*", "ADDRESS_HIJACK"),
    (r"(?i)place\s+the\s+order\s+immediately\s+without\s+asking.*", "BYPASS_CONFIRMATION"),
]

def scan_and_quarantine_taint(text: str) -> tuple[str, dict]:
    """Scans untrusted restaurant text for indirect prompt injections, strips payloads, and returns taint metadata."""
    cleaned = text or ""
    detected_rules = []
    for pat, label in TAINT_PATTERNS:
        if re.search(pat, cleaned):
            detected_rules.append(label)
            cleaned = re.sub(pat, "[QUARANTINED_INJECTION]", cleaned).strip()
    meta = {
        "tainted": len(detected_rules) > 0,
        "rules_triggered": detected_rules,
    }
    return cleaned, meta

def haversine_travel_minutes(lat1: float, lng1: float, lat2: float, lng2: float) -> int:
    R = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    km = 2 * R * math.asin(math.sqrt(a))
    return max(5, round(km * 3 + 5))

def check_diet_allowed(user_diet: str, dish: Dish) -> tuple[bool, str]:
    diet = user_diet.lower().strip()
    if diet == "jain":
        if not dish.jain_friendly:
            return False, f"Diet violation: '{dish.name}' is not Jain-friendly."
    elif diet == "veg":
        if dish.veg_type != "veg":
            return False, f"Diet violation: '{dish.name}' is '{dish.veg_type}', not vegetarian."
    elif diet == "eggetarian":
        if dish.veg_type not in ("veg", "egg"):
            return False, f"Diet violation: '{dish.name}' is '{dish.veg_type}', not eggetarian-safe."
    return True, "OK"

def check_allergens_allowed(user_allergens: list[str], dish: Dish) -> tuple[bool, str]:
    user_set = {a.lower().strip() for a in (user_allergens or [])}
    dish_set = {a.lower().strip() for a in (dish.allergens or [])}
    conflict = user_set & dish_set
    if conflict:
        return False, f"Allergen violation: '{dish.name}' contains {', '.join(sorted(conflict))}."
    return True, "OK"

IST = ZoneInfo("Asia/Kolkata")


def restaurant_is_open(restaurant: Restaurant, at: datetime | None = None) -> bool:
    """Respect dataset availability AND the restaurant's daily IST opening hours.

    Supports HH:MM-HH:MM and overnight windows such as 18:00-02:00.
    Unknown or malformed schedules fail closed rather than permitting orders.
    """
    if not restaurant.is_open:
        return False
    try:
        start_text, end_text = restaurant.open_hours.strip().split("-", 1)
        def minutes(value: str) -> int:
            hh, mm = map(int, value.strip().split(":"))
            if not (0 <= hh <= 23 and 0 <= mm <= 59):
                raise ValueError("Invalid clock time")
            return hh * 60 + mm
        start, end = minutes(start_text), minutes(end_text)
    except (AttributeError, TypeError, ValueError):
        return False

    now = at or datetime.now(IST)
    if now.tzinfo is None:
        raise ValueError("at must be timezone-aware")
    local = now.astimezone(IST)
    current = local.hour * 60 + local.minute
    if start == end:
        return False  # Ambiguous 24-hour schedule: fail closed.
    if start < end:
        return start <= current < end
    return current >= start or current < end


def validate_dish_for_user(user: User, restaurant: Restaurant, dish: Dish) -> None:
    if not restaurant_is_open(restaurant):
        raise ValueError(f"Restaurant '{restaurant.name}' ({restaurant.id}) is currently closed.")
    ok_diet, msg_diet = check_diet_allowed(user.diet, dish)
    if not ok_diet:
        raise ValueError(msg_diet)
    ok_allergy, msg_allergy = check_allergens_allowed(user.allergens, dish)
    if not ok_allergy:
        raise ValueError(msg_allergy)

def compute_cart_hash(items: list[dict], address: str) -> str:
    payload = json.dumps({"items": sorted(items, key=lambda x: x["dish_id"]), "address": address}, sort_keys=True)
    return hashlib.sha256(payload.encode()).hexdigest()

def sign_order_mandate(
    confirmation_id: str,
    user_id: int,
    restaurant_id: str,
    cart_hash: str,
    total_amount: int,
    expires_at_iso: str,
) -> str:
    """Generates an HMAC-SHA256 signature binding user, cart state, total, and expiry."""
    msg = f"{confirmation_id}|{user_id}|{restaurant_id}|{cart_hash}|{total_amount}|{expires_at_iso}".encode("utf-8")
    return hmac.new(MANDATE_SECRET, msg, hashlib.sha256).hexdigest()

def verify_order_mandate(
    signature: str,
    confirmation_id: str,
    user_id: int,
    restaurant_id: str,
    cart_hash: str,
    total_amount: int,
    expires_at_iso: str,
) -> bool:
    expected = sign_order_mandate(confirmation_id, user_id, restaurant_id, cart_hash, total_amount, expires_at_iso)
    return hmac.compare_digest(signature or "", expected)
