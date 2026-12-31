import asyncio
from datetime import datetime, timezone
import html
import logging
import math
from typing import Any
import re
from urllib.parse import urljoin, urlsplit

from motor.motor_asyncio import AsyncIOMotorDatabase

from app.config.settings import settings
from app.utils.object_id import parse_object_id
from app.services.product_taxonomy import infer_canonical_attributes

logger = logging.getLogger(__name__)


class EcommerceProductRepository:
    """Read-only adapter for the MERN store's live ReadymadeProduct catalogue."""

    def __init__(self, database: AsyncIOMotorDatabase):
        self.database = database
        self.collection = database.readymadeproducts
        self.drop_collection = database.dropproducts
        self.customization_collection = database.products

    @staticmethod
    def _clean_description(value: Any) -> str | None:
        if value is None:
            return None
        cleaned = re.sub(
            r"<(script|style)\b[^>]*>.*?</\1>", " ", str(value), flags=re.IGNORECASE | re.DOTALL,
        )
        cleaned = re.sub(r"<[^>]+>", " ", cleaned)
        cleaned = re.sub(r"\s+", " ", html.unescape(cleaned)).strip()
        return cleaned[:2000] or None

    async def search_products(self, business_id: str, filters: dict, limit: int = 5) -> list[dict]:
        products = await self._load_catalogue(business_id)
        products = await self._attach_search_attributes(products)
        matches = [product for product in products if self._matches(product, filters)]
        matches.sort(key=lambda item: (-item["stock"], self._display_price(item)))
        return self._deduplicate_products(matches)[:limit]

    async def search_semantic_products(
        self,
        business_id: str,
        filters: dict,
        query: str,
        query_embedding: list[float],
        limit: int = 5,
    ) -> list[dict]:
        """Rank strictly filtered catalogue candidates by text meaning."""
        products = await self._load_catalogue(business_id)
        products = await self._attach_search_attributes(products)
        candidates = [product for product in products if self._matches(product, filters)]
        if not candidates:
            return []

        product_ids = [str(product.get("_id")) for product in candidates]
        indexed = await self.database.ai_product_search_index.find(
            {
                "product_id": {"$in": product_ids},
                "embedding_model": settings.gemini_embedding_model,
            },
            {"product_id": 1, "embedding": 1, "text_embedding": 1},
        ).to_list(length=len(product_ids))
        embeddings = {
            str(item.get("product_id")): item.get("text_embedding") or item.get("embedding")
            for item in indexed
            if item.get("product_id")
        }
        ranked = []
        for product in candidates:
            embedding = embeddings.get(str(product.get("_id")))
            semantic_score = self._cosine(query_embedding, embedding)
            lexical_score = self._term_overlap(query, self._searchable_text(product))
            score = semantic_score * 0.82 + lexical_score * 0.18
            if score >= settings.catalogue_semantic_min_score:
                enriched = dict(product)
                enriched["attributes"] = {
                    **product.get("attributes", {}),
                    "semantic_match_score": round(score, 4),
                }
                ranked.append((score, enriched))
        ranked.sort(key=lambda item: (-item[0], -int(item[1].get("stock") or 0), self._display_price(item[1])))
        return self._deduplicate_products([product for _, product in ranked[:limit]])

    async def _attach_search_attributes(self, products: list[dict]) -> list[dict]:
        """Merge derived metadata without changing the ecommerce product schema."""
        product_ids = [str(product.get("_id")) for product in products if product.get("_id")]
        if not product_ids:
            return products
        indexed = await self.database.ai_product_search_index.find(
            {"product_id": {"$in": product_ids}},
            {"product_id": 1, "search_attributes": 1},
        ).to_list(length=len(product_ids))
        by_id = {str(item.get("product_id")): item.get("search_attributes") or {} for item in indexed}
        enriched = []
        for product in products:
            attrs = by_id.get(str(product.get("_id")))
            if not attrs:
                enriched.append(product)
                continue
            enriched.append({
                **product,
                "attributes": {
                    **product.get("attributes", {}),
                    "search_attributes": attrs,
                },
            })
        return enriched

    async def search_ranked_products(
        self,
        business_id: str,
        filters: dict,
        image_analysis: dict,
        image_embedding: list[float] | None = None,
        limit: int = 5,
    ) -> list[dict]:
        """Hybrid image/metadata ranking with conservative relevance gates."""
        products = await self._load_catalogue(business_id)
        product_ids = [str(product["_id"]) for product in products]
        index_documents = await self.database.ai_product_search_index.find(
            {"product_id": {"$in": product_ids}, "embedding_model": settings.gemini_embedding_model},
            {"product_id": 1, "embedding": 1, "search_attributes": 1},
        ).to_list(length=len(product_ids)) if product_ids else []
        search_index = {str(item["product_id"]): item for item in index_documents}

        ranked: list[tuple[float, dict]] = []
        filtered_out = 0
        for product in products:
            indexed = search_index.get(str(product["_id"])) or {}
            searchable_product = {
                **product,
                "attributes": {
                    **product.get("attributes", {}),
                    "search_attributes": indexed.get("search_attributes") or {},
                },
            }
            # Explicit customer constraints are hard filters. Similarity must
            # never rescue a product with the wrong category, budget, size,
            # source, color, or exclusion status.
            if not self._matches(searchable_product, filters):
                filtered_out += 1
                continue
            score, components = self._hybrid_score(
                searchable_product,
                filters,
                image_analysis,
                image_embedding,
                indexed.get("embedding"),
            )
            category_score = components["category"]
            visual_score = components["visual"]
            # Avoid showing an unrelated product just because it is in stock.
            if category_score <= 0 and visual_score < 0.55:
                continue
            if score < 0.24:
                continue
            enriched = {**product, "attributes": {**product.get("attributes", {})}}
            enriched["attributes"]["search_attributes"] = indexed.get("search_attributes") or {}
            enriched["attributes"]["match_score"] = round(score, 4)
            enriched["attributes"]["match_components"] = components
            ranked.append((score, enriched))

        logger.debug(
            "Hybrid catalogue search filtered %s candidates before ranking; ranked=%s",
            filtered_out,
            len(ranked),
        )
        ranked.sort(key=lambda item: (-item[0], -item[1]["stock"], self._display_price(item[1])))
        results = self._deduplicate_products([product for _, product in ranked[:limit]])
        if len(results) > 1:
            top_score = float(results[0]["attributes"].get("match_score") or 0)
            next_score = float(results[1]["attributes"].get("match_score") or 0)
            top_visual = float(
                (results[0]["attributes"].get("match_components") or {}).get("visual") or 0
            )
            # When the uploaded image is visually much closer to one catalogue
            # item, return that exact item instead of confusing it with alternatives.
            if top_score >= 0.78 and top_visual >= 0.72 and top_score - next_score >= 0.08:
                return results[:1]
        return results

    def _hybrid_score(
        self,
        product: dict,
        filters: dict,
        analysis: dict,
        query_embedding: list[float] | None,
        product_embedding: list[float] | None,
    ) -> tuple[float, dict[str, float]]:
        searchable = self._searchable_text(product)
        requested_category = str(analysis.get("category") or analysis.get("product_type") or filters.get("category") or "")
        category_score = self._term_overlap(requested_category, searchable)
        name_text = " ".join(
            str(analysis.get(key) or "")
            for key in ["product_name_hint", "visible_text", "brand", "description"]
        )
        text_score = self._term_overlap(name_text, searchable)
        style_text = " ".join(
            str(analysis.get(key) or filters.get(key) or "")
            for key in ["color", "style", "pattern", "fabric", "material"]
        )
        style_score = self._term_overlap(style_text, searchable)
        visual_score = self._cosine(query_embedding, product_embedding)
        availability_score = 1.0 if int(product.get("stock") or 0) > 0 else 0.0
        price_score = 1.0
        price = self._display_price(product)
        if filters.get("min_price") is not None and price < float(filters["min_price"]):
            price_score = 0.0
        if filters.get("max_price") is not None and price > float(filters["max_price"]):
            price_score = 0.0
        requested_source = str((filters.get("attributes") or {}).get("catalog_type") or "").lower()
        source = str(product.get("attributes", {}).get("source_type") or "").lower()
        if requested_source and requested_source not in {source, f"{source} product"}:
            return 0.0, {"visual": visual_score, "category": 0.0, "text": 0.0, "style": 0.0, "availability": availability_score, "price": price_score}

        components = {
            "visual": round(visual_score, 4),
            "category": round(category_score, 4),
            "text": round(text_score, 4),
            "style": round(style_score, 4),
            "availability": availability_score,
            "price": price_score,
        }
        score = (
            visual_score * 0.45
            + category_score * 0.20
            + text_score * 0.15
            + style_score * 0.10
            + availability_score * 0.05
            + price_score * 0.05
        )
        return score, components

    def _searchable_text(self, product: dict) -> str:
        attributes = product.get("attributes") or {}
        search_attributes = attributes.get("search_attributes") or {}
        canonical_attributes = []
        for key in (
            "product_type", "gender", "color", "colors", "fabric", "material",
            "fit", "sleeve", "pattern", "style", "occasion", "occasions", "care",
        ):
            value = attributes.get(key)
            if isinstance(value, (list, tuple, set)):
                canonical_attributes.extend(value)
            elif value:
                canonical_attributes.append(value)
        values = [
            product.get("name"), product.get("description"), product.get("category"),
            attributes.get("sub_category"), attributes.get("brand"), attributes.get("source_type"),
            *product.get("tags", []), *canonical_attributes,
            *search_attributes.values(),
        ]
        return " ".join(str(value) for value in values if value).lower()

    def _term_overlap(self, requested: str, searchable: str) -> float:
        stop_words = {"a", "an", "and", "for", "of", "the", "this", "with", "product"}
        tokens = {
            token for token in re.findall(r"[a-z0-9]+", requested.lower())
            if len(token) > 1 and token not in stop_words
        }
        if not tokens:
            return 0.0
        hits = sum(1 for token in tokens if token in searchable)
        return hits / len(tokens)

    def _cosine(self, left: list[float] | None, right: list[float] | None) -> float:
        # Search indexes can contain legacy, null, or partially written
        # embeddings while a reindex is running. A bad vector must not make
        # the entire customer search fail.
        if (
            not isinstance(left, (list, tuple))
            or not isinstance(right, (list, tuple))
            or not left
            or not right
            or len(left) != len(right)
        ):
            return 0.0
        try:
            values = [(float(a), float(b)) for a, b in zip(left, right)]
            dot = sum(a * b for a, b in values)
            left_norm = math.sqrt(sum(a * a for a, _ in values))
            right_norm = math.sqrt(sum(b * b for _, b in values))
        except (TypeError, ValueError, OverflowError):
            return 0.0
        if not left_norm or not right_norm:
            return 0.0
        return max(0.0, min(1.0, dot / (left_norm * right_norm)))

    async def find_by_id(self, product_id: str, business_id: str, category_slug: str | None = None, subcategory_slug: str | None = None) -> dict | None:
        try:
            object_id = parse_object_id(product_id)
        except Exception:
            return await self.find_by_slug(product_id, business_id, category_slug, subcategory_slug)
        readymade, drop, customization = await asyncio.gather(
            self.collection.find_one({"_id": object_id, "isActive": {"$ne": False}}),
            self.drop_collection.find_one({"_id": object_id, "isActive": {"$ne": False}}),
            self.customization_collection.find_one({"_id": object_id}),
        )
        if readymade is not None:
            names = await self._lookup_names([readymade])
            return self._normalize_readymade(readymade, business_id, names)
        if drop is not None:
            return self._normalize_drop(drop, business_id)
        if customization is not None:
            return self._normalize_customization(customization, business_id)
        return None

    @staticmethod
    def _slugify(value) -> str:
        return re.sub(r"[^a-z0-9]+", "-", str(value or "").lower().replace("&", " and ")).strip("-")

    async def find_by_slug(self, slug: str, business_id: str, category_slug: str | None = None, subcategory_slug: str | None = None) -> dict | None:
        value = str(slug or "").strip()
        if not value:
            return None
        product = await self.collection.find_one({"urlSlug": value, "isActive": {"$ne": False}})
        if product is not None:
            names = await self._lookup_names([product])
            return self._normalize_readymade(product, business_id, names)
        for collection in (self.collection, self.drop_collection, self.customization_collection):
            product = await collection.find_one({"slug": value, "isActive": {"$ne": False}})
            if product is not None:
                if collection is self.collection:
                    names = await self._lookup_names([product])
                    return self._normalize_readymade(product, business_id, names)
                if collection is self.drop_collection:
                    return self._normalize_drop(product, business_id)
                return self._normalize_customization(product, business_id)
        wanted = self._slugify(value)
        parts = [token for token in wanted.split("-") if token][:16]
        token_re = ["(?:and|&)" if token == "and" else re.escape(token) for token in parts]
        pattern = r"^[^a-z0-9]*" + r"[^a-z0-9]*".join(token_re) + r"[^a-z0-9]*$" if token_re else ""
        if parts and len(wanted) <= 200:
            candidates = await self.collection.find(
                {"title": {"$regex": pattern, "$options": "i"}, "isActive": {"$ne": False}}
            ).limit(50).to_list(length=50)
            exact = [candidate for candidate in candidates if self._slugify(candidate.get("title")) == wanted]
            names = None
            if len(exact) > 1:
                names = await self._lookup_names(exact)
                if category_slug or subcategory_slug:
                    exact = [candidate for candidate in exact if
                        (not category_slug or self._slugify(names["category"].get(str(candidate.get("category")), "")) == category_slug)
                        and (not subcategory_slug or self._slugify(names["subCategory"].get(str(candidate.get("subCategory")), "")) == subcategory_slug)]
                elif len(exact) > 1:
                    logger.warning("Ambiguous product slug %s (%d matches, no category given)", wanted, len(exact))
                    return None
            if exact:
                names = names or await self._lookup_names(exact[:1])
                return self._normalize_readymade(exact[0], business_id, names)
        return None

    async def find_similar_products(
        self,
        business_id: str,
        product: dict,
        max_price: float | None = None,
        limit: int = 5,
    ) -> list[dict]:
        products = await self._load_catalogue(business_id)
        category = str(product.get("category") or "").lower()
        source_id = str(product.get("_id"))
        matches = [
            item for item in products
            if str(item.get("_id")) != source_id
            and str(item.get("category") or "").lower() == category
            and (max_price is None or self._display_price(item) <= max_price)
        ]
        matches.sort(key=lambda item: (-item["stock"], self._display_price(item)))
        return self._deduplicate_products(matches)[:limit]

    @staticmethod
    def _deduplicate_products(products: list[dict]) -> list[dict]:
        """Remove duplicate catalogue records before they reach the agent."""
        seen_ids: set[tuple[str, str]] = set()
        seen_display: set[tuple[str, str, str, str]] = set()
        unique: list[dict] = []
        for product in products:
            source = str((product.get("attributes") or {}).get("source_type") or "")
            product_id = str(product.get("_id") or "")
            identity = (source, product_id)
            price = str(product.get("sale_price") if product.get("sale_price") is not None else product.get("price"))
            display = (
                str(product.get("name") or "").strip().casefold(),
                price,
                str(product.get("currency") or "").upper(),
                str(product.get("category") or "").strip().casefold(),
            )
            if identity in seen_ids or display in seen_display:
                continue
            seen_ids.add(identity)
            seen_display.add(display)
            unique.append(product)
        return unique

    async def _load_catalogue(self, business_id: str) -> list[dict]:
        readymade, drops, customization = await asyncio.gather(
            self.collection.find({"isActive": {"$ne": False}}).limit(2000).to_list(length=2000),
            self.drop_collection.find({"isActive": {"$ne": False}}).limit(2000).to_list(length=2000),
            self.customization_collection.find({}).limit(500).to_list(length=500),
        )
        names = await self._lookup_names(readymade)
        catalogue: list[dict] = []

        # A single malformed legacy product must not take down search for all
        # customers. Keep the record out of results and leave a diagnostic in
        # the server log so the catalogue can be corrected asynchronously.
        for source, documents, normalizer in (
            ("readymade", readymade, lambda item: self._normalize_readymade(item, business_id, names)),
            ("drop", drops, lambda item: self._normalize_drop(item, business_id)),
            ("customization", customization, lambda item: self._normalize_customization(item, business_id)),
        ):
            for document in documents:
                try:
                    catalogue.append(normalizer(document))
                except Exception as exc:
                    product_id = str(document.get("_id") or "unknown") if isinstance(document, dict) else "unknown"
                    logger.warning(
                        "Skipping malformed %s catalogue record %s during search (%s)",
                        source,
                        product_id,
                        exc.__class__.__name__,
                    )
        return catalogue

    async def catalog_categories(self) -> list[str]:
        readymade_ids, drop_categories, customization_categories = await asyncio.gather(
            self.collection.distinct("category", {"isActive": {"$ne": False}}),
            self.drop_collection.distinct("category", {"isActive": {"$ne": False}}),
            self.customization_collection.distinct("category", {}),
        )
        readymade_names = []
        if readymade_ids:
            documents = await self.database.categories.find(
                {"_id": {"$in": readymade_ids}}, {"name": 1}
            ).to_list(length=len(readymade_ids))
            readymade_names = [document.get("name") for document in documents]
        return sorted(
            {
                str(value).strip()
                for value in [*readymade_names, *drop_categories, *customization_categories]
                if value and str(value).strip()
            }
        )

    async def _lookup_names(self, documents: list[dict]) -> dict[str, dict[str, str]]:
        specs = [
            ("category", self.database.categories),
            ("subCategory", self.database.subcategories),
            ("brand", self.database.brands),
        ]
        result: dict[str, dict[str, str]] = {}
        for field, collection in specs:
            ids: list[Any] = []
            seen_ids: set[str] = set()
            for document in documents:
                if not isinstance(document, dict):
                    continue
                value = document.get(field)
                if not value or str(value) in seen_ids:
                    continue
                seen_ids.add(str(value))
                ids.append(value)
            if not ids:
                result[field] = {}
                continue
            values = await collection.find({"_id": {"$in": ids}}).to_list(length=len(ids))
            result[field] = {str(value["_id"]): str(value.get("name") or "") for value in values}
        return result

    def _normalize_readymade(self, document: dict, business_id: str, names: dict[str, dict[str, str]]) -> dict:
        variants = document.get("variants") or []
        variant_prices = [float(item["price"]) for item in variants if item.get("price") is not None]
        price = float(document.get("price") or (min(variant_prices) if variant_prices else 0))
        sale_price = self._active_sale_price(document, price)
        images = [item.get("url") if isinstance(item, dict) else item for item in document.get("images", [])]
        images = [self._public_image_url(str(item)) for item in images if item]
        images = [item for item in images if item]
        thumbnail = document.get("thumbnail")
        public_thumbnail = self._public_image_url(str(thumbnail)) if thumbnail else None
        if public_thumbnail and public_thumbnail not in images:
            images.insert(0, public_thumbnail)

        category = names["category"].get(str(document.get("category")), str(document.get("category") or "Product"))
        subcategory = names["subCategory"].get(str(document.get("subCategory")), str(document.get("subCategory") or ""))
        brand = names["brand"].get(str(document.get("brand")), str(document.get("brand") or ""))
        sizes = [str(item.get("size")) for item in variants if item.get("size") and int(item.get("stock") or 0) > 0]
        stock = sum(int(item.get("stock") or 0) for item in variants) if variants else int(document.get("stock") or 0)
        now = datetime.now(timezone.utc)
        inferred_attributes = self._infer_merchandise_attributes(
            document.get("title"), document.get("description"), category, subcategory
        )
        inferred_attributes.update(infer_canonical_attributes(document.get("title"), category, inferred_attributes))
        structured = document.get("merchandising") or {}
        structured_attributes = {
            "product_type": structured.get("productType"),
            "gender": structured.get("gender"),
            "color": ", ".join(structured.get("colors") or []),
            "colors": structured.get("colors") or [],
            "fabric": structured.get("fabric"),
            "fit": structured.get("fit"),
            "sleeve": structured.get("sleeve"),
            "pattern": structured.get("pattern"),
            "style": structured.get("style"),
            "occasions": structured.get("occasions") or [],
            "care": structured.get("care"),
        }
        structured_attributes = {
            key: value for key, value in structured_attributes.items()
            if value not in (None, "", [])
        }

        return {
            "_id": document["_id"],
            "business_id": parse_object_id(business_id),
            "name": str(document.get("title") or "Product"),
            "description": self._clean_description(document.get("description")),
            "category": category,
            "price": price,
            "sale_price": sale_price,
            "currency": str(document.get("currency") or "INR"),
            "stock": max(stock, 0),
            "sku": next((str(item.get("sku")) for item in variants if item.get("sku")), None),
            "images": images,
            "attributes": {
                "sub_category": subcategory,
                "brand": brand,
                "sizes": sizes,
                "variants": [{"size": str(v.get("size")), "stock": int(v.get("stock") or 0), "effective_price": round(float(v.get("price") or price) * (sale_price / price if sale_price is not None and price else 1), 2)} for v in variants],
                "payment_options": document.get("paymentOptions") or [],
                "rating": document.get("rating"),
                "review_count": document.get("reviewCount"),
                "size_chart": self._public_image_url(str(document.get("sizeChart"))) if document.get("sizeChart") else None,
                "product_url": self._product_url(document, category, subcategory),
                "source_type": "readymade",
                "customizable": False,
                **inferred_attributes,
                **structured_attributes,
            },
            "status": "active",
            "tags": [
                value for value in [
                    category, subcategory, brand, "readymade", *sizes,
                    *(structured.get("searchTags") or []),
                    *(structured.get("occasions") or []),
                ] if value
            ],
            "created_at": document.get("createdAt") or now,
            "updated_at": document.get("updatedAt") or now,
        }

    @staticmethod
    def _infer_merchandise_attributes(*values: Any) -> dict[str, Any]:
        """Expose facts that are explicitly present in merchant product copy."""
        source_texts = [str(value or "").lower() for value in values if value]
        text = " ".join(source_texts)
        groups = {
            "fabric": [
                "organic cotton", "cotton blend", "poly cotton", "polyester", "linen",
                "denim", "rayon", "silk", "satin", "nylon", "wool", "cotton",
            ],
            "fit": ["oversized fit", "slim fit", "regular fit", "relaxed fit", "loose fit"],
            "sleeve": ["full sleeve", "long sleeve", "half sleeve", "short sleeve", "sleeveless"],
            "pattern": [
                "checked", "checks", "striped", "solid", "plain", "graphic printed",
                "printed", "typography", "acid wash",
            ],
            "style": ["polo", "formal", "casual", "party wear", "sportswear", "streetwear"],
        }
        inferred = {}
        for key, candidates in groups.items():
            # Product title is the strongest merchant-provided signal. Do not
            # let a later description/category word replace an explicit title
            # fact (for example, a Cotton shirt described as denim-inspired).
            match = next((
                candidate
                for source in source_texts
                for candidate in candidates
                if re.search(rf"\b{re.escape(candidate)}\b", source)
            ), None)
            if match:
                inferred[key] = match.title()
        colors = [
            color.title() for color in (
                "navy blue", "dark blue", "white", "black", "maroon", "red", "blue",
                "green", "yellow", "pink", "purple", "grey", "brown", "cream", "orange",
            )
            if re.search(rf"\b{re.escape(color)}\b", text)
        ]
        if colors:
            inferred["color"] = ", ".join(dict.fromkeys(colors))
        return inferred

    def _normalize_drop(self, document: dict, business_id: str) -> dict:
        variants = document.get("variants") or []
        variant_prices = [float(item.get("price") or 0) for item in variants if item.get("price") is not None]
        price = float(document.get("minPrice") or (min(variant_prices) if variant_prices else 0))
        sale_price = self._active_sale_price(document, price)
        images = self._image_urls(document.get("images") or [])
        category = str(document.get("category") or "Drop Product")
        subcategory = str(document.get("subCategory") or "")
        sizes = [str(item.get("size")) for item in variants if item.get("size") and int(item.get("stock") or 0) > 0]
        stock = sum(int(item.get("stock") or 0) for item in variants)
        now = datetime.now(timezone.utc)
        effective_price = sale_price if sale_price is not None else price
        return {
            "_id": document["_id"],
            "business_id": parse_object_id(business_id),
            "name": str(document.get("name") or "Drop Product"),
            "description": self._clean_description(document.get("description")),
            "category": category,
            "price": price,
            "sale_price": sale_price,
            "currency": str(document.get("currency") or "INR"),
            "stock": max(stock, 0),
            "sku": next((str(item.get("sku")) for item in variants if item.get("sku")), None),
            "images": images,
            "attributes": {
                "sub_category": subcategory,
                "sizes": sizes,
                "variants": [
                    {
                        "size": str(item.get("size")),
                        "stock": int(item.get("stock") or 0),
                        "effective_price": float(sale_price if sale_price is not None else item.get("price") or effective_price),
                    }
                    for item in variants
                ],
                "payment_options": document.get("paymentOptions") or [],
                "product_url": self._drop_product_url(document),
                "source_type": "drop",
                "customizable": False,
                **infer_canonical_attributes(document.get("name"), category, {}),
            },
            "status": "active",
            "tags": [value for value in [category, subcategory, "drop product"] if value],
            "created_at": document.get("createdAt") or now,
            "updated_at": document.get("updatedAt") or now,
        }

    async def get_design_base(self, slug: str) -> dict | None:
        """What a design preview needs about a customizable product: its photos
        by side, colours with their stock, sizes in stock and starting price."""
        document = await self.customization_collection.find_one({"slug": slug})
        if document is None:
            return None
        stocked = [item for item in document.get("sizePricing") or [] if int(item.get("stock") or 0) > 0]
        prices = [float(item["price"]) for item in stocked if item.get("price")]
        price = min(prices) if prices else float(document.get("basePrice") or 0)
        currency = str(document.get("currency") or "INR")
        return {
            "views": {str(view.get("code") or "").lower(): view for view in document.get("views") or []},
            "colors": [item for item in document.get("colors") or [] if item.get("label") and item.get("value")],
            "sizes": [str(item["size"]) for item in stocked if item.get("size")],
            "price_text": f"₹{price:g}" if currency == "INR" else f"{currency} {price:g}",
            "url": self._customization_product_url(document),
        }

    def _normalize_customization(self, document: dict, business_id: str) -> dict:
        size_pricing = document.get("sizePricing") or []
        price = float(document.get("basePrice") or 0)
        sizes = [str(item.get("size")) for item in size_pricing if item.get("size") and int(item.get("stock") or 0) > 0]
        variants = [
            {
                "size": str(item.get("size")),
                "stock": int(item.get("stock") or 0),
                "effective_price": float(item.get("price") or price),
            }
            for item in size_pricing
            if item.get("size")
        ]
        views = document.get("views") or []
        images = self._image_urls([view.get("mockupUrl") for view in views if view.get("mockupUrl")])
        colors = [str(item.get("label")) for item in document.get("colors") or [] if item.get("label")]
        category = str(document.get("category") or "Customization")
        subcategory = str(document.get("subCategory") or "")
        now = datetime.now(timezone.utc)
        description = self._customization_description(document, colors, sizes)
        return {
            "_id": document["_id"],
            "business_id": parse_object_id(business_id),
            "name": str(document.get("name") or "Custom Product"),
            "description": self._clean_description(description),
            "category": category,
            "price": price,
            "sale_price": None,
            "currency": str(document.get("currency") or "INR"),
            "stock": sum(item["stock"] for item in variants),
            "sku": None,
            "images": images,
            "attributes": {
                "sub_category": subcategory,
                "colors": colors,
                "sizes": sizes,
                "variants": variants,
                "pricing_mode": document.get("pricingMode") or "normal",
                "product_url": self._customization_product_url(document),
                "source_type": "customization",
                "customizable": True,
                **infer_canonical_attributes(document.get("name"), category, {}),
            },
            "status": "active",
            "tags": [value for value in [category, subcategory, "custom", "customization", *colors] if value],
            "created_at": document.get("createdAt") or now,
            "updated_at": document.get("updatedAt") or now,
        }

    def _matches(self, product: dict, filters: dict) -> bool:
        excluded = {str(value) for value in filters.get("exclude_ids") or []}
        if str(product.get("_id")) in excluded:
            return False
        requested_source = str((filters.get("attributes") or {}).get("catalog_type") or "").lower()
        source = str((product.get("attributes") or {}).get("source_type") or "").lower()
        # Customization is an explicit workflow. Do not mix blank base
        # products into ordinary searches such as "God image T-shirt".
        if not requested_source and source == "customization":
            return False
        if requested_source:
            allowed_sources = {
                "customization": {"customization"},
                "readymade": {"readymade"},
                "drop product": {"drop"},
                "drop products": {"drop"},
            }
            allowed = allowed_sources.get(requested_source)
            if allowed and source not in allowed:
                return False
        searchable = self._searchable_text(product)
        query = str(filters.get("query") or "").strip().lower()
        if query and not all(token in searchable for token in query.split()):
            return False
        category = str(filters.get("category") or "").strip().lower()
        if category and not self._category_matches(product, category):
            return False
        for key in ["color", "occasion", "brand"]:
            value = str(filters.get(key) or "").strip().lower()
            if value and value not in searchable:
                return False
        size = str(filters.get("size") or "").strip().upper()
        if size and size not in product.get("attributes", {}).get("sizes", []):
            return False
        if filters.get("require_in_stock") and int(product.get("stock") or 0) <= 0:
            return False
        for key, value in (filters.get("attributes") or {}).items():
            normalized_value = str(value or "").lower()
            if key == "theme":
                # The theme is a hard constraint; embeddings may rank only
                # among products that contain the requested theme in their
                # title, description, tags, or indexed search attributes.
                # This remains catalogue-driven and does not hard-code names
                # such as Krishna or Devil.
                if normalized_value and normalized_value not in searchable:
                    return False
                continue
            if key == "pattern" and normalized_value in {"check", "checks", "checked", "checkered"}:
                if not re.search(r"\bcheck(?:s|ed|ered)?\b", searchable):
                    return False
                continue
            canonical_value = (product.get("attributes") or {}).get(key)
            if canonical_value and normalized_value not in str(canonical_value).lower():
                return False
            if value and normalized_value not in searchable:
                return False
        price = self._display_price(product)
        if filters.get("min_price") is not None and price < float(filters["min_price"]):
            return False
        if filters.get("max_price") is not None and price > float(filters["max_price"]):
            return False
        return True

    @classmethod
    def _category_matches(cls, product: dict, requested: str) -> bool:
        """Match garment categories without treating `shirt` as `t-shirt`."""
        requested_tokens = cls._category_tokens(requested)
        if not requested_tokens:
            return True
        attributes = product.get("attributes") or {}
        category_text = " ".join(
            str(value or "")
            for value in (
                product.get("category"), attributes.get("sub_category"), product.get("name"),
                attributes.get("product_type"), attributes.get("fit"), attributes.get("style"),
            )
        )
        product_tokens = cls._category_tokens(category_text)
        if "shirt" in requested_tokens:
            base_matches = "shirt" in product_tokens
        elif "tshirt" in requested_tokens:
            base_matches = "tshirt" in product_tokens
        elif "sweatshirt" in requested_tokens:
            base_matches = "sweatshirt" in product_tokens
        else:
            base_matches = requested_tokens.issubset(product_tokens) or requested.lower() in category_text.lower()
        if not base_matches:
            return False
        # Style words in a category request are mandatory. An oversized
        # T-shirt search must not silently degrade into an ordinary T-shirt.
        modifiers = requested_tokens.intersection({"oversized", "crop", "polo"})
        return modifiers.issubset(product_tokens)

    @staticmethod
    def _category_tokens(value: str) -> set[str]:
        normalized = str(value).lower()
        normalized = re.sub(r"\bt\s*[- ]\s*shirts?\b", " tshirt ", normalized)
        normalized = re.sub(r"\btees?\b", " tshirt ", normalized)
        tokens = set(re.findall(r"[a-z0-9]+", normalized))
        aliases = {
            "shirts": "shirt", "tshirts": "tshirt", "hoodies": "hoodie",
            "sweatshirts": "sweatshirt", "shoes": "shoe",
        }
        return {aliases.get(token, token) for token in tokens}

    def _display_price(self, product: dict) -> float:
        value = product.get("sale_price") if product.get("sale_price") is not None else product.get("price")
        return float(value or 0)

    def _active_sale_price(self, document: dict, regular_price: float | None = None) -> float | None:
        regular_price = float(regular_price if regular_price is not None else document.get("price") or 0)
        value = document.get("salePrice")
        if value is None or not 0 < float(value) < float(regular_price or 0):
            return None
        now = datetime.now(timezone.utc)
        start = self._aware(document.get("saleStartAt"))
        end = self._aware(document.get("saleEndAt"))
        if start and start > now:
            return None
        if end and end < now:
            return None
        return float(value)

    def _image_urls(self, values: list) -> list[str]:
        images = [item.get("url") if isinstance(item, dict) else item for item in values]
        public_images = [self._public_image_url(str(item)) for item in images if item]
        return [item for item in public_images if item]

    def _customization_description(self, document: dict, colors: list[str], sizes: list[str]) -> str:
        parts = ["Customizable product: add your own images and text in the online designer."]
        if colors:
            parts.append("Colors: " + ", ".join(colors) + ".")
        if sizes:
            parts.append("Sizes currently available: " + ", ".join(sizes) + ".")
        if document.get("pricingMode") == "unlimited":
            unlimited = document.get("unlimitedPricing") or {}
            if unlimited.get("enabled"):
                parts.append(str(unlimited.get("description") or "Unlimited design pricing is available."))
        else:
            parts.append("The final price depends on product size and the selected design elements.")
        return " ".join(parts)

    def _aware(self, value: Any) -> datetime | None:
        if not isinstance(value, datetime):
            return None
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)

    @staticmethod
    def _public_image_url(value: str) -> str | None:
        """Absolute public URL for a stored image path (also used for design-library art)."""
        value = value.strip()
        if value.lower().startswith(("http://", "https://")):
            return value

        relative = value.lstrip("/")
        # Customization mockups and masks live in the frontend's public folder,
        # rather than the ecommerce API's outputs directory.
        if relative.startswith(("mockups/", "masks/")):
            storefront = settings.ecommerce_storefront_url
            if not storefront or not storefront.lower().startswith(("http://", "https://")):
                return None
            return urljoin(storefront.rstrip("/") + "/", relative)

        if not settings.ecommerce_public_url:
            return None
        base = settings.ecommerce_public_url.rstrip("/")
        parts = urlsplit(base)
        base_path = parts.path.strip("/")
        if base_path and relative.startswith(base_path + "/"):
            relative = relative[len(base_path) + 1:]
        elif base_path.endswith("outputs") and relative.startswith("outputs/"):
            relative = relative[len("outputs/"):]
        return urljoin(base + "/", relative)

    def _product_url(self, document: dict, category: str, subcategory: str) -> str | None:
        origin = settings.ecommerce_storefront_url
        if not origin or not origin.startswith("https://"):
            return None
        parts = [self._slugify(category), self._slugify(subcategory), self._slugify(document.get("title"))]
        path = "products/" + "/".join(parts) if all(parts) else "readymade/" + str(document["_id"])
        return origin.rstrip("/") + "/" + path

    def _drop_product_url(self, document: dict) -> str | None:
        origin = settings.ecommerce_storefront_url
        if not origin or not origin.startswith("https://"):
            return None
        return f"{origin.rstrip('/')}/dropproducts/{document['_id']}"

    def _customization_product_url(self, document: dict) -> str | None:
        origin = settings.ecommerce_storefront_url
        slug = str(document.get("slug") or "").strip()
        if not origin or not origin.startswith("https://") or not slug:
            return None
        return f"{origin.rstrip('/')}/products/{slug}/customize"
