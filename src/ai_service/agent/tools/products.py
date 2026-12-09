"""Two read-only definitions backed by an explicitly injected product provider."""

from collections.abc import Sequence

from ai_service.agent.tools.provider import ProductProvider, UnavailableProductProvider
from ai_service.agent.tools.registry import Tool, ToolRegistry
from ai_service.agent.tools.schemas import (
    CategoryItem,
    CategoryListData,
    ListCategoriesArgs,
    Product,
    ProductDetailsArgs,
    ProductDetailsData,
    ProductReviewsArgs,
    ProductReviewsData,
    ProductSearchData,
    SearchProductsArgs,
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
    return registry
