import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
from typing import Optional

from config import DB_FILE

IST = timezone(timedelta(hours=5, minutes=30))


def now_ist_str() -> str:
    """Return formatted IST timestamp matching bot alert style, e.g. 08-Dec-2026 02:36 PM IST."""
    return datetime.now(IST).strftime("%d-%b-%Y %I:%M %p IST")


@contextmanager
def get_conn():
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def _ensure_columns(conn: sqlite3.Connection, table: str, columns: dict[str, str]) -> None:
    existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    for col_name, col_def in columns.items():
        if col_name not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_def}")


def init_db() -> None:
    with get_conn() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS buybox_monitors (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                url TEXT NOT NULL,
                sku TEXT DEFAULT '',
                title TEXT DEFAULT '',
                seller TEXT DEFAULT 'UNKNOWN',
                price TEXT DEFAULT 'N/A',
                last_checked TEXT DEFAULT '',
                last_error TEXT DEFAULT '',
                created_at TEXT DEFAULT '',
                UNIQUE(chat_id, url)
            )
            """
        )
        _ensure_columns(
            conn,
            "buybox_monitors",
            {
                "min_cost_price": "REAL",
                "price_step": "REAL",
                "auto_reprice": "INTEGER DEFAULT 0",
                "last_emis_cost": "REAL",
                "last_emis_qty": "INTEGER",
                "last_emis_stock": "TEXT DEFAULT ''",
                "last_emis_buybox_cost": "TEXT DEFAULT ''",
                "last_emis_checked": "TEXT DEFAULT ''",
                "last_prompt_seller": "TEXT DEFAULT ''",
                "last_prompt_at": "TEXT DEFAULT ''",
            },
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS seller_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                monitor_id INTEGER NOT NULL,
                old_seller TEXT,
                new_seller TEXT,
                price TEXT,
                changed_at TEXT NOT NULL,
                FOREIGN KEY (monitor_id) REFERENCES buybox_monitors(id) ON DELETE CASCADE
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS reprice_approvals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                monitor_id INTEGER NOT NULL,
                chat_id INTEGER NOT NULL,
                sku TEXT NOT NULL,
                seller_at_prompt TEXT DEFAULT '',
                start_cost_price REAL NOT NULL,
                min_cost_price REAL NOT NULL,
                step_amount REAL NOT NULL,
                status TEXT DEFAULT 'pending',
                mode TEXT DEFAULT '',
                created_at_ts REAL NOT NULL,
                created_at TEXT NOT NULL,
                decided_at TEXT DEFAULT '',
                message_id INTEGER,
                FOREIGN KEY (monitor_id) REFERENCES buybox_monitors(id) ON DELETE CASCADE
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS reprice_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                monitor_id INTEGER NOT NULL,
                chat_id INTEGER NOT NULL,
                approval_id INTEGER,
                sku TEXT NOT NULL,
                old_cost_price REAL,
                new_cost_price REAL,
                verified_cost_price REAL,
                seller_before TEXT DEFAULT '',
                seller_after TEXT DEFAULT '',
                dry_run INTEGER DEFAULT 1,
                status TEXT NOT NULL,
                note TEXT DEFAULT '',
                created_at TEXT NOT NULL,
                FOREIGN KEY (monitor_id) REFERENCES buybox_monitors(id) ON DELETE CASCADE
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS authorized_users (
                chat_id INTEGER PRIMARY KEY,
                label TEXT DEFAULT '',
                added_by INTEGER,
                added_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS reprice_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source TEXT DEFAULT 'bot',
                kind TEXT DEFAULT 'reprice',
                monitor_id INTEGER,
                chat_id INTEGER,
                sku TEXT DEFAULT '',
                title TEXT DEFAULT '',
                mode TEXT DEFAULT 'loop',
                dry_run INTEGER DEFAULT 1,
                status TEXT DEFAULT 'running',
                current_step INTEGER DEFAULT 0,
                max_steps INTEGER DEFAULT 0,
                progress_done INTEGER DEFAULT 0,
                progress_total INTEGER DEFAULT 0,
                start_cost REAL,
                current_cost REAL,
                target_cost REAL,
                min_cost REAL,
                step_amount REAL,
                seller TEXT DEFAULT '',
                last_message TEXT DEFAULT '',
                stop_requested INTEGER DEFAULT 0,
                started_at TEXT DEFAULT '',
                updated_at TEXT DEFAULT '',
                finished_at TEXT DEFAULT '',
                started_ts REAL DEFAULT 0,
                updated_ts REAL DEFAULT 0
            )
            """
        )


