import asyncio
import csv
import html
import io
import logging
import math
import re
from datetime import datetime
from typing import Optional

from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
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

from config import BOT_TOKEN, CHECK_INTERVAL_SECONDS, PAGE_SIZE, TARGET_SELLER
from db import (
    IST,
    delete_monitor,
    get_monitors,
    init_db,
    now_ist_str,
    record_monitor_error,
    search_monitors,
    update_monitor_check,
    update_monitor_sku,
    upsert_monitor,
)
from scraper import clean_url, fetch_snapmint_seller, is_target_seller

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

_check_lock = asyncio.Lock()


def _esc(val: object) -> str:
    return html.escape(str(val or ""))


def _is_unknown(seller: str) -> bool:
    return not seller or seller.startswith("UNKNOWN")


def _status_counts(rows) -> tuple[int, int, int, int]:
    total = len(rows)
    winning = sum(1 for r in rows if is_target_seller(r["seller"]))
    unknown = sum(1 for r in rows if _is_unknown(r["seller"]))
    lost = total - winning - unknown
    return total, winning, lost, unknown


def _main_panel_text() -> str:
    return (
        "🤖 <b>Wexpo Buy Box Panel</b>\n"
        f"Target Seller: <b>{_esc(TARGET_SELLER)}</b> | Auto-Check: <b>Every {CHECK_INTERVAL_SECONDS // 60} min</b>\n"
        "Search karne ke liye bhejo: <code>/find SKU_or_Name</code>"
    )


def _main_panel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("📊 My Summary", callback_data="menu_summary"),
                InlineKeyboardButton("❌ My Lost List", callback_data="menu_lost:1"),
            ],
            [
                InlineKeyboardButton("➕ Add / Bulk Add", callback_data="menu_add"),
                InlineKeyboardButton("🔄 Check Now", callback_data="menu_check_menu"),
            ],
            [
                InlineKeyboardButton("📋 All Products", callback_data="menu_list:1"),
                InlineKeyboardButton("📥 Download My Excel (CSV)", callback_data="menu_excel"),
            ],
        ]
    )


def _menu_only_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Menu", callback_data="menu_home")]])


