# Wexpo Snapmint Buy Box Alert & Repricer Bot

Telegram bot that tracks Snapmint `Sold By :` Buy Box status and connects to the **EMIS Merchant Admin Panel** (`emis.snapmint.com`) for **permission-first Cost Price lowering**.

## Safety Features
- **Permission First:** Never lowers a price automatically without sending a Telegram approval card with **Start Lowering**, **Lower Once**, and **Skip** buttons first.
- **Out-of-Stock Guard:** Checks both EMIS `Stock Status` and `Quantity > 0` before prompting and before every single price update step. Out-of-stock products are never changed.
- **Minimum Cost Price Floor:** Requires an explicit minimum cost price per SKU and never lowers below it (clamps the final step to the floor if needed).
- **Live Cost Read + Post-Update Verification:** Always reads the live `data-cost-price` from EMIS's `Update Price` modal trigger before each step (preserving `MRP`, `Selling Price`, and `Type`), then re-fetches EMIS to verify the new cost price persisted.
- **Dry-Run Mode (Default):** Ships with `AUTO_REPRICE_DRY_RUN=true` so you can test login, stock detection, and permission cards with zero real price changes.
- **Instant Stop & Step Cap:** Every live update message includes a **Stop Repricing** button, capped by `MAX_REPRICE_STEPS` per approved run, with full audit logging in SQLite (`reprice_logs`).

## Setup (Windows PowerShell)

1. Install Python 3.11+ (not currently installed on this PC if `python` opens the Microsoft Store stub).
2. Create and activate a virtual environment:
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   ```
3. Install dependencies:
   ```powershell
   pip install -r requirements.txt
   ```
4. Configure `.env` (copy from `.env.example` if creating fresh; keep credentials private):
   - `BOT_TOKEN` — Telegram bot token from `@BotFather`
   - `TARGET_SELLER` — Your Snapmint storefront seller name (e.g. `WEXPO TECHNOLOGIES`)
   - `EMIS_EMAIL`, `EMIS_PASSWORD` — Snapmint EMIS merchant login
   - `ADMIN_CHAT_IDS` — Admin Telegram chat ID(s) allowed to authorize/revoke other users (unauthorized chats get **no response**)
   - `ALLOWED_CHAT_IDS` — Optional static allowlist (dynamic management via `/allowuser` and `/revokeuser` is recommended)
   - `DEFAULT_PRICE_STEP` — Default step drop in ₹ (default `100`)
   - `REPRICE_WAIT_SECONDS` — Seconds to wait after each update before refreshing Snapmint (default `60`)
   - `MAX_REPRICE_STEPS` — Safety limit per approved run (default `20`)
   - `AUTO_REPRICE_DRY_RUN` — Keep `true` while testing; set to `false` only when ready for live updates
5. Import your 102 products from `LINKS.xlsx` (or `links_catalog.csv`):
   ```powershell
   python import_links.py
   # Or directly from LINKS.xlsx:
   python import_links.py "C:\Users\RM\Desktop\LINKS.xlsx" 842060047
   ```
   *(You can also run `/importlinks` or send `LINKS.xlsx` directly in Telegram as Admin.)*
6. Run unit tests:
   ```powershell
   python -m unittest discover -s tests -v
   ```
7. Run the bot:
   ```powershell
   python bot.py
   ```

## Main Telegram Commands
- `/menu` — Main control panel
- `/allowuser 123456789 | Name` — **[Admin]** Authorize a Telegram user Chat ID (all unapproved users are silently ignored)
- `/revokeuser 123456789` — **[Admin]** Revoke a user's access and stop their active runs
- `/users` — **[Admin]** List Admin + authorized users
- `/importlinks` — **[Admin]** Import all products from `links_catalog.csv` (or drop `.xlsx`/`.csv` in chat)
- `/addsku VV80FE8128MG | 48500 | 100` — Look up SKU on EMIS, auto-link public Snapmint URL, and set min cost + step
- `/emis VV80FE8128MG` — Read-only live check of EMIS stock, quantity, Cost Price, Buybox Cost/Transfer, and Snapmint `Sold By`
- `/setrule SKU_or_ID | MIN_COST | STEP` — Set minimum cost price and optional step amount (defaults to `DEFAULT_PRICE_STEP`)
- `/rules` — List all configured price rules
- `/ruleoff SKU_or_ID` — Pause auto-reprice prompts for a product
- `/reprice [SKU_or_ID]` — Check live state and send a permission request card
- `/runs` — View active repricing loops
- `/stop [SKU_or_ID|all]` — Stop an active repricing run immediately
- `/logs` — View recent dry-run / live / skipped / stopped audit logs
- `/check`, `/lost`, `/list`, `/find`, `/add`, `/bulkadd`, `/setsku`, `/remove`, `/excel` — Existing Buy Box monitoring tools
