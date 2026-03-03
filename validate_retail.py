#!/usr/bin/env python3
"""
Retail Location Validation Agent

Three-phase funnel that determines whether a business operates brand-owned
retail locations and estimates annual in-person revenue.  Designed for
Shopify POS sales-team outreach.

Usage:
    python3 validate_retail.py "Business Name" "example.com"
    python3 validate_retail.py --batch input.csv -o results.csv
"""

import argparse
import csv
import io
import json
import re
import sys
import time
from dataclasses import dataclass, field
from typing import Optional

import requests
from bs4 import BeautifulSoup, Tag

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

REQUEST_TIMEOUT = 15
REQUEST_DELAY = 0.8
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)

PROHIBITED_KEYWORDS = [
    "tobacco", "cigarette", "cigar", "e-cigarette", "vape", "vaping",
    "cannabis", "marijuana", "thc", "cbd oil", "kratom", "hemp flower",
    "firearm", "ammunition", "ammo", "gun shop", "rifle", "pistol",
    "pornography", "sexually explicit",
    "illegal drug", "counterfeit", "pseudo-pharmaceutical",
    "gambling", "casino", "sportsbook", "virtual currency",
    "money transfer", "wire transfer",
]

ALLOWED_DESPITE_ADULT = ["sex toy", "adult novelty", "vibrator", "lingerie"]

LOCATION_SUBPAGES = [
    "/pages/locations", "/pages/stores", "/pages/visit-us",
    "/pages/find-us", "/pages/store-locator",
    "/pages/contact", "/pages/about", "/pages/faq",
    "/pages/showroom", "/pages/gallery", "/pages/studio",
    "/pages/hours",
    "/locations", "/stores", "/store-locator", "/contact",
    "/about", "/about-us", "/visit", "/find-us",
    "/showroom", "/gallery", "/studio",
]

RETAIL_SIGNALS = [
    "visit us", "our store", "walk-ins welcome", "walk ins welcome",
    "by appointment", "store hours", "showroom", "gallery", "studio",
    "flagship", "open daily", "open monday", "open tuesday",
    "mon-fri", "mon–fri", "mon - fri",
    "retail location", "come see us", "find a store",
    "our location", "our shop", "visit our",
    "hours of operation", "store locator",
]

THIRD_PARTY_SIGNALS = [
    "stockist", "dealer", "authorized seller", "find a retailer",
    "where to buy", "wholesale partner", "carried by", "available at",
    "authorized dealer", "retail partner",
]

# Matches a US-style full address: number + street + (city, state zip)
FULL_ADDRESS_RE = re.compile(
    r"\d{1,6}\s+[\w\s.]{3,40}"
    r"(?:street|st|avenue|ave|boulevard|blvd|road|rd|drive|dr|lane|ln|"
    r"way|place|pl|court|ct|pike|highway|hwy|parkway|pkwy|circle|cir|"
    r"terrace|ter|trail|trl)"
    r"[\s,]*[\w\s]{2,30},?\s*[A-Z]{2}\s+\d{5}",
    re.IGNORECASE,
)

# Simpler street address (without requiring city/state/zip)
STREET_RE = re.compile(
    r"\d{1,6}\s+(?:[NSEW]\.\s+)?[\w\s.]{3,35}\b"
    r"(?:street|st|avenue|ave|boulevard|blvd|road|rd|drive|dr|lane|ln|"
    r"way|place|pl|court|ct|pike|highway|hwy|parkway|pkwy|circle|cir|"
    r"terrace|ter|trail|trl)\b",
    re.IGNORECASE,
)

ZIP_RE = re.compile(r"\b\d{5}(?:-\d{4})?\b")
CITY_STATE_RE = re.compile(r"[A-Z][a-z]+(?:\s+[A-Z][a-z]+)*,?\s+[A-Z]{2}\b")

SUITE_OFFICE_RE = re.compile(r"(?:suite|ste|#)\s*\d{3,}", re.IGNORECASE)

HOUR_PATTERNS = [
    r"(?:mon|tue|wed|thu|fri|sat|sun)\w*\s*[-–:]\s*\d",
    r"\d{1,2}\s*(?:am|pm)\s*[-–]\s*\d{1,2}\s*(?:am|pm)",
    r"open\s+(?:daily|monday|7\s*days)",
    r"by\s+appointment",
    r"store\s+hours",
    r"hours\s*of\s*operation",
]

# Industry benchmarks ($/sqft)
BENCHMARKS = {
    "luxury_jewelry": (1250, 1500),
    "specialty_apparel": (600, 850),
    "beauty_skincare": (800, 1100),
    "furniture_home": (400, 550),
    "art_gallery": (350, 500),
    "adult_novelty": (400, 600),
    "food_beverage": (500, 750),
    "general_retail": (450, 600),
}

