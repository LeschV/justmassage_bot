import os
import re
from datetime import time
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

# Load .env if present (override OS env to reduce confusion during local setup)
load_dotenv(override=True)


class Settings:
    BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
    MASTER_CHAT_ID = os.getenv("MASTER_CHAT_ID")  # int-like, optional
    ADMIN_USER_IDS = os.getenv("ADMIN_USER_IDS", "").strip()
    CHANNEL_URL = os.getenv("CHANNEL_URL", "https://t.me/justmassag")
    DB_PATH = os.getenv("DB_PATH", "bot.db")

    # Gift certificate
    CERT_TEMPLATE_PATH = os.getenv("CERT_TEMPLATE_PATH", "assets/certificate_template.jpg")
    CERT_OUTPUT_DIR = os.getenv("CERT_OUTPUT_DIR", "generated")
    CERT_FONT_PATH = os.getenv("CERT_FONT_PATH", "")  # optional; e.g. C:\\Windows\\Fonts\\arial.ttf
    CERT_FONT_BOLD_PATH = os.getenv("CERT_FONT_BOLD_PATH", "")  # optional; e.g. C:\\Windows\\Fonts\\arialbd.ttf
    SBP_QR_PATH = os.getenv("SBP_QR_PATH", "assets/sbp_qr.png")

    # Contacts (for questions/cancel/reschedule)
    _CONTACTS_TEXT_RAW = os.getenv("CONTACTS_TEXT")
    CONTACTS_TEXT = (
        _CONTACTS_TEXT_RAW.replace("\\n", "\n")
        if _CONTACTS_TEXT_RAW is not None
        else (
            "Контакты персонала:\n"
            "Администратор: Кирилл\n"
            "Телефон: +79518344817\n"
            "Для отмены/переноса записи — позвоните администратору."
        )
    )

    # Certificate layout (relative to image size). Change in .env if your template differs.
    CERT_SERVICE_Y = os.getenv("CERT_SERVICE_Y", "0.56")
    CERT_NAME_Y = os.getenv("CERT_NAME_Y", "0.64")
    CERT_DATES_Y = os.getenv("CERT_DATES_Y", "0.755")
    CERT_DATE_START_X = os.getenv("CERT_DATE_START_X", "0.32")
    CERT_DATE_END_X = os.getenv("CERT_DATE_END_X", "0.59")

    # Base font sizes (relative to image height). May auto-shrink if text is too wide.
    CERT_SERVICE_FONT_SIZE = os.getenv("CERT_SERVICE_FONT_SIZE", "0.04")
    CERT_NAME_FONT_SIZE = os.getenv("CERT_NAME_FONT_SIZE", "0.065")
    CERT_DATES_FONT_SIZE = os.getenv("CERT_DATES_FONT_SIZE", "0.038")
    CERT_ALIGN_END_DATE = os.getenv("CERT_ALIGN_END_DATE", "1")

    # If your template has placeholder text under these fields, you can enable clearing.
    # When enabled, the bot clears only the text bounding box area (not the whole width).
    CERT_CLEAR_SERVICE = os.getenv("CERT_CLEAR_SERVICE", "1")
    CERT_CLEAR_NAME = os.getenv("CERT_CLEAR_NAME", "1")
    CERT_CLEAR_PADDING_PX = os.getenv("CERT_CLEAR_PADDING_PX", "10")

    # Working hours and slot config
    WORK_START_HOUR = 10
    WORK_END_HOUR = 20
    SLOT_STEP_HOURS = 2
    SLOT_DURATION_MINUTES = 120

    # Timezone
    TIMEZONE = os.getenv("TIMEZONE", "Europe/Moscow")
    try:
        TZ = ZoneInfo(TIMEZONE)
    except Exception:
        TZ = ZoneInfo("UTC")

    # Reminder times (local time)
    CLIENT_DAY_BEFORE_TIME = time(20, 0)      # 20:00 накануне
    CLIENT_MORNING_TIME = time(8, 0)          # 08:00 в день визита
    MASTER_EVENING_TIME = time(21, 0)         # 21:00 накануне
    MASTER_MORNING_TIME = time(8, 30)         # 08:30 в день визита

    REVIEW_DELAY_MINUTES_AFTER_END = 15


settings = Settings()


def parse_admin_user_ids(raw: str) -> set[int]:
    """
    Accepts comma/space separated ids and ignores any extra text/comments.
    Examples:
      ADMIN_USER_IDS=123456789
      ADMIN_USER_IDS=123456789,987654321
      ADMIN_USER_IDS="123456789" # comment
    """
    if not raw:
        return set()
    matches = re.findall(r"\d+", raw)
    ids: set[int] = set()
    for m in matches:
        try:
            ids.add(int(m))
        except ValueError:
            continue
    return ids


ADMIN_USER_IDS = parse_admin_user_ids(settings.ADMIN_USER_IDS)

if not settings.BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN is required. Set it via environment or .env file.")


def parse_bool(raw: str, default: bool = False) -> bool:
    if raw is None:
        return default
    val = str(raw).strip().lower()
    if val in {"1", "true", "yes", "y", "on"}:
        return True
    if val in {"0", "false", "no", "n", "off"}:
        return False
    return default
