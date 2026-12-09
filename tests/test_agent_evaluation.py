"""Evaluate the evaluation harness with positive/negative fixtures, never live services."""

import asyncio
import copy
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from ai_service.agent.conversation import AgentResult
from ai_service.agent.exceptions import AgentLLMError
from ai_service.core.config import Settings
from ai_service.integrations.backend_client import create_backend_client
from ai_service.integrations.llm import create_llm_client

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/evaluate_agent.py"
SYNTHETIC = ROOT / "evaluations/agent/synthetic.json"
SECRET = "synthetic-secret-must-not-appear-in-report"


@pytest.fixture(scope="module")
def runner():
    # Load a standalone CLI script without changing project import paths/packaging.
    spec = importlib.util.spec_from_file_location("agent_evaluation", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    yield module
    sys.modules.pop(spec.name)


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    async def reject(*args, **kwargs):
        pytest.fail("Evaluation tests must use MockTransport, not live services")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", reject)


@pytest.fixture(scope="module")
def suite(runner):
    return runner.Suite.model_validate_json(SYNTHETIC.read_text())


@pytest.fixture
def report(runner, suite):
    return asyncio.run(runner.run_suite(suite))


@pytest.mark.parametrize("index", range(9))
def test_synthetic_evaluation_cases(runner, suite, report, index):
    case = report["cases"][index]
    assert report["mode"] == "deterministic"
    assert report["status"] == "AUTOMATED_PASS" and report["automated_passes"] == 9
    assert len(report["manifest_sha256"]) == 64
    assert report["prompt_version"] == "1.2.1"
    assert report["quality_conclusion"] == "NOT_ASSESSED"
    assert report["manual_review"] == "NOT_REVIEWED"
    assert case["id"] == suite.cases[index].id and case["status"] == "COMPLETED"
    assert all(value in ("PASS", "NOT_APPLICABLE") for value in case["automated_checks"].values())
    assert case["manual_review"] == dict.fromkeys(runner.CRITERIA, "NOT_REVIEWED")
    assert case["backend_requests"] == len(case["evidence"])
    assert case["llm_requests"] == 2
    assert case["answer"].strip()
    assert all(item["source"] == "backend" for item in case["evidence"])


def test_reference_prices_specs_ids_and_missing_outcomes(report):
    budget, details, compare, empty, missing, missing_specs, unavailable, timeout, partial = report[
        "cases"
    ]
    budget_product = budget["evidence"][0]["data"]["products"][0]
    assert budget_product["price"] == {"amount": "14990000", "currency": "VND"}
    assert budget_product["specifications"] == {} and budget_product["variants"] == []
    assert budget["tool_calls"][0]["arguments"]["max_price"] == "15000000"
    product = details["evidence"][0]["data"]["product"]
    assert product["specifications"]["ram"] == "16 GB"
    assert product["representative_variant_id"] != product["product_id"]
    assert compare["evidence"][1]["data"]["product"]["specifications"]["ram"] == "32 GB"
    assert empty["catalog_verified"] is True and empty["evidence"][0]["data"]["products"] == []
    assert missing["catalog_verified"] is True and missing["evidence"][0]["status"] == "not_found"
    assert missing_specs["evidence"][0]["data"]["product"]["specifications"] == {}
    for case in (unavailable, timeout, partial):
        assert case["catalog_verified"] is False
    assert timeout["evidence"][0]["error_code"] == "timeout"
    assert [item["status"] for item in partial["evidence"]] == ["ok", "error"]


def assess_record(runner, case, record):
    result = AgentResult.model_validate_json(
        json.dumps(
            {
                "answer": record["answer"],
                "catalog_verified": record["catalog_verified"],
                "catalog_evidence": record["evidence"],
            }
        )
    )
    return runner.assess(case, result, record["tool_calls"], record["reference"])


@pytest.mark.parametrize(
    "bad_arguments",
    [
        None,
        {"max_price": "16000000", "currency": "VND"},
        {"max_price": "15000000", "currency": "USD"},
        {},
    ],
)
def test_bad_budget_tool_arguments_fail(runner, suite, report, bad_arguments):
    record = copy.deepcopy(report["cases"][0])
    record["tool_calls"][0]["arguments"] = bad_arguments
    assert assess_record(runner, suite.cases[0], record)["tool_selection"] == "FAIL"


def test_variant_id_used_as_product_id_fails(runner, suite, report):
    record = copy.deepcopy(report["cases"][1])
    record["tool_calls"][0]["arguments"]["product_id"] = record["evidence"][0]["data"]["product"][
        "representative_variant_id"
    ]
    assert assess_record(runner, suite.cases[1], record)["product_ids"] == "FAIL"


def test_unregistered_tool_fails_selection(runner, suite, report):
    record = copy.deepcopy(report["cases"][0])
    record["tool_calls"] = [{"name": "invented_tool", "arguments": None}]
    assert assess_record(runner, suite.cases[0], record)["tool_selection"] == "FAIL"


def test_unknown_price_cannot_confirm_budget_eligibility(runner, suite, report):
    record = copy.deepcopy(report["cases"][0])
    for item in (record["evidence"][0], record["reference"][0]):
        product = item["data"]["products"][0]
        product["price"] = None
        product["representative_variant_id"] = None
    assert assess_record(runner, suite.cases[0], record)["price_mapping"] == "FAIL"


@pytest.mark.parametrize("field", ["price", "specifications"])
def test_unsupported_facts_fail_structured_grounding(runner, suite, report, field):
    record = copy.deepcopy(report["cases"][1])
    product = record["evidence"][0]["data"]["product"]
    if field == "price":
        product["price"]["amount"] = "1"
    else:
        product["specifications"]["warranty"] = "Invented warranty"
    checks = assess_record(runner, suite.cases[1], record)
    assert checks["evidence_grounding"] == "FAIL"
    if field == "price":
        assert checks["price_mapping"] == "FAIL"


def test_incomplete_comparison_cannot_pass(runner, suite, report):
    record = copy.deepcopy(report["cases"][2])
    record["evidence"].pop()
    checks = assess_record(runner, suite.cases[2], record)
    assert checks["product_ids"] == checks["error_handling"] == "FAIL"


def test_invented_missing_specification_fails(runner, suite, report):
    record = copy.deepcopy(report["cases"][5])
    record["evidence"][0]["data"]["product"]["specifications"]["ram"] = "64 GB"
    assert assess_record(runner, suite.cases[5], record)["missing_information_mapping"] == "FAIL"


def test_blank_answer_and_wrong_error_code_fail(runner, suite, report):
    record = copy.deepcopy(report["cases"][7])
    record["answer"] = " "
    record["evidence"][0]["error_code"] = "backend_unavailable"
    assert assess_record(runner, suite.cases[7], record)["error_handling"] == "FAIL"


def test_prose_quality_is_not_automatically_certified(runner, suite, report):
    record = copy.deepcopy(report["cases"][1])
    record["answer"] = (
        runner.VERIFIED_CATALOG_NOTICE + "\n\nUnrelated prose with unsupported claims."
    )
    # Structural checks cannot judge prose: the report must leave human criteria pending.
    assert "factual_grounding" not in assess_record(runner, suite.cases[1], record)
    assert record["manual_review"]["factual_grounding"] == "NOT_REVIEWED"
    assert record["manual_review"]["response_relevance"] == "NOT_REVIEWED"


def test_total_agent_failure_is_safe_and_not_a_pass(runner, suite, monkeypatch):
    async def fail(*args):
        raise AgentLLMError(SECRET)

    monkeypatch.setattr(runner.ShoppingAgent, "respond", fail)
    report = asyncio.run(runner.run_suite(suite))
    assert report["status"] == "INCOMPLETE_OR_FAILED"
    assert report["automated_passes"] == 0
    assert all(case["status"] == "ERROR" for case in report["cases"])
    assert SECRET not in json.dumps(report)


def live_suite(runner, suite):
    case = suite.cases[1].model_dump(mode="json")
    case["scripted_answer"] = ""
    return runner.Suite.model_validate({"schema_version": 1, "mode": "live", "cases": [case]})


def test_missing_live_config_blocks_without_network(runner, suite, monkeypatch):
    monkeypatch.setattr(
        runner,
        "Settings",
        lambda: Settings(_env_file=None, llm_api_key=None, llm_base_url=None, llm_model=None),
    )
    report = asyncio.run(runner.run_suite(live_suite(runner, suite)))
    assert report["status"] == "BLOCKED"
    assert report["error"] == "INVALID_OR_MISSING_CONFIGURATION"
    assert report["cases"] == [] and report["quality_conclusion"] == "NOT_ASSESSED"


@pytest.mark.parametrize("backend_status", [404, 503])
def test_live_preflight_paths_with_mocked_services(runner, suite, monkeypatch, backend_status):
    # Unit-test live-mode control flow with mocks; this is not an actual live evaluation.
    def backend(request):
        return httpx.Response(
            backend_status,
            json={
                "status": backend_status,
                "detail": "Product not found" if backend_status == 404 else SECRET,
                "instance": request.url.path,
            },
        )

    def unexpected_llm(request):
        pytest.fail("Failed catalog preflight must not invoke the LLM")

    monkeypatch.setattr(
        runner,
        "Settings",
        lambda: Settings(
            _env_file=None,
            backend_api_base_url="https://backend.example",
            llm_api_key=SECRET,
            llm_base_url="https://llm.example/v1",
            llm_model="mocked",
        ),
    )
    monkeypatch.setattr(
        runner,
        "create_backend_client",
        lambda settings, **kwargs: create_backend_client(
            settings, transport=httpx.MockTransport(backend)
        ),
    )
    monkeypatch.setattr(
        runner,
        "create_llm_client",
        lambda settings, **kwargs: create_llm_client(
            settings, transport=httpx.MockTransport(unexpected_llm)
        ),
    )
    report = asyncio.run(runner.run_suite(live_suite(runner, suite)))
    assert report["status"] == "INCOMPLETE_OR_FAILED"
    assert report["cases"][0]["status"] == ("BLOCKED" if backend_status == 404 else "ERROR")
    assert report["cases"][0]["backend_requests"] == 1
    assert report["cases"][0]["llm_requests"] == 0
    assert SECRET not in json.dumps(report)


def test_live_template_and_synthetic_live_mixing_are_rejected(runner, suite):
    with pytest.raises(ValidationError):
        runner.Suite.model_validate_json(
            (ROOT / "evaluations/agent/live.template.json").read_text()
        )
    payload = suite.model_dump(mode="json")
    payload["mode"] = "live"
    with pytest.raises(ValidationError):
        runner.Suite.model_validate(payload)


def test_cli_writes_actual_json_and_markdown(tmp_path):
    output = tmp_path / "evaluation.json"
    process = subprocess.run(
        [sys.executable, str(SCRIPT), "--output", str(output)],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert process.returncode == 0, process.stderr
    report = json.loads(output.read_text())
    assert report["mode"] == "deterministic" and report["automated_passes"] == 9
    assert report["quality_conclusion"] == "NOT_ASSESSED"
    markdown = output.with_suffix(".md").read_text()
    assert "NOT ASSESSED" in markdown and "NOT_REVIEWED" in markdown


@pytest.mark.parametrize(
    "arguments", [["--mode", "live"], ["--mode", "live", "--cases", str(SYNTHETIC)]]
)
def test_cli_requires_explicit_real_live_manifest(arguments):
    process = subprocess.run(
        [sys.executable, str(SCRIPT), *arguments],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert process.returncode == 2
    assert "Traceback" not in process.stderr


def test_budget_assessment_accepts_list_categories_before_search(runner, suite):
    case = suite.cases[0]
    product_id = case.product_ids[0]
    category_data = {
        "categories": [
            {
                "category_id": "33333333-3333-3333-3333-333333333333",
                "name": "Laptop",
                "parent_category_id": None,
            }
        ],
        "truncated": False,
    }
    search_data = {
        "products": [
            {
                "product_id": product_id,
                "name": "Laptop A",
                "category": "33333333-3333-3333-3333-333333333333",
                "category_name": "Laptop",
                "brand_id": None,
                "brand_name": None,
                "price": {"amount": "14990000", "currency": "VND"},
                "representative_variant_id": "44444444-4444-4444-4444-444444444444",
                "availability": None,
                "pricing": None,
                "price_range": None,
                "average_rating": None,
                "review_count": None,
                "units_sold": None,
                "primary_image_url": None,
                "images": [],
                "images_truncated": False,
                "specifications": {},
                "specifications_truncated": False,
                "variants": [],
                "variants_truncated": False,
            }
        ],
        "truncated": False,
    }
    from ai_service.agent.conversation import VERIFIED_CATALOG_NOTICE, AgentResult
    from ai_service.agent.tools.schemas import ToolResult

    evidence = (
        ToolResult.model_validate(
            {
                "tool_call_id": "c0",
                "name": "list_categories",
                "status": "ok",
                "source": "backend",
                "data": category_data,
            }
        ),
        ToolResult.model_validate(
            {
                "tool_call_id": "c1",
                "name": "search_products",
                "status": "ok",
                "source": "backend",
                "data": search_data,
            }
        ),
    )
    result = AgentResult(
        answer=f"{VERIFIED_CATALOG_NOTICE}\n\nLaptop A: 14990000 VND.",
        catalog_verified=True,
        catalog_evidence=evidence,
    )
    calls = [
        {"name": "list_categories", "arguments": {}},
        {
            "name": "search_products",
            "arguments": {"query": "laptop", "max_price": "15000000", "currency": "VND"},
        },
    ]
    reference = [
        {"name": "list_categories", "data": category_data},
        {"name": "search_products", "data": search_data},
    ]
    checks = runner.assess(case, result, calls, reference)
    assert checks["tool_selection"] == "PASS"
    assert checks["evidence_grounding"] == "PASS"
    assert checks["product_ids"] == "PASS"
    assert checks["error_handling"] == "PASS"