def upsert_monitor(
    chat_id: int,
    url: str,
    title: str,
    seller: str,
    price: str,
    sku: str = "",
) -> tuple[int, bool]:
    """Insert or update a monitor for (chat_id, url). Returns (monitor_id, created)."""
    timestamp = now_ist_str()
    with get_conn() as conn:
        existing = conn.execute(
            "SELECT id, sku FROM buybox_monitors WHERE chat_id = ? AND url = ?",
            (chat_id, url),
        ).fetchone()

        if existing:
            final_sku = sku.strip() if sku.strip() else (existing["sku"] or "")
            conn.execute(
                """
                UPDATE buybox_monitors
                SET title = ?, seller = ?, price = ?, sku = ?, last_checked = ?, last_error = ''
                WHERE id = ?
                """,
                (title, seller, price, final_sku, timestamp, existing["id"]),
            )
            return int(existing["id"]), False

        cur = conn.execute(
            """
            INSERT INTO buybox_monitors
                (chat_id, url, sku, title, seller, price, last_checked, last_error, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, '', ?)
            """,
            (chat_id, url, sku.strip(), title, seller, price, timestamp, timestamp),
        )
        return int(cur.lastrowid), True


def get_monitors(chat_id: Optional[int] = None) -> list[sqlite3.Row]:
    with get_conn() as conn:
        if chat_id is not None:
            return conn.execute(
                "SELECT * FROM buybox_monitors WHERE chat_id = ? ORDER BY id ASC",
                (chat_id,),
            ).fetchall()
        return conn.execute("SELECT * FROM buybox_monitors ORDER BY id ASC").fetchall()


def get_monitor_by_id(chat_id: int, monitor_id: int) -> Optional[sqlite3.Row]:
    with get_conn() as conn:
        return conn.execute(
            "SELECT * FROM buybox_monitors WHERE id = ? AND chat_id = ?",
            (monitor_id, chat_id),
        ).fetchone()


def _norm_sku(raw: str) -> str:
    return " ".join((raw or "").replace("\xa0", " ").split()).strip().upper()


def get_monitor_by_id_or_sku(chat_id: int, ref: str) -> Optional[sqlite3.Row]:
    cleaned = ref.strip().lstrip("#")
    norm_wanted = _norm_sku(cleaned)
    with get_conn() as conn:
        if cleaned.isdigit():
            row = conn.execute(
                "SELECT * FROM buybox_monitors WHERE id = ? AND chat_id = ?",
                (int(cleaned), chat_id),
            ).fetchone()
            if row:
                return row
        row = conn.execute(
            "SELECT * FROM buybox_monitors WHERE chat_id = ? AND UPPER(sku) = UPPER(?)",
            (chat_id, cleaned),
        ).fetchone()
        if row:
            return row
        # Fallback: match normalized whitespace (handles NBSP / double spaces in long SKUs)
        rows = conn.execute(
            "SELECT * FROM buybox_monitors WHERE chat_id = ? AND sku != ''",
            (chat_id,),
        ).fetchall()
        for r in rows:
            if _norm_sku(r["sku"]) == norm_wanted:
                return r
        return None