SQFT_DEFAULTS = {
    "boutique_gallery": 1500,
    "standard_retail": 2000,
    "furniture_showroom": 7500,
    "warehouse_showroom": 20000,
    "flagship": 15000,
}

# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------

@dataclass
class Location:
    address: str
    source_url: str
    is_brand_owned: bool = True
    has_hours: bool = False
    is_office_only: bool = False
    context_snippet: str = ""


@dataclass
class ValidationResult:
    name: str
    domain: str
    website_accessible: bool = True
    phase1_status: str = ""
    phase1_reason: str = ""
    products: str = ""
    phase2_status: str = ""
    locations: list = field(default_factory=list)
    num_locations: int = 0
    phase3_revenue_low: float = 0
    phase3_revenue_high: float = 0
    phase3_confidence: str = ""
    reasoning_parts: list = field(default_factory=list)

    @property
    def reasoning(self) -> str:
        return " ".join(self.reasoning_parts)

    @property
    def predicted_revenue(self) -> str:
        if self.num_locations == 0:
            return ""
        lo = _fmt_currency(self.phase3_revenue_low)
        hi = _fmt_currency(self.phase3_revenue_high)
        return f"{lo}–{hi} ({self.phase3_confidence} confidence)"

    def to_csv_row(self) -> list[str]:
        return [
            self.name,
            self.domain,
            str(self.num_locations),
            self.predicted_revenue,
            self.products,
            self.reasoning,
        ]


def _fmt_currency(n: float) -> str:
    if n >= 1_000_000:
        return f"${n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"${n / 1_000:.0f}K"
    return f"${n:.0f}"


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------

_session = requests.Session()
_session.headers.update({"User-Agent": USER_AGENT})


def _fetch(url: str) -> Optional[BeautifulSoup]:
    try:
        resp = _session.get(url, timeout=REQUEST_TIMEOUT, allow_redirects=True)
        if resp.status_code >= 400:
            return None
        return BeautifulSoup(resp.text, "lxml")
    except Exception:
        return None
    finally:
        time.sleep(REQUEST_DELAY)


def _base_url(domain: str) -> str:
    d = domain.strip().lower()
    if not d.startswith("http"):
        d = f"https://{d}"
    return d.rstrip("/")


def _visible_text(soup: BeautifulSoup) -> str:
    s = BeautifulSoup(str(soup), "lxml")
    for tag in s(["script", "style", "noscript", "meta", "link"]):
        tag.decompose()
    return s.get_text(separator=" ", strip=True)


def _visible_text_lower(soup: BeautifulSoup) -> str:
    return _visible_text(soup).lower()


def _nav_links(soup: BeautifulSoup, base: str) -> list[str]:
    links = set()
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if href.startswith("/"):
            href = base + href
        if href.startswith(base):
            links.add(href.split("?")[0].split("#")[0].rstrip("/"))
    return sorted(links)


def _meta_description(soup: BeautifulSoup) -> str:
    tag = soup.find("meta", attrs={"name": "description"})
    if tag and tag.get("content"):
        return tag["content"].lower()
    return ""


def _page_title(soup: BeautifulSoup) -> str:
    tag = soup.find("title")
    return tag.get_text(strip=True).lower() if tag else ""


# ---------------------------------------------------------------------------
# Phase 1 – Product Eligibility Screen
# ---------------------------------------------------------------------------

def phase1(name: str, domain: str) -> ValidationResult:
    result = ValidationResult(name=name, domain=domain)
    base = _base_url(domain)

    soup = _fetch(base)
    if soup is None:
        result.website_accessible = False
        result.phase1_status = "REVIEW NEEDED"
        result.phase1_reason = "Website inaccessible"
        result.products = "Unknown (site inaccessible)"
        result.reasoning_parts.append("Website inaccessible — giving benefit of doubt.")
        return result

    title = _page_title(soup)
    meta = _meta_description(soup)
    body_text = _visible_text_lower(soup)

    product_pages = []
    for link in _nav_links(soup, base):
        lk = link.lower()
        if any(kw in lk for kw in ["product", "collection", "shop", "catalog"]):
            product_pages.append(link)

    all_text = f"{title} {meta} {body_text}"
    pages_checked = [base]
    for purl in product_pages[:4]:
        psoup = _fetch(purl)
        if psoup:
            all_text += " " + _visible_text_lower(psoup)
            pages_checked.append(purl)

    is_adult_allowed = any(kw in all_text for kw in ALLOWED_DESPITE_ADULT)

    prohibited_found = []
    for kw in PROHIBITED_KEYWORDS:
        if kw in all_text:
            if kw == "sexually explicit" and is_adult_allowed:
                continue
            prohibited_found.append(kw)

    result.products = _infer_product_type(all_text, title, meta)
    pages_str = ", ".join(pages_checked)

    if prohibited_found:
        result.phase1_status = "INELIGIBLE"
        result.phase1_reason = f"Prohibited products: {', '.join(prohibited_found)}"
        result.num_locations = 0
        result.reasoning_parts.append(
            f"Phase 1 INELIGIBLE. Pages checked: {pages_str}. "
            f"Prohibited: {', '.join(prohibited_found)}."
        )
    else:
        result.phase1_status = "ELIGIBLE"
        result.phase1_reason = "No prohibited products found"
        result.reasoning_parts.append(
            f"Phase 1 ELIGIBLE. Pages checked: {pages_str}."
        )

    return result


