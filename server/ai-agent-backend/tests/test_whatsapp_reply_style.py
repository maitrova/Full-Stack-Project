import asyncio
import unittest
from unittest.mock import patch

from app.ai.web_agent import WebAgent, strip_source_lines
from tests.test_web_agent import FakeClient, make_agent, product
from tests.test_whatsapp_agent import ask, whatsapp_conversation

ENGLISH = {"language": "English", "reply_instruction": ""}


class SourceLineTests(unittest.TestCase):
    def test_citation_only_lines_are_removed(self):
        reply = (
            "Delivery takes 3-7 business days after 1-3 days of processing.\n\n"
            "Source: https://www.maitrova.in/payment-shipping-cancellation-policy\n\n"
            "Want me to ask the team about your city?"
        )
        self.assertEqual(
            strip_source_lines(reply),
            "Delivery takes 3-7 business days after 1-3 days of processing.\n\nWant me to ask the team about your city?",
        )

    def test_links_inside_sentences_are_kept(self):
        reply = "You can cancel from My Orders. Steps: https://www.maitrova.in/faq"
        self.assertEqual(strip_source_lines(reply), reply)

    def test_whatsapp_replies_drop_source_lines(self):
        client = FakeClient([], ["COD is available in selected locations.\n\nSource: https://www.maitrova.in/faq"])
        agent, _, _ = make_agent(client)
        # The link would come from search_store_info; grounding isn't under test here.
        with patch("app.ai.web_agent.ungrounded_details", return_value=[]):
            response = asyncio.run(ask(agent, "cash on delivery unda", whatsapp_conversation()))
        self.assertEqual(response.ai_message.content, "COD is available in selected locations.")


class WhatsAppPromptTests(unittest.TestCase):
    def test_store_info_rule_has_no_source_citation_on_whatsapp(self):
        agent, _, _ = make_agent(FakeClient([], []))
        prompt = agent._system_prompt({"business_name": "Maitrova"}, "delivery charges?", "whatsapp", {})
        self.assertNotIn("include the source_url", prompt)
        self.assertIn('never add a "Source:" line', prompt)
        web_prompt = agent._system_prompt({"business_name": "Maitrova"}, "delivery charges?", "web", {})
        self.assertIn("include the source_url", web_prompt)

    def test_no_earlier_list_means_no_option_numbers(self):
        block = WebAgent._context_block({}, None, [], None, "whatsapp")
        self.assertIn("don't mention option numbers", block)
        self.assertNotIn("photo N of the last list", block)

    def test_earlier_products_keep_option_numbers(self):
        block = WebAgent._context_block({}, None, [product()], None, "whatsapp")
        self.assertIn("photo N of the last list", block)


if __name__ == "__main__":
    unittest.main()
