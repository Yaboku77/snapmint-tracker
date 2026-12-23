import asyncio
import csv
import html
import io
import logging
import math
import re
import tempfile
import time as _time
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Optional

from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    MenuButtonWebApp,
    Update,
    WebAppInfo,
)
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from config import (
    ADMIN_CHAT_IDS,
    ALLOWED_CHAT_IDS,
    AUTO_PROMPT_ON_CHECK,
    AUTO_REPRICE_DRY_RUN,
    BOT_TOKEN,
    CHECK_INTERVAL_SECONDS,
    DEFAULT_PRICE_STEP,
    LINKS_CATALOG_FILE,
    PAGE_SIZE,
    REPRICE_WAIT_SECONDS,
    TARGET_SELLER,
    WEB_AUTH_TTL_SECONDS,
    WEB_ENABLED,
    WEB_HOST,
    WEB_LOCAL_URL,
    WEB_PORT,
    WEB_PUBLIC_URL,
)
from db import (
    IST,
    authorize_user,
    clear_monitor_prompt_state,
    create_run_record,
    delete_monitor,
    disable_monitor_rule,
    get_active_run_records,
    get_authorized_users,
    get_monitor_by_id,
    get_monitor_by_id_or_sku,
    get_monitors,
    get_recent_reprice_logs,
    get_recent_run_records,
    get_ruled_monitors,
    init_db,
    is_run_stop_requested,
    is_user_authorized_in_db,
    now_ist_str,
    record_monitor_error,
    request_stop_all_runs,
    request_stop_run,
    revoke_user,
    search_monitors,
    set_monitor_rule,
    update_monitor_check,
    update_monitor_emis_snapshot,
    update_monitor_sku,
    update_run_record,
    upsert_monitor,
)
from emis_client import EmisClient, format_price_value
from import_links import import_file_for_chat
from repricer import RepriceManager, render_progress_bar
from scraper import clean_url, fetch_snapmint_seller, is_target_seller
from web_server import DashboardWebServer, create_browser_session_token

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

_check_lock = asyncio.Lock()
_check_stop_event = asyncio.Event()
_active_check_run_id: int = 0
_check_live_meta: dict[int, dict] = {}
_web_server: Optional[DashboardWebServer] = None
emis_client = EmisClient()
repricer = RepriceManager(emis_client)


def _log_check_meta(
    run_id: int,
    message: str,
    *,
    current_item: Optional[str] = None,
    checked: Optional[int] = None,
    changed: Optional[int] = None,
    errors: Optional[int] = None,
) -> None:
    if not run_id:
        return
    meta = _check_live_meta.get(run_id)
    if meta is None:
        meta = {
            "logs": deque(maxlen=60),
            "current_item": "",
            "checked": 0,
            "changed": 0,
            "errors": 0,
            "wait_remaining_s": 0,
        }
        _check_live_meta[run_id] = meta
        while len(_check_live_meta) > 20:
            oldest = next(iter(_check_live_meta))
            _check_live_meta.pop(oldest, None)
    if current_item is not None:
        meta["current_item"] = current_item
    if checked is not None:
        meta["checked"] = checked
    if changed is not None:
        meta["changed"] = changed
    if errors is not None:
        meta["errors"] = errors
    ts = datetime.now().strftime("%H:%M:%S")
    meta["logs"].append(f"[{ts}] {message}")


def _get_check_live_meta(run_id: int) -> dict:
    meta = _check_live_meta.get(run_id)
    if not meta:
        return {"logs": [], "current_item": "", "checked": 0, "changed": 0, "errors": 0, "wait_remaining_s": 0}
    return {
        "logs": list(meta["logs"]),
        "current_item": meta["current_item"],
        "checked": meta["checked"],
        "changed": meta["changed"],
        "errors": meta["errors"],
        "wait_remaining_s": 0,
    }


def _stop_active_check(run_id: Optional[int] = None) -> None:
    if run_id is None or (run_id and run_id == _active_check_run_id):
        _check_stop_event.set()


def _is_check_running() -> bool:
    return _check_lock.locked()


def _esc(val: object) -> str:
    return html.escape(str(val or ""))


def _is_unknown(seller: str) -> bool:
    return not seller or seller.startswith("UNKNOWN")


def _fmt_rs(val: Optional[float]) -> str:
    if val is None:
        return "Not set"
    return f"₹{format_price_value(val)}"


def _parse_money(raw: str) -> Optional[float]:
    cleaned = raw.replace("₹", "").replace(",", "").replace("rs", "").replace("RS", "").strip()
    try:
        val = float(cleaned)
        return val if val > 0 else None
    except ValueError:
        return None


def _is_admin_chat(chat_id: Optional[int]) -> bool:
    return chat_id is not None and chat_id in ADMIN_CHAT_IDS


def _is_authorized_chat(chat_id: Optional[int]) -> bool:
    if chat_id is None:
        return False
    # If no admin/static allowlist is configured, allow fallback only when DB check isn't restricted.
    if not ADMIN_CHAT_IDS and not ALLOWED_CHAT_IDS:
        return False
    if chat_id in ADMIN_CHAT_IDS or chat_id in ALLOWED_CHAT_IDS:
        return True
    return is_user_authorized_in_db(chat_id)


def _strip_command(text: str, cmd_pattern: str) -> str:
    return re.sub(rf"^/(?:{cmd_pattern})(?:@\w+)?\s*", "", text or "", flags=re.IGNORECASE).strip()


async def _ensure_authorized(update: Update) -> bool:
    chat = update.effective_chat
    chat_id = chat.id if chat else None
    if _is_authorized_chat(chat_id):
        return True
    # Strict silent drop: bot does NOT respond at all to unapproved chat IDs.
    logger.warning("Silently ignored unauthorized update from chat_id=%s", chat_id)
    return False


async def _ensure_admin(update: Update) -> bool:
    chat = update.effective_chat
    chat_id = chat.id if chat else None
    if not _is_authorized_chat(chat_id):
        logger.warning("Silently ignored unauthorized admin command from chat_id=%s", chat_id)
        return False
    if _is_admin_chat(chat_id):
        return True
    if update.message:
        await update.message.reply_text("⛔ Admin only command.")
    elif update.callback_query:
        await update.callback_query.answer("⛔ Admin only.", show_alert=True)
    return False


def _status_counts(rows) -> tuple[int, int, int, int]:
    total = len(rows)
    winning = sum(1 for r in rows if is_target_seller(r["seller"]))
    unknown = sum(1 for r in rows if _is_unknown(r["seller"]))
    lost = total - winning - unknown
    return total, winning, lost, unknown


def _mode_label() -> str:
    return "🧪 DRY RUN" if AUTO_REPRICE_DRY_RUN else "⚠️ LIVE"


def _main_panel_text() -> str:
    emis_status = "Connected" if emis_client.is_configured() else "Not configured"
    return (
        "🤖 <b>Wexpo Buy Box + Repricer Panel</b>\n"
        f"Target Seller: <b>{_esc(TARGET_SELLER)}</b> | Auto-Check: <b>Every {CHECK_INTERVAL_SECONDS // 60} min</b>\n"
        f"EMIS: <b>{emis_status}</b> | Mode: <b>{_mode_label()}</b> | Step: <b>₹{_esc(format_price_value(DEFAULT_PRICE_STEP))}</b>\n"
        "Search: <code>/find SKU_or_Name</code> | Rule: <code>/setrule SKU | MIN | STEP</code>"
    )


def _main_panel_keyboard() -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton("📊 My Summary", callback_data="menu_summary"),
            InlineKeyboardButton("❌ My Lost List", callback_data="menu_lost:1"),
        ],
        [
            InlineKeyboardButton("➕ Add / Bulk Add", callback_data="menu_add"),
            InlineKeyboardButton("🔄 Check Now", callback_data="menu_check_menu"),
        ],
        [
            InlineKeyboardButton("⚙️ Price Rules", callback_data="menu_rules"),
            InlineKeyboardButton("🤖 Reprice / Run", callback_data="menu_reprice_hub"),
        ],
        [
            InlineKeyboardButton("🏃 Live Progress", callback_data="menu_runs"),
            InlineKeyboardButton("📜 Logs", callback_data="menu_logs"),
        ],
        [
            InlineKeyboardButton("📋 All Products", callback_data="menu_list:1"),
            InlineKeyboardButton("📥 Download CSV", callback_data="menu_excel"),
        ],
    ]
    if WEB_PUBLIC_URL.startswith("https://"):
        rows.insert(0, [InlineKeyboardButton("📱 Open Web Dashboard", web_app=WebAppInfo(url=WEB_PUBLIC_URL))])
    return InlineKeyboardMarkup(rows)


def _menu_only_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Menu", callback_data="menu_home")]])


def _summary_text_and_kb(chat_id: int) -> tuple[str, InlineKeyboardMarkup]:
    rows = get_monitors(chat_id)
    total, winning, lost, unknown = _status_counts(rows)
    ruled = sum(1 for r in rows if r["min_cost_price"] and r["auto_reprice"])
    active = len(get_active_run_records(chat_id))

    lines = [
        "📊 <b>My Buy Box Summary</b>\n",
        f"📦 <b>Total Tracked:</b> {total}",
        f"🟢 <b>Winning:</b> {winning}",
        f"🔴 <b>Lost (Active):</b> {lost}",
        f"⚙️ <b>Rules Enabled:</b> {ruled} | <b>Active Runs:</b> {active}",
        f"🔐 <b>Repricer Mode:</b> {_mode_label()}",
    ]
    if unknown:
        lines.append(f"⚠️ <b>Unknown / Error:</b> {unknown}")

    buttons = []
    if lost > 0:
        buttons.append(
            [
                InlineKeyboardButton(f"❌ View Lost ({lost})", callback_data="menu_lost:1"),
                InlineKeyboardButton("🤖 Reprice / Run", callback_data="menu_reprice_hub"),
            ]
        )
    buttons.append(
        [
            InlineKeyboardButton("🔄 Check Now", callback_data="menu_check_menu"),
            InlineKeyboardButton("🏃 Live Progress", callback_data="menu_runs"),
        ]
    )
    if active > 0:
        buttons.append([InlineKeyboardButton("⏹ Stop All Runs", callback_data="reprice_stop:all")])
    buttons.append([InlineKeyboardButton("🏠 Menu", callback_data="menu_home")])

    return "\n".join(lines), InlineKeyboardMarkup(buttons)


def _rule_badge(r) -> str:
    min_cost = r["min_cost_price"]
    if not min_cost:
        return "Min: Not set"
    step = r["price_step"] or DEFAULT_PRICE_STEP
    state = "ON" if r["auto_reprice"] else "OFF"
    return f"Min: {_fmt_rs(min_cost)} | Step: -₹{format_price_value(step)} ({state})"


