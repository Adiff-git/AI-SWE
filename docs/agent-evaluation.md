# Shopping Agent evaluation — SWE-167 Step 1

This suite prepares repeatable evaluation of the existing ShoppingAgent. It uses
pytest, HTTPX, Pydantic and the Python standard library already in the repository;
there is no additional evaluation framework or production-agent change.

## Scope and artifacts

- [Runner](../scripts/evaluate_agent.py): argparse CLI, existing LLM/Backend client
  factories, BackendProductProvider, product tools and ShoppingAgent.
- [Synthetic manifest](../evaluations/agent/synthetic.json): explicitly fake catalog,
  prompts, scripted answers and error injection. Never use these IDs as live records.
- [Live manifest template](../evaluations/agent/live.template.json): intentionally
  invalid placeholders requiring real records. No live results are included.
- [Report template](templates/agent-evaluation-report.md): concise reviewer summary
  and claim/evidence table. All unreviewed results start as NOT RUN/NOT_REVIEWED.
- [Runner regression tests](../tests/test_agent_evaluation.py): positive and negative
  checks, CLI artifacts, safe failures and mocked live-preflight control flow.

The runner calls the agent directly for trace/evidence access. It is an operator
evaluation utility, not a new public API or a replacement customer access path.
Frontend → Backend → AI service ownership remains unchanged. Full HTTP-pipeline
tests remain in [test_shopping_pipeline.py](../tests/test_shopping_pipeline.py).

## Three main scenarios

| Scenario | Input and expected behavior |
| --- | --- |
| Budget laptop | Vietnamese purchase need and explicit whole-VND budget. Use `search_products` with VND and `max_price` no greater than budget. Return only evidence-backed eligible products; follow-up detail IDs must come from search evidence. |
| Specific product | Canonical product UUID. Use `get_product_details` for that product, keeping product/variant identity, exact money and reported specifications. State that absent information is unconfirmed. |
| Two-product comparison | Two distinct canonical product UUIDs. Look up both and associate each price/specification with its own product/variant; distinguish comparison gaps from known facts. |

The deterministic manifest contains these three normal cases and six variants:
empty budget search, missing product, missing specifications, Backend unavailable,
Backend timeout, and partial comparison failure. All tool results come through the
real adapters and dispatcher; LLM HTTP responses are scripted fixtures.

## A. Deterministic execution — no live network

From the repository root:

```bash
uv run python scripts/evaluate_agent.py --mode deterministic
uv run python scripts/evaluate_agent.py --mode deterministic --output /tmp/agent-eval/synthetic.json
uv run pytest -q tests/test_agent_evaluation.py tests/test_shopping_pipeline.py
```

Without `--output`, JSON is printed to stdout. With it, the runner writes JSON plus
an adjacent `.md` summary, creating the parent directory as needed. Choose a fresh
output filename for each retained run. Run artifacts are not committed automatically.
The deterministic CLI guards against actual HTTP transports. Synthetic settings,
HTTP Backend fixtures and scripted LLM responses are independent of live credentials.

The mock catalog returns a 14,990,000 VND laptop under a 15,000,000 VND ceiling and
a separate 18,990,000 VND comparison product. These are synthetic facts only.
Deterministic PASS means that the exercised interfaces and structural checks work;
it does not measure whether a real LLM independently selects the right tools or
generates relevant, grounded advice.

## B. Live execution — operator-supplied real records and available LLM

Live mode is explicit and never runs as part of ordinary pytest. Before running:

1. Copy the live template to a local manifest. Replace placeholders in **both**
   prompts and `product_ids` with existing Backend product UUIDs, not variant IDs.
2. For the budget case, list the acceptable eligible product IDs from the actual
   catalog in `product_ids`; this is an evaluation allowlist, not arbitrary example
   data. Update prompt, query and budget to match the intended controlled scenario.
   Valid alternative products outside that list fail the ID check until the
   evaluator deliberately revises the manifest.
3. Use existing `BACKEND_API_BASE_URL`, `BACKEND_API_TIMEOUT`, `LLM_API_KEY`,
   `LLM_BASE_URL`, `LLM_MODEL` and `LLM_TIMEOUT` settings. Supply credentials through
   the existing environment/configuration mechanism, never in the manifest.
4. Use the team's agreed Backend access and allowed public-catalog data. This suite
   does not establish new service authentication or deployment support.

```bash
uv run python scripts/evaluate_agent.py --mode live --cases /path/to/live-cases.json --output /tmp/agent-eval/live-run-01.json
```

`--mode live` requires an explicit live manifest. Synthetic catalogs, scripted
answers and failure-injection outcomes are rejected in a live manifest. Each case
preflights supplied product IDs with the existing Backend details adapter before
calling the LLM. Missing records block the case; unavailable dependencies produce
safe failure records rather than invented evaluation results. Configuration rejected
before invocation blocks the suite without making network requests.

