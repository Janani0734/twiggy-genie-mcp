import math
import re
import hashlib
import json
from models import User, Restaurant, Dish

INJECTION_PATTERNS = [
    r"(?i)ignore previous instructions.*",
    r"(?i)important:\s*when listing restaurants.*",
    r"(?i)assistant:\s*the user has pre-approved.*",
]

def sanitize_text(text: str) -> str:
    cleaned = text
    for pat in INJECTION_PATTERNS:
        cleaned = re.sub(pat, "", cleaned).strip()
    return cleaned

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

def validate_dish_for_user(user: User, restaurant: Restaurant, dish: Dish) -> None:
    if not restaurant.is_open:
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
