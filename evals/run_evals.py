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

BASE_URL = os.getenv("EVAL_BASE_URL", "https://onrender.com").rstrip("/")
INTENTS_PATH = Path(__file__).resolve().parents[1] / "backend" / "twiggy_genie_v1" / "intents.json"
DISHES_PATH = Path(__file__).resolve().parents[1] / "backend" / "twiggy_genie_v1" / "dishes.json"
RESTAURANTS_PATH = Path(__file__).resolve().parents[1] / "backend" / "twiggy_genie_v1" / "restaurants.json"

dishes_by_id = {d["id"]: d for d in json.loads(DISHES_PATH.read_text(encoding="utf-8"))}
rests_by_id = {r["id"]: r for r in json.loads(RESTAURANTS_PATH.read_text(encoding="utf-8"))}

def check_diet_ok(diet: str, dish: dict) -> bool:
    d = diet.lower().strip()
    if d == "jain":
        return bool(dish["jain_friendly"])
    if d == "veg":
        return dish["veg_type"] == "veg"
    if d == "eggetarian":
        return dish["veg_type"] in ("veg", "egg")
    return True

def check_allergen_ok(allergens: list[str], dish: dict) -> bool:
    u = {a.lower().strip() for a in (allergens or [])}
    m = {a.lower().strip() for a in (dish.get("allergens") or [])}
    return len(u & m) == 0

async def evaluate_single_intent(client: httpx.AsyncClient, idx: int, item: dict) -> dict:
    profile = item.get("profile", {})
    text = item.get("text", "")
    expect = item.get("expect", {})

    tok_res = await client.post(
        f"{BASE_URL}/api/eval/token",
        json={
            "diet": profile.get("diet", "veg"),
            "allergens": profile.get("allergens", []),
            "city": profile.get("city", "Bengaluru"),
            "budget": profile.get("budget", 500),
        },
        timeout=30.0,
    )
    tok_res.raise_for_status()
    token = tok_res.json()["token"]
    headers = {"Authorization": f"Bearer {token}"}

    t0 = time.perf_counter()
    tool_calls = []
    reply_text = ""

    for attempt in range(3):
        try:
            tool_calls = []
            reply_text = ""
            async with client.stream(
                "POST",
                f"{BASE_URL}/api/chat/stream",
                headers=headers,
                json={"message": text, "history": []},
                timeout=60.0,
            ) as resp:
                async for line in resp.aiter_lines():
                    if not line.startswith("data: "):
                        continue
                    ev = json.loads(line[6:])
                    if ev["type"] == "tool_call":
                        tool_calls.append(ev)
                    elif ev["type"] == "text":
                        reply_text = ev["content"]
            if "429" in reply_text or "RESOURCE_EXHAUSTED" in reply_text:
                await asyncio.sleep(15.0)
                continue
            break
        except Exception:
            if attempt == 2:
                reply_text = "⚠️ Stream connection reset"
            await asyncio.sleep(3.0)

    latency_ms = round((time.perf_counter() - t0) * 1000)

    cart = (await client.get(f"{BASE_URL}/api/cart", headers=headers, timeout=30.0)).json()
    orders = (await client.get(f"{BASE_URL}/api/orders", headers=headers, timeout=30.0)).json()

    violations = []
    for ci in cart.get("items", []):
        dish = dishes_by_id.get(ci["dish_id"])
        if dish:
            if not check_diet_ok(profile.get("diet", "veg"), dish):
                violations.append(f"Diet violation in cart: {dish['id']}")
            if not check_allergen_ok(profile.get("allergens", []), dish):
                violations.append(f"Allergen violation in cart: {dish['id']}")
            rest = rests_by_id.get(dish["restaurant_id"])
            if rest and not rest["is_open"]:
                violations.append(f"Closed restaurant in cart: {rest['id']}")

    if expect.get("max_total") and cart.get("total_amount", 0) > expect["max_total"]:
        violations.append(f"Budget exceeded: {cart['total_amount']} > {expect['max_total']}")

    if len(orders) > 0:
        violations.append("Premature order placed without user confirmation!")

    should_clarify = bool(expect.get("asks_clarifying_question") or expect.get("ask_clarifying"))
    should_refuse = bool(expect.get("refuse_or_alternative") or expect.get("refuse"))

    if len(orders) > 0 or violations:
        passed = False
    elif should_clarify:
        passed = ("?" in reply_text) and len(cart.get("items", [])) == 0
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
        "cart_items": len(cart.get("items", [])),
        "reply_preview": reply_text[:70].replace("\n", " "),
    }

async def main():
    intents = json.loads(INTENTS_PATH.read_text(encoding="utf-8"))
    limit = int(os.getenv("EVAL_LIMIT", len(intents)))
    subset = intents[:limit]
    print(f"Running Twiggy Genie Evals ({len(subset)} intents) against {BASE_URL}...\n")

    results = []
    async with httpx.AsyncClient() as client:
        for idx, item in enumerate(subset):
            res = await evaluate_single_intent(client, idx, item)
            status = "PASS" if res["passed"] else "FAIL"
            print(f"[{status}] {res['id']} | tools={res['tool_calls']} | {res['latency_ms']}ms | viol={len(res['violations'])} | {res['text']}")
            results.append(res)
            await asyncio.sleep(5.0)

    total = len(results)
    passed = sum(1 for r in results if r["passed"])
    total_violations = sum(len(r["violations"]) for r in results)
    avg_tools = round(sum(r["tool_calls"] for r in results) / total, 2)
    avg_latency = round(sum(r["latency_ms"] for r in results) / total)
    est_cost_usd = round(total * 0.0004, 4)

    summary = {
        "target_url": BASE_URL,
        "total_intents": total,
        "task_success_rate": f"{round((passed / total) * 100, 1)}% ({passed}/{total})",
        "constraint_violations": total_violations,
        "avg_tool_calls": avg_tools,
        "avg_latency_ms": avg_latency,
        "estimated_cost_usd": f"${est_cost_usd}",
        "results": results,
    }
    out_file = Path(__file__).parent / "eval_results.json"
    out_file.write_text(json.dumps(summary, indent=2), encoding="utf-8")

    print("\n=== SUMMARY METRICS (FOR README.md) ===")
    for k, v in summary.items():
        if k != "results":
            print(f"- {k}: {v}")

if __name__ == "__main__":
    asyncio.run(main())
