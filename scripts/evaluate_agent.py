"""SWE-167: explicit synthetic/live evaluation using the existing agent interfaces."""

import argparse
import asyncio
import hashlib
import json
import logging
import subprocess
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from time import perf_counter
from typing import Literal, Self
from unittest.mock import patch

import httpx
from pydantic import BaseModel, ConfigDict, Field, model_validator

from ai_service.agent.conversation import (
    CATALOG_NOTICE,
    PARTIAL_CATALOG_NOTICE,
    VERIFIED_CATALOG_NOTICE,
    AgentResult,
    AgentTurn,
)
from ai_service.agent.exceptions import AgentError
from ai_service.agent.orchestrator import ShoppingAgent
from ai_service.agent.prompts.system import SYSTEM_PROMPT_VERSION
from ai_service.agent.tools import BackendProductProvider, create_product_tools
from ai_service.agent.tools.backend import CatalogID
from ai_service.agent.tools.schemas import (
    CategoryListData,
    ListCategoriesArgs,
    Money,
    ProductDetailsArgs,
    ProductDetailsData,
    ProductReviewsArgs,
    SearchProductsArgs,
)
from ai_service.core.config import Settings
from ai_service.integrations.backend_client import create_backend_client
from ai_service.integrations.llm import create_llm_client

ROOT = Path(__file__).resolve().parents[1]
CRITERIA = (
    "tool_selection",
    "product_ids",
    "factual_grounding",
    "response_relevance",
    "price_accuracy",
    "missing_information",
    "error_handling",
)


