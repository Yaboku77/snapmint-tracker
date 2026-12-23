import asyncio
import html
import logging
import re
from dataclasses import dataclass
from typing import Optional
from urllib.parse import urlencode, urljoin

import aiohttp
from bs4 import BeautifulSoup

from config import (
    EMIS_BASE_URL,
    EMIS_EMAIL,
    EMIS_PASSWORD,
    EMIS_PRODUCT_TYPES,
    REQUEST_TIMEOUT_SECONDS,
)

logger = logging.getLogger(__name__)

EMIS_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-IN,en;q=0.9",
}


def format_price_value(value: float) -> str:
    """Format a price without trailing .0 when it is a whole number."""
    rounded = round(float(value), 2)
    if abs(rounded - round(rounded)) < 1e-6:
        return str(int(round(rounded)))
    return f"{rounded:.2f}".rstrip("0").rstrip(".")


def _parse_number(raw: str) -> Optional[float]:
    if raw is None:
        return None
    cleaned = str(raw).replace("₹", "").replace(",", "").strip()
    if not cleaned or cleaned.upper() in ("NA", "N/A", "NONE", "-"):
        return None
    m = re.search(r"-?\d+(?:\.\d+)?", cleaned)
    if not m:
        return None
    try:
        return float(m.group(0))
    except ValueError:
        return None


def _parse_int(raw: str) -> Optional[int]:
    num = _parse_number(raw)
    if num is None:
        return None
    return int(round(num))


def compute_next_cost_price(
    current_cost: float,
    min_cost: float,
    step_amount: float,
) -> Optional[float]:
    """
    Compute the next lowered cost price using the live EMIS cost price.
    - Returns None if current_cost is already <= min_cost, or step/min are invalid.
    - Clamps to min_cost if (current_cost - step_amount) would drop below min_cost.
    """
    if current_cost <= 0 or min_cost <= 0 or step_amount <= 0:
        return None
    if current_cost <= min_cost + 1e-6:
        return None

    candidate = round(current_cost - step_amount, 2)
    if candidate < min_cost:
        candidate = round(min_cost, 2)
    if candidate >= current_cost - 1e-6 or candidate <= 0:
        return None
    return candidate


@dataclass
class EmisProduct:
    product_type: str
    product_master_type: str
    sku: str
    title: str
    snapmint_url: str
    category: str
    brand: str
    mrp_raw: str
    selling_price_raw: str
    cost_price_raw: str
    mrp: Optional[float]
    selling_price: Optional[float]
    cost_price: Optional[float]
    buybox_cost_raw: str
    quantity: Optional[int]
    stock_status: str
    csrf_token: str

    @property
    def is_in_stock(self) -> bool:
        status = (self.stock_status or "").strip().lower()
        if any(bad in status for bad in ("out of stock", "out-of-stock", "unavailable", "sold out")):
            return False
        if self.quantity is None or self.quantity <= 0:
            return False
        return "in stock" in status or status == ""


@dataclass
class UpdatePriceResult:
    ok: bool
    dry_run: bool
    sku: str
    old_cost: Optional[float]
    new_cost: float
    verified_cost: Optional[float]
    message: str
    payload: Optional[dict[str, str]] = None


def _extract_csrf_token(soup: BeautifulSoup, form_id: Optional[str] = None) -> str:
    if form_id:
        form = soup.find("form", id=form_id)
        if form:
            tok = form.find("input", attrs={"name": "authenticity_token"})
            if tok and tok.get("value"):
                return html.unescape(str(tok["value"]))

    meta = soup.find("meta", attrs={"name": "csrf-token"})
    if meta and meta.get("content"):
        return html.unescape(str(meta["content"]))

    any_tok = soup.find("input", attrs={"name": "authenticity_token"})
    if any_tok and any_tok.get("value"):
        return html.unescape(str(any_tok["value"]))
    return ""


def _header_index_map(table) -> dict[str, int]:
    mapping: dict[str, int] = {}
    thead = table.find("thead")
    if not thead:
        return mapping
    header_row = thead.find("tr")
    if not header_row:
        return mapping
    for idx, th in enumerate(header_row.find_all(["th", "td"])):
        key = re.sub(r"\s+", " ", th.get_text(" ", strip=True)).strip().lower()
        if key:
            mapping[key] = idx
    return mapping


