"""Read-only voucher evaluation and confirmation-gated shopping action proposals."""

from __future__ import annotations

from contextvars import ContextVar
from datetime import UTC, datetime
from decimal import ROUND_FLOOR, Decimal
from typing import Any

import httpx

from ai_service.agent.tools.provider import ProductProviderUnavailable
from ai_service.agent.tools.registry import Tool, ToolRegistry
from ai_service.agent.tools.schemas import (
    BestVoucherData,
    FindBestVoucherArgs,
    PendingActionData,
    PreviewPricesWithVouchersArgs,
    ProductVoucherPriceItem,
    ProposeAddToCartArgs,
    ProposeApplyVoucherArgs,
    ProposePlaceOrderArgs,
    VoucherCandidate,
    VoucherEvaluationItem,
    VoucherPricePreviewData,
)
from ai_service.integrations.backend_client import BackendResponseTooLarge, read_backend_response

REQUEST_AUTHORIZATION: ContextVar[str | None] = ContextVar("request_authorization", default=None)


def _money_amount(raw: Any, *, default: Decimal | None = Decimal(0)) -> Decimal | None:
    if raw is None:
        return default
    if isinstance(raw, dict):
        raw = raw.get("amount")
        if raw is None:
            return default
    if isinstance(raw, bool):
        return default
    try:
        return Decimal(str(raw))
    except Exception:
        return default


