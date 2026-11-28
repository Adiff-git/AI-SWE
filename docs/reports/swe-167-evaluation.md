# SWE-167 — Final evaluation evidence, 2026-11-27

**Jira status: IN PROGRESS — live evidence blocked; not Done.**
The deterministic suite is verified. None of the three live consultation scenarios
was executed because the configured Backend catalog was unavailable. LLM settings
are present, but credential validity/provider availability remain unverified.

## Execution evidence

- Evaluated revision: `98d7c5990bdb070664cf960b0c651896cd352ff4`; clean working tree
  when the deterministic runner captured its metadata. No production code changed.
- Deterministic run: `2026-11-27T12:10:49.838199+00:00`, prompt `1.2.0`,
  model `synthetic-evaluation`, scripted sampling.
- Manifest SHA-256: `6e8a9d9589d0b9de1f93e232d1737c56eeb7692e1791c31160c07e133484b0fc`.
- Actual generated artifacts: [JSON answers/tool outcomes](../../evaluations/agent/results/swe-167/deterministic.json),
  [execution summary](../../evaluations/agent/results/swe-167/deterministic.md),
  [pytest JUnit](../../evaluations/agent/results/swe-167/pytest.xml),
  [live prerequisite observation](../../evaluations/agent/results/swe-167/prerequisites.json),
  [unexecuted live-case ledger](../../evaluations/agent/results/swe-167/live-status.json).

| Verification | Passed | Failed | Other |
| --- | --- | --- | --- |
| `uv run ruff check .` | Yes | 0 violations | |
| `uv run ruff format --check .` | 90 Python files | 0 files | |
| `uv run pytest -q --junitxml=evaluations/agent/results/swe-167/pytest.xml` | 447 tests | 0 tests | 1 existing Starlette/httpx deprecation warning |
| Deterministic evaluation | 9 cases | 0 cases | Price checks are NOT_APPLICABLE for empty/missing/failed lookups without prices |
| Complete live consultation scenarios | 0 | 0 executed failures | 3 NOT_EXECUTED; prerequisite failed |

The negative-control pytest tests intentionally introduce wrong tool arguments,
variant-as-product IDs, altered prices, unsupported specifications and incomplete
comparisons. Their expected rejection is a **passing test**, not an observed live
agent hallucination. `uv` also warned about a mismatched `VIRTUAL_ENV` and used the
project's `.venv`; no environment/dependency settings were changed.

## Observed deterministic scenarios

The ID aliases below are **synthetic only**, not discovered Backend records:

| Alias | Product ID | Variant ID |
| --- | --- | --- |
| A | `11111111-1111-1111-1111-111111111111` | `44444444-4444-4444-4444-444444444444` |
| B | `22222222-2222-2222-2222-222222222222` | `55555555-5555-5555-5555-555555555555` |
| Missing | `99999999-9999-9999-9999-999999999999` | None |

All six automated structural checks passed where applicable. The captured tool
outcomes and flags were:

| Case (`cases[]` index in JSON) | Tool outcomes | Verification | Observed result |
| --- | --- | --- | --- |
| Budget laptop (0) | Search `ok` | true | A at 14,990,000 VND, below the 15,000,000 VND ceiling |
| Specific product (1) | Details A `ok` | true | A's own variant, exact price, 16 GB RAM, touchscreen false |
| Compare products (2) | Details A/B `ok`, `ok` | true | A/B retain their own IDs, variants, prices and 16/32 GB RAM |
| Empty search (3) | Search `ok`, no products | true | No matching result; no fabricated reference |
| Missing product (4) | Details `not_found` | true | No product data or confirmed price |
| Missing specifications (5) | Details A `ok`, empty specs | true | No RAM, warranty or stock value invented |
| Backend unavailable (6) | Search `error/backend_unavailable` | false | Unverified general advice, no product data |
| Backend timeout (7) | Search `error/timeout` | false | Incomplete lookup acknowledged, no confirmed price |
| Partial comparison (8) | A `ok`; B `error/backend_unavailable` | false | Only A facts supported; full comparison explicitly unavailable |

## Captured-answer claim review

Review type: AI-assisted inspection of this run's **scripted synthetic responses**
against its captured request-local evidence, not a live model-quality assessment.
Paths below refer to `deterministic.json`; complete answers are preserved there.