def _find_col(headers: dict[str, int], needles: tuple[str, ...], fallback: int) -> int:
    for h_text, idx in headers.items():
        if any(n in h_text for n in needles):
            return idx
    return fallback


def normalize_sku_key(raw: str) -> str:
    """Normalize SKU for safe case/whitespace-insensitive matching (handles NBSP, spaces, +, parens)."""
    return re.sub(r"\s+", " ", (raw or "").replace("\xa0", " ")).strip().upper()


def _cell_text(tds: list, idx: int) -> str:
    if idx < 0 or idx >= len(tds):
        return ""
    return re.sub(r"\s+", " ", tds[idx].get_text(" ", strip=True)).strip()


def _extract_flash_message(soup: BeautifulSoup) -> str:
    parts: list[str] = []
    for el in soup.select(".alert, .notice, #flash_notice, #flash_alert, .toast"):
        txt = re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip()
        if txt and txt not in parts:
            parts.append(txt)
    return " | ".join(parts)[:300]


def _is_login_page(html_text: str, final_url: str = "") -> bool:
    if "/merchant_users/sign_in" in (final_url or ""):
        return True
    return 'id="merchant_login"' in html_text or 'name="merchant_user[email]"' in html_text


def parse_product_list_html(
    html_text: str,
    target_sku: str,
    product_type: str = "Electronics",
) -> tuple[Optional[EmisProduct], Optional[str]]:
    """
    Parse EMIS /merchants/product_list HTML and return the exact SKU match.
    Returns (EmisProduct, None) or (None, error_message).
    """
    if _is_login_page(html_text):
        return None, "SESSION_EXPIRED"

    soup = BeautifulSoup(html_text, "html.parser")
    table = soup.find("table", id="datatable_products")
    if not table:
        return None, "EMIS product table (#datatable_products) not found"

    headers = _header_index_map(table)
    col_name = _find_col(headers, ("product name",), 1)
    col_cat = _find_col(headers, ("category",), 2)
    col_brand = _find_col(headers, ("brand",), 3)
    col_sku = _find_col(headers, ("sku",), 4)
    col_mrp = _find_col(headers, ("mrp",), 5)
    col_selling = _find_col(headers, ("selling price",), 6)
    col_cost = _find_col(headers, ("your cost price", "cost price"), 7)
    col_buybox = _find_col(headers, ("buybox", "transfer price"), 8)
    col_qty = _find_col(headers, ("quantity",), 9)
    col_stock = _find_col(headers, ("stock status",), 12)

    csrf_token = _extract_csrf_token(soup, form_id="priceUpdateForm")
    tbody = table.find("tbody")
    rows = tbody.find_all("tr") if tbody else []

    wanted = normalize_sku_key(target_sku)
    matches: list[EmisProduct] = []

    for tr in rows:
        tds = tr.find_all("td")
        if len(tds) < 10:
            continue

        row_sku = _cell_text(tds, col_sku)
        # Prefer exact data-sku from Update Price trigger when present, normalized for comparison.
        price_trigger = tr.find("a", href="#updatePriceModal")
        if not price_trigger:
            for a in tr.find_all("a"):
                if "update price" in a.get_text(" ", strip=True).lower():
                    price_trigger = a
                    break

        raw_trigger_sku = (
            str(price_trigger["data-sku"])
            if price_trigger and price_trigger.get("data-sku") is not None
            else row_sku
        )
        if normalize_sku_key(row_sku) != wanted and normalize_sku_key(raw_trigger_sku) != wanted:
            continue

        # Product name + public snapmint.com URL
        title = _cell_text(tds, col_name)
        snapmint_url = ""
        if col_name < len(tds):
            link = tds[col_name].find("a", href=True)
            if link:
                snapmint_url = str(link["href"]).strip()

        # Update Price modal trigger attributes (authoritative values for POST /merchants/update_price)
        product_master_type = "product_master_merchant"
        mrp_raw = _cell_text(tds, col_mrp)
        selling_raw = _cell_text(tds, col_selling)
        cost_raw = _cell_text(tds, col_cost)
        exact_sku = raw_trigger_sku if raw_trigger_sku else row_sku

        if price_trigger:
            product_master_type = str(
                price_trigger.get("data-type") or product_master_type
            ).strip()
            if price_trigger.get("data-mrp") is not None:
                mrp_raw = str(price_trigger["data-mrp"]).strip()
            if price_trigger.get("data-price") is not None:
                selling_raw = str(price_trigger["data-price"]).strip()
            if price_trigger.get("data-cost-price") is not None:
                cost_raw = str(price_trigger["data-cost-price"]).strip()

        buybox_raw = _cell_text(tds, col_buybox) or "NA"
        qty_raw = _cell_text(tds, col_qty)
        stock_status = _cell_text(tds, col_stock)

        matches.append(
            EmisProduct(
                product_type=product_type,
                product_master_type=product_master_type,
                sku=exact_sku,
                title=title,
                snapmint_url=snapmint_url,
                category=_cell_text(tds, col_cat),
                brand=_cell_text(tds, col_brand),
                mrp_raw=mrp_raw,
                selling_price_raw=selling_raw,
                cost_price_raw=cost_raw,
                mrp=_parse_number(mrp_raw),
                selling_price=_parse_number(selling_raw),
                cost_price=_parse_number(cost_raw),
                buybox_cost_raw=buybox_raw,
                quantity=_parse_int(qty_raw),
                stock_status=stock_status,
                csrf_token=csrf_token,
            )
        )

    if not matches:
        return None, f"SKU '{target_sku}' not found under {product_type}"
    if len(matches) > 1:
        return None, f"Ambiguous SKU '{target_sku}': {len(matches)} exact rows matched"
    return matches[0], None


