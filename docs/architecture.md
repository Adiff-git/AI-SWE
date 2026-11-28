# Architecture

> Recommendation update: protected hybrid inference and its security/contract are
> documented in [recommendation.md](recommendation.md). Earlier recommendation design
> statements below describe the legacy placeholder/proposal and are superseded for the MVP.
> SWE-166's implemented chat contract is documented in [API contracts](api-contracts.md).

One FastAPI process and one AI container host both feature modules.

```mermaid
flowchart TD
    Frontend --> Backend
    Backend -->|HTTP REST| API
    subgraph AI[AI Service — one FastAPI application]
        API[Versioned API routers]
        API --> Recommendation[Recommendation Module]
        API --> Agent[Agent Module]
        Agent -->|SWE-165 read-only product tools| Client[Shared Backend HTTP client]
        Recommendation -. future history and product retrieval .-> Client
    end
    Client -->|GET /api/products and /api/products/id| Backend
    Backend --> DB[(Backend-owned database)]
```

Solid arrows include the implemented internal agent's catalog reads; dotted arrows
are future integrations. The chat router invokes the lifespan-owned agent; only
the legacy recommendation route remains a placeholder. Protected recommendation inference is
documented separately above. See [SWE-165](backend-catalog-integration.md) for the actual
Backend API mappings and pending future-contract decisions.

## Ownership and module boundaries

| Component | Responsibility |
| --- | --- |
| Frontend repository | Customer interface; calls Backend |
| Backend repository | Authentication, authorization, users, products, categories, inventory, orders, payments, carts, promotions, search history and interaction tracking |
| AI `api/v1/` | API versioning, router composition and process health |
| AI `recommendation/` | Protected hybrid inference, request/response schemas and legacy placeholder route |
| AI `agent/` | Generated-chat HTTP mapping, safe errors, request-local conversation models and bounded shopping-agent core |
| AI `integrations/` | Reusable async Backend HTTP configuration and independent LLM connection layer |
| AI `core/` | Environment settings and standard Python console logging |
| AI `main.py` | Single application, lifecycle and entry point |

Routers call feature service functions. Feature modules do not import each other.
The chat service maps ChatRequest to AgentTurn, awaits the existing ShoppingAgent,
and projects its answer, session ID, verification flag and evidence-backed product
IDs to ChatResponse. It creates no extra LLM client or session store.

## Communication and lifecycle

1. Frontend sends customer requests to Backend.
2. Backend authenticates and authorizes the user and calls the internal AI API.
3. The AI router validates the payload and delegates to its feature service.
4. ShoppingAgent invokes the configured LLM and bounded read-only catalog tools.
5. BackendProductProvider reads the existing public catalog over HTTP; the agent
   retains request-local evidence and the service projects the generated response.
6. Backend supplies permitted history again for every request. AI never retrieves
   conversation state from a session ID or directly from Backend's database.

The lifespan initializes logging and opens separate Backend and LLM HTTPX pools.
Constructing the pools makes no network calls; shutdown closes both. Health is a
liveness endpoint and does not claim that recommendations, an LLM, or Backend are
operational.

The Backend client uses a configurable HTTP(S) base URL and positive timeout,
reuses connections, and raises `httpx.HTTPStatusError` for non-success responses.
Timeouts and network failures remain `httpx.TimeoutException`/`httpx.RequestError`.
There are no automatic retries. `BackendProductProvider` translates catalog
failures into bounded tool outcomes without exposing upstream payloads/errors.
The chat API uses these tools. It sanitizes request-validation responses, maps
controlled agent failures to safe 422/502/503 errors and unexpected local failures
to 500. Blank answers fail rather than becoming successful empty replies. Completed
partial/unverified advice can retain 200 without certifying failed catalog lookups.

The [SWE-69 Agent–Backend contract proposal](backend-api-contract-proposal.md) and
[draft payload schema](schemas/backend-api-contract-proposal.schema.json) describe
a review target, not deployed Backend routes or approved changes. Auth, route
mapping, correlation, revised budgets and its broader chat/error envelopes still
require agreement. The [minimal SWE-166 profile](agent-chat-api-contract.md) is the
implemented HTTP contract. SWE-165 separately implements a provider for the actual public
catalog routes and response DTOs, without approving that future proposal.

### LLM connection layer

`integrations/llm/` separates the `LLMClient` protocol, typed text messages and
responses, connection exceptions, and `OpenAICompatibleLLMClient` implementation.
The adapter posts non-streaming Chat Completions requests using HTTPX and validates
the provider envelope with Pydantic before returning an assistant response.
Unrecognized provider metadata is ignored; invalid or non-text responses raise a
controlled error. Tool calling uses the separate optional interface described below.

`create_llm_client()` is an async context manager that owns the adapter's HTTP
pool. FastAPI exposes the adapter as `app.state.llm_client`; standalone callers
can use the same context manager. API keys use `SecretStr`, and key/base URL/model
are optional at startup but required before invocation. HTTP errors, network
failures, timeouts and malformed responses map to provider-independent exceptions
without raw provider bodies or credentials. There are no retries or redirects.
The client does not call Backend, orchestrate an agent or change endpoint behavior.

### Shopping-agent foundation

`agent/orchestrator.py` owns `ShoppingAgent`, injected with `LLMClient`. It has no
HTTP or Backend dependency and creates no client pool. Callers own the injected
client's lifecycle. Application lifespan owns that lifecycle for HTTP requests;
`agent/service.py:chat` is a thin request/result adapter, not a second orchestrator.