def _parse_iso_dt(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed
    except ValueError:
        return None


def _to_voucher_candidate(item: dict[str, Any], now: datetime) -> VoucherCandidate | None:
    code = item.get("code")
    if not isinstance(code, str) or not code.strip():
        return None
    raw_type = str(item.get("discountType") or item.get("discount_type") or "").upper()
    discount_type = "FIXED" if raw_type in ("FIXED", "FIXED_AMOUNT") else "PERCENTAGE"
    discount_value = _money_amount(
        item.get("discountValue") or item.get("discount_value"), default=None
    )
    if discount_value is None or discount_value <= 0:
        return None
    min_order = _money_amount(
        item.get("minimumSubtotal") if "minimumSubtotal" in item else item.get("min_order_vnd"),
        default=Decimal(0),
    )
    max_discount = _money_amount(
        item.get("maximumDiscount") if "maximumDiscount" in item else item.get("max_discount_vnd"),
        default=None,
    )
    if max_discount is not None and max_discount <= 0:
        max_discount = None
    valid_from = _parse_iso_dt(item.get("validFrom") or item.get("valid_from"))
    valid_until = _parse_iso_dt(item.get("validUntil") or item.get("valid_until"))
    expired = bool(item.get("expired", False))
    if valid_until is not None and now > valid_until:
        expired = True
    active = bool(item.get("enabled", item.get("active", True)))
    if valid_from is not None and now < valid_from:
        active = False
    state = item.get("state")
    if isinstance(state, str) and state.upper() == "CONSUMED":
        active = False
    raw_entitlement = item.get("walletEntitlementId") or item.get("wallet_entitlement_id")
    entitlement_id = (
        raw_entitlement
        if isinstance(raw_entitlement, int)
        and not isinstance(raw_entitlement, bool)
        and raw_entitlement > 0
        else None
    )
    return VoucherCandidate(
        code=code.strip(),
        wallet_entitlement_id=entitlement_id,
        discount_type=discount_type,
        discount_value=discount_value,
        min_order_vnd=min_order if min_order is not None and min_order >= 0 else Decimal(0),
        max_discount_vnd=max_discount,
        active=active,
        expired=expired,
    )


async def _fetch_backend_vouchers(
    backend_client: httpx.AsyncClient, auth_header: str | None
) -> list[VoucherCandidate]:
    path = "/api/me/vouchers" if auth_header else "/api/vouchers"
    headers = {"Accept": "application/json"}
    if auth_header:
        headers["Authorization"] = auth_header
    try:
        async with backend_client.stream("GET", path, headers=headers) as response:
            if response.status_code in (401, 403):
                raise ProductProviderUnavailable(
                    "Cần đăng nhập tài khoản khách hàng để kiểm tra danh sách voucher."
                )
            if not response.is_success:
                raise ProductProviderUnavailable("Không thể tải danh sách voucher từ Backend.")
            raw_body = await read_backend_response(response)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in (401, 403):
            raise ProductProviderUnavailable(
                "Cần đăng nhập tài khoản khách hàng để kiểm tra danh sách voucher."
            ) from None
        raise ProductProviderUnavailable("Không thể tải danh sách voucher từ Backend.") from None
    except (httpx.HTTPError, BackendResponseTooLarge):
        raise ProductProviderUnavailable("Không thể tải danh sách voucher từ Backend.") from None

    import json

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except Exception:
        raise ProductProviderUnavailable("Dữ liệu voucher từ Backend không hợp lệ.") from None

    raw_items = payload.get("items", []) if isinstance(payload, dict) else payload
    if not isinstance(raw_items, list):
        return []
    now = datetime.now(UTC)
    candidates: list[VoucherCandidate] = []
    for raw_item in raw_items:
        if not isinstance(raw_item, dict):
            continue
        candidate = _to_voucher_candidate(raw_item, now)
        if candidate is not None:
            candidates.append(candidate)
        if len(candidates) >= 20:
            break
    return candidates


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
    for voucher in arguments.vouchers or []:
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


def evaluate_voucher_prices(arguments: PreviewPricesWithVouchersArgs) -> VoucherPricePreviewData:
    """Compute the best eligible voucher and post-voucher price for each candidate item."""
    vouchers = arguments.vouchers or []
    preview_items: list[ProductVoucherPriceItem] = []
    for target in arguments.items:
        subtotal = target.unit_price_vnd * Decimal(target.quantity)
        best = evaluate_vouchers(FindBestVoucherArgs(cart_subtotal_vnd=subtotal, vouchers=vouchers))
        final_price = subtotal - best.max_discount_vnd
        if final_price < Decimal(0):
            final_price = Decimal(0)
        within_budget = (
            final_price <= arguments.budget_vnd if arguments.budget_vnd is not None else None
        )
        preview_items.append(
            ProductVoucherPriceItem(
                product_id=target.product_id,
                product_name=target.product_name,
                quantity=target.quantity,
                subtotal_vnd=subtotal,
                best_voucher_code=best.best_code,
                best_wallet_entitlement_id=best.best_wallet_entitlement_id,
                discount_vnd=best.max_discount_vnd,
                final_price_vnd=final_price,
                within_budget=within_budget,
            )
        )
    return VoucherPricePreviewData(
        budget_vnd=arguments.budget_vnd,
        available_voucher_count=len(vouchers),
        items=preview_items,
    )


def register_shopping_action_tools(
    registry: ToolRegistry, *, backend_client: httpx.AsyncClient | None = None
) -> ToolRegistry:
    """Register voucher evaluation and confirmation-gated shopping action proposals."""

    async def find_best_voucher(arguments: FindBestVoucherArgs) -> BestVoucherData:
        if arguments.vouchers:
            return evaluate_vouchers(arguments)
        if backend_client is None:
            return BestVoucherData()
        fetched = await _fetch_backend_vouchers(backend_client, REQUEST_AUTHORIZATION.get())
        if not fetched:
            return BestVoucherData()
        return evaluate_vouchers(
            FindBestVoucherArgs(cart_subtotal_vnd=arguments.cart_subtotal_vnd, vouchers=fetched)
        )

    async def preview_prices_with_vouchers(
        arguments: PreviewPricesWithVouchersArgs,
    ) -> VoucherPricePreviewData:
        if arguments.vouchers is not None or backend_client is None:
            return evaluate_voucher_prices(arguments)
        fetched = await _fetch_backend_vouchers(backend_client, REQUEST_AUTHORIZATION.get())
        return evaluate_voucher_prices(
            PreviewPricesWithVouchersArgs(
                items=arguments.items,
                budget_vnd=arguments.budget_vnd,
                vouchers=fetched,
            )
        )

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
        summary = (
            f"Xác nhận đặt hàng (tổng dự kiến {arguments.estimated_total_vnd} VND) "
            "và chuyển sang thanh toán"
            if arguments.estimated_total_vnd is not None
            else "Xác nhận đặt hàng và chuyển sang trang thanh toán"
        )
        return PendingActionData(
            action_type="PLACE_ORDER",
            summary=summary,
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
                "Tải voucher hiện có của khách hàng từ Backend (nếu không truyền danh sách) "
                "và tính toán mã giảm nhiều nhất theo tổng đơn hàng; không tự áp dụng."
            ),
            arguments=FindBestVoucherArgs,
            handler=find_best_voucher,
            source="backend",
        )
    )
    registry.register(
        Tool(
            name="preview_prices_with_vouchers",
            description=(
                "Tính giá dự kiến sau khi áp voucher tốt nhất từ Backend cho tối đa 5 sản phẩm "
                "ứng viên trong một lần gọi (kèm kiểm tra ngân sách budget_vnd nếu có); "
                "không tự áp dụng voucher."
            ),
            arguments=PreviewPricesWithVouchersArgs,
            handler=preview_prices_with_vouchers,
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
