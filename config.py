import os
from dotenv import load_dotenv

load_dotenv()


def _parse_bool(val: str, default: bool = False) -> bool:
    if val is None or val == "":
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


def _parse_int_set(val: str) -> set[int]:
    result: set[int] = set()
    for part in (val or "").split(","):
        s = part.strip()
        if s.lstrip("-").isdigit():
            result.add(int(s))
    return result


BOT_TOKEN: str = os.getenv("BOT_TOKEN", "YOUR_TELEGRAM_BOT_TOKEN")
TARGET_SELLER: str = os.getenv("TARGET_SELLER", "WEXPO TECHNOLOGIES").strip().upper()
CHECK_INTERVAL_SECONDS: int = int(os.getenv("CHECK_INTERVAL_SECONDS", "3600"))
DB_FILE: str = os.getenv("DB_FILE", "snapmint_buybox.db")
USE_PLAYWRIGHT_FALLBACK: bool = _parse_bool(os.getenv("USE_PLAYWRIGHT_FALLBACK", "true"), True)
REQUEST_TIMEOUT_SECONDS: int = int(os.getenv("REQUEST_TIMEOUT_SECONDS", "25"))
PAGE_SIZE: int = int(os.getenv("PAGE_SIZE", "10"))

# EMIS Merchant Admin Panel
EMIS_BASE_URL: str = os.getenv("EMIS_BASE_URL", "https://emis.snapmint.com").rstrip("/")
EMIS_EMAIL: str = os.getenv("EMIS_EMAIL", "").strip()
EMIS_PASSWORD: str = os.getenv("EMIS_PASSWORD", "")
EMIS_PRODUCT_TYPE: str = os.getenv("EMIS_PRODUCT_TYPE", "Electronics").strip() or "Electronics"
EMIS_PRODUCT_TYPES: list[str] = [
    p.strip()
    for p in os.getenv("EMIS_PRODUCT_TYPES", f"{EMIS_PRODUCT_TYPE},Fashion").split(",")
    if p.strip()
]
# Deduplicate while preserving order
EMIS_PRODUCT_TYPES = list(dict.fromkeys(EMIS_PRODUCT_TYPES))

# Repricer settings & safety guards
DEFAULT_PRICE_STEP: float = float(os.getenv("DEFAULT_PRICE_STEP", "100"))
REPRICE_WAIT_SECONDS: int = int(os.getenv("REPRICE_WAIT_SECONDS", "60"))
MAX_REPRICE_STEPS: int = int(os.getenv("MAX_REPRICE_STEPS", "20"))
APPROVAL_TTL_SECONDS: int = int(os.getenv("APPROVAL_TTL_SECONDS", "1800"))
AUTO_REPRICE_DRY_RUN: bool = _parse_bool(os.getenv("AUTO_REPRICE_DRY_RUN", "true"), True)
AUTO_PROMPT_ON_CHECK: bool = _parse_bool(os.getenv("AUTO_PROMPT_ON_CHECK", "true"), True)
ADMIN_CHAT_IDS: set[int] = _parse_int_set(os.getenv("ADMIN_CHAT_IDS", ""))
ALLOWED_CHAT_IDS: set[int] = _parse_int_set(os.getenv("ALLOWED_CHAT_IDS", ""))
LINKS_CATALOG_FILE: str = os.getenv("LINKS_CATALOG_FILE", "links_catalog.csv")

# Built-in Telegram Mini App / Web Dashboard server (runs inside bot.py)
WEB_ENABLED: bool = _parse_bool(os.getenv("WEB_ENABLED", "true"), True)
WEB_HOST: str = os.getenv("WEB_HOST", "127.0.0.1").strip() or "127.0.0.1"
WEB_PORT: int = int(os.getenv("WEB_PORT", "8787"))
WEB_PUBLIC_URL: str = os.getenv("WEB_PUBLIC_URL", "").strip().rstrip("/")
WEB_LOCAL_URL: str = os.getenv("WEB_LOCAL_URL", "").strip().rstrip("/")
WEB_AUTH_TTL_SECONDS: int = int(os.getenv("WEB_AUTH_TTL_SECONDS", "86400"))
WEB_DIR: str = os.getenv("WEB_DIR", "web").strip() or "web"
EMIS_CATALOG_FILE: str = os.getenv("EMIS_CATALOG_FILE", "data/emis_catalog.json").strip() or "data/emis_catalog.json"
IMAGES_CACHE_FILE: str = os.getenv("IMAGES_CACHE_FILE", "data/images_cache.json").strip() or "data/images_cache.json"
