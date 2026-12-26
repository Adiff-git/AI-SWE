"""Read-only voucher evaluation and confirmation-gated shopping action proposals."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import unicodedata
from contextvars import ContextVar
from datetime import UTC, datetime
from decimal import ROUND_FLOOR, Decimal
from typing import Any, Literal
from urllib.parse import quote

import httpx

from ai_service.agent.tools.provider import (
    BackendProductUnavailable,
    InvalidProductPayload,
    ProductProviderUnavailable,
)
from ai_service.agent.tools.registry import Tool, ToolRegistry
from ai_service.agent.tools.schemas import (
    BestVoucherData,
    CartItemSnapshot,
    CartSnapshotData,
    CheckoutAddress,
    CheckoutOptionsData,
    CheckoutPaymentMethod,
    ExpressCheckoutProposalData,
    FindBestVoucherArgs,
    GetCheckoutOptionsArgs,
    GetMyCartArgs,
    GetMyOrdersArgs,
    OrderItemPreviewSnapshot,
    OrderListData,
    OrderSummarySnapshot,
    PendingActionData,
    PlaceOrderItem,
    PreviewPricesWithVouchersArgs,
    ProductVoucherPriceItem,
    ProposeAddToCartArgs,
    ProposeApplyVoucherArgs,
    ProposeExpressCheckoutArgs,
    ProposePlaceOrderArgs,
    VoucherCandidate,
    VoucherEvaluationItem,
    VoucherPricePreviewData,
    VoucherUpgradeHint,
)
from ai_service.integrations.backend_client import BackendResponseTooLarge, read_backend_response

logger = logging.getLogger(__name__)

REQUEST_AUTHORIZATION: ContextVar[str | None] = ContextVar("request_authorization", default=None)
# The customer's own latest messages (newest first); used to gate auto-placing COD orders.
REQUEST_USER_MESSAGES: ContextVar[tuple[str, ...]] = ContextVar("request_user_messages", default=())
_ORDER_NOW_RE = re.compile(r"\b(?:đặt|tạo|chốt|mua)\b[^.!?\n]{0,40}\b(?:luôn|ngay|liền)\b")
_ORDER_BLOCK_RE = re.compile(r"\b(?:không|đừng|chưa|khoan|hủy|huỷ|đợi|chờ)\b")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
MAX_CART_SNAPSHOT_ITEMS = 10
MAX_CART_WARNINGS = 6
LOW_STOCK_THRESHOLD = 3


def explicit_order_intent(messages: tuple[str, ...] | None = None) -> bool:
    """True when the customer themself asked to place the order right away.

    Looks only at what the customer typed (current + previous turn), never at tool output
    such as reviews or descriptions, so third-party text cannot trigger an order.
    """
    for raw in (REQUEST_USER_MESSAGES.get() if messages is None else messages)[:2]:
        text = unicodedata.normalize("NFC", raw).lower()
        if _ORDER_NOW_RE.search(text) and not _ORDER_BLOCK_RE.search(text):
            return True
    return False


def _safe_short_text(raw: Any, *, max_len: int = 200) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = _CONTROL_CHARS_RE.sub(" ", raw).strip()
    if not cleaned:
        return None
    return cleaned[:max_len]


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
    state = item.get("state") or item.get("status")
    if isinstance(state, str) and state.upper() in (
        "CONSUMED",
        "EXHAUSTED",
        "USED",
        "REDEEMED",
        "EXPIRED",
        "INACTIVE",
        "DISABLED",
        "DEPLETED",
        "UNAVAILABLE",
    ):
        active = False
    for flag_key in ("usable", "eligible", "canRedeem", "available"):
        if item.get(flag_key) is False:
            active = False
    if item.get("exhausted") is True:
        active = False
    for rem_key in (
        "remainingUses",
        "remainingQuantity",
        "remainingRedemptions",
        "remainingCount",
        "customerRemainingUses",
        "remainingQuota",
    ):
        rem_val = item.get(rem_key)
        if isinstance(rem_val, int) and not isinstance(rem_val, bool) and rem_val <= 0:
            active = False
    for used_key, limit_key in (
        ("usedCount", "usageLimit"),
        ("redemptionCount", "maxRedemptions"),
        ("totalUsed", "totalLimit"),
        ("customerUsedCount", "perCustomerLimit"),
    ):
        used_val = item.get(used_key)
        limit_val = item.get(limit_key)
        if (
            isinstance(used_val, int)
            and isinstance(limit_val, int)
            and not isinstance(used_val, bool)
            and not isinstance(limit_val, bool)
            and limit_val > 0
            and used_val >= limit_val
        ):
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


def _compute_upgrade_hints(
    subtotal: Decimal,
    vouchers: list[VoucherCandidate],
    *,
    baseline_discount: Decimal,
) -> list[VoucherUpgradeHint]:
    hints: list[VoucherUpgradeHint] = []
    for voucher in vouchers:
        if not voucher.active or voucher.expired or voucher.min_order_vnd <= subtotal:
            continue
        eligible_at_min, potential_discount, _ = _compute_discount(voucher.min_order_vnd, voucher)
        if not eligible_at_min or potential_discount <= baseline_discount:
            continue
        missing = voucher.min_order_vnd - subtotal
        extra = potential_discount - baseline_discount
        hints.append(
            VoucherUpgradeHint(
                code=voucher.code,
                wallet_entitlement_id=voucher.wallet_entitlement_id,
                min_order_vnd=voucher.min_order_vnd,
                missing_amount_vnd=missing,
                potential_discount_vnd=potential_discount,
                extra_savings_vnd=extra,
            )
        )
    hints.sort(key=lambda item: (item.missing_amount_vnd, -item.extra_savings_vnd))
    return hints[:2]


def evaluate_vouchers(arguments: FindBestVoucherArgs) -> BestVoucherData:
    """Evaluate voucher candidates and return the highest-discount eligible voucher."""
    vouchers = arguments.vouchers or []
    evaluations: list[VoucherEvaluationItem] = []
    best: VoucherEvaluationItem | None = None
    for voucher in vouchers:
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

    best_discount = best.discount_vnd if best else Decimal(0)
    next_tier = _compute_upgrade_hints(
        arguments.cart_subtotal_vnd,
        vouchers,
        baseline_discount=best_discount,
    )
    return BestVoucherData(
        best_code=best.code if best else None,
        best_wallet_entitlement_id=best.wallet_entitlement_id if best else None,
        max_discount_vnd=best_discount,
        evaluations=evaluations,
        next_tier_vouchers=next_tier,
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


def _to_cart_item_snapshot(item: dict[str, Any]) -> CartItemSnapshot | None:
    raw_id = item.get("id")
    if not isinstance(raw_id, int) or isinstance(raw_id, bool) or raw_id < 1:
        return None
    product_id = _safe_short_text(item.get("productId"), max_len=128)
    variant_id = _safe_short_text(item.get("variantId"), max_len=128)
    product_name = _safe_short_text(item.get("productName"), max_len=200)
    if not product_id or not variant_id or not product_name:
        return None
    raw_qty = item.get("quantity", 1)
    if not isinstance(raw_qty, int) or isinstance(raw_qty, bool) or raw_qty < 1:
        return None
    quantity = min(raw_qty, 999)
    options: dict[str, str] = {}
    raw_options = item.get("options")
    if isinstance(raw_options, dict):
        for k, v in raw_options.items():
            key_text = _safe_short_text(str(k), max_len=128)
            val_text = _safe_short_text(str(v), max_len=200) if v is not None else None
            if key_text and val_text:
                options[key_text] = val_text
            if len(options) >= 5:
                break
    raw_avail = item.get("availability")
    avail_status = (
        _safe_short_text(raw_avail.get("status"), max_len=200)
        if isinstance(raw_avail, dict)
        else None
    )
    raw_avail_qty = raw_avail.get("availableQuantity") if isinstance(raw_avail, dict) else None
    avail_qty = (
        raw_avail_qty
        if isinstance(raw_avail_qty, int)
        and not isinstance(raw_avail_qty, bool)
        and raw_avail_qty >= 0
        else None
    )
    purchasable = bool(item.get("purchasable", True))
    avail_reason = _safe_short_text(item.get("availabilityReason"), max_len=200)
    low_stock = bool(
        purchasable
        and avail_status != "OUT_OF_STOCK"
        and avail_qty is not None
        and 0 < avail_qty <= LOW_STOCK_THRESHOLD
    )
    unit_price = _money_amount(item.get("unitPrice"), default=None)
    subtotal = _money_amount(item.get("subtotal"), default=None)
    return CartItemSnapshot(
        cart_item_id=raw_id,
        product_id=product_id,
        variant_id=variant_id,
        product_name=product_name,
        sku=_safe_short_text(item.get("sku"), max_len=200),
        options=options,
        quantity=quantity,
        selected=bool(item.get("selected", True)),
        purchasable=purchasable,
        unit_price_vnd=unit_price if unit_price is not None and unit_price >= 0 else None,
        subtotal_vnd=subtotal if subtotal is not None and subtotal >= 0 else None,
        available_quantity=avail_qty,
        low_stock=low_stock,
        availability_status=avail_status,
        availability_reason=avail_reason,
    )


def _build_cart_item_warning(item: CartItemSnapshot) -> str | None:
    short_name = item.product_name[:90]
    if (
        not item.purchasable
        or item.availability_status == "OUT_OF_STOCK"
        or item.availability_reason is not None
    ):
        if (
            item.availability_reason == "INSUFFICIENT_STOCK"
            and item.available_quantity is not None
            and item.available_quantity > 0
        ):
            return (
                f"{short_name}: chọn {item.quantity} nhưng kho chỉ còn "
                f"{item.available_quantity} (INSUFFICIENT_STOCK)"
            )
        reason_label = item.availability_reason or item.availability_status or "OUT_OF_STOCK"
        return f"{short_name}: hiện không thể mua ({reason_label})"
    if item.low_stock and item.available_quantity is not None:
        return f"{short_name}: sắp hết hàng (chỉ còn {item.available_quantity} sản phẩm)"
    return None


async def _fetch_backend_cart(
    backend_client: httpx.AsyncClient | None,
    auth_header: str | None,
    *,
    include_best_voucher: bool = True,
) -> CartSnapshotData:
    if not auth_header or not auth_header.strip():
        raise ProductProviderUnavailable("Cần đăng nhập tài khoản khách hàng để xem giỏ hàng.")
    if backend_client is None:
        raise ProductProviderUnavailable("Chưa kết nối Backend để xem giỏ hàng.")

    headers = {"Accept": "application/json", "Authorization": auth_header}
    try:
        async with backend_client.stream("GET", "/api/me/cart", headers=headers) as response:
            if response.status_code in (401, 403):
                raise ProductProviderUnavailable(
                    "Cần đăng nhập tài khoản khách hàng để xem giỏ hàng."
                )
            if not response.is_success:
                raise BackendProductUnavailable("Không thể tải giỏ hàng từ Backend.")
            raw_body = await read_backend_response(response)
    except ProductProviderUnavailable:
        raise
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in (401, 403):
            raise ProductProviderUnavailable(
                "Cần đăng nhập tài khoản khách hàng để xem giỏ hàng."
            ) from None
        raise BackendProductUnavailable("Không thể tải giỏ hàng từ Backend.") from None
    except (httpx.HTTPError, BackendResponseTooLarge):
        raise BackendProductUnavailable("Không thể tải giỏ hàng từ Backend.") from None

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except Exception:
        raise InvalidProductPayload("Dữ liệu giỏ hàng từ Backend không hợp lệ.") from None
    if not isinstance(payload, dict):
        raise InvalidProductPayload("Dữ liệu giỏ hàng từ Backend không hợp lệ.")

    raw_items = payload.get("items")
    if not isinstance(raw_items, list):
        raise InvalidProductPayload("Danh sách sản phẩm trong giỏ hàng không hợp lệ.")

    items: list[CartItemSnapshot] = []
    warnings: list[str] = []
    items_truncated = False
    for entry in raw_items:
        if not isinstance(entry, dict):
            continue
        parsed_item = _to_cart_item_snapshot(entry)
        if parsed_item is None:
            continue
        if len(warnings) < MAX_CART_WARNINGS:
            item_warning = _build_cart_item_warning(parsed_item)
            if item_warning is not None:
                warnings.append(item_warning[:200])
        if len(items) < MAX_CART_SNAPSHOT_ITEMS:
            items.append(parsed_item)
        else:
            items_truncated = True

    cleared_reason = _safe_short_text(payload.get("voucherSelectionClearedReason"), max_len=140)
    if cleared_reason is not None and len(warnings) < MAX_CART_WARNINGS:
        warnings.append(f"Voucher trước đó đã tự động gỡ khỏi giỏ ({cleared_reason})"[:200])

    selected_subtotal = _money_amount(payload.get("selectedSubtotal"), default=Decimal(0))
    if selected_subtotal is None or selected_subtotal < 0:
        selected_subtotal = Decimal(0)
    voucher_discount = _money_amount(payload.get("voucherDiscount"), default=Decimal(0))
    if voucher_discount is None or voucher_discount < 0:
        voucher_discount = Decimal(0)
    final_total = _money_amount(payload.get("finalTotal"), default=Decimal(0))
    if final_total is None or final_total < 0:
        final_total = max(Decimal(0), selected_subtotal - voucher_discount)

    raw_voucher = payload.get("voucher")
    applied_code = (
        _safe_short_text(raw_voucher.get("code"), max_len=200)
        if isinstance(raw_voucher, dict)
        else None
    )
    raw_ent_id = raw_voucher.get("walletEntitlementId") if isinstance(raw_voucher, dict) else None
    applied_entitlement_id = (
        raw_ent_id
        if isinstance(raw_ent_id, int) and not isinstance(raw_ent_id, bool) and raw_ent_id > 0
        else None
    )

    rec_code: str | None = applied_code
    rec_entitlement_id: int | None = applied_entitlement_id
    rec_discount: Decimal = voucher_discount
    est_total: Decimal = final_total
    next_tier: list[VoucherUpgradeHint] = []

    purchasable_subtotal = sum(
        (
            item.subtotal_vnd
            if item.subtotal_vnd is not None
            else (item.unit_price_vnd or Decimal(0)) * Decimal(item.quantity)
            for item in items
            if item.purchasable
        ),
        Decimal(0),
    )
    # Nothing checked in the cart (common right after login): price the recommendation on the
    # in-stock lines instead of reporting "no voucher" for a zero subtotal.
    voucher_basis: Literal["selected", "purchasable_items"] = "selected"
    basis_subtotal = selected_subtotal
    if basis_subtotal <= 0 and purchasable_subtotal > 0:
        voucher_basis = "purchasable_items"
        basis_subtotal = purchasable_subtotal
        est_total = purchasable_subtotal

    if include_best_voucher and basis_subtotal > 0:
        try:
            vouchers = await _fetch_backend_vouchers(backend_client, auth_header)
        except ProductProviderUnavailable:
            vouchers = []
        if vouchers:
            best = evaluate_vouchers(
                FindBestVoucherArgs(cart_subtotal_vnd=basis_subtotal, vouchers=vouchers)
            )
            if best.max_discount_vnd > rec_discount:
                rec_code = best.best_code
                rec_entitlement_id = best.best_wallet_entitlement_id
                rec_discount = best.max_discount_vnd
                est_total = max(Decimal(0), basis_subtotal - rec_discount)
            next_tier = _compute_upgrade_hints(
                basis_subtotal,
                vouchers,
                baseline_discount=rec_discount,
            )

    def _nonneg_int(val: Any, fallback: int) -> int:
        if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
            return val
        return fallback

    return CartSnapshotData(
        items=items,
        items_truncated=items_truncated,
        total_item_count=_nonneg_int(payload.get("totalItemCount"), len(items)),
        selected_item_count=_nonneg_int(
            payload.get("selectedItemCount"), sum(1 for i in items if i.selected)
        ),
        selected_total_quantity=_nonneg_int(
            payload.get("selectedTotalQuantity"),
            sum(i.quantity for i in items if i.selected),
        ),
        selected_subtotal_vnd=selected_subtotal,
        applied_voucher_code=applied_code,
        applied_wallet_entitlement_id=applied_entitlement_id,
        voucher_discount_vnd=voucher_discount,
        final_total_vnd=final_total,
        voucher_cleared_reason=cleared_reason,
        recommended_voucher_code=rec_code,
        recommended_wallet_entitlement_id=rec_entitlement_id,
        recommended_discount_vnd=rec_discount,
        estimated_total_after_best_voucher_vnd=est_total,
        next_tier_vouchers=next_tier,
        cart_warnings=warnings,
        voucher_basis=voucher_basis,
        purchasable_subtotal_vnd=purchasable_subtotal,
    )


def _to_order_summary(item: dict[str, Any]) -> OrderSummarySnapshot | None:
    raw_id = item.get("id")
    if not isinstance(raw_id, int) or isinstance(raw_id, bool) or raw_id < 1:
        return None
    number = _safe_short_text(item.get("orderNumber"))
    status = _safe_short_text(item.get("status"))
    total = _money_amount(item.get("payableTotal"), default=None)
    if not number or not status or total is None or total < 0:
        return None
    discount = _money_amount(item.get("voucherDiscount"), default=Decimal(0)) or Decimal(0)
    voucher = item.get("voucher")
    previews: list[OrderItemPreviewSnapshot] = []
    raw_previews = item.get("itemPreview")
    if isinstance(raw_previews, list):
        for preview in raw_previews[:3]:
            if not isinstance(preview, dict):
                continue
            name = _safe_short_text(preview.get("productNameSnapshot"))
            qty = preview.get("quantity")
            if not name or not isinstance(qty, int) or isinstance(qty, bool) or qty < 1:
                continue
            previews.append(
                OrderItemPreviewSnapshot(
                    product_name=name,
                    sku=_safe_short_text(preview.get("variantSkuSnapshot")),
                    quantity=min(qty, 9999),
                )
            )

    def _count(val: Any) -> int:
        return val if isinstance(val, int) and not isinstance(val, bool) and val >= 0 else 0

    return OrderSummarySnapshot(
        order_id=raw_id,
        order_number=number,
        placed_at=_safe_short_text(item.get("placedAt"), max_len=64),
        status=status,
        payable_total_vnd=total,
        voucher_discount_vnd=discount if discount >= 0 else Decimal(0),
        voucher_code=_safe_short_text(voucher.get("code")) if isinstance(voucher, dict) else None,
        item_count=_count(item.get("itemCount")),
        item_preview=previews,
        remaining_item_count=_count(item.get("remainingItemCount")),
    )


async def _fetch_backend_orders(
    backend_client: httpx.AsyncClient | None,
    auth_header: str | None,
    arguments: GetMyOrdersArgs,
) -> OrderListData:
    if not auth_header or not auth_header.strip():
        raise ProductProviderUnavailable("Cần đăng nhập để xem đơn hàng.")
    if backend_client is None:
        raise ProductProviderUnavailable("Chưa kết nối Backend để xem đơn hàng.")
    params: dict[str, str] = {
        "page": "0",
        "size": str(arguments.limit),
        "sort": "placedAt,desc",
    }
    if arguments.status is not None:
        params["status"] = arguments.status
    headers = {"Accept": "application/json", "Authorization": auth_header}
    try:
        async with backend_client.stream(
            "GET", "/api/me/orders", params=params, headers=headers
        ) as response:
            if response.status_code in (401, 403):
                raise ProductProviderUnavailable("Cần đăng nhập để xem đơn hàng.")
            if not response.is_success:
                raise BackendProductUnavailable("Không thể tải đơn hàng từ Backend.")
            raw_body = await read_backend_response(response)
    except (ProductProviderUnavailable, BackendProductUnavailable):
        raise
    except (httpx.HTTPError, BackendResponseTooLarge):
        raise BackendProductUnavailable("Không thể tải đơn hàng từ Backend.") from None
    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except Exception:
        raise InvalidProductPayload("Dữ liệu đơn hàng không hợp lệ.") from None
    if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
        raise InvalidProductPayload("Dữ liệu đơn hàng không hợp lệ.")
    orders: list[OrderSummarySnapshot] = []
    for entry in payload["items"]:
        if isinstance(entry, dict):
            parsed = _to_order_summary(entry)
            if parsed is not None:
                orders.append(parsed)
        if len(orders) >= arguments.limit:
            break
    total = payload.get("totalItems")
    total_orders = (
        total if isinstance(total, int) and not isinstance(total, bool) and total >= 0 else 0
    )
    return OrderListData(
        status_filter=arguments.status,
        orders=orders,
        total_orders=total_orders,
        truncated=total_orders > len(orders),
    )


async def _backend_get_json(
    backend_client: httpx.AsyncClient, auth_header: str, path: str, *, auth: bool = True
) -> Any:
    headers = {"Accept": "application/json"}
    if auth:
        headers["Authorization"] = auth_header
    try:
        async with backend_client.stream("GET", path, headers=headers) as response:
            if response.status_code in (401, 403):
                raise ProductProviderUnavailable("Cần đăng nhập để xem thông tin thanh toán.")
            if not response.is_success:
                raise BackendProductUnavailable("Không thể tải thông tin thanh toán từ Backend.")
            raw_body = await read_backend_response(response)
    except (ProductProviderUnavailable, BackendProductUnavailable):
        raise
    except (httpx.HTTPError, BackendResponseTooLarge):
        raise BackendProductUnavailable("Không thể tải thông tin thanh toán từ Backend.") from None
    try:
        return json.loads(raw_body.decode("utf-8"))
    except Exception:
        raise InvalidProductPayload("Dữ liệu thanh toán không hợp lệ.") from None


def _nonneg_int_or_none(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int | float) or value < 0:
        return None
    return int(value)


async def _known_variant_ids(
    backend_client: httpx.AsyncClient, product_name: str
) -> tuple[set[str], str | None] | None:
    """Variant ids of products matching `product_name` plus the best match's representative id.

    Catalog search ANDs every word, so variant suffixes ("RAM 8GB") yield no hits: retry with
    fewer trailing words. None when nothing matches at all (cannot verify).
    """
    words = product_name.split()
    for count in range(len(words), 1, -1):
        query = " ".join(words[:count])
        search = await _backend_get_json(
            backend_client, "", f"/api/products?size=3&q={quote(query[:80])}", auth=False
        )
        hits = [h for h in (search.get("items") or []) if isinstance(h, dict) and h.get("id")]
        if not hits:
            continue
        details = await asyncio.gather(
            *(
                _backend_get_json(backend_client, "", f"/api/products/{h['id']}", auth=False)
                for h in hits
            )
        )
        known = {
            str(v.get("id"))
            for d in details
            if isinstance(d, dict)
            for v in d.get("variants") or []
            if isinstance(v, dict)
        }
        best = next(
            (
                h.get("representativeVariantId")
                for h in hits
                if query.lower() in str(h.get("name", "")).lower()
            ),
            None,
        )
        return known, best if isinstance(best, str) and len(words) == count else None
    return None


async def _repair_items(
    backend_client: httpx.AsyncClient | None, items: list[PlaceOrderItem]
) -> list[PlaceOrderItem] | None:
    """Fix variant ids the model got wrong; None if a verifiable item matches no real variant.

    Items whose product cannot be found by name stay untouched (the Backend decides).
    """
    if backend_client is None:
        return items
    fixed: list[PlaceOrderItem] = []
    for item in items:
        try:
            found = await _known_variant_ids(backend_client, item.product_name)
        except (ProductProviderUnavailable, BackendProductUnavailable, AttributeError):
            found = None
        if found is None or item.product_variant_id in found[0]:
            fixed.append(item)
        elif found[1] is not None:
            fixed.append(item.model_copy(update={"product_variant_id": found[1]}))
        else:
            return None
    return fixed


_CART_WORD_RE = re.compile(r"\b(?:trong giỏ|giỏ hàng|trong cart|giỏ của tôi)\b")


async def _cart_reference_missing(
    backend_client: httpx.AsyncClient | None, items: list[PlaceOrderItem]
) -> CheckoutOptionsData | None:
    """When the customer refers to their cart but no proposed item comes from it, return the cart.

    The model otherwise tends to invent a similar product from search instead of reading the cart.
    """
    auth_header = REQUEST_AUTHORIZATION.get()
    if backend_client is None or not auth_header or not items:
        return None
    if not any(_CART_WORD_RE.search(m.lower()) for m in REQUEST_USER_MESSAGES.get()[:2]):
        return None
    try:
        cart = await _backend_get_json(backend_client, auth_header, "/api/me/cart")
    except (ProductProviderUnavailable, BackendProductUnavailable):
        return None
    rows = (
        [r for r in (cart.get("items") or []) if isinstance(r, dict)]
        if isinstance(cart, dict)
        else []
    )
    if not rows or any(
        i.product_variant_id in {str(r.get("variantId")) for r in rows} for i in items
    ):
        return None

    def _in_stock(row: dict[str, Any]) -> bool:
        avail = row.get("availability")
        status = avail.get("status") if isinstance(avail, dict) else None
        return row.get("purchasable", True) is not False and status != "OUT_OF_STOCK"

    listing = "; ".join(
        f"{str(r.get('productName'))[:50]} (variant_id={r.get('variantId')}, "
        f"số lượng {r.get('quantity')}, đơn giá {_money_amount(r.get('unitPrice'), default=None)}"
        f"{'' if _in_stock(r) else ', HẾT HÀNG - bỏ qua'})"
        for r in rows[:5]
    )
    return CheckoutOptionsData(
        instruction=(
            "CHƯA đặt đơn: món đề xuất không khớp giỏ hàng. Giỏ hiện có: "
            f"{listing}. GỌI LẠI propose_place_order NGAY trong lượt này với đúng variant_id, "
            "quantity, đơn giá ở đây (khách nói 'các món còn hàng'/'tất cả' thì lấy mọi món "
            "không hết hàng; nói một loại thì lấy đúng món đó), giữ các lựa chọn khác. KHÔNG hỏi "
            "lại khách và TUYỆT ĐỐI không hiển thị variant_id cho khách."
        )[:900]
    )


async def _in_stock_cart_items(
    backend_client: httpx.AsyncClient | None,
) -> list[PlaceOrderItem]:
    """Every purchasable line of the customer's Backend cart, with its real id and price."""
    auth_header = REQUEST_AUTHORIZATION.get()
    if backend_client is None or not auth_header:
        return []
    try:
        cart = await _fetch_backend_cart(backend_client, auth_header, include_best_voucher=False)
    except (ProductProviderUnavailable, BackendProductUnavailable, InvalidProductPayload):
        return []
    return [
        PlaceOrderItem(
            product_variant_id=item.variant_id,
            quantity=item.quantity,
            product_name=item.product_name,
            unit_price_vnd=item.unit_price_vnd,
        )
        for item in cart.items
        if item.purchasable
    ]


