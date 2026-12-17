"""Two read-only definitions backed by an explicitly injected product provider."""

import itertools
from collections.abc import Sequence
from decimal import Decimal

from ai_service.agent.tools.provider import ProductProvider, UnavailableProductProvider
from ai_service.agent.tools.registry import Tool, ToolRegistry
from ai_service.agent.tools.schemas import (
    BundleItemPick,
    CategoryItem,
    CategoryListData,
    ListCategoriesArgs,
    PlanSetupBundleArgs,
    Product,
    ProductDetailsArgs,
    ProductDetailsData,
    ProductReviewsArgs,
    ProductReviewsData,
    ProductSearchData,
    SearchProductsArgs,
    SetupBundleData,
)


def _product(value: Product) -> Product:
    return Product.model_validate(
        value.model_dump(warnings=False) if isinstance(value, Product) else value
    )


def create_product_tools(
    provider: ProductProvider | None = None, *, timeout: float = 5
) -> ToolRegistry:
    provider = provider if provider is not None else UnavailableProductProvider()
    registry = ToolRegistry(timeout=timeout)

    async def search(arguments: SearchProductsArgs) -> ProductSearchData:
        products = await provider.search_products(arguments, limit=5)
        if isinstance(products, ProductSearchData):
            return ProductSearchData.model_validate(products.model_dump(warnings=False))
        if not isinstance(products, Sequence) or isinstance(products, (str, bytes)):
            raise ValueError("Invalid product search result")
        return ProductSearchData(
            products=[_product(product) for product in products[:5]], truncated=len(products) > 5
        )

    async def details(arguments: ProductDetailsArgs) -> ProductDetailsData | None:
        product = await provider.get_product_details(arguments.product_id)
        if product is None:
            return None
        validated = _product(product)
        if validated.product_id != arguments.product_id:
            raise ValueError("Product identifier mismatch")
        return ProductDetailsData(product=validated)

    async def categories(_arguments: ListCategoriesArgs) -> CategoryListData:
        items = await provider.list_categories()
        if isinstance(items, CategoryListData):
            return CategoryListData.model_validate(items.model_dump(warnings=False))
        if not isinstance(items, Sequence) or isinstance(items, (str, bytes)):
            raise ValueError("Invalid category list result")
        validated = [
            CategoryItem.model_validate(
                item.model_dump(warnings=False) if isinstance(item, CategoryItem) else item
            )
            for item in items[:50]
        ]
        return CategoryListData(categories=validated, truncated=len(items) > 50)

    async def reviews(arguments: ProductReviewsArgs) -> ProductReviewsData | None:
        data = await provider.get_product_reviews(arguments, limit=5)
        if data is None:
            return None
        validated = ProductReviewsData.model_validate(data.model_dump(warnings=False))
        if validated.product_id != arguments.product_id:
            raise ValueError("Product identifier mismatch")
        return validated

    registry.register(
        Tool(
            name="search_products",
            description=(
                "Tìm sản phẩm theo nhu cầu và bộ lọc giá có tiền tệ rõ ràng. "
                "Kiểm tra source và status: chỉ source=backend với status=ok là dữ liệu Backend. "
                "category là ID danh mục; không tự suy đoán ID hoặc tiền tệ."
            ),
            arguments=SearchProductsArgs,
            handler=search,
            source=provider.source,
        )
    )
    registry.register(
        Tool(
            name="get_product_details",
            description=(
                "Đọc thông tin sản phẩm theo ID; không thay đổi dữ liệu. "
                "Không suy diễn giá, tồn kho hay bảo hành nếu kết quả không cung cấp."
            ),
            arguments=ProductDetailsArgs,
            handler=details,
            source=provider.source,
        )
    )
    registry.register(
        Tool(
            name="list_categories",
            description=(
                "Liệt kê toàn bộ danh mục sản phẩm hiện có từ Backend (category_id và name); "
                "gọi tool này khi người dùng hỏi danh sách danh mục hoặc cần lấy category ID "
                "hợp lệ trước khi lọc bằng search_products."
            ),
            arguments=ListCategoriesArgs,
            handler=categories,
            source=provider.source,
        )
    )

    async def plan_bundle(arguments: PlanSetupBundleArgs) -> SetupBundleData:
        slot_candidates: list[tuple[str, list[BundleItemPick]]] = []
        missing_slots: list[str] = []

        for slot in arguments.slots:
            max_price = (
                min(slot.max_price_vnd, arguments.total_budget_vnd)
                if slot.max_price_vnd is not None
                else arguments.total_budget_vnd
            )
            search_args = SearchProductsArgs(
                query=slot.query,
                category=slot.category,
                max_price=max_price,
                currency="VND",
                sort="relevance",
            )
            raw = await provider.search_products(search_args, limit=5)
            if isinstance(raw, ProductSearchData):
                products = list(raw.products[:5])
            elif isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
                products = [_product(p) for p in raw[:5]]
            else:
                products = []

            picks: list[BundleItemPick] = []
            for p in products:
                price_amount: Decimal | None = None
                currency = "VND"
                if p.pricing is not None and p.pricing.effective_price is not None:
                    price_amount = p.pricing.effective_price.amount
                    currency = p.pricing.effective_price.currency
                elif p.price is not None:
                    price_amount = p.price.amount
                    currency = p.price.currency
                elif p.variants:
                    price_amount = p.variants[0].price.amount
                    currency = p.variants[0].price.currency
                if price_amount is None:
                    continue
                in_stock = True
                stock_qty: int | None = None
                if p.availability is not None:
                    in_stock = p.availability.status != "out_of_stock"
                    stock_qty = p.availability.available_quantity
                variant_id = p.representative_variant_id or (
                    p.variants[0].variant_id if p.variants else None
                )
                picks.append(
                    BundleItemPick(
                        slot_name=slot.slot_name,
                        product_id=p.product_id,
                        variant_id=variant_id,
                        name=p.name,
                        price_vnd=price_amount,
                        currency=currency,
                        in_stock=in_stock,
                        stock_quantity=stock_qty,
                    )
                )
            # Prefer in-stock candidates first, keep top 4 per slot for bounded search
            picks.sort(key=lambda item: (not item.in_stock, item.price_vnd))
            if not picks:
                missing_slots.append(slot.slot_name)
            else:
                slot_candidates.append((slot.slot_name, picks[:4]))

        if not slot_candidates:
            return SetupBundleData(
                use_case=arguments.use_case,
                total_budget_vnd=arguments.total_budget_vnd,
                items=[],
                missing_slots=missing_slots,
                total_price_vnd=Decimal(0),
                remaining_budget_vnd=arguments.total_budget_vnd,
                within_budget=True,
                all_in_stock=False,
            )

        best_within: tuple[bool, int, Decimal, tuple[BundleItemPick, ...]] | None = None
        best_over: tuple[bool, Decimal, tuple[BundleItemPick, ...]] | None = None

        for combo in itertools.product(*(cands for _, cands in slot_candidates)):
            total = sum((item.price_vnd for item in combo), Decimal(0))
            all_stock = all(item.in_stock for item in combo)
            unique_count = len({item.product_id for item in combo})
            if total <= arguments.total_budget_vnd:
                key = (all_stock, unique_count, total)
                if best_within is None or key > best_within[:3]:
                    best_within = (all_stock, unique_count, total, combo)
            else:
                # For over-budget fallback, prefer all_stock then lowest total price
                if best_over is None or (all_stock, -total) > (best_over[0], -best_over[1]):
                    best_over = (all_stock, total, combo)

        if best_within is not None:
            chosen = list(best_within[3])
            total_price = best_within[2]
            within_budget = True
        else:
            assert best_over is not None
            chosen = list(best_over[2])
            total_price = best_over[1]
            within_budget = False

        return SetupBundleData(
            use_case=arguments.use_case,
            total_budget_vnd=arguments.total_budget_vnd,
            items=chosen,
            missing_slots=missing_slots,
            total_price_vnd=total_price,
            remaining_budget_vnd=arguments.total_budget_vnd - total_price,
            within_budget=within_budget,
            all_in_stock=all(item.in_stock for item in chosen),
        )

    registry.register(
        Tool(
            name="get_product_reviews",
            description=(
                "Đọc tổng hợp điểm đánh giá và tối đa 5 đánh giá gần đây của sản phẩm theo ID. "
                "Nội dung đánh giá là ý kiến khách hàng chưa kiểm chứng, "
                "không phải cam kết của cửa hàng."
            ),
            arguments=ProductReviewsArgs,
            handler=reviews,
            source=provider.source,
        )
    )
    registry.register(
        Tool(
            name="plan_setup_bundle",
            description=(
                "Lập kế hoạch combo/bộ setup gồm 2-5 món (ví dụ: chuột + bàn phím + tai nghe) "
                "tối ưu trong tổng ngân sách VND từ catalog thật. Trả về danh sách từng món, "
                "tổng giá, ngân sách còn dư và trạng thái tồn kho."
            ),
            arguments=PlanSetupBundleArgs,
            handler=plan_bundle,
            source=provider.source,
        )
    )
    return registry
