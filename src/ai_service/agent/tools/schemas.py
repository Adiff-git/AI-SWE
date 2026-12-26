"""Internal read-only DTOs, not an agreed Backend API contract."""

from __future__ import annotations

from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

type Identifier = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, min_length=1, max_length=128, pattern=r"^[^\x00-\x1f\x7f]+$"
    ),
]
type ShortText = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, min_length=1, max_length=200, pattern=r"^[^\x00-\x1f\x7f]+$"
    ),
]
type Currency = Annotated[str, StringConstraints(pattern=r"^[A-Z]{3}$")]
type ReviewText = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, min_length=1, max_length=300, pattern=r"^[^\x00-\x1f\x7f]+$"
    ),
]
type ToolSource = Literal["backend", "fake", "unavailable"]


def _decimal(value: object) -> Decimal:
    # JSON numbers are parsed as Decimal by the dispatcher. Never round-trip money
    # through a binary float, including for directly injected providers/callers.
    if isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
        raise ValueError("Money requires an exact decimal string or number")
    try:
        return Decimal(value)
    except ArithmeticError:
        raise ValueError("Invalid decimal") from None


type Money = Annotated[Decimal, BeforeValidator(_decimal)]
type ImageURL = Annotated[
    str, StringConstraints(max_length=2048, pattern=r"^https?://[^\s\x00-\x1f\x7f]+$")
]


type SortOption = Literal["relevance", "price-asc", "price-desc", "name-asc", "name-desc"]
type SpecOperator = Literal["eq", "gt", "gte", "lt", "lte", "between", "prefix", "contains"]


