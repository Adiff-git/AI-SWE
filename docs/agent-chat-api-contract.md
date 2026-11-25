# Minimal Agent Chat API contract — SWE-166 Step 1

**Status: PROPOSED / pending team approval; not implemented.** Revision:
`0.1.0-draft`. This document prepares the HTTP boundary for the existing
`ShoppingAgent`. It does not approve a rollout or change the live OpenAPI schema.

## 1. Boundary and current behavior

Customer requests follow **Frontend → Backend → AI service**. Backend owns customer
authentication, authorization, permitted conversation context, business data, and
presentation integration. AI remains an internal service and reads catalog data
through the existing HTTP integration; it never accesses Backend's database.

Preserve **`POST /api/v1/chat`**, with JSON request and response bodies. The current
route accepts only `message` and optional `session_id`, and returns HTTP 200:

```json
{
  "status": "not_implemented",
  "message": "AI shopping assistance is not implemented yet.",
  "session_id": null
}
```

It does not invoke the agent. A supplied validated session ID is echoed. Current
invalid requests receive FastAPI HTTP 422 `detail` responses. The proposed fields
below are not accepted/returned by this route yet. See [current contracts](api-contracts.md#chat--current-placeholder).

## 2. Proposed request

```json
{
  "message": "Recommend a laptop for programming",
  "session_id": null,
  "history": []
}
```

| Field | Proposed rule |
| --- | --- |
| `message` | Required string; trim outer whitespace, then require 1–4,000 characters, preserving current HTTP validation. |
| `session_id` | Optional, defaults to null; otherwise trim outer whitespace and require 1–128 characters, preserving current HTTP validation. Echo only; never generate an ID. |
| `history` | Optional JSON array, default `[]`, not null; at most 20 messages in completed alternating user/assistant pairs, beginning with user and ending with assistant. |

Unknown request fields are rejected. Each history item contains only `role`
(`user` or `assistant`) and `content` (a nonblank string). Preserve history content
without trimming or silently truncating it. Caller-supplied system/tool roles are
rejected. Example permitted history:

```json
{
  "message": "I prefer a lightweight model.",
  "session_id": "session-123",
  "history": [
    {"role": "user", "content": "I need a laptop for programming."},
    {"role": "assistant", "content": "What size and budget do you prefer?"}
  ]
}
```

Map the validated fields to `AgentTurn`. Its history defaults to an empty tuple;
the future HTTP adapter converts JSON history to the internal message sequence.
Pair ordering is checked by the current prompt builder, not by `AgentTurn` alone.
The existing agent enforces a 32,000-character assembled-context budget, including
trusted instructions and, in tool mode, schemas and tool results. Raw request size
alone cannot guarantee that the assembled context fits. No independent 4,000-character
history-item limit is proposed here; this differs from SWE-69.

**Stateless on every turn:** Backend supplies only context it is permitted to send.
AI does not load, store, append, or retrieve conversation history. Reusing a session
ID does not restore context, authenticate a caller, or confer authorization. Previous
assistant messages are context, never fresh catalog evidence. Backend history
ownership/retention and external-LLM data policy still need agreement.

## 3. Proposed generated-answer response

HTTP 200 on a successfully completed turn:

```json
{
  "answer": "General shopping advice, including the agent's catalog-verification notice.",
  "session_id": null,
  "catalog_verified": false,
  "product_ids": []
}
```

All four fields are present. No success-status enum is needed to represent the
current `AgentResult`; clarification is ordinary assistant text.

| Field | Mapping and meaning |
| --- | --- |
| `answer` | String copied from `AgentResult.answer`, preserving its verification/partial-evidence notice. No additional HTTP length bound is imposed by this draft. |
| `session_id` | String or null copied from `AgentResult.session_id`; the validated request value is echoed. |
| `catalog_verified` | Boolean copied from `AgentResult.catalog_verified`, using the exact semantics below. |
| `product_ids` | Array of unique product-level ID strings projected from qualifying request-local evidence; default `[]`, at most 20 IDs under existing tool limits. |

### Catalog verification

`catalog_verified=true` means there is at least one lookup and **every attempted
lookup in this turn** has `source=backend` and `status=ok` or `not_found`.
A successful empty search or missing product can therefore yield true and no IDs.
No lookups, fake/unavailable sources, or any failed lookup yield false.

This flag describes lookup outcomes, not certification of every generated sentence,
inventory, future price, freshness, or completeness of a search. Actual Backend
catalog data does not provide availability/observation timestamps; none are invented.

### Evidence-backed product references

The future HTTP adapter projects IDs from validated `AgentResult.catalog_evidence`:

1. Use only `source=backend`, `status=ok` results for registered `search_products`
   with `ProductSearchData`, or `get_product_details` with `ProductDetailsData`.
2. Read product IDs from those structured products, never from generated prose,
   caller messages/history, tool arguments, or error text. Empty/null data and
   `not_found` contribute no IDs. Exclude fake/unavailable/failed results.
3. Deduplicate by first occurrence in evidence order, then product order. Preserve
   validated identifiers; never substitute a variant ID. Four calls with at most
   five products each give the 20-ID bound; do not invent a five-card global cap.
4. IDs reference products found during this turn, not a ranked recommendation list
   or a guarantee that the answer mentions every referenced product. Backend owns
   authorized presentation and link construction.

Proposed partial-success policy: successful Backend evidence may still contribute
IDs when another lookup fails; `catalog_verified` stays false and the answer retains
the agent's partial-evidence notice. **This requires explicit approval (C03/C04)**
because SWE-69 instead proposes failing required lookups without partial cards.

Raw `ToolResult` objects are internal evidence, not public response payloads. This
minimal contract adds no product cards, prices, URLs, evidence envelope, warnings,
request IDs, or new fields on `AgentResult`.

## 4. Compatibility and approval decisions

Every row is **Pending**. Record team acceptance/revision before implementing the
generated-chat HTTP profile. This proposal does not establish service credentials,
headers, scopes, Backend paths, or deployed support.

| ID | Decision / recommended direction | Owner and compatibility impact |
| --- | --- | --- |
| C01 | Approve the four-field response and coordinated rollout on the existing path. | Backend + AI + Frontend consumers; replacing `status/message` with `answer/catalog_verified/product_ids` is response-breaking. Existing callers must not assume success before deployment. Relates to SWE-69 D10. |
| C02 | Approve optional caller-owned HTTP history, pairing/content rules, and current HTTP session trimming. | Backend + AI; history is currently rejected over HTTP. `AgentTurn` preserves session whitespace, while current HTTP trims it. SWE-69 instead preserves opaque IDs and proposes a per-history-item 4,000-character bound. Relates to D10/D11. |
| C03 | Approve ID-only projection, order, 20-ID bound, and partial-success references. | Backend + AI + Frontend consumers; product-versus-variant display and false verification must be interpreted correctly. No existing `AgentResult` field needs changing. Relates to D03/D08/D10. |
| C04 | Agree failure behavior before enabling outbound chat calls. | Backend + AI; recommend retaining FastAPI 422 for invalid input and mapping agent failures to safe non-200 responses, without raw exception text. Exact statuses/envelope and required-lookup policy remain unresolved. The core returns advisory text on tool failures; SWE-69 proposes HTTP 503 for required lookup failures. Relates to D12/D13. |
| C05 | Agree deployment/service access and permitted history/external-provider data policy. | Backend + platform + AI; customer auth stays in Backend. Existing public catalog reads do not establish an AI service-auth mechanism. Relates to D02/D11. |
| C06 | Agree final answer and response-size budgets. | Backend + AI; `AgentResult.answer` has no length bound. Text-only replies are capped at 8,000 characters before notices; tool replies are bounded by LLM schemas without the same explicit orchestrator length check. SWE-69's 8,000-character HTTP message cap cannot be assumed compatible after notices. Relates to D10/D13. |

The [SWE-69 draft](backend-api-contract-proposal.md#3-backend--ai-chat--proposed-future-profile)
and its JSON Schema describe a broader alternative, not this minimal profile.
Their `answered`/`needs_clarification`, `message`, cards, evidence, warnings and
request-ID examples do not validate the response above. Neither draft supersedes
the live placeholder without a recorded decision and implementation.

## 5. Implementation scope and verification

Step 1 is documentation-only: keep the live `ChatRequest`/`ChatResponse`, router,
service, `AgentTurn`/`AgentResult`, and recommendation functionality unchanged.
After agreement, a separate implementation can add the approved HTTP schemas and
request/result/error mapping, wire the existing application-owned agent, and test
the resulting behavior with deterministic LLM/Backend substitutes. Session storage
is not required or proposed.

Sources: [HTTP schemas](../src/ai_service/agent/schemas.py),
[internal models](../src/ai_service/agent/conversation.py),
[orchestrator](../src/ai_service/agent/orchestrator.py),
[history builder](../src/ai_service/agent/prompts/builder.py),
[tool DTOs](../src/ai_service/agent/tools/schemas.py), and
[implemented catalog integration](backend-catalog-integration.md).

For this documentation change, parse the JSON examples, check local links, and run
`git diff --check`. These checks do not establish live chat, Backend availability,
or model grounding quality.