def _word_match(keyword: str, text: str) -> bool:
    """Match a keyword using word boundaries to avoid substring false positives."""
    return bool(re.search(r'\b' + re.escape(keyword) + r'\b', text))


def _infer_product_type(text: str, title: str, meta: str) -> str:
    priority_text = f"{title} {meta}"
    mapping = [
        ("jewelry", ["jewelry", "jewellery", "necklace", "bracelet", "earring", "gemstone"]),
        ("apparel", ["clothing", "apparel", "dresses", "shirts", "fashion"]),
        ("footwear", ["shoes", "sneakers", "boots", "sandals", "footwear"]),
        ("furniture", ["furniture", "sofa", "couch", "dining table", "desk", "bed frame"]),
        ("home goods", ["home decor", "candles", "pillow", "vase", "home goods"]),
        ("art", ["fine art", "paintings", "sculpture", "art gallery", "artwork"]),
        ("beauty & skincare", ["skincare", "beauty", "cosmetics", "makeup", "serum"]),
        ("food & beverage", ["coffee", "tea shop", "chocolate", "bakery", "restaurant"]),
        ("electronics", ["electronics", "gadget", "headphones", "speaker"]),
        ("pet products", ["pet food", "dog food", "cat food", "pet supplies"]),
        ("outdoor & sports", ["outdoor gear", "camping", "hiking", "cycling", "fitness"]),
        ("adult novelty", ["sex toy", "adult novelty", "vibrator", "pleasure"]),
        ("wellness", ["wellness", "supplements", "vitamins", "aromatherapy"]),
        ("gifts & stationery", ["gift shop", "stationery", "greeting card"]),
        ("eyewear", ["eyewear", "glasses", "sunglasses", "optical"]),
    ]

    # Score each category by keyword match count, with title/meta matches
    # weighted more heavily
    scored: list[tuple[int, str]] = []
    for cat, keywords in mapping:
        title_hits = sum(1 for kw in keywords if _word_match(kw, priority_text))
        body_hits = sum(1 for kw in keywords if _word_match(kw, text))
        score = title_hits * 5 + body_hits
        if score > 0:
            scored.append((score, cat))

    scored.sort(key=lambda x: x[0], reverse=True)
    categories = [cat for _, cat in scored[:3]]
    return ", ".join(categories) if categories else "general retail"


# ---------------------------------------------------------------------------
# Phase 2 – Retail Location Verification
# ---------------------------------------------------------------------------

def _is_location_page(url: str) -> bool:
    """Return True if the URL is a dedicated location/store/contact page."""
    lower = url.lower()
    location_keywords = [
        "location", "store", "visit", "find-us", "contact",
        "showroom", "gallery", "studio", "hours", "about",
    ]
    return any(kw in lower for kw in location_keywords)