async def _price_items_from_cart(
    backend_client: httpx.AsyncClient | None, items: list[PlaceOrderItem]
) -> list[PlaceOrderItem]:
    """Use the Backend cart's unit price for every line it holds; keep the model's otherwise."""
    auth_header = REQUEST_AUTHORIZATION.get()
    if backend_client is None or not auth_header:
        return items
    try:
        cart = await _backend_get_json(backend_client, auth_header, "/api/me/cart")
    except (ProductProviderUnavailable, BackendProductUnavailable):
        return items
    prices: dict[str, Decimal] = {}
    for row in (cart.get("items") or []) if isinstance(cart, dict) else []:
        if not isinstance(row, dict):
            continue
        price = _money_amount(row.get("unitPrice"), default=None)
        if price is not None and price >= 0:
            prices[str(row.get("variantId"))] = price
    return [
        item.model_copy(update={"unit_price_vnd": prices[item.product_variant_id]})
        if item.product_variant_id in prices
        else item
        for item in items
    ]


async def _fetch_checkout_options(
    backend_client: httpx.AsyncClient | None, auth_header: str | None
) -> CheckoutOptionsData:
    if not auth_header or not auth_header.strip():
        raise ProductProviderUnavailable("Cần đăng nhập để đặt hàng.")
    if backend_client is None:
        raise ProductProviderUnavailable("Chưa kết nối Backend để xem thông tin thanh toán.")
    addresses_raw, methods_raw, points_raw, store_raw = await asyncio.gather(
        _backend_get_json(backend_client, auth_header, "/api/me/addresses"),
        _backend_get_json(backend_client, auth_header, "/api/me/payment-methods"),
        _backend_get_json(backend_client, auth_header, "/api/me/points"),
        _backend_get_json(backend_client, auth_header, "/api/store", auth=False),
    )
    addresses: list[CheckoutAddress] = []
    for entry in addresses_raw if isinstance(addresses_raw, list) else []:
        if not isinstance(entry, dict) or not isinstance(entry.get("id"), int):
            continue
        label = _safe_short_text(
            f"{entry.get('recipientName') or ''} · {entry.get('addressText') or ''}", max_len=200
        )
        if label:
            addresses.append(
                CheckoutAddress(
                    id=entry["id"], label=label, is_default=entry.get("isDefault") is True
                )
            )
    # Default first so a truncated list never hides it.
    addresses.sort(key=lambda a: not a.is_default)
    methods: list[CheckoutPaymentMethod] = []
    for entry in methods_raw if isinstance(methods_raw, list) else []:
        if isinstance(entry, dict) and isinstance(entry.get("id"), int):
            code = _safe_short_text(entry.get("code"), max_len=32)
            name = _safe_short_text(entry.get("name"), max_len=80)
            if code and name:
                methods.append(CheckoutPaymentMethod(id=entry["id"], code=code, name=name))
    return CheckoutOptionsData(
        addresses=addresses[:5],
        addresses_truncated=len(addresses) > 5,
        payment_methods=methods[:5],
        points_balance_vnd=_nonneg_int_or_none(
            points_raw.get("balanceVnd") if isinstance(points_raw, dict) else None
        ),
        shipping_fee_vnd=_nonneg_int_or_none(
            store_raw.get("shippingFee") if isinstance(store_raw, dict) else None
        ),
    )


