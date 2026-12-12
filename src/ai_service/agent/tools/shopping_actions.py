"""Read-only voucher evaluation and confirmation-gated shopping action proposals."""

from __future__ import annotations

from decimal import ROUND_FLOOR, Decimal

from ai_service.agent.tools.registry import Tool, ToolRegistry
from ai_service.agent.tools.schemas import (
    BestVoucherData,
    FindBestVoucherArgs,
    PendingActionData,
    ProposeAddToCartArgs,
    ProposeApplyVoucherArgs,
    ProposePlaceOrderArgs,
    VoucherCandidate,
    VoucherEvaluationItem,
)


def _compute_discount(
    subtotal: Decimal, voucher: VoucherCandidate
) -> tuple[bool, Decimal, str | None]:
    if not voucher.active:
        return False, Decimal(0), "Voucher chưa kích hoạt"
    if voucher.expired:
        return False, Decimal(0), "Voucher đã hết hạn"
    if subtotal < voucher.min_order_vnd:
        return False, Decimal(0), f"Chưa đạt đơn tối thiểu {voucher.min_order_vnd} VND"

    if voucher.discount_type == "FIXED":
        discount = voucher.discount_value
    else:
        discount = (subtotal * voucher.discount_value / Decimal(100)).to_integral_value(
            rounding=ROUND_FLOOR
        )
    if voucher.max_discount_vnd is not None and discount > voucher.max_discount_vnd:
        discount = voucher.max_discount_vnd
    if discount > subtotal:
        discount = subtotal
    return True, discount, None


def evaluate_vouchers(arguments: FindBestVoucherArgs) -> BestVoucherData:
    """Evaluate voucher candidates and return the highest-discount eligible voucher."""
    evaluations: list[VoucherEvaluationItem] = []
    best: VoucherEvaluationItem | None = None
    for voucher in arguments.vouchers:
        eligible, discount, reason = _compute_discount(arguments.cart_subtotal_vnd, voucher)
        item = VoucherEvaluationItem(
            code=voucher.code,
            wallet_entitlement_id=voucher.wallet_entitlement_id,
            eligible=eligible,
            discount_vnd=discount,
            reason=reason,
        )
        evaluations.append(item)
        if eligible and (best is None or item.discount_vnd > best.discount_vnd):
            best = item

    return BestVoucherData(
        best_code=best.code if best else None,
        best_wallet_entitlement_id=best.wallet_entitlement_id if best else None,
        max_discount_vnd=best.discount_vnd if best else Decimal(0),
        evaluations=evaluations,
    )


def register_shopping_action_tools(registry: ToolRegistry) -> ToolRegistry:
    """Register voucher evaluation and confirmation-gated shopping action proposals."""

    async def find_best_voucher(arguments: FindBestVoucherArgs) -> BestVoucherData:
        return evaluate_vouchers(arguments)

    async def propose_add_to_cart(arguments: ProposeAddToCartArgs) -> PendingActionData:
        return PendingActionData(
            action_type="ADD_TO_CART",
            summary=f"Thêm {arguments.quantity}x {arguments.product_name} vào giỏ hàng",
            payload={
                "productVariantId": arguments.product_variant_id,
                "quantity": arguments.quantity,
            },
        )

    async def propose_apply_voucher(arguments: ProposeApplyVoucherArgs) -> PendingActionData:
        target = (
            {"code": arguments.code}
            if arguments.code is not None
            else {"walletEntitlementId": arguments.wallet_entitlement_id}
        )
        label = arguments.code or f"#{arguments.wallet_entitlement_id}"
        return PendingActionData(
            action_type="APPLY_VOUCHER",
            summary=(
                f"Áp dụng voucher {label} (giảm dự kiến {arguments.estimated_discount_vnd} VND)"
            ),
            payload=target,
        )

    async def propose_place_order(arguments: ProposePlaceOrderArgs) -> PendingActionData:
        return PendingActionData(
            action_type="PLACE_ORDER",
            summary=(
                f"Xác nhận đặt hàng (tổng dự kiến {arguments.estimated_total_vnd} VND) "
                "và chuyển sang thanh toán"
            ),
            payload={
                "addressId": arguments.address_id,
                "paymentMethodId": arguments.payment_method_id,
                "note": arguments.note,
            },
        )

    registry.register(
        Tool(
            name="find_best_voucher",
            description=(
                "Tính toán và so sánh danh sách voucher để tìm mã giảm nhiều nhất "
                "theo tổng đơn hàng."
            ),
            arguments=FindBestVoucherArgs,
            handler=find_best_voucher,
            source="backend",
        )
    )
    registry.register(
        Tool(
            name="propose_add_to_cart",
            description=(
                "Đề xuất thêm biến thể sản phẩm vào giỏ hàng; luôn yêu cầu người dùng bấm xác nhận."
            ),
            arguments=ProposeAddToCartArgs,
            handler=propose_add_to_cart,
            source="backend",
        )
    )
    registry.register(
        Tool(
            name="propose_apply_voucher",
            description=(
                "Đề xuất áp dụng voucher tốt nhất vào giỏ hàng; "
                "luôn yêu cầu người dùng bấm xác nhận."
            ),
            arguments=ProposeApplyVoucherArgs,
            handler=propose_apply_voucher,
            source="backend",
        )
    )
    registry.register(
        Tool(
            name="propose_place_order",
            description=(
                "Đề xuất đặt hàng và chuyển sang bước thanh toán; không tự thanh toán ngầm."
            ),
            arguments=ProposePlaceOrderArgs,
            handler=propose_place_order,
            source="backend",
        )
    )
    return registry
