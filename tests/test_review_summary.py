"""Unit tests for product detail AI review summary endpoint and caching."""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal

import pytest

from ai_service.agent.review_summary import (
    clear_review_summary_cache,
    summarize_product_reviews,
)
from ai_service.agent.tools.schemas import (
    ProductReviewItem,
    ProductReviewsArgs,
    ProductReviewsData,
)
from ai_service.integrations.llm.schemas import AssistantMessage, LLMMessage, LLMResponse


class _FakeProvider:
    def __init__(self, data: ProductReviewsData | None) -> None:
        self._data = data
        self.calls = 0

    async def get_product_reviews(
        self, args: ProductReviewsArgs, *, limit: int = 5
    ) -> ProductReviewsData | None:
        self.calls += 1
        return self._data


class _FakeLLM:
    def __init__(self, reply_text: str) -> None:
        self._reply_text = reply_text
        self.calls = 0

    async def complete(self, messages: Sequence[LLMMessage]) -> LLMResponse:
        self.calls += 1
        return LLMResponse(
            message=AssistantMessage(role="assistant", content=self._reply_text),
            model="gpt-4.1-mini",
            finish_reason="stop",
        )


@pytest.mark.anyio
async def test_summarize_product_reviews_caches_llm_result() -> None:
    clear_review_summary_cache()
    reviews_data = ProductReviewsData(
        product_id="p-1",
        average_rating=Decimal("4.8"),
        review_count=12,
        sampled_review_count=2,
        verified_purchase_count=2,
        positive_sample_count=2,
        critical_sample_count=0,
        reviews=[
            ProductReviewItem(rating=5, comment="Pin trâu, màn hình đẹp.", verified_purchase=True),
            ProductReviewItem(
                rating=4, comment="Hơi nặng nhưng chạy mượt.", verified_purchase=True
            ),
        ],
    )
    provider = _FakeProvider(reviews_data)
    llm = _FakeLLM(
        '{"summary": "Khách hàng đánh giá cao pin lâu và hiệu năng mượt.", '
        '"pros": ["Pin trâu", "Màn hình đẹp"], "cons": ["Hơi nặng"]}'
    )

    first = await summarize_product_reviews("p-1", provider=provider, llm_client=llm)  # type: ignore[arg-type]
    assert first.has_reviews is True
    assert first.cached is False
    assert first.pros == ["Pin trâu", "Màn hình đẹp"]
    assert first.cons == ["Hơi nặng"]
    assert provider.calls == 1
    assert llm.calls == 1

    second = await summarize_product_reviews("p-1", provider=provider, llm_client=llm)  # type: ignore[arg-type]
    assert second.cached is True
    assert second.summary == first.summary
    assert provider.calls == 1
    assert llm.calls == 1


@pytest.mark.anyio
async def test_summarize_product_reviews_skips_llm_when_no_reviews() -> None:
    clear_review_summary_cache()
    provider = _FakeProvider(None)
    llm = _FakeLLM("{}")

    result = await summarize_product_reviews("p-empty", provider=provider, llm_client=llm)  # type: ignore[arg-type]
    assert result.has_reviews is False
    assert result.summary == ""
    assert llm.calls == 0
