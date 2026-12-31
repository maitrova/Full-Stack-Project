import base64
import io
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from bson import ObjectId
from PIL import Image

from app.ai.sales_agent import SalesAgent
from app.config.settings import settings
from app.repositories.ecommerce_product_repository import EcommerceProductRepository
from app.schemas.ai import AiChatResponse
from app.services import design_preview as dp
from app.services.design_render import DesignRenderError, render_preview
from app.services.whatsapp_service import WhatsAppService

PUBLIC = Path(__file__).resolve().parents[3] / "frontend" / "public"
COLORS = [
    {"label": "White", "value": "#FFFFFF", "stock": None}, {"label": "Black", "value": "#000000", "stock": 5},
    {"label": "Royal Blue", "value": "#1D4ED8"}, {"label": "Red", "value": "#DC2626", "stock": 0},
]
HOODIE = {
    "_id": ObjectId(), "slug": "hoodie", "name": "Hoodie", "basePrice": 999, "colors": COLORS,
    "sizePricing": [{"size": "S", "price": 899, "stock": 0}, {"size": "M", "price": 949, "stock": 4}],
    "views": [{"code": side, "mockupUrl": f"/mockups/hoodie/{side}.png", "maskUrl": f"/masks/hoodie/{side}_mask.png"}
              for side in ("front", "back")],
}


def png(size=(300, 300), color=(255, 0, 0, 255), mode="RGBA"):
    output = io.BytesIO()
    Image.new(mode, size, color).save(output, "PNG")
    return output.getvalue()


def asset(path):
    return (PUBLIC / path).read_bytes()


def draw(design=None, color="#1D4ED8", view="front"):
    data = render_preview(asset(f"mockups/hoodie/{view}.png"), asset(f"masks/hoodie/{view}_mask.png"), design or png(), color, view)
    return Image.open(io.BytesIO(data)).convert("RGB")


class RenderTests(unittest.TestCase):
    def test_design_colour_and_background_land_where_expected(self):
        image = draw()
        self.assertEqual(image.size, (1024, 1024))
        red, green, blue = image.getpixel((512, 460))
        self.assertTrue(red > 180 and green < 40 and blue < 40)
        red, green, blue = image.getpixel((420, 800))  # lower body: garment colour
        self.assertTrue(blue > 150 and red < 60)
        pixel = image.getpixel((40, 40))  # backdrop is not tinted
        self.assertLess(max(pixel) - min(pixel), 12)

    def test_photo_is_upright(self):
        # Between the cuffs and the hem there is backdrop only at the bottom.
        image = draw()
        pixel = image.getpixel((280, 880))
        self.assertLess(max(pixel) - min(pixel), 25)
        hood = image.getpixel((512, 60))
        self.assertGreater(hood[2] - hood[0], 60)

    def test_black_keeps_visible_folds(self):
        low, high = draw(color="#000000").crop((330, 640, 700, 860)).convert("L").getextrema()
        self.assertGreater(high - low, 8)
        self.assertLess(high, 60)

    def test_wide_tall_transparent_and_large_images(self):
        padded = Image.new("RGBA", (800, 800), (0, 0, 0, 0))
        padded.paste((255, 0, 0, 255), (0, 0, 80, 80))
        output = io.BytesIO()
        padded.save(output, "PNG")
        self.assertGreater(draw(output.getvalue()).getpixel((512, 460))[0], 180)  # empty margins ignored
        for size in ((2000, 100), (100, 2000), (5000, 4000)):
            draw(png(size))
        draw(png(mode="L", color=90))

    def test_bad_images_are_refused(self):
        for design in (b"not an image", png(color=(0, 0, 0, 0))):
            with self.assertRaises(DesignRenderError):
                draw(design)


