import unittest

from app.ai.intent_parser import IntentParser
from app.repositories.ecommerce_product_repository import EcommerceProductRepository


def catalogue_product(
    name: str,
    category: str,
    price: float = 999,
    stock: int = 5,
    sizes: list[str] | None = None,
    source: str = "readymade",
    attributes: dict | None = None,
) -> dict:
    return {
        "_id": name.lower().replace(" ", "-"),
        "name": name,
        "description": name,
        "category": category,
        "price": price,
        "sale_price": None,
        "stock": stock,
        "attributes": {
            "source_type": source,
            "sizes": sizes or ["M"],
            **(attributes or {}),
        },
        "tags": [name, category],
    }


class ProductSearchFilterTests(unittest.TestCase):
    def setUp(self):
        self.repository = EcommerceProductRepository.__new__(EcommerceProductRepository)

    def test_every_supported_category_matches_only_its_category(self):
        categories = [
            ("shirt", "Men Shirts"),
            ("t-shirt", "Men T-Shirts"),
            ("hoodie", "Hoodies"),
            ("sweatshirt", "Sweatshirts"),
            ("crop top", "Crop Tops"),
            ("saree", "Sarees"),
            ("dress", "Dresses"),
            ("jeans", "Jeans"),
            ("shoe", "Shoes"),
            ("bag", "Handbags"),
            ("accessory", "Accessories"),
        ]
        products = [catalogue_product(label, stored) for label, stored in categories]
        for requested, _ in categories:
            matches = [
                item for item in products
                if self.repository._matches(item, {"category": requested, "attributes": {}})
            ]
            self.assertEqual([item["name"] for item in matches], [requested])

    def test_budget_is_a_hard_filter_using_sale_price(self):
        within = catalogue_product("Budget Hoodie", "Hoodies", price=2200)
        within["sale_price"] = 1800
        outside = catalogue_product("Premium Hoodie", "Hoodies", price=2500)
        filters = {"category": "hoodie", "max_price": 2000, "attributes": {}}
        self.assertTrue(self.repository._matches(within, filters))
        self.assertFalse(self.repository._matches(outside, filters))

    def test_minimum_and_maximum_budget_are_both_enforced(self):
        filters = {"category": "hoodie", "min_price": 1500, "max_price": 2500, "attributes": {}}
        self.assertFalse(self.repository._matches(catalogue_product("Low", "Hoodies", 1499), filters))
        self.assertTrue(self.repository._matches(catalogue_product("Middle", "Hoodies", 2000), filters))
        self.assertFalse(self.repository._matches(catalogue_product("High", "Hoodies", 2501), filters))

    def test_size_is_a_hard_variant_filter(self):
        filters = {"category": "t-shirt", "size": "XL", "attributes": {}}
        self.assertTrue(self.repository._matches(
            catalogue_product("XL Tee", "T-Shirts", sizes=["M", "XL"]), filters,
        ))
        self.assertFalse(self.repository._matches(
            catalogue_product("Medium Tee", "T-Shirts", sizes=["M"]), filters,
        ))

    def test_catalog_type_is_a_hard_filter(self):
        for requested, source, accepted in [
            ("readymade", "readymade", True),
            ("drop product", "drop", True),
            ("customization", "customization", True),
        ]:
            for other_source in {"readymade", "drop", "customization"}:
                product = catalogue_product(f"{requested}-{other_source}", "Hoodies", source=other_source)
                result = self.repository._matches(
                    product,
                    {"category": "hoodie", "attributes": {"catalog_type": requested}},
                )
                self.assertEqual(result, other_source == source if accepted else False)

    def test_parser_extracts_search_constraints_deterministically(self):
        parser = IntentParser.__new__(IntentParser)
        intent = parser._parse_with_rules("navy hoodie under 2k in XL", {})
        self.assertEqual(intent.category, "hoodie")
        self.assertEqual(intent.color, "navy")
        self.assertEqual(intent.max_price, 2000)
        self.assertEqual(intent.size, "XL")

    def test_size_beside_a_garment_is_a_filter(self):
        parser = IntentParser.__new__(IntentParser)
        for message, size in [
            ("black XL t-shirt", "XL"),
            ("oversized tshirts in m", "M"),
            ("show hoodies in xxl", "XXL"),
            ("I'm looking for men's shirts", None),
            ("hoodies in small", "S"),
            ("add XL to cart", None),
        ]:
            with self.subTest(message=message):
                self.assertEqual(parser._parse_with_rules(message, {}).size, size)

    def test_categories_outside_the_builtin_list_are_kept(self):
        self.assertEqual(IntentParser._normalize_category("Phone Cases"), "phone cases")
        self.assertEqual(IntentParser._normalize_category("Oversized T-Shirts"), "oversized t-shirt")
        self.assertEqual(IntentParser._normalize_category("Men Shirts"), "shirt")
        self.assertIsNone(IntentParser._normalize_category(" "))

    def test_oversized_search_excludes_regular_tshirts(self):
        intent = IntentParser.__new__(IntentParser)._parse_with_rules("show oversized tshirts", {})
        filters = {"category": intent.category, "attributes": intent.attributes}
        self.assertTrue(self.repository._matches(catalogue_product("a", "Oversized T-Shirts"), filters))
        self.assertFalse(self.repository._matches(catalogue_product("b", "T-Shirts"), filters))


class IntentGateWordBoundaryTests(unittest.TestCase):
    def make(self, name, category, **attributes):
        from datetime import datetime, timezone
        from app.schemas.product import ProductPublic

        now = datetime.now(timezone.utc)
        return ProductPublic.model_validate({
            "_id": name, "business_id": "store", "name": name, "category": category, "price": 999,
            "stock": 5, "attributes": attributes, "created_at": now, "updated_at": now,
        })

    def test_fit_followed_by_shirt_is_not_a_t_shirt(self):
        from app.schemas.ai import IntentResult
        from app.tools.product_tools import ProductTools

        linen = self.make("Sky Blue Linen Shirt", "Shirts", fit="Relaxed Fit", product_type="Shirt")
        tee = self.make("Classic Crew Neck T-Shirt", "T-Shirts", fit="Regular Fit")
        self.assertTrue(ProductTools._matches_intent(linen, IntentResult(category="shirt")))
        self.assertFalse(ProductTools._matches_intent(tee, IntentResult(category="shirt")))
        self.assertTrue(ProductTools._matches_intent(tee, IntentResult(category="t-shirts")))
        self.assertFalse(ProductTools._matches_intent(linen, IntentResult(category="t-shirt")))


if __name__ == "__main__":
    unittest.main()
