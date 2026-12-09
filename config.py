import os
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN: str = os.getenv("BOT_TOKEN", "YOUR_TELEGRAM_BOT_TOKEN")
TARGET_SELLER: str = os.getenv("TARGET_SELLER", "WEXPO TECHNOLOGIES").strip().upper()
CHECK_INTERVAL_SECONDS: int = int(os.getenv("CHECK_INTERVAL_SECONDS", "3600"))
DB_FILE: str = os.getenv("DB_FILE", "snapmint_buybox.db")
USE_PLAYWRIGHT_FALLBACK: bool = os.getenv("USE_PLAYWRIGHT_FALLBACK", "true").lower() in (
    "1",
    "true",
    "yes",
)
REQUEST_TIMEOUT_SECONDS: int = int(os.getenv("REQUEST_TIMEOUT_SECONDS", "25"))
PAGE_SIZE: int = int(os.getenv("PAGE_SIZE", "10"))