class EmisClient:
    """Async aiohttp client for Snapmint EMIS merchant admin panel."""

    def __init__(
        self,
        base_url: str = EMIS_BASE_URL,
        email: str = EMIS_EMAIL,
        password: str = EMIS_PASSWORD,
        product_types: Optional[list[str]] = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.email = email
        self.password = password
        self.product_types = product_types or list(EMIS_PRODUCT_TYPES)
        self._session: Optional[aiohttp.ClientSession] = None
        self._lock = asyncio.Lock()
        self._logged_in = False

    def is_configured(self) -> bool:
        return bool(self.email and self.password and self.email != "YOUR_EMIS_EMAIL")

    async def _ensure_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            jar = aiohttp.CookieJar(unsafe=False)
            timeout = aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_SECONDS)
            self._session = aiohttp.ClientSession(
                cookie_jar=jar,
                timeout=timeout,
                headers=EMIS_HEADERS,
            )
            self._logged_in = False
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()
        self._session = None
        self._logged_in = False

    async def _login_unlocked(self) -> tuple[bool, str]:
        if not self.is_configured():
            return False, "EMIS_EMAIL / EMIS_PASSWORD not configured in .env"

        session = await self._ensure_session()
        sign_in_url = f"{self.base_url}/merchant_users/sign_in"

        try:
            async with session.get(sign_in_url, allow_redirects=True) as resp:
                if resp.status != 200:
                    return False, f"Sign-in page returned HTTP {resp.status}"
                page_html = await resp.text()
                if not _is_login_page(page_html, str(resp.url)):
                    self._logged_in = True
                    return True, "Already signed in"

            soup = BeautifulSoup(page_html, "html.parser")
            token = _extract_csrf_token(soup, form_id="merchant_login")
            if not token:
                return False, "CSRF authenticity_token not found on EMIS sign-in page"

            payload = {
                "utf8": "✓",
                "authenticity_token": token,
                "merchant_user[email]": self.email,
                "merchant_user[password]": self.password,
            }
            async with session.post(
                sign_in_url,
                data=payload,
                headers={"Referer": sign_in_url},
                allow_redirects=True,
            ) as post_resp:
                body = await post_resp.text()
                final_url = str(post_resp.url)
                if _is_login_page(body, final_url):
                    flash = _extract_flash_message(BeautifulSoup(body, "html.parser"))
                    return False, f"EMIS login rejected{': ' + flash if flash else ''}"
                if post_resp.status >= 400:
                    return False, f"EMIS login returned HTTP {post_resp.status}"

            self._logged_in = True
            logger.info("Authenticated with EMIS merchant panel as %s", self.email)
            return True, "OK"
        except Exception as exc:
            self._logged_in = False
            return False, f"EMIS login error: {exc}"

    async def _fetch_product_list_unlocked(
        self,
        sku: str,
        product_type: str,
    ) -> tuple[Optional[str], Optional[str]]:
        if not self._logged_in:
            ok, err = await self._login_unlocked()
            if not ok:
                return None, err

        session = await self._ensure_session()
        params = urlencode(
            {
                "utf8": "✓",
                "product_type": product_type,
                "category_name": "",
                "brand_name": "",
                "sku": sku.strip(),
                "quantity_type": "=",
                "quantity_value": "",
            }
        )
        url = f"{self.base_url}/merchants/product_list?{params}"

        for attempt in range(2):
            try:
                async with session.get(
                    url,
                    headers={"Cache-Control": "no-cache", "Pragma": "no-cache"},
                    allow_redirects=True,
                ) as resp:
                    if resp.status >= 400:
                        return None, f"EMIS product_list HTTP {resp.status}"
                    page_html = await resp.text()
                    final_url = str(resp.url)

                if _is_login_page(page_html, final_url):
                    self._logged_in = False
                    if attempt == 0:
                        ok, err = await self._login_unlocked()
                        if not ok:
                            return None, err
                        continue
                    return None, "EMIS session expired after re-login"
                return page_html, None
            except Exception as exc:
                return None, f"EMIS request failed: {exc}"
        return None, "EMIS session error"

    async def _get_product_unlocked(
        self,
        sku: str,
        product_types: Optional[list[str]] = None,
    ) -> tuple[Optional[EmisProduct], Optional[str]]:
        types_to_try = product_types or self.product_types or ["Electronics"]
        last_err = f"SKU '{sku}' not found"
        for ptype in types_to_try:
            page_html, err = await self._fetch_product_list_unlocked(sku, ptype)
            if err:
                return None, err
            product, parse_err = parse_product_list_html(page_html or "", sku, ptype)
            if product:
                return product, None
            if parse_err == "SESSION_EXPIRED":
                self._logged_in = False
                return None, "EMIS session expired"
            if parse_err and "Ambiguous" in parse_err:
                return None, parse_err
            if parse_err:
                last_err = parse_err
        return None, last_err

    async def get_product_by_sku(
        self,
        sku: str,
        product_types: Optional[list[str]] = None,
    ) -> tuple[Optional[EmisProduct], Optional[str]]:
        async with self._lock:
            return await self._get_product_unlocked(sku, product_types=product_types)

    async def fetch_all_catalog_rows(
        self,
        product_types: Optional[list[str]] = None,
        max_pages: int = 120,
    ) -> tuple[list[dict], Optional[str]]:
        """Read-only full EMIS catalog sync across product_types."""
        async with self._lock:
            if not self._logged_in:
                ok, err = await self._login_unlocked()
                if not ok:
                    return [], err
            session = await self._ensure_session()
            types_to_fetch = product_types or self.product_types or ["Electronics"]
            items: list[dict] = []
            seen: set[str] = set()

            for ptype in types_to_fetch:
                for page in range(1, max_pages + 1):
                    params = urlencode(
                        {
                            "utf8": "✓",
                            "product_type": ptype,
                            "category_name": "",
                            "brand_name": "",
                            "sku": "",
                            "quantity_type": "=",
                            "quantity_value": "",
                            "page": page,
                        }
                    )
                    url = f"{self.base_url}/merchants/product_list?{params}"
                    page_html = ""
                    for attempt in range(2):
                        try:
                            async with session.get(
                                url,
                                headers={"Cache-Control": "no-cache", "Pragma": "no-cache"},
                                allow_redirects=True,
                            ) as resp:
                                if resp.status >= 400:
                                    return items, f"EMIS product_list HTTP {resp.status}"
                                page_html = await resp.text()
                                final_url = str(resp.url)
                            if _is_login_page(page_html, final_url):
                                self._logged_in = False
                                if attempt == 0:
                                    ok, err = await self._login_unlocked()
                                    if not ok:
                                        return items, err
                                    continue
                                return items, "EMIS session expired"
                            break
                        except Exception as exc:
                            return items, f"EMIS catalog sync failed: {exc}"

                    soup = BeautifulSoup(page_html, "html.parser")
                    table = soup.find("table", id="datatable_products")
                    if not table:
                        break
                    headers = _header_index_map(table)
                    col_name = _find_col(headers, ("product name",), 1)
                    col_cat = _find_col(headers, ("category",), 2)
                    col_brand = _find_col(headers, ("brand",), 3)
                    col_sku = _find_col(headers, ("sku",), 4)
                    col_mrp = _find_col(headers, ("mrp",), 5)
                    col_selling = _find_col(headers, ("selling price",), 6)
                    col_cost = _find_col(headers, ("your cost price", "cost price"), 7)
                    col_buybox = _find_col(headers, ("buybox", "transfer price"), 8)
                    col_qty = _find_col(headers, ("quantity",), 9)
                    col_dim = _find_col(headers, ("dimension",), 10)
                    col_wt = _find_col(headers, ("weight",), 11)
                    col_stock = _find_col(headers, ("stock status",), 12)
                    col_hsn = _find_col(headers, ("hsn",), 13)
                    col_gst = _find_col(headers, ("gst",), 14)

                    tbody = table.find("tbody")
                    rows = tbody.find_all("tr") if tbody else []
                    added_on_page = 0
                    for tr in rows:
                        tds = tr.find_all("td")
                        if len(tds) < 10:
                            continue
                        price_trigger = tr.find("a", href="#updatePriceModal")
                        if not price_trigger:
                            continue
                        qty_trigger = tr.find("a", href="#updateQuantityModal")
                        sku = (
                            str(price_trigger["data-sku"]).strip()
                            if price_trigger.get("data-sku") is not None
                            else _cell_text(tds, col_sku)
                        )
                        snap_url = ""
                        if col_name < len(tds):
                            link = tds[col_name].find("a", href=True)
                            if link:
                                snap_url = str(link["href"]).strip().split("?")[0].split("#")[0].rstrip("/")
                        dk = f"{ptype}|{normalize_sku_key(sku)}|{snap_url.lower()}"
                        if dk in seen:
                            continue
                        seen.add(dk)
                        added_on_page += 1
                        items.append(
                            {
                                "product_type": ptype,
                                "product_master_type": str(price_trigger.get("data-type") or "product_master_merchant").strip(),
                                "title": _cell_text(tds, col_name),
                                "url": snap_url,
                                "category": _cell_text(tds, col_cat),
                                "brand": _cell_text(tds, col_brand),
                                "sku": sku,
                                "mrp": str(price_trigger.get("data-mrp") or _cell_text(tds, col_mrp)).strip(),
                                "selling_price": str(price_trigger.get("data-price") or _cell_text(tds, col_selling)).strip(),
                                "cost_price": str(price_trigger.get("data-cost-price") or _cell_text(tds, col_cost)).strip(),
                                "buybox_cost": _cell_text(tds, col_buybox) or "NA",
                                "quantity": (
                                    str(qty_trigger.get("data-quantity")).strip()
                                    if qty_trigger and qty_trigger.get("data-quantity") is not None
                                    else _cell_text(tds, col_qty)
                                ),
                                "dimensions": _cell_text(tds, col_dim),
                                "weight": _cell_text(tds, col_wt),
                                "stock_status": _cell_text(tds, col_stock),
                                "hsn_code": _cell_text(tds, col_hsn),
                                "gst": _cell_text(tds, col_gst),
                                "image_url": "",
                            }
                        )
                    if added_on_page == 0:
                        break
            return items, None

    async def update_cost_price(
        self,
        sku: str,
        new_cost_price: float,
        *,
        min_cost_price: float,
        expected_current_cost: Optional[float] = None,
        dry_run: bool = True,
        product_types: Optional[list[str]] = None,
    ) -> UpdatePriceResult:
        """
        Safely lower a product's Cost Price on EMIS with strict guards:
        - Must exist as a single exact SKU match
        - Must be In Stock with quantity > 0
        - Must stay >= min_cost_price and strictly lower than current live cost
        - Preserves MRP, Selling Price, and Type exactly from the live modal link
        - Re-fetches EMIS after live POST to verify the new Cost Price saved
        """
        async with self._lock:
            product, err = await self._get_product_unlocked(sku, product_types=product_types)
            if err or not product:
                return UpdatePriceResult(
                    ok=False,
                    dry_run=dry_run,
                    sku=sku,
                    old_cost=None,
                    new_cost=new_cost_price,
                    verified_cost=None,
                    message=err or "SKU not found",
                )

            if not product.is_in_stock:
                return UpdatePriceResult(
                    ok=False,
                    dry_run=dry_run,
                    sku=product.sku,
                    old_cost=product.cost_price,
                    new_cost=new_cost_price,
                    verified_cost=product.cost_price,
                    message=(
                        f"Blocked: product is not in stock "
                        f"(Status='{product.stock_status}', Qty={product.quantity})"
                    ),
                )

            if product.cost_price is None or product.cost_price <= 0:
                return UpdatePriceResult(
                    ok=False,
                    dry_run=dry_run,
                    sku=product.sku,
                    old_cost=product.cost_price,
                    new_cost=new_cost_price,
                    verified_cost=None,
                    message=f"Blocked: invalid live cost price '{product.cost_price_raw}'",
                )

            if (
                expected_current_cost is not None
                and abs(product.cost_price - expected_current_cost) > 0.01
            ):
                return UpdatePriceResult(
                    ok=False,
                    dry_run=dry_run,
                    sku=product.sku,
                    old_cost=product.cost_price,
                    new_cost=new_cost_price,
                    verified_cost=product.cost_price,
                    message=(
                        f"Blocked: live cost changed on EMIS "
                        f"(expected ₹{format_price_value(expected_current_cost)}, "
                        f"found ₹{format_price_value(product.cost_price)})"
                    ),
                )

            if min_cost_price <= 0 or new_cost_price < min_cost_price - 1e-6:
                return UpdatePriceResult(
                    ok=False,
                    dry_run=dry_run,
                    sku=product.sku,
                    old_cost=product.cost_price,
                    new_cost=new_cost_price,
                    verified_cost=product.cost_price,
                    message=(
                        f"Blocked: target ₹{format_price_value(new_cost_price)} "
                        f"is below min ₹{format_price_value(min_cost_price)}"
                    ),
                )

            if new_cost_price >= product.cost_price - 1e-6:
                return UpdatePriceResult(
                    ok=False,
                    dry_run=dry_run,
                    sku=product.sku,
                    old_cost=product.cost_price,
                    new_cost=new_cost_price,
                    verified_cost=product.cost_price,
                    message=(
                        f"Blocked: target ₹{format_price_value(new_cost_price)} "
                        f"is not lower than live cost ₹{format_price_value(product.cost_price)}"
                    ),
                )

            if not product.csrf_token:
                return UpdatePriceResult(
                    ok=False,
                    dry_run=dry_run,
                    sku=product.sku,
                    old_cost=product.cost_price,
                    new_cost=new_cost_price,
                    verified_cost=None,
                    message="Blocked: CSRF authenticity_token missing on EMIS product page",
                )

            new_cost_str = format_price_value(new_cost_price)
            payload_fields = {
                "utf8": "✓",
                "type": product.product_master_type,
                "sku": product.sku,
                "mrp": product.mrp_raw,
                "price": product.selling_price_raw,
                "cost_price": new_cost_str,
            }

            if dry_run:
                return UpdatePriceResult(
                    ok=True,
                    dry_run=True,
                    sku=product.sku,
                    old_cost=product.cost_price,
                    new_cost=float(new_cost_str),
                    verified_cost=product.cost_price,
                    message=(
                        f"DRY RUN: would POST /merchants/update_price with "
                        f"cost_price={new_cost_str} (from ₹{format_price_value(product.cost_price)})"
                    ),
                    payload=payload_fields,
                )

            session = await self._ensure_session()
            post_url = urljoin(self.base_url + "/", "merchants/update_price")
            form_data = aiohttp.FormData()
            form_data.add_field("utf8", "✓")
            form_data.add_field("authenticity_token", product.csrf_token)
            form_data.add_field("type", product.product_master_type)
            form_data.add_field("sku", product.sku)
            form_data.add_field("mrp", product.mrp_raw)
            form_data.add_field("price", product.selling_price_raw)
            form_data.add_field("cost_price", new_cost_str)

            referer = (
                f"{self.base_url}/merchants/product_list?"
                + urlencode(
                    {
                        "utf8": "✓",
                        "product_type": product.product_type,
                        "category_name": "",
                        "brand_name": "",
                        "sku": product.sku,
                        "quantity_type": "=",
                        "quantity_value": "",
                    }
                )
            )

            try:
                async with session.post(
                    post_url,
                    data=form_data,
                    headers={"Referer": referer},
                    allow_redirects=True,
                ) as resp:
                    body = await resp.text()
                    final_url = str(resp.url)
                    if _is_login_page(body, final_url):
                        self._logged_in = False
                        return UpdatePriceResult(
                            ok=False,
                            dry_run=False,
                            sku=product.sku,
                            old_cost=product.cost_price,
                            new_cost=float(new_cost_str),
                            verified_cost=None,
                            message="EMIS session expired during update_price POST",
                            payload=payload_fields,
                        )
                    if resp.status >= 400:
                        flash = _extract_flash_message(BeautifulSoup(body, "html.parser"))
                        return UpdatePriceResult(
                            ok=False,
                            dry_run=False,
                            sku=product.sku,
                            old_cost=product.cost_price,
                            new_cost=float(new_cost_str),
                            verified_cost=None,
                            message=f"EMIS update_price HTTP {resp.status}{': ' + flash if flash else ''}",
                            payload=payload_fields,
                        )
                    flash_note = _extract_flash_message(BeautifulSoup(body, "html.parser"))
            except Exception as exc:
                return UpdatePriceResult(
                    ok=False,
                    dry_run=False,
                    sku=product.sku,
                    old_cost=product.cost_price,
                    new_cost=float(new_cost_str),
                    verified_cost=None,
                    message=f"EMIS update_price error: {exc}",
                    payload=payload_fields,
                )

            # Re-fetch EMIS to verify the new cost price persisted.
            verified_prod, verify_err = await self._get_product_unlocked(
                product.sku,
                product_types=[product.product_type],
            )
            if verify_err or not verified_prod or verified_prod.cost_price is None:
                return UpdatePriceResult(
                    ok=False,
                    dry_run=False,
                    sku=product.sku,
                    old_cost=product.cost_price,
                    new_cost=float(new_cost_str),
                    verified_cost=None,
                    message=(
                        f"POST sent, but verification failed: {verify_err or 'missing cost'}"
                        + (f" ({flash_note})" if flash_note else "")
                    ),
                    payload=payload_fields,
                )

            target_num = float(new_cost_str)
            if abs(verified_prod.cost_price - target_num) > 0.01:
                return UpdatePriceResult(
                    ok=False,
                    dry_run=False,
                    sku=product.sku,
                    old_cost=product.cost_price,
                    new_cost=target_num,
                    verified_cost=verified_prod.cost_price,
                    message=(
                        f"EMIS did not save target cost ₹{new_cost_str}; "
                        f"live value is ₹{format_price_value(verified_prod.cost_price)}"
                        + (f" ({flash_note})" if flash_note else "")
                    ),
                    payload=payload_fields,
                )

            return UpdatePriceResult(
                ok=True,
                dry_run=False,
                sku=product.sku,
                old_cost=product.cost_price,
                new_cost=target_num,
                verified_cost=verified_prod.cost_price,
                message=(
                    f"Updated & verified ₹{format_price_value(product.cost_price)} → ₹{new_cost_str}"
                    + (f" ({flash_note})" if flash_note else "")
                ),
                payload=payload_fields,
            )