def _extract_structured_locations(soup: BeautifulSoup, source_url: str, brand_name: str) -> list[Location]:
    """Try to extract locations from structured HTML elements."""
    locations = []
    brand_lower = brand_name.lower()

    # Look for JSON-LD LocalBusiness or Store schema
    for script_tag in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(script_tag.string or "")
            items = data if isinstance(data, list) else [data]
            for item in items:
                if item.get("@type") in ("LocalBusiness", "Store", "Place", "Restaurant"):
                    addr = item.get("address", {})
                    if isinstance(addr, dict):
                        street = addr.get("streetAddress", "")
                        city = addr.get("addressLocality", "")
                        state = addr.get("addressRegion", "")
                        zipcode = addr.get("postalCode", "")
                        full = f"{street}, {city}, {state} {zipcode}".strip(", ")
                        if street:
                            locations.append(Location(
                                address=full, source_url=source_url,
                                is_brand_owned=True, has_hours=True,
                            ))
        except (json.JSONDecodeError, TypeError, AttributeError):
            continue

    # Look for repeated HTML blocks containing addresses (store cards)
    store_containers = []
    for selector in [
        {"class_": re.compile(r"store|location|shop|branch", re.I)},
        {"class_": re.compile(r"address|place", re.I)},
    ]:
        store_containers.extend(soup.find_all(["div", "li", "article", "section"], **selector))

    seen_addresses = set()
    for container in store_containers:
        container_text = container.get_text(separator=" ", strip=True)
        container_lower = container_text.lower()

        # Skip if it looks like a third-party retailer listing
        is_third_party = False
        for signal in THIRD_PARTY_SIGNALS:
            if signal in container_lower:
                is_third_party = True
                break

        # Check if the container mentions another business name
        other_biz_names = _extract_other_business_names(container, brand_lower)
        if other_biz_names:
            is_third_party = True

        for match in STREET_RE.finditer(container_text):
            addr = re.sub(r"\s+", " ", match.group(0).strip())
            addr_norm = addr.lower()
            if addr_norm in seen_addresses:
                continue
            if _is_noise_address(addr):
                continue
            seen_addresses.add(addr_norm)

            # Try to capture city/state/zip from surrounding text
            after_text = container_text[match.end():match.end()+80]
            city_match = CITY_STATE_RE.search(after_text)
            zip_match = ZIP_RE.search(after_text[:40])
            full_addr = addr
            if city_match:
                full_addr += f", {city_match.group(0)}"
            if zip_match:
                full_addr += f" {zip_match.group(0)}"

            has_hours = any(
                re.search(hp, container_lower, re.IGNORECASE) for hp in HOUR_PATTERNS
            )

            is_office = bool(SUITE_OFFICE_RE.search(container_lower))
            office_kw = sum(1 for w in ["office", "headquarters", "hq", "corporate"]
                           if w in container_lower)
            if office_kw >= 1 and not has_hours:
                is_office = True

            locations.append(Location(
                address=full_addr,
                source_url=source_url,
                is_brand_owned=not is_third_party,
                has_hours=has_hours,
                is_office_only=is_office,
                context_snippet=container_text[:200],
            ))

    return locations


def _extract_other_business_names(container: Tag, brand_lower: str) -> list[str]:
    """Look for strong/bold/heading text that doesn't match the brand name."""
    names = []
    ignore_kws = [
        "address", "hour", "phone", "email", "location",
        "mon", "tue", "wed", "thu", "fri", "sat", "sun",
        "open", "closed", "store", "visit", "contact",
        "flagship", "outlet",
    ]
    for tag in container.find_all(["strong", "b", "h2", "h3", "h4", "h5"]):
        txt = tag.get_text(strip=True)
        if len(txt) > 3 and brand_lower not in txt.lower():
            if not any(kw in txt.lower() for kw in ignore_kws):
                names.append(txt)
    return names


def _detect_js_store_locator(soup: BeautifulSoup) -> bool:
    """Detect if the page uses a JS-powered store locator."""
    for script in soup.find_all("script"):
        src = script.get("src", "") or ""
        text = script.string or ""
        js_signals = [
            "store-locator", "storelocator", "google.maps",
            "mapbox", "storerocket", "stockist", "storepoint",
            "locatorjs", "where-to-buy",
        ]
        if any(sig in src.lower() or sig in text.lower() for sig in js_signals):
            return True
    return False


def _try_shopify_api(base: str) -> list[dict]:
    """Try to fetch store data from common Shopify store locator API patterns."""
    api_paths = [
        "/apps/store-locator/api/stores.json",
        "/apps/store-locator/stores.json",
        "/a/store-locator",
        "/apps/store-locator",
    ]
    for path in api_paths:
        try:
            resp = _session.get(base + path, timeout=REQUEST_TIMEOUT)
            if resp.status_code == 200:
                try:
                    data = resp.json()
                except Exception:
                    continue
                if isinstance(data, list):
                    return data
                if isinstance(data, dict):
                    for key in ["stores", "locations", "results", "data"]:
                        if key in data and isinstance(data[key], list):
                            return data[key]
        except Exception:
            continue
    return []


