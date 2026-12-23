import asyncio
import html
import logging
import math
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode

from config import (
    APPROVAL_TTL_SECONDS,
    AUTO_REPRICE_DRY_RUN,
    DEFAULT_PRICE_STEP,
    MAX_REPRICE_STEPS,
    REPRICE_WAIT_SECONDS,
    TARGET_SELLER,
)
from db import (
    add_reprice_log,
    clear_monitor_prompt_state,
    create_reprice_approval,
    create_run_record,
    get_approval,
    get_monitor_by_id,
    has_fresh_pending_approval,
    is_run_stop_requested,
    mark_monitor_prompted,
    now_ist_str,
    request_stop_all_runs,
    request_stop_monitor_runs,
    set_approval_message_id,
    update_approval_status,
    update_monitor_check,
    update_monitor_emis_snapshot,
    update_run_record,
)
from emis_client import EmisClient, compute_next_cost_price, format_price_value
from scraper import fetch_snapmint_seller, is_target_seller

logger = logging.getLogger(__name__)


def render_progress_bar(done: int, total: int, width: int = 10) -> str:
    if total <= 0:
        return "░" * width
    ratio = max(0.0, min(1.0, done / total))
    filled = int(round(ratio * width))
    return ("█" * filled) + ("░" * (width - filled))


def _esc(val: object) -> str:
    return html.escape(str(val or ""))


def _is_unknown(seller: str) -> bool:
    return not seller or seller.startswith("UNKNOWN")


def _fmt_rs(val: Optional[float]) -> str:
    if val is None:
        return "N/A"
    return f"₹{format_price_value(val)}"


@dataclass
class ActiveRun:
    monitor_id: int
    chat_id: int
    sku: str
    approval_id: Optional[int]
    mode: str
    max_steps: int
    run_id: int = 0
    dry_run: bool = True
    source: str = "bot"
    wait_seconds: int = REPRICE_WAIT_SECONDS
    notify_telegram: bool = True
    start_cost: Optional[float] = None
    current_cost: Optional[float] = None
    min_cost: Optional[float] = None
    step_amount: Optional[float] = None
    seller: str = ""
    stop_event: asyncio.Event = field(default_factory=asyncio.Event)
    task: Optional[asyncio.Task] = None
    current_step: int = 0
    started_at: str = field(default_factory=now_ist_str)
    last_status: str = "Starting..."


