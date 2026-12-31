"""WhatsApp design previews: "I want this image on a black hoodie" -> a photo of it.

Runs before the chat agents and answers only the turns it is sure about; for
everything else `handle` returns None and the normal flow replies as before.
The picture itself is drawn by design_render (no image generation).
"""

import asyncio
import hashlib
import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from app.config.settings import settings
from app.repositories.ecommerce_product_repository import EcommerceProductRepository
from app.schemas.ai import AiChatResponse, IntentResult
from app.schemas.conversation import ConversationPublic, MessagePublic
from app.services.design_render import DesignRenderError, render_preview
from app.services.remote_media import fetch_remote_image
from app.utils.object_id import object_id_to_str

logger = logging.getLogger(__name__)

PRODUCT_SLUG = "hoodie"
ACK_TEXT = "Thanks for the photo. I'm preparing your hoodie preview."
FOLLOW_UP_WINDOW = timedelta(hours=2)
RECENT_IMAGE_WINDOW = timedelta(hours=2)
MEDIA_RETENTION = timedelta(days=180)
ASSET_CACHE_SECONDS = 3600

# The store's back mask is a copy of its front mask, which leaves white edges on
# the back photo. This one is traced from that exact back photo, so it is used
# only while the store still serves that photo and the copied mask.
BACK_MASK_FIX = Path(__file__).resolve().parents[1] / "assets" / "hoodie_back_mask.png"
BACK_MOCKUP_SHA256 = "4f654f78b5b259ab44e2d87e809576ac95be6f0ae99622353b6b79134cb96278"

HOODIE = r"(?:hoodie|hoody|hoodi|hudi|hudie|హుడీ|हुडी)"
HOODIE_RE = re.compile(rf"(?<!\w){HOODIE}s?(?!\w)", re.IGNORECASE)
IMAGE_WORD = r"(?:image|photo|pic|picture|logo|design|art|artwork|drawing)"
# Asking for something to go ON the hoodie, not for a hoodie that looks like the photo.
PLACEMENT_RE = re.compile(
    rf"\b(?:print|printing|custom\w*|personali[sz]\w*|preview|mock ?up)\b"
    rf"|\b(?:put|add|place|use|stick)\b.{{0,40}}\b(?:on|onto|to|in)\b.{{0,30}}{HOODIE}"
    rf"|\b(?:on|onto)\b\s+(?:\w+\s+){{0,4}}{HOODIE}"
    rf"|{HOODIE}\s+(?:\w+\s+){{0,3}}(?:meeda|mida|meda|paina|pe|par|upar)\b"
    rf"|{HOODIE}\s+with\s+(?:this|my|the)\b"
    r"|మీద|పైన|पर",
    re.IGNORECASE,
)
# In a text message, something that points at an image ("this", "my logo").
REFERS_TO_IMAGE_RE = re.compile(rf"\b(?:this|that|it|{IMAGE_WORD}s?)\b|\bee\b|\byeh?\b", re.IGNORECASE)
LOOKALIKE_RE = re.compile(r"\b(?:similar|same|like this|do (?:you|u) have|have this|cart|track)\b", re.IGNORECASE)
BULK_RE = re.compile(r"\bbulk\b|\b\d{2,}\s*(?:pieces?|pcs|hoodies|nos)\b", re.IGNORECASE)
UNSUPPORTED_PLACE_RE = re.compile(r"\b(?:sleeves?|pocket|hood)\b", re.IGNORECASE)
# Text questions that merely mention printing on a hoodie.
QUESTION_RE = re.compile(
    r"\b(?:how (?:much|long|many)|cost\w*|price\w*|charges?|entha|kitn[aei]|deliver\w*|return\w*|refund|gsm|fabric|"
    r"quality|wash\w*|sizes?|order\w*|buy|checkout|pieces?|pcs)\b",
    re.IGNORECASE,
)
BACK_RE = re.compile(r"\b(?:back|backside|venaka|venuka|peeche|piche)\b|వెనక|पीछे", re.IGNORECASE)
FRONT_RE = re.compile(r"\b(?:front|chest|mundu|aage)\b|ముందు|आगे", re.IGNORECASE)

