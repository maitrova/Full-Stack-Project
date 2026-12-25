"""Click-to-WhatsApp ad context.

When a shopper taps a Meta ad, WhatsApp opens with a prefilled message such as
"Hello! Can I get more info on this?" and the first inbound message carries a
`referral` object describing the ad. Without it the agent can't know what
"this" means, so it is read here and turned into product context.
"""
from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlparse

_FIELDS = ("source_type", "source_id", "source_url", "headline", "body")
_URL_RE = re.compile(r"https?://[^\s<>\"')]+", re.IGNORECASE)


def ad_referral(message: dict[str, Any]) -> dict[str, str] | None:
    """The ad details from an inbound WhatsApp message, or None."""
    raw = message.get("referral")
    if not isinstance(raw, dict):
        return None
    referral = {}
    for key in _FIELDS:
        value = raw.get(key)
        if isinstance(value, str) and value.strip():
            limit = 1000 if key == "body" else 300
            referral[key] = value.strip()[:limit]
    return referral or None


def _host(value: str) -> str:
    host = (urlparse(value).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def store_product_ref(referral: dict[str, str], storefront_url: str | None) -> dict[str, str] | None:
    """A product reference from a store link in the ad, or None.

    Returns {"ref", "category", "subcategory"} suitable for a product lookup.
    The ad's own source_url is usually a Facebook/Instagram link, so the
    headline and body are searched for a store link as well.
    """
    store_host = _host(storefront_url or "")
    if not store_host:
        return None
    candidates = []
    for key in ("source_url", "body", "headline"):
        text = referral.get(key) or ""
        candidates.extend(_URL_RE.findall(text))
    for url in candidates:
        url = url.rstrip(".,;!?")
        if _host(url) != store_host:
            continue
        parts = [part for part in urlparse(url).path.split("/") if part]
        if len(parts) == 4 and parts[0] == "products":
            return {"ref": parts[3], "category": parts[1], "subcategory": parts[2]}
        if len(parts) == 3 and parts[0] == "products" and parts[2] == "customize":
            return {"ref": parts[1], "category": "", "subcategory": ""}
        if len(parts) == 2 and parts[0] in {"product", "readymade", "dropproducts"}:
            return {"ref": parts[1], "category": "", "subcategory": ""}
    return None