def _paginated_list_view(
    rows: list,
    page: int,
    header_prefix: str,
    empty_text: str,
    callback_prefix: str,
) -> tuple[str, InlineKeyboardMarkup]:
    if not rows:
        return empty_text, _menu_only_keyboard()

    total_items = len(rows)
    total_pages = max(1, math.ceil(total_items / PAGE_SIZE))
    page = max(1, min(page, total_pages))
    start_idx = (page - 1) * PAGE_SIZE
    slice_rows = rows[start_idx : start_idx + PAGE_SIZE]

    lines = [f"{header_prefix} ({total_items}) - Page {page}/{total_pages}\n"]
    for idx, r in enumerate(slice_rows, start=start_idx + 1):
        sku_display = r["sku"] if r["sku"] else "N/A"
        if is_target_seller(r["seller"]):
            icon = "🟢"
        elif _is_unknown(r["seller"]):
            icon = "⚠️"
        else:
            icon = "🔴"

        stock_txt = ""
        if r["last_emis_stock"]:
            qty_txt = f" ({r['last_emis_qty']})" if r["last_emis_qty"] is not None else ""
            stock_txt = f" | Stock: {_esc(r['last_emis_stock'])}{qty_txt}"

        lines.append(
            f"{idx}. {icon} <b>{_esc(r['title'])}</b>  [ID: <code>#{r['id']}</code>]\n"
            f"🏷️ SKU: <code>{_esc(sku_display)}</code>{stock_txt}\n"
            f"🏪 Buy Box: <b>{_esc(r['seller'])}</b> ({_esc(r['price'])})\n"
            f"⚙️ {_esc(_rule_badge(r))}\n"
            f"🔗 <a href=\"{_esc(r['url'])}\">Open Snapmint</a>"
        )

    nav_row = []
    if page > 1:
        nav_row.append(InlineKeyboardButton("⬅️ Prev", callback_data=f"{callback_prefix}:{page - 1}"))
    if page < total_pages:
        nav_row.append(InlineKeyboardButton("Next ➡️", callback_data=f"{callback_prefix}:{page + 1}"))

    kb_rows = []
    if nav_row:
        kb_rows.append(nav_row)
    kb_rows.append([InlineKeyboardButton("🏠 Menu", callback_data="menu_home")])

    return "\n\n".join(lines), InlineKeyboardMarkup(kb_rows)


def _format_change_alert(
    monitor_id: int,
    title: str,
    sku: str,
    old_seller: str,
    new_seller: str,
    price: str,
    url: str,
) -> str:
    was_target = is_target_seller(old_seller)
    is_target = is_target_seller(new_seller)

    if was_target and not is_target:
        header = "🚨 <b>BUY BOX LOST</b>"
        seller_line = f"🏪 Buy Box: <b>{_esc(new_seller)}</b>"
    elif not was_target and is_target:
        header = "🎉 <b>BUY BOX WON</b>"
        seller_line = f"🏪 Buy Box: <b>{_esc(new_seller)} (WON BACK)</b>"
    else:
        header = "🔄 <b>SELLER CHANGED</b>"
        seller_line = f"🏪 Buy Box: <b>{_esc(new_seller)}</b>"

    sku_display = sku if sku else "N/A"
    return (
        f"🕒 {_esc(now_ist_str())}\n\n"
        f"{header}\n\n"
        f"📦 <b>{_esc(title)}</b>\n"
        f"🏷️ SKU: <code>{_esc(sku_display)}</code>\n"
        f"{seller_line}\n"
        f"↩️ Previous: <code>{_esc(old_seller)}</code>\n"
        f"💰 Price: <b>{_esc(price)}</b> | Monitor: <code>#{monitor_id}</code>\n"
        f"🔗 <a href=\"{_esc(url)}\">Open Snapmint</a>"
    )


def _parse_url_lines(text: str) -> list[tuple[str, str]]:
    """
    Parse one or more lines containing Snapmint URLs.
    Supports both:
      https://snapmint.com/p/... | SKU
      SKU | https://snapmint.com/p/...   (matches LINKS.xlsx Sheet2 copy-paste!)
    """
    items: list[tuple[str, str]] = []
    seen: set[str] = set()
    for raw_line in text.splitlines():
        line = raw_line.replace("\xa0", " ").strip()
        if not line or "snapmint.com" not in line.lower():
            continue

        sku = ""
        url_part = line
        if "|" in line:
            left, right = line.split("|", 1)
            if "snapmint.com" in left.lower():
                url_part, sku = left.strip(), right.strip()
            elif "snapmint.com" in right.lower():
                sku, url_part = left.strip(), right.strip()
        elif "\t" in line:
            # Handle tab-separated copy-paste directly from Excel
            cols = [c.strip() for c in line.split("\t") if c.strip()]
            for c in cols:
                if "snapmint.com" in c.lower():
                    url_part = c
                elif not sku:
                    sku = c

        match = re.search(r"https?://[^\s|\t]+", url_part)
        if not match:
            continue
        url = clean_url(match.group(0))
        if "snapmint.com" not in url.lower() or url in seen:
            continue
        seen.add(url)
        items.append((url, sku))
    return items


async def _process_add_items(
    chat_id: int,
    items: list[tuple[str, str]],
    progress_msg,
) -> None:
    added = 0
    updated = 0
    failed = 0
    result_lines: list[str] = []

    for idx, (url, sku) in enumerate(items, start=1):
        data, error = await fetch_snapmint_seller(url)
        if error or not data:
            failed += 1
            result_lines.append(f"❌ <code>{_esc(url)}</code> — {_esc(error or 'Failed')}")
        else:
            m_id, created = upsert_monitor(
                chat_id=chat_id,
                url=url,
                title=data["title"],
                seller=data["seller"],
                price=data["price"],
                sku=sku,
            )
            if created:
                added += 1
            else:
                updated += 1
            badge = "🟢 WINNING" if is_target_seller(data["seller"]) else "🔴 LOST"
            action_lbl = "Added" if created else "Updated"
            if len(items) <= 10:
                result_lines.append(
                    f"{badge} <b>#{m_id} ({action_lbl})</b> — {_esc(data['title'][:55])}\n"
                    f"   Sold By: <b>{_esc(data['seller'])}</b> | Price: <code>{_esc(data['price'])}</code>"
                )
        if idx < len(items):
            await asyncio.sleep(1.0)

    summary_header = (
        f"✅ <b>Import Complete</b>\n"
        f"Added: <b>{added}</b> | Updated: <b>{updated}</b> | Failed: <b>{failed}</b>\n"
        f"⏱️ Auto-checking every <b>{CHECK_INTERVAL_SECONDS // 60} minutes</b>.\n"
    )
    if result_lines:
        body = summary_header + "\n" + "\n\n".join(result_lines[:12])
        if len(result_lines) > 12:
            body += f"\n\n…and {len(result_lines) - 12} more."
    else:
        body = summary_header

    await progress_msg.edit_text(
        body,
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
        reply_markup=_menu_only_keyboard(),
    )


def _add_instructions_text() -> str:
    return (
        "➕ <b>Add / Bulk Add Snapmint Products</b>\n\n"
        "Send <b>1 link</b> or paste <b>multiple links (one per line)</b>:\n"
        "<code>https://snapmint.com/p/item-1 | SKU-1</code>\n\n"
        "Or add directly by <b>EMIS SKU + Minimum Cost Price</b>:\n"
        "<code>/addsku VV80FE8128MG | 48500 | 100</code>\n"
        "(auto-fetches exact Snapmint link from EMIS!)\n\n"
        "Send /cancel to exit."
    )


def _rules_text_and_kb(chat_id: int) -> tuple[str, InlineKeyboardMarkup]:
    rows = get_monitors(chat_id)
    with_rules = [r for r in rows if r["min_cost_price"] is not None]
    lines = [
        f"⚙️ <b>Price Rules</b> (Mode: {_mode_label()} | Wait: {REPRICE_WAIT_SECONDS}s)\n",
        "Set rule: <code>/setrule SKU_or_ID | MIN_COST | STEP</code>",
        "Add by SKU: <code>/addsku SKU | MIN_COST | STEP</code>",
        "Pause rule: <code>/ruleoff SKU_or_ID</code>\n",
    ]
    if not with_rules:
        lines.append("No price rules configured yet.")
    else:
        for r in with_rules[:20]:
            state_icon = "🟢 ON" if r["auto_reprice"] else "⏸️ OFF"
            stock = r["last_emis_stock"] or "Not checked"
            cost = _fmt_rs(r["last_emis_cost"])
            step = format_price_value(r["price_step"] or DEFAULT_PRICE_STEP)
            lines.append(
                f"• <b>#{r['id']}</b> <code>{_esc(r['sku'] or 'NO-SKU')}</code> [{state_icon}]\n"
                f"  Min: <b>{_fmt_rs(r['min_cost_price'])}</b> | Step: <code>-₹{step}</code> | Last Cost: <code>{cost}</code> | {stock}"
            )
    kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🤖 Reprice / Run Hub", callback_data="menu_reprice_hub"),
                InlineKeyboardButton("🏃 Live Progress", callback_data="menu_runs"),
            ],
            [
                InlineKeyboardButton("🧪 Dry-Run All Ruled", callback_data="dryrun_all"),
                InlineKeyboardButton("📜 Reprice Logs", callback_data="menu_logs"),
            ],
            [InlineKeyboardButton("🏠 Menu", callback_data="menu_home")],
        ]
    )
    return "\n".join(lines), kb


def _reprice_hub_text_and_kb(chat_id: int) -> tuple[str, InlineKeyboardMarkup]:
    ruled = get_ruled_monitors(chat_id)
    lines = [
        f"🤖 <b>Manual Run &amp; Reprice Hub</b> ({_mode_label()})\n",
        f"Configured rules: <b>{len(ruled)}</b> | Check wait: <b>{REPRICE_WAIT_SECONDS}s</b>\n",
        "<b>Commands:</b>",
        "• <code>/reprice SKU</code> — fresh check &amp; permission card",
        "• <code>/reprice SKU | 5</code> — custom max steps cap",
        "• <code>/dryrun SKU</code> — safe read-only preview (even if winning)",
        "• <code>/check ruled</code> — live Buy Box check of ruled items",
        "• <code>/runs</code> — live progress (bot + website)\n",
    ]
    kb_rows = [
        [
            InlineKeyboardButton("🤖 Prompt All Lost", callback_data="menu_reprice_lost"),
            InlineKeyboardButton("🧪 Dry-Run Ruled", callback_data="dryrun_all"),
        ],
        [
            InlineKeyboardButton("🔄 Check Ruled Only", callback_data="check_run:ruled"),
            InlineKeyboardButton("🏃 Live Progress", callback_data="menu_runs"),
        ],
    ]
    if ruled:
        lines.append("<b>Tap a ruled product for manual run options:</b>")
        for r in ruled[:10]:
            bb_icon = "🟢" if is_target_seller(r["seller"]) else ("⚠️" if _is_unknown(r["seller"]) else "🔴")
            short_sku = (r["sku"] or f"#{r['id']}")[:26]
            kb_rows.append(
                [InlineKeyboardButton(f"{bb_icon} #{r['id']} {short_sku} (Min {_fmt_rs(r['min_cost_price'])})", callback_data=f"reprice_item:{r['id']}")]
            )
    else:
        lines.append("<i>No products have a minimum cost price yet. Use /setrule or set it on the website.</i>")
    kb_rows.append([InlineKeyboardButton("🏠 Menu", callback_data="menu_home")])
    return "\n".join(lines), InlineKeyboardMarkup(kb_rows)


def _item_run_menu_text_and_kb(row) -> tuple[str, InlineKeyboardMarkup]:
    m_id = int(row["id"])
    bb_state = "🟢 WINNING" if is_target_seller(row["seller"]) else ("⚠️ UNKNOWN" if _is_unknown(row["seller"]) else "🔴 LOST")
    text = (
        f"⚙️ <b>Manual Run Options — #{m_id}</b>\n\n"
        f"📦 <b>{_esc(row['title'] or row['sku'])}</b>\n"
        f"🏷️ SKU: <code>{_esc(row['sku'] or 'NO-SKU')}</code>\n"
        f"🏪 Buy Box: {bb_state} <b>{_esc(row['seller'])}</b> ({_esc(row['price'])})\n"
        f"💰 Last EMIS Cost: <code>{_fmt_rs(row['last_emis_cost'])}</code> | Stock: <code>{_esc(row['last_emis_stock'] or '—')}</code>\n"
        f"🛡️ Rule: <b>{_esc(_rule_badge(row))}</b>\n"
        f"🔐 Mode: <b>{_mode_label()}</b>"
    )
    kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🔄 Check Live Now", callback_data=f"check_single:{m_id}"),
                InlineKeyboardButton("🧪 Dry-Run Preview", callback_data=f"dryrun_item:{m_id}"),
            ],
            [
                InlineKeyboardButton("🔐 Send Reprice Prompt", callback_data=f"prompt_item:{m_id}"),
            ],
            [
                InlineKeyboardButton("🏃 Live Progress", callback_data="menu_runs"),
                InlineKeyboardButton("⬅️ Back", callback_data="menu_reprice_hub"),
            ],
        ]
    )
    return text, kb


