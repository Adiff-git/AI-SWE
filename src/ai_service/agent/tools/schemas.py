"""Internal read-only DTOs, not an agreed Backend API contract."""

from __future__ import annotations

from decimal import Decimal
from typing import Annotated, Literal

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

    op: SpecOperator
    value: ShortText | int | bool | Money | None = None
    min: int | Money | None = None
    max: int | Money | None = None
    unit: ShortText | None = None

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

    key: Identifier
    alternatives: list[SpecFilterAlternative] = Field(min_length=1, max_length=4)


class SearchProductsArgs(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    query: ShortText
    category: Identifier | None = None
    brand_ids: list[Identifier] | None = Field(default=None, min_length=1, max_length=20)
    min_price: Money | None = Field(default=None, ge=0, le=Decimal("1e15"), allow_inf_nan=False)
    max_price: Money | None = Field(default=None, ge=0, le=Decimal("1e15"), allow_inf_nan=False)
    currency: Currency | None = None
    sort: SortOption | None = None
    spec_filters: list[SpecFilterGroup] | None = Field(default=None, min_length=1, max_length=8)

    @model_validator(mode="after")
    def validate_prices(self) -> SearchProductsArgs:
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
    reviews: list[ProductReviewItem] = Field(default_factory=list, max_length=5)
    reviews_truncated: bool = False


type ToolData = ProductSearchData | ProductDetailsData | CategoryListData | ProductReviewsData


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
