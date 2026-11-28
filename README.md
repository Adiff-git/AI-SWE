# AI-SWE — Electronics AI Service

AI repository for our university electronics e-commerce project. One
FastAPI application contains two independent feature modules: product
recommendation and an AI shopping agent. Protected hybrid recommendation inference
and `POST /api/v1/chat` are implemented for Backend-mediated requests. The legacy
`/api/v1/recommendations` route alone remains a placeholder. Frontend calls Backend,
not the AI service directly.

Chat invokes the lifespan-owned ShoppingAgent and an OpenAI-compatible,
tool-capable LLM. Read-only tools use BackendProductProvider to search the existing
Backend catalog and retrieve/compare product details. Responses contain generated
advice, request-local verification and evidence-backed product references. History
is supplied by Backend on each turn; there is no conversation persistence.

Startup and health need no reachable Backend or LLM credentials. Generated chat
needs LLM configuration; missing configuration returns 503. Catalog failure can
yield explicitly unverified advice if the agent completes a valid answer.
Implementation does not establish live availability: the
[SWE-167 evaluation report](docs/reports/swe-167-evaluation.md) records blocked live
scenarios. See [PA4 release readiness](docs/reports/pa4-release-readiness.md) for the
current review/deployment gates.

The repository directory `AI-SWE/` corresponds to the proposed `ai-service/` root.

## Stack and boundaries

Python 3.12+, FastAPI, Pydantic v2, pydantic-settings, HTTPX, Uvicorn, uv,
scikit-learn, NumPy/SciPy, pytest, Ruff, Docker and Docker Compose. Development and Docker use Python 3.12.
The Backend owns authentication, authorization and all business data. The AI
service uses HTTP REST only and never accesses the Backend database.

## Structure

```text
AI-SWE/
├── src/ai_service/
│   ├── __init__.py
│   ├── main.py
│   ├── api/v1/{router,health}.py
│   ├── recommendation/{router,schemas,service,internal_router,inference,engine}.py
│   ├── agent/
│   │   ├── router.py
│   │   ├── schemas.py
│   │   ├── service.py
│   │   ├── orchestrator.py
│   │   ├── conversation.py
│   │   ├── exceptions.py
│   │   ├── prompts/{__init__,system,builder}.py
│   │   └── tools/{__init__,schemas,provider,registry,products,backend}.py
│   ├── integrations/
│   │   ├── backend_client.py
│   │   └── llm/{__init__,client,schemas,exceptions}.py
│   └── core/{config,logging}.py
├── tests/  # API, configuration, LLM, prompts, registry and agent tests
├── docs/  # CURRENT API contracts, SWE-69 proposal/schema, architecture, prompts and tools
├── evaluations/agent/  # Synthetic/live manifests and preserved SWE-167 evidence
├── scripts/evaluate_agent.py
├── Dockerfile
├── compose.yaml
├── .dockerignore
├── .gitignore
├── .env.example
├── .python-version
├── pyproject.toml
├── uv.lock
└── README.md
```

Every Python package directory includes `__init__.py`. Routers handle HTTP;
schemas validate API data; recommendation/engine.py ranks request-scoped catalog snapshots.
`core/` contains settings and logging, and `integrations/` owns Backend HTTP
configuration and the independent LLM adapter. `agent/orchestrator.py` owns the
independent core; `agent/conversation.py` defines its internal request/result
contracts. `agent/tools/` contains typed read-only definitions and bounded dispatch;
`agent/prompts/` owns the versioned Vietnamese-first system prompt and role-safe
message assembly.

## Local setup and run