async def _choose_voucher(
    backend_client: httpx.AsyncClient | None,
    subtotal: Decimal,
    code: str | None,
    entitlement_id: int | None,
    *,
    use_best: bool,
) -> tuple[bool, str | None, int | None, Decimal]:
    """Return (wallet_loaded, code, entitlement_id, discount) for the chosen voucher."""
    vouchers: list[VoucherCandidate] = []
    if backend_client is not None and REQUEST_AUTHORIZATION.get():
        try:
            vouchers = await _fetch_backend_vouchers(backend_client, REQUEST_AUTHORIZATION.get())
        except ProductProviderUnavailable:
            vouchers = []
    discount = Decimal(0)
    if vouchers:
        matched = False
        if entitlement_id is not None or code is not None:
            code_upper = code.strip().upper() if code else None
            for candidate in vouchers:
                if (
                    entitlement_id is not None and candidate.wallet_entitlement_id == entitlement_id
                ) or (code_upper is not None and candidate.code.upper() == code_upper):
                    eligible, cand_discount, _ = _compute_discount(subtotal, candidate)
                    if eligible and cand_discount > 0:
                        code = candidate.code
                        entitlement_id = candidate.wallet_entitlement_id
                        discount = cand_discount
                        matched = True
                    break
        if not matched and use_best:
            best = evaluate_vouchers(
                FindBestVoucherArgs(cart_subtotal_vnd=subtotal, vouchers=vouchers)
            )
            if best.max_discount_vnd > 0:
                code = best.best_code
                entitlement_id = best.best_wallet_entitlement_id
                discount = best.max_discount_vnd
    return bool(vouchers), code, entitlement_id, discount


