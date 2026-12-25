import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from app.ai.web_agent import bulk_order_signal
from tests.test_web_agent import FakeClient, make_agent, product
from tests.test_whatsapp_agent import ask, whatsapp_conversation

DESIGNER = SimpleNamespace(ecommerce_customization_url="https://maitrova.in/customproducts")


class BulkOrderSignalTests(unittest.TestCase):
    def test_real_bulk_messages(self):
        for message in (
            "T shirt nd hoodie nd Jackets for University design",
            "Approx 30 to 40 T shirt nd 20 to 30 hoodies",
            "need 25 pcs for our college fest",
            "50 tshirts with company logo",
            "bulk order possible?",
            "uniforms for our school",
        ):
            self.assertTrue(bulk_order_signal(message), message)

    def test_ordinary_messages_are_not_bulk(self):
        for message in (
            "Hello! Can I get more info on this?",
            "show me 2 hoodies",
            "black oversized tshirts under 1500",
            "size 42 shirts",
            "₹499 tees",
            "Delivery charges?",
            "talk to the team",
        ):
            self.assertFalse(bulk_order_signal(message), message)


class BulkOrderContextTests(unittest.TestCase):
    def test_bulk_note_is_added_and_kept_for_later_turns(self):
        client = FakeClient([], ["How many of each do you need?", "Thanks! Any delivery date?"])
        agent, sales_agent, _ = make_agent(client)
        conversation = whatsapp_conversation()
        asyncio.run(ask(agent, "T shirt nd hoodie for University design", conversation))
        self.assertIn("bulk or group order", client.prompts[0])
        saved = sales_agent.conversation_repository.collection.update_one.await_args_list[-1].args[1]["$set"]["conversation_state"]
        self.assertTrue(saved["bulk_order"])

        asyncio.run(ask(agent, "collar t shirts", whatsapp_conversation(saved)))
        self.assertIn("bulk or group order", client.prompts[1])

    def test_no_bulk_note_after_handoff_or_for_ordinary_chats(self):
        client = FakeClient([], ["Sure!", "Sure!"])
        agent, _, _ = make_agent(client)
        asyncio.run(ask(agent, "collar t shirts", whatsapp_conversation({"bulk_order": True, "handoff_requested": True})))
        asyncio.run(ask(agent, "show me hoodies", whatsapp_conversation()))
        self.assertNotIn("bulk or group order", client.prompts[0])
        self.assertNotIn("bulk or group order", client.prompts[1])


class PhotoCustomizationReplyTests(unittest.TestCase):
    def setUp(self):
        self.agent = make_agent(FakeClient([], []))[1]

    def test_photo_without_a_matching_product_asks_what_to_print_on(self):
        with patch("app.ai.sales_agent.settings", DESIGNER):
            reply = self.agent._build_customization_response([], reference_received=True)
        self.assertTrue(reply.startswith("Thanks for the photo! We can print this design for you."))
        self.assertIn("how many pieces", reply)
        self.assertIn("https://maitrova.in/customproducts", reply)
        self.assertNotIn("couldn't verify", reply)
        self.assertNotIn("Option 1", reply)

    def test_without_a_designer_link_the_reply_still_hands_off(self):
        # sales_agent hands the chat to the team when there's no link and the reply offers 'human'.
        with patch("app.ai.sales_agent.settings", SimpleNamespace(ecommerce_customization_url="")):
            reply = self.agent._build_customization_response([], reference_received=True)
        self.assertIn("send 'human'", reply)
        self.assertNotIn("https://", reply)

    def test_products_are_the_only_numbered_lines(self):
        items = [product("Classic Round Neck T-Shirt", source="customization", colors=["White", "Black"]),
                 product("Hoodie", source="customization")]
        with patch("app.ai.sales_agent.settings", DESIGNER):
            reply = self.agent._build_customization_response(items, reference_received=True)
        numbered = [line for line in reply.splitlines() if line[:2] in {"1.", "2.", "3."}]
        self.assertEqual(len(numbered), 2)
        self.assertTrue(numbered[0].startswith("1. Classic Round Neck T-Shirt - starts at"))
        self.assertIn("(White, Black)", numbered[0])
        self.assertIn("10 or more pieces", reply)


if __name__ == "__main__":
    unittest.main()