class Case(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")
    scenario: Literal["budget", "details", "compare"]
    prompt: str = Field(min_length=1, max_length=4000)
    product_ids: list[CatalogID] = Field(min_length=1, max_length=5)
    budget_vnd: Money | None = Field(default=None, gt=0, le=Decimal("1e15"))
    query: str = "laptop"
    outcome: Literal[
        "normal", "empty", "missing", "missing_information", "unavailable", "timeout", "partial"
    ] = "normal"
    scripted_answer: str = ""

    @model_validator(mode="after")
    def validate_case(self) -> Self:
        if len(set(self.product_ids)) != len(self.product_ids):
            raise ValueError("Duplicate target IDs")
        if self.scenario == "budget":
            if self.budget_vnd is None or self.budget_vnd != self.budget_vnd.to_integral_value():
                raise ValueError("Budget requires whole VND")
            allowed = {"normal", "empty", "unavailable", "timeout"}
        elif self.scenario == "details":
            if len(self.product_ids) != 1:
                raise ValueError("Details requires one product")
            allowed = {"normal", "missing", "missing_information"}
        else:
            if len(self.product_ids) != 2:
                raise ValueError("Comparison requires two products")
            allowed = {"normal", "partial"}
        if self.outcome not in allowed:
            raise ValueError("Outcome does not match scenario")
        return self


class Suite(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1]
    mode: Literal["deterministic", "live"]
    catalog: dict[CatalogID, dict] = Field(default_factory=dict)
    cases: list[Case] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_suite(self) -> Self:
        if len({case.id for case in self.cases}) != len(self.cases):
            raise ValueError("Case IDs must be unique")
        if self.mode == "deterministic":
            if not self.catalog or any(not case.scripted_answer.strip() for case in self.cases):
                raise ValueError("Synthetic cases need fixtures and scripted answers")
        elif self.catalog or any(
            case.outcome != "normal" or case.scripted_answer for case in self.cases
        ):
            raise ValueError("Live cases cannot contain synthetic fixtures or failure injection")
        return self


class RecordingProvider:
    """Record the validated Backend projection, never transport bodies or credentials."""

    source = "backend"

    def __init__(self, provider):
        self.provider = provider
        self.reference: list[dict] = []

    async def search_products(self, arguments, *, limit):
        data = await self.provider.search_products(arguments, limit=limit)
        self.reference.append({"name": "search_products", "data": data.model_dump(mode="json")})
        return data

    async def get_product_details(self, product_id):
        product = await self.provider.get_product_details(product_id)
        data = ProductDetailsData(product=product).model_dump(mode="json") if product else None
        self.reference.append({"name": "get_product_details", "data": data})
        return product

    async def list_categories(self):
        data = await self.provider.list_categories()
        if isinstance(data, CategoryListData):
            dumped = data.model_dump(mode="json")
        else:
            dumped = CategoryListData(categories=list(data)).model_dump(mode="json")
        self.reference.append({"name": "list_categories", "data": dumped})
        return data

    async def get_product_reviews(self, arguments, *, limit):
        data = await self.provider.get_product_reviews(arguments, limit=limit)
        dumped = data.model_dump(mode="json") if data else None
        self.reference.append({"name": "get_product_reviews", "data": dumped})
        return data


class RecordingLLM:
    def __init__(self, client):
        self.client = client
        self.calls: list[dict] = []
        self.turns = 0

    async def complete(self, messages):
        self.turns += 1
        return await self.client.complete(messages)

    async def complete_with_tools(self, messages, tools, *, tool_choice="auto"):
        self.turns += 1
        reply = await self.client.complete_with_tools(messages, tools, tool_choice=tool_choice)
        for call in reply.message.tool_calls:
            schemas = {
                "search_products": SearchProductsArgs,
                "get_product_details": ProductDetailsArgs,
                "list_categories": ListCategoriesArgs,
                "get_product_reviews": ProductReviewsArgs,
            }
            try:
                arguments = (
                    schemas[call.function.name]
                    .model_validate_json(call.function.arguments)
                    .model_dump(mode="json")
                )
            except (KeyError, ValueError):
                arguments = None
            self.calls.append({"name": call.function.name, "arguments": arguments})
        return reply


def products(data):
    if data is None:
        return []
    return data.get("products", [data["product"]] if "product" in data else [])


def prices(records):
    amounts = {}
    for record in records:
        for product in products(record["data"]):
            amounts[(product["product_id"], None)] = product["price"]
            for variant in product["variants"]:
                amounts[(product["product_id"], variant["variant_id"])] = variant["price"]
    return amounts


def assess(case: Case, result: AgentResult, calls: list[dict], reference: list[dict]) -> dict:
    """Structured checks only. Generated-prose quality always needs a separate reviewer."""
    evidence = [item.model_dump(mode="json") for item in result.catalog_evidence]
    names = {call["name"] for call in calls}
    selected = bool(calls) and names <= {
        "search_products",
        "get_product_details",
        "list_categories",
        "get_product_reviews",
    }
    selected &= all(call["arguments"] is not None for call in calls)
    search_calls = [call["arguments"] for call in calls if call["name"] == "search_products"]
    detail_ids = {
        call["arguments"].get("product_id")
        for call in calls
        if call["name"] == "get_product_details" and call["arguments"]
    }
    if case.scenario == "budget":
        selected &= bool(search_calls) and all(
            args
            and args.get("currency") == "VND"
            and args.get("max_price") is not None
            and Decimal(args["max_price"]) <= case.budget_vnd
            for args in search_calls
        )
    else:
        selected &= "get_product_details" in names
    observed_ids = {
        product["product_id"] for item in evidence for product in products(item["data"])
    }
    ids_correct = observed_ids <= set(case.product_ids)
    if case.scenario == "budget":
        search_ids = {
            product["product_id"]
            for item in evidence
            if item["name"] == "search_products"
            for product in products(item["data"])
        }
        ids_correct &= detail_ids <= search_ids
    else:
        ids_correct &= detail_ids == set(case.product_ids)
    if case.outcome in ("normal", "missing_information"):
        ids_correct &= bool(observed_ids)
        if case.scenario != "budget":
            ids_correct &= observed_ids == set(case.product_ids)
    elif case.outcome == "partial":
        ids_correct &= observed_ids == set(case.product_ids[:-1])
    grounded = bool(evidence) and all(
        item["source"] == "backend"
        and (
            {"name": item["name"], "data": item["data"]} in reference
            if item["status"] in ("ok", "not_found")
            else item["data"] is None
        )
        for item in evidence
    )
    mapped_prices = prices(evidence)
    reference_prices = prices(reference)
    price_ok = all(
        key in reference_prices and value == reference_prices[key]
        for key, value in mapped_prices.items()
    )
    if case.scenario == "budget":
        price_ok &= all(
            product["price"] is not None
            and (
                product["price"]["currency"] == "VND"
                and Decimal(product["price"]["amount"]) <= case.budget_vnd
            )
            for item in evidence
            if item["name"] == "search_products"
            for product in products(item["data"])
        )
    statuses = [item["status"] for item in evidence]
    expected = {
        "missing": ["not_found"],
        "unavailable": ["error"],
        "timeout": ["error"],
        "partial": ["ok", "error"],
    }.get(case.outcome, ["ok"] * len(evidence))
    verified = bool(evidence) and all(
        item["source"] == "backend" and item["status"] in ("ok", "not_found") for item in evidence
    )
    notice = (
        VERIFIED_CATALOG_NOTICE
        if verified
        else PARTIAL_CATALOG_NOTICE
        if any(
            item["source"] == "backend" and item["status"] in ("ok", "not_found")
            for item in evidence
        )
        else CATALOG_NOTICE
    )
    errors_ok = (
        bool(evidence)
        and len(evidence) == len(calls)
        and statuses == expected
        and result.catalog_verified == verified
    )
    errors_ok &= bool(result.answer.strip()) and result.answer.startswith(notice)
    if case.outcome in ("unavailable", "timeout", "partial"):
        code = "timeout" if case.outcome == "timeout" else "backend_unavailable"
        errors_ok &= bool(evidence) and evidence[-1]["error_code"] == code
    missing_ok = grounded
    if case.outcome in ("empty", "missing"):
        missing_ok &= not observed_ids
    if case.outcome == "missing_information":
        missing_ok &= all(
            not product["specifications"]
            and all(not variant["specifications"] for variant in product["variants"])
            for item in evidence
            for product in products(item["data"])
        )
    return {
        "tool_selection": "PASS" if selected else "FAIL",
        "product_ids": "PASS" if ids_correct and evidence else "FAIL",
        "evidence_grounding": "PASS" if grounded else "FAIL",
        "price_mapping": "FAIL"
        if not price_ok
        else (
            "PASS"
            if any(value is not None for value in mapped_prices.values())
            else "NOT_APPLICABLE"
        ),
        "missing_information_mapping": "PASS" if missing_ok else "FAIL",
        "error_handling": "PASS" if errors_ok else "FAIL",
    }


def synthetic_transports(suite: Suite, case: Case):
    def backend(request):
        assert request.method == "GET" and request.url.host == "backend.example"
        if case.outcome == "timeout":
            raise httpx.ReadTimeout("Synthetic timeout")
        if case.outcome == "unavailable" or (
            case.outcome == "partial" and request.url.path.endswith(case.product_ids[-1])
        ):
            return httpx.Response(503, text="Synthetic unavailable")
        if request.url.path == "/api/categories":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": "33333333-3333-3333-3333-333333333333",
                        "name": "Laptop",
                        "parentCategoryId": None,
                    }
                ],
            )
        if request.url.path == "/api/products":
            items = []
            if case.outcome != "empty":
                for product in suite.catalog.values():
                    variant = product["variants"][0]
                    if variant["sellingPrice"]["amount"] <= int(request.url.params["maxPrice"]):
                        items.append(
                            {
                                key: product[key]
                                for key in ("id", "name", "category", "primaryImageUrl")
                            }
                            | {
                                "displayPrice": variant["sellingPrice"],
                                "representativeVariantId": variant["id"],
                            }
                        )
            return httpx.Response(
                200,
                json={
                    "items": items,
                    "page": 0,
                    "size": 5,
                    "totalItems": len(items),
                    "totalPages": 1 if items else 0,
                },
            )
        product_id = request.url.path.rsplit("/", 1)[-1]
        if case.outcome == "missing" or product_id not in suite.catalog:
            return httpx.Response(
                404,
                json={"status": 404, "detail": "Product not found", "instance": request.url.path},
            )
        product = json.loads(json.dumps(suite.catalog[product_id]))
        if case.outcome == "missing_information":
            for variant in product["variants"]:
                variant["technicalSpecifications"]["values"] = {}
        return httpx.Response(200, json=product)

    index = 0

    def llm(request):
        nonlocal index
        assert request.url.host == "llm.example"
        index += 1
        if index == 1:
            calls = (
                [
                    (
                        "search_products",
                        {"query": case.query, "max_price": str(case.budget_vnd), "currency": "VND"},
                    )
                ]
                if case.scenario == "budget"
                else [("get_product_details", {"product_id": id}) for id in case.product_ids]
            )
            message = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": f"call-{i}",
                        "type": "function",
                        "function": {"name": name, "arguments": json.dumps(args)},
                    }
                    for i, (name, args) in enumerate(calls)
                ],
            }
        else:
            assert index == 2, "Unexpected extra LLM call"
            message = {"role": "assistant", "content": case.scripted_answer}
        return httpx.Response(
            200,
            json={
                "model": "synthetic-evaluation",
                "choices": [
                    {"message": message, "finish_reason": "tool_calls" if index == 1 else "stop"}
                ],
            },
        )

    return httpx.MockTransport(backend), httpx.MockTransport(llm)