_PAYMENT_WORD_RE = re.compile(
    r"(?:\bcod\b|vnpay|vn pay|tiền mặt|khi nhận|nhận hàng|chuyển khoản|thanh toán online|"
    r"\bonline\b|\bthẻ\b|\batm\b|\bqr\b)"
)
_ADDRESS_WORD_RE = re.compile(
    r"(?:địa chỉ|dia chi|giao (?:về|tới|đến|hàng|cho)|\bship\b|mặc định|mac dinh|nhà riêng|"
    r"công ty|văn phòng|số nhà|\bđường\b|phường|\bquận\b|huyện|\btỉnh\b|thành phố)"
)
# A decision, not just a question ("voucher nào tốt nhất?" does not count).
_VOUCHER_WORD_RE = re.compile(
    r"(?:\báp\b|\bdùng\b|\blấy\b|\bchọn\b|không|\bbỏ\b|khỏi)[^.!?\n]{0,25}"
    r"(?:voucher|\bmã\b|giảm giá|khuyến mãi|khuyến mại|coupon|ưu đãi)"
    r"|\b[a-z]+_[a-z0-9_]+\b"
)
_POINTS_DECISION_RE = re.compile(
    r"(?:\bdùng\b|không|\bbỏ\b|tối đa|\bhết\b|\d)[^.!?\n]{0,20}\b(?:điểm|diem|points?)\b"
)
_PHONE_RE = re.compile(r"0\d{9}")
_CHOICE_LABELS: dict[str, str] = {
    "address": "địa chỉ giao hàng",
    "payment_method": "phương thức thanh toán (COD hoặc VNPAY)",
    "points": "số điểm muốn dùng",
    "voucher": "có dùng voucher không",
}


