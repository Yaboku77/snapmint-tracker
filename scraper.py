import json
import logging
import re
from typing import Any, Optional

import aiohttp
from bs4 import BeautifulSoup

from config import REQUEST_TIMEOUT_SECONDS, TARGET_SELLER, USE_PLAYWRIGHT_FALLBACK

logger = logging.getLogger(__name__)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-IN,en;q=0.9",
}

SELLER_JSON_KEYS = {
    "seller_name",
    "sellername",
    "merchant_name",
    "merchantname",
    "retailer_name",
    "retailername",
    "sold_by",
    "soldby",
    "vendor_name",
    "vendorname",
}


def clean_url(url: str) -> str:
    """Normalize a Snapmint product URL by stripping query params and trailing slash."""
    cleaned = url.strip().split("?")[0].split("#")[0].rstrip("/")
    return cleaned


def _slug_to_title(url: str) -> str:
    slug = url.rstrip("/").split("/")[-1]
    slug = re.sub(r"-on-emi$", "", slug, flags=re.IGNORECASE)
    return slug.replace("-", " ").strip()[:100] or "Snapmint Product"


def _extract_seller_from_dom(soup: BeautifulSoup) -> Optional[str]:
    """
    Target the exact Snapmint Sold By block:
    <div>
      <span>Sold By :</span>
      <button ...><div><span>Gadget Hub</span><span><svg/></span></div></button>
    </div>
    """
    sold_by_label_re = re.compile(r"^\s*Sold\s*By\s*:?\s*$", re.IGNORECASE)

    for label_tag in soup.find_all(["span", "div", "p", "label", "strong"]):
        label_text = " ".join(label_tag.get_text(" ", strip=True).split())
        if not sold_by_label_re.match(label_text):
            continue

        # 1. Check sibling <button> or sibling element right after "Sold By :"
        sibling = label_tag.find_next_sibling()
        if sibling:
            # Look inside nested spans (first non-empty text span, skipping SVG-only spans)
            for span in sibling.find_all("span"):
                txt = " ".join(span.get_text(" ", strip=True).split())
                if txt:
                    return txt
            sib_txt = " ".join(sibling.get_text(" ", strip=True).split())
            if sib_txt:
                return sib_txt

        # 2. Check parent container for a <button>
        parent = label_tag.parent
        if parent:
            btn = parent.find("button")
            if btn:
                for span in btn.find_all("span"):
                    txt = " ".join(span.get_text(" ", strip=True).split())
                    if txt:
                        return txt
                btn_txt = " ".join(btn.get_text(" ", strip=True).split())
                if btn_txt:
                    return btn_txt

            # Fallback: parent text minus "Sold By :"
            parent_txt = " ".join(parent.get_text(" ", strip=True).split())
            stripped = re.sub(r"^Sold\s*By\s*:?\s*", "", parent_txt, flags=re.IGNORECASE).strip()
            if stripped:
                return stripped

    return None


def _walk_json_for_seller(obj: Any) -> Optional[str]:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(k, str) and k.lower() in SELLER_JSON_KEYS:
                if isinstance(v, str) and v.strip():
                    return v.strip()
                if isinstance(v, dict):
                    for nested_key in ("name", "title", "display_name", "displayName"):
                        nv = v.get(nested_key)
                        if isinstance(nv, str) and nv.strip():
                            return nv.strip()
            found = _walk_json_for_seller(v)
            if found:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = _walk_json_for_seller(item)
            if found:
                return found
    return None


def _extract_seller_from_next_data(soup: BeautifulSoup) -> Optional[str]:
    next_script = soup.find("script", id="__NEXT_DATA__")
    if next_script and next_script.string:
        try:
            data = json.loads(next_script.string)
            return _walk_json_for_seller(data)
        except json.JSONDecodeError:
            pass
    return None