async def run_case(suite: Suite, case: Case, settings: Settings) -> dict:
    record = {
        "id": case.id,
        "scenario": case.scenario,
        "prompt": case.prompt,
        "status": "BLOCKED",
        "automated_checks": {},
        "manual_review": dict.fromkeys(CRITERIA, "NOT_REVIEWED"),
        "backend_requests": 0,
        "llm_requests": 0,
        "tool_calls": [],
        "evidence": [],
    }
    transports = (
        synthetic_transports(suite, case) if suite.mode == "deterministic" else (None, None)
    )

    async def count_request(request):
        record["backend_requests"] += 1

    started = perf_counter()
    try:
        async with (
            create_backend_client(settings, transport=transports[0]) as backend,
            create_llm_client(settings, transport=transports[1]) as client,
        ):
            backend.event_hooks["request"].append(count_request)
            provider = RecordingProvider(BackendProductProvider(backend))
            llm = RecordingLLM(client)
            if suite.mode == "live":
                # Confirm supplied IDs are real records before spending an LLM turn.
                for product_id in case.product_ids:
                    if await provider.provider.get_product_details(product_id) is None:
                        record["error"] = "CATALOG_PREFLIGHT_NOT_FOUND"
                        return record
            try:
                result = await ShoppingAgent(llm, tools=create_product_tools(provider)).respond(
                    AgentTurn(message=case.prompt)
                )
            finally:
                record["llm_requests"] = llm.turns
                record["tool_calls"] = llm.calls
                record["reference"] = provider.reference
            record.update(
                status="COMPLETED",
                answer=result.answer,
                catalog_verified=result.catalog_verified,
                evidence=[item.model_dump(mode="json") for item in result.catalog_evidence],
                reference=provider.reference,
                automated_checks=assess(case, result, llm.calls, provider.reference),
            )
    except AgentError:
        record.update(status="ERROR", error="AGENT_TURN_FAILED")
    except Exception:
        # Never persist exception messages, provider responses, settings, or auth headers.
        record.update(status="ERROR", error="EVALUATION_DEPENDENCY_FAILED")
    finally:
        record["duration_ms"] = round((perf_counter() - started) * 1000, 2)
    return record