def _runs_text_and_kb(chat_id: int) -> tuple[str, InlineKeyboardMarkup]:
    active_rows = get_active_run_records(chat_id)
    recent_rows = get_recent_run_records(chat_id, limit=8)
    done_rows = [r for r in recent_rows if r["status"] not in ("queued", "running", "waiting", "stopping")][:5]

    lines = [f"🏃 <b>Live Progress &amp; Runs (Bot + Website)</b>\nMode: {_mode_label()}\n"]
    buttons = []
    if active_rows:
        lines.append(f"<b>Active Runs ({len(active_rows)}):</b>")
        for r in active_rows:
            src = "WEB" if (r["source"] or "").lower() == "web" else "BOT"
            mode_tag = "DRY" if r["dry_run"] else "LIVE"
            total = int(r["progress_total"] or r["max_steps"] or 0)
            done = int(r["progress_done"] or r["current_step"] or 0)
            bar = render_progress_bar(done, total) if total > 0 else "░░░░░░░░░░"
            title_lbl = r["sku"] or r["title"] or r["kind"].upper()
            cost_txt = ""
            if r["current_cost"] is not None:
                cost_txt = f" | Cost: <code>{_fmt_rs(r['current_cost'])}</code>"
                if r["min_cost"] is not None:
                    cost_txt += f" (Min {_fmt_rs(r['min_cost'])})"
            lines.append(
                f"• <b>Run #{r['id']}</b> [{src}|{mode_tag}] <code>{_esc(title_lbl)}</code> ({_esc(r['status'].upper())})\n"
                f"  <code>{bar}</code> {done}/{total}{cost_txt}\n"
                f"  📌 {_esc(r['last_message'] or 'Working...')}\n"
                f"  🕒 {_esc(r['updated_at'] or r['started_at'])}"
            )
            buttons.append([InlineKeyboardButton(f"⏹ Stop Run #{r['id']} ({title_lbl[:18]})", callback_data=f"run_stop_id:{r['id']}")])
        buttons.append([InlineKeyboardButton("⏹ Stop All Active Runs", callback_data="reprice_stop:all")])
    else:
        lines.append("<i>No active runs right now.</i>")

    if done_rows:
        lines.append("\n<b>Recent Finished Runs:</b>")
        for r in done_rows:
            src = "WEB" if (r["source"] or "").lower() == "web" else "BOT"
            mode_tag = "DRY" if r["dry_run"] else "LIVE"
            title_lbl = r["sku"] or r["title"] or r["kind"].upper()
            lines.append(
                f"• #{r['id']} [{src}|{mode_tag}] <b>{_esc((r['status'] or '').upper())}</b> <code>{_esc(title_lbl)}</code>\n"
                f"  {_esc((r['last_message'] or '')[:90])} ({_esc(r['finished_at'] or r['updated_at'])})"
            )

    buttons.append(
        [
            InlineKeyboardButton("🔄 Refresh Progress", callback_data="menu_runs"),
            InlineKeyboardButton("🤖 Reprice / Run", callback_data="menu_reprice_hub"),
        ]
    )
    buttons.append([InlineKeyboardButton("🏠 Menu", callback_data="menu_home")])
    return "\n".join(lines), InlineKeyboardMarkup(buttons)


def _logs_text(chat_id: int) -> str:
    logs = get_recent_reprice_logs(chat_id, limit=12)
    if not logs:
        return "📜 <b>Reprice Logs</b>\n\nNo repricing events logged yet."
    lines = ["📜 <b>Recent Reprice Logs</b>\n"]
    for log in logs:
        tag = "[DRY]" if log["dry_run"] else "[LIVE]"
        price_part = ""
        if log["old_cost_price"] is not None and log["new_cost_price"] is not None:
            price_part = f" {_fmt_rs(log['old_cost_price'])} → {_fmt_rs(log['new_cost_price'])}"
        elif log["old_cost_price"] is not None:
            price_part = f" {_fmt_rs(log['old_cost_price'])}"
        lines.append(
            f"• <b>{_esc(log['status'])}</b> {tag} <code>{_esc(log['sku'])}</code>{price_part}\n"
            f"  {_esc(log['created_at'])}"
            + (f" — {_esc(log['note'][:100])}" if log["note"] else "")
        )
    return "\n".join(lines)


# --- COMMAND HANDLERS ---


async def web_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _ensure_authorized(update):
        return
    if not WEB_ENABLED:
        await update.message.reply_text("ℹ️ Built-in web dashboard is disabled (`WEB_ENABLED=false` in .env).")
        return
    token = create_browser_session_token(update.effective_chat.id, BOT_TOKEN, WEB_AUTH_TTL_SECONDS)
    local_base = WEB_LOCAL_URL or f"http://127.0.0.1:{WEB_PORT}"
    local_auth_url = f"{local_base}/auth?token={token}"
    if WEB_PUBLIC_URL.startswith("https://"):
        browser_url = f"{WEB_PUBLIC_URL}/auth?token={token}"
        kb = InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("📱 Open Dashboard (Mini App)", web_app=WebAppInfo(url=WEB_PUBLIC_URL))],
                [InlineKeyboardButton("🌐 Open in Browser (24h Link)", url=browser_url)],
            ]
        )
        local_line = (
            f"\n• Tailscale / LAN (24h): <a href=\"{_esc(local_auth_url)}\">{_esc(local_base)}</a>"
            if WEB_LOCAL_URL
            else ""
        )
        await update.message.reply_text(
            "📱 <b>Wexpo Snapmint Dashboard</b>\n\n"
            "Tap below to open the full website right inside Telegram:\n"
            f"• Mode: <b>{_mode_label()}</b>\n"
            "• Auto-authenticated with your Telegram account\n"
            "• All unauthorized visitors are blocked"
            + local_line,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
            reply_markup=kb,
        )
        return

    local_section = (
        f"\n\n🖥️ <b>Open on Tailscale / PC Browser (24h Link):</b>\n"
        f"<a href=\"{_esc(local_auth_url)}\">{_esc(local_auth_url)}</a>\n"
        if WEB_LOCAL_URL
        else ""
    )
    await update.message.reply_text(
        "🌐 <b>Built-in Dashboard is running locally inside this bot!</b>\n"
        f"Local address on bot server: <code>http://{_esc(WEB_HOST)}:{WEB_PORT}/</code>"
        + local_section
        + "\nTo open it inside Telegram as a <b>Mini App</b>, Telegram requires an <b>HTTPS</b> URL:\n"
        "1. On the bot machine, run <code>bash run_error_pc.sh</code> (auto-starts Cloudflare HTTPS tunnel + bot), or run:\n"
        f"<code>cloudflared tunnel --url http://127.0.0.1:{WEB_PORT}</code>\n"
        "2. Copy the <code>https://...trycloudflare.com</code> URL into <code>.env</code> as <code>WEB_PUBLIC_URL=...</code> and restart <code>bot.py</code>.",
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )


async def start_or_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _ensure_authorized(update):
        return
    context.user_data.pop("awaiting", None)
    await update.message.reply_text(
        _main_panel_text(),
        parse_mode=ParseMode.HTML,
        reply_markup=_main_panel_keyboard(),
    )


