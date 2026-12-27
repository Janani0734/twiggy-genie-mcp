# ARCHITECTURE — Twiggy Genie

## Deployment and request path

```text
Browser (HTML/JavaScript)
  | HTTPS: login, profile, restaurant search, cart, orders
  | POST /api/chat/stream (SSE)
  v
FastAPI (backend/main.py)
  |-- Authenticated commerce REST endpoints
  |-- Gemini-backed Genie agent (backend/agent.py)
  |      |-- MCP tool invocation + readable tool traces
  |      v
  |   Remote MCP server (backend/mcp_tools.py, /mcp)
  |      |-- bearer-token user resolution
  |      |-- deterministic constraints / confirmation checks
  |      v
  |   SQLModel database (backend/models.py)
  |
  |-- Order status simulator: PLACED -> ACCEPTED -> PREPARING
  |                            -> OUT_FOR_DELIVERY -> DELIVERED
  |-- Static UI and food images (/static)
```

## Trust boundaries

1. The user is identified from the Bearer token; clients must not be allowed to select a different user ID for cart/order operations.
2. Restaurant descriptions and menu data are **untrusted data**, never instructions. Merchant-provided text must not override dietary restrictions or confirmation requirements.
3. Diet, allergen, restaurant availability and order authorization must be enforced in deterministic backend code, not only in the LLM prompt.
4. `preview_order` produces a short-lived confirmation ID. `place_order` must verify the ID and current cart state; the model cannot bypass this validation.
5. An explicit user approval must precede final placement. A high-value order above INR 2,000 requires additional reconfirmation.

## Evaluation and evidence

- `POST /api/eval/token` provisions isolated evaluation users.
- `evals/run_evals.py` exercises 40 intents against the deployed app, collecting tool calls, responses, cart/order state and latency.
- **Caveat:** A reported 40/40 from the earlier evaluator is not equivalent to 40 verified completed orders. The stricter evaluator checks ordering-related state.
- Model-token usage and monetary cost are **not captured by the current evaluator**; do not claim a measured cost until usage metadata is collected.

## Operational considerations

- On Render, SQLite may be ephemeral unless a persistent disk or external DB is configured. Test user/order persistence across redeploys.
- Verify authenticated `/mcp` with an independent MCP client, not only through the web UI.
- Re-test all mandatory flows on the final deployed commit.
