import asyncio
import unittest

from app.ai.web_agent import NOT_FOUND_REPLY_RE, WebAgent
from app.config.settings import Settings
from tests.test_web_agent import FakeClient, make_agent, product
from tests.test_whatsapp_agent import ask, whatsapp_conversation


class StoreHostTests(unittest.TestCase):
    def make(self, storefront, custom):
        return Settings(_env_file=None, ecommerce_storefront_url=storefront, ecommerce_customization_url=custom)

    def test_customization_link_uses_the_storefront_spelling(self):
        self.assertEqual(
            self.make("https://www.maitrova.in", "https://maitrova.in/customproducts").ecommerce_customization_url,
            "https://www.maitrova.in/customproducts",
        )
        self.assertEqual(
            self.make("https://maitrova.in", "https://www.maitrova.in/customproducts?x=1").ecommerce_customization_url,
            "https://maitrova.in/customproducts?x=1",
        )

    def test_other_hosts_and_missing_values_are_left_alone(self):
        self.assertEqual(
            self.make("https://www.maitrova.in", "https://designer.example.com/c").ecommerce_customization_url,
            "https://designer.example.com/c",
        )
        self.assertIsNone(self.make("https://www.maitrova.in", None).ecommerce_customization_url)
        self.assertEqual(self.make(None, "https://maitrova.in/c").ecommerce_customization_url, "https://maitrova.in/c")


class ShownPhotoTests(unittest.TestCase):
    def run_reply(self, reply, products):
        client = FakeClient([("search_products", {"query": "jacket", "product_type": "any"})], [reply])
        agent, _, _ = make_agent(client, products)
        return asyncio.run(ask(agent, "Jacket are available?", whatsapp_conversation()))

    def test_not_available_reply_sends_no_photo(self):
        hoodie = product("Hoodie", source="customization")
        response = self.run_reply(
            "Sorry, I couldn't find any jackets right now. Would you like to see the Hoodie options?", [hoodie],
        )
        self.assertEqual(response.recommended_products, [])

    def test_single_word_names_are_not_matched_from_text(self):
        hoodie = product("Hoodie", source="customization")
        response = self.run_reply("Our hoodie is warm and soft. Want the sizes?", [hoodie])
        self.assertEqual(response.recommended_products, [])

    def test_distinctive_names_in_text_still_get_photos(self):
        tee = product("Oversized Black Tee")
        response = self.run_reply("The Oversized Black Tee is ₹799.", [tee])
        self.assertEqual([item.id for item in response.recommended_products], [tee.id])

    def test_not_found_phrases(self):
        for text in ("I couldn't find any jackets", "Jackets aren't available", "we don't sell jackets",
                     "there are no jackets in stock"):
            self.assertTrue(NOT_FOUND_REPLY_RE.search(text), text)
        self.assertFalse(NOT_FOUND_REPLY_RE.search("Here are three hoodies in stock"))


class PricingWordingTests(unittest.TestCase):
    def test_custom_prices_are_not_called_blank(self):
        summary = WebAgent.product_summary(product("Hoodie", source="customization"))
        self.assertNotIn("blank", summary["pricing_note"])
        agent, _, _ = make_agent(FakeClient([], []))
        prompt = agent._system_prompt({"business_name": "Maitrova"}, "hoodie price", "whatsapp", {})
        self.assertIn('Don\'t call it the "blank" price', prompt)
        self.assertIn("Only show products you present in this reply", prompt)


if __name__ == "__main__":
    unittest.main()
