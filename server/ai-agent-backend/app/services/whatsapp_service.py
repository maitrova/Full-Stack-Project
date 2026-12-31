import asyncio
import base64
import hashlib
import io
import logging
import re
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

import httpx
from fastapi import HTTPException, status
from PIL import Image, ImageOps
from pymongo import ReturnDocument

from app.ai.sales_agent import SalesAgent
from app.ai.web_agent import WebAgent, whatsapp_tools_enabled
from app.config.settings import settings
from app.database.mongodb import get_ecommerce_database
from app.repositories.business_repository import BusinessRepository
from app.repositories.conversation_repository import ConversationRepository
from app.repositories.message_repository import MessageRepository
from app.repositories.ecommerce_product_repository import EcommerceProductRepository
from app.tools.product_tools import ProductTools
from app.services.whatsapp_commerce import WhatsAppCommerce
from app.services import design_preview
from app.services.whatsapp_followup import is_opt_out, record_opt_out
from app.services.whatsapp_history import outbound_message_id, record_outbound_notice
from app.services.whatsapp_referral import ad_referral, store_product_ref
from app.services.remote_media import fetch_remote_image
from app.schemas.ai import AiChatResponse
from app.utils.object_id import parse_object_id

logger = logging.getLogger(__name__)

# Design-library samples sent as photos with a designs answer.
WHATSAPP_DESIGN_PHOTOS = 4
IMAGE_ACK_TEXT ="Thanks for the photo. I'm checking it against our catalogue."
IMAGE_FAILURE_TEXT = (
    "I couldn't finish checking your photo right now. Tell me the product name or type "
    "and color, and I'll help you search. You can also send 'human' to speak with our team."
)