def _extract_inline_json_stores(soup: BeautifulSoup) -> list[dict]:
    """Extract store location data from inline JSON in script tags."""
    stores = []
    for script in soup.find_all("script"):
        text = script.string or ""
        if len(text) < 50:
            continue

        json_patterns = [
            r'(?:stores|locations|markers|pins)\s*[=:]\s*(\[[\s\S]*?\]);',
            r'(?:stores|locations|markers|pins)\s*[=:]\s*(\{[\s\S]*?\});',
            r'"stores"\s*:\s*(\[[\s\S]*?\])[,}]',
            r'"locations"\s*:\s*(\[[\s\S]*?\])[,}]',
        ]

        for pattern in json_patterns:
            matches = re.finditer(pattern, text, re.IGNORECASE)
            for m in matches:
                try:
                    data = json.loads(m.group(1))
                    if isinstance(data, list) and len(data) > 0:
                        if isinstance(data[0], dict):
                            has_addr = any(
                                k in data[0] for k in
                                ["address", "street", "city", "lat", "latitude",
                                 "address1", "street_address"]
                            )
                            if has_addr:
                                stores.extend(data)
                except (json.JSONDecodeError, IndexError):
                    continue

        # Handle Shopify metaobject-style store data with storeName/streetAddress
        if '"storeName"' in text and '"streetAddress"' in text:
            store_pattern = re.compile(
                r'"storeName"\s*:\s*"([^"]*)"[^}]*?'
                r'"streetAddress"\s*:\s*"([^"]*)"[^}]*?'
                r'"city"\s*:\s*"([^"]*)"',
                re.DOTALL,
            )
            for m in store_pattern.finditer(text):
                name, street, city = m.group(1), m.group(2), m.group(3)
                if street:
                    state_m = re.search(
                        r'"(?:state|province|region)"\s*:\s*"([^"]*)"',
                        text[m.end():m.end() + 300],
                    )
                    state = state_m.group(1) if state_m else ""
                    stores.append({
                        "name": name,
                        "address": street,
                        "city": city,
                        "state": state,
                    })
    return stores


def _extract_locations_from_api(
    stores: list[dict], source_url: str, brand_name: str = "",
) -> list[Location]:
    """Convert API store data into Location objects."""
    locations = []
    brand_lower = brand_name.lower().strip()
    brand_words = set(brand_lower.split())

    for store in stores:
        addr_parts = []
        for key in ["address", "street", "address1", "street_address"]:
            if store.get(key):
                addr_parts.append(str(store[key]))
                break
        for key in ["city", "address_city"]:
            if store.get(key):
                addr_parts.append(str(store[key]))
                break
        for key in ["state", "province", "address_state"]:
            if store.get(key):
                addr_parts.append(str(store[key]))
                break
        for key in ["zip", "postal_code", "zipcode", "address_zip"]:
            if store.get(key):
                addr_parts.append(str(store[key]))
                break

        if not addr_parts:
            continue

        full_addr = ", ".join(addr_parts)

        is_brand_owned = True
        store_name = ""
        for key in ["name", "storeName", "store_name", "title"]:
            if store.get(key):
                store_name = str(store[key])
                break

        if store_name and brand_lower:
            name_lower = store_name.lower()
            name_has_brand = (
                brand_lower in name_lower
                or any(w in name_lower for w in brand_words if len(w) > 3)
            )
            name_has_third_party = any(
                s in name_lower for s in THIRD_PARTY_SIGNALS
            )
            if not name_has_brand and not name_has_third_party:
                is_brand_owned = _looks_like_brand_owned_location(name_lower)

        locations.append(Location(
            address=full_addr,
            source_url=source_url,
            is_brand_owned=is_brand_owned,
            has_hours=True,
            context_snippet=store_name,
        ))
    return locations


def _looks_like_brand_owned_location(name: str) -> bool:
    """Return True if the name looks like a brand-owned location name
    (e.g. 'SoHo', 'Downtown', 'Flagship', 'Auckland - Britomart')
    rather than a third-party business (e.g. 'Eagle Eye Outfitters', 'BROWN'S SHOE FIT CO')."""
    brand_owned_signals = [
        "flagship", "outlet", "downtown", "uptown", "midtown",
        "pop-up", "popup",
    ]
    if any(p in name for p in brand_owned_signals):
        return True

    # City - Location pattern (common for brand-owned stores)
    if " - " in name:
        return True

    third_party_signals = [
        "inc", "llc", "ltd", "corp", "company", "co.",
        "enterprises", "enterprise", "associates",
        "outfitter", "bootery", "shoe fit", "footwear",
        "surf shop", "clothing", "sport",
    ]
    if any(s in name for s in third_party_signals):
        return False

    # ALL CAPS names with more than one word are usually third-party businesses
    words = name.split()
    if len(words) >= 2 and name == name.upper() and len(name) > 8:
        return False

    # Names with possessives (e.g. "BROWN'S") suggest third-party businesses
    if re.search(r"'s\b", name, re.IGNORECASE):
        return False

    return False


