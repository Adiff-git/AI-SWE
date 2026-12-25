# CLAUDE.md (`ai_service` / AI-SWE)

Python 3.12 (`uv`) FastAPI service for the Chạm Tech shopping AI agent and recommendation engine.

## Core Commands
- **Run dev server (local):**
  `PYTHONPATH=src BACKEND_API_BASE_URL=http://127.0.0.1:18081 uv run python -m uvicorn ai_service.main:app --host 0.0.0.0 --port 8000`
  *(Use `uv run python -m uvicorn`, not `.venv/bin/uvicorn`, to avoid stale shebang issues.)*
- **Lint & Format (run after every edit):**
  `uv run ruff check .`
  `uv run ruff format --check .`
- **Targeted Tests:**
  `uv run pytest tests/<test_file>.py -v`
- **Full Test Suite:**
  `uv run pytest -q`
- **Agent Evaluation (when changing prompts/tools/orchestrator):**
  `uv run python scripts/evaluate_agent.py`

## Architecture & Data Flow
Request flow: `Frontend-SWE` → `Backend-SWE` (`/api/chat`) → `AI-SWE` (`/api/v1/chat` or `/api/v1/chat/stream`) → LLM + read-only Backend catalog/cart/voucher tools.

- `src/ai_service/main.py` & `api/v1/`: FastAPI entrypoint, health checks, `/api/v1/chat`, `/api/v1/chat/stream` (SSE).
- `src/ai_service/agent/orchestrator.py`: `ShoppingAgent` tool-calling loop (`MAX_TOOL_ROUNDS = 7`, `MAX_TOOL_CALLS = 16`, `MAX_INPUT_CHARS = 48_000`, `MAX_TOOL_CONTEXT_CHARS = 120_000`).
- `src/ai_service/agent/service.py`: Maps `ChatRequest` → `AgentTurn` → `ChatResponse` (`product_ids`, `recommended_product_ids`, `pending_actions`, `quick_replies`).
- `src/ai_service/agent/prompts/`: Versioned system prompt (`system.py`) and role-safe message builder (`builder.py`).
- `src/ai_service/agent/tools/`: Allowlisted typed `ToolRegistry` (`registry.py`), strict Pydantic tool DTOs (`schemas.py`), product/bundle tools (`products.py`), and Backend HTTP providers (`backend.py`).
- `src/ai_service/integrations/llm/`: OpenAI-compatible async client (`client.py`) and message schemas (`schemas.py`).
- `src/ai_service/recommendation/`: Hybrid recommendation engine (`engine.py`, `inference.py`, `internal_router.py`).
- `docs/`: API contracts (`docs/api-contracts.md`) — check before changing HTTP schemas.

## Mandatory Conventions
- **Strict typing & schemas:** Always use Python 3.12 type hints. Preserve `ConfigDict(strict=True, extra="forbid")` across `agent/schemas.py` and `agent/tools/schemas.py`. Never represent money as `float` (always `Decimal`).
- **Read-only tool boundary:** Tools in `ToolRegistry` are read-only or return `PendingActionData` proposals (`ADD_TO_CART`, `APPLY_VOUCHER`, `PLACE_ORDER`) for user confirmation — never mutate cart/orders directly from `AI-SWE`.
- **Tests required:** Update or add unit tests in `tests/` matching the modified module (repo uses `pytest` + `anyio`, i.e., `@pytest.mark.anyio`, not `pytest-asyncio`).
- **Dependencies:** Do NOT add new packages or modify `uv.lock` unless explicitly asked.
- **Secrets & scope:** Never commit `.env` or API keys. Never edit files in sibling `Backend-SWE/` repo.
- **Verification:** Always run `uv run ruff check .`, `uv run ruff format --check .`, and `uv run pytest -q` before finishing.
