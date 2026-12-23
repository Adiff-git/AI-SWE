"""Adapter for Backend-SWE's public, published-product catalog (SWE-165).

Wire DTOs intentionally differ from the unapproved SWE-69 internal-API proposal.
Only fixed GET paths use the injected, application-owned HTTPX pool.
"""

import json
import re
from decimal import Decimal
from typing import Annotated, Any, Literal, Self

import httpx
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter, model_validator

from ai_service.agent.tools.provider import (
    BackendProductUnavailable,
    InvalidProductPayload,
    UnsupportedProductFilter,
)
from ai_service.agent.tools.schemas import (
    Availability,
    CategoryItem,
    CategoryListData,
    ImageURL,
    Price,
    PriceRange,
    Product,
    ProductReviewItem,
    ProductReviewsArgs,
    ProductReviewsData,
    ProductSearchData,
    ProductVariant,
    SearchProductsArgs,
    ShortText,
    SpecFilterGroup,
    VariantPricing,
)
from ai_service.integrations.backend_client import (
    BackendResponseTooLarge,
    read_backend_response,
)

type CatalogID = Annotated[
    str,
    StringConstraints(pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"),
]
_CATALOG_ID = TypeAdapter(CatalogID)
_SHORT_TEXT = TypeAdapter(ShortText)
type SpecificationKey = Annotated[
    str, StringConstraints(max_length=128, pattern=r"^[a-z][a-z0-9_]*$")
]


class _WireDTO(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")


class _Category(_WireDTO):
    id: CatalogID
    name: ShortText


class _CategoryListItem(_Category):
    parentCategoryId: CatalogID | None = None

    def to_category_item(self) -> CategoryItem:
        return CategoryItem(
            category_id=self.id,
            name=self.name,
            parent_category_id=self.parentCategoryId,
        )


class _Brand(_WireDTO):
    id: CatalogID
    name: ShortText


class _Availability(_WireDTO):
    availableQuantity: int = Field(ge=0)
    status: ShortText

    def to_availability(self) -> Availability:
        return Availability(available_quantity=self.availableQuantity, status=self.status)


class _Price(_WireDTO):
    amount: int = Field(ge=0, lt=10**30)
    currency: Literal["VND"]

    def product_price(self) -> Price:
        return Price(amount=Decimal(self.amount), currency=self.currency)


class _VariantPricing(_WireDTO):
    originalPrice: _Price | None = None
    effectivePrice: _Price | None = None
    directUnitDiscount: _Price | None = None
    salePercentage: Decimal | int | None = None
    pricedAt: ShortText | None = None

    def to_pricing(self) -> VariantPricing:
        return VariantPricing(
            original_price=self.originalPrice.product_price() if self.originalPrice else None,
            effective_price=self.effectivePrice.product_price() if self.effectivePrice else None,
            direct_unit_discount=(
                self.directUnitDiscount.product_price() if self.directUnitDiscount else None
            ),
            sale_percentage=(
                Decimal(self.salePercentage) if self.salePercentage is not None else None
            ),
            priced_at=self.pricedAt,
        )


class _PriceRangeEndpoint(_WireDTO):
    variantId: CatalogID
    pricing: _VariantPricing | None = None


class _PriceRange(_WireDTO):
    minimum: _PriceRangeEndpoint | None = None
    maximum: _PriceRangeEndpoint | None = None

    def to_price_range(self) -> PriceRange:
        min_price = (
            self.minimum.pricing.effectivePrice.product_price()
            if self.minimum and self.minimum.pricing and self.minimum.pricing.effectivePrice
            else None
        )
        max_price = (
            self.maximum.pricing.effectivePrice.product_price()
            if self.maximum and self.maximum.pricing and self.maximum.pricing.effectivePrice
            else None
        )
        return PriceRange(minimum=min_price, maximum=max_price)


class _Summary(_WireDTO):
    id: CatalogID
    name: ShortText
    category: _Category
    primaryImageUrl: ImageURL | None

    def product_fields(self) -> dict[str, Any]:
        return {
            "product_id": self.id,
            "name": self.name,
            "category": self.category.id,
            "category_name": self.category.name,
            "primary_image_url": self.primaryImageUrl,
        }


class _Listing(_Summary):
    displayPrice: _Price | None
    representativeVariantId: CatalogID | None
    availability: _Availability | None = None
    pricing: _VariantPricing | None = None
    priceRange: _PriceRange | None = None
    averageRating: Decimal | int | None = None
    reviewCount: int | None = Field(default=None, ge=0)
    unitsSold: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def paired_price(self) -> Self:
        if (self.displayPrice is None) != (self.representativeVariantId is None):
            raise ValueError("Unpaired listing price")
        return self


class _Page(_WireDTO):
    items: list[_Listing]
    page: int = Field(ge=0, le=2**31 - 1)
    size: int = Field(ge=1, le=100)
    totalItems: int = Field(ge=0, le=2**63 - 1)
    totalPages: int = Field(ge=0, le=2**31 - 1)


class _Specifications(_WireDTO):
    schema_version: int = Field(ge=1, le=1)
    values: dict[SpecificationKey, Any]

    def texts(self) -> tuple[dict[str, str], bool]:
        # Validate every value, even those outside the bounded model projection.
        values = {
            key: _SHORT_TEXT.validate_python(_specification_text(value))
            for key, value in self.values.items()
        }
        return dict(list(values.items())[:10]), len(values) > 10


def _specification_text(value: object) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, Decimal) and value.is_finite():
        # A short JSON exponent can otherwise expand into gigabytes before the
        # bounded text schema gets a chance to reject it.
        if value.adjusted() > 199 or value.as_tuple().exponent < -199:
            raise InvalidProductPayload
        return format(value, "f")
    if (
        isinstance(value, dict)
        and set(value) == {"value", "unit"}
        and type(value["value"]) in (int, Decimal)
        and isinstance(value["unit"], str)
        and value["unit"].strip()
    ):
        return f"{_specification_text(value['value'])} {value['unit']}"
    raise InvalidProductPayload


class _Variant(_WireDTO):
    id: CatalogID
    sku: ShortText
    options: dict[str, str]
    sellingPrice: _Price
    technicalSpecifications: _Specifications
    availability: _Availability | None = None
    pricing: _VariantPricing | None = None

    def product_variant(self) -> ProductVariant:
        specifications, truncated = self.technicalSpecifications.texts()
        return ProductVariant(
            variant_id=self.id,
            sku=self.sku,
            options=self.options,
            price=self.sellingPrice.product_price(),
            availability=self.availability.to_availability() if self.availability else None,
            pricing=self.pricing.to_pricing() if self.pricing else None,
            specifications=specifications,
            specifications_truncated=truncated,
        )


class _Image(_WireDTO):
    id: CatalogID
    url: ImageURL


class _Detail(_Summary):
    brand: _Brand | None = None
    priceRange: _PriceRange | None = None
    variants: list[_Variant] = Field(min_length=1)
    images: list[_Image]


class _RatingSummary(_WireDTO):
    reviewCount: int = Field(ge=0)
    averageRating: Decimal | int | None = None
    ratingDistribution: dict[str, int] = Field(default_factory=dict)


class _ReviewItem(_WireDTO):
    rating: int = Field(ge=1, le=5)
    comment: str | None = None
    verifiedPurchase: bool = False
    purchasedOptions: dict[str, str] | None = None


class _ReviewPage(_WireDTO):
    items: list[_ReviewItem]
    page: int = Field(ge=0, le=2**31 - 1)
    size: int = Field(ge=1, le=100)
    totalElements: int = Field(ge=0, le=2**63 - 1)
    totalPages: int = Field(ge=0, le=2**31 - 1)


_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")


def _sanitize_review_comment(raw: str | None) -> tuple[str | None, bool]:
    if raw is None:
        return None, False
    cleaned = " ".join(_CONTROL_CHARS_RE.sub(" ", raw).split())
    if not cleaned:
        return None, False
    if len(cleaned) > 300:
        return cleaned[:300].rstrip() or None, True
    return cleaned, False


def _reject_constant(value: str) -> None:
    raise InvalidProductPayload


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise InvalidProductPayload
        result[key] = value
    return result


def _json(body: bytes) -> Any:
    try:
        return json.loads(
            body,
            parse_float=Decimal,
            parse_constant=_reject_constant,
            object_pairs_hook=_unique_object,
        )
    except (ValueError, RecursionError):
        raise InvalidProductPayload from None


def _catalog_id(value: str) -> str:
    # No normalization: Backend requires canonical lowercase UUIDs. Validate
    # before building a path, preventing traversal, query or host selection.
    try:
        return _CATALOG_ID.validate_python(value)
    except ValueError:
        raise UnsupportedProductFilter from None


_REQUIRED_SPEC_UNITS: dict[str, str] = {
    "physical_ram": "GB",
    "installed_storage_gb": "GB",
    "internal_storage": "GB",
    "display_diagonal": "inch",
    "battery_capacity_mah": "mAh",
}


def _encode_spec_filters(groups: list[SpecFilterGroup]) -> str:
    payload: list[dict[str, Any]] = []
    for group in groups:
        alts: list[dict[str, Any]] = []
        for alt in group.alternatives:
            item: dict[str, Any] = {"op": alt.op}
            if alt.op == "between":
                item["min"] = int(alt.min) if isinstance(alt.min, int) else float(alt.min)
                item["max"] = int(alt.max) if isinstance(alt.max, int) else float(alt.max)
            else:
                val = alt.value
                item["value"] = float(val) if isinstance(val, Decimal) else val
            unit = alt.unit
            if unit is None and group.key in _REQUIRED_SPEC_UNITS:
                unit = _REQUIRED_SPEC_UNITS[group.key]
            if unit is not None:
                item["unit"] = unit
            alts.append(item)
        payload.append({"key": group.key, "alternatives": alts})
    encoded = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    if len(encoded) > 4096:
        raise UnsupportedProductFilter
    return encoded


class BackendProductProvider:
    source: Literal["backend"] = "backend"

    def __init__(self, client: httpx.AsyncClient) -> None:
        self._client = client

    async def _read(
        self,
        path: str,
        *,
        params: dict[str, str | int] | list[tuple[str, str | int]] | None = None,
        missing: bool = False,
    ) -> Any:
        try:
            async with self._client.stream("GET", path, params=params) as response:
                body = await read_backend_response(response)
                # Also support injected HTTPX clients without the shared status hook.
                if response.status_code == 404 and missing:
                    return self._missing(body, path)
                response.raise_for_status()
                if response.status_code != 200:
                    raise InvalidProductPayload
                payload = _json(body)
                # None is reserved for a validated missing-product 404, never
                # a successful catalog response containing JSON null.
                if payload is None:
                    raise InvalidProductPayload
                return payload
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404 and missing:
                return self._missing(exc.response.content, path)
            raise BackendProductUnavailable from None
        except httpx.TimeoutException:
            raise TimeoutError from None
        except httpx.RequestError:
            raise BackendProductUnavailable from None
        except BackendResponseTooLarge:
            raise InvalidProductPayload from None

    @staticmethod
    def _missing(body: bytes, path: str) -> None:
        payload = _json(body)
        # Actual Backend ProblemDetail, not the draft PRODUCT_NOT_FOUND envelope.
        if (
            not isinstance(payload, dict)
            or payload.get("status") != 404
            or payload.get("detail") != "Product not found"
            or payload.get("instance") != path
        ):
            raise InvalidProductPayload
        return None

    async def search_products(
        self, arguments: SearchProductsArgs, *, limit: int
    ) -> ProductSearchData:
        if not 1 <= limit <= 5:
            raise UnsupportedProductFilter
        if arguments.currency not in (None, "VND"):
            raise UnsupportedProductFilter
        params: list[tuple[str, str | int]] = [
            ("page", 0),
            ("size", limit),
        ]
        if arguments.query is not None:
            params.append(("q", arguments.query))
        if arguments.category is not None:
            params.append(("categoryId", _catalog_id(arguments.category)))
        if arguments.brand_ids is not None:
            seen_brands: set[str] = set()
            for brand_id in arguments.brand_ids:
                canonical = _catalog_id(brand_id)
                if canonical not in seen_brands:
                    seen_brands.add(canonical)
                    params.append(("brandId", canonical))
        for name, value in [("minPrice", arguments.min_price), ("maxPrice", arguments.max_price)]:
            if value is not None:
                if value != value.to_integral_value():
                    raise UnsupportedProductFilter
                params.append((name, format(value, ".0f")))
        if arguments.sort is not None:
            params.append(("sort", arguments.sort))
        if arguments.spec_filters is not None:
            if arguments.category is None:
                raise UnsupportedProductFilter
            params.append(("specFilters", _encode_spec_filters(arguments.spec_filters)))
        page = _Page.model_validate(await self._read("/api/products", params=params))
        if (
            page.page != 0
            or page.size != limit
            or len(page.items) > limit
            or len(page.items) > page.totalItems
            or page.totalPages != min(2**31 - 1, (page.totalItems + limit - 1) // limit)
            or len({item.id for item in page.items}) != len(page.items)
        ):
            raise InvalidProductPayload
        return ProductSearchData(
            products=[
                Product(
                    **item.product_fields(),
                    price=item.displayPrice.product_price() if item.displayPrice else None,
                    representative_variant_id=item.representativeVariantId,
                    availability=item.availability.to_availability() if item.availability else None,
                    pricing=item.pricing.to_pricing() if item.pricing else None,
                    price_range=item.priceRange.to_price_range() if item.priceRange else None,
                    average_rating=(
                        Decimal(item.averageRating) if item.averageRating is not None else None
                    ),
                    review_count=item.reviewCount,
                    units_sold=item.unitsSold,
                )
                for item in page.items
            ],
            # Publication rechecks can shorten a page; do not invent a sentinel
            # product or automatically traverse subsequent pages.
            truncated=page.totalItems > len(page.items),
        )

    async def get_product_details(self, product_id: str) -> Product | None:
        path = f"/api/products/{_catalog_id(product_id)}"
        payload = await self._read(path, missing=True)
        if payload is None:
            return None
        detail = _Detail.model_validate(payload)
        if detail.id != product_id or len({v.id for v in detail.variants}) != len(detail.variants):
            raise InvalidProductPayload
        variants = [variant.product_variant() for variant in detail.variants]
        single = variants[0] if len(variants) == 1 else None
        return Product(
            **detail.product_fields(),
            brand_id=detail.brand.id if detail.brand else None,
            brand_name=detail.brand.name if detail.brand else None,
            # Multiple variants have no single authoritative product price/spec.
            price=single.price if single else None,
            representative_variant_id=single.variant_id if single else None,
            availability=single.availability if single else None,
            pricing=single.pricing if single else None,
            price_range=detail.priceRange.to_price_range() if detail.priceRange else None,
            specifications=single.specifications if single else {},
            specifications_truncated=single.specifications_truncated if single else False,
            variants=variants[:5],
            variants_truncated=len(variants) > 5,
            images=[image.url for image in detail.images[:5]],
            images_truncated=len(detail.images) > 5,
        )

    async def list_categories(self) -> CategoryListData:
        payload = await self._read("/api/categories")
        if not isinstance(payload, list):
            raise InvalidProductPayload
        items = [_CategoryListItem.model_validate(entry).to_category_item() for entry in payload]
        if len({item.category_id for item in items}) != len(items):
            raise InvalidProductPayload
        return CategoryListData(categories=items[:50], truncated=len(items) > 50)

    async def get_product_reviews(
        self, arguments: ProductReviewsArgs, *, limit: int = 5
    ) -> ProductReviewsData | None:
        if not 1 <= limit <= 5:
            raise UnsupportedProductFilter
        pid = _catalog_id(arguments.product_id)
        summary_payload = await self._read(f"/api/products/{pid}/rating-summary", missing=True)
        if summary_payload is None:
            return None
        summary = _RatingSummary.model_validate(summary_payload)

        params: dict[str, str | int] = {"page": 0, "size": limit}
        if arguments.sort is not None:
            params["sort"] = arguments.sort
        if arguments.rating is not None:
            params["rating"] = arguments.rating
        reviews_payload = await self._read(
            f"/api/products/{pid}/reviews", params=params, missing=True
        )
        if reviews_payload is None:
            return None
        page = _ReviewPage.model_validate(reviews_payload)
        if page.page != 0 or page.size != limit or len(page.items) > limit:
            raise InvalidProductPayload

        reviews: list[ProductReviewItem] = []
        for entry in page.items:
            comment, truncated = _sanitize_review_comment(entry.comment)
            options = {
                str(k): _SHORT_TEXT.validate_python(" ".join(_CONTROL_CHARS_RE.sub(" ", v).split()))
                for k, v in list((entry.purchasedOptions or {}).items())[:10]
                if k.strip() and v.strip()
            }
            reviews.append(
                ProductReviewItem(
                    rating=entry.rating,
                    comment=comment,
                    comment_truncated=truncated,
                    verified_purchase=entry.verifiedPurchase,
                    purchased_options=options,
                )
            )
        return ProductReviewsData(
            product_id=pid,
            review_count=summary.reviewCount,
            average_rating=(
                Decimal(summary.averageRating) if summary.averageRating is not None else None
            ),
            rating_distribution=summary.ratingDistribution,
            sampled_review_count=len(reviews),
            verified_purchase_count=sum(1 for item in reviews if item.verified_purchase),
            positive_sample_count=sum(1 for item in reviews if item.rating >= 4),
            critical_sample_count=sum(1 for item in reviews if item.rating <= 3),
            reviews=reviews,
            reviews_truncated=page.totalElements > len(reviews),
        )