async def add_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _ensure_authorized(update):
        return
    text = update.message.text or ""
    payload = re.sub(r"^/(?:add|bulkadd)(?:@\w+)?\s*", "", text, flags=re.IGNORECASE).strip()
    items = _parse_url_lines(payload)

    if not items:
        context.user_data["awaiting"] = "add_links"
        await update.message.reply_text(
            _add_instructions_text(),
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
        return

    context.user_data.pop("awaiting", None)
    msg = await update.message.reply_text(
        f"🔍 Checking {len(items)} Snapmint link(s)...",
        parse_mode=ParseMode.HTML,
    )
    await _process_add_items(update.effective_chat.id, items, msg)


async def addsku_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _ensure_authorized(update):
        return
    raw = re.sub(r"^/addsku(?:@\w+)?\s*", "", update.message.text or "", flags=re.IGNORECASE).strip()
    parts = [p.strip() for p in raw.split("|")]
    if len(parts) < 2 or not parts[0]:
        await update.message.reply_text(
            "Usage: <code>/addsku &lt;SKU&gt; | &lt;MIN_COST&gt; [| &lt;STEP&gt;]</code>\n"
            "Example: <code>/addsku VV80FE8128MG | 48500 | 100</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    sku = parts[0]
    min_cost = _parse_money(parts[1])
    step = _parse_money(parts[2]) if len(parts) >= 3 and parts[2] else DEFAULT_PRICE_STEP
    if not min_cost or not step:
        await update.message.reply_text(
            "Invalid minimum cost or step amount. Use positive numbers, e.g. <code>/addsku VV80FE8128MG | 48500 | 100</code>.",
            parse_mode=ParseMode.HTML,
        )
        return

    msg = await update.message.reply_text(f"🔍 Looking up SKU <code>{_esc(sku)}</code> on EMIS (read-only)...", parse_mode=ParseMode.HTML)
    product, err = await emis_client.get_product_by_sku(sku)
    if err or not product:
        await msg.edit_text(f"❌ EMIS lookup failed for <code>{_esc(sku)}</code>: {_esc(err or 'Not found')}", parse_mode=ParseMode.HTML)
        return
    if not product.snapmint_url:
        await msg.edit_text(
            f"⚠️ Found SKU <code>{_esc(product.sku)}</code> on EMIS, but no public Snapmint URL was linked. Add manually with /add.",
            parse_mode=ParseMode.HTML,
        )
        return

    url = clean_url(product.snapmint_url)
    pdp, pdp_err = await fetch_snapmint_seller(url, fresh=True)
    title = pdp["title"] if pdp else product.title
    seller = pdp["seller"] if pdp else "UNKNOWN / NOT FOUND"
    price = pdp["price"] if pdp else _fmt_rs(product.selling_price)

    chat_id = update.effective_chat.id
    m_id, created = upsert_monitor(chat_id, url, title, seller, price, sku=product.sku)
    set_monitor_rule(chat_id, m_id, min_cost_price=min_cost, price_step=step, auto_reprice=True)
    update_monitor_emis_snapshot(
        m_id,
        product.cost_price,
        product.quantity,
        product.stock_status,
        product.buybox_cost_raw,
    )

    badge = "🟢 WINNING" if is_target_seller(seller) else ("⚠️ UNKNOWN" if _is_unknown(seller) else "🔴 LOST")
    stock_badge = "✅" if product.is_in_stock else "⏸️ Out Of Stock (no changes allowed)"
    await msg.edit_text(
        f"✅ <b>{'Added' if created else 'Updated'} Monitor #{m_id}</b>\n\n"
        f"📦 <b>{_esc(title)}</b>\n"
        f"🏷️ SKU: <code>{_esc(product.sku)}</code>\n"
        f"🏪 Buy Box: {badge} <b>{_esc(seller)}</b> ({_esc(price)})\n"
        f"📦 Stock: {stock_badge} <b>{_esc(product.stock_status)}</b> (Qty: {product.quantity})\n"
        f"💰 EMIS Cost Price: <code>{_fmt_rs(product.cost_price)}</code> | Buybox Cost: <code>{_esc(product.buybox_cost_raw)}</code>\n"
        f"🛡️ Rule: Min <b>{_fmt_rs(min_cost)}</b> | Step <code>-₹{format_price_value(step)}</code> ({_mode_label()})\n"
        + (f"⚠️ Snapmint fetch note: {_esc(pdp_err)}\n" if pdp_err else "")
        + f"\nUse <code>/reprice {_esc(product.sku)}</code> to test permission prompt.",
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
        reply_markup=_menu_only_keyboard(),
    )


async def emis_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _ensure_authorized(update):
        return
    if not context.args:
        await update.message.reply_text(
            "Usage: <code>/emis &lt;SKU&gt;</code>\nExample: <code>/emis VV80FE8128MG</code>",
            parse_mode=ParseMode.HTML,
        )
        return
    sku = " ".join(context.args).strip()
    msg = await update.message.reply_text(f"🔍 Checking EMIS + Snapmint for <code>{_esc(sku)}</code> (read-only)...", parse_mode=ParseMode.HTML)
    product, err = await emis_client.get_product_by_sku(sku)
    if err or not product:
        await msg.edit_text(f"❌ {_esc(err or 'Not found')}", parse_mode=ParseMode.HTML)
        return

    seller_line = "N/A"
    if product.snapmint_url:
        pdp, pdp_err = await fetch_snapmint_seller(clean_url(product.snapmint_url), fresh=True)
        if pdp:
            badge = "🟢" if is_target_seller(pdp["seller"]) else "🔴"
            seller_line = f"{badge} <b>{_esc(pdp['seller'])}</b> ({_esc(pdp['price'])})"
        else:
            seller_line = f"⚠️ {_esc(pdp_err or 'Fetch failed')}"

    stock_line = (
        f"✅ <b>{_esc(product.stock_status)}</b> (Qty: {product.quantity})"
        if product.is_in_stock
        else f"⏸️ <b>{_esc(product.stock_status or 'Out Of Stock')}</b> (Qty: {product.quantity}) — repricing blocked"
    )
    mon = get_monitor_by_id_or_sku(update.effective_chat.id, product.sku)
    rule_line = _rule_badge(mon) if mon else "Not tracked (use /addsku)"

    await msg.edit_text(
        f"🧾 <b>EMIS Live Read-Only Check</b>\n\n"
        f"📦 <b>{_esc(product.title)}</b>\n"
        f"🏷️ SKU: <code>{_esc(product.sku)}</code> ({_esc(product.product_type)})\n"
        f"🏪 Snapmint Buy Box: {seller_line}\n"
        f"📦 Stock: {stock_line}\n"
        f"💵 MRP: <code>{_fmt_rs(product.mrp)}</code> | Selling: <code>{_fmt_rs(product.selling_price)}</code>\n"
        f"💰 <b>Your Cost Price:</b> <code>{_fmt_rs(product.cost_price)}</code>\n"
        f"📊 EMIS Buybox Cost/Transfer: <code>{_esc(product.buybox_cost_raw)}</code>\n"
        f"⚙️ Rule: <code>{_esc(rule_line)}</code>\n"
        + (f"🔗 <a href=\"{_esc(product.snapmint_url)}\">Open Snapmint</a>" if product.snapmint_url else ""),
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )


async def setrule_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _ensure_authorized(update):
        return
    raw = re.sub(r"^/setrule(?:@\w+)?\s*", "", update.message.text or "", flags=re.IGNORECASE).strip()
    parts = [p.strip() for p in raw.split("|")]
    if len(parts) < 2 or not parts[0]:
        await update.message.reply_text(
            "Usage: <code>/setrule &lt;ID or SKU&gt; | &lt;MIN_COST&gt; [| &lt;STEP&gt;]</code>\n"
            "Example: <code>/setrule VV80FE8128MG | 48500 | 100</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    ref = parts[0]
    min_cost = _parse_money(parts[1])
    step = _parse_money(parts[2]) if len(parts) >= 3 and parts[2] else DEFAULT_PRICE_STEP
    if not min_cost or not step:
        await update.message.reply_text("Invalid minimum cost or step amount.", parse_mode=ParseMode.HTML)
        return

    chat_id = update.effective_chat.id
    mon = get_monitor_by_id_or_sku(chat_id, ref)
    if not mon:
        await update.message.reply_text(
            f"Monitor <code>{_esc(ref)}</code> not found. Add it via <code>/addsku {_esc(ref)} | {format_price_value(min_cost)} | {format_price_value(step)}</code>.",
            parse_mode=ParseMode.HTML,
        )
        return
    if not (mon["sku"] or "").strip():
        await update.message.reply_text(
            f"Monitor <b>#{mon['id']}</b> has no SKU yet. Set it first with <code>/setsku {mon['id']} | YOUR_SKU</code>.",
            parse_mode=ParseMode.HTML,
        )
        return

    set_monitor_rule(chat_id, int(mon["id"]), min_cost_price=min_cost, price_step=step, auto_reprice=True)
    await update.message.reply_text(
        f"✅ <b>Rule Saved for #{mon['id']}</b> (<code>{_esc(mon['sku'])}</code>)\n"
        f"🛡️ Min Cost Price: <b>{_fmt_rs(min_cost)}</b>\n"
        f"📉 Step Amount: <code>-₹{format_price_value(step)}</code>\n"
        f"Mode: <b>{_mode_label()}</b> (bot always asks permission before lowering!)",
        parse_mode=ParseMode.HTML,
    )


async def ruleoff_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _ensure_authorized(update):
        return
    ref = _strip_command(update.message.text or "", "ruleoff")
    if not ref:
        await update.message.reply_text("Usage: <code>/ruleoff &lt;ID or SKU&gt;</code>", parse_mode=ParseMode.HTML)
        return
    mon = get_monitor_by_id_or_sku(update.effective_chat.id, ref)
    if not mon:
        await update.message.reply_text("Monitor not found.")
        return
    disable_monitor_rule(update.effective_chat.id, int(mon["id"]))
    repricer.stop_run(int(mon["id"]), chat_id=update.effective_chat.id)
    await update.message.reply_text(
        f"⏸️ Auto-reprice prompts disabled for <b>#{mon['id']}</b> (<code>{_esc(mon['sku'] or 'NO-SKU')}</code>).",
        parse_mode=ParseMode.HTML,
    )


async def rules_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _ensure_authorized(update):
        return
    text, kb = _rules_text_and_kb(update.effective_chat.id)
    await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)


async def dryrun_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _ensure_authorized(update):
        return
    chat_id = update.effective_chat.id
    ref = _strip_command(update.message.text or "", "dryrun")
    if not ref or ref.lower() == "all":
        ruled = get_ruled_monitors(chat_id)
        if not ruled:
            await update.message.reply_text(
                "No products have a minimum cost price rule yet. Set one with <code>/setrule SKU | MIN | STEP</code> or on the website.",
                parse_mode=ParseMode.HTML,
            )
            return
        msg = await update.message.reply_text(f"🧪 Running safe dry-run preview on {len(ruled)} ruled product(s)...")
        results = []
        for idx, r in enumerate(ruled, start=1):
            await msg.edit_text(
                f"🧪 <b>Dry-Run Progress</b>\n<code>{render_progress_bar(idx - 1, len(ruled))}</code> {idx - 1}/{len(ruled)}\nChecking <code>{_esc(r['sku'] or '#' + str(r['id']))}</code>...",
                parse_mode=ParseMode.HTML,
            )
            ok, txt = await repricer.run_dry_preview(r)
            results.append(txt if ok else f"❌ {_esc(r['sku'] or r['id'])}: {txt}")
        await msg.edit_text(
            "\n\n".join(results[:6]) + (f"\n\n…and {len(results) - 6} more (see /runs or website)." if len(results) > 6 else ""),
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏃 Live Progress", callback_data="menu_runs"), InlineKeyboardButton("🏠 Menu", callback_data="menu_home")]]),
        )
        return

    mon = get_monitor_by_id_or_sku(chat_id, ref)
    if not mon:
        await update.message.reply_text(f"Monitor <code>{_esc(ref)}</code> not found.", parse_mode=ParseMode.HTML)
        return
    msg = await update.message.reply_text(f"🧪 Running live read-only dry-run preview for <code>{_esc(mon['sku'] or ref)}</code>...", parse_mode=ParseMode.HTML)
    ok, txt = await repricer.run_dry_preview(mon)
    await msg.edit_text(
        txt if ok else f"⚠️ {txt}",
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏃 Live Progress", callback_data="menu_runs"), InlineKeyboardButton("🤖 Run Hub", callback_data="menu_reprice_hub")]]),
    )


async def reprice_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _ensure_authorized(update):
        return
    chat_id = update.effective_chat.id
    raw_ref = _strip_command(update.message.text or "", "reprice")
    if raw_ref:
        max_steps_override = None
        ref = raw_ref
        if "|" in raw_ref:
            ref_part, steps_part = [p.strip() for p in raw_ref.split("|", 1)]
            ref = ref_part
            if steps_part.isdigit() and int(steps_part) > 0:
                max_steps_override = int(steps_part)
        mon = get_monitor_by_id_or_sku(chat_id, ref)
        if not mon:
            await update.message.reply_text(f"Monitor <code>{_esc(ref)}</code> not found.", parse_mode=ParseMode.HTML)
            return
        msg = await update.message.reply_text("🔍 Checking live Snapmint Buy Box & EMIS stock/cost (read-only)...")
        pdp, pdp_err = await fetch_snapmint_seller(mon["url"], fresh=True)
        if pdp_err or not pdp:
            await msg.edit_text(f"❌ Snapmint check failed: {_esc(pdp_err or 'Unknown error')}")
            return
        update_monitor_check(int(mon["id"]), pdp["title"], pdp["seller"], pdp["price"])
        ok, reason = await repricer.send_permission_prompt(
            context.bot,
            mon,
            pdp["seller"],
            force=True,
            max_steps_override=max_steps_override,
        )
        if ok:
            await msg.edit_text("✅ Permission request sent below. Nothing changes until you click Approve.")
        else:
            kb = InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("🧪 Run Dry-Run Preview", callback_data=f"dryrun_item:{mon['id']}")],
                    [InlineKeyboardButton("🤖 Open Run Hub", callback_data="menu_reprice_hub")],
                ]
            )
            await msg.edit_text(
                f"ℹ️ Skipped: {_esc(reason)}\n\nYou can still run a safe read-only preview below.",
                reply_markup=kb,
            )
        return

    text, kb = _reprice_hub_text_and_kb(chat_id)
    await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)


async def _prompt_all_eligible_lost(bot, chat_id: int, force: bool = False) -> tuple[int, str]:
    rows = get_monitors(chat_id)
    sent = 0
    skip_lines: list[str] = []
    for r in rows:
        if not r["min_cost_price"] or not r["auto_reprice"]:
            continue
        if is_target_seller(r["seller"]):
            skip_lines.append(f"• {r['sku'] or '#' + str(r['id'])}: Already winning Buy Box ({r['seller']})")
            continue
        if _is_unknown(r["seller"]):
            skip_lines.append(f"• {r['sku'] or '#' + str(r['id'])}: Seller UNKNOWN (run /check ruled first)")
            continue
        ok, reason = await repricer.send_permission_prompt(bot, r, r["seller"], force=force)
        if ok:
            sent += 1
        else:
            skip_lines.append(f"• {r['sku'] or '#' + str(r['id'])}: {reason}")
    if sent == 0 and not skip_lines:
        skip_lines.append("• No products have an enabled min-cost rule yet.")
    return sent, "\n".join(skip_lines[:12])


