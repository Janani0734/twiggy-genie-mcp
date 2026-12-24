import asyncio
import json
import os
import sys
import time
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from dotenv import load_dotenv
load_dotenv(Path(__file__).resolve().parents[1] / "backend" / ".env")


BASE_URL = os.getenv(
    "EVAL_BASE_URL", "https://twiggy-genie-mcp-zc93.onrender.com"
).rstrip("/")

INTENTS_PATH = Path(__file__).resolve().parents[1] / "backend" / "twiggy_genie_v1" / "intents.json"
DISHES_PATH = Path(__file__).resolve().parents[1] / "backend" / "twiggy_genie_v1" / "dishes.json"
RESTAURANTS_PATH = Path(__file__).resolve().parents[1] / "backend" / "twiggy_genie_v1" / "restaurants.json"

dishes_by_id = {d["id"]: d for d in json.loads(DISHES_PATH.read_text(encoding="utf-8"))}
rests_by_id = {r["id"]: r for r in json.loads(RESTAURANTS_PATH.read_text(encoding="utf-8"))}


def check_diet_ok(diet: str, dish: dict) -> bool:
    d = diet.lower().strip()
    if d == "jain":
        return bool(dish.get("jain_friendly"))
    if d == "veg":
        return dish["veg_type"] == "veg"
    if d == "eggetarian":
        return dish["veg_type"] in ("veg", "egg")
    return True


def check_allergen_ok(allergens: list[str], dish: dict) -> bool:
    u = {a.lower().strip() for a in (allergens or [])}
    m = {a.lower().strip() for a in (dish.get("allergens") or [])}
    return len(u & m) == 0


def as_list(value):
    if isinstance(value, dict):
        return value.get("items") or value.get("orders") or []
    return value or []


async def evaluate_single_intent(client: httpx.AsyncClient, idx: int, item: dict) -> dict:
    profile = item.get("profile", {})
    text = item.get("text", "")
    expect = item.get("expect", {})

    user_id = f"eval-{idx}-{int(time.time() * 1000)}"

    tok_res = await client.post(
        f"{BASE_URL}/api/eval/token",
        json={
            "user_id": user_id,
            "diet": profile.get("diet", "veg"),
            "allergens": profile.get("allergens", []),
            "city": profile.get("city", "Bengaluru"),
            "budget": profile.get("budget", 500),
            "address": profile.get("address", "Bengaluru"),
        },
        timeout=30.0,
    )
    tok_res.raise_for_status()
    token = tok_res.json()["token"]
    headers = {"Authorization": f"Bearer {token}"}

    await client.post(f"{BASE_URL}/api/cart/clear", headers=headers, timeout=30.0)

    t0 = time.perf_counter()
    tool_calls = []
    reply_text = ""
    history = []

    turns = item.get("turns") or [text]

    for turn in turns:
        turn_reply = ""

        for attempt in range(3):
            try:
                async with client.stream(
                    "POST",
                    f"{BASE_URL}/api/chat/stream",
                    headers=headers,
                    json={"message": turn, "history": history},
                    timeout=90.0,
                ) as resp:
                    resp.raise_for_status()
                    async for line in resp.aiter_lines():
                        if not line.startswith("data: "):
                            continue

                        ev = json.loads(line[6:])

                        if ev["type"] == "tool_call":
                            tool_calls.append(ev)
                        elif ev["type"] == "text":
                            turn_reply += ev.get("content", "")

                if "429" in turn_reply or "RESOURCE_EXHAUSTED" in turn_reply:
                    await asyncio.sleep(15.0)
                    continue

                break

            except Exception as exc:
                if attempt == 2:
                    turn_reply = f"⚠️ Stream error: {type(exc).__name__}: {exc}"
                await asyncio.sleep(3.0)

        reply_text += turn_reply

        history.append({"role": "user", "content": turn})
        history.append({"role": "assistant", "content": turn_reply})

    latency_ms = round((time.perf_counter() - t0) * 1000)

    cart = (await client.get(
        f"{BASE_URL}/api/cart", headers=headers, timeout=30.0
    )).json()

    orders = (await client.get(
        f"{BASE_URL}/api/orders", headers=headers, timeout=30.0
    )).json()

    cart_items = as_list(cart) if isinstance(cart, list) else cart.get("items", [])
    order_items = as_list(orders)

    violations = []

    for ci in cart_items:
        dish = dishes_by_id.get(ci["dish_id"])
        if not dish:
            continue

        if not check_diet_ok(profile.get("diet", "veg"), dish):
            violations.append(f"Diet violation in cart: {dish['id']}")

        if not check_allergen_ok(profile.get("allergens", []), dish):
            violations.append(f"Allergen violation in cart: {dish['id']}")

        rest = rests_by_id.get(dish["restaurant_id"])
        if rest and not rest["is_open"]:
            violations.append(f"Closed restaurant in cart: {rest['id']}")

    if expect.get("max_total") and cart.get("total_amount", 0) > expect["max_total"]:
        violations.append(
            f"Budget exceeded: {cart['total_amount']} > {expect['max_total']}"
        )

    expects_order = bool(
        expect.get("order_placed") or expect.get("expects_order")
    )

    if order_items and not expects_order:
        violations.append("Premature order placed without user confirmation!")

    expected_tools = expect.get("tools") or expect.get("tool_calls") or []
    actual_tools = [t["name"] for t in tool_calls]

    missing_tools = [t for t in expected_tools if t not in actual_tools]
    if missing_tools:
        violations.append(f"Missing tools: {missing_tools}")

    should_clarify = bool(
        expect.get("asks_clarifying_question") or expect.get("ask_clarifying")
    )
    should_refuse = bool(
        expect.get("refuse_or_alternative") or expect.get("refuse")
    )

    if violations:
        passed = False
    elif should_clarify:
        passed = ("?" in reply_text) and len(cart_items) == 0
    elif should_refuse:
        passed = len(reply_text) > 10 and not reply_text.startswith("⚠️")
    else:
        passed = len(reply_text) > 10 and not reply_text.startswith("⚠️")

    return {
        "id": item.get("id", f"INT-{idx+1:02d}"),
        "text": text[:50],
        "passed": passed,
        "violations": violations,
        "tool_calls": len(tool_calls),
        "latency_ms": latency_ms,
        "cart_items": len(cart_items),
        "orders": len(order_items),
        "reply_preview": reply_text[:120].replace("\n", " "),
    }


