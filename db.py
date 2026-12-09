import sqlite3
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


def delete_monitor(chat_id: int, monitor_id: int) -> bool:
    with get_conn() as conn:
        cur = conn.execute(
            "DELETE FROM buybox_monitors WHERE id = ? AND chat_id = ?",
            (monitor_id, chat_id),
        )
        return cur.rowcount > 0