async def runs_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _ensure_authorized(update):
        return
    text, kb = _runs_text_and_kb(update.effective_chat.id)
    await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)


async def stop_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _ensure_authorized(update):
        return
    chat_id = update.effective_chat.id
    arg = _strip_command(update.message.text or "", "stop") or "all"
    if arg.lower() == "all":
        _check_stop_event.set()
        count = repricer.stop_all(chat_id=chat_id)
        await update.message.reply_text(f"⏹ Sent stop signal to <b>{count}</b> active run(s) (bot + website).", parse_mode=ParseMode.HTML)
        return
    if arg.isdigit():
        if request_stop_run(int(arg), chat_id=chat_id):
            await update.message.reply_text(f"⏹ Sent stop signal to run <b>#{arg}</b>.", parse_mode=ParseMode.HTML)
            return
    mon = get_monitor_by_id_or_sku(chat_id, arg)
    if not mon:
        await update.message.reply_text("Run ID / Monitor not found.")
        return
    if repricer.stop_run(int(mon["id"]), chat_id=chat_id):
        await update.message.reply_text(f"⏹ Stopping repricing for <code>{_esc(mon['sku'] or mon['id'])}</code>...", parse_mode=ParseMode.HTML)
    else:
        await update.message.reply_text("No active repricing run for that product.")


# --- ADMIN-ONLY USER ACCESS & EXCEL IMPORT COMMANDS ---


async def allowuser_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _ensure_admin(update):
        return
    raw = _strip_command(update.message.text or "", "allowuser")
    if not raw:
        await update.message.reply_text(
            "Usage: <code>/allowuser &lt;CHAT_ID&gt; [| &lt;NAME&gt;]</code>\n"
            "Example: <code>/allowuser 123456789 | Team Member</code>",
            parse_mode=ParseMode.HTML,
        )
        return
    if "|" in raw:
        id_part, label = [p.strip() for p in raw.split("|", 1)]
    else:
        parts = raw.split(None, 1)
        id_part = parts[0].strip()
        label = parts[1].strip() if len(parts) > 1 else ""
    if not id_part.lstrip("-").isdigit():
        await update.message.reply_text("Invalid Telegram Chat ID (must be numeric).")
        return
    target_id = int(id_part)
    created = authorize_user(target_id, label=label, added_by=update.effective_chat.id)
    action = "Added" if created else "Updated"
    lbl_txt = f" ({_esc(label)})" if label else ""
    await update.message.reply_text(
        f"✅ <b>{action} Allowed User:</b> <code>{target_id}</code>{lbl_txt}\n"
        "Bot will now respond to this Chat ID.",
        parse_mode=ParseMode.HTML,
    )


async def revokeuser_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _ensure_admin(update):
        return
    raw = _strip_command(update.message.text or "", "revokeuser")
    if not raw or not raw.lstrip("-").isdigit():
        await update.message.reply_text(
            "Usage: <code>/revokeuser &lt;CHAT_ID&gt;</code>",
            parse_mode=ParseMode.HTML,
        )
        return
    target_id = int(raw)
    if target_id in ADMIN_CHAT_IDS:
        await update.message.reply_text("⚠️ Cannot revoke an Admin Chat ID.")
        return
    stopped = repricer.stop_all(chat_id=target_id)
    removed = revoke_user(target_id)
    if removed:
        extra = f" Stopped {stopped} active run(s)." if stopped else ""
        await update.message.reply_text(
            f"🚫 Revoked access for <code>{target_id}</code>.{extra}\n"
            "Bot will now silently ignore this Chat ID.",
            parse_mode=ParseMode.HTML,
        )
    else:
        await update.message.reply_text(f"Chat ID <code>{target_id}</code> was not in the dynamic allowlist.", parse_mode=ParseMode.HTML)


async def users_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _ensure_admin(update):
        return
    db_users = get_authorized_users()
    lines = ["👥 <b>Authorized Bot Users</b>\n"]
    lines.append(
        "<b>Admins:</b> "
        + (", ".join(f"<code>{i}</code>" for i in sorted(ADMIN_CHAT_IDS)) if ADMIN_CHAT_IDS else "None")
    )
    if ALLOWED_CHAT_IDS:
        lines.append("<b>Static (.env):</b> " + ", ".join(f"<code>{i}</code>" for i in sorted(ALLOWED_CHAT_IDS)))
    if db_users:
        lines.append("\n<b>Added by Admin:</b>")
        for u in db_users:
            lbl = f" — {_esc(u['label'])}" if u["label"] else ""
            lines.append(f"• <code>{u['chat_id']}</code>{lbl} ({_esc(u['added_at'])})")
    else:
        lines.append("\nNo extra users added yet. Use <code>/allowuser CHAT_ID | NAME</code>.")
    lines.append("\n<i>All other Chat IDs are silently ignored.</i>")
    await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


async def importlinks_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _ensure_admin(update):
        return
    path = Path(LINKS_CATALOG_FILE)
    if not path.exists():
        await update.message.reply_text(
            f"Catalog file <code>{_esc(str(path))}</code> not found. Send your <code>LINKS.xlsx</code> or <code>.csv</code> file directly in chat to import.",
            parse_mode=ParseMode.HTML,
        )
        return
    total, added, updated = import_file_for_chat(update.effective_chat.id, path)
    await update.message.reply_text(
        f"✅ <b>Catalog Imported</b>\n"
        f"Source: <code>{_esc(path.name)}</code>\n"
        f"Total Rows: <b>{total}</b> | Added: <b>{added}</b> | Updated: <b>{updated}</b>\n\n"
        "<i>No min cost prices were set yet — nothing will reprice until you run /setrule and approve.</i>\n"
        "Run <code>/check all</code> to check live Buy Box status for all products.",
        parse_mode=ParseMode.HTML,
    )


async def document_import_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _ensure_admin(update):
        return
    doc = update.message.document if update.message else None
    if not doc or not doc.file_name:
        return
    ext = Path(doc.file_name).suffix.lower()
    if ext not in (".xlsx", ".csv"):
        return
    msg = await update.message.reply_text(f"📥 Importing <code>{_esc(doc.file_name)}</code>...", parse_mode=ParseMode.HTML)
    tg_file = await doc.get_file()
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(suffix=ext, delete=False) as tmp:
            tmp_path = tmp.name
        await tg_file.download_to_drive(custom_path=tmp_path)
        total, added, updated = import_file_for_chat(update.effective_chat.id, tmp_path)
        await msg.edit_text(
            f"✅ <b>Imported {_esc(doc.file_name)}</b>\n"
            f"Total Rows: <b>{total}</b> | Added: <b>{added}</b> | Updated: <b>{updated}</b>\n"
            "Run <code>/check all</code> to fetch live Snapmint Buy Box sellers.",
            parse_mode=ParseMode.HTML,
        )
    except Exception as exc:
        await msg.edit_text(f"❌ Import failed: {_esc(exc)}")
    finally:
        if tmp_path:
            try:
                Path(tmp_path).unlink(missing_ok=True)
            except Exception:
                pass


async def logs_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _ensure_authorized(update):
        return
    await update.message.reply_text(_logs_text(update.effective_chat.id), parse_mode=ParseMode.HTML, reply_markup=_menu_only_keyboard())


async def lost_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _ensure_authorized(update):
        return
    chat_id = update.effective_chat.id
    rows = [
        r
        for r in get_monitors(chat_id)
        if not is_target_seller(r["seller"]) and not _is_unknown(r["seller"])
    ]
    text, kb = _paginated_list_view(
        rows=rows,
        page=1,
        header_prefix="❌ <b>My Lost Products</b>",
        empty_text="🎉 <b>No Lost Products!</b> You are winning all tracked Buy Boxes.",
        callback_prefix="menu_lost",
    )
    await update.message.reply_text(
        text,
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
        reply_markup=kb,
    )


async def list_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _ensure_authorized(update):
        return
    chat_id = update.effective_chat.id
    rows = get_monitors(chat_id)
    text, kb = _paginated_list_view(
        rows=rows,
        page=1,
        header_prefix="📋 <b>All Tracked Products</b>",
        empty_text="No active monitors. Use /add or /addsku to start tracking.",
        callback_prefix="menu_list",
    )
    await update.message.reply_text(
        text,
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
        reply_markup=kb,
    )


async def find_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _ensure_authorized(update):
        return
    query = " ".join(context.args).strip() if context.args else ""
    if not query:
        context.user_data["awaiting"] = "find_query"
        await update.message.reply_text(
            "🔎 Send a <b>Product Name</b>, <b>SKU</b>, or <b>Seller Name</b> to search.\nSend /cancel to abort.",
            parse_mode=ParseMode.HTML,
        )
        return

    await _send_find_results(update.message, update.effective_chat.id, query)


async def _send_find_results(message, chat_id: int, query: str) -> None:
    rows = search_monitors(chat_id, query)
    if not rows:
        await message.reply_text(
            f"No tracked products matched <code>{_esc(query)}</code>.",
            parse_mode=ParseMode.HTML,
            reply_markup=_menu_only_keyboard(),
        )
        return

    lines = [f"🔎 <b>Search Results for</b> <code>{_esc(query)}</code> ({len(rows)}):\n"]
    for idx, r in enumerate(rows[:15], start=1):
        icon = "🟢" if is_target_seller(r["seller"]) else "🔴"
        sku_display = r["sku"] if r["sku"] else "N/A"
        lines.append(
            f"{idx}. {icon} <b>{_esc(r['title'])}</b> [ID: <code>#{r['id']}</code>]\n"
            f"🏷️ SKU: <code>{_esc(sku_display)}</code>\n"
            f"🏪 Buy Box: <b>{_esc(r['seller'])}</b> ({_esc(r['price'])})\n"
            f"⚙️ {_esc(_rule_badge(r))}\n"
            f"🔗 <a href=\"{_esc(r['url'])}\">Open Snapmint</a>"
        )
    if len(rows) > 15:
        lines.append(f"…and {len(rows) - 15} more matches.")

    await message.reply_text(
        "\n\n".join(lines),
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
        reply_markup=_menu_only_keyboard(),
    )


async def setsku_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _ensure_authorized(update):
        return
    raw = re.sub(r"^/setsku(?:@\w+)?\s*", "", update.message.text or "", flags=re.IGNORECASE).strip()
    if "|" not in raw:
        await update.message.reply_text(
            "Usage: <code>/setsku &lt;ID&gt; | &lt;SKU&gt;</code>\nExample: <code>/setsku 1 | VV80FE8128MG</code>",
            parse_mode=ParseMode.HTML,
        )
        return
    id_part, sku_part = raw.split("|", 1)
    if not id_part.strip().isdigit() or not sku_part.strip():
        await update.message.reply_text("Invalid ID or SKU. Example: <code>/setsku 1 | VV80FE8128MG</code>", parse_mode=ParseMode.HTML)
        return

    ok = update_monitor_sku(update.effective_chat.id, int(id_part.strip()), sku_part.strip())
    if ok:
        await update.message.reply_text(
            f"✅ Updated SKU for monitor <b>#{id_part.strip()}</b> to <code>{_esc(sku_part.strip())}</code>.",
            parse_mode=ParseMode.HTML,
        )
    else:
        await update.message.reply_text("Monitor ID not found.")