def upsert_catalog_monitor(
    chat_id: int,
    url: str,
    sku: str,
    title: str = "",
    price: str = "N/A",
    cost_price: Optional[float] = None,
    quantity: Optional[int] = None,
    stock_status: str = "",
    buybox_cost_raw: str = "",
) -> tuple[int, bool]:
    """
    Insert or update catalog metadata (from LINKS.xlsx / CSV) WITHOUT overwriting
    an existing monitor's Buy Box seller, min_cost_price, or price_step rules.
    """
    timestamp = now_ist_str()
    clean_sku = (sku or "").replace("\xa0", " ").strip()
    clean_title = (title or "").replace("\xa0", " ").strip()[:120]
    with get_conn() as conn:
        existing = conn.execute(
            "SELECT id, sku, title FROM buybox_monitors WHERE chat_id = ? AND url = ?",
            (chat_id, url),
        ).fetchone()

        if existing:
            final_sku = clean_sku if clean_sku else (existing["sku"] or "")
            final_title = clean_title if clean_title else (existing["title"] or "")
            conn.execute(
                """
                UPDATE buybox_monitors
                SET sku = ?, title = ?,
                    last_emis_cost = COALESCE(?, last_emis_cost),
                    last_emis_qty = COALESCE(?, last_emis_qty),
                    last_emis_stock = CASE WHEN ? != '' THEN ? ELSE last_emis_stock END,
                    last_emis_buybox_cost = CASE WHEN ? != '' THEN ? ELSE last_emis_buybox_cost END,
                    last_emis_checked = ?
                WHERE id = ?
                """,
                (
                    final_sku,
                    final_title,
                    cost_price,
                    quantity,
                    stock_status,
                    stock_status,
                    buybox_cost_raw,
                    buybox_cost_raw,
                    timestamp,
                    existing["id"],
                ),
            )
            return int(existing["id"]), False

        cur = conn.execute(
            """
            INSERT INTO buybox_monitors
                (chat_id, url, sku, title, seller, price, last_checked, last_error, created_at,
                 last_emis_cost, last_emis_qty, last_emis_stock, last_emis_buybox_cost, last_emis_checked)
            VALUES (?, ?, ?, ?, 'UNKNOWN', ?, '', '', ?, ?, ?, ?, ?, ?)
            """,
            (
                chat_id,
                url,
                clean_sku,
                clean_title,
                price or "N/A",
                timestamp,
                cost_price,
                quantity,
                stock_status,
                buybox_cost_raw,
                timestamp,
            ),
        )
        return int(cur.lastrowid), True


def authorize_user(
    chat_id: int,
    label: str = "",
    added_by: Optional[int] = None,
) -> bool:
    """Add or update an authorized Telegram user chat_id. Returns True if newly added."""
    timestamp = now_ist_str()
    with get_conn() as conn:
        existing = conn.execute(
            "SELECT chat_id FROM authorized_users WHERE chat_id = ?",
            (int(chat_id),),
        ).fetchone()
        if existing:
            if label.strip():
                conn.execute(
                    "UPDATE authorized_users SET label = ? WHERE chat_id = ?",
                    (label.strip()[:80], int(chat_id)),
                )
            return False
        conn.execute(
            "INSERT INTO authorized_users (chat_id, label, added_by, added_at) VALUES (?, ?, ?, ?)",
            (int(chat_id), label.strip()[:80], added_by, timestamp),
        )
        return True


def revoke_user(chat_id: int) -> bool:
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM authorized_users WHERE chat_id = ?", (int(chat_id),))
        return cur.rowcount > 0


def is_user_authorized_in_db(chat_id: int) -> bool:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT chat_id FROM authorized_users WHERE chat_id = ? LIMIT 1",
            (int(chat_id),),
        ).fetchone()
        return row is not None


def get_authorized_users() -> list[sqlite3.Row]:
    with get_conn() as conn:
        return conn.execute(
            "SELECT * FROM authorized_users ORDER BY added_at ASC, chat_id ASC"
        ).fetchall()


