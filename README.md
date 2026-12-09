# Wexpo Snapmint Buy Box Alert Bot

Telegram bot that checks tracked Snapmint product URLs every **1 hour** (`3600` seconds) for `Sold By :` retailer changes and sends instant Telegram alerts when the Buy Box changes.

## Features
- **Exact `Sold By :` DOM Parsing** targeting Snapmint's Ant Design `Sold By :` + `<button>` seller block, with Next.js `__NEXT_DATA__`, regex, and optional Playwright JS-rendering fallbacks.
- **Hourly Auto-Checks** (`CHECK_INTERVAL_SECONDS=3600`) that notify only when the `Sold By` seller changes (`BUY BOX LOST`, `BUY BOX WON`, or `SELLER CHANGED`).
- **Interactive Panel (`/menu`)** with Summary, Lost List (paginated), All Products, Live Check Menu (`/check`), Search (`/find`), and CSV Export (`/excel`).
- **Single & Bulk Add (`/add`, `/bulkadd`, or `➕ Add / Bulk Add` button)**:
  - Single: `/add https://snapmint.com/p/...` or `/add https://snapmint.com/p/... | MY-SKU`
  - Bulk: run `/add` or `/bulkadd` and paste multiple URLs (one per line, optionally with `| SKU`).

## Setup (Windows PowerShell)

1. Create and activate a virtual environment:
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   ```
2. Install dependencies:
   ```powershell
   pip install -r requirements.txt
   ```
3. Configure `.env`:
   ```powershell
   Copy-Item .env.example .env
   ```
   Edit `.env` and set your `BOT_TOKEN` from `@BotFather`.
4. *(Optional)* If Snapmint renders `Sold By` client-side in your region/page and shows `UNKNOWN / NOT FOUND`, install Playwright Chromium:
   ```powershell
   pip install playwright
   playwright install chromium
   ```
5. Run the bot:
   ```powershell
   python bot.py
   ```