async def remove_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _ensure_authorized(update):
        return
    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text("Usage: <code>/remove &lt;id&gt;</code>", parse_mode=ParseMode.HTML)
        return

    m_id = int(context.args[0])
    repricer.stop_run(m_id, chat_id=update.effective_chat.id)
    if delete_monitor(update.effective_chat.id, m_id):
        await update.message.reply_text(f"🗑️ Removed monitor <b>#{m_id}</b>.", parse_mode=ParseMode.HTML)
    else:
        await update.message.reply_text("Monitor ID not found.")


async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _ensure_authorized(update):
        return
    context.user_data.pop("awaiting", None)
    await update.message.reply_text(
        "Cancelled.",
        reply_markup=_main_panel_keyboard(),
    )


def _build_csv_bytes(rows) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "ID",
            "Title",
            "SKU",
            "Status",
            "Sold By",
            "Price",
            "Min Cost Price",
            "Step",
            "Auto Reprice",
            "Last EMIS Cost",
            "EMIS Stock",
            "EMIS Qty",
            "EMIS Buybox Cost",
            "URL",
            "Last Checked",
            "Last Error",
        ]
    )
    for r in rows:
        if is_target_seller(r["seller"]):
            status = "WINNING"
        elif _is_unknown(r["seller"]):
            status = "UNKNOWN"
        else:
            status = "LOST"
        writer.writerow(
            [
                r["id"],
                r["title"],
                r["sku"] or "",
                status,
                r["seller"],
                r["price"],
                "" if r["min_cost_price"] is None else format_price_value(r["min_cost_price"]),
                "" if r["price_step"] is None else format_price_value(r["price_step"]),
                "ON" if r["auto_reprice"] else "OFF",
                "" if r["last_emis_cost"] is None else format_price_value(r["last_emis_cost"]),
                r["last_emis_stock"] or "",
                "" if r["last_emis_qty"] is None else r["last_emis_qty"],
                r["last_emis_buybox_cost"] or "",
                r["url"],
                r["last_checked"],
                r["last_error"],
            ]
        )
    return ("\ufeff" + buf.getvalue()).encode("utf-8")


async def _send_excel_csv(chat_id: int, bot, reply_to_message=None) -> None:
    rows = get_monitors(chat_id)
    if not rows:
        text = "No tracked products to export. Use /add or /addsku first."
        if reply_to_message:
            await reply_to_message.reply_text(text)
        else:
            await bot.send_message(chat_id=chat_id, text=text)
        return

    csv_bytes = _build_csv_bytes(rows)
    filename = f"Wexpo_BuyBox_{datetime.now(IST).strftime('%Y-%m-%d_%H%M')}.csv"
    bio = io.BytesIO(csv_bytes)
    bio.name = filename
    await bot.send_document(
        chat_id=chat_id,
        document=bio,
        filename=filename,
        caption=f"📥 <b>{_esc(filename)}</b> ({len(rows)} products)",
        parse_mode=ParseMode.HTML,
    )


async def excel_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _ensure_authorized(update):
        return
    await _send_excel_csv(update.effective_chat.id, context.bot, reply_to_message=update.message)


def _check_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🔄 Check All", callback_data="check_run:all"),
                InlineKeyboardButton("⚙️ Check Ruled Only", callback_data="check_run:ruled"),
            ],
            [
                InlineKeyboardButton("❌ Check Lost Only", callback_data="check_run:lost"),
                InlineKeyboardButton("🟢 Check Winning Only", callback_data="check_run:winning"),
            ],
            [
                InlineKeyboardButton("🏃 Live Progress", callback_data="menu_runs"),
                InlineKeyboardButton("🏠 Menu", callback_data="menu_home"),
            ],
        ]
    )


async def check_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _ensure_authorized(update):
        return
    chat_id = update.effective_chat.id
    raw_arg = _strip_command(update.message.text or "", "check")
    if raw_arg:
        low = raw_arg.lower()
        if low in ("all", "lost", "winning", "ruled"):
            msg = await update.message.reply_text(f"🔄 Starting live check ({low})...")
            checked, changed, errors, stopped = await run_seller_check(
                context,
                filter_chat_id=chat_id,
                scope=low,
                progress_msg=msg,
            )
            status_hdr = "⏹ <b>Check Stopped</b>" if stopped else f"✅ <b>Check Complete ({_esc(low)})</b>"
            await msg.edit_text(
                f"{status_hdr}\nChecked: <b>{checked}</b> | Seller Changed: <b>{changed}</b> | Errors: <b>{errors}</b>",
                parse_mode=ParseMode.HTML,
                reply_markup=_menu_only_keyboard(),
            )
            return

        mon = get_monitor_by_id_or_sku(chat_id, raw_arg)
        if not mon:
            await update.message.reply_text(f"Monitor <code>{_esc(raw_arg)}</code> not found.", parse_mode=ParseMode.HTML)
            return
        msg = await update.message.reply_text(f"🔄 Checking <code>{_esc(mon['sku'] or raw_arg)}</code>...", parse_mode=ParseMode.HTML)
        checked, changed, errors, _ = await run_seller_check(
            context,
            filter_chat_id=chat_id,
            scope="single",
            monitor_id=int(mon["id"]),
            progress_msg=msg,
        )
        fresh = get_monitor_by_id(chat_id, int(mon["id"]))
        seller_txt = fresh["seller"] if fresh else "UNKNOWN"
        price_txt = fresh["price"] if fresh else "N/A"
        await msg.edit_text(
            f"✅ <b>Check Complete</b>\n"
            f"🏷️ SKU: <code>{_esc(mon['sku'] or '#' + str(mon['id']))}</code>\n"
            f"🏪 Sold By: <b>{_esc(seller_txt)}</b> ({_esc(price_txt)})\n"
            f"Changed: <b>{changed}</b> | Errors: <b>{errors}</b>",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⚙️ Run Options", callback_data=f"reprice_item:{mon['id']}"), InlineKeyboardButton("🏠 Menu", callback_data="menu_home")]]),
        )
        return

    await update.message.reply_text(
        "🔄 <b>Live Check Menu</b>\nChoose which products to check right now:",
        parse_mode=ParseMode.HTML,
        reply_markup=_check_menu_keyboard(),
    )


# --- TEXT MESSAGE HANDLER ---


async def text_input_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _ensure_authorized(update):
        return
    awaiting = context.user_data.get("awaiting")
    if not awaiting:
        return

    text = (update.message.text or "").strip()
    if awaiting == "add_links":
        items = _parse_url_lines(text)
        if not items:
            await update.message.reply_text(
                "No valid <code>snapmint.com</code> URLs found. Paste Snapmint URLs, use <code>/addsku</code>, or send /cancel.",
                parse_mode=ParseMode.HTML,
            )
            return
        context.user_data.pop("awaiting", None)
        msg = await update.message.reply_text(f"⏳ Adding {len(items)} Snapmint URL(s)...")
        await _process_add_items(update.effective_chat.id, items, msg)
        return

    if awaiting == "find_query":
        context.user_data.pop("awaiting", None)
        await _send_find_results(update.message, update.effective_chat.id, text)


# --- INLINE BUTTON CALLBACKS ---


