import asyncio
import unittest
from unittest.mock import AsyncMock

from bson import ObjectId

from app.ai.web_agent import WebAgent
from app.schemas.ai import AiChatRequest
from app.services.whatsapp_referral import ad_referral, store_product_ref
from tests.test_web_agent import BUSINESS, FakeClient, make_agent, product
from tests.test_whatsapp_agent import PHONE, whatsapp_conversation

STORE = "https://www.maitrova.in"
AD_MESSAGE = "Hello! Can I get more info on this?"


class AdReferralParsingTests(unittest.TestCase):
    def test_reads_the_ad_fields_and_ignores_the_rest(self):
        message = {"type": "text", "text": {"body": AD_MESSAGE}, "referral": {
            "source_url": "https://fb.me/abc", "source_type": "ad", "source_id": "123",
            "headline": "Custom University Hoodies", "body": "Print your logo", "media_type": "image",
            "image_url": "https://scontent.example/x.jpg", "ctwa_clid": "secret-click-id",
        }}
        self.assertEqual(ad_referral(message), {
            "source_url": "https://fb.me/abc", "source_type": "ad", "source_id": "123",
            "headline": "Custom University Hoodies", "body": "Print your logo",
        })

    def test_no_referral_or_empty_referral_is_none(self):
        self.assertIsNone(ad_referral({"type": "text"}))
        self.assertIsNone(ad_referral({"referral": {"headline": "  "}}))
        self.assertIsNone(ad_referral({"referral": "not-a-dict"}))

    def test_store_links_become_product_references(self):
        cases = {
            "https://maitrova.in/products/men/hoodies/dark-green-hoodie": {"ref": "dark-green-hoodie", "category": "men", "subcategory": "hoodies"},
            "https://www.maitrova.in/products/hoodie/customize": {"ref": "hoodie", "category": "", "subcategory": ""},
            "https://maitrova.in/readymade/64b000000000000000000001": {"ref": "64b000000000000000000001", "category": "", "subcategory": ""},
            "https://maitrova.in/dropproducts/64b000000000000000000002.": {"ref": "64b000000000000000000002", "category": "", "subcategory": ""},
        }
        for url, expected in cases.items():
            self.assertEqual(store_product_ref({"source_url": url}, STORE), expected, url)

    def test_finds_a_store_link_in_the_ad_text(self):
        referral = {"source_url": "https://fb.me/abc", "body": "Shop now: https://maitrova.in/products/hoodie/customize!"}
        self.assertEqual(store_product_ref(referral, STORE)["ref"], "hoodie")

    def test_other_sites_and_non_product_pages_are_ignored(self):
        for url in ("https://fb.me/abc", "https://evil.example/products/a/b/c", "https://maitrova.in/customproducts",
                    "https://maitrova.in/products/men"):
            self.assertIsNone(store_product_ref({"source_url": url}, STORE), url)
        self.assertIsNone(store_product_ref({"source_url": "https://maitrova.in/products/hoodie/customize"}, None))


class AdContextTests(unittest.TestCase):
    def test_ad_product_is_in_context_and_stays_selected(self):
        hoodie = product("Dark Green Hoodie", 999.0, 749.0)
        client = FakeClient([], [f"The Dark Green Hoodie is ₹749 (was ₹999), sizes M and L.\n[[show: {hoodie.id}]]"])
        agent, sales_agent, _ = make_agent(client, [hoodie])
        conversation = whatsapp_conversation()
        ad = {"source_type": "ad", "headline": "Winter hoodies", "product_id": hoodie.id, "product_name": hoodie.name}
        request = AiChatRequest(message=AD_MESSAGE, conversation_id=str(conversation["_id"]),
                                page_context={"whatsapp_ad": ad, "product_id": hoodie.id})
        response = asyncio.run(agent.handle_chat(request, None, {**BUSINESS, "owner_id": ObjectId()},
                                                 web_session_id="wa-" + PHONE, conversation=conversation, channel="whatsapp"))
        prompt = client.prompts[0]
        self.assertIn("tapping one of our ads", prompt)
        self.assertIn('Ad headline (written by the store): "Winter hoodies"', prompt)
        self.assertIn(f"Product in the ad: Dark Green Hoodie (id {hoodie.id})", prompt)
        self.assertIn("Don't ask which product they mean", prompt)
        self.assertEqual([item.id for item in response.recommended_products], [hoodie.id])
        saved_state = sales_agent.conversation_repository.collection.update_one.await_args_list[-1].args[1]["$set"]["conversation_state"]
        self.assertEqual(saved_state["selected_product_id"], hoodie.id)
        self.assertNotIn("selected_from_page", saved_state)

    def test_ad_without_a_store_link_asks_the_model_to_search(self):
        lines = WebAgent._ad_lines({"headline": "Custom university T-shirts"}, None)
        text = "\n".join(lines)
        self.assertIn("search_products", text)
        self.assertIn("Custom university T-shirts", text)

    def test_web_chats_ignore_whatsapp_ad_context(self):
        block = WebAgent._context_block({"whatsapp_ad": {"headline": "x"}}, None, [], None, "web")
        self.assertNotIn("tapping one of our ads", block)


class ExternalChatTests(unittest.TestCase):
    def test_ad_is_saved_and_passed_only_to_the_tools_agent(self):
        hoodie = product("Dark Green Hoodie")
        _, sales_agent, _ = make_agent(FakeClient([], []), [hoodie])
        conversation = whatsapp_conversation()
        repo = sales_agent.conversation_repository
        repo.find_by_external_customer_ref = AsyncMock(return_value=conversation)
        sales_agent.message_repository.collection = type("C", (), {"update_one": AsyncMock()})()
        response = type("R", (), {"customer_message": type("M", (), {"id": str(ObjectId()), "metadata": {}})()})()
        tools_agent = type("W", (), {"handle_chat": AsyncMock(return_value=response)})()
        sales_agent.commerce = None
        ad = {"headline": "Winter hoodies", "product_id": hoodie.id}

        asyncio.run(sales_agent.handle_external_chat(
            business={**BUSINESS, "owner_id": ObjectId()}, message=AD_MESSAGE, channel="whatsapp",
            external_customer_ref=PHONE, quoted_product_id=hoodie.id, web_agent=tools_agent, ad_referral=ad,
        ))
        request = tools_agent.handle_chat.await_args.args[0]
        self.assertEqual(request.page_context, {"whatsapp_ad": ad, "product_id": hoodie.id})
        saved = [call.args[1]["$set"] for call in repo.collection.update_one.await_args_list]
        self.assertTrue(any(update.get("conversation_state.ad_referral", {}).get("headline") == "Winter hoodies" for update in saved))

        sales_agent.handle_chat = AsyncMock(return_value=response)
        asyncio.run(sales_agent.handle_external_chat(
            business={**BUSINESS, "owner_id": ObjectId()}, message=AD_MESSAGE, channel="whatsapp",
            external_customer_ref=PHONE, quoted_product_id=hoodie.id, ad_referral=ad,
        ))
        self.assertEqual(sales_agent.handle_chat.await_args.args[0].page_context, {})


if __name__ == "__main__":
    unittest.main()
