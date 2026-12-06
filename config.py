import os

SCHEDULE_URL = os.getenv("SCHEDULE_URL") or (
    "https://raw.githubusercontent.com/uapowerguardkit/outage-data-ua/main/data/kyiv-region.json"
)
DTEK_BOT_URL = "https://t.me/DTEKKyivRegionElektromerezhiBot"

try:
    CHECK_INTERVAL_MINUTES = max(1, int(os.getenv("CHECK_INTERVAL_MINUTES", "10")))
except ValueError:
    CHECK_INTERVAL_MINUTES = 10

YOUR_QUEUE = os.getenv("YOUR_QUEUE", "GPV3.2")
REDIS_HOST = os.getenv("REDIS_HOST", "localhost")
REDIS_PORT = os.getenv("REDIS_PORT", "6379")
TIMEZONE = os.getenv("TIMEZONE", "Europe/Kyiv")
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")
ALERT_TELEGRAM_CHAT_ID = os.getenv("ALERT_TELEGRAM_CHAT_ID") or TELEGRAM_CHAT_ID