COLOR_ALIASES = {
    "nalupu": "black", "nalla": "black", "kala": "black", "kaala": "black", "నలుపు": "black", "काला": "black",
    "telupu": "white", "tella": "white", "safed": "white", "తెలుపు": "white", "सफेद": "white",
    "erupu": "red", "erra": "red", "laal": "red", "ఎరుపు": "red", "लाल": "red",
    "neelam": "blue", "neela": "blue", "nila": "blue", "నీలం": "blue", "नीला": "blue",
    "aakupacha": "green", "hara": "green", "ఆకుపచ్చ": "green", "हरा": "green",
    "pasupu": "yellow", "peela": "yellow", "పసుపు": "yellow", "पीला": "yellow",
}
COLOR_WORDS = (
    "black", "white", "red", "blue", "green", "yellow", "orange", "pink", "purple", "violet", "brown", "grey", "gray",
    "maroon", "navy", "beige", "cream", "olive", "teal", "mustard", "lavender", "gold", "coral", "mint",
)
SHADES = r"(?:navy|sky|light|dark|baby|pastel|neon|olive|bottle|royal|forest|army|off)"
# A colour describing the artwork ("this red logo") is not the garment's colour.
NOT_GARMENT = rf"(?!\s+(?:colou?r(?:ed)?\s+)?(?:{IMAGE_WORD}|text|letters?|font|background|bg)\b)"

# Words that may surround a colour or side in a short change request.
FILLER = set(
    "show it its me in on the make change to into please pls plz and color colour side want i this that same design image "
    "photo what about how can you u a hoodie hoody also now try with instead of ok okay yes one put print for my preview "
    "see again need would like lo la meeda kavali chupinchu chupinchandi cheyyandi cheyyi mein me karo dikhao chahiye do "
    "give send another then".split()
)


def design_preview_enabled(phone: str) -> bool:
    mode = settings.whatsapp_design_preview_mode.strip().lower()
    if mode == "on":
        return True
    if mode != "allowlist":
        return False
    digits = re.sub(r"\D", "", str(phone or ""))[-10:]
    allowed = {re.sub(r"\D", "", item)[-10:] for item in settings.whatsapp_design_preview_allowlist.split(",") if item.strip()}
    return bool(digits) and digits in allowed


def _with_english_colors(text: str) -> str:
    lowered = str(text or "").lower()
    for alias, color in COLOR_ALIASES.items():
        lowered = re.sub(rf"(?<!\w){alias}(?!\w)", color, lowered)
    return lowered


def is_preview_request(text: str, has_image: bool) -> bool:
    """Does the customer want their image placed on a hoodie?"""
    text = str(text or "")
    if not HOODIE_RE.search(text) or not PLACEMENT_RE.search(text):
        return False
    if BULK_RE.search(text) or UNSUPPORTED_PLACE_RE.search(text) or LOOKALIKE_RE.search(text):
        return False
    return has_image or (bool(REFERS_TO_IMAGE_RE.search(text)) and not QUESTION_RE.search(text))


@dataclass
class ColorChoice:
    color: dict | None = None      # {"label", "value", "stock"} from the store
    unavailable: str | None = None  # what they asked for, when we don't sell it
    unclear: bool = False


