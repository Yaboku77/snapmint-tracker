import asyncio
import csv
import hashlib
import hmac
import io
import json
import logging
import re
import time
from pathlib import Path
from typing import Any, Callable, Coroutine, Optional
from urllib.parse import parse_qsl

import aiohttp
from aiohttp import web

from config import (
    ADMIN_CHAT_IDS,
    AUTO_REPRICE_DRY_RUN,
    BOT_TOKEN,
    CHECK_INTERVAL_SECONDS,
    DEFAULT_PRICE_STEP,
    EMIS_BASE_URL,
    EMIS_CATALOG_FILE,
    IMAGES_CACHE_FILE,
    MAX_REPRICE_STEPS,
    REPRICE_WAIT_SECONDS,
    TARGET_SELLER,
    WEB_AUTH_TTL_SECONDS,
    WEB_DIR,
    WEB_HOST,
    WEB_LOCAL_URL,
    WEB_PORT,
    WEB_PUBLIC_URL,
)
from db import (
    add_reprice_log,
    authorize_user,
    delete_monitor,
    get_active_run_records,
    get_authorized_users,
    get_conn,
    get_monitor_by_id,
    get_monitors,
    get_recent_run_records,
    now_ist_str,
    request_stop_all_runs,
    request_stop_run,
    revoke_user,
    set_monitor_rule,
    update_monitor_check,
    update_monitor_emis_snapshot,
    upsert_monitor,
)
from emis_client import EmisClient, format_price_value, normalize_sku_key
from repricer import RepriceManager
from scraper import clean_url, fetch_snapmint_seller, is_target_seller

logger = logging.getLogger(__name__)

SESSION_COOKIE_NAME = "wexpo_session"
_ACTIVE_STATUSES = {"queued", "running", "waiting", "stopping"}
_PROXY_HEADERS = ("x-forwarded-for", "cf-connecting-ip", "x-real-ip", "forwarded")


def _norm_url(url: Any) -> str:
    if not url:
        return ""
    return clean_url(str(url))


def _norm_sku(sku: Any) -> str:
    return normalize_sku_key(str(sku or ""))


def _is_valid_snapmint_url(url: str) -> bool:
    return bool(re.match(r"^https?://(?:www\.)?snapmint\.com/p/", url, flags=re.IGNORECASE))


def _fmt_mtime(path: Path) -> str:
    if not path.exists():
        return "-"
    try:
        return time.strftime("%d-%b %H:%M:%S", time.localtime(path.stat().st_mtime))
    except Exception:
        return "-"


def verify_telegram_init_data(
    init_data: str,
    bot_token: str,
    max_age_seconds: int = WEB_AUTH_TTL_SECONDS,
) -> Optional[dict[str, Any]]:
    """
    Verify Telegram Mini App WebApp.initData using HMAC-SHA256.
    Returns parsed user dict (including numeric 'id') if valid and fresh, else None.
    """
    if not init_data or not bot_token or bot_token == "YOUR_TELEGRAM_BOT_TOKEN":
        return None
    try:
        pairs = parse_qsl(init_data, keep_blank_values=True)
        if not pairs:
            return None
        data_map = dict(pairs)
        received_hash = data_map.pop("hash", "")
        if not received_hash:
            return None

        auth_date_raw = data_map.get("auth_date", "")
        if not auth_date_raw.isdigit():
            return None
        auth_date = int(auth_date_raw)
        now_ts = int(time.time())
        if max_age_seconds > 0 and (now_ts - auth_date) > max_age_seconds:
            return None
        if auth_date - now_ts > 300:
            return None

        check_string = "\n".join(f"{k}={v}" for k, v in sorted(data_map.items()))
        secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
        expected_hash = hmac.new(secret_key, check_string.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected_hash, received_hash):
            return None

        user_raw = data_map.get("user", "")
        if not user_raw:
            return None
        user_obj = json.loads(user_raw)
        if not isinstance(user_obj, dict) or not isinstance(user_obj.get("id"), int):
            return None
        return user_obj
    except Exception:
        return None