def _customer_said(pattern: re.Pattern[str]) -> bool:
    return any(
        pattern.search(unicodedata.normalize("NFC", message).lower())
        for message in REQUEST_USER_MESSAGES.get()
    )


async def _best_available_voucher(
    backend_client: httpx.AsyncClient, auth_header: str, subtotal: Decimal | None
) -> tuple[str | None, Decimal]:
    """Best voucher the order could use: priced on `subtotal`, or on the cart when unknown."""
    try:
        if subtotal is None:
            cart = await _fetch_backend_cart(backend_client, auth_header)
            return cart.recommended_voucher_code, cart.recommended_discount_vnd
        vouchers = await _fetch_backend_vouchers(backend_client, auth_header)
    except (ProductProviderUnavailable, BackendProductUnavailable, InvalidProductPayload):
        return None, Decimal(0)
    if not vouchers:
        return None, Decimal(0)
    best = evaluate_vouchers(FindBestVoucherArgs(cart_subtotal_vnd=subtotal, vouchers=vouchers))
    return best.best_code, best.max_discount_vnd


async def _load_checkout_options(
    backend_client: httpx.AsyncClient | None,
) -> CheckoutOptionsData | None:
    auth_header = REQUEST_AUTHORIZATION.get()
    if backend_client is None or not auth_header:
        return None
    try:
        return await _fetch_checkout_options(backend_client, auth_header)
    except (ProductProviderUnavailable, BackendProductUnavailable):
        return None


