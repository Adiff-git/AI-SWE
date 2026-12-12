"""Tests for voucher evaluation and confirmation-gated shopping action proposals."""

import asyncio
import json
from collections.abc import Sequence
from decimal import Decimal
from typing import Literal

from ai_service.agent.orchestrator import ShoppingAgent
from ai_service.agent.schemas import ChatRequest
from ai_service.agent.service import chat
from ai_service.agent.tools.registry import ToolRegistry
from ai_service.agent.tools.schemas import FindBestVoucherArgs, VoucherCandidate
from ai_service.agent.tools.shopping_actions import (
    evaluate_vouchers,
    register_shopping_action_tools,
)
from ai_service.integrations.llm import (
    LLMMessage,
    LLMResponse,
    ToolAssistantMessage,
    ToolCall,
    ToolConversationMessage,
    ToolDefinition,
    ToolFunction,
    ToolLLMResponse,
)


class ScriptedActionLLM:
    def __init__(self, *replies: ToolLLMResponse) -> None:
        self.replies = list(replies)

    async def complete(self, messages: Sequence[LLMMessage]) -> LLMResponse:
        raise AssertionError("Tool mode expected")

    async def complete_with_tools(
        self,
        messages: Sequence[ToolConversationMessage],
        tools: Sequence[ToolDefinition],
        *,
        tool_choice: Literal["auto", "none"] = "auto",
    ) -> ToolLLMResponse:
        return self.replies.pop(0)


def test_evaluate_vouchers_picks_highest_eligible_discount() -> None:
    result = evaluate_vouchers(
        FindBestVoucherArgs(
            cart_subtotal_vnd=Decimal("10000000"),
            vouchers=[
                VoucherCandidate(
                    code="EXPIRED50",
                    discount_type="PERCENTAGE",
                    discount_value=Decimal("50"),
                    expired=True,
                ),
                VoucherCandidate(
                    code="MIN20M",
                    discount_type="FIXED",
                    discount_value=Decimal("2000000"),
                    min_order_vnd=Decimal("20000000"),
                ),
                VoucherCandidate(
                    code="SAVE10PCT",
                    wallet_entitlement_id=12,
                    discount_type="PERCENTAGE",
                    discount_value=Decimal("10"),
                    max_discount_vnd=Decimal("600000"),
                ),
                VoucherCandidate(
                    code="FLAT800K",
                    wallet_entitlement_id=15,
                    discount_type="FIXED",
                    discount_value=Decimal("800000"),
                ),
            ],
        )
    )
    assert result.best_code == "FLAT800K"
    assert result.best_wallet_entitlement_id == 15
    assert result.max_discount_vnd == Decimal("800000")
    assert [e.eligible for e in result.evaluations] == [False, False, True, True]


def test_shopping_action_proposals_require_confirmation_and_project_to_chat_response() -> None:
    registry = register_shopping_action_tools(ToolRegistry())
    variant_id = "44444444-4444-4444-4444-444444444444"
    llm = ScriptedActionLLM(
        ToolLLMResponse(
            message=ToolAssistantMessage(
                role="assistant",
                tool_calls=[
                    ToolCall(
                        id="c1",
                        function=ToolFunction(
                            name="propose_add_to_cart",
                            arguments=json.dumps(
                                {
                                    "product_variant_id": variant_id,
                                    "quantity": 1,
                                    "product_name": "Acer X360",
                                }
                            ),
                        ),
                    ),
                    ToolCall(
                        id="c2",
                        function=ToolFunction(
                            name="propose_apply_voucher",
                            arguments=json.dumps(
                                {
                                    "code": "FLAT800K",
                                    "estimated_discount_vnd": "800000",
                                }
                            ),
                        ),
                    ),
                ],
            ),
            finish_reason="tool_calls",
            model="mock",
        ),
        ToolLLMResponse(
            message=ToolAssistantMessage(
                role="assistant",
                tool_calls=[
                    ToolCall(
                        id="c3",
                        function=ToolFunction(
                            name="propose_place_order",
                            arguments=json.dumps(
                                {
                                    "address_id": 7,
                                    "payment_method_id": 2,
                                    "note": "Giao giờ hành chính",
                                    "estimated_total_vnd": "9230000",
                                }
                            ),
                        ),
                    )
                ],
            ),
            finish_reason="tool_calls",
            model="mock",
        ),
        ToolLLMResponse(
            message=ToolAssistantMessage(
                role="assistant",
                content="Vui lòng bấm xác nhận để thêm giỏ hàng, áp mã FLAT800K và đặt hàng.",
            ),
            finish_reason="stop",
            model="mock",
        ),
    )

    res = asyncio.run(
        chat(
            ChatRequest(message="Mua giúp tôi Acer X360 và áp mã giảm nhiều nhất"),
            ShoppingAgent(llm, tools=registry),
        )
    )
    assert len(res.pending_actions) == 3
    assert [a.action_type for a in res.pending_actions] == [
        "ADD_TO_CART",
        "APPLY_VOUCHER",
        "PLACE_ORDER",
    ]
    assert all(a.requires_confirmation is True for a in res.pending_actions)
    assert res.pending_actions[0].payload == {"productVariantId": variant_id, "quantity": 1}
    assert res.pending_actions[1].payload == {"code": "FLAT800K"}
    assert res.pending_actions[2].payload == {
        "addressId": 7,
        "paymentMethodId": 2,
        "note": "Giao giờ hành chính",
    }


def test_propose_apply_voucher_rejects_ambiguous_target() -> None:
    registry = register_shopping_action_tools(ToolRegistry())
    res = asyncio.run(
        registry.execute(
            ToolCall(
                id="bad",
                function=ToolFunction(
                    name="propose_apply_voucher",
                    arguments=json.dumps({"code": "A", "wallet_entitlement_id": 1}),
                ),
            )
        )
    )
    assert res.status == "error"
    assert res.error_code == "invalid_arguments"