async def callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _ensure_authorized(update):
        return
    query = update.callback_query
    await query.answer()
    data = query.data or ""
    chat_id = query.message.chat_id

    if data == "menu_home":
        context.user_data.pop("awaiting", None)
        await query.edit_message_text(
            _main_panel_text(),
            parse_mode=ParseMode.HTML,
            reply_markup=_main_panel_keyboard(),
        )
    elif data == "menu_summary":
        text, kb = _summary_text_and_kb(chat_id)
        await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
    elif data == "menu_rules":
        text, kb = _rules_text_and_kb(chat_id)
        await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
    elif data == "menu_reprice_hub":
        text, kb = _reprice_hub_text_and_kb(chat_id)
        await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
    elif data == "menu_runs":
        text, kb = _runs_text_and_kb(chat_id)
        await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
    elif data == "menu_logs":
        await query.edit_message_text(_logs_text(chat_id), parse_mode=ParseMode.HTML, reply_markup=_menu_only_keyboard())
    elif data == "menu_reprice_lost":
        await query.edit_message_text("🔍 Checking lost products with rules on EMIS (read-only)...")
        sent, skipped = await _prompt_all_eligible_lost(context.bot, chat_id, force=False)
        await query.edit_message_text(
            f"✅ Sent <b>{sent}</b> permission request(s)."
            + (f"\n\n<b>Skipped / Notes:</b>\n{_esc(skipped)}" if skipped else ""),
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🤖 Run Hub", callback_data="menu_reprice_hub"), InlineKeyboardButton("🏠 Menu", callback_data="menu_home")]]),
        )
    elif data == "dryrun_all":
        ruled = get_ruled_monitors(chat_id)
        if not ruled:
            await query.edit_message_text("No ruled products configured yet.", reply_markup=_menu_only_keyboard())
            return
        await query.edit_message_text(f"🧪 Running dry-run preview on {len(ruled)} ruled product(s)...")
        results = []
        for idx, r in enumerate(ruled, start=1):
            try:
                await query.edit_message_text(
                    f"🧪 <b>Dry-Run Progress</b>\n<code>{render_progress_bar(idx - 1, len(ruled))}</code> {idx - 1}/{len(ruled)}\nChecking <code>{_esc(r['sku'] or '#' + str(r['id']))}</code>...",
                    parse_mode=ParseMode.HTML,
                )
            except Exception:
                pass
            ok, txt = await repricer.run_dry_preview(r)
            results.append(txt if ok else f"❌ {_esc(r['sku'] or r['id'])}: {txt}")
        await query.edit_message_text(
            "\n\n".join(results[:6]) + (f"\n\n…and {len(results) - 6} more." if len(results) > 6 else ""),
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏃 Live Progress", callback_data="menu_runs"), InlineKeyboardButton("🤖 Run Hub", callback_data="menu_reprice_hub")]]),
        )
    elif data.startswith("reprice_item:"):
        m_id = int(data.split(":", 1)[1])
        row = get_monitor_by_id(chat_id, m_id)
        if not row:
            await query.edit_message_text("Monitor not found.", reply_markup=_menu_only_keyboard())
            return
        text, kb = _item_run_menu_text_and_kb(row)
        await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
    elif data.startswith("dryrun_item:"):
        m_id = int(data.split(":", 1)[1])
        row = get_monitor_by_id(chat_id, m_id)
        if not row:
            await query.edit_message_text("Monitor not found.", reply_markup=_menu_only_keyboard())
            return
        await query.edit_message_text(f"🧪 Running dry-run preview for <code>{_esc(row['sku'] or m_id)}</code>...", parse_mode=ParseMode.HTML)
        ok, txt = await repricer.run_dry_preview(row)
        await query.edit_message_text(
            txt if ok else f"⚠️ {txt}",
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Item Options", callback_data=f"reprice_item:{m_id}"), InlineKeyboardButton("🏃 Runs", callback_data="menu_runs")]]),
        )
    elif data.startswith("prompt_item:"):
        m_id = int(data.split(":", 1)[1])
        row = get_monitor_by_id(chat_id, m_id)
        if not row:
            await query.edit_message_text("Monitor not found.", reply_markup=_menu_only_keyboard())
            return
        await query.edit_message_text(f"🔍 Checking live Buy Box & EMIS for <code>{_esc(row['sku'] or m_id)}</code>...", parse_mode=ParseMode.HTML)
        pdp, pdp_err = await fetch_snapmint_seller(row["url"], fresh=True)
        if pdp_err or not pdp:
            await query.edit_message_text(f"❌ Snapmint check failed: {_esc(pdp_err or 'Unknown error')}", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back", callback_data=f"reprice_item:{m_id}")]]))
            return
        update_monitor_check(m_id, pdp["title"], pdp["seller"], pdp["price"])
        ok, reason = await repricer.send_permission_prompt(context.bot, row, pdp["seller"], force=True)
        if ok:
            await query.edit_message_text(
                "✅ Permission request sent below. Nothing changes until you approve.",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Item Options", callback_data=f"reprice_item:{m_id}")]]),
            )
        else:
            await query.edit_message_text(
                f"ℹ️ Skipped: {_esc(reason)}",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🧪 Dry-Run Preview", callback_data=f"dryrun_item:{m_id}"), InlineKeyboardButton("⬅️ Back", callback_data=f"reprice_item:{m_id}")]]),
            )
    elif data.startswith("check_single:"):
        m_id = int(data.split(":", 1)[1])
        row = get_monitor_by_id(chat_id, m_id)
        if not row:
            await query.edit_message_text("Monitor not found.", reply_markup=_menu_only_keyboard())
            return
        await query.edit_message_text(f"🔄 Checking <code>{_esc(row['sku'] or m_id)}</code>...", parse_mode=ParseMode.HTML)
        checked, changed, errors, _ = await run_seller_check(
            context,
            filter_chat_id=chat_id,
            scope="single",
            monitor_id=m_id,
            progress_msg=query.message,
        )
        fresh = get_monitor_by_id(chat_id, m_id)
        text, kb = _item_run_menu_text_and_kb(fresh or row)
        await query.edit_message_text(
            f"✅ <b>Live check done</b> (Changed: {changed}, Errors: {errors})\n\n" + text,
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
        )
    elif data.startswith("reprice_go:"):
        parts = data.split(":")
        approval_id_s = parts[1]
        mode = parts[2]
        max_steps_override = int(parts[3]) if len(parts) >= 4 and parts[3].isdigit() else None
        ok, msg_txt = await repricer.approve_and_start(
            int(approval_id_s),
            chat_id,
            mode,
            context.bot,
            max_steps_override=max_steps_override,
        )
        suffix = f"\n\n<b>Status:</b> {_esc(msg_txt)}" if ok else f"\n\n⚠️ {_esc(msg_txt)}"
        try:
            await query.edit_message_text(
                (query.message.text_html or _esc(query.message.text or "")) + suffix,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
                reply_markup=None,
            )
        except Exception:
            await context.bot.send_message(chat_id=chat_id, text=msg_txt)
    elif data.startswith("reprice_no:"):
        approval_id = int(data.split(":", 1)[1])
        ok, msg_txt = await repricer.decline_approval(approval_id, chat_id)
        suffix = f"\n\n❌ {_esc(msg_txt)}"
        try:
            await query.edit_message_text(
                (query.message.text_html or _esc(query.message.text or "")) + suffix,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
                reply_markup=None,
            )
        except Exception:
            await context.bot.send_message(chat_id=chat_id, text=msg_txt)
    elif data.startswith("run_stop_id:"):
        run_id = int(data.split(":", 1)[1])
        ok = request_stop_run(run_id, chat_id=chat_id)
        if run_id == _active_check_run_id:
            _check_stop_event.set()
        for run in repricer.get_active_runs(chat_id):
            if run.run_id == run_id:
                run.stop_event.set()
        await context.bot.send_message(
            chat_id=chat_id,
            text=f"⏹ Stop signal sent to Run <b>#{run_id}</b>." if ok else f"Run #{run_id} already finished.",
            parse_mode=ParseMode.HTML,
        )
        text, kb = _runs_text_and_kb(chat_id)
        try:
            await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
        except Exception:
            pass
    elif data.startswith("check_stop:"):
        _check_stop_event.set()
        rid = int(data.split(":", 1)[1]) if data.split(":", 1)[1].isdigit() else 0
        if rid:
            request_stop_run(rid, chat_id=chat_id)
        await context.bot.send_message(chat_id=chat_id, text="⏹ Stopping live check...")
    elif data.startswith("reprice_stop:"):
        target = data.split(":", 1)[1]
        if target == "all":
            _check_stop_event.set()
            count = repricer.stop_all(chat_id=chat_id)
            await context.bot.send_message(
                chat_id=chat_id,
                text=f"⏹ Sent stop signal to <b>{count}</b> active run(s).",
                parse_mode=ParseMode.HTML,
            )
        else:
            stopped = repricer.stop_run(int(target), chat_id=chat_id)
            await context.bot.send_message(
                chat_id=chat_id,
                text="⏹ Stopping repricing..." if stopped else "Run already finished.",
            )
    elif data.startswith("menu_lost:"):
        page = int(data.split(":", 1)[1])
        rows = [
            r
            for r in get_monitors(chat_id)
            if not is_target_seller(r["seller"]) and not _is_unknown(r["seller"])
        ]
        text, kb = _paginated_list_view(
            rows=rows,
            page=page,
            header_prefix="❌ <b>My Lost Products</b>",
            empty_text="🎉 <b>No Lost Products!</b> You are winning all tracked Buy Boxes.",
            callback_prefix="menu_lost",
        )
        await query.edit_message_text(
            text,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
            reply_markup=kb,
        )
    elif data.startswith("menu_list:"):
        page = int(data.split(":", 1)[1])
        rows = get_monitors(chat_id)
        text, kb = _paginated_list_view(
            rows=rows,
            page=page,
            header_prefix="📋 <b>All Tracked Products</b>",
            empty_text="No active monitors. Use /add or /addsku to start tracking.",
            callback_prefix="menu_list",
        )
        await query.edit_message_text(
            text,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
            reply_markup=kb,
        )
    elif data == "menu_add":
        context.user_data["awaiting"] = "add_links"
        await query.edit_message_text(
            _add_instructions_text(),
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
            reply_markup=_menu_only_keyboard(),
        )
    elif data == "menu_check_menu":
        await query.edit_message_text(
            "🔄 <b>Live Check Menu</b>\nChoose which products to check right now:",
            parse_mode=ParseMode.HTML,
            reply_markup=_check_menu_keyboard(),
        )
    elif data.startswith("check_run:"):
        scope = data.split(":", 1)[1]
        await query.edit_message_text(f"🔄 Starting live check ({_esc(scope)})...", parse_mode=ParseMode.HTML)
        checked, changed, errors, stopped = await run_seller_check(
            context,
            filter_chat_id=chat_id,
            scope=scope,
            progress_msg=query.message,
        )
        hdr = "⏹ <b>Check Stopped</b>" if stopped else f"✅ <b>Check Complete ({_esc(scope)})</b>"
        await query.edit_message_text(
            f"{hdr}\nChecked: <b>{checked}</b> | Seller Changed: <b>{changed}</b> | Errors: <b>{errors}</b>",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏃 Live Progress", callback_data="menu_runs"), InlineKeyboardButton("🏠 Menu", callback_data="menu_home")]]),
        )
    elif data == "menu_excel":
        await _send_excel_csv(chat_id, context.bot)


# --- HOURLY & MANUAL CHECK ENGINE ---


async def run_seller_check(
    context: Optional[ContextTypes.DEFAULT_TYPE] = None,
    *,
    bot=None,
    filter_chat_id: Optional[int] = None,
    scope: str = "all",
    monitor_id: Optional[int] = None,
    progress_msg=None,
    source: str = "bot",
    notify_telegram: bool = True,
    precreated_run_id: int = 0,
) -> tuple[int, int, int, bool]:
    """Check tracked Snapmint URLs with live progress reporting, DB run sync, and stop support."""
    global _active_check_run_id
    tg_bot = bot or (context.bot if context is not None else None)
    async with _check_lock:
        _check_stop_event.clear()
        rows = get_monitors(filter_chat_id)
        if monitor_id is not None:
            rows = [r for r in rows if int(r["id"]) == int(monitor_id)]
        elif scope == "lost":
            rows = [r for r in rows if not is_target_seller(r["seller"])]
        elif scope == "winning":
            rows = [r for r in rows if is_target_seller(r["seller"])]
        elif scope == "ruled":
            rows = [r for r in rows if r["min_cost_price"] and float(r["min_cost_price"]) > 0]

        total = len(rows)
        owner_chat = filter_chat_id or (int(rows[0]["chat_id"]) if rows else 0)
        run_id = precreated_run_id
        if not run_id and owner_chat and total > 0:
            try:
                run_id = create_run_record(
                    source=source,
                    kind="check",
                    chat_id=owner_chat,
                    mode=scope,
                    dry_run=True,
                    monitor_id=monitor_id,
                    sku=(rows[0]["sku"] if total == 1 else ""),
                    title=(f"Check {scope} ({total} products)" if total > 1 else (rows[0]["title"] or rows[0]["sku"] or "")),
                    max_steps=total,
                    progress_total=total,
                    last_message=f"Starting check ({total} products)...",
                )
            except Exception:
                run_id = 0
        if run_id:
            _active_check_run_id = run_id
            _log_check_meta(run_id, f"Started {source.upper()} check ({scope}): {total} product(s)", checked=0, changed=0, errors=0)

        checked = 0
        changed = 0
        errors = 0
        stopped = False
        last_edit_ts = 0.0
        stop_kb = (
            InlineKeyboardMarkup([[InlineKeyboardButton("⏹ Stop Check", callback_data=f"check_stop:{run_id}")]])
            if run_id
            else None
        )

        try:
            for idx, row in enumerate(rows):
                if _check_stop_event.is_set() or (run_id and is_run_stop_requested(run_id)):
                    stopped = True
                    _log_check_meta(run_id, "Check stopped by user.")
                    break

                m_id = int(row["id"])
                chat_id = int(row["chat_id"])
                if not _is_authorized_chat(chat_id):
                    continue
                url = row["url"]
                old_seller = row["seller"]
                sku = row["sku"] or ""
                item_lbl = sku or row["title"] or f"#{m_id}"

                _log_check_meta(run_id, f"Checking {idx + 1}/{total}: {item_lbl[:60]}", current_item=item_lbl[:45])
                if run_id:
                    try:
                        update_run_record(
                            run_id,
                            progress_done=idx,
                            current_step=idx + 1,
                            last_message=f"Checking {idx + 1}/{total}: {item_lbl[:60]}",
                        )
                    except Exception:
                        pass

                now_t = _time.monotonic()
                if progress_msg and total > 1 and (idx == 0 or idx % 3 == 0 or (now_t - last_edit_ts) >= 2.5):
                    last_edit_ts = now_t
                    try:
                        await progress_msg.edit_text(
                            f"🔄 <b>Live Check ({_esc(scope)})</b> — Run #{run_id}\n"
                            f"<code>{render_progress_bar(idx, total)}</code> <b>{idx}/{total}</b>\n"
                            f"Changed: <b>{changed}</b> | Errors: <b>{errors}</b>\n"
                            f"Checking: <code>{_esc(item_lbl[:45])}</code>",
                            parse_mode=ParseMode.HTML,
                            reply_markup=stop_kb,
                        )
                    except Exception:
                        pass

                data, error = await fetch_snapmint_seller(url, fresh=True)
                if error or not data:
                    errors += 1
                    record_monitor_error(m_id, error or "Fetch error")
                    _log_check_meta(run_id, f"ERR: {item_lbl[:40]} - {error or 'Fetch error'}", errors=errors)
                    logger.warning("Monitor #%s failed: %s", m_id, error)
                    continue

                checked += 1
                new_seller = data["seller"]
                new_price = data["price"]
                new_title = data["title"]

                seller_changed = new_seller.strip().upper() != (old_seller or "").strip().upper()
                update_monitor_check(
                    monitor_id=m_id,
                    title=new_title,
                    seller=new_seller,
                    price=new_price,
                    old_seller=old_seller if seller_changed else None,
                )

                if is_target_seller(new_seller):
                    clear_monitor_prompt_state(m_id)

                if seller_changed:
                    changed += 1
                    _log_check_meta(run_id, f"CHANGED: {item_lbl[:40]} | {old_seller} -> {new_seller} ({new_price})", checked=checked, changed=changed)
                    if notify_telegram and tg_bot is not None:
                        alert_text = _format_change_alert(
                            monitor_id=m_id,
                            title=new_title,
                            sku=sku,
                            old_seller=old_seller,
                            new_seller=new_seller,
                            price=new_price,
                            url=url,
                        )
                        try:
                            await tg_bot.send_message(
                                chat_id=chat_id,
                                text=alert_text,
                                parse_mode=ParseMode.HTML,
                                disable_web_page_preview=True,
                            )
                        except Exception as exc:
                            logger.error("Failed to notify chat %s: %s", chat_id, exc)
                else:
                    tag = "WIN" if is_target_seller(new_seller) else ("UNK" if _is_unknown(new_seller) else "LOST")
                    _log_check_meta(run_id, f"[{tag}] {item_lbl[:40]} -> {new_seller} ({new_price})", checked=checked)

                # Permission-first auto prompt when Buy Box is lost and a rule is enabled.
                if (
                    notify_telegram
                    and tg_bot is not None
                    and AUTO_PROMPT_ON_CHECK
                    and not is_target_seller(new_seller)
                    and not _is_unknown(new_seller)
                    and row["min_cost_price"]
                    and row["auto_reprice"]
                    and sku
                    and emis_client.is_configured()
                ):
                    fresh_row = get_monitor_by_id(chat_id, m_id)
                    if fresh_row:
                        ok, reason = await repricer.send_permission_prompt(
                            tg_bot,
                            fresh_row,
                            new_seller,
                            force=seller_changed,
                        )
                        if not ok and seller_changed and "Out Of Stock" in reason:
                            try:
                                await tg_bot.send_message(
                                    chat_id=chat_id,
                                    text=f"⏸️ <b>Auto-reprice skipped</b> for <code>{_esc(sku)}</code>: {_esc(reason)}",
                                    parse_mode=ParseMode.HTML,
                                )
                            except Exception:
                                pass

                if idx + 1 < total:
                    await asyncio.sleep(1.5)

            summary = f"{'Stopped' if stopped else 'Done'}: {checked}/{total} checked, {changed} changed, {errors} errors"
            _log_check_meta(run_id, summary, current_item="", checked=checked, changed=changed, errors=errors)
            if run_id:
                try:
                    update_run_record(
                        run_id,
                        status="stopped" if stopped else "completed",
                        progress_done=checked + errors,
                        last_message=summary,
                    )
                except Exception:
                    pass
            if source == "web" and notify_telegram and tg_bot is not None and owner_chat:
                try:
                    await tg_bot.send_message(
                        chat_id=owner_chat,
                        text=f"✅ <b>Web Check {'Stopped' if stopped else 'Complete'}</b>\n{_esc(summary)}",
                        parse_mode=ParseMode.HTML,
                    )
                except Exception:
                    pass
        finally:
            if _active_check_run_id == run_id:
                _active_check_run_id = 0

        return checked, changed, errors, stopped


async def _start_web_check(
    bot,
    *,
    scope: str = "all",
    filter_chat_id: Optional[int] = None,
    monitor_id: Optional[int] = None,
    source: str = "web",
    notify_telegram: bool = True,
) -> tuple[bool, int, str]:
    if _check_lock.locked():
        return False, 0, "A Buy Box check is already running."
    rows = get_monitors(filter_chat_id)
    if monitor_id is not None:
        rows = [r for r in rows if int(r["id"]) == int(monitor_id)]
    elif scope == "lost":
        rows = [r for r in rows if not is_target_seller(r["seller"])]
    elif scope == "winning":
        rows = [r for r in rows if is_target_seller(r["seller"])]
    elif scope == "ruled":
        rows = [r for r in rows if r["min_cost_price"] and float(r["min_cost_price"]) > 0]
    if not rows:
        return False, 0, f"No tracked products match scope '{scope}'."
    owner_chat = filter_chat_id or int(rows[0]["chat_id"])
    total = len(rows)
    run_id = create_run_record(
        source=source,
        kind="check",
        chat_id=owner_chat,
        mode=scope,
        dry_run=True,
        monitor_id=monitor_id,
        sku=(rows[0]["sku"] if total == 1 else ""),
        title=(f"Check {scope} ({total} products)" if total > 1 else (rows[0]["title"] or rows[0]["sku"] or "")),
        max_steps=total,
        progress_total=total,
        last_message=f"Starting check ({total} products)...",
    )
    asyncio.create_task(
        run_seller_check(
            bot=bot,
            filter_chat_id=filter_chat_id,
            scope=scope,
            monitor_id=monitor_id,
            source=source,
            notify_telegram=notify_telegram,
            precreated_run_id=run_id,
        )
    )
    return True, run_id, f"Started Buy Box check (#{run_id}) for {total} product(s)."


async def hourly_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.info("Running scheduled %s-second Snapmint Sold-By check...", CHECK_INTERVAL_SECONDS)
    checked, changed, errors, stopped = await run_seller_check(context)
    logger.info("Scheduled check finished: checked=%s changed=%s errors=%s stopped=%s", checked, changed, errors, stopped)


async def post_init(application: Application) -> None:
    global _web_server
    commands = [
        BotCommand("menu", "Main Control Panel"),
        BotCommand("web", "Open Web Dashboard (Mini App)"),
        BotCommand("check", "Live Check Menu (All / Lost / Winning)"),
        BotCommand("addsku", "Add by EMIS SKU (/addsku SKU | MIN | STEP)"),
        BotCommand("emis", "Live Read-Only EMIS Check (/emis SKU)"),
        BotCommand("setrule", "Set Min Price & Step (/setrule SKU | MIN | STEP)"),
        BotCommand("rules", "View Price Rules"),
        BotCommand("ruleoff", "Pause Auto-Reprice Rule (/ruleoff SKU)"),
        BotCommand("reprice", "Manual Run Hub (/reprice [SKU | STEPS])"),
        BotCommand("dryrun", "Safe Read-Only Preview (/dryrun [SKU|all])"),
        BotCommand("runs", "Live Progress (Bot + Website Runs)"),
        BotCommand("stop", "Stop Active Repricing (/stop [SKU|all])"),
        BotCommand("logs", "Recent Reprice Audit Logs"),
        BotCommand("lost", "View Lost Products List"),
        BotCommand("excel", "Download Excel CSV Report"),
        BotCommand("find", "Search Product by SKU or Name"),
        BotCommand("add", "Add Product(s) (/add Link)"),
        BotCommand("bulkadd", "Bulk Add Snapmint Links"),
        BotCommand("list", "View All Tracked Products"),
        BotCommand("setsku", "Update SKU (/setsku ID | SKU)"),
        BotCommand("remove", "Remove Product (/remove ID)"),
        BotCommand("importlinks", "[Admin] Import links_catalog.csv"),
        BotCommand("allowuser", "[Admin] Allow User (/allowuser CHAT_ID | NAME)"),
        BotCommand("revokeuser", "[Admin] Revoke User (/revokeuser CHAT_ID)"),
        BotCommand("users", "[Admin] List Authorized Users"),
        BotCommand("cancel", "Cancel Current Action"),
    ]
    await application.bot.set_my_commands(commands)

    if WEB_ENABLED:
        _web_server = DashboardWebServer(
            bot=application.bot,
            emis_client=emis_client,
            repricer=repricer,
            is_authorized_fn=_is_authorized_chat,
            is_admin_fn=_is_admin_chat,
            start_check_fn=lambda **kw: _start_web_check(application.bot, **kw),
            stop_check_fn=_stop_active_check,
            get_check_live_meta_fn=_get_check_live_meta,
            is_check_running_fn=_is_check_running,
        )
        try:
            await _web_server.start()
        except Exception as exc:
            logger.error("Failed to start built-in web dashboard: %s", exc)
            _web_server = None

    if WEB_PUBLIC_URL.startswith("https://"):
        try:
            await application.bot.set_chat_menu_button(
                menu_button=MenuButtonWebApp(
                    text="Dashboard",
                    web_app=WebAppInfo(url=WEB_PUBLIC_URL),
                )
            )
            logger.info("Registered Telegram Mini App menu button -> %s", WEB_PUBLIC_URL)
        except Exception as exc:
            logger.warning("Could not set chat menu button: %s", exc)


async def post_shutdown(application: Application) -> None:
    global _web_server
    if _web_server is not None:
        await _web_server.stop()
        _web_server = None
    await repricer.shutdown()
    await emis_client.close()


def main() -> None:
    if not BOT_TOKEN or BOT_TOKEN == "YOUR_TELEGRAM_BOT_TOKEN":
        raise RuntimeError("Set BOT_TOKEN in .env or environment before running bot.py")

    if not ADMIN_CHAT_IDS and not ALLOWED_CHAT_IDS:
        raise RuntimeError(
            "Set ADMIN_CHAT_IDS (e.g. 842060047) in .env before running bot.py — "
            "bot refuses to start open to unauthenticated users."
        )

    logger.info(
        "Auth active: admins=%s, static_allowed=%s (all other chat IDs silently ignored)",
        sorted(ADMIN_CHAT_IDS),
        sorted(ALLOWED_CHAT_IDS),
    )

    init_db()
    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )

    app.add_handler(CommandHandler(["start", "menu"], start_or_menu))
    app.add_handler(CommandHandler(["web", "dashboard"], web_command))
    app.add_handler(CommandHandler(["add", "bulkadd"], add_command))
    app.add_handler(CommandHandler("addsku", addsku_command))
    app.add_handler(CommandHandler("emis", emis_command))
    app.add_handler(CommandHandler("setrule", setrule_command))
    app.add_handler(CommandHandler("ruleoff", ruleoff_command))
    app.add_handler(CommandHandler("rules", rules_command))
    app.add_handler(CommandHandler("reprice", reprice_command))
    app.add_handler(CommandHandler("dryrun", dryrun_command))
    app.add_handler(CommandHandler("runs", runs_command))
    app.add_handler(CommandHandler("stop", stop_command))
    app.add_handler(CommandHandler("logs", logs_command))
    app.add_handler(CommandHandler("lost", lost_command))
    app.add_handler(CommandHandler("list", list_command))
    app.add_handler(CommandHandler("find", find_command))
    app.add_handler(CommandHandler("setsku", setsku_command))
    app.add_handler(CommandHandler("remove", remove_command))
    app.add_handler(CommandHandler("excel", excel_command))
    app.add_handler(CommandHandler("check", check_command))
    app.add_handler(CommandHandler("importlinks", importlinks_command))
    app.add_handler(CommandHandler("allowuser", allowuser_command))
    app.add_handler(CommandHandler("revokeuser", revokeuser_command))
    app.add_handler(CommandHandler("users", users_command))
    app.add_handler(CommandHandler("cancel", cancel_command))
    app.add_handler(CallbackQueryHandler(callback_handler))
    app.add_handler(MessageHandler(filters.Document.ALL, document_import_handler))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_input_handler))

    app.job_queue.run_repeating(
        hourly_job,
        interval=CHECK_INTERVAL_SECONDS,
        first=60,
    )

    logger.info(
        "Bot running (mode=%s, check_interval=%ss, reprice_wait=%ss, default_step=₹%s)...",
        "DRY_RUN" if AUTO_REPRICE_DRY_RUN else "LIVE",
        CHECK_INTERVAL_SECONDS,
        REPRICE_WAIT_SECONDS,
        format_price_value(DEFAULT_PRICE_STEP),
    )
    app.run_polling()


if __name__ == "__main__":
    main()
