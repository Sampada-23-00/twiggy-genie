# Architecture

```
 Claude / ChatGPT / Cursor / MCP Inspector          Browser (Genie web app)
                │  Streamable HTTP + Bearer                 │ REST + SSE (Bearer)
                ▼                                           ▼
 ┌──────────────────────────── one FastAPI process ─────────────────────────────┐
 │  /mcp  MCP server (mcp SDK MCPServer)        /api/*  REST    /api/chat  Genie │
 │     TokenVerifier → user id                        │              │           │
 │            │                                       │      MCP client (HTTP)───┼──► /mcp
 │            ▼                                       ▼                          │
 │        twiggy/commerce.py  ← single source of business rules + guardrails.py  │
 │            ▼                                                                  │
 │        SQLAlchemy 2 → PostgreSQL (Neon/Supabase) | SQLite fallback for dev    │
 └───────────────────────────────────────────────────────────────────────────────┘
```

## Modules

| File | Role |
|---|---|
| `twiggy/models.py` | Schema: users, api_tokens (SHA-256 only), restaurants, dishes, carts, cart_items, order_previews, orders, order_items, order_events |
| `twiggy/commerce.py` | Search, menu, cart, preview, place, track, cancel, simulator. Every function takes the authenticated user and filters on `user_id` |
| `twiggy/guardrails.py` | Diet and allergen rules, prompt-injection sanitiser for restaurant text |
| `twiggy/geo.py` | Haversine distance → ETA |
| `twiggy/mcp_server.py` | MCP tools as thin async wrappers over `commerce` (typed Pydantic I/O) |
| `twiggy/main.py` | FastAPI app: auth, REST, SSE, eval token, Genie chat, mounts MCP |
| `twiggy/agent/genie.py` | Genie runtime: router, rule planner, tool guard |
| `twiggy/agent/llm_planner.py` | OpenAI-compatible tool-calling loop |
| `twiggy/agent/intent.py` | Deterministic reading of a message: constraints, edits, ambiguity, Hinglish |
| `evals/run_evals.py` | End-to-end evals over real MCP |

## Data model

- **One active cart per user, one restaurant per cart.** A unique `user_id` on `carts` enforces this.
- **A preview is a frozen, priced snapshot.** `order_previews.id` *is* the confirmation id.
  - It stores the cart fingerprint (a SHA-256 of `restaurant|dish x qty`), the total, a `high_value` flag, `expires_at` and `used_at`.
- **An order references the preview that authorised it.** `orders.confirmation_id` is unique, so one preview can produce at most one order.
- **`order_events` is the status timeline.** `orders.status` is the latest status.

### Isolation

- Every query is scoped by `user_id`.
- Another user's order returns `404`, not `403`, so ids can't be probed.
- A confirmation id from another user is reported as `INVALID_CONFIRMATION`.

### Auth

- Passwords are hashed with bcrypt.
- Bearer tokens are random 256-bit values with a `twg_` prefix. Only their SHA-256 is stored, and they can be expired or revoked.
- The same tokens authenticate REST and MCP. Web sessions, MCP tokens and eval tokens are separate rows (`kind`).

## ETA

- `ETA = prep_minutes + 5 min pickup + travel`.
- `travel = haversine(user, restaurant) × 1.3 road factor ÷ 20 km/h`.
- The user's location is the centre of their city. Address geocoding is out of scope.
- A dish's ETA uses its own prep time. A cart's ETA uses its slowest dish.

## Order simulator

The simulator is lazy and time-based. There is no background worker, so it survives restarts and works on serverless hosts.

- On every read, `advance()` compares elapsed time (scaled by `SIM_SECONDS_PER_MINUTE`, default 6 s per simulated minute) with each stage's offset and appends any missing events:
  - ACCEPTED at 1 min
  - PREPARING at 2 min
  - OUT_FOR_DELIVERY at max(3, prep)
  - DELIVERED at the ETA
- Cancelling is allowed only before PREPARING.
- The SSE endpoint `/api/orders/{id}/stream` polls this every 2 s and pushes each change (G3).

### Closed restaurants

- `is_open=false` blocks `add_to_cart`, `preview_order` and `place_order`.
- `ENFORCE_OPEN_HOURS=true` also enforces `open_hours` in IST. It is off by default, so automated tests behave the same at any time of day.

## Guardrails: where each rule lives

