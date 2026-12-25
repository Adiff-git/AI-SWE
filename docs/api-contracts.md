# API contracts — CURRENT behavior and proposed integration

> Recommendation update: protected hybrid inference and its security/contract are
> documented in [recommendation.md](recommendation.md). Earlier recommendation design
> statements below describe the legacy placeholder/proposal and are superseded for the MVP.
> SWE-166's generated chat contract is documented in the chat section below.

The routes and payloads labeled **CURRENT** below are implemented.
SWE-166 connects generated chat to the existing agent. SWE-165 implements
[public Backend catalog integration](backend-catalog-integration.md) in the internal
agent. The future internal Backend API/chat profile remains **PROPOSED**. See the review-ready
[SWE-69 Agent–Backend Integration Contract](backend-api-contract-proposal.md), its
[draft schema](schemas/backend-api-contract-proposal.schema.json), and the
[Decision Needed From Backend Team table](backend-api-contract-proposal.md#8-decision-needed-from-backend-team).
Creating this proposal does not enable live Backend access or replace CURRENT APIs.

All current routes use JSON. Interactive schema documentation is at `/docs`,
with the generated contract at `/openapi.json`.

## Health — CURRENT

`GET /api/v1/health` returns HTTP 200:

```json
{"status": "ok"}
```

This checks application liveness only, with no external dependency checks.

## Recommendations — CURRENT placeholder

`POST /api/v1/recommendations`

```json
{"user_id": "123", "limit": 10}
```

- `user_id`: required opaque string, 1–128 characters after trimming whitespace.
- `limit`: optional strict integer, default 10, range 1–100.
- Unknown fields are rejected. Backend must authorize the user ID before calling.

Current HTTP 200 response:

```json
{"product_ids": [], "status": "not_implemented"}
```

An empty array here means the feature is unfinished, not that a recommendation
algorithm found no matches. No personalization or user existence check runs.

Proposed future result data:

```json
{"product_ids": ["product_101", "product_205"]}
```

Real identifiers, ordering/ranking, eligibility (stock/promotions), response
status fields, cold-start behavior and failure semantics require team agreement.
The current literal status schema must change when actual functionality is added.

## Chat — CURRENT generated answers

See the [SWE-166 minimal chat contract](agent-chat-api-contract.md) for evidence
projection rules, compatibility changes, and remaining deployment decisions.

`POST /api/v1/chat`

```json
{"message": "Recommend a laptop for programming", "session_id": null, "history": []}
```

- `message`: required string, 1–4000 characters after trimming whitespace.
- `session_id`: optional, defaults to null; if provided as a string, 1–128
  characters after trimming whitespace.
- Unknown fields are rejected.
- `history`: optional array, default `[]`, at most 20 messages in completed
  alternating user/assistant pairs. Nonblank content is preserved; system/tool
  roles and unknown history fields are rejected. Backend supplies permitted context
  again on every request; session IDs do not retrieve context.

Current HTTP 200 response:

```json
{
  "answer": "Generated advice with the agent's catalog-verification notice.",
  "session_id": null,
  "catalog_verified": false,
  "product_ids": [],
  "recommended_product_ids": [],
  "pending_actions": [],
  "quick_replies": []
}
```

The route awaits the lifespan-owned `ShoppingAgent`; no extra LLM client is created.
A supplied session ID is echoed only: no session is created, authenticated, loaded
or stored. `answer` preserves the agent's notice. `catalog_verified` describes
request-local lookup outcomes, not certification of all generated prose or stock.
IDs come only from successful validated Backend product evidence, deduplicated in
evidence order. `recommended_product_ids` selects up to 3 prioritized unique IDs
from `product_ids` (preferring detail lookups and products mentioned in `answer`).
Partial successful evidence can yield IDs with verification false.
Empty/missing successful lookups can yield verification true with no IDs.

`pending_actions` (≤3) lists confirmation-gated proposals (`ADD_TO_CART`,
`APPLY_VOUCHER`, `PLACE_ORDER`) with `requires_confirmation: true`, `summary` and a
Backend-shaped `payload`; the AI never mutates cart/order/payment itself.
A `PLACE_ORDER` payload is `{items: [{productVariantId, quantity}], addressId|null (default
address), paymentMethodId|null, paymentMethodCode: "COD"|"VNPAY"|null, pointsToUse, note,
voucher?: {walletEntitlementId}|{code}, autoExecute}`. Empty `items` means "the currently
selected cart lines". `autoExecute: true` is a *request* to the UI to place the order without a
further click and is only emitted for COD orders with items when the customer's own latest
message (or previous turn) asked to order right away (`explicit_order_intent`); the UI must
still re-check the resolved payment method before acting.
`quick_replies` (≤4, ≤80 chars) are extracted from a trailing
`Gợi ý chọn nhanh: A | B | C` line for UI chips. Customer-scoped tools receive the
caller's `Authorization` header forwarded by Backend.

`POST /api/v1/chat/stream` (and `/api/v1/assistant/chat/stream`) accepts the same
`ChatRequest` body and `Authorization` header and streams `text/event-stream` frames:
progressive `event: delta` (`{"delta": "..."}`) chunks followed by a final
`event: done` carrying the full validated `ChatResponse` JSON (or `event: error` if an
upstream failure occurs mid-stream). Pre-flight validation/LLM failures preserve the
same `422`/`502`/`503` JSON status codes as `POST /api/v1/chat`.

SWE-68 adds internal read-only `search_products` and `get_product_details` tool
definitions and a bounded tool-calling loop. These are not new HTTP routes.
The no-provider default source is unavailable; test sources can be
explicitly fake. SWE-165 adds Backend provenance and implements mappings for actual
public catalog endpoints, including exact VND, UUIDs, numbered pages and variants.
See [tool interfaces](tools.md) and [implemented integration](backend-catalog-integration.md).
The broader SWE-69 internal API/chat profile is not implemented by this adapter.

## Validation and error boundary — CURRENT

Both POST endpoints return HTTP 422 for missing, malformed, out-of-range or
unexpected input. Chat validation returns sanitized `detail` entries with `loc`,
`type`, and a fixed `msg="Invalid chat input"`. Raw values, parser messages and
exception context are omitted; unknown location names become `<field>`.
Recommendation validation retains FastAPI's default behavior.

The legacy recommendation endpoint retains HTTP 200 plus `not_implemented`.
Chat uses fixed safe `detail` strings for controlled agent failures:

| Agent failure | HTTP / detail |
| --- | --- |
| Input order or initial context budget | 422 / `Invalid conversation input` |
| Timeout, tool/context limit, missing LLM config, provider/network failure | 503 / `Shopping assistance unavailable` |
| Malformed provider completion, invalid/blank reply, unsupported capability | 502 / `Invalid shopping assistance response` |
| Unexpected local chat failure | 500 / `Shopping assistance failed` |

Tool failures represented in a completed `AgentResult` retain HTTP 200 with the
agent's partial/unverified notice and matching evidence projection. This does not
implement SWE-69's required-lookup fail-closed policy. Even if all tools fail, a
completed nonblank general-advice response may be 200 with the unverified notice;
that does not mean a successful empty search. If the final LLM call fails, no answer
or product-success data is fabricated from earlier evidence. Blank answers fail
with 502. Error responses never contain raw agent/provider exception text, secrets,
provider bodies or tracebacks. Provider 401/403/429 failures map to 503, rather than
being forwarded as customer auth/quota errors. Invalid settings rejected before
startup cannot produce HTTP responses. The existing agent/tool deadlines remain
unchanged. See [the detailed error contract](agent-chat-api-contract.md#implemented-error-mapping--step-3).

## Proposed Backend capabilities — not existing endpoints

| Capability | Scope/status | Proposal and agreement required |
| --- | --- | --- |
| Product search/filter | PROPOSED read-only MVP | Query/category, explicit currency/price bounds, cursor pagination, visibility and authoritative product fields |
| Product details/specifications | PROPOSED read-only MVP | Opaque product/variant IDs, price representation, availability/freshness and bounded specs in details |
| Personalized recommendations | Deferred beyond catalog MVP | Agreed use case, product eligibility/ranking and authorized subject/data contract; CURRENT recommendation route stays a placeholder |
| User search/interaction history | Deferred beyond catalog MVP | Explicit justification, Backend authorization, consent, minimal fields and retention; no new user-data route proposed |

The [SWE-69 draft](backend-api-contract-proposal.md) is the canonical future proposal
for paths, fields, schemas, examples and error mappings. Its example paths are not
existing Backend endpoints. Specifications are proposed inside details. Backend
remains the source of truth and owns history collection/business authorization;
AI neither records replacement business tables nor connects to Backend's database.

## Decisions to agree before implementation

All D01–D15 decisions in the
[Backend Team decision table](backend-api-contract-proposal.md#8-decision-needed-from-backend-team)
are pending. In particular, draft chat success/error envelopes, service auth,
correlation IDs, 3-second Backend read budget and HTTP 503 for required catalog
timeouts are proposals, not CURRENT behavior. The draft also records implementation
gaps between SWE-68 DTOs and the target contract, plus an integration test plan.

For SWE-166's implemented minimal chat profile, see the separate
[C01–C06 approval and compatibility table](agent-chat-api-contract.md#4-compatibility-and-approval-decisions).
Deployment/service access and data policy remain team decisions; the SWE-69 JSON
Schema does not describe this implemented minimal profile.