def search_monitors(chat_id: int, query: str) -> list[sqlite3.Row]:
    like = f"%{query.strip()}%"
    with get_conn() as conn:
        return conn.execute(
            """
            SELECT * FROM buybox_monitors
            WHERE chat_id = ?
              AND (title LIKE ? OR sku LIKE ? OR seller LIKE ? OR url LIKE ?)
            ORDER BY id ASC
            """,
            (chat_id, like, like, like, like),
        ).fetchall()


def update_monitor_check(
    monitor_id: int,
    title: str,
    seller: str,
    price: str,
    old_seller: Optional[str] = None,
) -> None:
    timestamp = now_ist_str()
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE buybox_monitors
            SET title = ?, seller = ?, price = ?, last_checked = ?, last_error = ''
            WHERE id = ?
            """,
            (title, seller, price, timestamp, monitor_id),
        )
        if old_seller is not None and seller != old_seller:
            conn.execute(
                """
                INSERT INTO seller_history (monitor_id, old_seller, new_seller, price, changed_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (monitor_id, old_seller, seller, price, timestamp),
            )


def record_monitor_error(monitor_id: int, error: str) -> None:
    timestamp = now_ist_str()
    with get_conn() as conn:
        conn.execute(
            "UPDATE buybox_monitors SET last_checked = ?, last_error = ? WHERE id = ?",
            (timestamp, error[:300], monitor_id),
        )


def update_monitor_sku(chat_id: int, monitor_id: int, sku: str) -> bool:
    with get_conn() as conn:
        cur = conn.execute(
            "UPDATE buybox_monitors SET sku = ? WHERE id = ? AND chat_id = ?",
            (sku.strip(), monitor_id, chat_id),
        )
        return cur.rowcount > 0


def set_monitor_rule(
    chat_id: int,
    monitor_id: int,
    min_cost_price: float,
    price_step: Optional[float] = None,
    auto_reprice: bool = True,
) -> bool:
    with get_conn() as conn:
        cur = conn.execute(
            """
            UPDATE buybox_monitors
            SET min_cost_price = ?, price_step = ?, auto_reprice = ?, last_prompt_seller = ''
            WHERE id = ? AND chat_id = ?
            """,
            (float(min_cost_price), price_step, 1 if auto_reprice else 0, monitor_id, chat_id),
        )
        return cur.rowcount > 0


def disable_monitor_rule(chat_id: int, monitor_id: int) -> bool:
    with get_conn() as conn:
        cur = conn.execute(
            """
            UPDATE buybox_monitors
            SET auto_reprice = 0, last_prompt_seller = ''
            WHERE id = ? AND chat_id = ?
            """,
            (monitor_id, chat_id),
        )
        return cur.rowcount > 0