def _is_noise_address(addr: str) -> bool:
    """Filter out regex matches that clearly aren't real addresses."""
    lower = addr.lower()
    # Too short to be a real address
    if len(lower) < 10:
        return True
    # Starts with words that indicate non-address context
    noise_starts = [
        "section", "paragraph", "article", "chapter", "item",
        "page", "part", "clause", "rule", "code",
    ]
    first_word = lower.split()[0] if lower.split() else ""
    if first_word in noise_starts:
        return True
    return False


def _extract_addresses_from_text(text: str, source_url: str, brand_name: str) -> list[Location]:
    """Fallback: extract addresses from plain text using the full address regex."""
    locations = []
    seen = set()
    brand_lower = brand_name.lower()

    for match in FULL_ADDRESS_RE.finditer(text):
        addr = re.sub(r"\s+", " ", match.group(0).strip())
        addr_norm = addr.lower()
        if addr_norm in seen or _is_noise_address(addr):
            continue
        seen.add(addr_norm)

        context_start = max(0, match.start() - 200)
        context_end = min(len(text), match.end() + 200)
        context = text[context_start:context_end].lower()

        is_third_party = sum(1 for s in THIRD_PARTY_SIGNALS if s in context) >= 1
        is_office = (
            bool(SUITE_OFFICE_RE.search(context))
            and sum(1 for w in ["office", "headquarter", "hq", "corporate"] if w in context) >= 1
        )
        has_hours = any(re.search(hp, context, re.IGNORECASE) for hp in HOUR_PATTERNS)

        locations.append(Location(
            address=addr,
            source_url=source_url,
            is_brand_owned=not is_third_party,
            has_hours=has_hours,
            is_office_only=is_office,
            context_snippet=context[:200],
        ))

    return locations


def phase2(result: ValidationResult) -> ValidationResult:
    if result.phase1_status == "INELIGIBLE":
        result.phase2_status = "NO RETAIL"
        return result

    base = _base_url(result.domain)
    subpages_checked = []
    all_location_text = ""
    all_soups: list[tuple[str, BeautifulSoup]] = []
    js_locator_detected = False

    homepage_soup = _fetch(base)
    if homepage_soup:
        all_soups.append((base, homepage_soup))
        all_location_text += " " + _visible_text_lower(homepage_soup)

    for subpage in LOCATION_SUBPAGES:
        url = base + subpage
        soup = _fetch(url)
        if soup:
            subpages_checked.append(url)
            all_soups.append((url, soup))
            all_location_text += " " + _visible_text_lower(soup)
            if _detect_js_store_locator(soup):
                js_locator_detected = True

    result.reasoning_parts.append(
        f"Phase 2 subpages checked: {', '.join(subpages_checked) or 'none accessible'}."
    )

    # Try Shopify store locator API
    api_stores = _try_shopify_api(base)
    api_locations = _extract_locations_from_api(api_stores, base + "/api", result.name)

    # Try extracting from inline JSON in page scripts
    for source_url, soup in all_soups:
        if _is_location_page(source_url):
            inline_stores = _extract_inline_json_stores(soup)
            api_locations.extend(
                _extract_locations_from_api(inline_stores, source_url, result.name)
            )

    all_locations: list[Location] = list(api_locations)
    seen_addrs = {re.sub(r"\s+", " ", l.address.lower()) for l in all_locations}

    # Extract from structured HTML on location-relevant pages
    for source_url, soup in all_soups:
        if not _is_location_page(source_url) and source_url != base:
            continue

        structured = _extract_structured_locations(soup, source_url, result.name)
        for loc in structured:
            norm = re.sub(r"\s+", " ", loc.address.lower())
            if norm not in seen_addrs:
                seen_addrs.add(norm)
                all_locations.append(loc)

    # Fall back to text-based address extraction on location pages
    if not all_locations:
        for source_url, soup in all_soups:
            if not _is_location_page(source_url):
                continue
            text = _visible_text(soup)
            text_locs = _extract_addresses_from_text(text, source_url, result.name)
            for loc in text_locs:
                norm = re.sub(r"\s+", " ", loc.address.lower())
                if norm not in seen_addrs:
                    seen_addrs.add(norm)
                    all_locations.append(loc)

    # Check footer for store addresses (many single-location stores only list
    # their address in the site footer)
    if not all_locations and homepage_soup:
        for footer in homepage_soup.find_all("footer"):
            footer_text = _visible_text(footer)
            footer_locs = _extract_addresses_from_text(footer_text, base, result.name)
            for loc in footer_locs:
                norm = re.sub(r"\s+", " ", loc.address.lower())
                if norm not in seen_addrs:
                    seen_addrs.add(norm)
                    all_locations.append(loc)

    retail_signal_count = sum(1 for s in RETAIL_SIGNALS if s in all_location_text)
    third_party_page = any(s in all_location_text for s in
                          ["stockist", "find a retailer", "where to buy",
                           "authorized dealer", "retail partner"])

    # Page appears to be a stockist/third-party locator: flag all non-hours
    # addresses from that page as third-party
    if third_party_page:
        for loc in all_locations:
            if not loc.has_hours:
                loc.is_brand_owned = False

    valid_locations = [
        loc for loc in all_locations
        if loc.is_brand_owned and not loc.is_office_only
    ]

    # Relaxed retry: office with hours in a page with retail signals
    if not valid_locations and all_locations and retail_signal_count >= 2:
        for loc in all_locations:
            if loc.is_office_only and loc.has_hours:
                valid_locations.append(loc)

    result.locations = valid_locations
    result.num_locations = len(valid_locations)

    if valid_locations:
        result.phase2_status = "HAS RETAIL"
        addr_list = [f"{l.address} (from {l.source_url})" for l in valid_locations[:10]]
        truncated = f" (+{len(valid_locations) - 10} more)" if len(valid_locations) > 10 else ""
        result.reasoning_parts.append(
            f"Found {len(valid_locations)} brand-owned location(s): "
            f"{'; '.join(addr_list)}{truncated}."
        )
    else:
        result.phase2_status = "NO RETAIL"
        third_party_count = sum(1 for l in all_locations if not l.is_brand_owned)
        office_count = sum(1 for l in all_locations if l.is_office_only)
        js_note = ""
        if js_locator_detected:
            js_note = (
                " JS-powered store locator detected — store data may be loaded "
                "dynamically and not visible in static HTML."
            )
        result.reasoning_parts.append(
            f"No brand-owned retail locations found. "
            f"Total addresses scanned: {len(all_locations)} "
            f"(third-party: {third_party_count}, office-only: {office_count}). "
            f"Retail signals: {retail_signal_count}. "
            f"Third-party locator page: {third_party_page}.{js_note}"
        )

    return result