def parse_snapmint_html(html: str, url: str) -> dict[str, str]:
    """Parse title, Sold By seller, and price from Snapmint product HTML."""
    soup = BeautifulSoup(html, "html.parser")

    # Extract Next.js JSON seller before decomposing <script> tags
    next_data_seller = _extract_seller_from_next_data(soup)

    # Extract Product Title
    title = ""
    h1 = soup.find("h1")
    if h1:
        title = " ".join(h1.get_text(" ", strip=True).split())
    if not title:
        og_title = soup.find("meta", property="og:title")
        if og_title and og_title.get("content"):
            title = " ".join(og_title["content"].split())
    if not title and soup.title and soup.title.string:
        title = " ".join(soup.title.string.split())
        title = re.sub(r"\s*\|\s*Snapmint.*$", "", title, flags=re.IGNORECASE)
    if not title:
        title = _slug_to_title(url)
    title = title[:120]

    # Extract Sold By seller
    seller = _extract_seller_from_dom(soup)
    if not seller and next_data_seller:
        seller = next_data_seller

    # Prepare plain text for regex fallback and price extraction
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    full_text = " ".join(soup.get_text(" ", strip=True).split())

    if not seller:
        seller_match = re.search(
            r"Sold\s*By\s*:\s*([A-Za-z0-9\s&.,'()-]+?)(?=\s*(?:Shipping|2 Days|Replacement|Buy on|Pay only|Delivery|EMI|View|\*|•|\||$))",
            full_text,
            re.IGNORECASE,
        )
        if seller_match:
            seller = seller_match.group(1).strip()
        elif TARGET_SELLER in full_text.upper():
            seller = TARGET_SELLER

    seller = " ".join(seller.split()) if seller else "UNKNOWN / NOT FOUND"

    # Extract Current Price
    price_match = re.search(r"₹\s?[\d,]+", full_text)
    price = price_match.group(0).replace(" ", "") if price_match else "N/A"

    # Extract Snapmint product image thumbnail URL if available
    img_match = re.search(
        r"https://images\.snapmint\.com/product_assets/images/[^\"'\s<>\\]+/(?:thumb|large|original)/[^\"'\s<>\\]+",
        html,
    )
    image_url = re.sub(r"/(?:large|original)/", "/thumb/", img_match.group(0)) if img_match else ""

    return {
        "title": title,
        "seller": seller,
        "price": price,
        "image_url": image_url,
    }


async def _fetch_html_playwright(url: str) -> tuple[Optional[str], Optional[str]]:
    """Optional headless browser fallback if Snapmint renders Sold By client-side."""
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return None, "Playwright not installed"

    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            context = await browser.new_context(
                user_agent=HEADERS["User-Agent"],
                locale="en-IN",
            )
            page = await context.new_page()
            await page.goto(url, wait_until="domcontentloaded", timeout=30000)
            try:
                await page.wait_for_selector("text=Sold By", timeout=12000)
            except Exception:
                await page.wait_for_timeout(3000)
            html = await page.content()
            await browser.close()
            return html, None
    except Exception as exc:
        return None, f"Playwright error: {exc}"


async def fetch_snapmint_seller(
    url: str,
    fresh: bool = False,
) -> tuple[Optional[dict[str, str]], Optional[str]]:
    """Fetch Snapmint product page and return ({title, seller, price}, error)."""
    normalized_url = clean_url(url)
    req_headers = dict(HEADERS)
    if fresh:
        req_headers["Cache-Control"] = "no-cache, no-store, max-age=0"
        req_headers["Pragma"] = "no-cache"

    try:
        timeout = aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_SECONDS)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(normalized_url, headers=req_headers) as response:
                if response.status != 200:
                    return None, f"HTTP {response.status}"
                html = await response.text()

        parsed = parse_snapmint_html(html, normalized_url)

        # If Sold By wasn't in initial HTML (CSR React page), optionally try Playwright
        if parsed["seller"] == "UNKNOWN / NOT FOUND" and USE_PLAYWRIGHT_FALLBACK:
            pw_html, pw_err = await _fetch_html_playwright(normalized_url)
            if pw_html:
                pw_parsed = parse_snapmint_html(pw_html, normalized_url)
                if pw_parsed["seller"] != "UNKNOWN / NOT FOUND":
                    return pw_parsed, None
            elif pw_err and pw_err != "Playwright not installed":
                logger.warning("Playwright fallback failed for %s: %s", normalized_url, pw_err)

        return parsed, None
    except Exception as exc:
        return None, str(exc)


def is_target_seller(seller: str) -> bool:
    """Case-insensitive check whether the seller matches TARGET_SELLER."""
    if not seller:
        return False
    return TARGET_SELLER in seller.strip().upper()
