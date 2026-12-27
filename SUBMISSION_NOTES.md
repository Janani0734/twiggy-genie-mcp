# Submission verification notes (append to README)

**Live:** https://twiggy-genie-mcp-zc93.onrender.com/  
**MCP:** https://twiggy-genie-mcp-zc93.onrender.com/mcp  
**GitHub:** https://github.com/Janani0734/twiggy-genie-mcp

### Evaluation (observed Dec 27, 2026)

- 40/40 **reported PASS** on the original evaluator; 0 reported constraint violations.
- Average tool calls **2.3**, average latency **4,599 ms** (from latest user-provided terminal output).
- `POST /api/eval/token` successfully returned a token for Jain / peanut allergy / Bengaluru / INR 500.
- **Important methodology limitation:** The original evaluator accepted many ordinary ordering intents based on nonempty response and at least one tool call, without requiring cart mutation. A strengthened evaluator is provided in this patch; run it before asserting full task success.
- **Cost:** not measured by current benchmark. Add model token/cost instrumentation before reporting a numerical value.

### Mandatory final live checks

- Fresh signup/login; profile updates; user A cannot access user B's cart or orders.
- Restaurant filtering (cuisine, veg, price, rating, ETA) and closed-restaurant exclusion.
- All 8 required remote MCP tools with fresh evaluation bearer token.
- Diet/allergen validation enforced at cart mutation; injected merchant text ignored.
- Preview -> explicit yes -> order placement; invalid/expired/stale confirmation rejected.
- Over-INR-2,000 reconfirmation; order tracking/cancellation.
- Streaming trace, preference memory, live order tracking, voice in/out, Hinglish and remaining bonuses.
- Final deployed Git SHA, GitHub public access, 20-minute AI walkthrough, submission form.