# ---------------------------------------------------------------------------
# Phase 3 – Revenue Prediction
# ---------------------------------------------------------------------------

def phase3(result: ValidationResult) -> ValidationResult:
    if result.num_locations == 0:
        return result

    products_lower = result.products.lower()

    if "jewelry" in products_lower or "luxury" in products_lower:
        benchmark = BENCHMARKS["luxury_jewelry"]
        sqft = SQFT_DEFAULTS["boutique_gallery"]
        category = "luxury/jewelry"
    elif any(kw in products_lower for kw in ["beauty", "skincare", "cosmetic"]):
        benchmark = BENCHMARKS["beauty_skincare"]
        sqft = SQFT_DEFAULTS["boutique_gallery"]
        category = "beauty/skincare"
    elif any(kw in products_lower for kw in ["apparel", "fashion", "footwear"]):
        benchmark = BENCHMARKS["specialty_apparel"]
        sqft = SQFT_DEFAULTS["standard_retail"]
        category = "specialty apparel"
    elif "furniture" in products_lower:
        benchmark = BENCHMARKS["furniture_home"]
        sqft = SQFT_DEFAULTS["furniture_showroom"]
        category = "furniture/home goods"
    elif "home goods" in products_lower:
        benchmark = BENCHMARKS["furniture_home"]
        sqft = SQFT_DEFAULTS["standard_retail"]
        category = "home goods"
    elif "art" in products_lower or "gallery" in products_lower:
        benchmark = BENCHMARKS["art_gallery"]
        sqft = SQFT_DEFAULTS["boutique_gallery"]
        category = "art gallery"
    elif "adult" in products_lower:
        benchmark = BENCHMARKS["adult_novelty"]
        sqft = SQFT_DEFAULTS["standard_retail"]
        category = "adult novelty"
    elif any(kw in products_lower for kw in ["food", "beverage", "coffee", "bakery"]):
        benchmark = BENCHMARKS["food_beverage"]
        sqft = SQFT_DEFAULTS["boutique_gallery"]
        category = "food & beverage"
    else:
        benchmark = BENCHMARKS["general_retail"]
        sqft = SQFT_DEFAULTS["standard_retail"]
        category = "general retail"

    n = result.num_locations

    if n >= 10:
        traffic_mult = 1.3
        confidence = "Medium"
    elif n >= 3:
        traffic_mult = 1.0
        confidence = "Medium"
    else:
        traffic_mult = 0.85
        confidence = "Low"

    rev_low = n * sqft * benchmark[0] * traffic_mult
    rev_high = n * sqft * benchmark[1] * traffic_mult

    result.phase3_revenue_low = rev_low
    result.phase3_revenue_high = rev_high
    result.phase3_confidence = confidence

    result.reasoning_parts.append(
        f"Phase 3: {category} benchmark ${benchmark[0]}–${benchmark[1]}/sqft, "
        f"est. {sqft} sqft/location, traffic multiplier {traffic_mult}x. "
        f"Formula: {n} loc × {sqft} sqft × ${benchmark[0]}–${benchmark[1]} × {traffic_mult} = "
        f"{_fmt_currency(rev_low)}–{_fmt_currency(rev_high)} ({confidence} confidence)."
    )

    return result


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------