def find_color(text: str, colors: list[dict]) -> ColorChoice:
    """The garment colour named in `text`, matched to the store's own colours."""
    text = _with_english_colors(text)
    by_label = {str(item.get("label") or "").strip().lower(): item for item in colors if item.get("label")}
    names = sorted({*by_label, *COLOR_WORDS}, key=len, reverse=True)
    pattern = re.compile(
        rf"(?<!\w)(?P<name>(?:{SHADES}\s+)?(?:{'|'.join(re.escape(name) for name in names)}))(?!\w){NOT_GARMENT}"
    )
    found = {match["name"]: None for match in pattern.finditer(text)}
    if not found:
        return ColorChoice()
    if len(found) > 1:
        # "white tiger on a black hoodie": the colour beside the garment decides.
        beside = [
            match["name"] for match in re.finditer(rf"{pattern.pattern}\s+(?:colou?r(?:ed)?\s+)?{HOODIE}", text)
        ]
        if len(set(beside)) != 1:
            return ColorChoice(unclear=True)
        name = beside[0]
    else:
        name = next(iter(found))
    name = re.sub(r"\s+", " ", name)
    if name in by_label:
        return ColorChoice(color=by_label[name])
    partial = [item for label, item in by_label.items() if name in label.split()]  # "blue" -> "Royal Blue"
    if len(partial) == 1:
        return ColorChoice(color=partial[0])
    return ColorChoice(unclear=True) if partial else ColorChoice(unavailable=name)


def find_view(text: str) -> str | None:
    back, front = bool(BACK_RE.search(text)), bool(FRONT_RE.search(text))
    if front:
        return "front"
    return "back" if back else None


def is_change_request(text: str, colors: list[dict]) -> bool:
    """A short message that only names a colour and/or side: "black", "show it on the back"."""
    choice = find_color(text, colors)
    if not (choice.color or choice.unavailable or choice.unclear or find_view(text)):
        return False
    rest = _with_english_colors(text)
    known = {word for item in colors for word in str(item.get("label") or "").lower().split()}
    words = re.findall(r"[^\W\d_]+", BACK_RE.sub(" ", FRONT_RE.sub(" ", rest)))
    shades = set(SHADES[3:-1].split("|"))
    return all(word in FILLER or word in known or word in COLOR_WORDS or word in shades for word in words) \
        and not re.search(r"\d", rest)


def in_stock(color: dict) -> bool:
    """Blank colour stock means no limit, as on the website."""
    stock = color.get("stock")
    return stock is None or stock == "" or float(stock) > 0