class SpecFilterAlternative(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    op: SpecOperator = Field(
        description=(
            "Quantity keys use eq/gt/gte/lt/lte/between; text keys use eq/prefix/contains."
        )
    )
    value: ShortText | int | bool | Money | None = Field(
        default=None, description="Numeric for quantity keys, string for text keys."
    )
    min: int | Money | None = None
    max: int | Money | None = None
    unit: ShortText | None = Field(
        default=None,
        description="Required for quantity keys: GB, inch, or mAh. Omit for text keys.",
    )

    @model_validator(mode="after")
    def validate_operand(self) -> SpecFilterAlternative:
        if self.op == "between":
            if self.value is not None or self.min is None or self.max is None:
                raise ValueError("between requires min and max without value")
            if Decimal(self.min) > Decimal(self.max):
                raise ValueError("Specification min exceeds max")
            return self
        if self.min is not None or self.max is not None or self.value is None:
            raise ValueError("Non-between operator requires value without min/max")
        if isinstance(self.value, bool):
            if self.op != "eq" or self.unit is not None:
                raise ValueError("Boolean spec filter supports only eq without unit")
        elif isinstance(self.value, str):
            if self.op not in ("eq", "prefix", "contains") or self.unit is not None:
                raise ValueError("Text spec filter supports eq/prefix/contains without unit")
        elif self.op in ("prefix", "contains"):
            raise ValueError("Numeric spec filter does not support prefix/contains")
        return self


class SpecFilterGroup(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    key: Identifier = Field(
        description=(
            "Quantity keys: physical_ram(GB), installed_storage_gb(GB), internal_storage(GB), "
            "display_diagonal(inch), battery_capacity_mah(mAh). "
            "Text keys: display_resolution, cpu_model, cpu_family, gpu_model, "
            "operating_system, intended_usage."
        )
    )
    alternatives: list[SpecFilterAlternative] = Field(min_length=1, max_length=4)


class SearchProductsArgs(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    query: ShortText | None = Field(
        default=None,
        description="Optional short English keyword; omit when filtering by category/spec_filters.",
    )
    category: Identifier | None = None
    brand_ids: list[Identifier] | None = Field(default=None, min_length=1, max_length=20)
    min_price: Money | None = Field(default=None, ge=0, le=Decimal("1e15"), allow_inf_nan=False)
    max_price: Money | None = Field(default=None, ge=0, le=Decimal("1e15"), allow_inf_nan=False)
    currency: Currency | None = None
    sort: SortOption | None = None
    spec_filters: list[SpecFilterGroup] | None = Field(
        default=None,
        min_length=1,
        max_length=8,
        description=(
            "Requires category UUID. Use approved spec keys, e.g. "
            '[{"key":"physical_ram","alternatives":[{"op":"gte","value":16,"unit":"GB"}]}].'
        ),
    )

    @model_validator(mode="after")
    def validate_prices(self) -> SearchProductsArgs:
        if self.query is None and self.category is None:
            raise ValueError("Search requires query or category")
        if self.query is None and self.sort == "relevance":
            raise ValueError("sort='relevance' requires query")
        if (self.min_price is not None or self.max_price is not None) and self.currency is None:
            raise ValueError("Price constraints require an explicit currency")
        if (
            self.min_price is not None
            and self.max_price is not None
            and self.min_price > self.max_price
        ):
            raise ValueError("Minimum price exceeds maximum price")
        if self.spec_filters is not None:
            if self.category is None:
                raise ValueError("spec_filters requires category")
            keys = [group.key for group in self.spec_filters]
            if len(set(keys)) != len(keys):
                raise ValueError("Duplicate specification filter key")
        return self


class ProductDetailsArgs(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    product_id: Identifier


class ListCategoriesArgs(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class CategoryItem(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore", frozen=True)

    category_id: Identifier
    name: ShortText
    parent_category_id: Identifier | None = None


class ProductReviewsArgs(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    product_id: Identifier
    rating: int | None = Field(default=None, ge=1, le=5)
    sort: Literal["createdAt,desc", "createdAt,asc", "rating,desc", "rating,asc"] | None = None


class ProductReviewItem(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore", frozen=True)

    rating: int = Field(ge=1, le=5)
    comment: ReviewText | None = None
    comment_truncated: bool = False
    verified_purchase: bool = False
    purchased_options: dict[Identifier, ShortText] = Field(default_factory=dict, max_length=10)


class Price(BaseModel):
    """Exact currency units, serialized as decimal strings; not a payment contract."""

    model_config = ConfigDict(strict=True, extra="ignore", frozen=True)

    amount: Money = Field(ge=0, lt=Decimal("1e30"), allow_inf_nan=False)
    currency: Currency


class Availability(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore", frozen=True)

    available_quantity: int = Field(ge=0)
    status: ShortText


class VariantPricing(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore", frozen=True)

    original_price: Price | None = None
    effective_price: Price | None = None
    direct_unit_discount: Price | None = None
    sale_percentage: Money | None = None
    priced_at: ShortText | None = None


class PriceRange(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore", frozen=True)

    minimum: Price | None = None
    maximum: Price | None = None


class ProductVariant(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore", frozen=True)

    variant_id: Identifier
    sku: ShortText
    options: dict[Identifier, ShortText] = Field(default_factory=dict, max_length=10)
    price: Price
    availability: Availability | None = None
    pricing: VariantPricing | None = None
    specifications: dict[Identifier, ShortText] = Field(default_factory=dict, max_length=10)
    specifications_truncated: bool = False


class Product(BaseModel):
    """Only these bounded fields can be exposed to the model."""

    model_config = ConfigDict(strict=True, extra="ignore", frozen=True)

    product_id: Identifier
    name: ShortText
    category: Identifier | None = None
    category_name: ShortText | None = None
    brand_id: Identifier | None = None
    brand_name: ShortText | None = None
    price: Price | None = None
    representative_variant_id: Identifier | None = None
    availability: Availability | None = None
    pricing: VariantPricing | None = None
    price_range: PriceRange | None = None
    average_rating: Money | None = None
    review_count: int | None = None
    units_sold: int | None = None
    primary_image_url: ImageURL | None = None
    images: list[ImageURL] = Field(default_factory=list, max_length=5)
    images_truncated: bool = False
    specifications: dict[Identifier, ShortText] = Field(default_factory=dict, max_length=10)
    specifications_truncated: bool = False
    variants: list[ProductVariant] = Field(default_factory=list, max_length=5)
    variants_truncated: bool = False


class ProductSearchData(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    products: list[Product] = Field(max_length=5)
    truncated: bool = False


class ProductDetailsData(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    product: Product


class CategoryListData(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    categories: list[CategoryItem] = Field(max_length=50)
    truncated: bool = False


class ProductReviewsData(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    product_id: Identifier
    review_count: int = Field(ge=0)
    average_rating: Money | None = None
    rating_distribution: dict[str, int] = Field(default_factory=dict)
    sampled_review_count: int = Field(default=0, ge=0)
    verified_purchase_count: int = Field(default=0, ge=0)
    positive_sample_count: int = Field(default=0, ge=0)
    critical_sample_count: int = Field(default=0, ge=0)
    reviews: list[ProductReviewItem] = Field(default_factory=list, max_length=5)
    reviews_truncated: bool = False


class VoucherCandidate(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    code: ShortText
    wallet_entitlement_id: int | None = Field(default=None, gt=0)
    discount_type: Literal["FIXED", "PERCENTAGE"]
    discount_value: Money = Field(gt=0, le=Decimal("1e15"), allow_inf_nan=False)
    min_order_vnd: Money = Field(default=Decimal(0), ge=0, le=Decimal("1e15"), allow_inf_nan=False)
    max_discount_vnd: Money | None = Field(
        default=None, gt=0, le=Decimal("1e15"), allow_inf_nan=False
    )
    active: bool = True
    expired: bool = False


class FindBestVoucherArgs(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    cart_subtotal_vnd: Money = Field(ge=0, le=Decimal("1e15"), allow_inf_nan=False)
    vouchers: list[VoucherCandidate] | None = Field(default=None, max_length=20)


class VoucherEvaluationItem(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore", frozen=True)

    code: ShortText
    wallet_entitlement_id: int | None = None
    eligible: bool
    discount_vnd: Money = Field(ge=0, allow_inf_nan=False)
    reason: ShortText | None = None


class VoucherUpgradeHint(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore", frozen=True)

    code: ShortText
    wallet_entitlement_id: int | None = None
    min_order_vnd: Money = Field(ge=0, allow_inf_nan=False)
    missing_amount_vnd: Money = Field(gt=0, allow_inf_nan=False)
    potential_discount_vnd: Money = Field(gt=0, allow_inf_nan=False)
    extra_savings_vnd: Money = Field(gt=0, allow_inf_nan=False)


class BestVoucherData(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    best_code: ShortText | None = None
    best_wallet_entitlement_id: int | None = None
    max_discount_vnd: Money = Field(default=Decimal(0), ge=0, allow_inf_nan=False)
    evaluations: list[VoucherEvaluationItem] = Field(default_factory=list, max_length=20)
    next_tier_vouchers: list[VoucherUpgradeHint] = Field(default_factory=list, max_length=2)


class VoucherPricePreviewTarget(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    product_id: Identifier
    product_name: ShortText | None = None
    unit_price_vnd: Money = Field(ge=0, le=Decimal("1e15"), allow_inf_nan=False)
    quantity: int = Field(default=1, ge=1, le=999)


class PreviewPricesWithVouchersArgs(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    items: list[VoucherPricePreviewTarget] = Field(min_length=1, max_length=5)
    budget_vnd: Money | None = Field(default=None, ge=0, le=Decimal("1e15"), allow_inf_nan=False)
    vouchers: list[VoucherCandidate] | None = Field(default=None, max_length=20)


class ProductVoucherPriceItem(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore", frozen=True)

    product_id: Identifier
    product_name: ShortText | None = None
    quantity: int = Field(ge=1, le=999)
    subtotal_vnd: Money = Field(ge=0, allow_inf_nan=False)
    best_voucher_code: ShortText | None = None
    best_wallet_entitlement_id: int | None = None
    discount_vnd: Money = Field(ge=0, allow_inf_nan=False)
    final_price_vnd: Money = Field(ge=0, allow_inf_nan=False)
    within_budget: bool | None = None


class VoucherPricePreviewData(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    budget_vnd: Money | None = None
    available_voucher_count: int = Field(default=0, ge=0)
    items: list[ProductVoucherPriceItem] = Field(default_factory=list, max_length=5)


class GetMyCartArgs(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    include_best_voucher: bool = True


class CartItemSnapshot(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore", frozen=True)

    cart_item_id: int = Field(ge=1)
    product_id: Identifier
    variant_id: Identifier
    product_name: ShortText
    sku: ShortText | None = None
    options: dict[Identifier, ShortText] = Field(default_factory=dict, max_length=5)
    quantity: int = Field(ge=1, le=999)
    selected: bool = True
    purchasable: bool = True
    unit_price_vnd: Money | None = Field(default=None, ge=0, allow_inf_nan=False)
    subtotal_vnd: Money | None = Field(default=None, ge=0, allow_inf_nan=False)
    available_quantity: int | None = Field(default=None, ge=0)
    low_stock: bool = False
    availability_status: ShortText | None = None
    availability_reason: ShortText | None = None


class CartSnapshotData(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    items: list[CartItemSnapshot] = Field(default_factory=list, max_length=10)
    items_truncated: bool = False
    total_item_count: int = Field(default=0, ge=0)
    selected_item_count: int = Field(default=0, ge=0)
    selected_total_quantity: int = Field(default=0, ge=0)
    selected_subtotal_vnd: Money = Field(default=Decimal(0), ge=0, allow_inf_nan=False)
    applied_voucher_code: ShortText | None = None
    applied_wallet_entitlement_id: int | None = None
    voucher_discount_vnd: Money = Field(default=Decimal(0), ge=0, allow_inf_nan=False)
    final_total_vnd: Money = Field(default=Decimal(0), ge=0, allow_inf_nan=False)
    voucher_cleared_reason: ShortText | None = None
    recommended_voucher_code: ShortText | None = None
    recommended_wallet_entitlement_id: int | None = None
    recommended_discount_vnd: Money = Field(default=Decimal(0), ge=0, allow_inf_nan=False)
    estimated_total_after_best_voucher_vnd: Money = Field(
        default=Decimal(0), ge=0, allow_inf_nan=False
    )
    next_tier_vouchers: list[VoucherUpgradeHint] = Field(default_factory=list, max_length=2)
    cart_warnings: list[ShortText] = Field(default_factory=list, max_length=6)
    # "selected" = recommendation priced on the checked lines; "purchasable_items" = nothing is
    # checked, so it is priced on every in-stock line (what an order from this cart would hold).
    voucher_basis: Literal["selected", "purchasable_items"] = "selected"
    purchasable_subtotal_vnd: Money = Field(default=Decimal(0), ge=0, allow_inf_nan=False)


type OrderStatus = Literal["PENDING", "CONFIRMED", "SHIPPING", "COMPLETED", "CANCELLED", "FAILED"]


class GetMyOrdersArgs(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    status: OrderStatus | None = None
    limit: int = Field(default=5, ge=1, le=5)


class OrderItemPreviewSnapshot(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore", frozen=True)

    product_name: ShortText
    sku: ShortText | None = None
    quantity: int = Field(ge=1, le=9999)


class OrderSummarySnapshot(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore", frozen=True)

    order_id: int = Field(ge=1)
    order_number: ShortText
    placed_at: ShortText | None = None
    status: ShortText
    payable_total_vnd: Money = Field(ge=0, allow_inf_nan=False)
    voucher_discount_vnd: Money = Field(default=Decimal(0), ge=0, allow_inf_nan=False)
    voucher_code: ShortText | None = None
    item_count: int = Field(default=0, ge=0)
    item_preview: list[OrderItemPreviewSnapshot] = Field(default_factory=list, max_length=3)
    remaining_item_count: int = Field(default=0, ge=0)


class OrderListData(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    status_filter: ShortText | None = None
    orders: list[OrderSummarySnapshot] = Field(default_factory=list, max_length=5)
    total_orders: int = Field(default=0, ge=0)
    truncated: bool = False


class ProposeAddToCartArgs(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    product_variant_id: Identifier
    quantity: int = Field(ge=1, le=999)
    product_name: ShortText


class ProposeApplyVoucherArgs(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    code: ShortText | None = None
    wallet_entitlement_id: int | None = Field(default=None, gt=0)
    estimated_discount_vnd: Money = Field(
        default=Decimal(0), ge=0, le=Decimal("1e15"), allow_inf_nan=False
    )

    @model_validator(mode="after")
    def require_exactly_one_target(self) -> ProposeApplyVoucherArgs:
        if (self.code is None) == (self.wallet_entitlement_id is None):
            raise ValueError("Specify exactly one of code or wallet_entitlement_id")
        return self


class PlaceOrderItem(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    product_variant_id: Identifier
    quantity: int = Field(ge=1, le=999)
    product_name: ShortText
    # Optional: cart lines are always re-priced from the Backend cart, which is authoritative.
    unit_price_vnd: Money | None = Field(
        default=None, ge=0, le=Decimal("1e15"), allow_inf_nan=False
    )


class NewShippingAddress(BaseModel):
    """A delivery address the customer typed in chat; created only after they confirm.

    Name and phone are optional here so an incomplete address reaches the tool, which then asks
    the customer for what is missing instead of failing with invalid arguments.
    """

    model_config = ConfigDict(strict=True, extra="forbid")

    recipient_name: (
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
        | None
    ) = None
    recipient_phone: (
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=20)] | None
    ) = None
    address_text: Annotated[
        str,
        StringConstraints(
            strip_whitespace=True, min_length=3, max_length=500, pattern=r"^[^\x00-\x1f\x7f]+$"
        ),
    ]


type CheckoutChoice = Literal["address", "payment_method", "points", "voucher"]


class ProposePlaceOrderArgs(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    # Empty items = order whatever is currently selected in the cart.
    items: list[PlaceOrderItem] = Field(default_factory=list, max_length=10)
    # Order every in-stock line of the Backend cart (ids and prices are read server-side).
    cart_in_stock_items: bool = False
    # Never defaulted: the customer must pick a saved address or give a new one.
    address_id: int | None = Field(default=None, gt=0)
    new_address: NewShippingAddress | None = None
    payment_method_code: Literal["COD", "VNPAY"] | None = None
    payment_method_id: int | None = Field(default=None, gt=0)
    # None = the customer has not said yet; 0 = they chose not to use points.
    points_to_use: int | None = Field(default=None, ge=0, le=10**12)
    voucher_code: ShortText | None = None
    wallet_entitlement_id: int | None = Field(default=None, gt=0)
    use_best_voucher: bool = False
    # The customer explicitly declined a voucher.
    skip_voucher: bool = False
    note: ShortText | None = None
    estimated_total_vnd: Money | None = Field(
        default=None, ge=0, le=Decimal("1e15"), allow_inf_nan=False
    )
    # Only honoured for COD, with items, when the customer's own message asked to order right away.
    place_immediately: bool = False


class GetCheckoutOptionsArgs(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class CheckoutAddress(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    id: int = Field(gt=0)
    label: ShortText
    is_default: bool = False


class CheckoutPaymentMethod(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    id: int = Field(gt=0)
    code: ShortText
    name: ShortText


class CheckoutOptionsData(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    addresses: list[CheckoutAddress] = Field(default_factory=list, max_length=5)
    addresses_truncated: bool = False
    payment_methods: list[CheckoutPaymentMethod] = Field(default_factory=list, max_length=5)
    points_balance_vnd: int | None = Field(default=None, ge=0)
    shipping_fee_vnd: int | None = Field(default=None, ge=0)
    # Checkout details the customer still has to give before an order can be proposed.
    missing_choices: list[CheckoutChoice] = Field(default_factory=list, max_length=4)
    best_voucher_code: ShortText | None = None
    best_voucher_discount_vnd: Money | None = Field(default=None, ge=0, allow_inf_nan=False)
    instruction: str | None = Field(default=None, max_length=900)


class PendingActionData(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    action_type: Literal["ADD_TO_CART", "APPLY_VOUCHER", "PLACE_ORDER"]
    requires_confirmation: Literal[True] = True
    summary: ShortText
    payload: dict[str, Any]


class ProposeExpressCheckoutArgs(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    product_variant_id: Identifier
    quantity: int = Field(default=1, ge=1, le=999)
    product_name: ShortText
    unit_price_vnd: Money = Field(ge=0, le=Decimal("1e15"), allow_inf_nan=False)
    voucher_code: ShortText | None = None
    wallet_entitlement_id: int | None = Field(default=None, gt=0)
    address_id: int | None = Field(default=None, gt=0)
    payment_method_id: int | None = Field(default=None, gt=0)
    note: ShortText | None = None


class ExpressCheckoutProposalData(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    subtotal_vnd: Money = Field(ge=0, allow_inf_nan=False)
    best_voucher_code: ShortText | None = None
    best_wallet_entitlement_id: int | None = None
    discount_vnd: Money = Field(default=Decimal(0), ge=0, allow_inf_nan=False)
    estimated_total_vnd: Money = Field(ge=0, allow_inf_nan=False)
    actions: list[PendingActionData] = Field(min_length=2, max_length=3)


class BundleSlotRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    slot_name: ShortText
    query: ShortText
    category: Identifier | None = None
    max_price_vnd: Money | None = Field(default=None, gt=0, le=Decimal("1e15"), allow_inf_nan=False)


class PlanSetupBundleArgs(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    slots: list[BundleSlotRequest] = Field(min_length=2, max_length=5)
    total_budget_vnd: Money = Field(gt=0, le=Decimal("1e15"), allow_inf_nan=False)
    use_case: ShortText | None = None


class BundleItemPick(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    slot_name: ShortText
    product_id: Identifier
    variant_id: Identifier | None = None
    name: ShortText
    price_vnd: Money = Field(ge=0, allow_inf_nan=False)
    currency: Currency = "VND"
    in_stock: bool = True
    stock_quantity: int | None = Field(default=None, ge=0)


class SetupBundleData(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    use_case: ShortText | None = None
    total_budget_vnd: Money = Field(gt=0, allow_inf_nan=False)
    items: list[BundleItemPick] = Field(default_factory=list, max_length=5)
    missing_slots: list[ShortText] = Field(default_factory=list, max_length=5)
    total_price_vnd: Money = Field(ge=0, allow_inf_nan=False)
    remaining_budget_vnd: Money = Field(allow_inf_nan=False)
    within_budget: bool
    all_in_stock: bool


type ToolData = (
    ProductSearchData
    | ProductDetailsData
    | CategoryListData
    | ProductReviewsData
    | BestVoucherData
    | VoucherPricePreviewData
    | CartSnapshotData
    | OrderListData
    | PendingActionData
    | ExpressCheckoutProposalData
    | CheckoutOptionsData
    | SetupBundleData
)


class ToolResult(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    tool_call_id: str = Field(min_length=1, max_length=128)
    name: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")
    status: Literal["ok", "not_found", "not_available", "error"]
    source: ToolSource
    data: ToolData | None = None
    error_code: (
        Literal[
            "unknown_tool",
            "invalid_arguments",
            "timeout",
            "tool_error",
            "invalid_result",
            "result_too_large",
            "unsupported_filter",
            "backend_unavailable",
        ]
        | None
    ) = None