class RepriceManager:
    """Permission-first Buy Box repricer orchestrating Snapmint checks and EMIS updates."""

    def __init__(self, emis_client: EmisClient) -> None:
        self.emis = emis_client
        self.active_runs: dict[int, ActiveRun] = {}
        self.run_logs: dict[int, deque[str]] = {}
        self.wait_remaining: dict[int, int] = {}

    def _log_run(self, run_id: int, message: str) -> None:
        if not run_id:
            return
        buf = self.run_logs.get(run_id)
        if buf is None:
            buf = deque(maxlen=80)
            self.run_logs[run_id] = buf
            while len(self.run_logs) > 30:
                oldest = next(iter(self.run_logs))
                self.run_logs.pop(oldest, None)
        ts = datetime.now().strftime("%H:%M:%S")
        buf.append(f"[{ts}] {message}")

    def get_run_live_meta(self, run_id: int) -> dict:
        return {
            "logs": list(self.run_logs.get(run_id, ())),
            "wait_remaining_s": int(self.wait_remaining.get(run_id, 0)),
        }

    def is_running(self, monitor_id: int) -> bool:
        return monitor_id in self.active_runs

    def get_active_runs(self, chat_id: Optional[int] = None) -> list[ActiveRun]:
        runs = list(self.active_runs.values())
        if chat_id is not None:
            runs = [r for r in runs if r.chat_id == chat_id]
        return runs

    def stop_run(self, monitor_id: int, chat_id: Optional[int] = None) -> bool:
        run = self.active_runs.get(monitor_id)
        db_stopped = request_stop_monitor_runs(monitor_id, chat_id=chat_id)
        if not run:
            return db_stopped > 0
        if chat_id is not None and run.chat_id != chat_id:
            return db_stopped > 0
        run.last_status = "Stopping..."
        run.stop_event.set()
        if run.run_id:
            try:
                update_run_record(run.run_id, status="stopping", stop_requested=1, last_message="Stopping...")
            except Exception:
                pass
        return True

    def stop_all(self, chat_id: Optional[int] = None) -> int:
        count = 0
        seen_run_ids: set[int] = set()
        for run in list(self.active_runs.values()):
            if chat_id is None or run.chat_id == chat_id:
                run.last_status = "Stopping..."
                run.stop_event.set()
                if run.run_id:
                    seen_run_ids.add(run.run_id)
                    try:
                        update_run_record(run.run_id, status="stopping", stop_requested=1, last_message="Stopping...")
                    except Exception:
                        pass
                count += 1
        db_count = request_stop_all_runs(chat_id=chat_id)
        return max(count, db_count)

    async def shutdown(self) -> None:
        tasks = []
        for run in list(self.active_runs.values()):
            run.stop_event.set()
            if run.task and not run.task.done():
                tasks.append(run.task)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def prepare_permission_prompt(
        self,
        monitor_row,
        seller: str,
        *,
        force: bool = False,
        max_steps_override: Optional[int] = None,
    ) -> tuple[Optional[str], Optional[InlineKeyboardMarkup], Optional[int], str]:
        """
        Inspect EMIS (strictly read-only) and prepare a Telegram permission card.
        Returns (text, keyboard, approval_id, skip_reason).
        """
        monitor_id = int(monitor_row["id"])
        chat_id = int(monitor_row["chat_id"])
        sku = (monitor_row["sku"] or "").strip()
        min_cost = monitor_row["min_cost_price"]
        step = float(monitor_row["price_step"] or DEFAULT_PRICE_STEP)
        auto_enabled = bool(monitor_row["auto_reprice"])

        if not self.emis.is_configured():
            return None, None, None, "EMIS credentials not configured in .env"
        if not sku:
            return None, None, None, "No SKU linked (use /setsku or /addsku)"
        if min_cost is None or float(min_cost) <= 0:
            return None, None, None, "No Minimum Cost Price set (use /setrule)"
        if not force and not auto_enabled:
            return None, None, None, "Auto-reprice rule is paused for this product"
        if is_target_seller(seller):
            clear_monitor_prompt_state(monitor_id)
            return None, None, None, f"Already winning Buy Box ({seller})"
        if _is_unknown(seller):
            return None, None, None, f"Current seller is UNKNOWN ({seller}) — refusing to reprice"
        if self.is_running(monitor_id):
            return None, None, None, "A repricing run is already active for this product"

        if not force:
            if has_fresh_pending_approval(monitor_id, APPROVAL_TTL_SECONDS):
                return None, None, None, "Pending approval already sent"
            last_prompted = (monitor_row["last_prompt_seller"] or "").strip().upper()
            if last_prompted and last_prompted == seller.strip().upper():
                return None, None, None, "Already prompted for this seller loss"

        product, err = await self.emis.get_product_by_sku(sku)
        if err or not product:
            return None, None, None, f"EMIS lookup failed: {err or 'Not found'}"

        update_monitor_emis_snapshot(
            monitor_id=monitor_id,
            cost_price=product.cost_price,
            quantity=product.quantity,
            stock_status=product.stock_status,
            buybox_cost_raw=product.buybox_cost_raw,
        )

        if not product.is_in_stock:
            add_reprice_log(
                monitor_id=monitor_id,
                chat_id=chat_id,
                sku=product.sku,
                status="SKIPPED_OOS",
                old_cost_price=product.cost_price,
                seller_before=seller,
                dry_run=AUTO_REPRICE_DRY_RUN,
                note=f"Out of stock ({product.stock_status}, qty={product.quantity})",
            )
            return (
                None,
                None,
                None,
                f"Out Of Stock (Status: {product.stock_status or 'N/A'}, Qty: {product.quantity}) — no price changes allowed",
            )

        if product.cost_price is None or product.cost_price <= 0:
            return None, None, None, f"Invalid Cost Price in EMIS ('{product.cost_price_raw}')"

        min_cost_f = float(min_cost)
        first_target = compute_next_cost_price(product.cost_price, min_cost_f, step)
        if first_target is None:
            return (
                None,
                None,
                None,
                f"Already at/below Minimum Cost Price (EMIS: {_fmt_rs(product.cost_price)}, Min: {_fmt_rs(min_cost_f)})",
            )

        approval_id = create_reprice_approval(
            monitor_id=monitor_id,
            chat_id=chat_id,
            sku=product.sku,
            seller_at_prompt=seller,
            start_cost_price=product.cost_price,
            min_cost_price=min_cost_f,
            step_amount=step,
        )
        mark_monitor_prompted(monitor_id, seller)

        mode_badge = (
            "🧪 <b>DRY RUN MODE</b> (no real EMIS change will be sent)"
            if AUTO_REPRICE_DRY_RUN
            else "⚠️ <b>LIVE MODE</b> (will update EMIS Cost Price!)"
        )
        buybox_line = (
            f"📊 EMIS Buybox Cost/Transfer: <code>{_esc(product.buybox_cost_raw)}</code>\n"
            if product.buybox_cost_raw and product.buybox_cost_raw.upper() != "NA"
            else "📊 EMIS Buybox Cost/Transfer: <code>NA</code>\n"
        )
        step_str = format_price_value(step)
        ttl_min = max(1, APPROVAL_TTL_SECONDS // 60)
        eff_max_steps = max(1, min(MAX_REPRICE_STEPS, int(max_steps_override))) if max_steps_override else MAX_REPRICE_STEPS
        steps_to_floor = max(1, int(math.ceil((product.cost_price - min_cost_f) / step)))
        loop_cb = f"reprice_go:{approval_id}:loop:{eff_max_steps}" if max_steps_override else f"reprice_go:{approval_id}:loop"
        loop_label = (
            f"🧪 Test Loop ({eff_max_steps} max, Dry-Run)"
            if AUTO_REPRICE_DRY_RUN
            else f"✅ Start Lowering (-₹{step_str}/step, max {eff_max_steps})"
        )
        once_label = f"🧪 Dry-Run 1 Step (-₹{step_str})" if AUTO_REPRICE_DRY_RUN else f"📉 Lower Once (-₹{step_str})"

        text = (
            f"🕒 {_esc(now_ist_str())}\n\n"
            f"🔐 <b>PRICE LOWERING PERMISSION NEEDED</b>\n"
            f"{mode_badge}\n\n"
            f"📦 <b>{_esc(product.title or monitor_row['title'])}</b>\n"
            f"🏷️ SKU: <code>{_esc(product.sku)}</code> [Monitor <code>#{monitor_id}</code>]\n"
            f"🏪 Current Buy Box: <b>{_esc(seller)}</b>\n"
            f"📦 Stock: <b>{_esc(product.stock_status)}</b> (Qty: <b>{product.quantity}</b>)\n"
            f"💵 Selling Price: <code>{_esc(_fmt_rs(product.selling_price))}</code> | MRP: <code>{_esc(_fmt_rs(product.mrp))}</code>\n"
            f"💰 <b>Current Cost Price:</b> <code>{_esc(_fmt_rs(product.cost_price))}</code>\n"
            f"{buybox_line}"
            f"🛡️ <b>Minimum Cost Price:</b> <code>{_esc(_fmt_rs(min_cost_f))}</code>\n"
            f"📉 <b>Step:</b> <code>-₹{_esc(step_str)}</code> → Next: <code>{_esc(_fmt_rs(first_target))}</code> ({steps_to_floor} steps to floor)\n"
            f"⏱️ Wait & refresh every: <b>{REPRICE_WAIT_SECONDS}s</b> (max {eff_max_steps} steps)\n\n"
            f"Approve to start lowering Cost Price? (Expires in {ttl_min} min)\n"
            f"🔗 <a href=\"{_esc(monitor_row['url'])}\">Open Snapmint</a>"
        )

        kb_rows = [
            [InlineKeyboardButton(loop_label, callback_data=loop_cb)],
            [
                InlineKeyboardButton(once_label, callback_data=f"reprice_go:{approval_id}:once"),
                InlineKeyboardButton("❌ Skip", callback_data=f"reprice_no:{approval_id}"),
            ],
        ]
        if not AUTO_REPRICE_DRY_RUN:
            kb_rows.append(
                [InlineKeyboardButton("🧪 Dry-Run Preview Only (Safe)", callback_data=f"reprice_go:{approval_id}:dry")]
            )
        kb = InlineKeyboardMarkup(kb_rows)
        return text, kb, approval_id, ""

    async def send_permission_prompt(
        self,
        bot,
        monitor_row,
        seller: str,
        *,
        force: bool = False,
        max_steps_override: Optional[int] = None,
    ) -> tuple[bool, str]:
        text, kb, approval_id, reason = await self.prepare_permission_prompt(
            monitor_row,
            seller,
            force=force,
            max_steps_override=max_steps_override,
        )
        if not text or not kb or approval_id is None:
            return False, reason

        sent = await bot.send_message(
            chat_id=int(monitor_row["chat_id"]),
            text=text,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
            reply_markup=kb,
        )
        set_approval_message_id(approval_id, sent.message_id)
        return True, f"Sent approval #{approval_id}"

    async def decline_approval(self, approval_id: int, chat_id: int) -> tuple[bool, str]:
        row = get_approval(approval_id)
        if not row or int(row["chat_id"]) != chat_id:
            return False, "Approval request not found."
        if row["status"] != "pending":
            return False, f"Approval already {row['status']}."
        update_approval_status(approval_id, "declined")
        add_reprice_log(
            monitor_id=int(row["monitor_id"]),
            chat_id=chat_id,
            approval_id=approval_id,
            sku=row["sku"],
            old_cost_price=row["start_cost_price"],
            seller_before=row["seller_at_prompt"],
            dry_run=AUTO_REPRICE_DRY_RUN,
            status="DECLINED",
            note="User declined permission request",
        )
        return True, "Skipped — no price changes were made."

    async def run_dry_preview(self, monitor_row) -> tuple[bool, str]:
        """Strictly read-only live check & dry-run preview (works even if Winning or in LIVE mode)."""
        monitor_id = int(monitor_row["id"])
        chat_id = int(monitor_row["chat_id"])
        sku = (monitor_row["sku"] or "").strip()
        min_cost = monitor_row["min_cost_price"]
        step = float(monitor_row["price_step"] or DEFAULT_PRICE_STEP)

        if not self.emis.is_configured():
            return False, "EMIS credentials not configured in .env."
        if not sku:
            return False, f"Monitor #{monitor_id} has no SKU linked."
        if not min_cost or float(min_cost) <= 0:
            return False, f"Monitor #{monitor_id} ({sku}) has no Minimum Cost Price set."

        min_cost_f = float(min_cost)
        run_id = create_run_record(
            source="bot",
            kind="reprice",
            monitor_id=monitor_id,
            chat_id=chat_id,
            sku=sku,
            title=monitor_row["title"] or sku,
            mode="dry",
            dry_run=True,
            max_steps=1,
            progress_total=1,
            min_cost=min_cost_f,
            step_amount=step,
            last_message="Dry-run preview: checking live Snapmint & EMIS...",
        )
        self._log_run(run_id, f"Started dry-run preview for {sku} (Min {_fmt_rs(min_cost_f)}, Step -₹{format_price_value(step)})")
        try:
            pdp, pdp_err = await fetch_snapmint_seller(monitor_row["url"], fresh=True)
            seller = pdp["seller"] if pdp and not pdp_err else (monitor_row["seller"] or "UNKNOWN")
            title = (pdp["title"] if pdp else "") or monitor_row["title"] or sku
            if pdp and not pdp_err:
                update_monitor_check(monitor_id, title, seller, pdp["price"])
            self._log_run(run_id, f"Buy Box: {seller}")

            product, emis_err = await self.emis.get_product_by_sku(sku)
            if emis_err or not product:
                msg = emis_err or "EMIS SKU not found"
                self._log_run(run_id, f"EMIS error: {msg}")
                update_run_record(run_id, status="failed", seller=seller, last_message=msg)
                return False, f"EMIS check failed for <code>{_esc(sku)}</code>: {_esc(msg)}"
            self._log_run(run_id, f"EMIS: {product.stock_status} (Qty {product.quantity}) | Cost {_fmt_rs(product.cost_price)}")

            update_monitor_emis_snapshot(
                monitor_id,
                product.cost_price,
                product.quantity,
                product.stock_status,
                product.buybox_cost_raw,
            )

            next_cost = (
                compute_next_cost_price(product.cost_price, min_cost_f, step)
                if product.cost_price
                else None
            )
            steps_left = (
                max(0, int(math.ceil((product.cost_price - min_cost_f) / step)))
                if product.cost_price and product.cost_price > min_cost_f
                else 0
            )
            bb_state = (
                "🟢 WINNING"
                if is_target_seller(seller)
                else ("⚠️ UNKNOWN" if _is_unknown(seller) else "🔴 LOST")
            )
            stock_ok = product.is_in_stock
            can_step = stock_ok and next_cost is not None
            note = (
                f"Dry-run preview: {_fmt_rs(product.cost_price)} → {_fmt_rs(next_cost)} ({steps_left} steps to floor)"
                if can_step
                else (
                    f"Blocked (Out Of Stock: {product.stock_status}, qty={product.quantity})"
                    if not stock_ok
                    else f"At/below minimum floor ({_fmt_rs(min_cost_f)})"
                )
            )
            add_reprice_log(
                monitor_id=monitor_id,
                chat_id=chat_id,
                sku=product.sku,
                old_cost_price=product.cost_price,
                new_cost_price=next_cost,
                verified_cost_price=product.cost_price,
                seller_before=seller,
                dry_run=True,
                status="DRY_RUN" if can_step else ("SKIPPED_OOS" if not stock_ok else "MIN_REACHED"),
                note=note,
            )
            update_run_record(
                run_id,
                status="completed" if can_step else ("skipped_oos" if not stock_ok else "min_reached"),
                current_step=1,
                progress_done=1,
                start_cost=product.cost_price,
                current_cost=product.cost_price,
                target_cost=next_cost,
                seller=seller,
                last_message=note,
            )
            self._log_run(run_id, note)

            win_note = (
                "\nℹ️ <i>You are currently WINNING Buy Box — live repricing will stay paused until lost.</i>"
                if is_target_seller(seller)
                else ""
            )
            txt = (
                f"🧪 <b>DRY-RUN PREVIEW (No Real Price Change)</b>\n"
                f"<code>{render_progress_bar(1, 1)}</code> <b>1/1 Complete</b>\n\n"
                f"📦 <b>{_esc(product.title or title)}</b>\n"
                f"🏷️ SKU: <code>{_esc(product.sku)}</code> [Monitor <code>#{monitor_id}</code>]\n"
                f"🏪 Buy Box: {bb_state} <b>{_esc(seller)}</b>\n"
                f"📦 Stock: <b>{_esc(product.stock_status)}</b> (Qty: <b>{product.quantity}</b>)\n"
                f"💰 Live Cost: <code>{_esc(_fmt_rs(product.cost_price))}</code> | Selling: <code>{_esc(_fmt_rs(product.selling_price))}</code>\n"
                f"🛡️ Min Floor: <code>{_esc(_fmt_rs(min_cost_f))}</code> | Step: <code>-₹{_esc(format_price_value(step))}</code>\n"
                + (
                    f"📉 Next Step Would Be: <b><code>{_esc(_fmt_rs(next_cost))}</code></b> ({steps_left} steps to floor)"
                    if can_step
                    else f"⏸️ <b>{_esc(note)}</b>"
                )
                + win_note
            )
            return True, txt
        except Exception as exc:
            update_run_record(run_id, status="failed", last_message=str(exc))
            return False, f"Dry-run failed: {_esc(exc)}"

    async def start_direct_run(
        self,
        monitor_row,
        *,
        mode: str,
        bot,
        source: str = "web",
        max_steps_override: Optional[int] = None,
        wait_seconds_override: Optional[int] = None,
        notify_telegram: bool = True,
    ) -> tuple[bool, int, str]:
        """Start a manual dry/once/loop run directly from the Telegram Mini App / Web Dashboard."""
        if mode not in ("loop", "once", "dry"):
            return False, 0, "Invalid mode (use dry, once, or loop)."
        if not self.emis.is_configured():
            return False, 0, "EMIS credentials not configured in .env."
        monitor_id = int(monitor_row["id"])
        chat_id = int(monitor_row["chat_id"])
        sku = (monitor_row["sku"] or "").strip()
        min_cost = monitor_row["min_cost_price"]
        if not sku:
            return False, 0, "Product has no EMIS SKU linked."
        if min_cost is None or float(min_cost) <= 0:
            return False, 0, "Set a Minimum Cost Price rule first."
        if monitor_id in self.active_runs:
            return False, 0, f"A repricing run is already active for {sku}."

        min_cost_f = float(min_cost)
        step_f = float(monitor_row["price_step"] or DEFAULT_PRICE_STEP)
        effective_dry_run = True if mode == "dry" else AUTO_REPRICE_DRY_RUN
        if mode in ("once", "dry"):
            max_steps = 1
        elif max_steps_override and max_steps_override > 0:
            max_steps = max(1, min(MAX_REPRICE_STEPS, int(max_steps_override)))
        else:
            max_steps = max(1, MAX_REPRICE_STEPS)
        wait_sec = (
            max(15, min(600, int(wait_seconds_override)))
            if wait_seconds_override
            else REPRICE_WAIT_SECONDS
        )
        init_cost = float(monitor_row["last_emis_cost"]) if monitor_row["last_emis_cost"] is not None else None

        run_id = create_run_record(
            source=source,
            kind="reprice",
            monitor_id=monitor_id,
            chat_id=chat_id,
            sku=sku,
            title=monitor_row["title"] or sku,
            mode=mode,
            dry_run=effective_dry_run,
            max_steps=max_steps,
            progress_total=max_steps,
            start_cost=init_cost,
            current_cost=init_cost,
            min_cost=min_cost_f,
            step_amount=step_f,
            seller=monitor_row["seller"] or "",
            last_message="Starting...",
        )
        self._log_run(
            run_id,
            f"Started {source.upper()} reprice ({mode}, dry_run={effective_dry_run}) for {sku} | Min {_fmt_rs(min_cost_f)} | Step -₹{format_price_value(step_f)} | Max {max_steps}",
        )

        run = ActiveRun(
            monitor_id=monitor_id,
            chat_id=chat_id,
            sku=sku,
            approval_id=None,
            mode=mode,
            max_steps=max_steps,
            run_id=run_id,
            dry_run=effective_dry_run,
            source=source,
            wait_seconds=wait_sec,
            notify_telegram=notify_telegram,
            start_cost=init_cost,
            current_cost=init_cost,
            min_cost=min_cost_f,
            step_amount=step_f,
            seller=monitor_row["seller"] or "",
        )
        self.active_runs[monitor_id] = run
        run.task = asyncio.create_task(
            self._run_loop(
                run=run,
                bot=bot,
                min_cost=min_cost_f,
                step=step_f,
                url=monitor_row["url"],
                title=monitor_row["title"] or sku,
            )
        )
        mode_lbl = "DRY-RUN" if effective_dry_run else "LIVE"
        return True, run_id, f"Started {mode_lbl} run #{run_id} for {sku}."

    async def approve_and_start(
        self,
        approval_id: int,
        chat_id: int,
        mode: str,
        bot,
        *,
        max_steps_override: Optional[int] = None,
    ) -> tuple[bool, str]:
        if mode not in ("loop", "once", "dry"):
            return False, "Invalid mode."

        row = get_approval(approval_id)
        if not row or int(row["chat_id"]) != chat_id:
            return False, "Approval request not found."
        if row["status"] != "pending":
            return False, f"Approval already {row['status']}."
        if (time.time() - float(row["created_at_ts"])) > APPROVAL_TTL_SECONDS:
            update_approval_status(approval_id, "expired")
            return False, "Approval expired. Run /reprice to fetch fresh prices & get a new prompt."

        monitor_id = int(row["monitor_id"])
        if monitor_id in self.active_runs:
            return False, "A repricing run is already active for this product."

        monitor = get_monitor_by_id(chat_id, monitor_id)
        if not monitor:
            update_approval_status(approval_id, "cancelled")
            return False, "Monitor was removed."

        effective_dry_run = True if mode == "dry" else AUTO_REPRICE_DRY_RUN
        if mode in ("once", "dry"):
            max_steps = 1
        elif max_steps_override and max_steps_override > 0:
            max_steps = max(1, min(MAX_REPRICE_STEPS, int(max_steps_override)))
        else:
            max_steps = max(1, MAX_REPRICE_STEPS)

        run_id = create_run_record(
            source="bot",
            kind="reprice",
            monitor_id=monitor_id,
            chat_id=chat_id,
            sku=row["sku"],
            title=monitor["title"] or row["sku"],
            mode=mode,
            dry_run=effective_dry_run,
            max_steps=max_steps,
            progress_total=max_steps,
            start_cost=float(row["start_cost_price"]),
            current_cost=float(row["start_cost_price"]),
            min_cost=float(row["min_cost_price"]),
            step_amount=float(row["step_amount"]),
            seller=row["seller_at_prompt"] or "",
            last_message="Starting...",
        )

        run = ActiveRun(
            monitor_id=monitor_id,
            chat_id=chat_id,
            sku=row["sku"],
            approval_id=approval_id,
            mode=mode,
            max_steps=max_steps,
            run_id=run_id,
            dry_run=effective_dry_run,
            start_cost=float(row["start_cost_price"]),
            current_cost=float(row["start_cost_price"]),
            min_cost=float(row["min_cost_price"]),
            step_amount=float(row["step_amount"]),
            seller=row["seller_at_prompt"] or "",
        )
        # Reserve slot synchronously before any await to prevent double-start races.
        self.active_runs[monitor_id] = run
        update_approval_status(approval_id, "approved", mode=mode)

        run.task = asyncio.create_task(
            self._run_loop(
                run=run,
                bot=bot,
                min_cost=float(row["min_cost_price"]),
                step=float(row["step_amount"]),
                url=monitor["url"],
                title=monitor["title"] or row["sku"],
            )
        )
        mode_lbl = "DRY-RUN" if effective_dry_run else "LIVE"
        kind_lbl = "dry-run preview" if mode == "dry" else ("single-step" if mode == "once" else f"auto-lowering (max {max_steps})")
        return True, f"Started {mode_lbl} {kind_lbl} run #{run_id} for {row['sku']}."

    def _stop_keyboard(self, monitor_id: int) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("⏹ Stop Repricing", callback_data=f"reprice_stop:{monitor_id}"),
                    InlineKeyboardButton("📊 Runs", callback_data="menu_runs"),
                ]
            ]
        )

    def _is_stop_requested(self, run: ActiveRun) -> bool:
        if run.stop_event.is_set():
            return True
        if run.run_id:
            try:
                if is_run_stop_requested(run.run_id):
                    run.stop_event.set()
                    return True
            except Exception:
                pass
        return False

    def _sync_run_db(self, run: ActiveRun, **fields) -> None:
        if not run.run_id:
            return
        try:
            update_run_record(run.run_id, **fields)
        except Exception as exc:
            logger.debug("Failed to update reprice_runs #%s: %s", run.run_id, exc)

    async def _send_safe(
        self,
        bot,
        chat_id: int,
        text: str,
        reply_markup: Optional[InlineKeyboardMarkup] = None,
    ):
        try:
            return await bot.send_message(
                chat_id=chat_id,
                text=text,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
                reply_markup=reply_markup,
            )
        except Exception as exc:
            logger.error("Failed to send repricer message to %s: %s", chat_id, exc)
            return None

    async def _update_progress_msg(
        self,
        bot,
        chat_id: int,
        msg_id: Optional[int],
        text: str,
        reply_markup: Optional[InlineKeyboardMarkup] = None,
    ) -> Optional[int]:
        if msg_id:
            try:
                await bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=msg_id,
                    text=text,
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                    reply_markup=reply_markup,
                )
                return msg_id
            except Exception:
                pass
        sent = await self._send_safe(bot, chat_id, text, reply_markup=reply_markup)
        return sent.message_id if sent else msg_id

    async def _run_loop(
        self,
        run: ActiveRun,
        bot,
        min_cost: float,
        step: float,
        url: str,
        title: str,
    ) -> None:
        monitor_id = run.monitor_id
        chat_id = run.chat_id
        sku = run.sku
        dry_run = run.dry_run
        last_seller = ""
        progress_msg_id: Optional[int] = None
        mode_tag = "🧪 DRY RUN" if dry_run else "⚠️ LIVE"
        tg_on = bool(run.notify_telegram and bot is not None)

        async def _notify_progress(text: str, reply_markup: Optional[InlineKeyboardMarkup] = None) -> None:
            nonlocal progress_msg_id
            if not tg_on:
                return
            progress_msg_id = await self._update_progress_msg(bot, chat_id, progress_msg_id, text, reply_markup=reply_markup)

        def _progress_text(step_idx: int, status_line: str, cur_cost: Optional[float] = None, next_c: Optional[float] = None) -> str:
            bar = render_progress_bar(step_idx, run.max_steps)
            cost_line = f"💰 Cost: <code>{_esc(_fmt_rs(cur_cost))}</code>" if cur_cost is not None else ""
            if next_c is not None:
                cost_line += f" → <code>{_esc(_fmt_rs(next_c))}</code>"
            return (
                f"🏃 <b>Repricing Progress (#{run.run_id})</b> • {mode_tag}\n"
                f"<code>{bar}</code> <b>Step {step_idx}/{run.max_steps}</b>\n\n"
                f"🏷️ SKU: <code>{_esc(sku)}</code>\n"
                f"🏪 Buy Box: <b>{_esc(last_seller or run.seller or 'Checking...')}</b>\n"
                + (f"{cost_line} (Floor: <code>{_esc(_fmt_rs(min_cost))}</code>)\n" if cost_line else f"🛡️ Floor: <code>{_esc(_fmt_rs(min_cost))}</code>\n")
                + f"📌 {_esc(status_line)}"
            )

        try:
            for step_idx in range(1, run.max_steps + 1):
                if self._is_stop_requested(run):
                    add_reprice_log(
                        monitor_id=monitor_id,
                        chat_id=chat_id,
                        approval_id=run.approval_id,
                        sku=sku,
                        seller_before=last_seller,
                        dry_run=dry_run,
                        status="STOPPED",
                        note="Stopped by user",
                    )
                    self._log_run(run.run_id, f"Stopped by user before step {step_idx}.")
                    self._sync_run_db(run, status="stopped", last_message=f"Stopped by user before step {step_idx}")
                    await _notify_progress(
                        f"⏹ <b>Repricing Stopped (#{run.run_id})</b>\n🏷️ SKU: <code>{_esc(sku)}</code>\nStopped by user before step {step_idx}.",
                    )
                    return

                run.current_step = step_idx
                run.last_status = f"Step {step_idx}/{run.max_steps}: Checking Buy Box..."
                self._log_run(run.run_id, run.last_status)
                self._sync_run_db(run, status="running", current_step=step_idx, progress_done=step_idx - 1, last_message=run.last_status)
                await _notify_progress(
                    _progress_text(step_idx, "Checking live Snapmint Buy Box...", run.current_cost),
                    reply_markup=self._stop_keyboard(monitor_id),
                )

                # 1. Refresh public Snapmint page for current Buy Box holder.
                pdp, pdp_err = await fetch_snapmint_seller(url, fresh=True)
                if pdp_err or not pdp:
                    note = f"Buy Box refresh failed: {pdp_err or 'Unknown error'}"
                    add_reprice_log(
                        monitor_id=monitor_id,
                        chat_id=chat_id,
                        approval_id=run.approval_id,
                        sku=sku,
                        dry_run=dry_run,
                        status="ERROR",
                        note=note,
                    )
                    self._log_run(run.run_id, note)
                    self._sync_run_db(run, status="error", last_message=note)
                    await _notify_progress(
                        f"⚠️ <b>Repricing Paused (Refresh Failed)</b>\n"
                        f"🏷️ SKU: <code>{_esc(sku)}</code>\n"
                        f"Reason: {_esc(note)}",
                    )
                    return

                seller = pdp["seller"]
                last_seller = seller
                run.seller = seller
                self._log_run(run.run_id, f"Buy Box: {seller} ({pdp['price']})")
                update_monitor_check(
                    monitor_id=monitor_id,
                    title=pdp["title"] or title,
                    seller=seller,
                    price=pdp["price"],
                )

                if is_target_seller(seller) and run.mode != "dry":
                    clear_monitor_prompt_state(monitor_id)
                    add_reprice_log(
                        monitor_id=monitor_id,
                        chat_id=chat_id,
                        approval_id=run.approval_id,
                        sku=sku,
                        seller_before=seller,
                        seller_after=seller,
                        dry_run=dry_run,
                        status="WON",
                        note="Buy Box won — stopped repricing",
                    )
                    self._log_run(run.run_id, f"Buy Box won ({seller}) — stopped repricing.")
                    self._sync_run_db(run, status="won", progress_done=step_idx, seller=seller, last_message="Buy Box won!")
                    await _notify_progress(
                        f"🎉 <b>BUY BOX WON! Repricing Stopped</b>\n\n"
                        f"📦 <b>{_esc(pdp['title'] or title)}</b>\n"
                        f"🏷️ SKU: <code>{_esc(sku)}</code>\n"
                        f"🏪 Sold By: <b>{_esc(seller)}</b> ({_esc(pdp['price'])})\n"
                        f"🔗 <a href=\"{_esc(url)}\">Open Snapmint</a>",
                    )
                    return

                if _is_unknown(seller) and run.mode != "dry":
                    note = "Seller returned UNKNOWN — stopped for safety"
                    add_reprice_log(
                        monitor_id=monitor_id,
                        chat_id=chat_id,
                        approval_id=run.approval_id,
                        sku=sku,
                        seller_before=seller,
                        dry_run=dry_run,
                        status="ERROR",
                        note=note,
                    )
                    self._log_run(run.run_id, note)
                    self._sync_run_db(run, status="error", seller=seller, last_message=note)
                    await _notify_progress(
                        f"⚠️ <b>Repricing Stopped (Seller Unknown)</b>\n"
                        f"🏷️ SKU: <code>{_esc(sku)}</code>\n"
                        f"Snapmint returned <code>{_esc(seller)}</code> — will not lower blindly.",
                    )
                    return

                # 2. Fetch live EMIS product (Stock + Quantity + live Cost Price).
                run.last_status = f"Step {step_idx}/{run.max_steps}: Checking EMIS stock & cost..."
                self._log_run(run.run_id, run.last_status)
                self._sync_run_db(run, seller=seller, last_message=run.last_status)
                product, emis_err = await self.emis.get_product_by_sku(sku)
                if emis_err or not product:
                    note = emis_err or "EMIS SKU not found"
                    add_reprice_log(
                        monitor_id=monitor_id,
                        chat_id=chat_id,
                        approval_id=run.approval_id,
                        sku=sku,
                        seller_before=seller,
                        dry_run=dry_run,
                        status="ERROR",
                        note=note,
                    )
                    self._log_run(run.run_id, f"EMIS error: {note}")
                    self._sync_run_db(run, status="error", seller=seller, last_message=note)
                    await _notify_progress(
                        f"⚠️ <b>Repricing Stopped (EMIS Error)</b>\n"
                        f"🏷️ SKU: <code>{_esc(sku)}</code>\n"
                        f"Reason: {_esc(note)}",
                    )
                    return

                run.current_cost = product.cost_price
                self._log_run(run.run_id, f"EMIS: {product.stock_status} (Qty {product.quantity}) | Cost {_fmt_rs(product.cost_price)} | Floor {_fmt_rs(min_cost)}")
                update_monitor_emis_snapshot(
                    monitor_id=monitor_id,
                    cost_price=product.cost_price,
                    quantity=product.quantity,
                    stock_status=product.stock_status,
                    buybox_cost_raw=product.buybox_cost_raw,
                )

                if not product.is_in_stock:
                    note = f"Stopped: {product.stock_status}, qty={product.quantity}"
                    add_reprice_log(
                        monitor_id=monitor_id,
                        chat_id=chat_id,
                        approval_id=run.approval_id,
                        sku=sku,
                        old_cost_price=product.cost_price,
                        seller_before=seller,
                        dry_run=dry_run,
                        status="SKIPPED_OOS",
                        note=note,
                    )
                    self._log_run(run.run_id, note)
                    self._sync_run_db(run, status="skipped_oos", current_cost=product.cost_price, seller=seller, last_message=note)
                    await _notify_progress(
                        f"⏸️ <b>Repricing Stopped — Out Of Stock</b>\n"
                        f"🏷️ SKU: <code>{_esc(sku)}</code>\n"
                        f"Status: <b>{_esc(product.stock_status)}</b> | Qty: <b>{product.quantity}</b>\n"
                        f"No price change made.",
                    )
                    return

                if product.cost_price is None or product.cost_price <= 0:
                    self._log_run(run.run_id, "Invalid Cost Price in EMIS")
                    self._sync_run_db(run, status="error", seller=seller, last_message="Invalid Cost Price in EMIS")
                    await _notify_progress(
                        f"⚠️ <b>Repricing Stopped</b>\n🏷️ SKU: <code>{_esc(sku)}</code>\nInvalid Cost Price in EMIS.",
                    )
                    return

                # 3. Compute next price from live EMIS cost price.
                next_cost = compute_next_cost_price(product.cost_price, min_cost, step)
                if next_cost is None:
                    note = f"Live cost {_fmt_rs(product.cost_price)} reached min {_fmt_rs(min_cost)}"
                    add_reprice_log(
                        monitor_id=monitor_id,
                        chat_id=chat_id,
                        approval_id=run.approval_id,
                        sku=sku,
                        old_cost_price=product.cost_price,
                        seller_before=seller,
                        dry_run=dry_run,
                        status="MIN_REACHED",
                        note=note,
                    )
                    self._log_run(run.run_id, note)
                    self._sync_run_db(run, status="min_reached", current_cost=product.cost_price, seller=seller, last_message=note)
                    await _notify_progress(
                        f"🛑 <b>Minimum Cost Price Reached</b>\n\n"
                        f"🏷️ SKU: <code>{_esc(sku)}</code>\n"
                        f"💰 Cost Price: <code>{_esc(_fmt_rs(product.cost_price))}</code>\n"
                        f"🛡️ Minimum Floor: <code>{_esc(_fmt_rs(min_cost))}</code>\n"
                        f"🏪 Buy Box Still: <b>{_esc(seller)}</b>\n"
                        f"Stopped — will not go below minimum.",
                    )
                    return

                # 4. Re-check Stop right before submitting price update.
                if self._is_stop_requested(run):
                    self._log_run(run.run_id, "Stopped before updating price.")
                    self._sync_run_db(run, status="stopped", current_cost=product.cost_price, last_message="Stopped before updating price")
                    await _notify_progress(
                        f"⏹ <b>Repricing Stopped</b>\n🏷️ SKU: <code>{_esc(sku)}</code>\nStopped before updating price.",
                    )
                    return

                run.last_status = (
                    f"Step {step_idx}/{run.max_steps}: "
                    f"{'[DRY RUN] ' if dry_run else ''}Updating {_fmt_rs(product.cost_price)} → {_fmt_rs(next_cost)}"
                )
                self._log_run(run.run_id, run.last_status)
                self._sync_run_db(
                    run,
                    status="running",
                    current_step=step_idx,
                    current_cost=product.cost_price,
                    target_cost=next_cost,
                    seller=seller,
                    last_message=run.last_status,
                )
                result = await self.emis.update_cost_price(
                    sku=product.sku,
                    new_cost_price=next_cost,
                    min_cost_price=min_cost,
                    expected_current_cost=product.cost_price,
                    dry_run=dry_run,
                    product_types=[product.product_type],
                )

                add_reprice_log(
                    monitor_id=monitor_id,
                    chat_id=chat_id,
                    approval_id=run.approval_id,
                    sku=product.sku,
                    old_cost_price=result.old_cost,
                    new_cost_price=result.new_cost,
                    verified_cost_price=result.verified_cost,
                    seller_before=seller,
                    dry_run=dry_run,
                    status="DRY_RUN" if (result.ok and result.dry_run) else ("UPDATED" if result.ok else "FAILED"),
                    note=result.message,
                )

                if not result.ok:
                    self._log_run(run.run_id, f"FAILED: {result.message}")
                    self._sync_run_db(run, status="failed", seller=seller, last_message=result.message)
                    await _notify_progress(
                        f"❌ <b>Price Update Failed — Repricing Stopped</b>\n\n"
                        f"🏷️ SKU: <code>{_esc(product.sku)}</code>\n"
                        f"Reason: {_esc(result.message)}",
                    )
                    return

                if result.dry_run:
                    steps_to_floor = max(1, int(math.ceil((product.cost_price - min_cost) / step)))
                    win_note = " (Already winning Buy Box — live loop stays paused.)" if is_target_seller(seller) else ""
                    done_msg = f"DRY RUN OK: would set {_fmt_rs(result.old_cost)} → {_fmt_rs(result.new_cost)} ({steps_to_floor} steps to floor){win_note}"
                    self._log_run(run.run_id, done_msg)
                    self._sync_run_db(
                        run,
                        status="completed",
                        progress_done=run.max_steps,
                        current_cost=result.old_cost,
                        target_cost=result.new_cost,
                        seller=seller,
                        last_message=done_msg,
                    )
                    await _notify_progress(
                        f"🧪 <b>DRY RUN Complete (No Real Change Sent)</b>\n"
                        f"<code>{render_progress_bar(1, 1)}</code> <b>Preview Done</b>\n\n"
                        f"🏷️ SKU: <code>{_esc(product.sku)}</code>\n"
                        f"🏪 Current Buy Box: <b>{_esc(seller)}</b>\n"
                        f"💰 Live Cost: <code>{_esc(_fmt_rs(result.old_cost))}</code> → Would set: <code>{_esc(_fmt_rs(result.new_cost))}</code>\n"
                        f"🛡️ Min Floor: <code>{_esc(_fmt_rs(min_cost))}</code> | Step: <code>-₹{_esc(format_price_value(step))}</code> ({steps_to_floor} steps to floor)\n"
                        f"📦 Stock: <b>{_esc(product.stock_status)}</b> (Qty: {product.quantity})\n\n"
                        + (f"ℹ️ <i>{_esc(win_note.strip())}</i>\n\n" if win_note else "")
                        + f"<i>Set <code>AUTO_REPRICE_DRY_RUN=false</code> in .env when ready for live updates.</i>",
                    )
                    return

                # Live update succeeded & verified on EMIS!
                run.current_cost = result.verified_cost
                update_monitor_emis_snapshot(
                    monitor_id=monitor_id,
                    cost_price=result.verified_cost,
                    quantity=product.quantity,
                    stock_status=product.stock_status,
                    buybox_cost_raw=product.buybox_cost_raw,
                )

                is_last = step_idx >= run.max_steps
                wait_sec = max(15, int(run.wait_seconds or REPRICE_WAIT_SECONDS))
                wait_note = (
                    f"Waiting {wait_sec}s before refreshing Snapmint..."
                    if not is_last
                    else f"Waiting {wait_sec}s for final Buy Box check..."
                )
                run.last_status = f"Step {step_idx}/{run.max_steps}: Updated to {_fmt_rs(result.verified_cost)} — {wait_note}"
                self._log_run(run.run_id, run.last_status)
                self._sync_run_db(
                    run,
                    status="waiting",
                    current_step=step_idx,
                    progress_done=step_idx,
                    current_cost=result.verified_cost,
                    target_cost=result.new_cost,
                    seller=seller,
                    last_message=run.last_status,
                )
                await _notify_progress(
                    _progress_text(step_idx, f"Updated & verified! ⏳ {wait_note}", result.old_cost, result.verified_cost),
                    reply_markup=self._stop_keyboard(monitor_id),
                )

                # Wait before refreshing Snapmint (cancellable by Telegram OR Website Stop button).
                deadline = time.monotonic() + wait_sec
                while True:
                    rem = int(math.ceil(deadline - time.monotonic()))
                    if rem <= 0:
                        self.wait_remaining[run.run_id] = 0
                        break
                    self.wait_remaining[run.run_id] = rem
                    if self._is_stop_requested(run):
                        self.wait_remaining[run.run_id] = 0
                        add_reprice_log(
                            monitor_id=monitor_id,
                            chat_id=chat_id,
                            approval_id=run.approval_id,
                            sku=sku,
                            old_cost_price=result.verified_cost,
                            seller_before=seller,
                            dry_run=dry_run,
                            status="STOPPED",
                            note="Stopped by user during refresh wait",
                        )
                        self._log_run(run.run_id, f"Stopped by user during wait (last cost {_fmt_rs(result.verified_cost)}).")
                        self._sync_run_db(run, status="stopped", current_cost=result.verified_cost, last_message="Stopped by user during wait")
                        await _notify_progress(
                            f"⏹ <b>Repricing Stopped (#{run.run_id})</b>\n🏷️ SKU: <code>{_esc(sku)}</code>\n"
                            f"Last saved Cost Price: <code>{_esc(_fmt_rs(result.verified_cost))}</code>",
                        )
                        return
                    try:
                        await asyncio.wait_for(run.stop_event.wait(), timeout=1.0)
                    except asyncio.TimeoutError:
                        pass

            # Final refresh check after finishing `once` or `max_steps`
            pdp, pdp_err = await fetch_snapmint_seller(url, fresh=True)
            if pdp and not pdp_err:
                seller = pdp["seller"]
                update_monitor_check(
                    monitor_id=monitor_id,
                    title=pdp["title"] or title,
                    seller=seller,
                    price=pdp["price"],
                )
                if is_target_seller(seller):
                    clear_monitor_prompt_state(monitor_id)
                    add_reprice_log(
                        monitor_id=monitor_id,
                        chat_id=chat_id,
                        approval_id=run.approval_id,
                        sku=sku,
                        seller_before=last_seller,
                        seller_after=seller,
                        dry_run=dry_run,
                        status="WON",
                        note="Buy Box won after final check",
                    )
                    self._log_run(run.run_id, f"BUY BOX WON after final check ({seller})!")
                    self._sync_run_db(run, status="won", progress_done=run.max_steps, seller=seller, last_message="Buy Box won after final check!")
                    await _notify_progress(
                        f"🎉 <b>BUY BOX WON!</b>\n\n"
                        f"🏷️ SKU: <code>{_esc(sku)}</code>\n"
                        f"🏪 Sold By: <b>{_esc(seller)}</b> ({_esc(pdp['price'])})\n"
                        f"🔗 <a href=\"{_esc(url)}\">Open Snapmint</a>",
                    )
                    return
                last_seller = seller

            if run.mode == "once":
                done_msg = f"Single-step complete (Buy Box: {last_seller or 'UNKNOWN'})"
                self._log_run(run.run_id, done_msg)
                self._sync_run_db(run, status="completed", progress_done=1, seller=last_seller or "", last_message=done_msg)
                await _notify_progress(
                    f"✅ <b>Single-Step Update Complete</b>\n"
                    f"🏷️ SKU: <code>{_esc(sku)}</code>\n"
                    f"🏪 Buy Box Now: <b>{_esc(last_seller or 'UNKNOWN')}</b>\n"
                    f"Run <code>/reprice {_esc(sku)}</code> to check & lower again if needed.",
                )
            else:
                note = f"Reached max steps cap ({run.max_steps})"
                add_reprice_log(
                    monitor_id=monitor_id,
                    chat_id=chat_id,
                    approval_id=run.approval_id,
                    sku=sku,
                    seller_before=last_seller,
                    dry_run=dry_run,
                    status="MAX_STEPS",
                    note=note,
                )
                self._log_run(run.run_id, note)
                self._sync_run_db(run, status="max_steps", progress_done=run.max_steps, seller=last_seller or "", last_message=note)
                await _notify_progress(
                    f"🛑 <b>Safety Limit Reached ({run.max_steps} steps)</b>\n"
                    f"🏷️ SKU: <code>{_esc(sku)}</code>\n"
                    f"🏪 Buy Box Still: <b>{_esc(last_seller or 'UNKNOWN')}</b>\n"
                    f"Run <code>/reprice {_esc(sku)}</code> if you want to approve another batch.",
                )
        except asyncio.CancelledError:
            self._log_run(run.run_id, "Task cancelled.")
            self._sync_run_db(run, status="stopped", last_message="Task cancelled")
            logger.info("Reprice task cancelled for monitor #%s", monitor_id)
            raise
        except Exception as exc:
            logger.exception("Unhandled repricer error for monitor #%s", monitor_id)
            add_reprice_log(
                monitor_id=monitor_id,
                chat_id=chat_id,
                approval_id=run.approval_id,
                sku=sku,
                dry_run=dry_run,
                status="ERROR",
                note=str(exc),
            )
            self._log_run(run.run_id, f"ERROR: {exc}")
            self._sync_run_db(run, status="error", last_message=str(exc))
            await _notify_progress(
                f"❌ <b>Repricing Error (Stopped)</b>\n🏷️ SKU: <code>{_esc(sku)}</code>\n{_esc(exc)}",
            )
        finally:
            self.wait_remaining.pop(run.run_id, None)
            if self.active_runs.get(monitor_id) is run:
                self.active_runs.pop(monitor_id, None)