def update_monitor_emis_snapshot(
    monitor_id: int,
    cost_price: Optional[float],
    quantity: Optional[int],
    stock_status: str,
    buybox_cost_raw: str,
) -> None:
    timestamp = now_ist_str()
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE buybox_monitors
            SET last_emis_cost = ?, last_emis_qty = ?, last_emis_stock = ?,
                last_emis_buybox_cost = ?, last_emis_checked = ?
            WHERE id = ?
            """,
            (cost_price, quantity, stock_status, buybox_cost_raw, timestamp, monitor_id),
        )


def mark_monitor_prompted(monitor_id: int, seller: str) -> None:
    with get_conn() as conn:
        conn.execute(
            "UPDATE buybox_monitors SET last_prompt_seller = ?, last_prompt_at = ? WHERE id = ?",
            (seller, now_ist_str(), monitor_id),
        )


def clear_monitor_prompt_state(monitor_id: int) -> None:
    with get_conn() as conn:
        conn.execute(
            "UPDATE buybox_monitors SET last_prompt_seller = '', last_prompt_at = '' WHERE id = ?",
            (monitor_id,),
        )


def create_reprice_approval(
    monitor_id: int,
    chat_id: int,
    sku: str,
    seller_at_prompt: str,
    start_cost_price: float,
    min_cost_price: float,
    step_amount: float,
) -> int:
    with get_conn() as conn:
        # Expire any older pending approvals for the same monitor so only the latest is valid.
        conn.execute(
            """
            UPDATE reprice_approvals
            SET status = 'superseded', decided_at = ?
            WHERE monitor_id = ? AND status = 'pending'
            """,
            (now_ist_str(), monitor_id),
        )
        cur = conn.execute(
            """
            INSERT INTO reprice_approvals
                (monitor_id, chat_id, sku, seller_at_prompt, start_cost_price, min_cost_price,
                 step_amount, status, created_at_ts, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
            """,
            (
                monitor_id,
                chat_id,
                sku,
                seller_at_prompt,
                float(start_cost_price),
                float(min_cost_price),
                float(step_amount),
                time.time(),
                now_ist_str(),
            ),
        )
        return int(cur.lastrowid)


def set_approval_message_id(approval_id: int, message_id: int) -> None:
    with get_conn() as conn:
        conn.execute(
            "UPDATE reprice_approvals SET message_id = ? WHERE id = ?",
            (message_id, approval_id),
        )


def get_approval(approval_id: int) -> Optional[sqlite3.Row]:
    with get_conn() as conn:
        return conn.execute(
            "SELECT * FROM reprice_approvals WHERE id = ?",
            (approval_id,),
        ).fetchone()


def get_pending_approvals(chat_id: int, ttl_seconds: int) -> list[sqlite3.Row]:
    cutoff = time.time() - ttl_seconds
    with get_conn() as conn:
        return conn.execute(
            """
            SELECT * FROM reprice_approvals
            WHERE chat_id = ? AND status = 'pending' AND created_at_ts >= ?
            ORDER BY id DESC
            """,
            (chat_id, cutoff),
        ).fetchall()


def has_fresh_pending_approval(monitor_id: int, ttl_seconds: int) -> bool:
    cutoff = time.time() - ttl_seconds
    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT id FROM reprice_approvals
            WHERE monitor_id = ? AND status = 'pending' AND created_at_ts >= ?
            LIMIT 1
            """,
            (monitor_id, cutoff),
        ).fetchone()
        return row is not None


def update_approval_status(approval_id: int, status: str, mode: str = "") -> None:
    with get_conn() as conn:
        conn.execute(
            "UPDATE reprice_approvals SET status = ?, mode = ?, decided_at = ? WHERE id = ?",
            (status, mode, now_ist_str(), approval_id),
        )


def add_reprice_log(
    monitor_id: int,
    chat_id: int,
    sku: str,
    status: str,
    old_cost_price: Optional[float] = None,
    new_cost_price: Optional[float] = None,
    verified_cost_price: Optional[float] = None,
    seller_before: str = "",
    seller_after: str = "",
    dry_run: bool = True,
    note: str = "",
    approval_id: Optional[int] = None,
) -> int:
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO reprice_logs
                (monitor_id, chat_id, approval_id, sku, old_cost_price, new_cost_price,
                 verified_cost_price, seller_before, seller_after, dry_run, status, note, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                monitor_id,
                chat_id,
                approval_id,
                sku,
                old_cost_price,
                new_cost_price,
                verified_cost_price,
                seller_before,
                seller_after,
                1 if dry_run else 0,
                status,
                note[:400],
                now_ist_str(),
            ),
        )
        return int(cur.lastrowid)


