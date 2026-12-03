import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).parent / ".env")

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ADMIN_ID = int(os.getenv("ADMIN_TELEGRAM_ID", "0") or 0)

# Главный админ (ADMIN_TELEGRAM_ID) + дополнительные администраторы.
# В ADMIN_TELEGRAM_ID можно перечислить несколько ID через запятую.
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_TELEGRAM_ID", "").replace(";", ",").split(",") if x.strip().isdigit()}
ADMIN_IDS.discard(0)
ADMIN_IDS.add(855724126)   # основной администратор
ADMIN_IDS.add(6821559906)  # Evens PC @EvensPC — доступ к админ-панели


def is_admin(user_id: int) -> bool:
    """Есть ли у пользователя доступ к админ-панели."""
    return user_id in ADMIN_IDS
RETAIL_MARKUP = 1.10
PRICE_PER_PAGE = 10
SEARCH_PER_PAGE = 10
TEMP_MSG_TTL = 120  # секунд, через которые временные сообщения удаляются
UPDATE_INTERVAL_SECONDS = 60 * 60  # 1 час
WHOLESALERS_FILE = Path(__file__).parent / "wholesalers.txt"  # файл с ID оптовиков (по одному на строку)
WHOLESALERS_CHECK_SECONDS = 30
