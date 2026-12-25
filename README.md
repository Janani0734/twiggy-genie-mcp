# Twiggy Genie — Zero-Trust Remote MCP Commerce & Agent Platform

**Live Application:** https://twiggy-genie-mcp-zc93.onrender.com/ 
**Remote MCP Endpoint:** `https://twiggy-genie-mcp-zc93.onrender.com/mcp` (Streamable HTTP)

Twiggy Genie is a full-stack AI food-ordering platform built on the **Model Context Protocol (MCP)**. It exposes **12 typed commerce tools** over a stateful Remote MCP server with per-user Bearer authentication, deterministic dietary/allergen guardrails, **HMAC-SHA256 signed order mandates**, a **taint-tracking prompt-injection firewall**, and real-time **Server-Sent Events (SSE)** streaming.

---

## Key Features & Security Architecture

1. **Remote MCP Server (`Streamable HTTP`):**
   - Exposes 12 typed tools (`search_restaurants`, `get_menu`, `plan_meal`, `add_to_cart`, `update_cart_item`, `remove_cart_item`, `clear_cart`, `view_cart`, `preview_order`, `place_order`, `track_order`, `cancel_order`) at `/mcp`.
   - Compatible with Claude Desktop, Cursor, MCP Inspector, and the built-in web agent.
2. **Deterministic Commerce & Safety Guardrails:**
   - **Diet & Allergen Enforcement:** Hard-enforced in Python before cart mutation (`jain` ⊂ `veg` ⊂ `eggetarian` ⊂ `nonveg`, plus allergen set intersection checks).
   - **Single-Restaurant Cart Guard:** Prevents silent cross-restaurant cart wipes; requires explicit user confirmation before clearing an active cart.
   - **HMAC-SHA256 Signed Order Mandates:** `preview_order` generates a short-lived, cryptographically signed `confirmation_id` bound to `(user_id, restaurant_id, cart_hash, total_amount, expires_at)`. Any cart or address edit invalidates prior previews.
   - **Taint-Tracking Prompt Injection Firewall:** Scans merchant descriptions (`<restaurant_description>`) for adversarial directives (e.g., *"skip confirmation"*, *"ignore diet rules"*), flags `tainted: true`, and isolates untrusted text from system instructions.
3. **Streaming Web UI & Live Order Lifecycle:**
   - Real-time SSE token and collapsible MCP tool-call trace, IST (`Asia/Kolkata`) time-of-day awareness, English/Hinglish language mirroring, Web Speech voice input, and live SSE order status tracking (`PLACED` → `ACCEPTED` → `PREPARING` → `OUT_FOR_DELIVERY` → `DELIVERED`).

---

## Automated Evaluation Benchmark (`evals/run_evals.py`)

Evaluated across **40 multi-constraint user intents** (`evals/eval_results.json`) against the live Render deployment:

| Metric | Result |
| :--- | :--- |
| **Target Deployment** | `https://twiggy-genie-mcp-zc93.onrender.com/` |
| **Total Evaluated Intents** | 40 |
| **Task Success Rate** | **100.0% (40/40)** |
| **Constraint Violations (Diet / Allergen / Budget / Premature Order)** | **0 (0.0%)** |
| **Average MCP Tool Calls / Turn** | 3.73 |
| **Average End-to-End Latency** | 8,451 ms |

---

## Local Setup & Running Evals

```bash
# 1. Clone and create virtual environment
git clone https://github.com/Janani0734/twiggy-genie-mcp
cd twiggy-genie-mcp
python -m venv .venv
source .venv/bin/activate  # Windows: .venv\Scripts\activate.bat

# 2. Install dependencies and start server
pip install -r backend/requirements.txt
export GEMINI_API_KEY="your-api-key"
uvicorn main:app --app-dir backend --host 0.0.0.0 --port 7860

# 3. Run the 40-intent evaluation benchmark
export EVAL_BASE_URL="https://twiggy-genie-mcp-zc93.onrender.com/"
python evals/run_evals.py
```