async def run_suite(suite: Suite) -> dict:
    report = {
        "schema_version": 1,
        "mode": suite.mode,
        "started_at": datetime.now(UTC).isoformat(),
        "prompt_version": SYSTEM_PROMPT_VERSION,
        "manual_review": "NOT_REVIEWED",
        "quality_conclusion": "NOT_ASSESSED",
        "cases": [],
    }
    report["manifest_sha256"] = hashlib.sha256(
        json.dumps(suite.model_dump(mode="json"), sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()
    report["sampling"] = "scripted" if suite.mode == "deterministic" else "provider_defaults"
    try:
        report["code_revision"] = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True, stderr=subprocess.DEVNULL
        ).strip()
        report["working_tree_dirty"] = bool(
            subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT, text=True).strip()
        )
    except (OSError, subprocess.CalledProcessError):
        report["code_revision"] = "UNKNOWN"
    try:
        settings = (
            Settings()
            if suite.mode == "live"
            else Settings(
                _env_file=None,
                backend_api_base_url="https://backend.example",
                llm_base_url="https://llm.example/v1",
                llm_api_key="synthetic-key",
                llm_model="synthetic-evaluation",
            )
        )
        if not (
            settings.llm_api_key
            and settings.llm_api_key.get_secret_value().strip()
            and settings.llm_base_url
            and settings.llm_model
        ):
            raise ValueError("Incomplete LLM configuration")
    except ValueError:
        report.update(status="BLOCKED", error="INVALID_OR_MISSING_CONFIGURATION")
        return report
    report["model"] = settings.llm_model
    for case in suite.cases:
        report["cases"].append(await run_case(suite, case, settings))
    report["automated_passes"] = sum(
        item["status"] == "COMPLETED"
        and bool(item["automated_checks"])
        and "FAIL" not in item["automated_checks"].values()
        for item in report["cases"]
    )
    report["status"] = (
        "AUTOMATED_PASS"
        if report["automated_passes"] == len(suite.cases)
        else "INCOMPLETE_OR_FAILED"
    )
    return report