def validate_business(name: str, domain: str) -> ValidationResult:
    print(f"\n{'='*60}", file=sys.stderr)
    print(f"  Validating: {name} ({domain})", file=sys.stderr)
    print(f"{'='*60}", file=sys.stderr)

    print("\n--- Phase 1: Eligibility Screen ---", file=sys.stderr)
    result = phase1(name, domain)
    print(f"  Status: {result.phase1_status}", file=sys.stderr)
    print(f"  Products: {result.products}", file=sys.stderr)
    if result.phase1_status == "INELIGIBLE":
        print(f"  Reason: {result.phase1_reason}", file=sys.stderr)
        return result

    print("\n--- Phase 2: Retail Location Check ---", file=sys.stderr)
    result = phase2(result)
    print(f"  Status: {result.phase2_status}", file=sys.stderr)
    print(f"  Locations: {result.num_locations}", file=sys.stderr)
    if result.num_locations == 0:
        return result

    print("\n--- Phase 3: Revenue Prediction ---", file=sys.stderr)
    result = phase3(result)
    print(f"  Revenue: {result.predicted_revenue}", file=sys.stderr)

    return result


# ---------------------------------------------------------------------------
# Thinking-protocol output
# ---------------------------------------------------------------------------

def print_thinking(result: ValidationResult):
    print(f"\n<thinking_phase1>")
    print(f"Website accessible: {'yes' if result.website_accessible else 'no'}")
    print(f"Products sold: {result.products}")
    print(f"Phase 1 result: {result.phase1_status}")
    if result.phase1_reason:
        print(f"Reason: {result.phase1_reason}")
    print(f"</thinking_phase1>")

    if result.phase1_status != "INELIGIBLE":
        print(f"\n<thinking_phase2>")
        locs = result.locations
        if locs:
            for loc in locs[:15]:
                print(f"  - {loc.address} (brand-owned={loc.is_brand_owned}, "
                      f"hours={loc.has_hours}, office-only={loc.is_office_only})")
            if len(locs) > 15:
                print(f"  ... and {len(locs) - 15} more")
        print(f"Phase 2 result: {result.phase2_status} (count: {result.num_locations})")
        print(f"</thinking_phase2>")

    if result.num_locations > 0:
        print(f"\n<thinking_phase3>")
        print(f"Product catalog: {result.products}")
        print(f"Revenue estimate: {result.predicted_revenue}")
        print(f"</thinking_phase3>")


# ---------------------------------------------------------------------------
# CSV output
# ---------------------------------------------------------------------------

CSV_HEADERS = [
    "Name", "Website", "Number of Retail Locations",
    "Predicted Revenue", "Product Type", "Reasoning",
]


def format_csv_row(result: ValidationResult) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(result.to_csv_row())
    return buf.getvalue().strip()


def write_csv_file(results: list[ValidationResult], path: str):
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(CSV_HEADERS)
        for r in results:
            w.writerow(r.to_csv_row())
    print(f"\nResults written to {path}", file=sys.stderr)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Retail Location Validation Agent – three-phase funnel "
                    "for Shopify POS sales-team outreach.",
    )
    parser.add_argument("name", nargs="?", help="Business name")
    parser.add_argument("domain", nargs="?", help="Website domain (e.g. example.com)")
    parser.add_argument("--batch", "-b", help="Path to input CSV (columns: name, domain)")
    parser.add_argument("-o", "--output", default="results.csv",
                        help="Output CSV path (default: results.csv)")
    args = parser.parse_args()

    results: list[ValidationResult] = []

    if args.batch:
        with open(args.batch) as f:
            reader = csv.reader(f)
            for row in reader:
                if len(row) < 2:
                    continue
                bname, bdomain = row[0].strip(), row[1].strip()
                if not bname or bname.lower() == "name":
                    continue
                r = validate_business(bname, bdomain)
                print_thinking(r)
                results.append(r)
    elif args.name and args.domain:
        r = validate_business(args.name, args.domain)
        print_thinking(r)
        results.append(r)
    else:
        parser.error("Provide either (name + domain) or --batch input.csv")

    if results:
        write_csv_file(results, args.output)

        print("\n<csv_output>")
        for r in results:
            print(format_csv_row(r))
        print("</csv_output>")


if __name__ == "__main__":
    main()
