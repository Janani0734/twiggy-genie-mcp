Twiggy Genie — System Architecture
Overview
Twiggy Genie is an AI-assisted food-ordering application built around the Model Context Protocol (MCP). A web interface lets users discover restaurants, inspect menus, manage a cart, confirm orders, and track order progress. The application combines a FastAPI backend, a remote MCP tool server, an LLM-powered conversational agent, and PostgreSQL persistence.
Live application: https://twiggy-genie-mcp-zc93.onrender.com/  
Remote MCP endpoint: https://twiggy-genie-mcp-zc93.onrender.com/mcp  
Source code: https://github.com/Janani0734/twiggy-genie-mcp
High-level architecture
```mermaid
flowchart TD
    U[User] --> UI[Web UI — HTML / JavaScript]
    UI --> API[FastAPI application]
    API --> AGENT[Conversational agent]
    AGENT --> GEMINI[Google Gemini]
    AGENT -. fallback when configured .-> GROQ[Groq]
    AGENT --> MCP[MCP client / tool invocation]
    MCP --> TOOLS[Remote MCP server — Streamable HTTP]
    TOOLS --> DB[(PostgreSQL / Neon)]
    API --> DB
    API --> SSE[Server-Sent Events]
    SSE --> UI
```
The model interprets user requests and selects tools; the backend implements the actual commerce operations. Tool responses supply structured data for subsequent agent decisions and user-facing answers.
Components
1. Web interface
The browser-based interface provides a chat experience, restaurant and menu browsing, cart and order interactions, visible tool-call traces, and order-status updates. The interface also supports voice input through browser capabilities where available.
2. FastAPI application
The Python API serves the web application and coordinates requests among the conversational agent, MCP tools, persistence layer, and streaming endpoints. Backend source code is located in `backend/`.
3. Conversational agent
The agent uses Google's Gemini API for natural-language interpretation and tool selection, with a Groq fallback path where configured. The deployed Gemini model should be verified against the active provider configuration; a model's availability can vary by API project.
The agent can translate a request such as “Find vegetarian dinner in Mumbai under ₹300” into restaurant-search and menu-lookup tool calls. Prices, eligibility, and order state must come from application data and validated backend operations rather than unsupported model assumptions.
4. Remote MCP server
Twiggy Genie exposes eight registered MCP tools using Streamable HTTP at `/mcp`:
Tool	Responsibility
`search_restaurants`	Discover restaurants based on available search filters.
`get_menu`	Retrieve menu details for a restaurant.
`add_to_cart`	Add a selected item to the user's cart.
`view_cart`	Retrieve current cart contents and totals.
`preview_order`	Review an order before final placement.
`place_order`	Submit a confirmed order.
`track_order`	Retrieve order status.
`cancel_order`	Request cancellation of an eligible order.
The eight-tool inventory is based on the registered `@mcp.tool()` definitions in `backend/mcp_tools.py`. Any client using the remote endpoint should be configured with the appropriate authentication and transport settings supported by the deployment.
5. Data storage
PostgreSQL, hosted on Neon, provides persistent application data. Database-backed operations support the food-ordering workflow, including user-specific cart and order information. The backend is responsible for validating access to user-specific resources.
6. Real-time updates
Server-Sent Events (SSE) are used to stream applicable updates to the browser, including conversational or order-status events. SSE allows the server to push updates without requiring repeated browser polling.
Core workflows
Restaurant discovery
```mermaid
sequenceDiagram
    actor User
    participant UI as Web UI
    participant Agent as AI Agent
    participant MCP as MCP Tools
    participant DB as PostgreSQL
    User->>UI: Request food within budget and diet preferences
    UI->>Agent: Send request and context
    Agent->>MCP: search_restaurants(...)
    MCP->>DB: Query available restaurants
    DB-->>MCP: Matching records
    MCP-->>Agent: Structured results
    Agent->>MCP: get_menu(...)
    MCP-->>Agent: Menu details
    Agent-->>UI: Suggested dishes and prices
    UI-->>User: Display recommendations and tool trace
```
Cart and checkout
The user selects a dish and the agent invokes `add_to_cart`.
`view_cart` returns the current cart contents.
`preview_order` produces the order preview and any required confirmation information.
`place_order` performs the final placement step after the required confirmation.
`track_order` provides order status; `cancel_order` handles eligible cancellation requests.
The backend, not the language model, should enforce authorization, cart consistency, dietary restrictions, and confirmation requirements.
Security and reliability considerations
Authentication and authorization: Apply user identity checks to private cart and order operations. Do not expose API keys or database credentials in the public repository.
Input and tool validation: Validate arguments and enforce business rules server-side, rather than relying on model instructions alone.
Dietary and budget constraints: Apply deterministic checks where supported by the menu and item metadata. Do not assume a vegetarian dish is automatically Jain-compatible.
Order confirmation: Require the backend's supported preview/confirmation flow before final placement.
Prompt-injection resistance: Treat restaurant names, descriptions, and other external text as untrusted data, not instructions.
Provider failures: Model-provider errors or rate limits should not be mistaken for successful tool execution.
Observability: Tool traces and evaluation outputs help identify incorrect recommendations and workflow failures.
Deployment and configuration
The application is deployed on Render, with PostgreSQL hosted on Neon. Configuration is supplied through environment variables; secrets must remain outside version control. Local installation and run commands are documented in `README.md`.
Evaluation
The repository includes an evaluation runner in `evals/run_evals.py` and results in `evals/eval_results.json`. At the latest local inspection, the uncommitted results reported 40 intents, 28 successes (70%), seven constraint violations, 2.15 average tool calls, and 8,333 ms average latency. These figures describe that local results file and should not be presented as independently verified production guarantees. Re-run the benchmark and commit the corresponding result file before publishing new benchmark claims.
Repository pointers
`backend/agent.py` — conversational agent and model-provider integration.
`backend/mcp_tools.py` — registered MCP tool implementations.
`backend/main.py` — FastAPI application entry point.
`backend/static/index.html` — browser UI.
`evals/run_evals.py` — evaluation runner.
`evals/eval_results.json` — saved evaluation results.
`README.md` — project overview and setup instructions.
