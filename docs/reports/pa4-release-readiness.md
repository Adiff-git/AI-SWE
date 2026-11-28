# PA4 release preparation — 2026-11-28

**Decision: ready for draft PR review, not approved for final PA4 release or
unconditional merge. SWE-167 remains In Progress; required live evidence is missing.**

## Branch scope and preservation

`git fetch origin` ran before modifications. At inspection:

- `origin/main`: `98d7c5990bdb070664cf960b0c651896cd352ff4`.
- `feat/agent-chat-api`: `10341f8f40feafa119c9bbcb533a97f07792caa4`, one commit
  ahead, zero behind, with a clean working tree and no open PR.
- The sole unmerged commit adds six SWE-167 report/evidence files. ShoppingAgent,
  generated Chat API, Backend adapter, recommendation implementation and evaluation
  runner were already on main; this PR must not be described as introducing them.
- Existing SWE-162–SWE-167 source and evidence are preserved. No `src/`, dependency
  manifest, lockfile, Agent algorithm or Recommendation logic changes are included.

Release additions are documentation corrections, development Compose LLM variable
forwarding, two configuration regression cases, this report and fresh evaluation
artifacts. Final delivery targets a **draft** PR from `feat/agent-chat-api` into
`main`; no automatic merge or direct push to main is authorized.

## Audit and confirmed fix

| Area | Finding |
| --- | --- |
| Chat wiring | Router retrieves lifespan-owned ShoppingAgent; service awaits AgentTurn and projects answer/session/verification/unique evidence-backed product IDs. No second client or persistence. |
| Evidence | Only successful Backend data supplies references. Empty/missing successful lookups may be verified; partial failures retain successful references with verification false. |
| Backend | Existing fixed catalog GET paths, canonical UUIDs, exact VND/variant/spec mapping, bounded reads and `200 null` rejection retained. |
| Errors | Sanitized 422 metadata; safe 422/502/503/500 mappings; blank answers rejected; completed unverified advice distinguished from total failures. |
| Genuine release configuration defect | Development Compose omitted all LLM variables while `.env` is excluded from the image. It now forwards the four existing optional settings without embedding credentials or adding auth/deployment behavior. |
| Regression | Rendered Compose checked with configured and absent synthetic LLM settings. Both map correctly to Settings; the single AI service and loopback host binding remain unchanged. No Docker daemon/container/service startup was needed. |
| Documentation | README, architecture, prompts/tools and catalog-field wording now distinguish implemented SWE-165/166 from SWE-69 proposals, independent no-tool examples and unresolved deployment decisions. |

A read-only GitHub comparison checked Backend-SWE `main` at
`dfd42c1b20fc5b4274f3b0de48637c21bc8fc669` against the previously audited
`5344364a885e1f5b1760ed5df42f0082245ad81d`. The five new commits do not change the
consumed search/details wire DTOs or controller paths. The search-parser change
relaxes a category requirement for `specFilters`, which current tools do not send;
new brand/filter-option DTOs are outside this adapter. This is source comparison,
not live Backend verification. No further confirmed core implementation defect
requiring a runtime change was found in this focused review.

## Verification

| Required check | Actual result |
| --- | --- |
| `uv sync --locked` | PASS; lockfile unchanged |
| `uv run ruff check .` | PASS |
| `uv run ruff format --check .` | PASS; 92 Python files |
| `uv run pytest -q` | PASS; 449 tests, zero failures/skips, one existing Starlette/httpx deprecation warning |
| `git diff --check` | PASS |
| Compose regression cases | Both PASS using Docker Compose v5.3.1, synthetic configuration and no real credentials |
| Deterministic evaluation | 9/9 cases PASS applicable structural checks; model quality NOT_ASSESSED |

New results: [JSON](../../evaluations/agent/results/pa4-release/deterministic.json),
[Markdown](../../evaluations/agent/results/pa4-release/deterministic.md).
The run records pre-commit revision `10341f8`, dirty working tree, prompt `1.2.0`,
scripted model and manifest hash. Prior
[SWE-167 evidence](swe-167-evaluation.md) and its 447-test JUnit file are preserved
unchanged; the new total adds the two Compose configuration cases.

## Live evaluation: still blocked

The [fresh prerequisite observation](../../evaluations/agent/results/pa4-release/prerequisites.json)
at `2026-11-28T13:27:11.567459+00:00` attempted one real catalog search using the
configured localhost Backend and existing provider. It received **no HTTP response**
and returned `BACKEND_UNAVAILABLE`. It did not retrieve product IDs or catalog data.
LLM configuration is present, but validity/availability was not verified; zero live
LLM calls and zero complete live consultation scenarios were executed.

| Required live scenario | Status |
| --- | --- |
| Laptop within budget | BLOCKED / NOT_EXECUTED |
| Specific-product details | BLOCKED / NOT_EXECUTED |
| Two-product comparison | BLOCKED / NOT_EXECUTED |

Synthetic IDs/answers are not real records or live model responses. No live
hallucination/relevance/grounding result can be claimed. Restore Backend access,
obtain actual published records, prepare the real-record manifest and follow the
[live commands and seven-criterion review](../agent-evaluation.md) before completing SWE-167.

## Remaining release and deployment gates

1. **Live evidence:** all three scenarios and actual claim review remain outstanding.
2. **Consumer rollout:** Backend/Frontend owners must accept the intentional
   `status/message` → `answer/session_id/catalog_verified/product_ids` response
   change, safe error responses and partial-result semantics. The
   [migration strategy](../agent-chat-api-contract.md#consumer-migration-and-approval--proposed-rollout-not-deployed-behavior)
   is documented; external consumer compatibility is not proven here.
3. **Service access/data policy:** chat service authentication is not implemented.
   Agree identity/transport, internal network exposure, authorized history and
   external-LLM data policy. The recommendation key protects only inference routes;
   public Backend catalog reads do not establish inbound AI authorization.
4. **Production composition:** separate deployment ownership/base URLs/secrets and
   response/deadline budgets require team agreement. Development Compose is not
   production approval. No new auth scheme, endpoints, storage or expanded data
   capabilities are introduced by this PR.

These gates do not invalidate passing deterministic tests, but they prevent a
claim of a fully live-validated final release. Maintainers can review the focused
PR while keeping those gates and Jira tasks open; no task is marked Done here.

## Credentials and intended files

- `.env` contains a nonempty `LLM_API_KEY`; it is Git-ignored, Docker-excluded and
  must not be staged. `.env.example` contains blank placeholders/comments only.
- Scanned 126 tracked/candidate files: zero configured key matches and zero common
  private-key/GitHub-token/AWS-key pattern matches, without printing any values.
  Synthetic keys in tests are intentional fixtures. This is not a full-history audit.
- Preserved JUnit contains execution/machine metadata, not live provider payloads
  or real credentials; synthetic answers and UUIDs are clearly labelled.
- Stage only the reviewed docs, Compose/example, test and release artifacts. No
  unrelated caches, local manifests, `.env`, temporary probe or frontend files belong
  in the PR. Final delivery includes a working-tree/status check after commit/push.