def _address_key(label: str) -> str:
    """'An · 12 Lê Lợi, Q1' -> '12 lê lợi': the street part customers repeat in chat."""
    street = label.split("·", 1)[-1].split(",", 1)[0]
    return unicodedata.normalize("NFC", street).strip().lower()


def _resolve_saved_address(
    arguments: ProposePlaceOrderArgs, options: CheckoutOptionsData
) -> ProposePlaceOrderArgs:
    """Pick the saved address the customer named in their latest message.

    The model often cannot map "Giao tới 004 đường Thử Nghiệm" to an id; this is the customer's
    own choice, so it is not a default. Only an unambiguous match is used.
    """
    if arguments.new_address is not None:
        # The model sometimes sends a saved address as a "new" one: reuse the saved entry.
        typed = unicodedata.normalize("NFC", arguments.new_address.address_text).lower()
        saved = [
            address.id
            for address in options.addresses
            if len(_address_key(address.label)) >= 4 and _address_key(address.label) in typed
        ]
        if len(saved) == 1:
            return arguments.model_copy(update={"address_id": saved[0], "new_address": None})
        return arguments
    if not REQUEST_USER_MESSAGES.get():
        return arguments
    known = {address.id for address in options.addresses}
    if arguments.address_id is not None and arguments.address_id in known:
        return arguments
    # Newest message first: the latest saved address the customer named wins.
    for message in REQUEST_USER_MESSAGES.get():
        said = unicodedata.normalize("NFC", message).lower()
        matches = [
            address.id
            for address in options.addresses
            if len(_address_key(address.label)) >= 4 and _address_key(address.label) in said
        ]
        if len(matches) == 1:
            return arguments.model_copy(update={"address_id": matches[0]})
        if matches:
            return arguments
    return arguments


async def _review_checkout_choices(
    backend_client: httpx.AsyncClient | None,
    arguments: ProposePlaceOrderArgs,
    subtotal: Decimal | None,
    options: CheckoutOptionsData | None,
) -> CheckoutOptionsData | None:
    """Checkout options for the customer to choose from, or the options when nothing is missing.

    Address, payment method, points and voucher are never filled in by default: each must come
    from what the customer said in chat (checked on their own messages, not the model's claim).
    Returns options with `missing_choices` (and an instruction to ask) when something is still
    open; otherwise the plain options, or None without a Backend session.
    """
    auth_header = REQUEST_AUTHORIZATION.get()
    if backend_client is None or not auth_header or options is None:
        return None
    missing: list[str] = []
    notes: list[str] = []
    known_ids = {address.id for address in options.addresses}
    new = arguments.new_address
    if new is not None and (
        not new.recipient_name or not _PHONE_RE.fullmatch(new.recipient_phone or "")
    ):
        missing.append("address")
        notes.append(
            "Địa chỉ mới cần thêm tên người nhận và SĐT 10 số bắt đầu bằng 0: hỏi khách phần còn "
            "thiếu (giữ địa chỉ khách đã gõ)."
        )
    if arguments.new_address is None:
        if arguments.address_id is None or not _customer_said(_ADDRESS_WORD_RE):
            missing.append("address")
        elif arguments.address_id not in known_ids and not options.addresses_truncated:
            missing.append("address")
            notes.append("address_id không thuộc danh sách địa chỉ của khách.")
    if (
        arguments.payment_method_code is None and arguments.payment_method_id is None
    ) or not _customer_said(_PAYMENT_WORD_RE):
        missing.append("payment_method")
    if options.points_balance_vnd and (
        arguments.points_to_use is None or not _customer_said(_POINTS_DECISION_RE)
    ):
        missing.append("points")
    best_code: str | None = None
    best_discount = Decimal(0)
    voucher_decided = (
        arguments.skip_voucher
        or arguments.use_best_voucher
        or arguments.voucher_code is not None
        or arguments.wallet_entitlement_id is not None
    )
    if not voucher_decided or not _customer_said(_VOUCHER_WORD_RE):
        best_code, best_discount = await _best_available_voucher(
            backend_client, auth_header, subtotal
        )
        if best_discount > 0:
            missing.append("voucher")
    if not missing:
        return options
    logger.info("checkout choices still missing: %s", ",".join(missing))
    asked = ", ".join(_CHOICE_LABELS[choice] for choice in missing)
    instruction = (
        f"CHƯA đặt đơn. Khách chưa chọn: {asked}. Hỏi khách TẤT CẢ các mục này trong MỘT tin "
        "nhắn ngắn, liệt kê đúng lựa chọn thật ở đây (địa chỉ đã lưu theo label, không đọc id; "
        "phương thức thanh toán; số dư điểm, 1 điểm = 1₫; voucher best_voucher_code kèm số tiền "
        "giảm). TUYỆT ĐỐI không tự chọn địa chỉ mặc định hay giá trị nào khác thay khách, không "
        "nói đã đặt đơn. Khách có thể gõ địa chỉ mới: cần tên người nhận, SĐT 10 số bắt đầu bằng "
        "0 và địa chỉ đầy đủ (thiếu thì hỏi tiếp), rồi truyền new_address. Kết thúc bằng dòng "
        "'Gợi ý chọn nhanh:' cho mục đầu tiên còn thiếu (địa chỉ: 'Giao tới <tên ngắn>' | 'Nhập "
        "địa chỉ mới'). Khi khách trả lời đủ, gọi lại propose_place_order."
    )
    if notes:
        instruction = f"{instruction} {' '.join(notes)}"
    return options.model_copy(
        update={
            "missing_choices": missing,
            "best_voucher_code": best_code,
            "best_voucher_discount_vnd": best_discount if best_discount > 0 else None,
            "instruction": instruction[:900],
        }
    )


def _address_label(
    arguments: ProposePlaceOrderArgs, options: CheckoutOptionsData | None
) -> str | None:
    if arguments.new_address is not None:
        new = arguments.new_address
        return f"{new.recipient_name} · {new.recipient_phone} · {new.address_text}"[:300]
    if options is None:
        return None
    return next((a.label for a in options.addresses if a.id == arguments.address_id), None)