class WhatsAppClient:
    def __init__(
        self,
        access_token: str | None = None,
        phone_number_id: str | None = None,
        graph_api_version: str | None = None,
    ):
        self.access_token = access_token or settings.whatsapp_access_token
        self.phone_number_id = phone_number_id or settings.whatsapp_phone_number_id
        self.graph_api_version = graph_api_version or settings.whatsapp_graph_api_version

    @property
    def is_configured(self) -> bool:
        return bool(self.access_token and self.phone_number_id)

    async def send_text(self, to: str, body: str, reply_to_message_id: str | None = None) -> dict[str, Any] | None:
        if not self.is_configured:
            logger.warning("WhatsApp send skipped because access token or phone number id is missing")
            return None

        payload: dict[str, Any] = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to,
            "type": "text",
            "text": {"preview_url": False, "body": body[:4096]},
        }
        if reply_to_message_id:
            payload["context"] = {"message_id": reply_to_message_id}

        url = f"{settings.whatsapp_graph_api_base_url.rstrip('/')}/{self.graph_api_version}/{self.phone_number_id}/messages"
        headers = {"Authorization": f"Bearer {self.access_token}", "Content-Type": "application/json"}
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.post(url, json=payload, headers=headers)
            try:
                response.raise_for_status()
            except httpx.HTTPStatusError:
                logger.error("WhatsApp send failed: %s", response.text)
                raise
            return response.json()

    async def send_typing_indicator(self, message_id: str) -> None:
        """Mark the customer's message read and show "typing…" until the reply
        arrives (Meta clears it after 25 seconds or on our next message)."""
        if not self.is_configured:
            return
        await self._send_message_payload({
            "messaging_product": "whatsapp",
            "status": "read",
            "message_id": message_id,
            "typing_indicator": {"type": "text"},
        })

    async def send_template(self, to: str, name: str, language: str, parameters: list[str]) -> dict[str, Any] | None:
        """A Meta-approved template: the only message allowed outside the 24-hour window."""
        if not self.is_configured:
            return None
        return await self._send_message_payload({
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to,
            "type": "template",
            "template": {
                "name": name,
                "language": {"code": language},
                "components": [{"type": "body", "parameters": [{"type": "text", "text": str(value)[:1024]} for value in parameters]}],
            },
        })

    async def send_reply_buttons(
        self,
        to: str,
        body: str,
        titles: list[str],
        reply_to_message_id: str | None = None,
    ) -> dict[str, Any] | None:
        if not self.is_configured:
            return None
        buttons = [
            {
                "type": "reply",
                "reply": {"id": self._reply_button_id(str(title), index), "title": str(title)[:20]},
            }
            for index, title in enumerate(titles[:3], start=1)
        ]
        payload: dict[str, Any] = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to,
            "type": "interactive",
            "interactive": {
                "type": "button",
                "body": {"text": body[:1024]},
                "action": {"buttons": buttons},
            },
        }
        if reply_to_message_id:
            payload["context"] = {"message_id": reply_to_message_id}
        return await self._send_message_payload(payload)

    @staticmethod
    def _reply_button_id(title: str, index: int) -> str:
        normalized = re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()
        if normalized.startswith("yes") and "add" in normalized:
            return "confirm_cart"
        if normalized in {"change size", "change sizes", "edit size", "edit sizes"}:
            return "change_sizes"
        if normalized in {"no", "cancel", "not now"}:
            return "decline_cart"
        if normalized == "talk to a person":
            return "talk_to_person"
        option = re.fullmatch(r"option ([1-5])", normalized)
        return f"option_{option[1]}" if option else f"reply_{index}"

    async def send_option_list(
        self,
        to: str,
        body: str,
        products: list[Any],
        reply_to_message_id: str | None = None,
    ) -> dict[str, Any] | None:
        if not self.is_configured:
            return None
        rows = [
            {
                "id": f"option_{index}",
                "title": f"Option {index}",
                "description": str(product.name)[:72],
            }
            for index, product in enumerate(products[:5], start=1)
        ]
        payload: dict[str, Any] = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to,
            "type": "interactive",
            "interactive": {
                "type": "list",
                "body": {"text": body[:1024]},
                "action": {
                    "button": "Choose product",
                    "sections": [{"title": "Available options", "rows": rows}],
                },
            },
        }
        if reply_to_message_id:
            payload["context"] = {"message_id": reply_to_message_id}
        return await self._send_message_payload(payload)

    async def _send_message_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        url = f"{settings.whatsapp_graph_api_base_url.rstrip('/')}/{self.graph_api_version}/{self.phone_number_id}/messages"
        headers = {"Authorization": f"Bearer {self.access_token}", "Content-Type": "application/json"}
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.post(url, json=payload, headers=headers)
            try:
                response.raise_for_status()
            except httpx.HTTPStatusError:
                logger.error("WhatsApp interactive send failed: %s", response.text)
                raise
            return response.json()

    async def send_image(
        self,
        to: str,
        image_url: str,
        caption: str | None = None,
        reply_to_message_id: str | None = None,
    ) -> dict[str, Any] | None:
        if not self.is_configured:
            logger.warning("WhatsApp image send skipped because access token or phone number id is missing")
            return None

        local_path = self._local_product_image(image_url)
        image_reference = {"link": image_url}
        if local_path:
            image_reference = {"id": await self._upload_local_image(local_path)}
        elif "/mockups/" in urlsplit(image_url).path:
            # Designer mockups are stored upside down (the WebGL designer flips
            # them on load); send a corrected copy, never the raw file.
            try:
                image_reference = {"id": await self._upload_remote_image(image_url, flip=True)}
            except (httpx.HTTPError, OSError, ValueError, RuntimeError):
                logger.warning("Could not prepare a designer mockup for WhatsApp; skipping that photo")
                return {"skipped": True}
        elif urlsplit(image_url).path.lower().endswith(".webp"):
            try:
                image_reference = {"id": await self._upload_remote_image(image_url)}
            except (httpx.HTTPError, OSError, ValueError):
                logger.warning("Could not convert remote WebP for WhatsApp; using public link")
        return await self._send_image_reference(to, image_reference, caption, reply_to_message_id)

    async def send_image_bytes(
        self, to: str, content: bytes, caption: str | None = None, reply_to_message_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Send a picture we made ourselves (it has no public address)."""
        if not self.is_configured:
            logger.warning("WhatsApp image send skipped because access token or phone number id is missing")
            return None
        reference = {"id": await self._upload_image_bytes(content, "preview")}
        return await self._send_image_reference(to, reference, caption, reply_to_message_id)

    async def _send_image_reference(
        self, to: str, image_reference: dict[str, str], caption: str | None, reply_to_message_id: str | None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to,
            "type": "image",
            "image": image_reference,
        }
        if caption:
            payload["image"]["caption"] = caption[:1024]
        if reply_to_message_id:
            payload["context"] = {"message_id": reply_to_message_id}

        url = f"{settings.whatsapp_graph_api_base_url.rstrip('/')}/{self.graph_api_version}/{self.phone_number_id}/messages"
        headers = {"Authorization": f"Bearer {self.access_token}", "Content-Type": "application/json"}
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.post(url, json=payload, headers=headers)
            try:
                response.raise_for_status()
            except httpx.HTTPStatusError:
                logger.error("WhatsApp image send failed: %s", response.text)
                raise
            return response.json()

    def _local_product_image(self, image_url: str) -> Path | None:
        path = unquote(urlsplit(image_url).path).replace("\\", "/")
        marker = "/api/outputs/" if "/api/outputs/" in path else "/outputs/" if "/outputs/" in path else None
        if not marker:
            return None
        relative = path.split(marker, 1)[1]
        root = (
            Path(settings.ecommerce_outputs_path).resolve()
            if settings.ecommerce_outputs_path
            else (Path(__file__).resolve().parents[3] / "outputs").resolve()
        )
        candidate = (root / relative).resolve()
        if not candidate.is_relative_to(root) or not candidate.is_file():
            return None
        return candidate

    async def _upload_local_image(self, path: Path) -> str:
        """Convert catalogue formats to JPEG and upload them to Meta before sending."""
        return await self._upload_image_bytes(path.read_bytes(), path.stem)

    async def _upload_remote_image(self, image_url: str, flip: bool = False) -> str:
        content, _, final_url = await fetch_remote_image(image_url)
        return await self._upload_image_bytes(content, Path(urlsplit(final_url).path).stem, flip=flip)

    async def _upload_image_bytes(self, source_bytes: bytes, filename: str, flip: bool = False) -> str:
        with Image.open(io.BytesIO(source_bytes)) as source:
            image = ImageOps.exif_transpose(source)
            if flip:
                image = ImageOps.flip(image)  # vertical flip, matching the designer
            if image.mode in {"RGBA", "LA"}:
                background = Image.new("RGB", image.size, "white")
                background.paste(image.convert("RGBA"), mask=image.convert("RGBA").getchannel("A"))
                image = background
            else:
                image = image.convert("RGB")
            image.thumbnail((4096, 4096))
            output = io.BytesIO()
            image.save(output, format="JPEG", quality=90, optimize=True)

        url = f"{settings.whatsapp_graph_api_base_url.rstrip('/')}/{self.graph_api_version}/{self.phone_number_id}/media"
        headers = {"Authorization": f"Bearer {self.access_token}"}
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post(
                url,
                headers=headers,
                data={"messaging_product": "whatsapp", "type": "image/jpeg"},
                files={"file": (filename + ".jpg", output.getvalue(), "image/jpeg")},
            )
            if response.is_error:
                logger.error("WhatsApp media upload failed: HTTP %s", response.status_code)
            response.raise_for_status()
            media_id = response.json().get("id")
            if not media_id:
                raise RuntimeError("WhatsApp media upload did not return a media id")
            return str(media_id)

    @staticmethod
    async def _get_media_with_retry(client, url, headers):
        for attempt in range(2):
            try:
                response = await client.get(url, headers=headers)
            except httpx.TransportError:
                if attempt:
                    raise
            else:
                if response.status_code not in {429, 500, 502, 503, 504} or attempt:
                    return response
            await asyncio.sleep(0.5)

    async def get_media_as_base64(self, media_id: str, fallback_mime_type: str | None = None) -> dict[str, str] | None:
        if not self.access_token:
            logger.warning("WhatsApp media download skipped because access token is missing")
            return None

        headers = {"Authorization": f"Bearer {self.access_token}"}
        metadata_url = f"{settings.whatsapp_graph_api_base_url.rstrip('/')}/{self.graph_api_version}/{media_id}"
        # Meta media URLs may redirect to a short-lived CDN URL.
        async with httpx.AsyncClient(timeout=10, follow_redirects=True) as client:
            metadata_response = await self._get_media_with_retry(client, metadata_url, headers)
            try:
                metadata_response.raise_for_status()
            except httpx.HTTPStatusError:
                logger.error("WhatsApp media metadata fetch failed: HTTP %s", metadata_response.status_code)
                raise

            metadata = metadata_response.json()
            media_url = metadata.get("url")
            if not media_url:
                logger.warning("WhatsApp media metadata did not include a download URL")
                return None

            media_response = await self._get_media_with_retry(client, media_url, headers)
            try:
                media_response.raise_for_status()
            except httpx.HTTPStatusError:
                logger.error("WhatsApp media download failed: HTTP %s", media_response.status_code)
                raise

        mime_type = fallback_mime_type or metadata.get("mime_type") or media_response.headers.get("content-type") or "image/jpeg"
        if not mime_type.lower().startswith("image/"):
            logger.warning("WhatsApp media %s is not an image (%s)", media_id, mime_type)
            return None
        return {
            "image_data": base64.b64encode(media_response.content).decode("ascii"),
            "mime_type": mime_type.split(";")[0],
        }


class WhatsAppService:
    def __init__(self, database):
        self.deliveries = database.whatsapp_deliveries
        self.outbound_context = database.whatsapp_outbound_context
        self.ecommerce_database = get_ecommerce_database()
        self.business_repository = BusinessRepository(database)
        self.conversation_repository = ConversationRepository(database)
        self.sales_agent = SalesAgent(
            business_repository=self.business_repository,
            conversation_repository=self.conversation_repository,
            message_repository=MessageRepository(database),
            product_tools=ProductTools(EcommerceProductRepository(self.ecommerce_database)),
            commerce=WhatsAppCommerce(self.ecommerce_database),
            # Store policies, orders and offers for the tool-calling agent.
            knowledge_db=self.ecommerce_database,
        )
        self.message_repository = MessageRepository(database)
        self.client = WhatsAppClient()
        self.design_preview = design_preview.DesignPreview(
            database.whatsapp_admin_media, EcommerceProductRepository(self.ecommerce_database),
            self.conversation_repository, self.message_repository,
        )

    def verify_webhook(self, mode: str | None, token: str | None, challenge: str | None) -> str:
        if mode == "subscribe" and token and token == settings.whatsapp_verify_token and challenge is not None:
            return challenge
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="WhatsApp webhook verification failed")

    async def handle_webhook(self, payload: dict[str, Any]) -> dict[str, Any]:
        if payload.get("object") != "whatsapp_business_account":
            return {"status": "ignored"}

        business = await self._load_business()
        if business is None:
            return {"status": "configuration_error", "processed": 0}

        processed = 0
        for entry in payload.get("entry", []):
            for change in entry.get("changes", []):
                value = change.get("value", {})
                metadata = value.get("metadata", {})
                phone_number_id = metadata.get("phone_number_id")
                if settings.whatsapp_phone_number_id and phone_number_id != settings.whatsapp_phone_number_id:
                    logger.info("Ignoring WhatsApp webhook for phone_number_id %s", phone_number_id)
                    continue

                contacts_by_wa_id = {
                    contact.get("wa_id"): contact.get("profile", {}).get("name")
                    for contact in value.get("contacts", [])
                    if contact.get("wa_id")
                }

                for message in value.get("messages", []):
                    from_phone = message.get("from")
                    if not from_phone:
                        continue

                    whatsapp_message_id = message.get("id")
                    if whatsapp_message_id and await self._message_already_processed(whatsapp_message_id):
                        logger.info("Skipping duplicate WhatsApp message %s", whatsapp_message_id)
                        continue
                    if whatsapp_message_id:
                        await self.deliveries.update_one(
                            {"_id": whatsapp_message_id},
                            {
                                "$set": {"updated_at": datetime.now(timezone.utc)},
                                "$setOnInsert": {
                                    "business_id": business["_id"],
                                    "inbound_messages": 1,
                                    "outbound_messages": 0,
                                    "created_at": datetime.now(timezone.utc),
                                },
                            },
                            upsert=True,
                        )

                    # Every genuine inbound message opens/refreshes Meta's 24-hour
                    # customer-service window for built-in transactional text.
                    account = hashlib.sha256(f"{business['_id']}:{from_phone}".encode()).hexdigest()
                    await self.ecommerce_database.whatsapp_order_subscriptions.update_one(
                        {"_id": account, "active": True},
                        {
                            "$set": {
                                "customer_window_expires_at": datetime.now(timezone.utc) + timedelta(hours=24),
                                "updatedAt": datetime.now(timezone.utc),
                            }
                        },
                    )

                    if await self._rate_limited(from_phone):
                        notice = "You are sending messages too quickly. Please wait a minute and try again."
                        sent = await self.client.send_text(from_phone, notice)
                        await self._record_notice(from_phone, notice, sent, "rate_limited")
                        if whatsapp_message_id:
                            await self.deliveries.update_one(
                                {"_id": whatsapp_message_id},
                                {"$set": {"complete": True, "rate_limited": True}, "$inc": {"outbound_messages": 1}},
                                upsert=True,
                            )
                        processed += 1
                        continue

                    text = self._message_text(message)
                    if not text:
                        logger.info("Ignoring unsupported WhatsApp message type %s", message.get("type"))
                        continue

                    # Here, not in a chat flow, so STOP works whichever engine replies.
                    if is_opt_out(text):
                        await record_opt_out(self.conversation_repository.collection.database, business["_id"], from_phone)

                    try:
                        quoted_message_id = str((message.get("context") or {}).get("id") or "") or None
                        quoted_product_id = await self._quoted_product_id(quoted_message_id, from_phone)
                        cached = await self.deliveries.find_one({"_id": whatsapp_message_id})
                        if cached and cached.get("response"):
                            await self._deliver(from_phone, whatsapp_message_id, AiChatResponse.model_validate(cached["response"]))
                            processed += 1
                            continue
                        if await self._store_handoff_message_if_needed(
                            business=business,
                            from_phone=from_phone,
                            customer_name=contacts_by_wa_id.get(from_phone),
                            text=text,
                            message=message,
                        ):
                            processed += 1
                            continue

                        await self._show_typing(whatsapp_message_id)
                        image_ack = None
                        ack_text = (
                            design_preview.ACK_TEXT
                            if design_preview.design_preview_enabled(from_phone) and design_preview.is_preview_request(text, True)
                            else IMAGE_ACK_TEXT
                        )
                        if message.get("type") == "image":
                            image_ack = await self._acknowledge_image(from_phone, whatsapp_message_id, ack_text)
                        try:
                            ai_response = await asyncio.wait_for(self._process_inbound_chat(
                                business=business,
                                message=message,
                                text=text,
                                from_phone=from_phone,
                                customer_name=contacts_by_wa_id.get(from_phone),
                                quoted_message_id=quoted_message_id,
                                quoted_product_id=quoted_product_id,
                                referral=ad_referral(message),
                            ), timeout=165 if message.get("type") == "image" else None)
                        except Exception as exc:
                            if message.get("type") != "image":
                                raise
                            # Log code locations, not exception text which may include
                            # customer data, signed media URLs or provider credentials.
                            frames = traceback.extract_tb(exc.__traceback__)[-6:]
                            locations = " -> ".join(f"{frame.name}:{frame.lineno}" for frame in frames)
                            logger.warning("WhatsApp image processing failed (%s) at %s", type(exc).__name__, locations)
                            failure_details = {"processing_error_location": locations}
                            if isinstance(exc, httpx.HTTPStatusError):
                                failure_details["processing_http_status"] = exc.response.status_code
                                logger.warning("WhatsApp image request failed with HTTP %s", exc.response.status_code)
                            await self.deliveries.update_one(
                                {"_id": whatsapp_message_id}, {"$set": failure_details}, upsert=True,
                            )
                            await self._record_notice(from_phone, ack_text, image_ack, "photo_received")
                            await self._send_image_failure(from_phone, whatsapp_message_id, type(exc).__name__)
                            processed += 1
                            continue
                        # Recorded now, once the customer's photo is in the chat to sit after.
                        await self._record_notice(
                            from_phone, ack_text, image_ack, "photo_received",
                            after_whatsapp_message_id=whatsapp_message_id,
                        )
                        await self.deliveries.update_one({"_id": whatsapp_message_id}, {"$set": {"response": ai_response.model_dump(mode="json")}}, upsert=True)
                        await self._deliver(from_phone, whatsapp_message_id, ai_response)
                        processed += 1
                    except Exception as exc:
                        # Never leave a customer message without an outcome.
                        # Image failures have a specialized path above; text
                        # failures receive a safe retry/handoff response and
                        # are marked complete so the queue cannot loop forever.
                        logger.exception("WhatsApp message processing failed (%s)", type(exc).__name__)
                        fallback = (
                            "I couldn't process that request right now. Please send it again, or reply "
                            "'human' and our store team will help you."
                        )
                        try:
                            sent = await self.client.send_text(from_phone, fallback, whatsapp_message_id)
                            await self._record_notice(
                                from_phone, fallback, sent, "processing_failed",
                                after_whatsapp_message_id=whatsapp_message_id,
                            )
                            await self.deliveries.update_one(
                                {"_id": whatsapp_message_id},
                                {
                                    "$set": {
                                        "complete": True,
                                        "text_sent": bool(sent),
                                        "processing_error": type(exc).__name__,
                                    },
                                    "$inc": {"outbound_messages": 1 if sent else 0},
                                },
                                upsert=True,
                            )
                            processed += 1
                        except Exception as fallback_exc:
                            logger.error(
                                "WhatsApp fallback reply failed (%s)",
                                type(fallback_exc).__name__,
                            )
                        continue

        return {"status": "ok", "processed": processed}

    async def _show_typing(self, message_id: str | None) -> None:
        # Purely cosmetic: a failure here must never delay or block the reply.
        if not message_id:
            return
        try:
            await asyncio.wait_for(self.client.send_typing_indicator(message_id), timeout=3)
        except Exception as exc:
            logger.info("WhatsApp typing indicator skipped (%s)", type(exc).__name__)

    def _history_database(self):
        """The chat database, or None in tests that build the service bare."""
        repository = getattr(self, "message_repository", None)
        return getattr(getattr(repository, "collection", None), "database", None)

    async def _record_notice(self, to: str, text: str, sent, notice: str, **kwargs) -> None:
        await record_outbound_notice(self._history_database(), to, text, sent, notice, **kwargs)

    async def _acknowledge_image(self, to: str, message_id: str, text: str = IMAGE_ACK_TEXT) -> dict | None:
        """Send the photo acknowledgement once; returns what was sent, or None if it went earlier."""
        delivery = await self.deliveries.find_one({"_id": message_id}) or {}
        if delivery.get("image_ack_sent"):
            return None
        sent = await self.client.send_text(to, text, message_id)
        if not sent:
            raise RuntimeError("WhatsApp sender is not configured")
        await self.deliveries.update_one(
            {"_id": message_id}, {"$set": {"image_ack_sent": True}, "$inc": {"outbound_messages": 1}}, upsert=True,
        )
        return sent

    async def _send_image_failure(self, to: str, message_id: str, error_type: str) -> None:
        sent = await self.client.send_text(to, IMAGE_FAILURE_TEXT, message_id)
        if not sent:
            raise RuntimeError("WhatsApp sender is not configured")
        await self._record_notice(to, IMAGE_FAILURE_TEXT, sent, "photo_check_failed")
        await self.deliveries.update_one(
            {"_id": message_id},
            {"$set": {"complete": True, "text_sent": True, "processing_error": error_type}, "$inc": {"outbound_messages": 1}},
            upsert=True,
        )

    async def _process_inbound_chat(
        self, *, business, message, text, from_phone, customer_name,
        quoted_message_id, quoted_product_id, referral=None,
    ):
        if message.get("type") == "image":
            await self.deliveries.update_one(
                {"_id": message.get("id")}, {"$set": {"processing_stage": "media_download"}}, upsert=True,
            )
        # Metadata lookup and binary download are separate requests, each with
        # one transient retry. Do not cancel a valid download after 20 seconds.
        image_payload = await asyncio.wait_for(self._message_image_payload(message), timeout=45)
        if message.get("type") == "image" and not image_payload:
            # Do not silently turn a failed photo download into a text enquiry.
            raise RuntimeError("WhatsApp image media unavailable")
        if image_payload:
            await self.deliveries.update_one(
                {"_id": message.get("id")}, {"$set": {"processing_stage": "image_agent"}}, upsert=True,
            )
        admin_media_id = await self._store_admin_media(business, message, image_payload)
        # The tool-calling agent answers text when enabled for this customer;
        # photos keep the existing image-search flow.
        web_agent = WebAgent(self.sales_agent) if whatsapp_tools_enabled(from_phone) and not image_payload else None
        if referral:
            referral = await self._resolve_ad_product(business, referral)
            # A reply to one of our photos is more specific than the ad.
            if referral.get("product_id") and not quoted_product_id:
                quoted_product_id = referral["product_id"]
        return await self.sales_agent.handle_external_chat(
            business=business,
            message=text,
            channel="whatsapp",
            external_customer_ref=from_phone,
            customer_name=customer_name,
            image_data=image_payload.get("image_data") if image_payload else None,
            image_mime_type=image_payload.get("mime_type") if image_payload else None,
            inbound_metadata={
                "whatsapp_message_id": message.get("id"),
                "whatsapp_timestamp": message.get("timestamp"),
                "whatsapp_type": message.get("type"),
                "whatsapp_media_id": self._message_media_id(message),
                "whatsapp_media_mime_type": image_payload.get("mime_type") if image_payload else None,
                "admin_media_id": admin_media_id,
                "whatsapp_quoted_message_id": quoted_message_id,
                "whatsapp_quoted_product_id": quoted_product_id,
                **({"whatsapp_ad_referral": referral} if referral else {}),
            },
            quoted_product_id=quoted_product_id,
            web_agent=web_agent,
            ad_referral=referral,
            **({"design_preview": self.design_preview} if design_preview.design_preview_enabled(from_phone) else {}),
        )

    async def _resolve_ad_product(self, business: dict, referral: dict) -> dict:
        """Add the advertised product's id and name when the ad links to the store."""
        product_ref = store_product_ref(referral, settings.ecommerce_storefront_url)
        if not product_ref:
            return referral
        try:
            product = await self.sales_agent.product_tools.get_product_details(
                str(business["_id"]), product_ref["ref"],
                product_ref["category"] or None, product_ref["subcategory"] or None,
            )
        except Exception as exc:
            logger.warning("Ad product lookup failed (%s)", type(exc).__name__)
            return referral
        if product is None:
            logger.info("Ad links to a store product that could not be found")
            return referral
        return {**referral, "product_id": str(product.id), "product_name": product.name}

    async def _rate_limited(self, from_phone: str) -> bool:
        now = datetime.now(timezone.utc)
        bucket = now.strftime("%Y%m%d%H%M")
        key = hashlib.sha256(f"{from_phone}:{bucket}".encode()).hexdigest()
        database = self.deliveries.database
        record = await database.whatsapp_rate_limits.find_one_and_update(
            {"_id": key},
            {
                "$inc": {"count": 1},
                "$setOnInsert": {"created_at": now, "expires_at": now + timedelta(minutes=2)},
            },
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        return int(record.get("count") or 0) > settings.whatsapp_messages_per_minute

    async def _store_handoff_message_if_needed(
        self,
        business: dict,
        from_phone: str,
        customer_name: str | None,
        text: str,
        message: dict[str, Any],
    ) -> bool:
        conversation = await self.conversation_repository.find_by_external_customer_ref(
            business_id=str(business["_id"]),
            channel="whatsapp",
            external_customer_ref=from_phone,
        )
        if conversation is None or conversation.get("status") != "handoff":
            return False

        # The AI pauses only while a teammate owns the chat (claimed it, paused
        # the AI, or replied from the dashboard). A request nobody has picked up
        # yet must not silence the assistant: it keeps answering, and the alert
        # stays open on the dashboard. A takeover with no team reply for
        # WHATSAPP_HANDOFF_IDLE_HOURS ends by itself.
        alerts = self.conversation_repository.collection.database.whatsapp_handoff_alerts
        assigned_alert = await alerts.find_one({"conversation_id": conversation["_id"], "status": "assigned"})
        now = datetime.now(timezone.utc)
        if assigned_alert is not None:
            team_times = [value for value in (assigned_alert.get("last_human_reply_at"), assigned_alert.get("assigned_at"))
                          if isinstance(value, datetime)]
            if not team_times and isinstance(assigned_alert.get("created_at"), datetime):
                team_times = [assigned_alert["created_at"]]
            last_team_activity = max((value.replace(tzinfo=value.tzinfo or timezone.utc) for value in team_times), default=now)
            if now - last_team_activity > timedelta(hours=settings.whatsapp_handoff_idle_hours):
                await alerts.update_one(
                    {"_id": assigned_alert["_id"]},
                    {"$set": {"status": "resumed", "auto_resumed": True, "resolved_at": now, "updated_at": now}},
                )
                await self.conversation_repository.collection.update_one(
                    {"_id": conversation["_id"]}, {"$set": {"handoff_status": "resumed", "handoff_resolved_at": now}},
                )
                logger.info("Resuming AI for WhatsApp conversation %s after the team went quiet", conversation.get("_id"))
                assigned_alert = None
        if assigned_alert is None:
            await self.conversation_repository.collection.update_one(
                {"_id": conversation["_id"], "business_id": business["_id"]},
                {
                    "$set": {"status": "open", "updated_at": datetime.now(timezone.utc)},
                    "$unset": {
                        "conversation_state.handoff_requested": "",
                        "conversation_state.handoff_context": "",
                        "handoff_reason": "",
                        "handoff_summary": "",
                        "handoff_urgency": "",
                        "handoff_requested_at": "",
                    },
                },
            )
            logger.info(
                "Resuming AI for WhatsApp conversation %s; handoff is not assigned",
                conversation.get("_id"),
            )
            return False

        await self.message_repository.create_message(
            business_id=str(business["_id"]),
            conversation_id=str(conversation["_id"]),
            customer_id=str(conversation["customer_id"]) if conversation.get("customer_id") else None,
            payload={
                "sender": "customer",
                "content": text,
                "message_type": "image" if message.get("type") == "image" else "text",
                "metadata": {
                    "whatsapp_message_id": message.get("id"),
                    "whatsapp_timestamp": message.get("timestamp"),
                    "whatsapp_type": message.get("type"),
                    "whatsapp_media_id": self._message_media_id(message),
                    "admin_media_id": await self._store_admin_media_for_handoff(business, message),
                    "handoff_paused_ai": True,
                },
            },
        )
        await self.conversation_repository.touch_last_message(str(conversation["_id"]), str(business["_id"]))
        if customer_name and not conversation.get("customer_name"):
            await self.conversation_repository.collection.update_one(
                {"_id": conversation["_id"], "business_id": business["_id"]},
                {"$set": {"customer_name": customer_name}},
            )
        if not assigned_alert.get("customer_ack_sent"):
            # One note per takeover, so the customer knows a person has it.
            ack = "Thanks, our team has your message and will reply here shortly."
            try:
                if await self.client.send_text(from_phone, ack, message.get("id")):
                    await alerts.update_one({"_id": assigned_alert["_id"]}, {"$set": {"customer_ack_sent": True}})
                    await self.message_repository.create_message(
                        business_id=str(business["_id"]), conversation_id=str(conversation["_id"]),
                        customer_id=str(conversation["customer_id"]) if conversation.get("customer_id") else None,
                        payload={"sender": "ai", "content": ack, "message_type": "text", "metadata": {"handoff_ack": True}},
                    )
            except httpx.HTTPError:
                logger.warning("WhatsApp handoff acknowledgement failed")
        await alerts.update_one({"_id": assigned_alert["_id"]}, {"$set": {"last_customer_message_at": now, "updated_at": now}})
        logger.info("Stored WhatsApp message %s without AI reply because conversation is in handoff", message.get("id"))
        return True

    async def _store_admin_media_for_handoff(self, business: dict, message: dict[str, Any]) -> str | None:
        if message.get("type") != "image":
            return None
        try:
            payload = await self._message_image_payload(message)
            return await self._store_admin_media(business, message, payload)
        except Exception as exc:
            logger.warning("Could not retain handoff image for admin inbox: %s", exc.__class__.__name__)
            return None

    async def _store_admin_media(
        self,
        business: dict,
        message: dict[str, Any],
        image_payload: dict[str, str] | None,
    ) -> str | None:
        if not image_payload or not image_payload.get("image_data"):
            return None
        media_id = str(message.get("id") or self._message_media_id(message) or "").strip()
        if not media_id:
            return None
        try:
            raw = base64.b64decode(image_payload["image_data"], validate=True)
            if not raw:
                return None
            now = datetime.now(timezone.utc)
            await self.deliveries.database.whatsapp_admin_media.update_one(
                {"_id": media_id},
                {
                    "$set": {
                        "business_id": business["_id"],
                        "content_type": image_payload.get("mime_type") or "image/jpeg",
                        "data": raw,
                        "updated_at": now,
                        "expires_at": now + timedelta(days=180),
                    },
                    "$setOnInsert": {"created_at": now},
                },
                upsert=True,
            )
            return media_id
        except (ValueError, TypeError) as exc:
            logger.warning("Could not retain image for admin inbox: %s", exc.__class__.__name__)
            return None

    def _business_object_id(self):
        return parse_object_id(settings.whatsapp_business_id)

    async def _load_business(self) -> dict | None:
        if not settings.whatsapp_business_id:
            logger.error("WHATSAPP_BUSINESS_ID is required to process inbound WhatsApp messages")
            return None
        try:
            business_id = self._business_object_id()
        except HTTPException:
            logger.error("WHATSAPP_BUSINESS_ID must be the app Mongo business id, not the Meta WhatsApp Business Account ID")
            return None

        business = await self.business_repository.collection.find_one({"_id": business_id})
        if business is None:
            logger.error("Configured WhatsApp business was not found for WHATSAPP_BUSINESS_ID=%s", settings.whatsapp_business_id)
            return None
        return business

    async def _message_already_processed(self, whatsapp_message_id: str) -> bool:
        if not settings.whatsapp_business_id:
            return False
        existing = await self.deliveries.find_one({"_id": whatsapp_message_id, "complete": True})
        return existing is not None

    async def _deliver(self, to, message_id, response):
        delivery = await self.deliveries.find_one({"_id": message_id}) or {}
        if not delivery.get("text_sent"):
            sent, outbound_kind = await self._send_primary_response(to, message_id, response)
            if not sent:
                raise RuntimeError("WhatsApp sender is not configured")
            await self._remember_outbound_context(
                sent,
                to,
                self._product_ids_mentioned(response),
                outbound_kind,
            )
            await self._link_outbound_message(sent, response, outbound_kind)
            await self.deliveries.update_one(
                {"_id": message_id},
                {"$set": {"text_sent": True}, "$inc": {"outbound_messages": 1}},
            )
        mode = response.ai_message.metadata.get("media_mode", "recommendations")
        if mode != "none":
            await self._send_recommended_product_images(
                to, response.recommended_products, gallery=mode == "gallery", delivery_id=message_id,
                chat_message_id=getattr(response.ai_message, "id", None),
            )
        previews = response.ai_message.metadata.get("design_previews") or []
        if previews:
            await self._send_design_previews(
                to, previews, delivery_id=message_id, chat_message_id=getattr(response.ai_message, "id", None),
            )
        await self.deliveries.update_one({"_id": message_id}, {"$set": {"complete": True}})

    @staticmethod
    def _interactive_plan(response) -> tuple[str, list[str]]:
        """How the AI reply goes out: plain text, reply buttons, or a list, and
        the choices the customer sees. Shared by sending and the inbox copy."""
        body = response.ai_message.content
        products = response.recommended_products
        state = response.conversation.conversation_state or {}
        if len(body) > 1024:
            return "text", []
        choosing = re.search(r"\b(?:option|choose|which one|reply with)\b", body.lower())
        if state.get("purchase") and re.search(r"\b(?:would you like me to add|add it to your cart|confirm)\b", body.lower()):
            return "buttons", ["Yes, add it", "Change sizes", "No"]
        if choosing and 2 <= len(products) <= 3:
            return "buttons", [f"Option {index}" for index in range(1, len(products) + 1)]
        if choosing and 4 <= len(products) <= 5:
            return "list", [f"Option {index} · {product.name}" for index, product in enumerate(products[:5], start=1)]
        if response.ai_message.metadata.get("offer_human"):
            return "buttons", ["Talk to a person"]
        return "text", []

    async def _send_primary_response(self, to: str, message_id: str, response) -> tuple[dict | None, str]:
        body = response.ai_message.content
        preview = response.ai_message.metadata.get("design_preview")
        if preview:
            sent, body = await self._send_design_preview(to, message_id, response, preview)
            return (sent, "design_preview") if sent else (await self.client.send_text(to, body, message_id), "text")
        kind, choices = self._interactive_plan(response)
        try:
            if kind == "buttons":
                return await self.client.send_reply_buttons(to, body, choices, message_id), "buttons"
            if kind == "list":
                return await self.client.send_option_list(to, body, response.recommended_products, message_id), "list"
        except httpx.HTTPStatusError:
            logger.warning("Interactive WhatsApp reply failed; falling back to text")
        return await self.client.send_text(to, body, message_id), "text"

    async def _send_design_preview(self, to: str, message_id: str, response, preview: dict) -> tuple[dict | None, str]:
        """Send the preview with the reply as its caption. If the picture can't be
        sent, returns the text to send instead, and the inbox copy says the same."""
        try:
            media = await self.deliveries.database.whatsapp_admin_media.find_one({"_id": preview["media_id"]})
            sent = await self.client.send_image_bytes(to, bytes(media["data"]), response.ai_message.content, message_id)
            if sent:
                return sent, response.ai_message.content
        except Exception as exc:
            logger.warning("WhatsApp design preview send failed (%s)", type(exc).__name__)
        try:
            await self.message_repository.collection.update_one(
                {"_id": parse_object_id(response.ai_message.id)},
                {"$set": {"content": preview["fallback"], "message_type": "text", "metadata.design_preview_failed": True}},
            )
        except Exception as exc:
            logger.warning("Could not correct the inbox copy of a failed preview (%s)", type(exc).__name__)
        return None, preview["fallback"]

    def _message_text(self, message: dict[str, Any]) -> str | None:
        message_type = message.get("type")
        if message_type == "text":
            return message.get("text", {}).get("body", "").strip()
        if message_type == "button":
            return message.get("button", {}).get("text", "").strip()
        if message_type == "interactive":
            interactive = message.get("interactive", {})
            if interactive.get("type") == "button_reply":
                reply = interactive.get("button_reply", {})
                reply_id = str(reply.get("id") or "")
                if reply_id == "confirm_cart":
                    return "yes confirm"
                if reply_id == "decline_cart":
                    return "no"
                if reply_id == "change_sizes":
                    return "show sizes"
                if reply_id == "talk_to_person":
                    return "Talk to a person"
                return reply.get("title", "").strip()
            if interactive.get("type") == "list_reply":
                return interactive.get("list_reply", {}).get("title", "").strip()
        if message_type == "image":
            return message.get("image", {}).get("caption", "").strip() or "Photo enquiry"
        return None

    async def _quoted_product_id(self, quoted_message_id: str | None, from_phone: str) -> str | None:
        if not quoted_message_id or not hasattr(self, "outbound_context"):
            return None
        record = await self.outbound_context.find_one({
            "_id": quoted_message_id,
            "recipient_hash": hashlib.sha256(from_phone.encode()).hexdigest(),
            "expires_at": {"$gt": datetime.now(timezone.utc)},
        })
        product_ids = record.get("product_ids", []) if record else []
        return str(product_ids[0]) if len(product_ids) == 1 else None

    def _product_ids_mentioned(self, response) -> list[str]:
        products = response.recommended_products
        if len(products) <= 1:
            return [str(product.id) for product in products]
        body = response.ai_message.content.lower()
        mentioned = []
        for product in products:
            name = str(product.name).lower()
            url = str((product.attributes or {}).get("product_url") or "").lower()
            if (name and name in body) or (url and url in body):
                mentioned.append(str(product.id))
        return mentioned if len(mentioned) == 1 else [str(product.id) for product in products]

    async def _link_outbound_message(self, sent: dict, response, kind: str = "text") -> None:
        """Save WhatsApp's ID on the AI's chat message so the inbox can show its
        delivery status, plus any buttons or list the customer was given."""
        if not hasattr(self, "message_repository"):
            return
        outbound_id = outbound_message_id(sent)
        chat_message_id = getattr(response.ai_message, "id", None)
        if not outbound_id or not chat_message_id:
            return
        # An empty photo list tells the inbox this reply's photos are recorded
        # (the ones sent next are pushed onto it), unlike older replies.
        fields = {"metadata.whatsapp_message_id": outbound_id, "metadata.whatsapp_images": []}
        if kind in {"buttons", "list"}:
            fields["metadata.whatsapp_interactive"] = {"type": kind, "choices": self._interactive_plan(response)[1]}
        try:
            await self.message_repository.collection.update_one(
                {"_id": parse_object_id(chat_message_id)},
                {"$set": fields},
            )
        except Exception as exc:
            # The customer already has the reply; only its ticks are missing.
            logger.warning("Could not link WhatsApp message to chat (%s)", type(exc).__name__)

    async def _remember_outbound_context(self, sent: dict, to: str, product_ids: list[str], kind: str) -> None:
        if not product_ids or not hasattr(self, "outbound_context"):
            return
        now = datetime.now(timezone.utc)
        for item in sent.get("messages", []):
            outbound_id = item.get("id")
            if outbound_id:
                await self.outbound_context.update_one(
                    {"_id": str(outbound_id)},
                    {"$set": {
                        "recipient_hash": hashlib.sha256(to.encode()).hexdigest(),
                        "product_ids": [str(value) for value in product_ids],
                        "kind": kind,
                        "created_at": now,
                        "expires_at": now + timedelta(days=30),
                    }},
                    upsert=True,
                )

    def _message_media_id(self, message: dict[str, Any]) -> str | None:
        message_type = message.get("type")
        media = message.get(message_type, {}) if message_type in {"image"} else {}
        media_id = media.get("id")
        return str(media_id) if media_id else None

    async def _message_image_payload(self, message: dict[str, Any]) -> dict[str, str] | None:
        if message.get("type") != "image":
            return None

        image = message.get("image", {})
        media_id = self._message_media_id(message)
        if not media_id:
            logger.warning("WhatsApp image message did not include a media id")
            return None

        try:
            return await self.client.get_media_as_base64(media_id, image.get("mime_type"))
        except Exception as exc:
            logger.warning("WhatsApp image media download failed: %s", exc.__class__.__name__)
            # Preserve the actual failure for the delivery record and retry/error
            # handling; returning None obscures authentication and download errors.
            raise

    async def _record_sent_image(self, chat_message_id, sent: dict, image_url: str, caption: str, product_id: str) -> None:
        """Add a product photo we sent to the AI reply, so the inbox shows it."""
        if not chat_message_id or not hasattr(self, "message_repository"):
            return
        try:
            await self.message_repository.collection.update_one(
                {"_id": parse_object_id(chat_message_id)},
                {"$push": {"metadata.whatsapp_images": {
                    "url": image_url,
                    "caption": caption,
                    "product_id": product_id,
                    "whatsapp_message_id": outbound_message_id(sent),
                }}},
            )
        except Exception as exc:
            logger.warning("Could not record WhatsApp product photo in the inbox (%s)", type(exc).__name__)

    async def _send_recommended_product_images(
        self, to: str, products: list[Any], gallery: bool = False, delivery_id=None, chat_message_id=None,
    ) -> None:
        sent = 0
        seen_image_urls = set()
        if delivery_id:
            previous = await self.deliveries.find_one({"_id": delivery_id}) or {}
            seen_image_urls.update(previous.get("sent_images", []))
        # Keyed per product: two products sharing a photo must both be sent,
        # or "Option N" captions stop matching the numbered list.
        for number, product in enumerate(products[:5], 1):
            urls = (getattr(product, "images", None) or [])[:6 if gallery else 1]
            for image_url in urls:
                image_key = f"{product.id}|{image_url}"
                if not self._is_public_image_url(image_url) or image_key in seen_image_urls:
                    continue
                try:
                    caption = self._product_image_caption(product)
                    if not gallery:
                        caption = f"Option {number}\n" + caption
                    sent_response = await self.client.send_image(to, image_url, caption)
                    if not sent_response:
                        raise RuntimeError("WhatsApp sender is not configured")
                    if sent_response.get("skipped"):  # better no photo than an upside-down one
                        continue
                    await self._remember_outbound_context(sent_response, to, [str(product.id)], "product_image")
                    await self._record_sent_image(chat_message_id, sent_response, image_url, caption, str(product.id))
                    if delivery_id:
                        await self.deliveries.update_one(
                            {"_id": delivery_id},
                            {"$addToSet": {"sent_images": image_key}, "$inc": {"outbound_messages": 1}},
                        )
                    sent += 1
                    seen_image_urls.add(image_key)
                except Exception as exc:
                    logger.warning("WhatsApp product image send failed: %s", exc.__class__.__name__)
                    if delivery_id:
                        raise
            if gallery:
                break

    async def _send_design_previews(self, to: str, previews: list[dict], delivery_id=None, chat_message_id=None) -> None:
        """Send a few design-library samples as photos, each with its designer link.
        A sample that fails is skipped: the reply's links already cover the library."""
        sent_keys = set()
        if delivery_id:
            previous = await self.deliveries.find_one({"_id": delivery_id}) or {}
            sent_keys.update(previous.get("sent_images", []))
        for preview in previews[:WHATSAPP_DESIGN_PHOTOS]:
            stored = str(preview.get("image") or "")
            image_url = EcommerceProductRepository._public_image_url(stored) if stored else None
            key = f"design|{stored}"
            if not self._is_public_image_url(image_url) or key in sent_keys:
                continue
            caption = "\n".join(line for line in (
                preview.get("name"),
                f"Collection: {preview['collection']}" if preview.get("collection") else None,
                f"Try it in the designer: {preview['url']}" if preview.get("url") else None,
            ) if line)
            try:
                sent = await self.client.send_image(to, image_url, caption)
                if not sent or sent.get("skipped"):
                    continue
                await self._record_sent_image(chat_message_id, sent, image_url, caption, None)
                if delivery_id:
                    await self.deliveries.update_one(
                        {"_id": delivery_id}, {"$addToSet": {"sent_images": key}, "$inc": {"outbound_messages": 1}},
                    )
                sent_keys.add(key)
            except Exception as exc:
                logger.warning("WhatsApp design sample send failed: %s", exc.__class__.__name__)

    def _product_image_caption(self, product: Any) -> str:
        price = product.sale_price if product.sale_price is not None else product.price
        price_text = f"{product.currency} {int(price)}"
        attributes = product.attributes or {}
        if attributes.get("source_type") == "customization":
            # The designer prices the blank garment per size; quote the lowest, as replies do.
            size_prices = [float(v["effective_price"]) for v in attributes.get("variants") or [] if v.get("effective_price")]
            if size_prices:
                price_text = f"From {product.currency} {int(min(size_prices))}"
        stock_text = "Available" if product.stock > 0 else "Out of stock"
        lines = [
            str(product.name),
            price_text,
            stock_text,
        ]

        details = []
        for key in ["color", "fabric", "material", "occasion", "size"]:
            value = product.attributes.get(key) if product.attributes else None
            if value:
                details.append(str(value))
        if details:
            lines.append(", ".join(details[:4]))

        lines.append("Reply with this product name or number for details.")
        if product.attributes.get("product_url"):
            lines.append(str(product.attributes["product_url"]))
        return "\n".join(lines)

    def _is_public_image_url(self, image_url: str | None) -> bool:
        return bool(image_url and image_url.lower().startswith(("http://", "https://")))