def create_browser_session_token(
    user_id: int,
    bot_token: str,
    ttl_seconds: int = WEB_AUTH_TTL_SECONDS,
) -> str:
    """Create an HMAC-SHA256 signed session token for opening the dashboard in a regular browser."""
    exp = int(time.time()) + max(60, int(ttl_seconds))
    payload = f"{int(user_id)}.{exp}"
    key = hmac.new(bot_token.encode("utf-8"), b"WexpoWebSession", hashlib.sha256).digest()
    sig = hmac.new(key, payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def verify_browser_session_token(token: str, bot_token: str) -> Optional[int]:
    """Verify a signed browser session token. Returns user_id if valid and unexpired, else None."""
    if not token or not bot_token or bot_token == "YOUR_TELEGRAM_BOT_TOKEN":
        return None
    parts = token.split(".")
    if len(parts) != 3:
        return None
    uid_s, exp_s, sig = parts
    if not uid_s.lstrip("-").isdigit() or not exp_s.isdigit():
        return None
    if int(time.time()) > int(exp_s):
        return None
    payload = f"{uid_s}.{exp_s}"
    key = hmac.new(bot_token.encode("utf-8"), b"WexpoWebSession", hashlib.sha256).digest()
    expected = hmac.new(key, payload.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, sig):
        return None
    return int(uid_s)


def _read_json_file(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return default


def _write_json_file(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


class DashboardWebServer:
    """Built-in aiohttp web dashboard & Telegram Mini App backend running inside bot.py."""

    def __init__(
        self,
        *,
        bot,
        emis_client: EmisClient,
        repricer: RepriceManager,
        is_authorized_fn: Callable[[Optional[int]], bool],
        is_admin_fn: Callable[[Optional[int]], bool],
        start_check_fn: Callable[..., Coroutine[Any, Any, tuple[bool, int, str]]],
        stop_check_fn: Callable[[Optional[int]], None],
        get_check_live_meta_fn: Callable[[int], dict],
        is_check_running_fn: Callable[[], bool],
    ) -> None:
        self.bot = bot
        self.emis = emis_client
        self.repricer = repricer
        self.is_authorized = is_authorized_fn
        self.is_admin = is_admin_fn
        self.start_check = start_check_fn
        self.stop_check = stop_check_fn
        self.get_check_live_meta = get_check_live_meta_fn
        self.is_check_running = is_check_running_fn

        self.web_dir = Path(WEB_DIR).resolve()
        self.catalog_path = Path(EMIS_CATALOG_FILE)
        self.img_cache_path = Path(IMAGES_CACHE_FILE)
        self._runner: Optional[web.AppRunner] = None
        self._site: Optional[web.TCPSite] = None

    def _has_proxy_headers(self, request: web.Request) -> bool:
        return any(request.headers.get(h) for h in _PROXY_HEADERS)

    def _default_owner_chat_id(self) -> int:
        mons = get_monitors()
        if mons:
            return int(mons[0]["chat_id"])
        if ADMIN_CHAT_IDS:
            return sorted(ADMIN_CHAT_IDS)[0]
        return 0

    def _authenticate(self, request: web.Request, *, allow_query_init_data: bool = False) -> tuple[Optional[int], bool]:
        """
        Return (chat_id, via_explicit_auth).
        - Validates Telegram Mini App initData header (or query param for CSV export)
        - Or validates signed browser session cookie
        - Falls back to loopback-only unauthenticated access ONLY when no proxy headers
          are present and WEB_PUBLIC_URL is not configured.
        """
        init_data = request.headers.get("X-Telegram-Init-Data", "").strip()
        if not init_data and allow_query_init_data:
            init_data = request.query.get("initData", "").strip()
        if init_data:
            user = verify_telegram_init_data(init_data, BOT_TOKEN, WEB_AUTH_TTL_SECONDS)
            if user and self.is_authorized(int(user["id"])):
                return int(user["id"]), True
            return None, True

        cookie_tok = request.cookies.get(SESSION_COOKIE_NAME, "").strip()
        if cookie_tok:
            uid = verify_browser_session_token(cookie_tok, BOT_TOKEN)
            if uid is not None and self.is_authorized(uid):
                return uid, True
            return None, True

        if (
            not WEB_PUBLIC_URL
            and not self._has_proxy_headers(request)
            and request.remote in ("127.0.0.1", "::1", None)
        ):
            return self._default_owner_chat_id(), False

        return None, False

    def _require_auth(
        self,
        request: web.Request,
        *,
        admin_only: bool = False,
        allow_query_init_data: bool = False,
    ) -> tuple[Optional[int], Optional[web.Response]]:
        uid, explicit = self._authenticate(request, allow_query_init_data=allow_query_init_data)
        if uid is None:
            return None, web.json_response(
                {
                    "ok": False,
                    "error": "Unauthorized. Open this dashboard from the Telegram bot (/web).",
                },
                status=401,
            )
        if admin_only and explicit and not self.is_admin(uid):
            return None, web.json_response(
                {"ok": False, "error": "Admin only action."},
                status=403,
            )
        return uid, None

    def _read_catalog(self) -> list[dict]:
        parsed = _read_json_file(self.catalog_path, [])
        if isinstance(parsed, list) and len(parsed) == 1 and isinstance(parsed[0], list):
            parsed = parsed[0]
        return parsed if isinstance(parsed, list) else []

    def _read_img_cache(self) -> dict[str, str]:
        raw = _read_json_file(self.img_cache_path, {})
        if not isinstance(raw, dict):
            return {}
        return {str(k).lower(): str(v) for k, v in raw.items() if v}

    def _merge_runs_payload(self) -> tuple[list[dict], int]:
        rows = get_recent_run_records(limit=40)
        out: list[dict] = []
        active_count = 0
        for r in rows:
            d = dict(r)
            rid = int(d["id"])
            status = str(d.get("status") or "").lower()
            is_act = status in _ACTIVE_STATUSES
            if is_act:
                active_count += 1
            if d.get("kind") == "check":
                live_meta = self.get_check_live_meta(rid)
            else:
                live_meta = self.repricer.get_run_live_meta(rid)
            d["live"] = is_act
            d["logs"] = live_meta.get("logs", [])
            d["wait_remaining_s"] = int(live_meta.get("wait_remaining_s", 0))
            d["current_item"] = live_meta.get("current_item", "")
            d["checked"] = int(live_meta.get("checked", d.get("progress_done") or 0))
            d["changed"] = int(live_meta.get("changed", 0))
            d["errors"] = int(live_meta.get("errors", 0))
            out.append(d)
        return out, active_count

    def _build_state_payload(self) -> dict[str, Any]:
        with get_conn() as conn:
            monitors = [dict(r) for r in conn.execute("SELECT * FROM buybox_monitors ORDER BY id ASC").fetchall()]
            hist = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT h.*, m.title, m.sku
                    FROM seller_history h
                    LEFT JOIN buybox_monitors m ON m.id = h.monitor_id
                    ORDER BY h.id DESC LIMIT 100
                    """
                ).fetchall()
            ]
            rlogs = [dict(r) for r in conn.execute("SELECT * FROM reprice_logs ORDER BY id DESC LIMIT 150").fetchall()]
            rapps = [dict(r) for r in conn.execute("SELECT * FROM reprice_approvals ORDER BY id DESC LIMIT 100").fetchall()]
            users = [dict(r) for r in conn.execute("SELECT * FROM authorized_users ORDER BY added_at ASC").fetchall()]

        cat_items = self._read_catalog()
        imgs = self._read_img_cache()

        mon_by_url: dict[str, dict] = {}
        mon_by_sku: dict[str, dict] = {}
        for m in monitors:
            nu = _norm_url(m.get("url")).lower()
            if nu and nu not in mon_by_url:
                mon_by_url[nu] = m
            ns = _norm_sku(m.get("sku"))
            if ns and ns not in mon_by_sku:
                mon_by_sku[ns] = m

        used_mon_ids: set[int] = set()
        products: list[dict] = []
        for p in cat_items:
            if not isinstance(p, dict):
                continue
            nu = _norm_url(p.get("url")).lower()
            ns = _norm_sku(p.get("sku"))
            mon = mon_by_url.get(nu) or (mon_by_sku.get(ns) if ns else None)
            if mon:
                used_mon_ids.add(int(mon["id"]))
            img_url = p.get("image_url") or (imgs.get(nu, "") if nu else "")
            products.append(
                {
                    "key": f"emis|{p.get('sku', '')}|{nu}",
                    "product_type": p.get("product_type", "Electronics"),
                    "title": p.get("title") or (mon["title"] if mon else p.get("sku", "")),
                    "url": p.get("url") or (mon["url"] if mon else ""),
                    "category": p.get("category", ""),
                    "brand": p.get("brand", ""),
                    "sku": p.get("sku", ""),
                    "mrp": p.get("mrp", ""),
                    "selling_price": p.get("selling_price", ""),
                    "cost_price": p.get("cost_price", ""),
                    "buybox_cost": p.get("buybox_cost") or "NA",
                    "quantity": p.get("quantity", ""),
                    "dimensions": p.get("dimensions", ""),
                    "weight": p.get("weight", ""),
                    "stock_status": p.get("stock_status", ""),
                    "hsn_code": p.get("hsn_code", ""),
                    "gst": p.get("gst", ""),
                    "image_url": img_url,
                    "tracked": mon is not None,
                    "monitor_id": mon["id"] if mon else None,
                    "chat_id": mon["chat_id"] if mon else None,
                    "seller": mon["seller"] if mon else "",
                    "last_checked": mon["last_checked"] if mon else "",
                    "min_cost_price": mon["min_cost_price"] if mon else None,
                    "price_step": mon["price_step"] if mon else None,
                    "auto_reprice": bool(mon["auto_reprice"]) if mon else False,
                }
            )

        for m in monitors:
            if int(m["id"]) in used_mon_ids:
                continue
            nu = _norm_url(m.get("url")).lower()
            products.append(
                {
                    "key": f"mon|{m['id']}",
                    "product_type": "Tracked",
                    "title": m.get("title") or m.get("sku") or "",
                    "url": m.get("url", ""),
                    "category": "Tracked Only",
                    "brand": "",
                    "sku": m.get("sku", ""),
                    "mrp": "",
                    "selling_price": m.get("price", ""),
                    "cost_price": m.get("last_emis_cost"),
                    "buybox_cost": m.get("last_emis_buybox_cost") or "NA",
                    "quantity": m.get("last_emis_qty"),
                    "dimensions": "",
                    "weight": "",
                    "stock_status": m.get("last_emis_stock") or "Unknown",
                    "hsn_code": "",
                    "gst": "",
                    "image_url": imgs.get(nu, "") if nu else "",
                    "tracked": True,
                    "monitor_id": m["id"],
                    "chat_id": m["chat_id"],
                    "seller": m.get("seller", ""),
                    "last_checked": m.get("last_checked", ""),
                    "min_cost_price": m.get("min_cost_price"),
                    "price_step": m.get("price_step"),
                    "auto_reprice": bool(m.get("auto_reprice")),
                }
            )

        runs, active_count = self._merge_runs_payload()
        from config import DB_FILE

        db_path = Path(DB_FILE)
        meta = {
            "target_seller": TARGET_SELLER,
            "dry_run": AUTO_REPRICE_DRY_RUN,
            "emis_base_url": EMIS_BASE_URL,
            "emis_configured": self.emis.is_configured(),
            "telegram_configured": bool(BOT_TOKEN and BOT_TOKEN != "YOUR_TELEGRAM_BOT_TOKEN"),
            "default_step": DEFAULT_PRICE_STEP,
            "reprice_wait_seconds": REPRICE_WAIT_SECONDS,
            "max_reprice_steps": MAX_REPRICE_STEPS,
            "check_interval_seconds": CHECK_INTERVAL_SECONDS,
            "admin_chat_ids": sorted(ADMIN_CHAT_IDS),
            "default_owner_chat_id": self._default_owner_chat_id(),
            "db_path": str(db_path),
            "db_mtime": _fmt_mtime(db_path),
            "catalog_mtime": _fmt_mtime(self.catalog_path),
            "active_runs_count": active_count,
            "hosted_on_bot": True,
            "public_url": WEB_PUBLIC_URL,
            "local_url": WEB_LOCAL_URL,
        }
        return {
            "ok": True,
            "meta": meta,
            "products": products,
            "monitors": monitors,
            "seller_history": hist,
            "reprice_logs": rlogs,
            "reprice_approvals": rapps,
            "authorized_users": users,
            "runs": runs,
        }

    # --- HTTP HANDLERS ---

    async def handle_static(self, request: web.Request) -> web.Response:
        rel = request.match_info.get("filename", "") or "index.html"
        if rel not in ("index.html", "styles.css", "app.js"):
            return web.Response(status=404, text="Not found")
        target = (self.web_dir / rel).resolve()
        try:
            target.relative_to(self.web_dir)
        except ValueError:
            return web.Response(status=403, text="Forbidden")
        if not target.exists():
            return web.Response(status=404, text="Not found")
        ext = target.suffix.lower()
        ct_map = {
            ".html": "text/html",
            ".css": "text/css",
            ".js": "application/javascript",
        }
        return web.Response(
            body=target.read_bytes(),
            content_type=ct_map.get(ext, "application/octet-stream"),
            charset="utf-8",
            headers={"Cache-Control": "no-store"},
        )

    async def handle_health(self, request: web.Request) -> web.Response:
        return web.json_response({"ok": True, "mode": "dry_run" if AUTO_REPRICE_DRY_RUN else "live", "hosted_on_bot": True})

    async def handle_auth_link(self, request: web.Request) -> web.Response:
        token = request.query.get("token", "").strip()
        uid = verify_browser_session_token(token, BOT_TOKEN)
        if uid is None or not self.is_authorized(uid):
            return web.Response(
                status=403,
                text="Invalid or expired link. Send /web in the Telegram bot to get a fresh link.",
                content_type="text/plain",
            )
        is_https = request.secure or request.headers.get("X-Forwarded-Proto", "").lower() == "https"
        resp = web.HTTPFound("/")
        resp.set_cookie(
            SESSION_COOKIE_NAME,
            token,
            max_age=WEB_AUTH_TTL_SECONDS,
            httponly=True,
            samesite="Lax",
            secure=is_https,
            path="/",
        )
        return resp

    async def handle_state(self, request: web.Request) -> web.Response:
        _, err = self._require_auth(request)
        if err:
            return err
        return web.json_response(self._build_state_payload(), headers={"Cache-Control": "no-store"})

    async def handle_runs(self, request: web.Request) -> web.Response:
        _, err = self._require_auth(request)
        if err:
            return err
        runs, active_count = self._merge_runs_payload()
        return web.json_response(
            {
                "ok": True,
                "dry_run": AUTO_REPRICE_DRY_RUN,
                "telegram_configured": bool(BOT_TOKEN and BOT_TOKEN != "YOUR_TELEGRAM_BOT_TOKEN"),
                "active_count": active_count,
                "runs": runs,
            },
            headers={"Cache-Control": "no-store"},
        )

    async def handle_export_csv(self, request: web.Request) -> web.Response:
        _, err = self._require_auth(request, allow_query_init_data=True)
        if err:
            return err
        payload = self._build_state_payload()
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            [
                "SKU", "Title", "Category", "Brand", "Stock", "Qty", "MRP", "SellingPrice",
                "CostPrice", "MinCostFloor", "BuyboxCost", "Tracked", "Seller", "HSN", "GST",
                "URL", "ImageURL",
            ]
        )
        for p in payload["products"]:
            writer.writerow(
                [
                    p.get("sku", ""), p.get("title", ""), p.get("category", ""), p.get("brand", ""),
                    p.get("stock_status", ""), p.get("quantity", ""), p.get("mrp", ""), p.get("selling_price", ""),
                    p.get("cost_price", ""), p.get("min_cost_price", ""), p.get("buybox_cost", ""),
                    p.get("tracked", False), p.get("seller", ""), p.get("hsn_code", ""), p.get("gst", ""),
                    p.get("url", ""), p.get("image_url", ""),
                ]
            )
        return web.Response(
            body=("\ufeff" + buf.getvalue()).encode("utf-8"),
            content_type="text/csv",
            charset="utf-8",
            headers={"Content-Disposition": 'attachment; filename="Wexpo_Snapmint_Catalog.csv"'},
        )

    async def _read_json(self, request: web.Request) -> dict[str, Any]:
        try:
            body = await request.json()
            return body if isinstance(body, dict) else {}
        except Exception:
            return {}

    async def handle_rule(self, request: web.Request) -> web.Response:
        uid, err = self._require_auth(request)
        if err:
            return err
        try:
            b = await self._read_json(request)
            min_cost = float(b.get("min_cost_price") or 0)
            step = float(b.get("price_step") or DEFAULT_PRICE_STEP)
            auto = bool(b.get("auto_reprice", True))
            if min_cost <= 0 or step <= 0:
                return web.json_response({"ok": False, "error": "Min cost and step must be positive numbers"}, status=400)
            chat_id = int(b.get("chat_id") or uid or self._default_owner_chat_id())
            mon_id = b.get("monitor_id")
            if mon_id:
                ok = set_monitor_rule(chat_id, int(mon_id), min_cost_price=min_cost, price_step=step, auto_reprice=auto)
                if not ok:
                    with get_conn() as conn:
                        conn.execute(
                            "UPDATE buybox_monitors SET min_cost_price=?, price_step=?, auto_reprice=?, last_prompt_seller='' WHERE id=?",
                            (min_cost, step, 1 if auto else 0, int(mon_id)),
                        )
            else:
                url = _norm_url(b.get("url"))
                if not url:
                    return web.json_response({"ok": False, "error": "Product URL is required to track & save a rule"}, status=400)
                sku = str(b.get("sku") or "").strip()
                title = str(b.get("title") or "").strip()
                m_id, _ = upsert_monitor(chat_id, url, title, "UNKNOWN", "N/A", sku=sku)
                set_monitor_rule(chat_id, m_id, min_cost_price=min_cost, price_step=step, auto_reprice=auto)
            return web.json_response({"ok": True})
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def handle_monitor_add(self, request: web.Request) -> web.Response:
        uid, err = self._require_auth(request)
        if err:
            return err
        try:
            b = await self._read_json(request)
            url = _norm_url(b.get("url"))
            if not _is_valid_snapmint_url(url):
                return web.json_response({"ok": False, "error": "Enter a valid https://snapmint.com/p/... product URL"}, status=400)
            chat_id = int(b.get("chat_id") or uid or self._default_owner_chat_id())
            sku = str(b.get("sku") or "").strip()
            title, seller, price = "", "UNKNOWN", "N/A"
            pdp, pdp_err = await fetch_snapmint_seller(url, fresh=True)
            if pdp and not pdp_err:
                title = pdp.get("title", "")
                seller = pdp.get("seller", "UNKNOWN")
                price = pdp.get("price", "N/A")
                if pdp.get("image_url"):
                    imgs = self._read_img_cache()
                    imgs[url.lower()] = pdp["image_url"]
                    _write_json_file(self.img_cache_path, imgs)
            if not sku:
                for item in self._read_catalog():
                    if _norm_url(item.get("url")).lower() == url.lower():
                        sku = str(item.get("sku") or "")
                        if not title:
                            title = str(item.get("title") or "")
                        break
            m_id, _ = upsert_monitor(chat_id, url, title, seller, price, sku=sku)
            min_cost = b.get("min_cost_price")
            if min_cost:
                step = float(b.get("price_step") or DEFAULT_PRICE_STEP)
                set_monitor_rule(chat_id, m_id, float(min_cost), price_step=step, auto_reprice=True)
            return web.json_response({"ok": True, "monitor_id": m_id, "seller": seller, "sku": sku})
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def handle_monitor_delete(self, request: web.Request) -> web.Response:
        _, err = self._require_auth(request)
        if err:
            return err
        try:
            b = await self._read_json(request)
            m_id = int(b["monitor_id"])
            chat_id = int(b["chat_id"])
            self.repricer.stop_run(m_id, chat_id=chat_id)
            delete_monitor(chat_id, m_id)
            return web.json_response({"ok": True})
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def handle_user_allow(self, request: web.Request) -> web.Response:
        uid, err = self._require_auth(request, admin_only=True)
        if err:
            return err
        try:
            b = await self._read_json(request)
            target_id = int(b["chat_id"])
            label = str(b.get("label") or "").strip()
            authorize_user(target_id, label=label, added_by=uid)
            return web.json_response({"ok": True})
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def handle_user_revoke(self, request: web.Request) -> web.Response:
        _, err = self._require_auth(request, admin_only=True)
        if err:
            return err
        try:
            b = await self._read_json(request)
            target_id = int(b["chat_id"])
            if target_id in ADMIN_CHAT_IDS:
                return web.json_response({"ok": False, "error": "Cannot revoke an Admin Chat ID"}, status=400)
            self.repricer.stop_all(chat_id=target_id)
            revoke_user(target_id)
            return web.json_response({"ok": True})
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def handle_refresh_pdp(self, request: web.Request) -> web.Response:
        _, err = self._require_auth(request)
        if err:
            return err
        try:
            b = await self._read_json(request)
            url = _norm_url(b.get("url"))
            if not _is_valid_snapmint_url(url):
                return web.json_response({"ok": False, "error": "Only snapmint.com/p/ product URLs are supported"}, status=400)
            pdp, pdp_err = await fetch_snapmint_seller(url, fresh=True)
            if pdp_err or not pdp:
                return web.json_response({"ok": False, "error": pdp_err or "Snapmint fetch failed"}, status=400)
            img = pdp.get("image_url", "")
            if img:
                imgs = self._read_img_cache()
                imgs[url.lower()] = img
                _write_json_file(self.img_cache_path, imgs)
            if b.get("monitor_id"):
                update_monitor_check(int(b["monitor_id"]), pdp["title"], pdp["seller"], pdp["price"])
            return web.json_response({"ok": True, **pdp})
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def handle_refresh_emis(self, request: web.Request) -> web.Response:
        _, err = self._require_auth(request)
        if err:
            return err
        try:
            b = await self._read_json(request)
            sku = str(b.get("sku") or "").strip()
            if not sku:
                return web.json_response({"ok": False, "error": "SKU required"}, status=400)
            prod, emis_err = await self.emis.get_product_by_sku(sku)
            if emis_err or not prod:
                return web.json_response({"ok": False, "error": emis_err or "SKU not found"}, status=400)

            imgs = self._read_img_cache()
            nu = _norm_url(prod.snapmint_url).lower()
            img_url = imgs.get(nu, "") if nu else ""
            cat_items = self._read_catalog()
            updated = False
            prod_dict = {
                "product_type": prod.product_type,
                "product_master_type": prod.product_master_type,
                "title": prod.title,
                "url": _norm_url(prod.snapmint_url),
                "category": prod.category,
                "brand": prod.brand,
                "sku": prod.sku,
                "mrp": prod.mrp_raw,
                "selling_price": prod.selling_price_raw,
                "cost_price": prod.cost_price_raw,
                "buybox_cost": prod.buybox_cost_raw,
                "quantity": str(prod.quantity) if prod.quantity is not None else "",
                "stock_status": prod.stock_status,
                "image_url": img_url,
            }
            wanted = _norm_sku(prod.sku)
            for item in cat_items:
                if _norm_sku(item.get("sku")) == wanted:
                    item.update({k: v for k, v in prod_dict.items() if k != "image_url" or v})
                    updated = True
                    break
            if not updated:
                cat_items.append(prod_dict)
            _write_json_file(self.catalog_path, cat_items)

            if b.get("monitor_id"):
                update_monitor_emis_snapshot(
                    int(b["monitor_id"]), prod.cost_price, prod.quantity, prod.stock_status, prod.buybox_cost_raw
                )
            return web.json_response({"ok": True, "product": prod_dict})
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def handle_sync_emis(self, request: web.Request) -> web.Response:
        _, err = self._require_auth(request)
        if err:
            return err
        try:
            items, sync_err = await self.emis.fetch_all_catalog_rows()
            if sync_err and not items:
                return web.json_response({"ok": False, "error": sync_err}, status=400)
            imgs = self._read_img_cache()
            for item in items:
                nu = _norm_url(item.get("url")).lower()
                if nu and nu in imgs:
                    item["image_url"] = imgs[nu]
            _write_json_file(self.catalog_path, items)
            return web.json_response({"ok": True, "count": len(items), "warning": sync_err or ""})
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def handle_fetch_images(self, request: web.Request) -> web.Response:
        _, err = self._require_auth(request)
        if err:
            return err
        try:
            b = await self._read_json(request)
            limit = max(1, min(120, int(b.get("limit") or 60)))
            cat_items = self._read_catalog()
            imgs = self._read_img_cache()
            todo: list[str] = []
            seen: set[str] = set()
            for p in cat_items:
                nu = _norm_url(p.get("url"))
                key = nu.lower()
                if _is_valid_snapmint_url(nu) and key not in imgs and key not in seen:
                    seen.add(key)
                    todo.append(nu)
                if len(todo) >= limit:
                    break

            fetched = 0
            if todo:
                sem = asyncio.Semaphore(10)
                timeout = aiohttp.ClientTimeout(total=12)
                headers = {"User-Agent": "Mozilla/5.0 Chrome/124.0 Safari/537.36"}
                img_re = re.compile(
                    r"https://images\.snapmint\.com/product_assets/images/[^\"'\s<>\\]+/(?:thumb|large|original)/[^\"'\s<>\\]+"
                )

                async def _grab(session: aiohttp.ClientSession, u: str) -> tuple[str, str]:
                    async with sem:
                        try:
                            async with session.get(u, headers=headers) as resp:
                                if resp.status != 200:
                                    return u, ""
                                html = await resp.text()
                                m = img_re.search(html)
                                if m:
                                    return u, re.sub(r"/(?:large|original)/", "/thumb/", m.group(0))
                        except Exception:
                            pass
                        return u, ""

                async with aiohttp.ClientSession(timeout=timeout) as session:
                    results = await asyncio.gather(*(_grab(session, u) for u in todo))
                for u, img in results:
                    if img:
                        imgs[u.lower()] = img
                        fetched += 1
                _write_json_file(self.img_cache_path, imgs)
                for p in cat_items:
                    k = _norm_url(p.get("url")).lower()
                    if k in imgs:
                        p["image_url"] = imgs[k]
                _write_json_file(self.catalog_path, cat_items)

            return web.json_response(
                {"ok": True, "checked": len(todo), "fetched": fetched, "total_cached": len(imgs)}
            )
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def handle_lower_cost(self, request: web.Request) -> web.Response:
        uid, err = self._require_auth(request)
        if err:
            return err
        try:
            b = await self._read_json(request)
            sku = str(b.get("sku") or "").strip()
            target_cost = float(b["target_cost"])
            min_cost = float(b["min_cost_price"])
            expected = float(b["expected_current_cost"]) if b.get("expected_current_cost") is not None else None
            mon_id = int(b["monitor_id"]) if b.get("monitor_id") else None
            chat_id = int(b.get("chat_id") or uid or self._default_owner_chat_id())

            res = await self.emis.update_cost_price(
                sku=sku,
                new_cost_price=target_cost,
                min_cost_price=min_cost,
                expected_current_cost=expected,
                dry_run=AUTO_REPRICE_DRY_RUN,
            )
            if not res.ok:
                return web.json_response({"ok": False, "error": res.message}, status=400)
            if mon_id:
                add_reprice_log(
                    monitor_id=mon_id,
                    chat_id=chat_id,
                    sku=res.sku,
                    old_cost_price=res.old_cost,
                    new_cost_price=res.new_cost,
                    verified_cost_price=res.verified_cost,
                    dry_run=res.dry_run,
                    status="DRY_RUN" if res.dry_run else "UPDATED",
                    note=f"Web Mini App: {res.message}",
                )
                if not res.dry_run and res.verified_cost is not None:
                    with get_conn() as conn:
                        conn.execute(
                            "UPDATE buybox_monitors SET last_emis_cost=?, last_emis_checked=? WHERE id=?",
                            (res.verified_cost, now_ist_str(), mon_id),
                        )
            return web.json_response({"ok": True, "dry_run": res.dry_run, "message": res.message})
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def handle_check_start(self, request: web.Request) -> web.Response:
        uid, err = self._require_auth(request)
        if err:
            return err
        try:
            b = await self._read_json(request)
            scope = str(b.get("scope") or "all").lower()
            if scope not in ("all", "lost", "winning", "ruled", "single"):
                return web.json_response({"ok": False, "error": "Invalid check scope"}, status=400)
            if self.is_check_running():
                return web.json_response({"ok": False, "error": "A Buy Box check is already running. Stop it or wait."}, status=400)
            mon_id = int(b["monitor_id"]) if b.get("monitor_id") else None
            notify_tg = bool(b.get("notify_telegram", True))
            chat_id = uid or self._default_owner_chat_id()
            ok, run_id, msg = await self.start_check(
                scope=scope,
                filter_chat_id=chat_id if scope != "all" else None,
                monitor_id=mon_id,
                source="web",
                notify_telegram=notify_tg,
            )
            if not ok:
                return web.json_response({"ok": False, "error": msg}, status=400)
            return web.json_response({"ok": True, "run_id": run_id, "message": msg})
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def handle_reprice_start(self, request: web.Request) -> web.Response:
        _, err = self._require_auth(request)
        if err:
            return err
        try:
            b = await self._read_json(request)
            mode = str(b.get("mode") or "dry").lower()
            if mode not in ("dry", "once", "loop"):
                return web.json_response({"ok": False, "error": "Invalid mode (dry, once, loop)"}, status=400)
            target_type = str(b.get("target") or "single").lower()
            max_steps = int(b["max_steps"]) if b.get("max_steps") else None
            wait_sec = int(b["wait_seconds"]) if b.get("wait_seconds") else None
            notify_tg = bool(b.get("notify_telegram", True))

            all_mons = get_monitors()
            targets = []
            if target_type == "single":
                if b.get("monitor_id"):
                    mid = int(b["monitor_id"])
                    targets = [m for m in all_mons if int(m["id"]) == mid]
                elif b.get("sku"):
                    ws = _norm_sku(b["sku"])
                    targets = [m for m in all_mons if _norm_sku(m["sku"]) == ws]
                if not targets:
                    return web.json_response({"ok": False, "error": "Save a Minimum Cost rule on this product first."}, status=400)
            elif target_type == "all_eligible":
                targets = [
                    m for m in all_mons
                    if m["min_cost_price"]
                    and float(m["min_cost_price"]) > 0
                    and m["auto_reprice"]
                    and m["seller"]
                    and not str(m["seller"]).upper().startswith("UNKNOWN")
                    and not is_target_seller(str(m["seller"]))
                ]
                if not targets:
                    return web.json_response({"ok": False, "error": "No eligible lost products with an enabled Minimum Cost rule right now."}, status=400)
            elif target_type == "all_ruled":
                targets = [m for m in all_mons if m["min_cost_price"] and float(m["min_cost_price"]) > 0]
                if not targets:
                    return web.json_response({"ok": False, "error": "No products have a Minimum Cost rule configured yet."}, status=400)
            else:
                return web.json_response({"ok": False, "error": "Invalid target"}, status=400)

            started_ids: list[int] = []
            errors: list[str] = []
            for m in targets:
                ok, run_id, msg = await self.repricer.start_direct_run(
                    m,
                    mode=mode,
                    bot=self.bot,
                    source="web",
                    max_steps_override=max_steps,
                    wait_seconds_override=wait_sec,
                    notify_telegram=notify_tg,
                )
                if ok:
                    started_ids.append(run_id)
                else:
                    errors.append(msg)

            if not started_ids:
                return web.json_response({"ok": False, "error": errors[0] if errors else "No runs started."}, status=400)
            eff_dry = mode == "dry" or AUTO_REPRICE_DRY_RUN
            return web.json_response(
                {
                    "ok": True,
                    "run_ids": started_ids,
                    "dry_run": eff_dry,
                    "message": f"Started {len(started_ids)} {'DRY-RUN' if eff_dry else 'LIVE'} run(s).",
                }
            )
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def handle_reprice_send_prompt(self, request: web.Request) -> web.Response:
        uid, err = self._require_auth(request)
        if err:
            return err
        try:
            b = await self._read_json(request)
            mid = int(b["monitor_id"])
            max_steps = int(b["max_steps"]) if b.get("max_steps") else None
            mon = None
            for m in get_monitors():
                if int(m["id"]) == mid:
                    mon = m
                    break
            if not mon:
                return web.json_response({"ok": False, "error": f"Monitor #{mid} not found. Save a rule first."}, status=400)
            pdp, pdp_err = await fetch_snapmint_seller(mon["url"], fresh=True)
            if pdp_err or not pdp:
                return web.json_response({"ok": False, "error": f"Snapmint check failed: {pdp_err or 'Unknown'}"}, status=400)
            update_monitor_check(mid, pdp["title"], pdp["seller"], pdp["price"])
            ok, reason = await self.repricer.send_permission_prompt(
                self.bot,
                mon,
                pdp["seller"],
                force=True,
                max_steps_override=max_steps,
            )
            if not ok:
                return web.json_response({"ok": False, "error": reason}, status=400)
            return web.json_response({"ok": True, "message": f"Permission card sent to Telegram chat {mon['chat_id']} ({reason})."})
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    async def handle_run_stop(self, request: web.Request) -> web.Response:
        _, err = self._require_auth(request)
        if err:
            return err
        try:
            b = await self._read_json(request)
            if b.get("all"):
                self.stop_check(None)
                self.repricer.stop_all()
                request_stop_all_runs()
                return web.json_response({"ok": True, "message": "Stop signal sent to all active runs."})
            rid = int(b["run_id"])
            if rid <= 0:
                return web.json_response({"ok": False, "error": "run_id required"}, status=400)
            request_stop_run(rid)
            self.stop_check(rid)
            for r in self.repricer.get_active_runs():
                if r.run_id == rid:
                    r.stop_event.set()
            return web.json_response({"ok": True, "message": f"Stop signal sent to Run #{rid}."})
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

    def create_app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/", self.handle_static)
        app.router.add_get("/{filename:(?:index\\.html|styles\\.css|app\\.js)}", self.handle_static)
        app.router.add_get("/api/health", self.handle_health)
        app.router.add_get("/auth", self.handle_auth_link)
        app.router.add_get("/api/state", self.handle_state)
        app.router.add_get("/api/runs", self.handle_runs)
        app.router.add_get("/api/export-csv", self.handle_export_csv)
        app.router.add_post("/api/rule", self.handle_rule)
        app.router.add_post("/api/monitor/add", self.handle_monitor_add)
        app.router.add_post("/api/monitor/delete", self.handle_monitor_delete)
        app.router.add_post("/api/users/allow", self.handle_user_allow)
        app.router.add_post("/api/users/revoke", self.handle_user_revoke)
        app.router.add_post("/api/refresh-pdp", self.handle_refresh_pdp)
        app.router.add_post("/api/refresh-emis", self.handle_refresh_emis)
        app.router.add_post("/api/sync-emis", self.handle_sync_emis)
        app.router.add_post("/api/fetch-images", self.handle_fetch_images)
        app.router.add_post("/api/lower-cost", self.handle_lower_cost)
        app.router.add_post("/api/check/start", self.handle_check_start)
        app.router.add_post("/api/reprice/start", self.handle_reprice_start)
        app.router.add_post("/api/reprice/send-prompt", self.handle_reprice_send_prompt)
        app.router.add_post("/api/run/stop", self.handle_run_stop)
        return app

    async def start(self) -> None:
        if self._runner is not None:
            return
        app = self.create_app()
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, host=WEB_HOST, port=WEB_PORT)
        await self._site.start()
        logger.info(
            "Built-in dashboard web server running at http://%s:%s/ (public_url=%s)",
            WEB_HOST,
            WEB_PORT,
            WEB_PUBLIC_URL or "not set",
        )

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
            self._site = None
