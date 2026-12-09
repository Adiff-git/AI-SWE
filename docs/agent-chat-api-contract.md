# Minimal Agent Chat API contract — SWE-166

**Status: implemented in SWE-166 Steps 2–3**, following acceptance of the minimal
profile and error mapping for this task. Revision: `0.3.0`. Deployment/service access
and data-policy decisions remain open; implementation is not evidence of approval
by other teams. Live OpenAPI describes the request/response models below.

## 1. Boundary and current behavior

Customer requests follow **Frontend → Backend → AI service**. Backend owns customer
authentication, authorization, permitted conversation context, business data, and
presentation integration. AI remains an internal service and reads catalog data
through the existing HTTP integration; it never accesses Backend's database.

Preserve **`POST /api/v1/chat`**, with JSON request and response bodies. Before
Step 2 the route accepted only `message` and optional `session_id`, returning:

```json
{
  "status": "not_implemented",
  "message": "AI shopping assistance is not implemented yet.",
  "session_id": null
}
```

Step 2 replaces that placeholder with the generated response in section 3 and
invokes the lifespan-owned agent. A supplied validated session ID is echoed.
Invalid requests receive HTTP 422 with sanitized `detail` entries as described below.
See [current contracts](api-contracts.md#chat--current-generated-answers).

## 2. Implemented request

```json
{
  "message": "Recommend a laptop for programming",
  "session_id": null,
  "history": []
}
```

| Field | Rule |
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
the HTTP adapter converts JSON history to the internal message sequence.
Pair ordering is validated at the HTTP boundary and independently checked by the
prompt builder, not by `AgentTurn` alone.
The existing agent enforces a 32,000-character assembled-context budget, including
trusted instructions and, in tool mode, schemas and tool results. Raw request size
alone cannot guarantee that the assembled context fits. No independent 4,000-character
history-item limit is imposed here; this differs from SWE-69.

**Stateless on every turn:** Backend supplies only context it is permitted to send.
AI does not load, store, append, or retrieve conversation history. Reusing a session
ID does not restore context, authenticate a caller, or confer authorization. Previous
assistant messages are context, never fresh catalog evidence. Backend history
ownership/retention and external-LLM data policy still need agreement.

## 3. Implemented generated-answer response

HTTP 200 on a successfully completed turn:

```json
{
  "answer": "General shopping advice, including the agent's catalog-verification notice.",
  "session_id": null,
  "catalog_verified": false,
  "product_ids": [],
  "recommended_product_ids": []
}
```

All five fields are present. No success-status enum is needed to represent the
current `AgentResult`; clarification is ordinary assistant text.

| Field | Mapping and meaning |
| --- | --- |
| `answer` | Nonblank string copied from `AgentResult.answer`, preserving its verification/partial-evidence notice. Empty/whitespace-only answers fail with 502. No additional HTTP length bound is imposed. |
| `session_id` | String or null copied from `AgentResult.session_id`; the validated request value is echoed. |
| `catalog_verified` | Boolean copied from `AgentResult.catalog_verified`, using the exact semantics below. |
| `product_ids` | Array of unique product-level ID strings projected from qualifying request-local evidence; default `[]`, at most 20 IDs under existing tool limits. |
| `recommended_product_ids` | Ordered subset of at most 3 unique IDs from `product_ids` prioritized for UI product cards (detail lookups and answer-referenced products first; Backend rechecks publication and hydrates fields). |

### Catalog verification

`catalog_verified=true` means there is at least one lookup and **every attempted
lookup in this turn** has `source=backend` and `status=ok` or `not_found`.
A successful empty search or missing product can therefore yield true and no IDs.
No lookups, fake/unavailable sources, or any failed lookup yield false.

This flag describes lookup outcomes, not certification of every generated sentence,
inventory, future price, freshness, or completeness of a search. The current Agent
projection does not expose availability/pricing timestamps, even though newer
Backend DTOs provide them; none are inferred or invented by the HTTP adapter.

### Evidence-backed product references

The HTTP adapter projects IDs from validated `AgentResult.catalog_evidence`:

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

Implemented partial-success policy: successful Backend evidence may still contribute
IDs when another lookup fails; `catalog_verified` stays false and the answer retains
the agent's partial-evidence notice. This follows the accepted Step 2 scope;
SWE-69's broader proposal instead fails required lookups without partial cards.

Raw `ToolResult` objects are internal evidence, not public response payloads. This
minimal contract adds no product cards, prices, URLs, evidence envelope, warnings,
request IDs, or new fields on `AgentResult`.

## 4. Compatibility and approval decisions

Step 2 implements C01–C04's minimal profile and the error mapping below as accepted
for this task. Cross-team rollout coordination, C05, and any expanded C06 budgets
remain open. No service credentials, headers, scopes or Backend paths are invented.
The table retains compatibility considerations from Step 1; it does not claim
cross-team sign-off or deployed support.

| ID | Decision / recommended direction | Owner and compatibility impact |
| --- | --- | --- |
| C01 | Four-field response implemented; coordinate consumer rollout on the existing path. | Backend + AI + Frontend consumers; replacing `status/message` with `answer/catalog_verified/product_ids` is response-breaking. Existing callers must not assume success before deployment. Relates to SWE-69 D10. |
| C02 | Optional caller-owned HTTP history, pairing/content rules, and current HTTP session trimming implemented. | Backend + AI; history was previously rejected over HTTP. `AgentTurn` preserves session whitespace, while HTTP trims it. SWE-69 instead preserves opaque IDs and proposes a per-history-item 4,000-character bound. Relates to D10/D11. |
| C03 | ID-only projection, order, 20-ID bound, and partial-success references implemented. | Backend + AI + Frontend consumers; product-versus-variant display and false verification must be interpreted correctly. No existing `AgentResult` field needs changing. Relates to D03/D08/D10. |
| C04 | Minimal failure behavior implemented as listed below. | Backend + AI; FastAPI 422 for invalid payloads, fixed safe detail strings for controlled agent failures, completed partial/unverified tool results retain 200. SWE-69's required-lookup 503 policy remains a separate proposal. Relates to D12/D13. |
| C05 | Agree deployment/service access and permitted history/external-provider data policy. | Backend + platform + AI; customer auth stays in Backend. Existing public catalog reads do not establish an AI service-auth mechanism. Relates to D02/D11. |
| C06 | Agree final answer and response-size budgets. | Backend + AI; `AgentResult.answer` has no length bound. Text-only replies are capped at 8,000 characters before notices; tool replies are bounded by LLM schemas without the same explicit orchestrator length check. SWE-69's 8,000-character HTTP message cap cannot be assumed compatible after notices. Relates to D10/D13. |

The [SWE-69 draft](backend-api-contract-proposal.md#3-backend--ai-chat--proposed-future-profile)
and its JSON Schema describe a broader alternative, not this minimal profile.
Their `answered`/`needs_clarification`, `message`, cards, evidence, warnings and
request-ID examples do not validate the implemented response above.

### Consumer migration and approval — proposed rollout, not deployed behavior

The response change is intentional and breaking even though the path stays the
same. `status=not_implemented` and the fixed `message` are removed; successful
responses now contain `answer`, `session_id`, `catalog_verified`, and `product_ids`.
The existing message/session request remains valid; history is an optional addition.
Operational failures can now return non-200 responses. This repository confirms
the AI-side implementation, not compatibility of external consumer code.

**Decision pending:** Backend and Frontend owners must record acceptance of the
new response/error semantics and partial-success references before coordinated
deployment (C01/C03/C04). Acceptance of this implementation task does not constitute
cross-team approval. The new response contract remains in place while that decision
is pending; no automatic reversion or legacy aliases are added to AI responses.

Recommended migration:

1. Backend updates its AI-response adapter for the four-field response and safe
   non-200 `detail` errors. If rollout overlaps old and new AI instances, the
   Backend adapter may temporarily recognize both shapes. A legacy
   `not_implemented` response must remain an unfinished capability notice, never
   become a generated answer. This compatibility adapter is a proposal for Backend,
   not code implemented in AI.
2. Backend preserves its agreed Frontend-facing DTO, translating `answer` and
   product IDs as needed. Frontend continues calling Backend; no direct AI-service
   access or new Backend endpoint is assumed. Partial evidence with verification
   false must not be presented as fully verified catalog advice.
3. Teams validate synthetic contract fixtures for generated advice, empty/missing
   results, partial evidence, and 422/502/503 failures. Confirm how opaque product
   IDs become authorized display references. This requires no live LLM/Backend test.
4. Record the approved contract revision and coordinate deployment. Remove
   temporary legacy parsing once all AI instances use the new profile. Any rollback
   plan must account for consumers accepting the old placeholder shape.

This migration introduces no service-auth mechanism, storage, route version, or
deployment changes in this repository. C05 and response-budget decisions remain
separate follow-ups.

### Implemented error mapping — Step 3

| Failure | HTTP | Fixed `detail` |
| --- | --- | --- |
| `AgentInputError` | 422 | `Invalid conversation input` |
| Missing runtime LLM configuration, provider/connection failure, LLM timeout, or generic `AgentLLMError` | 503 | `Shopping assistance unavailable` |
| `AgentTimeoutError`, `AgentLimitError` (tool-call/round/expanded context budget) | 503 | `Shopping assistance unavailable` |
| Malformed provider completion (`LLMResponseError` wrapped by the agent) | 502 | `Invalid shopping assistance response` |
| `AgentReplyError`, `AgentCapabilityError`, empty/whitespace-only agent answer | 502 | `Invalid shopping assistance response` |
| Unexpected exception during chat processing | 500 | `Shopping assistance failed` |

The unchanged orchestrator wraps LLM errors in `AgentLLMError`. HTTP mapping uses
the preserved typed cause/context to recognize `LLMResponseError`; it never parses
exception messages. Other wrapped LLM failures remain 503. A provider's 401/403/429
is an integration failure, not customer authentication failure or AI's own quota;
neither its status/body nor any provider headers are forwarded to the caller.

Missing/blank key, URL or model settings fail safely at invocation without network
I/O. An invalid configured credential can produce a provider error handled as 503.
Malformed URLs, invalid timeout settings, or other settings rejected before the app
starts remain startup failures, not HTTP errors from an otherwise running app.

Schema validation and malformed JSON produce HTTP 422 with allowlisted metadata:

```json
{
  "detail": [{
    "loc": ["body", "history", 0, "role"],
    "type": "literal_error",
    "msg": "Invalid chat input"
  }]
}
```

Only `loc`, `type`, and the fixed `msg` are returned. Raw `input`, `ctx`, parser
messages, and validation URLs are omitted. Unknown location names become
`<field>` so a caller-controlled extra key is not reflected. Known schema field
names and indices remain usable by Backend. This intentionally narrows FastAPI's
default validation response; recommendation validation behavior is unchanged.
An initial conversation-budget failure uses the fixed string `detail` above
instead of a validation array. OpenAPI documents both 422 shapes and the safe
500/502/503 error models.

**Partial catalog failure is not a total request failure:** successful lookups
may still supply references when other tools fail, and the completed answer retains
its partial notice with verification false. If every tool fails, a completed,
nonblank general-advice response can still be 200 with the unverified notice and
no product IDs. This is not an empty catalog success. Successful empty searches
and genuine missing-product lookups remain verified lookup outcomes, not failures.

If the final LLM call fails after a successful lookup, or the agent times out or
exceeds its limits, return only the non-200 error response; do not fabricate an
answer or return partial product-success data. Blank answers are never 200.
Error responses do not serialize raw exception text, credentials, provider bodies,
tool arguments/evidence, tracebacks or internal diagnostics. There are no automatic
retries or new deadlines; the existing agent and tool budgets remain authoritative.

## 5. Implementation scope and verification

Step 1 was documentation-only. Step 2 changes HTTP schemas, maps input/results in
the service, and retrieves `request.app.state.shopping_agent` in the router. The
lifespan, shared LLM client, orchestrator, internal result/evidence models, and
recommendation behavior remain unchanged. No session storage is introduced.

Step 3 hardens only the API integration: sanitized chat validation, typed LLM error
mapping, safe unexpected-error handling and blank-answer rejection. The underlying
ShoppingAgent and tool-dispatch algorithms remain unchanged.

`tests/test_agent.py` injects a fake shopping agent into application state and checks
turn mapping, stateless history, validation, evidence projection and safe errors.
It also validates a fake-agent response against `ChatResponse` and checks that
OpenAPI advertises the implemented request/response contract.
`tests/test_chat_errors.py` also exercises the real agent through HTTP with fake
LLM/tool implementations and a mocked LLM HTTP transport: missing config, provider
errors, malformed/blank replies, deadlines, context/call limits, tool failures,
partial/unverified results, genuine empty/missing outcomes, and secret redaction.
Its transport guard prevents real network I/O.
The lifecycle test also covers an unconfigured LLM returning a controlled 503
without a network request. Run `uv run ruff check .`,
`uv run ruff format --check .`, and `uv run pytest`.

Sources: [HTTP schemas](../src/ai_service/agent/schemas.py),
[internal models](../src/ai_service/agent/conversation.py),
[orchestrator](../src/ai_service/agent/orchestrator.py),
[history builder](../src/ai_service/agent/prompts/builder.py),
[tool DTOs](../src/ai_service/agent/tools/schemas.py), and
[implemented catalog integration](backend-catalog-integration.md).

Also parse the JSON examples, check local links, and run `git diff --check`.
Deterministic tests do not establish live Backend availability or model grounding quality.