def get_recent_reprice_logs(chat_id: int, limit: int = 15) -> list[sqlite3.Row]:
    with get_conn() as conn:
        return conn.execute(
            """
            SELECT * FROM reprice_logs
            WHERE chat_id = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (chat_id, limit),
        ).fetchall()


def delete_monitor(chat_id: int, monitor_id: int) -> bool:
    with get_conn() as conn:
        cur = conn.execute(
            "DELETE FROM buybox_monitors WHERE id = ? AND chat_id = ?",
            (monitor_id, chat_id),
        )
        return cur.rowcount > 0


def get_ruled_monitors(chat_id: Optional[int] = None) -> list[sqlite3.Row]:
    with get_conn() as conn:
        if chat_id is not None:
            return conn.execute(
                """
                SELECT * FROM buybox_monitors
                WHERE chat_id = ? AND min_cost_price IS NOT NULL AND min_cost_price > 0
                ORDER BY id ASC
                """,
                (chat_id,),
            ).fetchall()
        return conn.execute(
            """
            SELECT * FROM buybox_monitors
            WHERE min_cost_price IS NOT NULL AND min_cost_price > 0
            ORDER BY id ASC
            """
        ).fetchall()


_RUN_TERMINAL_STATUSES = {
    "completed",
    "won",
    "stopped",
    "failed",
    "min_reached",
    "skipped_oos",
    "max_steps",
    "error",
}

_RUN_UPDATE_ALLOWED = {
    "status",
    "current_step",
    "max_steps",
    "progress_done",
    "progress_total",
    "start_cost",
    "current_cost",
    "target_cost",
    "min_cost",
    "step_amount",
    "seller",
    "last_message",
    "stop_requested",
    "finished_at",
}


def create_run_record(
    *,
    source: str,
    kind: str,
    chat_id: int,
    mode: str,
    dry_run: bool,
    monitor_id: Optional[int] = None,
    sku: str = "",
    title: str = "",
    max_steps: int = 0,
    progress_total: int = 0,
    start_cost: Optional[float] = None,
    current_cost: Optional[float] = None,
    min_cost: Optional[float] = None,
    step_amount: Optional[float] = None,
    seller: str = "",
    last_message: str = "Starting...",
    status: str = "running",
) -> int:
    ts = time.time()
    ts_str = now_ist_str()
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO reprice_runs (
                source, kind, monitor_id, chat_id, sku, title, mode, dry_run,
                status, current_step, max_steps, progress_done, progress_total,
                start_cost, current_cost, target_cost, min_cost, step_amount,
                seller, last_message, stop_requested, started_at, updated_at,
                finished_at, started_ts, updated_ts
            ) VALUES (
                ?, ?, ?, ?, ?, ?, ?, ?,
                ?, 0, ?, 0, ?,
                ?, ?, NULL, ?, ?,
                ?, ?, 0, ?, ?,
                '', ?, ?
            )
            """,
            (
                source,
                kind,
                monitor_id,
                int(chat_id),
                (sku or "").strip(),
                (title or "").strip()[:120],
                mode,
                1 if dry_run else 0,
                status,
                int(max_steps),
                int(progress_total),
                start_cost,
                current_cost,
                min_cost,
                step_amount,
                seller,
                last_message[:400],
                ts_str,
                ts_str,
                ts,
                ts,
            ),
        )
        return int(cur.lastrowid)


def update_run_record(run_id: int, **fields) -> None:
    if not run_id:
        return
    updates: list[str] = []
    params: list = []
    for k, v in fields.items():
        if k not in _RUN_UPDATE_ALLOWED:
            continue
        if k == "last_message" and v is not None:
            v = str(v)[:400]
        if k == "stop_requested" and isinstance(v, bool):
            v = 1 if v else 0
        updates.append(f"{k} = ?")
        params.append(v)
    status_val = fields.get("status")
    ts_str = now_ist_str()
    if status_val in _RUN_TERMINAL_STATUSES and "finished_at" not in fields:
        updates.append("finished_at = ?")
        params.append(ts_str)
    updates.append("updated_at = ?")
    params.append(ts_str)
    updates.append("updated_ts = ?")
    params.append(time.time())
    params.append(int(run_id))
    with get_conn() as conn:
        conn.execute(
            f"UPDATE reprice_runs SET {', '.join(updates)} WHERE id = ?",
            params,
        )