`AgentTurn` and `ConversationMessage` in `agent/conversation.py` are internal,
immutable per-request contracts. History consists of completed user/assistant
pairs, followed by the current user message. The prompt builder prepends a trusted,
versioned system prompt and copies messages for each call. It stores no history,
including when requests share a session ID; IDs are opaque metadata, never an
authorization or persistence mechanism. Caller-supplied system messages are not
accepted. Callers remain responsible for selecting authorized history.

The core without tools allows one LLM call, no retries, a default 30-second overall
async deadline, 20 history messages, 4,000 characters in the current message,
32,000 input characters including system context and 8,000 model-reply characters.
Budgets reject excess input/replies rather than truncating them. Reply size is a
post-generation check, not a provider token limit. Invalid schemas use Pydantic
validation; invalid order/budgets, LLM errors, incomplete/invalid replies,
unsupported capabilities and deadline expiry have controlled agent exceptions.
Cancellation from the caller is preserved. The core does not log messages or
provider details.

Without catalog access, the system prompt requests general guidance and clarifying
questions, with an unavailable/unverified notice. SWE-165 retains request-local
`catalog_evidence` and selects verified/partial/unavailable wording from all attempted
tool outcomes. `catalog_verified` describes Backend lookup evidence, not generated
prose or facts absent from the current Agent projection such as stock. Backend's
newer availability/pricing timestamps are not projected. See
[evidence semantics](backend-catalog-integration.md#outcomes-and-evidence).

### Read-only tool calling — SWE-68

`ToolRegistry` exposes names, generated definitions and validated async dispatch.
`create_product_tools(provider)` registers `search_products` and `get_product_details`
against an injected `ProductProvider`. Without a provider it returns explicit
`not_available` results. SWE-165 adds `BackendProductProvider` for the existing
public catalog GETs, alongside fake/unavailable sources. Lifespan wires
`app.state.shopping_agent` to the shared Backend and LLM pools. No database access
or business actions are implemented.

`LLMClient.complete()` retains its text-only contract. The optional
`ToolCallingLLMClient.complete_with_tools()` adds typed assistant function calls and
tool-result messages associated by call ID. The HTTPX adapter serializes these to
Chat Completions tools. Tool-mode response envelopes are capped at 64 KiB before
JSON validation; this is a post-download check, not a streaming transport limit.

With a nonempty registry, the agent makes at most two tool rounds and three LLM
calls, with at most two calls per reply and four calls total. Execution is
sequential; each tool has a five-second default timeout within the overall agent
deadline. The final model turn forbids tools. Duplicate/replayed call IDs,
inconsistent replies and exceeded budgets stop processing. Registry errors are
bounded structured tool results, allowing correction without unbounded retries.
Tool-mode context accounting includes serialized schemas, arguments, IDs and results.

Only allowlisted product fields are returned. Arguments are at most 4 KiB; results
at most 8 KiB; search is limited to five products. Product text and specifications
have size/control-character validation; extra provider fields are discarded.
Free text remains untrusted data, not a semantic prompt-injection filter. Error
payloads contain fixed codes, never exception details. Fake data does not change
`catalog_verified=False` or the catalog-unavailable notice. See [tools](tools.md)
for the implemented provider boundary and future SWE-69 decisions.

### Prompt structure

`agent/prompts/system.py` defines `SYSTEM_PROMPT_VERSION` and a concise Vietnamese-first
`SYSTEM_PROMPT`. Version 1.2.0 selects trusted no-tool/tool-capable context through
`system_prompt(with_tools=...)`. It covers needs discovery, explanation and evidence-based comparisons,
grounding, unavailable capabilities, privacy, permitted actions and untrusted input.
`prompts/builder.py:build_messages()` validates history order and constructs fresh
`LLMMessage` objects: one trusted system message, completed user/assistant pairs,
and the current user message. User content is never formatted into system text or
parsed for role markers. Session IDs remain outside model context. The orchestrator
checks its existing total input budget after assembly, including the system prompt.

The prompt is configured in trusted source constants and versioned in Git; there
is no prompt framework, runtime template engine or user-selectable system policy.
Tool results are appended under the tool role with call association and source
labels, preserving the distinction between untrusted data and system instructions;
see [prompt guidance](prompts.md). Unit tests check policy
presence and assembly, while the documented manual evaluation checks live model
behavior separately. SWE-167's [evaluation suite](agent-evaluation.md) separates
scripted synthetic runs from live, actual-record evaluations and manual claim review.

## Deployment

Development Compose defines only AI and publishes port 8001 on loopback.
The image binds to `0.0.0.0`, runs as UID 10001, and contains a locked Python 3.12
runtime environment. The image is reusable by the deployment repository. Development
Compose forwards the existing LLM settings; `.env` is not copied into the image.

Production initially uses one VPS and a separate root Compose configuration for
Backend, AI and the Backend-managed database as appropriate. Both applications
share an internal Docker network: Backend calls `http://ai:8001`, and AI uses an
agreed Backend address such as `http://backend:8000`. `localhost` inside a container
refers to that container itself. Do not publish AI ports or route it through the
public reverse proxy. Chat service authentication is not implemented; its contract,
consumer rollout, network exposure and external-LLM data policy still need team
agreement. The recommendation service key applies only to protected inference.

## Future extension points

- Recommendation extensions: follow the existing hybrid inference contract and
  separate evaluation/data requirements; no changes are part of Agent release work.
- Agent: complete live evaluation, consumer migration and deployment decisions
  before rollout; streaming, persistence and broader response envelopes are not implemented.
- Backend/tool extensions: add filters, availability/pricing fields or actions only
  after their allowed data, authorization and failure contracts are agreed.

No extension currently requires another application/container, direct database
access, a queue, vector database or ML framework.
