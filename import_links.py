import csv
import re
import sys
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Optional

from config import ADMIN_CHAT_IDS, LINKS_CATALOG_FILE
from db import init_db, upsert_catalog_monitor
from scraper import clean_url

_NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}


def _col_to_index(cell_ref: str) -> int:
    letters = "".join(ch for ch in cell_ref if ch.isalpha()).upper()
    idx = 0
    for ch in letters:
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


def _parse_float(raw: str) -> Optional[float]:
    cleaned = (raw or "").replace("₹", "").replace(",", "").strip()
    if not cleaned or cleaned.upper() in ("NA", "N/A", "NONE", "-"):
        return None
    m = re.search(r"-?\d+(?:\.\d+)?", cleaned)
    return float(m.group(0)) if m else None


def _parse_int(raw: str) -> Optional[int]:
    val = _parse_float(raw)
    return int(round(val)) if val is not None else None


def read_catalog_csv(path: str | Path) -> list[dict]:
    """Read links_catalog.csv (or any CSV with SKU + URL columns)."""
    items: list[dict] = []
    with open(path, "r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            norm = {(k or "").strip().lower(): (v or "").replace("\xa0", " ").strip() for k, v in row.items()}
            sku = norm.get("sku") or norm.get("sku id") or ""
            url = norm.get("url") or norm.get("link") or norm.get("product url") or norm.get("poduct") or norm.get("product") or ""
            if "snapmint.com" not in url.lower():
                continue
            selling = _parse_float(norm.get("selling_price") or norm.get("selling price") or "")
            items.append(
                {
                    "sku": sku,
                    "url": clean_url(url),
                    "title": norm.get("title") or norm.get("product name") or "",
                    "price": f"₹{int(round(selling)):,}" if selling is not None else "N/A",
                    "cost_price": _parse_float(norm.get("cost_price") or norm.get("your cost price") or ""),
                    "quantity": _parse_int(norm.get("quantity") or ""),
                    "stock_status": norm.get("stock_status") or norm.get("stock status") or "",
                    "buybox_cost_raw": norm.get("buybox_cost") or "",
                }
            )
    return items


def read_links_xlsx(path: str | Path) -> list[dict]:
    """Read LINKS.xlsx directly using stdlib zipfile + XML (no openpyxl required)."""
    with zipfile.ZipFile(path, "r") as zf:
        shared: list[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in root.findall("m:si", _NS):
                parts = [t.text or "" for t in si.findall(".//m:t", _NS)]
                shared.append("".join(parts).replace("\xa0", " "))

        def read_sheet_rows(entry_name: str) -> dict[int, dict[int, str]]:
            if entry_name not in zf.namelist():
                return {}
            root = ET.fromstring(zf.read(entry_name))
            out: dict[int, dict[int, str]] = {}
            for row_el in root.findall(".//m:sheetData/m:row", _NS):
                r_num = int(row_el.attrib.get("r", "0") or "0")
                cells: dict[int, str] = {}
                for c_el in row_el.findall("m:c", _NS):
                    ref = c_el.attrib.get("r", "")
                    if not ref:
                        continue
                    c_type = c_el.attrib.get("t", "")
                    v_el = c_el.find("m:v", _NS)
                    is_el = c_el.find("m:is", _NS)
                    if c_type == "s" and v_el is not None and v_el.text is not None:
                        val = shared[int(v_el.text)]
                    elif c_type == "inlineStr" and is_el is not None:
                        val = "".join(t.text or "" for t in is_el.findall(".//m:t", _NS))
                    elif v_el is not None and v_el.text is not None:
                        val = v_el.text
                    else:
                        val = ""
                    cells[_col_to_index(ref)] = val.replace("\xa0", " ").strip()
                out[r_num] = cells
            return out

        sheet1 = read_sheet_rows("xl/worksheets/sheet1.xml")
        sheet2 = read_sheet_rows("xl/worksheets/sheet2.xml")

    items: list[dict] = []
    # Prefer Sheet2 (header row 1: SKU ID | PODUCT), enriching with Sheet1 stock/cost snapshot.
    if sheet2:
        for r_num in sorted(sheet2.keys()):
            if r_num == 1:
                continue
            row2 = sheet2[r_num]
            sku = row2.get(0, "").strip()
            url = row2.get(1, "").strip()
            if "snapmint.com" not in url.lower():
                continue
            # Sheet1 has no header row: row (r_num - 1) corresponds to Sheet2 row r_num.
            row1 = sheet1.get(r_num - 1, {})
            selling = _parse_float(row1.get(6, ""))
            items.append(
                {
                    "sku": sku or row1.get(4, "").strip(),
                    "url": clean_url(url),
                    "title": row1.get(1, "").strip(),
                    "price": f"₹{int(round(selling)):,}" if selling is not None else "N/A",
                    "cost_price": _parse_float(row1.get(7, "")),
                    "quantity": _parse_int(row1.get(9, "")),
                    "stock_status": row1.get(12, "").strip(),
                    "buybox_cost_raw": row1.get(8, "").strip(),
                }
            )
    return items


def import_catalog_items(chat_id: int, items: list[dict]) -> tuple[int, int]:
    """Upsert catalog items into DB without setting min_cost_price rules. Returns (added, updated)."""
    added = 0
    updated = 0
    for item in items:
        _, created = upsert_catalog_monitor(
            chat_id=chat_id,
            url=item["url"],
            sku=item["sku"],
            title=item.get("title", ""),
            price=item.get("price", "N/A"),
            cost_price=item.get("cost_price"),
            quantity=item.get("quantity"),
            stock_status=item.get("stock_status", ""),
            buybox_cost_raw=item.get("buybox_cost_raw", ""),
        )
        if created:
            added += 1
        else:
            updated += 1
    return added, updated


def import_file_for_chat(chat_id: int, file_path: str | Path) -> tuple[int, int, int]:
    """Import .csv or .xlsx into DB for chat_id. Returns (total_read, added, updated)."""
    p = Path(file_path)
    if p.suffix.lower() == ".xlsx":
        items = read_links_xlsx(p)
    else:
        items = read_catalog_csv(p)
    added, updated = import_catalog_items(chat_id, items)
    return len(items), added, updated


def main() -> None:
    target_path = Path(sys.argv[1]) if len(sys.argv) >= 2 else Path(LINKS_CATALOG_FILE)
    if len(sys.argv) >= 3:
        chat_id = int(sys.argv[2])
    elif ADMIN_CHAT_IDS:
        chat_id = sorted(ADMIN_CHAT_IDS)[0]
    else:
        raise RuntimeError("Pass chat_id as 2nd arg or set ADMIN_CHAT_IDS in .env")

    if not target_path.exists():
        raise FileNotFoundError(f"Catalog file not found: {target_path}")

    init_db()
    total, added, updated = import_file_for_chat(chat_id, target_path)
    print(f"Imported {total} items for chat_id={chat_id}: added={added}, updated={updated}")


if __name__ == "__main__":
    main()