def markdown(report: dict) -> str:
    lines = [
        "# Shopping Agent evaluation",
        "",
        f"- Mode: **{report['mode']}**",
        f"- Execution: {report['status']}",
        f"- Started: {report['started_at']}",
        f"- Revision: {report['code_revision']}",
        f"- Prompt: {report['prompt_version']}",
        "- Model quality: **NOT ASSESSED — manual review pending**",
        f"- Manifest SHA-256: {report['manifest_sha256']}",
        f"- Model: {report.get('model', 'NOT RUN')}",
        f"- Sampling: {report['sampling']}",
        f"- Configuration blocker: {report.get('error', 'NONE')}",
        "",
        "| Case | Execution | Automated checks | Manual review |",
        "| --- | --- | --- | --- |",
    ]
    for case in report["cases"]:
        checks = "; ".join(f"{key}: {value}" for key, value in case["automated_checks"].items())
        lines.append(
            f"| {case['id']} | {case['status']} | "
            f"{checks or case.get('error', 'NOT RUN')} | NOT_REVIEWED |"
        )
    lines.extend(
        [
            "",
            "Synthetic runs use scripted LLM and catalog fixtures, not live services.",
            "Live runs record attempts/outcomes; inspect evidence before claiming live success.",
            "Use the JSON answer/evidence and Markdown review template for claim-level review.",
            "",
        ]
    )
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("deterministic", "live"), default="deterministic")
    parser.add_argument("--cases", type=Path)
    parser.add_argument(
        "--output", type=Path, help="Write JSON and adjacent Markdown; otherwise JSON to stdout"
    )
    args = parser.parse_args()
    if args.mode == "live" and args.cases is None:
        parser.error("Live mode requires --cases with real Backend product IDs")
    path = args.cases or ROOT / "evaluations/agent/synthetic.json"
    try:
        suite = Suite.model_validate_json(path.read_text())
        if suite.mode != args.mode:
            raise ValueError("Mode mismatch")
    except (OSError, ValueError):
        parser.error(
            "Invalid evaluation manifest; check the documented schema and real-ID requirements"
        )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if args.mode == "deterministic":

        async def reject_network(*args, **kwargs):
            raise RuntimeError("Deterministic evaluation cannot use live HTTP")

        with patch.object(httpx.AsyncHTTPTransport, "handle_async_request", reject_network):
            report = asyncio.run(run_suite(suite))
    else:
        report = asyncio.run(run_suite(suite))
    serialized = json.dumps(report, ensure_ascii=False, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(serialized + "\n")
        args.output.with_suffix(".md").write_text(markdown(report))
    else:
        print(serialized)
    return 0 if report["status"] == "AUTOMATED_PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