class DesignPreview:
    def __init__(self, media_collection, product_repository: EcommerceProductRepository, conversations, messages):
        self.media = media_collection
        self.products = product_repository
        self.conversations = conversations
        self.messages = messages
        self._assets: dict[str, tuple[float, bytes]] = {}

    async def handle(
        self, *, business: dict, conversation: dict, message: str, metadata: dict,
        image: bytes | None, quoted_product_id: str | None = None,
    ) -> AiChatResponse | None:
        """Answer a preview turn, or return None to leave it to the normal flow."""
        state = dict(conversation.get("conversation_state") or {})
        try:
            plan = await self._plan(conversation, state, message, metadata, image, quoted_product_id)
        except Exception as exc:
            logger.warning("Design preview skipped (%s)", type(exc).__name__)
            return None
        if plan is None:
            return None
        return await self._save(business, conversation, state, message, bool(image), *plan)

    async def _plan(self, conversation, state, message, metadata, image, quoted_product_id):
        """(reply, preview metadata, saved draft), or None if this isn't ours."""
        requested = is_preview_request(message, bool(image))
        draft = dict(state.get("design_preview") or {})
        if not self._fresh(draft):
            draft = {}
        turns = state.get("recent_turns") or []
        continuing = bool(draft) and bool(turns) and turns[-1].get("kind") == "design_preview"
        if image:
            # A bare photo is a product search, unless it directly follows our
            # request for an image or a preview (then it's the new design).
            if not requested and not (continuing and message == "Photo enquiry"):
                return None
        elif quoted_product_id or state.get("purchase"):
            return None  # about a product we showed, or an answer to a cart question
        elif not requested and not continuing:
            return None

        base = await self.products.get_design_base(PRODUCT_SLUG)
        if base is None:
            return None
        colors = base["colors"]
        if not requested and not image and not is_change_request(message, colors):
            return None

        if image:
            source_id = metadata.get("admin_media_id")
        else:
            source_id = await self._customer_image(conversation, metadata.get("whatsapp_quoted_message_id"))
            if not source_id and continuing:
                source_id = draft.get("source_id")

        view = find_view(message) or draft.get("view") or "front"
        choice = find_color(message, colors)
        color = choice.color
        if color is None and not choice.unavailable and not choice.unclear and draft.get("color"):
            color = next((item for item in colors if item.get("label") == draft["color"]), None)
        available = [str(item["label"]) for item in colors if in_stock(item)]
        draft = {"view": view, "source_id": source_id, "updated_at": datetime.now(timezone.utc).isoformat()}

        if not base["sizes"] or not available:
            return "Our custom hoodie is out of stock right now. Send 'human' and our team will tell you when it's back.", None, None
        if color is not None and not in_stock(color):
            return f"{color['label']} is out of stock for the hoodie right now. Available colors: {', '.join(available)}. " \
                   "Which one would you like?", None, {**draft, "awaiting": "image" if not source_id else "color"}
        if color is not None:
            draft["color"] = color["label"]
        if not source_id:
            return "Sure! Send me the image you want on the hoodie, and I'll show you a preview.", None, {**draft, "awaiting": "image"}
        if color is None:
            start = f"We don't have the hoodie in {choice.unavailable}." if choice.unavailable else "Got your image!"
            return f"{start} Which hoodie color would you like? Available: {', '.join(available)}.", None, {**draft, "awaiting": "color"}

        link = f"\n{base['url']}" if base["url"] else ""
        fallback = (
            "I couldn't make the preview right now."
            + (f" You can add your image to the hoodie here:{link}" if link else " Send 'human' and our team will help you.")
        )
        try:
            design = image or await self._load(source_id)
            preview_id = await self._draw(base, design, color, view)
        except Exception as exc:
            logger.warning("Design preview could not be made (%s)", type(exc).__name__)
            return fallback, None, draft
        lines = [
            f"Here's your design on our {color['label']} hoodie ({view}).",
            f"Starts at {base['price_text']}. Printing cost depends on the design and is shown before checkout.",
            f"Sizes in stock: {', '.join(base['sizes'])}",
            "This is a preview; the final print may vary slightly.",
        ]
        if link:
            lines.append(f"To order, upload your image here:{link}")
        lines.append(f"Reply with another color, or '{'front' if view == 'back' else 'back'}' to see the other side.")
        preview = {"media_id": preview_id, "color": color["label"], "view": view, "source_media_id": source_id, "fallback": fallback}
        return "\n".join(lines), preview, draft

    @staticmethod
    def _fresh(draft: dict) -> bool:
        try:
            return datetime.now(timezone.utc) - datetime.fromisoformat(draft["updated_at"]) < FOLLOW_UP_WINDOW
        except (KeyError, TypeError, ValueError):
            return False

    async def _customer_image(self, conversation: dict, quoted_message_id: str | None) -> str | None:
        """The photo they replied to, else the latest one they sent in this chat."""
        query = {
            "conversation_id": conversation["_id"], "sender": "customer", "message_type": "image",
            "metadata.admin_media_id": {"$nin": [None, ""]},
        }
        if quoted_message_id:
            quoted = await self.messages.collection.find_one({**query, "metadata.whatsapp_message_id": quoted_message_id})
            if quoted:
                return str(quoted["metadata"]["admin_media_id"])
        latest = await self.messages.collection.find_one(
            {**query, "created_at": {"$gte": datetime.now(timezone.utc) - RECENT_IMAGE_WINDOW}}, sort=[("created_at", -1)],
        )
        return str(latest["metadata"]["admin_media_id"]) if latest else None

    async def _load(self, media_id: str) -> bytes:
        media = await self.media.find_one({"_id": str(media_id)})
        if not media or not media.get("data"):
            raise DesignRenderError("Customer image has expired")
        return bytes(media["data"])

    async def _asset(self, path: str) -> bytes:
        cached = self._assets.get(path)
        if cached and time.monotonic() - cached[0] < ASSET_CACHE_SECONDS:
            return cached[1]
        url = EcommerceProductRepository._public_image_url(str(path or ""))
        if not url:
            raise DesignRenderError("Mockup has no public address")
        content, _, _ = await fetch_remote_image(url)
        self._assets[path] = (time.monotonic(), content)
        return content

    async def _draw(self, base: dict, design: bytes, color: dict, view: str) -> str:
        assets = base["views"].get(view) or {}
        mockup, mask = await asyncio.gather(self._asset(assets.get("mockupUrl")), self._asset(assets.get("maskUrl")))
        if view == "back" and hashlib.sha256(mockup).hexdigest() == BACK_MOCKUP_SHA256:
            front_mask = await self._asset((base["views"].get("front") or {}).get("maskUrl"))
            if front_mask == mask:
                mask = BACK_MASK_FIX.read_bytes()
        flipped = "/mockups/" in urlsplit(str(assets.get("mockupUrl"))).path
        picture = await asyncio.to_thread(render_preview, mockup, mask, design, color["value"], view, flipped)
        now = datetime.now(timezone.utc)
        preview_id = f"preview-{uuid4().hex}"
        await self.media.insert_one({
            "_id": preview_id, "content_type": "image/jpeg", "data": picture, "kind": "design_preview",
            "created_at": now, "updated_at": now, "expires_at": now + MEDIA_RETENTION,
        })
        return preview_id

    async def _save(self, business, conversation, state, message, had_image, reply, preview, draft) -> AiChatResponse:
        ids = {
            "business_id": str(business["_id"]), "conversation_id": str(conversation["_id"]),
            "customer_id": str(conversation["customer_id"]) if conversation.get("customer_id") else None,
        }
        customer_message = await self.messages.create_message(**ids, payload={
            "sender": "customer", "content": message, "message_type": "image" if had_image else "text", "metadata": {},
        })
        intent = IntentResult(intent="product_search", confidence=1.0, attributes={"catalog_type": "customization"})
        ai_message = await self.messages.create_message(**ids, payload={
            "sender": "ai", "content": reply,
            # As an image message, the admin inbox shows the picture with its caption.
            "message_type": "image" if preview else "text",
            "metadata": {
                "agent_mode": "design_preview", "media_mode": "none", "channel": "whatsapp",
                "intent": intent.model_dump(), "recommended_product_ids": [], "recommended_products": [],
                **({"design_preview": preview, "admin_media_id": preview["media_id"]} if preview else {}),
            },
        })
        if draft:
            state["design_preview"] = draft
        else:
            state.pop("design_preview", None)
        state["channel"] = "whatsapp"
        state["recent_turns"] = (state.get("recent_turns", []) + [
            {"customer": message[:1000], "reply": reply[:1500], "kind": "design_preview"},
        ])[-12:]
        await self.conversations.collection.update_one(
            {"_id": conversation["_id"], "business_id": business["_id"]},
            {"$set": {
                "conversation_state": state, "current_intent": intent.intent,
                "lead_type": "customization", "lead_status": conversation.get("lead_status") or "new",
                "lead_updated_at": ai_message["created_at"], "updated_at": ai_message["created_at"],
                "last_message_at": ai_message["created_at"],
            }},
        )
        refreshed = await self.conversations.find_by_id(ids["conversation_id"], ids["business_id"])
        return AiChatResponse(
            conversation=ConversationPublic.model_validate(object_id_to_str(refreshed)),
            customer_message=MessagePublic.model_validate(object_id_to_str(customer_message)),
            ai_message=MessagePublic.model_validate(object_id_to_str(ai_message)),
            intent=intent,
        )