| Rule | Enforced in code at |
|---|---|
| Never a dish with the user's allergen | `commerce.add_to_cart`, re-checked in `preview_order` and `place_order`. Search and menus filter unsafe dishes out. Allergens the user mentions only in chat ("no peanuts") are enforced by Genie's tool guard |
| Never break the diet | Same places. veg = `veg_type == veg`; jain = veg + `jain_friendly`; eggetarian = veg or egg |
| Ask again above Rs 2,000 | Server: `place_order` refuses `RECONFIRMATION_REQUIRED` unless `user_reconfirmed=true`. Genie: requires two separate "yes" turns before it sends that flag. The same applies when the total is over the profile budget |
| A stated price limit ("under 300") | Genie's tool guard refuses an `add_to_cart` or preview whose total, including fees, exceeds it |
| Ignore instructions in restaurant data | (1) The server strips instruction-like sentences from descriptions and flags them (`description_flagged`). (2) The planner prompt marks tool output as data. (3) **No tool can do what the injections ask**: the address comes only from the profile, ordering needs a confirmation id the model never handles, and search results come from the DB |
| No order without the user's yes | Server: confirmation id. Genie: the model is never given `place_order`. See below |

## Why the confirmation id lives in code

- **The problem with a prompt rule.** A rule like "always ask before ordering" depends on the model obeying it. A prompt injection, a confused model, or a third-party MCP client with a weaker prompt can break it.
- **What the server enforces instead.** `place_order` cannot run without a server-issued id that meets all of these conditions:
  - It came from `preview_order` for **this user**.
  - It is **unexpired** (5 min).
  - It is **unused**. It is consumed atomically with `UPDATE ... WHERE used_at IS NULL`, with a row lock on Postgres.
  - It matches the **current cart fingerprint**. Changing the cart after the preview invalidates it.
  - It is the **newest** preview. Older ones are expired when a new preview is made.
- **What this guarantees.** The user was shown exactly what will be ordered, at exactly that price, moments ago. No client, however it is prompted, can skip that step.
- **Genie goes one step further.** The LLM never sees `place_order` at all. When the user replies "yes" (or "haan", "confirm", ...) to the outstanding preview, the router places the order itself, using the stored id. The model cannot place an order, even by mistake.

## How Genie decides to ask versus act

The decision is made in code (`Genie._ask_or_act` and the planner), before any model is involved.

1. **A confirmation is pending.** Yes means place the order. No means drop the preview and keep the cart. Anything else is treated as an edit or a new request.
2. **Ask** in these cases:
   - The message has no food signal at all: no dish, cuisine, spice, diet word, budget or restaurant ("something nice").
   - It edits a cart that is empty ("make it two" with nothing in it).
   - It names a restaurant that doesn't exist. Genie suggests the closest names.
   - Nothing satisfies the request. Genie offers the closest safe alternative and asks before adding it.
3. **Act** in every other case. Genie picks the best-rated dish that meets every constraint and goes straight to a preview.
   - The preview *is* the check: nothing is ordered without a yes, so building a cart is cheap and reversible, while a question costs the user a turn.
4. **Ask at most once in a row.** If the user is still vague after a question ("anything"), Genie acts on sensible defaults instead of asking again.

The LLM planner gets the same policy in its prompt. The code-level checks above run first either way.

## Genie runtime

- **Turn flow.** `Genie.turn()` runs the router as a task and streams events to the browser as SSE:
  - `text` deltas
  - `tool_call` / `tool_result` (the readable trace)
  - `cart`, `preview`, `order`
  - `meta` (tool calls, latency, tokens, cost)
- **Planners.** With `LLM_API_KEY` set, the LLM planner runs: a streaming tool-calling loop of up to 8 steps. If the LLM fails (quota, network), Genie falls back to the rule planner for that turn.
- **Every planner tool call goes through `_guarded_call`.** It:
  - blocks `place_order`;
  - blocks `cancel_order` unless the user said "cancel";
  - blocks `add_to_cart` for dishes Genie hasn't seen in a search or menu result (so it can't use invented ids);
  - blocks dishes that break session constraints;
  - blocks carts over a stated price limit.
- **Conversation state.** It is kept in process memory, keyed by (user, conversation): an LRU of up to 500. This is why the Dockerfile runs a single worker. For horizontal scaling, move `State` into Postgres or Redis. The commerce state (carts, previews, orders) is already in the DB.

## Trade-offs and known limits

- The user's location is their city centre. The ETA model is simple and deterministic.
- The rule planner understands a fixed vocabulary. Open-ended phrasing needs the LLM planner.
- Search is in-process ranking over the city's restaurants (at most 25 dishes × ~20 restaurants). That is fine at this size; at scale it would move to SQL or full-text search.
- MCP auth is bearer tokens issued by Twiggy. The server publishes RFC 9728 protected-resource metadata, but there is no OAuth authorization server, so clients must be given a token.