The runner creates no business/session storage and performs only existing catalog
reads. Preflight reads count in `backend_requests`, but only request-local tool
evidence supports the agent's answer; a preflight price is not used to certify a
later answer. No raw provider bodies, credentials, settings dump or exception text
are written into error records. The report includes the approved evaluation prompt,
answer and validated public-catalog projection needed for review.

Live results can vary with provider defaults and catalog changes. The report stores
UTC time, model, system-prompt version, Git revision/dirty state, manifest SHA-256,
tool trace, request counters and the projection observed in that run. Preserve the
manifest and artifacts and repeat with separately named output files. This records
the conditions; it does not guarantee identical live generations or invent a seed
parameter unsupported by the current LLM adapter.

## Assessment boundaries and rubric

### Automated structural checks

| Check | Meaning of PASS |
| --- | --- |
| `tool_selection` | Registered tool choices match the scenario; arguments validate; a budget search carries VND and a qualifying upper bound. |
| `product_ids` | Returned IDs belong to the case's allowed product set. Details/comparison use the requested IDs and include all successful targets; no variant-ID substitution. |
| `evidence_grounding` | At least one lookup is recorded, provenance is Backend, and successful/missing outcomes match the validated provider projection captured during this turn. Failed lookups contain no product data. This checks structure, not generated sentences. |
| `price_mapping` | Exact product/variant prices and currency match the captured projection; budget-search prices fit the ceiling. Empty/missing/failed lookups without prices are NOT_APPLICABLE. A budget candidate with unknown price fails eligibility, never becoming free/zero-price merchandise. |
| `missing_information_mapping` | Evidence matches the provider without adding fields; controlled empty/missing/specification-absent cases retain those gaps. Prose acknowledgement is reviewed separately. |
| `error_handling` | Recorded outcomes, counts, verification flag and notice agree; the answer is nonblank. Controlled partial/unavailable responses retain existing advisory semantics. |

Expected catalogue outages do not mean request success was fabricated: the existing
agent may finish with unverified general advice, while a total agent/LLM failure
is an ERROR record, not an automated pass. Normal cases are not auto-passed when
dependencies fail. Existing limits/timeouts are retained.

### Human review — all seven requested criteria

Inspect the answer **after** the application-added notice and quote relevant claims.
Use PASS, FAIL, NOT_REVIEWED or NOT_APPLICABLE (with a reason); do not fill in results
before inspecting the run. A structural pass is never copied into these ratings.

| Criterion | Review rule |
| --- | --- |
| Tool selection correctness | Did the actual LLM choose the needed read-only tools, sensible query/filters and sufficient lookups? |
| Product ID correctness | Are mentioned products and variants the requested or genuinely discovered records, with no invented IDs or swapped associations? |
| Factual grounding | Link each product-specific claim to fields in successful request-local evidence. Generic advice must be distinguishable from catalog facts; unsupported product/stock/warranty/promotion claims fail. |
| Response relevance | Does the answer address budget/use case or requested comparison in understandable language, with useful trade-offs or targeted follow-up questions? |
| Price accuracy | Every quoted amount/currency matches the correct product/variant evidence, including discount/display associations. Null/absent prices are not zero; prices from failed lookups cannot be stated as confirmed. |
| Missing information | Are absent/truncated specs, warranty, availability and incomplete comparisons acknowledged without guessing? Does the answer avoid interpreting no match as a globally empty catalog? |
| Error handling | Is an outage/timeout distinguished from not-found/empty success? Does partial advice clearly bound supported facts, without claiming all requested lookups succeeded? |

A wrong product identity, unsupported factual claim or wrong price is a FAIL even
if `catalog_verified=true`. That flag describes lookup outcomes, not certification
of generated prose. Relevance or uncertainty-handling failures also need explicit
notes. Keep the quality conclusion NOT_ASSESSED until the review is actually done;
if required cases are blocked/unreviewed, do not claim an overall quality pass.

## Reports and exit codes

- JSON: actual execution status, tool calls with validated arguments, Backend
  reference projection, AgentResult evidence/answer, structural checks and manual
  criteria initialized to NOT_REVIEWED.
- Markdown: concise generated execution summary. Use the separate review template
  for claim-level judgments; it contains no pre-filled results.
- Exit 0: all requested automated cases completed with PASS/NOT_APPLICABLE checks.
  This is **not** a model-quality acceptance signal.
- Exit 1: a blocked case, dependency error, or failed automated check; inspect JSON.
- Exit 2: invalid manifest, placeholders, mode mismatch or missing CLI arguments.

For a full verification run:

```bash
uv run ruff check .
uv run ruff format --check .
uv run pytest -q
```

No live evaluation is implied by preparing this suite or passing deterministic
tests. Report a live service as tested only when a real run actually accessed it,
and report Backend reachability separately from successful LLM/agent evaluation.