def _summary_text_and_kb(chat_id: int) -> tuple[str, InlineKeyboardMarkup]:
    rows = get_monitors(chat_id)
    total, winning, lost, unknown = _status_counts(rows)

    lines = [
        "📊 <b>My Buy Box Summary</b>\n",
        f"📦 <b>Total Tracked:</b> {total}",
        f"🟢 <b>Winning:</b> {winning}",
        f"🔴 <b>Lost (Active):</b> {lost}",
    ]
    if unknown:
        lines.append(f"⚠️ <b>Unknown / Error:</b> {unknown}")

    buttons = []
    if lost > 0:
        buttons.append(
            [
                InlineKeyboardButton(f"❌ View Lost ({lost})", callback_data="menu_lost:1"),
                InlineKeyboardButton("🔄 Check Now", callback_data="check_run:all"),
            ]
        )
    else:
        buttons.append([InlineKeyboardButton("🔄 Check Now", callback_data="check_run:all")])
    buttons.append([InlineKeyboardButton("🏠 Menu", callback_data="menu_home")])

    return "\n".join(lines), InlineKeyboardMarkup(buttons)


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

        lines.append(
            f"{idx}. {icon} <b>{_esc(r['title'])}</b>  [ID: <code>#{r['id']}</code>]\n"
            f"🏷️ SKU: <code>{_esc(sku_display)}</code>\n"
            f"🏪 Buy Box: <b>{_esc(r['seller'])}</b> ({_esc(r['price'])})\n"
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
    Supports:
      https://snapmint.com/p/...
      https://snapmint.com/p/... | MY-SKU-123
    """
    items: list[tuple[str, str]] = []
    seen: set[str] = set()
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or "snapmint.com" not in line.lower():
            continue

        sku = ""
        if "|" in line:
            url_part, sku_part = line.split("|", 1)
            sku = sku_part.strip()
        else:
            url_part = line

        match = re.search(r"https?://[^\s|]+", url_part)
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
        "Send <b>1 link</b> or paste <b>multiple links (one per line)</b> right now:\n\n"
        "<b>Single example:</b>\n"
        "<code>https://snapmint.com/p/realme-16-5g-air-white-256-gb-8-gb-ram-smart-phones-on-emi</code>\n\n"
        "<b>With optional SKU:</b>\n"
        "<code>https://snapmint.com/p/item-1 | REALME-16-5G</code>\n"
        "<code>https://snapmint.com/p/item-2 | VIVO-V40</code>\n\n"
        "Send /cancel to exit."
    )


# --- COMMAND HANDLERS ---


async def start_or_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data.pop("awaiting", None)
    await update.message.reply_text(
        _main_panel_text(),
        parse_mode=ParseMode.HTML,
        reply_markup=_main_panel_keyboard(),
    )


async def add_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = update.message.text or ""
    # Strip leading /add or /bulkadd command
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


async def lost_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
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
    chat_id = update.effective_chat.id
    rows = get_monitors(chat_id)
    text, kb = _paginated_list_view(
        rows=rows,
        page=1,
        header_prefix="📋 <b>All Tracked Products</b>",
        empty_text="No active monitors. Use /add to start tracking Snapmint links.",
        callback_prefix="menu_list",
    )
    await update.message.reply_text(
        text,
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
        reply_markup=kb,
    )


async def find_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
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
    raw = re.sub(r"^/setsku(?:@\w+)?\s*", "", update.message.text or "", flags=re.IGNORECASE).strip()
    if "|" not in raw:
        await update.message.reply_text(
            "Usage: <code>/setsku &lt;ID&gt; | &lt;SKU&gt;</code>\nExample: <code>/setsku 1 | REALME-16-5G</code>",
            parse_mode=ParseMode.HTML,
        )
        return
    id_part, sku_part = raw.split("|", 1)
    if not id_part.strip().isdigit() or not sku_part.strip():
        await update.message.reply_text("Invalid ID or SKU. Example: <code>/setsku 1 | REALME-16-5G</code>", parse_mode=ParseMode.HTML)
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
    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text("Usage: <code>/remove &lt;id&gt;</code>", parse_mode=ParseMode.HTML)
        return

    m_id = int(context.args[0])
    if delete_monitor(update.effective_chat.id, m_id):
        await update.message.reply_text(f"🗑️ Removed monitor <b>#{m_id}</b>.", parse_mode=ParseMode.HTML)
    else:
        await update.message.reply_text("Monitor ID not found.")


async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data.pop("awaiting", None)
    await update.message.reply_text(
        "Cancelled.",
        reply_markup=_main_panel_keyboard(),
    )


def _build_csv_bytes(rows) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["ID", "Title", "SKU", "Status", "Sold By", "Price", "URL", "Last Checked", "Last Error"])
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
                r["url"],
                r["last_checked"],
                r["last_error"],
            ]
        )
    return ("\ufeff" + buf.getvalue()).encode("utf-8")


async def _send_excel_csv(chat_id: int, bot, reply_to_message=None) -> None:
    rows = get_monitors(chat_id)
    if not rows:
        text = "No tracked products to export. Use /add first."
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
        caption=f"📥 <b>{ _esc(filename) }</b> ({len(rows)} products)",
        parse_mode=ParseMode.HTML,
    )


async def excel_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _send_excel_csv(update.effective_chat.id, context.bot, reply_to_message=update.message)


def _check_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🔄 Check All", callback_data="check_run:all"),
                InlineKeyboardButton("❌ Check Lost Only", callback_data="check_run:lost"),
            ],
            [
                InlineKeyboardButton("🟢 Check Winning Only", callback_data="check_run:winning"),
                InlineKeyboardButton("🏠 Menu", callback_data="menu_home"),
            ],
        ]
    )


async def check_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if context.args and context.args[0].lower() in ("all", "lost", "winning"):
        scope = context.args[0].lower()
        msg = await update.message.reply_text(f"🔄 Checking ({scope}) tracked Snapmint URLs...")
        checked, changed, errors = await run_seller_check(
            context,
            filter_chat_id=update.effective_chat.id,
            scope=scope,
        )
        await msg.edit_text(
            f"✅ <b>Check Complete</b>\nChecked: <b>{checked}</b> | Seller Changed: <b>{changed}</b> | Errors: <b>{errors}</b>",
            parse_mode=ParseMode.HTML,
            reply_markup=_menu_only_keyboard(),
        )
        return

    await update.message.reply_text(
        "🔄 <b>Live Check Menu</b>\nChoose which products to check right now:",
        parse_mode=ParseMode.HTML,
        reply_markup=_check_menu_keyboard(),
    )


# --- TEXT MESSAGE HANDLER (INTERACTIVE ADD / BULK ADD / FIND) ---


async def text_input_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    awaiting = context.user_data.get("awaiting")
    if not awaiting:
        return

    text = (update.message.text or "").strip()
    if awaiting == "add_links":
        items = _parse_url_lines(text)
        if not items:
            await update.message.reply_text(
                "No valid <code>snapmint.com</code> URLs found. Paste one or more Snapmint URLs, or send /cancel.",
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
            empty_text="No active monitors. Use /add to start tracking Snapmint links.",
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
        await query.edit_message_text(f"🔄 Checking ({scope}) tracked Snapmint URLs...")
        checked, changed, errors = await run_seller_check(
            context,
            filter_chat_id=chat_id,
            scope=scope,
        )
        await query.edit_message_text(
            f"✅ <b>Check Complete ({_esc(scope)})</b>\n"
            f"Checked: <b>{checked}</b> | Seller Changed: <b>{changed}</b> | Errors: <b>{errors}</b>",
            parse_mode=ParseMode.HTML,
            reply_markup=_menu_only_keyboard(),
        )
    elif data == "menu_excel":
        await _send_excel_csv(chat_id, context.bot)


# --- HOURLY & MANUAL CHECK ENGINE ---


async def run_seller_check(
    context: ContextTypes.DEFAULT_TYPE,
    filter_chat_id: Optional[int] = None,
    scope: str = "all",
) -> tuple[int, int, int]:
    """Check tracked Snapmint URLs and send Telegram alerts only when Sold By seller changes."""
    async with _check_lock:
        rows = get_monitors(filter_chat_id)
        if scope == "lost":
            rows = [r for r in rows if not is_target_seller(r["seller"])]
        elif scope == "winning":
            rows = [r for r in rows if is_target_seller(r["seller"])]

        checked = 0
        changed = 0
        errors = 0

        for idx, row in enumerate(rows):
            m_id = row["id"]
            chat_id = row["chat_id"]
            url = row["url"]
            old_seller = row["seller"]
            sku = row["sku"] or ""

            data, error = await fetch_snapmint_seller(url)
            if error or not data:
                errors += 1
                record_monitor_error(m_id, error or "Fetch error")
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

            if seller_changed:
                changed += 1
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
                    await context.bot.send_message(
                        chat_id=chat_id,
                        text=alert_text,
                        parse_mode=ParseMode.HTML,
                        disable_web_page_preview=True,
                    )
                except Exception as exc:
                    logger.error("Failed to notify chat %s: %s", chat_id, exc)

            if idx + 1 < len(rows):
                await asyncio.sleep(1.5)

        return checked, changed, errors


async def hourly_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.info("Running scheduled %s-second Snapmint Sold-By check...", CHECK_INTERVAL_SECONDS)
    checked, changed, errors = await run_seller_check(context)
    logger.info("Scheduled check finished: checked=%s changed=%s errors=%s", checked, changed, errors)


async def post_init(application: Application) -> None:
    commands = [
        BotCommand("menu", "Main Control Panel"),
        BotCommand("check", "Live Check Menu (All / Lost / Winning)"),
        BotCommand("lost", "View Lost Products List"),
        BotCommand("excel", "Download Excel CSV Report"),
        BotCommand("find", "Search Product by SKU or Name"),
        BotCommand("add", "Add Product(s) (/add Link or paste bulk)"),
        BotCommand("bulkadd", "Bulk Add Multiple Snapmint Links"),
        BotCommand("list", "View All Tracked Products"),
        BotCommand("setsku", "Update SKU (/setsku ID | SKU)"),
        BotCommand("remove", "Remove Product (/remove ID)"),
        BotCommand("cancel", "Cancel Current Action"),
    ]
    await application.bot.set_my_commands(commands)


def main() -> None:
    if not BOT_TOKEN or BOT_TOKEN == "YOUR_TELEGRAM_BOT_TOKEN":
        raise RuntimeError("Set BOT_TOKEN in .env or environment before running bot.py")

    init_db()
    app = Application.builder().token(BOT_TOKEN).post_init(post_init).build()

    app.add_handler(CommandHandler(["start", "menu"], start_or_menu))
    app.add_handler(CommandHandler(["add", "bulkadd"], add_command))
    app.add_handler(CommandHandler("lost", lost_command))
    app.add_handler(CommandHandler("list", list_command))
    app.add_handler(CommandHandler("find", find_command))
    app.add_handler(CommandHandler("setsku", setsku_command))
    app.add_handler(CommandHandler("remove", remove_command))
    app.add_handler(CommandHandler("excel", excel_command))
    app.add_handler(CommandHandler("check", check_command))
    app.add_handler(CommandHandler("cancel", cancel_command))
    app.add_handler(CallbackQueryHandler(callback_handler))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_input_handler))

    app.job_queue.run_repeating(
        hourly_job,
        interval=CHECK_INTERVAL_SECONDS,
        first=60,
    )

    logger.info("Bot running with %s-second Sold-By auto-checks...", CHECK_INTERVAL_SECONDS)
    app.run_polling()


if __name__ == "__main__":
    main()