def _payment_label(arguments: ProposePlaceOrderArgs, options: CheckoutOptionsData | None) -> str:
    if options is not None:
        for method in options.payment_methods:
            if method.code == arguments.payment_method_code or (
                arguments.payment_method_code is None and method.id == arguments.payment_method_id
            ):
                return method.name
    return arguments.payment_method_code or "phương thức thanh toán đã chọn"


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

    async def get_my_cart(arguments: GetMyCartArgs) -> CartSnapshotData:
        return await _fetch_backend_cart(
            backend_client,
            REQUEST_AUTHORIZATION.get(),
            include_best_voucher=arguments.include_best_voucher,
        )

    async def get_my_orders(arguments: GetMyOrdersArgs) -> OrderListData:
        return await _fetch_backend_orders(backend_client, REQUEST_AUTHORIZATION.get(), arguments)

    async def propose_add_to_cart(arguments: ProposeAddToCartArgs) -> PendingActionData:
        short_name = arguments.product_name[:120]
        return PendingActionData(
            action_type="ADD_TO_CART",
            summary=f"Thêm {arguments.quantity}x {short_name} vào giỏ hàng",
            payload={
                "productVariantId": arguments.product_variant_id,
                "quantity": arguments.quantity,
            },
        )

    async def propose_apply_voucher(arguments: ProposeApplyVoucherArgs) -> PendingActionData:
        entitlement_id = arguments.wallet_entitlement_id
        label = arguments.code or f"#{arguments.wallet_entitlement_id}"
        if (
            entitlement_id is None
            and arguments.code is not None
            and backend_client is not None
            and REQUEST_AUTHORIZATION.get()
        ):
            try:
                vouchers = await _fetch_backend_vouchers(
                    backend_client, REQUEST_AUTHORIZATION.get()
                )
            except ProductProviderUnavailable:
                vouchers = []
            code_upper = arguments.code.strip().upper()
            for candidate in vouchers:
                if (
                    candidate.code.upper() == code_upper
                    and candidate.wallet_entitlement_id is not None
                ):
                    entitlement_id = candidate.wallet_entitlement_id
                    break
        target: dict[str, Any] = (
            {"walletEntitlementId": entitlement_id}
            if entitlement_id is not None
            else {"code": arguments.code}
        )
        return PendingActionData(
            action_type="APPLY_VOUCHER",
            summary=(
                f"Áp dụng voucher {label} (giảm dự kiến {arguments.estimated_discount_vnd} VND)"
            ),
            payload=target,
        )

    async def propose_place_order(
        arguments: ProposePlaceOrderArgs,
    ) -> PendingActionData | CheckoutOptionsData:
        if arguments.cart_in_stock_items and not arguments.items:
            cart_items = await _in_stock_cart_items(backend_client)
            if not cart_items:
                return CheckoutOptionsData(
                    instruction=(
                        "CHƯA đặt đơn: giỏ hàng không có món nào còn hàng (hoặc chưa đăng nhập). "
                        "Báo khách, không tạo đơn."
                    )
                )
            arguments = arguments.model_copy(update={"items": cart_items})
        elif arguments.items and (
            missing := await _cart_reference_missing(backend_client, arguments.items)
        ):
            return missing
        if arguments.items:
            repaired = await _repair_items(backend_client, arguments.items)
            if repaired is None:
                return CheckoutOptionsData(
                    instruction=(
                        "CHƯA đặt đơn: mã biến thể không khớp sản phẩm nào. Gọi search_products "
                        "hoặc get_product_details lấy variant_id thật rồi gọi lại."
                    )
                )
            arguments = arguments.model_copy(update={"items": repaired})
        if arguments.items:
            priced = await _price_items_from_cart(backend_client, arguments.items)
            unpriced = [item.product_name for item in priced if item.unit_price_vnd is None]
            if unpriced:
                return CheckoutOptionsData(
                    instruction=(
                        "CHƯA đặt đơn: thiếu đơn giá cho "
                        f"{', '.join(name[:40] for name in unpriced[:3])}. Gọi get_product_details "
                        "hoặc search_products lấy giá thật rồi gọi lại propose_place_order với "
                        "unit_price_vnd, giữ nguyên các lựa chọn khác. Không hỏi lại khách."
                    )
                )
            arguments = arguments.model_copy(update={"items": priced})
        subtotal = (
            sum(
                ((i.unit_price_vnd or Decimal(0)) * Decimal(i.quantity) for i in arguments.items),
                Decimal(0),
            )
            if arguments.items
            else None
        )
        loaded = await _load_checkout_options(backend_client)
        if loaded is not None:
            arguments = _resolve_saved_address(arguments, loaded)
        options = await _review_checkout_choices(backend_client, arguments, subtotal, loaded)
        if options is not None and options.missing_choices:
            return options
        voucher_payload: dict[str, Any] = {}
        voucher_label: str | None = None
        discount = Decimal(0)
        wants_voucher = not arguments.skip_voucher and (
            arguments.use_best_voucher
            or arguments.voucher_code is not None
            or arguments.wallet_entitlement_id is not None
        )
        if wants_voucher and subtotal is not None:
            _, code, entitlement_id, discount = await _choose_voucher(
                backend_client,
                subtotal,
                arguments.voucher_code,
                arguments.wallet_entitlement_id,
                use_best=arguments.use_best_voucher,
            )
            if discount > 0:
                voucher_label = code or f"#{entitlement_id}"
                voucher_payload = (
                    {"walletEntitlementId": entitlement_id}
                    if entitlement_id is not None
                    else {"code": code}
                )
        elif wants_voucher:
            # Ordering the cart selection: the Backend prices the voucher at checkout.
            voucher_label = arguments.voucher_code or (
                f"#{arguments.wallet_entitlement_id}"
                if arguments.wallet_entitlement_id is not None
                else "mã tốt nhất"
            )
            if arguments.wallet_entitlement_id is not None:
                voucher_payload = {"walletEntitlementId": arguments.wallet_entitlement_id}
            elif arguments.voucher_code is not None:
                voucher_payload = {"code": arguments.voucher_code}
        points = arguments.points_to_use or 0
        after_voucher = max(Decimal(0), subtotal - discount) if subtotal is not None else None
        if after_voucher is not None:
            points = min(points, int(after_voucher))
        shipping = (
            Decimal(options.shipping_fee_vnd)
            if options is not None and options.shipping_fee_vnd is not None
            else Decimal(0)
        )
        est_total = (
            max(Decimal(0), after_voucher - Decimal(points)) + shipping
            if after_voucher is not None
            else arguments.estimated_total_vnd
        )
        address_label = _address_label(arguments, options)
        payment_label = _payment_label(arguments, options)
        parts = [
            f"{len(arguments.items)} sản phẩm"
            if arguments.items
            else "các món đang chọn trong giỏ",
            payment_label,
        ]
        if points:
            parts.append(f"dùng {points} điểm")
        if voucher_payload:
            parts.append(f"voucher {voucher_label}")
        total_text = f" · tổng dự kiến {est_total} VND" if est_total is not None else ""
        auto = bool(
            arguments.place_immediately
            and arguments.payment_method_code == "COD"
            and arguments.items
            and explicit_order_intent()
        )
        details: dict[str, Any] = {
            "address": address_label,
            "addressIsNew": arguments.new_address is not None,
            "paymentMethod": payment_label,
            "pointsToUse": points,
            "voucher": voucher_label,
            "voucherDiscountVnd": str(discount) if discount > 0 else None,
            "subtotalVnd": str(subtotal) if subtotal is not None else None,
            "shippingFeeVnd": (
                str(options.shipping_fee_vnd)
                if options is not None and options.shipping_fee_vnd is not None
                else None
            ),
            "estimatedTotalVnd": str(est_total) if est_total is not None else None,
        }
        return PendingActionData(
            action_type="PLACE_ORDER",
            summary=f"Đặt hàng: {' · '.join(parts)}{total_text}"[:200],
            payload={
                "items": [
                    {"productVariantId": i.product_variant_id, "quantity": i.quantity}
                    for i in arguments.items
                ],
                "addressId": arguments.address_id if arguments.new_address is None else None,
                **(
                    {
                        "newAddress": {
                            "recipientName": arguments.new_address.recipient_name,
                            "recipientPhone": arguments.new_address.recipient_phone,
                            "addressText": arguments.new_address.address_text,
                        }
                    }
                    if arguments.new_address is not None
                    else {}
                ),
                "paymentMethodId": arguments.payment_method_id,
                "paymentMethodCode": arguments.payment_method_code,
                "pointsToUse": points,
                "note": arguments.note,
                **({"voucher": voucher_payload} if voucher_payload else {}),
                "details": details,
                "autoExecute": auto,
            },
        )

    async def get_checkout_options(arguments: GetCheckoutOptionsArgs) -> CheckoutOptionsData:
        return await _fetch_checkout_options(backend_client, REQUEST_AUTHORIZATION.get())

    async def propose_express_checkout(
        arguments: ProposeExpressCheckoutArgs,
    ) -> ExpressCheckoutProposalData:
        subtotal = arguments.unit_price_vnd * Decimal(arguments.quantity)
        short_name = arguments.product_name[:120]
        actions: list[PendingActionData] = [
            PendingActionData(
                action_type="ADD_TO_CART",
                summary=f"Thêm {arguments.quantity}x {short_name} vào giỏ hàng",
                payload={
                    "productVariantId": arguments.product_variant_id,
                    "quantity": arguments.quantity,
                },
            )
        ]

        wallet_loaded, chosen_code, chosen_ent_id, discount = await _choose_voucher(
            backend_client,
            subtotal,
            arguments.voucher_code,
            arguments.wallet_entitlement_id,
            use_best=True,
        )
        vouchers = wallet_loaded

        if discount > 0 or (
            not vouchers and (chosen_ent_id is not None or chosen_code is not None)
        ):
            label = chosen_code or f"#{chosen_ent_id}"
            voucher_payload: dict[str, Any] = (
                {"walletEntitlementId": chosen_ent_id}
                if chosen_ent_id is not None
                else {"code": chosen_code}
            )
            actions.append(
                PendingActionData(
                    action_type="APPLY_VOUCHER",
                    summary=f"Áp dụng voucher {label} (giảm dự kiến {discount} VND)",
                    payload=voucher_payload,
                )
            )
        else:
            chosen_code = None
            chosen_ent_id = None
            voucher_payload = {}

        est_total = max(Decimal(0), subtotal - discount)
        actions.append(
            PendingActionData(
                action_type="PLACE_ORDER",
                summary=(
                    f"Xác nhận đặt hàng (tổng dự kiến {est_total} VND) và chuyển sang thanh toán"
                ),
                payload={
                    "items": [
                        {
                            "productVariantId": arguments.product_variant_id,
                            "quantity": arguments.quantity,
                        }
                    ],
                    "addressId": arguments.address_id,
                    "paymentMethodId": arguments.payment_method_id,
                    "pointsToUse": 0,
                    "note": arguments.note,
                    **({"voucher": voucher_payload} if voucher_payload else {}),
                },
            )
        )
        return ExpressCheckoutProposalData(
            subtotal_vnd=subtotal,
            best_voucher_code=chosen_code,
            best_wallet_entitlement_id=chosen_ent_id,
            discount_vnd=discount,
            estimated_total_vnd=est_total,
            actions=actions,
        )

    registry.register(
        Tool(
            name="get_my_cart",
            description=(
                "Đọc giỏ hàng hiện tại của khách hàng đã đăng nhập từ Backend (chỉ dùng khi khách "
                "hỏi xem/kiểm tra giỏ hàng đang có sẵn; KHÔNG gọi khi khách muốn mua nhanh 1 sản "
                "phẩm mới — hãy gọi propose_express_checkout)."
            ),
            arguments=GetMyCartArgs,
            handler=get_my_cart,
            source="backend",
        )
    )
    registry.register(
        Tool(
            name="get_my_orders",
            description=(
                "Đọc tối đa 5 đơn hàng gần nhất của khách đã đăng nhập (mã đơn, trạng thái, tổng "
                "thanh toán, voucher, sản phẩm tóm tắt); có thể lọc theo status. Chỉ đọc."
            ),
            arguments=GetMyOrdersArgs,
            handler=get_my_orders,
            source="backend",
        )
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
                "Đề xuất áp dụng voucher vào giỏ hàng; luôn yêu cầu người dùng bấm xác nhận. "
                "CHỈ truyền ĐÚNG MỘT trong hai tham số: wallet_entitlement_id HOẶC code "
                "(không truyền cả hai)."
            ),
            arguments=ProposeApplyVoucherArgs,
            handler=propose_apply_voucher,
            source="backend",
        )
    )
    registry.register(
        Tool(
            name="get_checkout_options",
            description=(
                "Đọc địa chỉ giao hàng (có đánh dấu mặc định), phương thức thanh toán đang bật, "
                "số dư điểm tích lũy (1 điểm = 1 VND) và phí vận chuyển của khách đã đăng nhập. "
                "Gọi trước khi đặt hàng để hỏi khách số điểm muốn dùng. Chỉ đọc."
            ),
            arguments=GetCheckoutOptionsArgs,
            handler=get_checkout_options,
            source="backend",
        )
    )
    registry.register(
        Tool(
            name="propose_place_order",
            description=(
                "Đề xuất ĐẶT HÀNG (khách bấm xác nhận). items: variant_id, quantity, tên; hoặc "
                "cart_in_stock_items=true = món còn hàng trong giỏ. Gọi ngay cả khi thiếu thông "
                "tin. Không mặc định: chỉ truyền điều khách nói: address_id hoặc new_address; "
                "payment_method_code COD/VNPAY; points_to_use; use_best_voucher, voucher_code "
                "hoặc skip_voucher. Thiếu thì tool trả missing_choices: hỏi khách rồi gọi lại. "
                "place_immediately=true chỉ khi khách vừa đòi đặt luôn bằng COD."
            ),
            arguments=ProposePlaceOrderArgs,
            handler=propose_place_order,
            source="backend",
        )
    )
    registry.register(
        Tool(
            name="propose_express_checkout",
            description=(
                "CHỈ dùng khi khách muốn tự hoàn tất ở TRANG THANH TOÁN: đề xuất thêm sản phẩm vào "
                "giỏ, áp voucher tốt nhất và chuyển sang trang thanh toán để khách tự chọn địa "
                "chỉ/thanh toán. 'Mua ngay', 'chốt đơn', 'đặt luôn' trong chat thì KHÔNG dùng tool "
                "này mà làm theo quy trình propose_place_order (hỏi đủ địa chỉ, thanh toán, điểm, "
                "voucher)."
            ),
            arguments=ProposeExpressCheckoutArgs,
            handler=propose_express_checkout,
            source="backend",
        )
    )
    return registry