class UnderstandingTests(unittest.TestCase):
    def test_requests_with_a_photo(self):
        for text in ("i want this on the hoodie", "I want this on a black hoodie", "print this on hoodie", "put my logo on the back of a hoodie",
                     "ee image hoodie meeda kavali", "hoodie pe ye photo chahiye", "customize hoodie with this", "add this image to a white hoodie, price?"):
            self.assertTrue(dp.is_preview_request(text, True), text)

    def test_photo_searches_are_left_alone(self):
        for text in ("Photo enquiry", "do you have this hoodie", "i want this hoodie", "similar hoodie on sale", "print this on a tshirt",
                     "I want this printed hoodie", "print this on 50 hoodies", "print this on the hoodie sleeve", "add this hoodie to my cart"):
            self.assertFalse(dp.is_preview_request(text, True), text)

    def test_text_questions_are_left_alone(self):
        for text in ("how much to print this on a hoodie", "show me printed hoodies", "customize a hoodie", "delivery time for custom hoodie design"):
            self.assertFalse(dp.is_preview_request(text, False), text)
        self.assertTrue(dp.is_preview_request("i want this on black hoodie", False))

    def test_colours(self):
        def label(text):
            return (dp.find_color(text, COLORS).color or {}).get("label")
        self.assertEqual(label("on a black hoodie"), "Black")
        self.assertEqual(label("on the back of a blue hoodie"), "Royal Blue")
        self.assertEqual(label("nalupu hoodie meeda"), "Black")
        self.assertEqual(label("put this white tiger on a black hoodie"), "Black")
        self.assertIsNone(label("put this red logo on a hoodie"))
        self.assertTrue(dp.find_color("hoodie in black or white", COLORS).unclear)
        self.assertEqual(dp.find_color("navy blue hoodie", COLORS).unavailable, "navy blue")
        self.assertEqual(dp.find_color("purple", COLORS).unavailable, "purple")

    def test_short_changes_only(self):
        for text in ("black", "show it in white", "on the back", "Royal blue please", "back side lo chupinchu", "purple"):
            self.assertTrue(dp.is_change_request(text, COLORS), text)
        for text in ("show me black kurtas", "black hoodies", "ok", "call me back tomorrow", "white xl 2", "is black available in L"):
            self.assertFalse(dp.is_change_request(text, COLORS), text)

    def test_rollout_switch(self):
        def enabled(mode, numbers=""):
            with patch.object(dp, "settings", SimpleNamespace(whatsapp_design_preview_mode=mode, whatsapp_design_preview_allowlist=numbers)):
                return dp.design_preview_enabled("919000000001")
        self.assertFalse(enabled("off", "9000000001"))
        self.assertTrue(enabled("allowlist", "+91 90000 00001"))
        self.assertFalse(enabled("allowlist", "9000000002"))
        self.assertFalse(enabled("allowlist"))
        self.assertTrue(enabled("on"))


class Messages:
    """In-memory messages with just the queries the preview uses."""
    def __init__(self):
        self.rows, self.collection = [], self

    async def create_message(self, business_id, conversation_id, customer_id, payload):
        row = {"_id": ObjectId(), "business_id": ObjectId(business_id), "conversation_id": ObjectId(conversation_id), "customer_id": None,
               "created_at": datetime.now(timezone.utc), **payload}
        self.rows.append(row)
        return dict(row)

    async def update_one(self, query, update, **_):
        for row in self.rows:
            if row["_id"] == query["_id"]:
                row.update(update["$set"])

    async def find_one(self, query, sort=None):
        rows = [row for row in self.rows if row["sender"] == "customer" and row["message_type"] == "image"
                and row["conversation_id"] == query["conversation_id"] and row["metadata"].get("admin_media_id")]
        if "metadata.whatsapp_message_id" in query:
            rows = [row for row in rows if row["metadata"].get("whatsapp_message_id") == query["metadata.whatsapp_message_id"]]
        if "created_at" in query:
            rows = [row for row in rows if row["created_at"] >= query["created_at"]["$gte"]]
        return rows[-1] if rows else None


class Media(dict):
    async def find_one(self, query):
        return self.get(query["_id"])

    async def insert_one(self, row):
        self[row["_id"]] = row


class FlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        now = datetime.now(timezone.utc)
        self.business = {"_id": ObjectId(), "owner_id": ObjectId()}
        self.conversation = {"_id": ObjectId(), "business_id": self.business["_id"], "channel": "whatsapp", "customer_id": None,
                             "external_customer_ref": "919000000001", "status": "open", "conversation_state": {},
                             "recommended_product_ids": [], "created_at": now, "updated_at": now}

        async def save(_, update):
            self.conversation.update(update["$set"])

        self.messages, self.media = Messages(), Media()
        conversations = SimpleNamespace(
            collection=SimpleNamespace(update_one=save), find_by_id=AsyncMock(side_effect=lambda *_: dict(self.conversation)),
            find_by_external_customer_ref=AsyncMock(side_effect=lambda **_: self.conversation),
        )
        self.product = {**HOODIE}
        repository = EcommerceProductRepository.__new__(EcommerceProductRepository)
        repository.customization_collection = SimpleNamespace(find_one=AsyncMock(side_effect=lambda *_: self.product))
        self.preview = dp.DesignPreview(self.media, repository, conversations, self.messages)
        self.preview._asset = AsyncMock(side_effect=lambda path: asset(path.lstrip("/")))
        self.agent = SalesAgent.__new__(SalesAgent)
        self.agent.commerce, self.agent.conversation_repository, self.agent.message_repository = None, conversations, self.messages
        self.agent.handle_chat = AsyncMock(return_value=SimpleNamespace(
            customer_message=SimpleNamespace(id=str(ObjectId()), metadata={})))
        origin = patch.object(settings, "ecommerce_storefront_url", "https://shop.example")
        origin.start()
        self.addCleanup(origin.stop)
        self.count = 0

    async def send(self, text="Photo enquiry", image=None, quoted=None, product=None):
        """The preview flow's reply, or None when the normal agent answered."""
        self.count += 1
        media_id = f"m{self.count}" if image else None
        if image:
            self.media[media_id] = {"_id": media_id, "data": image}
        self.agent.handle_chat.reset_mock()
        result = await self.agent.handle_external_chat(
            business=self.business, message=text, channel="whatsapp", external_customer_ref="919000000001",
            image_data=base64.b64encode(image).decode() if image else None, design_preview=self.preview, quoted_product_id=product,
            inbound_metadata={"whatsapp_message_id": f"w{self.count}", "admin_media_id": media_id, "whatsapp_quoted_message_id": quoted},
        )
        return None if self.agent.handle_chat.await_count else result

    async def normal(self, *args, **kwargs):
        self.assertIsNone(await self.send(*args, **kwargs))

    def shown(self, response):
        return response.ai_message.metadata.get("design_preview")

    async def test_photo_and_colour_give_a_preview(self):
        response = await self.send("I want this on a black hoodie", png())
        preview = self.shown(response)
        self.assertEqual((preview["color"], preview["view"], preview["source_media_id"]), ("Black", "front", "m1"))
        self.assertEqual(Image.open(io.BytesIO(self.media[preview["media_id"]]["data"])).format, "JPEG")
        text = response.ai_message.content
        self.assertIn("₹949", text)  # S is sold out, so M's price
        self.assertIn("Sizes in stock: M", text)
        self.assertIn("https://shop.example/products/hoodie/customize", text)
        self.assertLess(len(text), 1024)
        self.assertEqual(response.ai_message.message_type, "image")
        self.assertEqual(self.messages.rows[0]["metadata"]["admin_media_id"], "m1")
        AiChatResponse.model_validate(response.model_dump(mode="json"))  # cached for delivery retries

    async def test_missing_colour_is_asked_then_answered(self):
        response = await self.send("i want this on the hoodie", png())
        self.assertIsNone(self.shown(response))
        self.assertIn("White, Black, Royal Blue", response.ai_message.content)
        self.assertNotIn("Red", response.ai_message.content)
        self.assertEqual(self.shown(await self.send("black"))["source_media_id"], "m1")
        back = self.shown(await self.send("on the back"))
        self.assertEqual((back["color"], back["view"]), ("Black", "back"))
        white = self.shown(await self.send("show it in white"))
        self.assertEqual((white["color"], white["view"]), ("White", "back"))

    async def test_sold_out_and_unknown_colours(self):
        response = await self.send("print this on a red hoodie", png())
        self.assertIsNone(self.shown(response))
        self.assertIn("Red is out of stock", response.ai_message.content)
        self.assertIn("don't have the hoodie in purple", (await self.send("purple")).ai_message.content)

    async def test_no_stock_at_all(self):
        self.product["sizePricing"] = [{"size": "M", "price": 899, "stock": 0}]
        self.assertIn("out of stock", (await self.send("print this on a black hoodie", png())).ai_message.content)

    async def test_text_before_the_photo(self):
        response = await self.send("put my photo on a black hoodie")
        self.assertIn("Send me the image", response.ai_message.content)
        self.assertEqual(self.shown(await self.send(image=png()))["color"], "Black")

    async def test_replying_to_an_older_photo_uses_that_photo(self):
        await self.send("print this on hoodie", png())
        await self.send("print this on hoodie", png())
        self.assertEqual(self.shown(await self.send("this on black hoodie", quoted="w1"))["source_media_id"], "m1")
        self.assertEqual(self.shown(await self.send("this on black hoodie"))["source_media_id"], "m2")

    async def test_other_turns_go_to_the_normal_agent(self):
        await self.normal(image=png())
        await self.normal("do you have this hoodie", png())
        await self.normal("black")
        await self.send("print this on a black hoodie", png())
        await self.normal("show me black kurtas")
        await self.normal("white", product=str(ObjectId()))
        self.conversation["conversation_state"]["recent_turns"].append({"customer": "show kurtas", "reply": "..."})
        await self.normal("white")  # now about the kurtas

    async def test_old_draft_and_cart_questions_are_not_hijacked(self):
        await self.send("print this on a black hoodie", png())
        self.conversation["conversation_state"]["purchase"] = {"product_id": "x"}
        await self.normal("white")
        self.conversation["conversation_state"].pop("purchase")
        self.conversation["conversation_state"]["design_preview"]["updated_at"] = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()
        await self.normal("white")

    async def test_failure_gives_the_designer_link(self):
        self.preview._asset = AsyncMock(side_effect=RuntimeError("offline"))
        with self.assertLogs("app.services.design_preview", "WARNING"):
            response = await self.send("print this on a black hoodie", png())
        self.assertIsNone(self.shown(response))
        self.assertIn("https://shop.example/products/hoodie/customize", response.ai_message.content)

    async def test_back_uses_the_corrected_mask(self):
        with patch.object(dp, "render_preview", return_value=b"jpg") as render:
            await self.send("print this on the back of a black hoodie", png())
        self.assertEqual(render.call_args.args[1], dp.BACK_MASK_FIX.read_bytes())

    async def test_delivery_sends_one_picture_and_survives_retries(self):
        response = await self.send("print this on a black hoodie", png())
        service, delivery = self.service()
        await service._deliver("p", "in", response)
        await service._deliver("p", "in", response)
        service.client.send_image_bytes.assert_awaited_once()
        self.assertEqual(service.client.send_image_bytes.await_args.args[2], response.ai_message.content)
        service.client.send_text.assert_not_awaited()
        self.assertTrue(delivery["complete"])

    async def test_failed_send_falls_back_to_text_and_fixes_the_inbox(self):
        response = await self.send("print this on a black hoodie", png())
        service, _ = self.service()
        service.client.send_image_bytes.side_effect = RuntimeError("upload failed")
        with self.assertLogs("app.services.whatsapp_service", "WARNING"):
            await service._deliver("p", "in", response)
        self.assertIn("couldn't make the preview", service.client.send_text.await_args.args[1])
        self.assertIn("couldn't make the preview", self.messages.rows[-1]["content"])
        self.assertEqual(self.messages.rows[-1]["message_type"], "text")

    def service(self):
        delivery = {}

        async def update(_, change, **__):
            delivery.update(change.get("$set", {}))

        service = WhatsAppService.__new__(WhatsAppService)
        service.deliveries = SimpleNamespace(find_one=AsyncMock(side_effect=lambda *_: dict(delivery)), update_one=update,
                                             database=SimpleNamespace(whatsapp_admin_media=self.media))
        service.message_repository = self.messages
        sent = {"messages": [{"id": "out"}]}
        service.client = SimpleNamespace(send_image_bytes=AsyncMock(return_value=sent), send_text=AsyncMock(return_value=sent))
        return service, delivery


if __name__ == "__main__":
    unittest.main()