def is_run_stop_requested(run_id: int) -> bool:
    if not run_id:
        return False
    with get_conn() as conn:
        row = conn.execute(
            "SELECT stop_requested FROM reprice_runs WHERE id = ?",
            (int(run_id),),
        ).fetchone()
        return bool(row and row["stop_requested"])


def request_stop_run(run_id: int, chat_id: Optional[int] = None) -> bool:
    ts_str = now_ist_str()
    with get_conn() as conn:
        if chat_id is not None:
            cur = conn.execute(
                """
                UPDATE reprice_runs
                SET stop_requested = 1, status = 'stopping', updated_at = ?, updated_ts = ?
                WHERE id = ? AND chat_id = ?
                  AND status IN ('queued', 'running', 'waiting', 'stopping')
                """,
                (ts_str, time.time(), int(run_id), int(chat_id)),
            )
        else:
            cur = conn.execute(
                """
                UPDATE reprice_runs
                SET stop_requested = 1, status = 'stopping', updated_at = ?, updated_ts = ?
                WHERE id = ?
                  AND status IN ('queued', 'running', 'waiting', 'stopping')
                """,
                (ts_str, time.time(), int(run_id)),
            )
        return cur.rowcount > 0


def request_stop_monitor_runs(monitor_id: int, chat_id: Optional[int] = None) -> int:
    ts_str = now_ist_str()
    with get_conn() as conn:
        if chat_id is not None:
            cur = conn.execute(
                """
                UPDATE reprice_runs
                SET stop_requested = 1, status = 'stopping', updated_at = ?, updated_ts = ?
                WHERE monitor_id = ? AND chat_id = ?
                  AND status IN ('queued', 'running', 'waiting', 'stopping')
                """,
                (ts_str, time.time(), int(monitor_id), int(chat_id)),
            )
        else:
            cur = conn.execute(
                """
                UPDATE reprice_runs
                SET stop_requested = 1, status = 'stopping', updated_at = ?, updated_ts = ?
                WHERE monitor_id = ?
                  AND status IN ('queued', 'running', 'waiting', 'stopping')
                """,
                (ts_str, time.time(), int(monitor_id)),
            )
        return cur.rowcount


def request_stop_all_runs(chat_id: Optional[int] = None, kind: Optional[str] = None) -> int:
    clauses = ["status IN ('queued', 'running', 'waiting', 'stopping')"]
    params: list = [now_ist_str(), time.time()]
    if chat_id is not None:
        clauses.append("chat_id = ?")
        params.append(int(chat_id))
    if kind:
        clauses.append("kind = ?")
        params.append(kind)
    with get_conn() as conn:
        cur = conn.execute(
            f"UPDATE reprice_runs SET stop_requested = 1, status = 'stopping', updated_at = ?, updated_ts = ? WHERE {' AND '.join(clauses)}",
            params,
        )
        return cur.rowcount


def get_active_run_records(chat_id: Optional[int] = None) -> list[sqlite3.Row]:
    with get_conn() as conn:
        if chat_id is not None:
            return conn.execute(
                """
                SELECT * FROM reprice_runs
                WHERE chat_id = ? AND status IN ('queued', 'running', 'waiting', 'stopping')
                ORDER BY id DESC
                """,
                (int(chat_id),),
            ).fetchall()
        return conn.execute(
            """
            SELECT * FROM reprice_runs
            WHERE status IN ('queued', 'running', 'waiting', 'stopping')
            ORDER BY id DESC
            """
        ).fetchall()


def get_recent_run_records(chat_id: Optional[int] = None, limit: int = 30) -> list[sqlite3.Row]:
    with get_conn() as conn:
        if chat_id is not None:
            return conn.execute(
                "SELECT * FROM reprice_runs WHERE chat_id = ? ORDER BY id DESC LIMIT ?",
                (int(chat_id), int(limit)),
            ).fetchall()
        return conn.execute(
            "SELECT * FROM reprice_runs ORDER BY id DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