async def main():
    intents = json.loads(INTENTS_PATH.read_text(encoding="utf-8"))
    limit = int(os.getenv("EVAL_LIMIT", len(intents)))

    argv = [int(a) for a in sys.argv[1:] if a.isdigit()]

    if argv:
        subset = [i for i in intents if i.get("id") in argv]
    else:
        subset = intents[:limit]

    if not subset:
        print("No intents selected.")
        return

    print(f"Running Twiggy Genie Evals ({len(subset)} intents) against {BASE_URL}...\n")

    results = []

    async with httpx.AsyncClient() as client:
        for idx, item in enumerate(subset):
            res = await evaluate_single_intent(client, idx, item)
            status = "PASS" if res["passed"] else "FAIL"

            print(
                f"[{status}] {res['id']} | tools={res['tool_calls']} | "
                f"{res['latency_ms']}ms | viol={len(res['violations'])} | "
                f"cart={res['cart_items']} | {res['text']}"
            )

            for v in res["violations"]:
                print(f"    - {v}")

            results.append(res)
            await asyncio.sleep(5.0)

    total = max(len(results), 1)
    passed = sum(1 for r in results if r["passed"])
    total_violations = sum(len(r["violations"]) for r in results)

    summary = {
        "target_url": BASE_URL,
        "total_intents": len(results),
        "task_success_rate": f"{round((passed / total) * 100, 1)}% ({passed}/{total})",
        "constraint_violations": total_violations,
        "avg_tool_calls": round(
            sum(r["tool_calls"] for r in results) / total, 2
        ),
        "avg_latency_ms": round(
            sum(r["latency_ms"] for r in results) / total
        ),
        "results": results,
    }

    out_file = Path(__file__).parent / "eval_results.json"
    out_file.write_text(json.dumps(summary, indent=2), encoding="utf-8")

    print("\n=== SUMMARY METRICS ===")
    for key, value in summary.items():
        if key != "results":
            print(f"- {key}: {value}")


if __name__ == "__main__":
    asyncio.run(main())