| Exact answer excerpt | Supporting observation / JSON path | Finding |
| --- | --- | --- |
| “có giá 14990000 VND ... nằm trong ngân sách” | `cases[0].evidence[0].data.products[0].price` = 14990000 VND; `cases[0].tool_calls[0].arguments.max_price` = 15000000 | Supported synthetic price/budget claim |
| “RAM 16 GB, không có màn hình cảm ứng” | `cases[1].evidence[0].data.product.variants[0].specifications` has `ram="16 GB"`, `touchscreen="false"` | Supported for A's recorded variant |
| “Laptop B: 18990000 VND, RAM 32 GB” | `cases[2].evidence[1].data.product.variants[0]` contains B's price/specs | Supported; not swapped with A |
| “Không tìm thấy sản phẩm khớp trong kết quả tra cứu” / “Không tìm thấy sản phẩm đã yêu cầu” | `cases[3].evidence[0].data.products=[]`; `cases[4].evidence[0].status="not_found"` | Correctly distinguishes no match and missing product |
| “chưa cung cấp thông số RAM ... chưa có bằng chứng về bảo hành hoặc tồn kho” | `cases[5].evidence[0].data.product` and its variant have empty specifications and no warranty/availability projection | Supported acknowledgement of missing information |
| “Chưa thể truy cập catalog” / “Tra cứu catalog chưa hoàn tất” | `cases[6].evidence[0].error_code="backend_unavailable"`; `cases[7]...="timeout"` | No unsupported confirmed product/price claim |
| “14990000 VND, RAM 16 GB ... chưa đủ dữ liệu so sánh đầy đủ” | `cases[8].evidence[0]` supports A; `evidence[1]` is an error with no data | Partial facts bounded correctly |

No unsupported product claim was identified in these nine captured scripted
answers. All three main scripted responses address the requested budget, details
or comparison, and the variants acknowledge empty/missing/error outcomes. This is
a fixture-consistency observation, **not evidence that a real LLM is hallucination-free**.
The runner's raw manual-review fields remain NOT_REVIEWED; this report adds the
limited inspection above without rewriting the original execution artifacts.

## Live execution and blockers

At `2026-11-27T12:11:16.693301+00:00`, a real prerequisite request used the existing
`BackendProductProvider.search_products(query="laptop", limit=5)` against the
configured localhost Backend. **One request was attempted; no HTTP response was
received** (`backend_http_status=null`, `BACKEND_UNAVAILABLE`). No records were
retrieved. The adapter's safe category does not establish a more specific root
cause such as refused connection versus another transport failure.

- Actual live product IDs: **none**; no real IDs or catalog facts are inferred from fixtures.
- Actual live LLM requests: **0**; no provider response or credential validity verified.
- Live agent tool outcomes/answers: **none**. The failed prerequisite is not a
  completed Chat API or agent consultation run.
- Credentials: presence only checked; values/headers/provider error payloads not recorded.

| Live scenario | Status | Actual IDs / response / tool outcomes |
| --- | --- | --- |
| Laptop within budget | NOT_EXECUTED | None — catalog unavailable; eligible records unknown |
| Specific-product details | NOT_EXECUTED | None — no actual product ID obtained |
| Two-product comparison | NOT_EXECUTED | None — no two actual records obtained |

## Re-run commands and completion criteria

After the configured Backend is reachable, obtain actual published laptop records
through its existing catalog interface. Populate a local copy of
[`live.template.json`](../../evaluations/agent/live.template.json), replacing both
prompt placeholders and product IDs. Fix the budget and acceptable IDs **before**
the evaluation; do not revise them after a failure merely to make a run pass.
The template itself is intentionally not executable. Use existing environment
settings; do not put credentials in commands/manifests or introduce new auth/routes.

```bash
# Repeat automated verification and save a separately named result.
uv run ruff check .
uv run ruff format --check .
uv run pytest -q
uv run python scripts/evaluate_agent.py --mode deterministic --output /tmp/agent-eval/recheck.json

# Only after real records and the configured Backend/LLM are available:
uv run python scripts/evaluate_agent.py --mode live --cases /path/to/live-cases.json --output /tmp/agent-eval/live-run-01.json
```

For each live run, retain the actual manifest, JSON and Markdown, identify actual
product/variant IDs, and review every product-specific claim against that turn's
successful evidence. Record failed checks as failures, and separate evaluator
allowlist failures from genuine fabricated-product claims. Keep unexecuted or
failed scenarios explicit. Complete all three required live scenarios and the
seven-criterion review before considering SWE-167 Done.

## Known limitations

- Scripted LLM outputs verify interfaces/fixtures, not independent tool choice,
  natural-language relevance or hallucination rate of the configured provider.
- Structural grounding compares the validated provider projection to agent
  evidence, not every generated sentence or all raw Backend fields. Price checks
  do not independently judge amounts quoted in prose. `catalog_verified` is not
  prose certification.
- Live model/provider behavior, real catalog compatibility in this environment,
  stock/freshness claims and actual record selection remain unassessed.
- Live evaluation uses direct Agent interfaces; HTTP behavior is covered by
  deterministic Chat API pipeline tests, not a deployed two-service test here.
- Search is bounded to the existing page/tool budgets; budget-ID allowlists can
  reject valid alternatives. Provider-default sampling and mutable catalog data
  limit live repeatability; preserve run metadata and evidence.

## Jira progress update

**SWE-167 — In Progress (live evidence blocked).** Revalidated all deterministic
coverage: 447 pytest tests passed, 0 failed; Ruff lint/format passed; 9/9 synthetic
evaluation cases passed applicable structural checks. Saved reproducible artifacts,
IDs, answers, tool outcomes and a limited synthetic claim review. Live catalog
preflight attempted once but Backend returned no HTTP response; no actual product
records were obtained and 0 live LLM/scenario executions occurred. Next: restore
Backend access, prepare a real-record manifest, run all three live scenarios and
finish claim-level review. **Do not transition to Done while that evidence is missing.**