Install [uv](https://docs.astral.sh/uv/getting-started/installation/) and Python 3.12.
From the repository root:

```bash
cp .env.example .env
uv sync --locked
# Share this local service credential with Backend RECOMMENDATION_AI_KEY.
export RECOMMENDATION_SERVICE_KEY="$(uv run python -c 'import secrets; print(secrets.token_urlsafe(32))')"
HOST=127.0.0.1 uv run ai-service
```

`ai-service` reads `HOST` and `PORT` from settings. For automatic reload during
development, use explicit server binding arguments:

```bash
uv run uvicorn ai_service.main:app --reload --host 127.0.0.1 --port 8001
```

The reload command's CLI host/port arguments control binding, independently of
the application's `HOST`/`PORT` settings. Stop either server with Ctrl+C.

- Health: <http://localhost:8001/api/v1/health>
- Swagger UI: <http://localhost:8001/docs>
- ReDoc: <http://localhost:8001/redoc>
- OpenAPI: <http://localhost:8001/openapi.json>

```bash
curl http://localhost:8001/api/v1/health
curl -X POST http://localhost:8001/api/v1/recommendations \
  -H 'Content-Type: application/json' -d '{"user_id":"123","limit":10}'
curl -X POST http://localhost:8001/api/v1/chat \
  -H 'Content-Type: application/json' \
  -d '{"message":"Recommend a laptop for programming","session_id":null,"history":[]}'
```

## Chat API — implemented in SWE-166

`POST /api/v1/chat` validates `message` (1–4,000 characters after trimming), optional
`session_id` (null or 1–128 trimmed characters), and optional `history` (default
`[]`, at most 20 messages in completed alternating user/assistant pairs). Unknown
fields, blank content and caller-supplied system/tool roles are rejected. Backend
selects permitted history and supplies it again each request; a session ID grants
no rights and never retrieves previous turns.

Successful response shape (illustrative text, not a recorded live result):

```json
{
  "answer": "Generated advice including the agent's catalog-verification notice.",
  "session_id": null,
  "catalog_verified": false,
  "product_ids": []
}
```

The router uses `app.state.shopping_agent`; the service awaits `respond(AgentTurn)`
and projects unique product IDs only from successful validated Backend tool data.
There is no extra per-request LLM pool. Verification means at least one lookup
occurred and all attempted lookups were Backend-sourced `ok`/`not_found`, not that
all generated claims, stock or freshness are certified. Empty/missing successful
lookups may be verified with no IDs. Partial failure retains only successful
references with verification false and the agent's partial notice.

| Failure | HTTP behavior |
| --- | --- |
| Invalid request/history | 422; sanitized `detail` entries, no raw submitted values |
| Initial conversation budget exceeded | 422; fixed safe `detail` string |
| Missing LLM config, provider/network failure, timeout, agent/tool limits | 503; fixed safe `detail` string |
| Malformed completion, invalid/blank reply, unsupported capability | 502; fixed safe `detail` string |
| Unexpected local processing error | 500; fixed safe `detail` string |

Tool failures in a completed nonblank advisory turn may return 200 with an
unverified/partial notice; they are not silently converted into empty catalog
success. The response replaces the old `status/message` placeholder and is a
breaking response change. See the [implemented API/error contract](docs/api-contracts.md),
[consumer migration and approvals](docs/agent-chat-api-contract.md#consumer-migration-and-approval--proposed-rollout-not-deployed-behavior)
and [evaluation instructions](docs/agent-evaluation.md).

## Configuration

Settings load from defaults, then `.env` in the current working directory, with
process environment variables taking precedence. Start from the repository root.
Environment names are case insensitive; `LOG_LEVEL` values must be uppercase.
Settings are cached for the process; restart after editing configuration.

| Variable | Default | Purpose |
| --- | --- | --- |
| `APP_NAME` | `Electronics AI Service` | API title and startup log |
| `APP_ENV` | `development` | Environment label; does not enable security controls |
| `HOST` | `0.0.0.0` | Binding for `ai-service` |
| `PORT` | `8001` | Binding port, 1–65535 |
| `LOG_LEVEL` | `INFO` | DEBUG, INFO, WARNING, ERROR or CRITICAL |
| `BACKEND_API_BASE_URL` | `http://localhost:8000` | Backend HTTP(S) base URL |
| `BACKEND_API_TIMEOUT` | `10` | Positive timeout in seconds for HTTPX operations |
| `RECOMMENDATION_SERVICE_KEY` | Unset | Random >=32-character Backend service credential; inference fails closed if absent |
| `RECOMMENDATION_WEIGHTS` | `{}` | Validated named scoring weight overrides |
| `LLM_API_KEY` | Unset | Provider API key, required only when invoking the LLM |
| `LLM_BASE_URL` | Unset | HTTP(S) API root, e.g. `https://api.openai.com/v1` |
| `LLM_MODEL` | Unset | Provider-specific model identifier |
| `LLM_TIMEOUT` | `30` | Positive, finite timeout in seconds per HTTPX network operation |

Never commit credentials. `.env` files are ignored by Git and excluded from the
Docker build context. LLM credentials are optional for startup, health and legacy
recommendation requests; recommendation inference requires a configured service key.
Blank LLM settings are treated as unset; incomplete configuration raises
`LLMConfigurationError` on LLM invocation and the chat API maps it to 503.
Invalid nonempty URLs or timeouts are configuration validation errors. The API key uses Pydantic
`SecretStr`; do not log raw credentials, headers or provider response bodies.

## LLM connection test

The client uses HTTPX directly, without a provider SDK or orchestration framework.
`LLMClient` is a provider-independent protocol; `OpenAICompatibleLLMClient` sends
non-streaming text conversations to `{LLM_BASE_URL}/chat/completions` and returns a
validated `LLMResponse` with `.message`, `.model` and `.finish_reason`. The base URL
must include any provider API prefix (such as `/v1`), **not** `/chat/completions`.
Either form with or without a trailing slash works.

For a real connection test, run `uv sync --locked`, copy `.env.example` to `.env`
if needed, then set these values in `.env` using your provider's credentials and
an available Chat Completions model:

```dotenv
LLM_API_KEY=replace-with-your-provider-key
LLM_BASE_URL=https://api.openai.com/v1
LLM_MODEL=replace-with-an-available-model-id
LLM_TIMEOUT=30
```

From the repository root, run this snippet. It reads `.env` through the same
settings as the application, calls the real provider, prints the assistant's text,
and closes the HTTP pool. This is a manual network test and may incur provider
charges; automated tests below use only mock responses.

```bash
uv run python - <<'PY'
import asyncio

from ai_service.core.config import get_settings
from ai_service.integrations.llm import LLMError, LLMMessage, create_llm_client


async def main():
    async with create_llm_client(get_settings()) as client:
        response = await client.complete([
            LLMMessage(role="user", content="Reply with a short greeting.")
        ])
        print(response.message.content)


try:
    asyncio.run(main())
except LLMError as exc:
    raise SystemExit(f"{type(exc).__name__}: {exc}") from None
PY
```

A successful invocation prints a nonempty assistant greeting. An unset key, API
root or model reports `LLMConfigurationError` before any HTTP request. Other
failures raise `LLMProviderError` (with `.status_code`), `LLMTimeoutError`,
`LLMConnectionError`, or `LLMResponseError`. Messages omit credentials and raw
provider bodies; requests are not retried and redirects are not followed.

`complete()` retains its text-only contract with system/user/assistant messages;
a tool-only response still raises `LLMResponseError` on that path. The optional
`ToolCallingLLMClient.complete_with_tools()` interface supports typed function calls
and correlated tool-result messages on OpenAI-compatible providers. Streaming,
multimodal messages and conversation storage are future work. The snippet above
checks text completions only; the application-owned chat agent additionally
requires tool-calling support. Use SWE-167 live evaluation for catalog/tool behavior.

## Shopping-agent foundation

`ShoppingAgent` accepts the SWE-65 `LLMClient` protocol by constructor injection.
It has no global client or conversation store. Its `respond(AgentTurn)` method
can be exercised directly with a fake LLM, as in `tests/test_agent_core.py`, or
with the configured real client inside an async function:

```python
import asyncio

from ai_service.agent.conversation import AgentTurn, ConversationMessage
from ai_service.agent.orchestrator import ShoppingAgent
from ai_service.core.config import get_settings
from ai_service.integrations.llm import create_llm_client


async def ask_agent():
    async with create_llm_client(get_settings()) as llm:
        result = await ShoppingAgent(llm).respond(
            AgentTurn(
                message="Chủ yếu học lập trình và mang đi học hằng ngày.",
                history=(
                    ConversationMessage(role="user", content="Tư vấn laptop giúp mình."),
                    ConversationMessage(role="assistant", content="Bạn dùng máy cho việc gì?"),
                ),
                session_id="opaque-example",
            )
        )
        print(result.answer)


asyncio.run(ask_agent())
```

This example uses the same provider configuration as the LLM connection test.
For network-free checks, run
`uv run pytest tests/test_agent_core.py`.

Each turn supplies its own current message and optional completed user/assistant
history pairs. The core prepends its own system capability instruction and copies
the history; caller-supplied system roles are rejected. `session_id` is echoed
exactly as an opaque identifier, not loaded, authenticated or persisted. Reusing a
session ID does not recover previous turns. The caller must supply history again.

Processing is bounded to 20 history messages, a 4,000-character current message,
32,000 total input characters including the system instruction, one text-only LLM call,
and 8,000 characters of model reply. The overall async invocation deadline defaults
to 30 seconds (`ShoppingAgent(llm, timeout=...)`); it is distinct from HTTPX's
per-operation `LLM_TIMEOUT`. Input is rejected rather than silently truncated.
The reply limit is checked after generation, not a provider token budget.

Without Backend lookup evidence, `AgentResult.answer` includes a fixed Vietnamese
catalog-unavailable notice and `catalog_verified=false`. Tool mode retains
request-local `catalog_evidence` and distinguishes verified Backend lookup outcomes
from partial, fake or unavailable data. System prompt version `1.2.0` requests
concise Vietnamese-first guidance and clarifying questions, with explicit grounding,
privacy, instruction-priority and action limits. `prompts.build_messages()` creates
separate system/user/assistant messages; it never interpolates user content into
system policy. Prompt version/content are trusted code constants, not user input.
See [prompt revisions and manual evaluation](docs/prompts.md) for examples,
expected behavior and tool-result boundaries.
Unit tests establish orchestration, validated Backend mappings and output labeling,
not certification of generated prose or a guarantee against model hallucinations.
Stock and pricing timestamps are not projected into the current Agent DTOs and
must not be inferred. The inspected Backend has newer availability/pricing fields;
exposing those fields requires a separately agreed Agent contract.

Invalid input schemas raise Pydantic `ValidationError`; invalid history order or
input budget raises `AgentInputError`. LLM failures map to `AgentLLMError`, invalid,
oversized or incomplete replies to `AgentReplyError`, an unsupported LLM tool
interface to `AgentCapabilityError`, tool/context bounds to `AgentLimitError`,
and deadline expiry to `AgentTimeoutError`. These inherit
`AgentError` from `agent.exceptions`; errors omit provider details and sensitive
messages. There is no retry or automatic success fallback. Caller cancellation
propagates normally.

### Read-only product tools — SWE-68

`create_product_tools()` registers `search_products` and `get_product_details` with
strict Pydantic arguments and generated JSON Schema. Its default provider always
returns `not_available`; synthetic product providers exist only in tests. To opt
into tools in the async example above, import `create_product_tools` from
`ai_service.agent.tools` and use `ShoppingAgent(llm, tools=create_product_tools())`.
The LLM provider must support Chat Completions function tools.

Tool mode allows at most two rounds, two calls per reply, four total tool calls
and three LLM calls. Calls execute sequentially with a five-second tool timeout
and the same overall agent deadline. Arguments are bounded to 4 KiB, results to
8 KiB, and search results to five products. The tool context budget also counts
serialized call metadata, schemas and results. The final allowed LLM turn sets
`tool_choice="none"`; further calls are rejected. Controlled errors can be returned
to the LLM for correction within these limits.

### Backend catalog integration — SWE-165

`BackendProductProvider` connects these tools to actual `GET /api/products` and
`GET /api/products/{id}` responses. Application lifespan exposes a configured
`app.state.shopping_agent` using the existing shared HTTPX and LLM clients. To wire
a standalone instance with a caller-owned Backend client:

```python
from ai_service.agent.orchestrator import ShoppingAgent
from ai_service.agent.tools import BackendProductProvider, create_product_tools

agent = ShoppingAgent(llm, tools=create_product_tools(BackendProductProvider(backend_client)))
```

The adapter preserves product/category/variant IDs, exact integer VND prices as
decimal-string tool output, image URLs, typed specifications and pagination/truncation.
Comparison uses multiple details calls; variant facts stay associated with their IDs.
See [implemented behavior, Backend source inspection and remaining contract decisions](docs/backend-catalog-integration.md)
and [tool definitions/offline sample](docs/tools.md). No cart/order/payment mutation.
The chat route uses this configured agent through the implemented SWE-166
request/result/error mapping, not the broader SWE-69 proposal.

## Docker

The Python 3.12 slim image uses uv with the committed lockfile and contains only
runtime dependencies in its final stage. It runs as a non-root user and includes
a liveness health check. Installation follows uv's
[Docker guidance](https://docs.astral.sh/uv/guides/integration/docker/).

```bash
docker compose config --quiet
docker compose up --build
# In another terminal, or after stopping the attached command:
docker compose down
```

Compose contains **only the AI service**, published at `127.0.0.1:8001` for local
development. It fixes the container binding to `0.0.0.0:8001`. It works without
a file-based `.env` when `RECOMMENDATION_SERVICE_KEY` is exported; the default Backend
address is `http://backend:8000`, which must resolve for catalog reads. Compose reads
`.env` for variable substitution: if you copied the local example, override its
`localhost` Backend address when connecting containers on a shared network.
Compose forwards optional `LLM_API_KEY`, `LLM_BASE_URL`, `LLM_MODEL` and `LLM_TIMEOUT`
from the host environment/Compose `.env`. Missing values still permit startup;
chat returns 503 until the LLM is configured. Do not print rendered Compose
environment values containing real credentials into logs or review artifacts.

Build and run the image independently:

```bash
docker build -t electronics-ai-service:local .
docker run --rm -p 127.0.0.1:8001:8001 \
  -e RECOMMENDATION_SERVICE_KEY \
  -e LLM_API_KEY -e LLM_BASE_URL -e LLM_MODEL \
  -e BACKEND_API_BASE_URL=http://backend:8000 electronics-ai-service:local
```

If Docker requires administrator access on your machine, prefix the Docker
commands with `sudo` and enter the password in your own terminal.

Production uses a **separate deployment repository/root Compose configuration**
that builds this Dockerfile and joins AI and Backend to the same Docker network.
Set `BACKEND_API_BASE_URL=http://backend:8000` (or the agreed service name/port),
and configure Backend to call `http://ai:8001`. Omit AI host `ports` in production;
only Backend should be publicly routed. Do not merge this development Compose
unchanged into production. No Backend or database container is defined here.

## Tests and quality checks

```bash
uv sync --locked
uv run ruff check .
uv run ruff format --check .
uv run pytest -q
git diff --check
uv run python -c 'from ai_service.main import app; print(app.title)'
```

Tests exercise lifespan startup, health, OpenAPI, generated chat, safe HTTP errors,
legacy recommendation placeholders and validation with FastAPI TestClient.
Tests reject real outbound network calls; HTTPX `MockTransport` exercises the
complete Chat API → agent → LLM tools → Backend adapter → response pipeline.
LLM unit tests use mock transport for successful responses,
configuration failures, invalid responses, provider errors, timeouts and network
failures; they use no real API keys or external services. To format source, run
`uv run ruff format .`.
Agent core tests additionally cover injected fakes, history isolation, concurrent
turns, budgets, deadlines/cancellation and invalid replies while
rejecting outbound HTTP calls.
Prompt tests check written guardrails and role-safe assembly with Vietnamese
injection and price/stock questions. They do not evaluate a live model's compliance;
the manual checklist records that separately.
Tool tests cover schema/registry validation, fake product search/details, unknown
tools, unavailable/missing/error outcomes, sanitized bounded results, recovery,
call IDs, iteration limits and adapter request/response serialization.

### Agent evaluation — SWE-167

```bash
uv run python scripts/evaluate_agent.py --mode deterministic --output /tmp/agent-eval/synthetic.json
# After supplying actual Backend product IDs and available Backend/LLM services:
uv run python scripts/evaluate_agent.py --mode live --cases /path/to/live-cases.json --output /tmp/agent-eval/live.json
```

See [evaluation cases, rubric and reporting template](docs/agent-evaluation.md).
Preserved [SWE-167 evidence](docs/reports/swe-167-evaluation.md) separates automated
success from three live scenarios that were not executed. Scripted answers and
verified lookup outcomes do not establish model-quality or hallucination claims.
SWE-167 remains In Progress until required live evidence and claim review exist.

## Integration and next steps

The [SWE-69 Agent–Backend Integration Contract](docs/backend-api-contract-proposal.md)
is a review-ready **DRAFT / PROPOSED**, with schema-checked synthetic examples and
a [Decision Needed From Backend Team table](docs/backend-api-contract-proposal.md#8-decision-needed-from-backend-team).
It does not approve its illustrative Backend paths or replace SWE-166. See
[CURRENT API behavior](docs/api-contracts.md) separately from the broader future
payloads. SWE-165 implements the existing public catalog's routes, numbered pages
and exact VND mappings; future service auth, cursor APIs, availability/freshness and
expanded chat profile still require agreement. Cart/order/payment mutation is outside scope.

The application lifespan owns a reusable Backend `httpx.AsyncClient`, exposed as
`app.state.backend_client`, and a separate LLM HTTP pool through
`app.state.llm_client`. Both close at shutdown, and creation performs no network
I/O. The Backend client has a configured base URL and timeout, rejects unsuccessful
HTTP status codes, and preserves HTTPX connection/timeout exceptions.
`BackendProductProvider` reuses that client with fixed catalog GET paths and bounded
response reads; the lifespan injects its tools into `app.state.shopping_agent`.

Backend authenticates Customers and sends minimized request-scoped data to the protected
`/internal/recommendations/*` endpoints. Those inference routes use their existing
environment credential; that credential does not protect `/api/v1/chat`.
The inference contract receives no Customer JWT or identity.
The legacy `user_id` placeholder never resolves histories and is not used by frontend.
See the [canonical inference contract and algorithm](docs/recommendation.md).

Chat has no implemented service-auth middleware. Backend owns customer
authentication/authorization and permitted history. Teams must agree AI service
identity/transport, internal exposure, external-provider data policy, consumer
migration, and any expanded response budgets before production rollout. Public
Backend catalog reads do not establish an inbound AI authentication contract.
No new auth headers, credentials, or Backend endpoints are implied here.

See [architecture](docs/architecture.md) and [implemented API contracts](docs/api-contracts.md).
The LLM connection layer and agent core also remain available independently.
Read-only product interfaces support Backend/fake/unavailable sources; the broader
SWE-69 internal API and chat profile remain proposals.
The hybrid recommendation engine is implemented; conversation memory and AI-owned
business database models/migrations remain outside this service.

## Recommendation MVP

See [recommendation documentation](docs/recommendation.md).
