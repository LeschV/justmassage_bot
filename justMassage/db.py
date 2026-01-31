import sqlite3
from contextlib import closing
from datetime import datetime, date
import secrets
from typing import Dict, List, Optional

from config import settings


def get_connection():
    return sqlite3.connect(settings.DB_PATH, check_same_thread=False)


def init_db():
    with closing(get_connection()) as conn, conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS bot_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS services (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                price_text TEXT NOT NULL,
                duration_minutes INTEGER DEFAULT {settings.SLOT_DURATION_MINUTES}
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS bookings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                username TEXT,
                full_name TEXT,
                phone TEXT,
                service_id INTEGER NOT NULL,
                slot_start TEXT NOT NULL,
                status TEXT DEFAULT 'booked',
                created_at TEXT NOT NULL,
                note TEXT,
                client_day_notified INTEGER DEFAULT 0,
                client_morning_notified INTEGER DEFAULT 0,
                review_prompt_sent INTEGER DEFAULT 0,
                FOREIGN KEY(service_id) REFERENCES services(id)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS daily_notifications (
                day TEXT PRIMARY KEY,
                evening_sent INTEGER DEFAULT 0,
                morning_sent INTEGER DEFAULT 0
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS gift_certificates (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                code TEXT,
                buyer_user_id INTEGER NOT NULL,
                buyer_username TEXT,
                buyer_full_name TEXT,
                recipient_name TEXT NOT NULL,
                service_id INTEGER NOT NULL,
                valid_from TEXT NOT NULL,
                valid_to TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending_payment',
                created_at TEXT NOT NULL,
                paid_at TEXT,
                sent_at TEXT,
                redeemed_at TEXT,
                redeemed_by_user_id INTEGER,
                redeemed_booking_id INTEGER,
                FOREIGN KEY(service_id) REFERENCES services(id)
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_bookings_slot ON bookings(slot_start)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_gift_status ON gift_certificates(status)"
        )

        # Lightweight migrations for older DBs
        _migrate_add_column(conn, "gift_certificates", "code", "TEXT")
        _migrate_add_column(conn, "gift_certificates", "redeemed_at", "TEXT")
        _migrate_add_column(conn, "gift_certificates", "redeemed_by_user_id", "INTEGER")
        _migrate_add_column(conn, "gift_certificates", "redeemed_booking_id", "INTEGER")
        _migrate_add_column(conn, "bookings", "gift_id", "INTEGER")
        _migrate_add_column(conn, "bookings", "gift_code", "TEXT")
        _migrate_add_column(conn, "bookings", "canceled_at", "TEXT")
        _migrate_add_column(conn, "bookings", "canceled_by_user_id", "INTEGER")
        _migrate_add_column(conn, "bookings", "review_text", "TEXT")
        _migrate_add_column(conn, "bookings", "review_at", "TEXT")

        # Create indexes that depend on migrated columns
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_gift_code_unique ON gift_certificates(code)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_bookings_user_slot ON bookings(user_id, slot_start)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_bookings_status ON bookings(status)"
        )


def _migrate_add_column(conn: sqlite3.Connection, table: str, column: str, ddl_type: str):
    cols = [r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]
    if column in cols:
        return
    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl_type}")


def seed_services():
    items = [
        ("Спина и шея", "1200 р."),
        ("Шейно-воротниковая зона", "700 р."),
        ("Антицеллюлитный массаж", "1500 р."),
        ("Лимфодренажный массаж", "1500 р."),
        ("Общий массаж", "2000 р."),
        ("Лечебно-профилактический", "от 1000 р."),
        ("Массаж лица", "1000 р."),
    ]
    with closing(get_connection()) as conn, conn:
        count = conn.execute("SELECT COUNT(*) FROM services").fetchone()[0]
        if count:
            return
        conn.executemany(
            "INSERT INTO services (title, price_text, duration_minutes) VALUES (?, ?, ?)",
            [(title, price, settings.SLOT_DURATION_MINUTES) for title, price in items],
        )


def get_bot_setting(key: str) -> Optional[str]:
    with closing(get_connection()) as conn:
        row = conn.execute(
            "SELECT value FROM bot_settings WHERE key=?",
            (key,),
        ).fetchone()
    return row[0] if row else None


def set_bot_setting(key: str, value: str):
    with closing(get_connection()) as conn, conn:
        conn.execute(
            """
            INSERT INTO bot_settings (key, value)
            VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value
            """,
            (key, value),
        )


def delete_bot_setting(key: str):
    with closing(get_connection()) as conn, conn:
        conn.execute("DELETE FROM bot_settings WHERE key=?", (key,))


def list_services() -> List[Dict]:
    with closing(get_connection()) as conn:
        rows = conn.execute(
            "SELECT id, title, price_text, duration_minutes FROM services ORDER BY id"
        ).fetchall()
    return [
        {
            "id": row[0],
            "title": row[1],
            "price_text": row[2],
            "duration_minutes": row[3],
        }
        for row in rows
    ]


def get_service(service_id: int) -> Optional[Dict]:
    with closing(get_connection()) as conn:
        row = conn.execute(
            "SELECT id, title, price_text, duration_minutes FROM services WHERE id=?",
            (service_id,),
        ).fetchone()
    if not row:
        return None
    return {
        "id": row[0],
        "title": row[1],
        "price_text": row[2],
        "duration_minutes": row[3],
    }


def slot_taken(slot_iso: str) -> bool:
    with closing(get_connection()) as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM bookings WHERE slot_start=? AND status != 'canceled'",
            (slot_iso,),
        ).fetchone()
    return row[0] > 0


def create_booking(
    user_id: int,
    username: Optional[str],
    full_name: str,
    phone: str,
    service_id: int,
    slot_iso: str,
    note: Optional[str] = None,
    gift_id: Optional[int] = None,
    gift_code: Optional[str] = None,
) -> int:
    now_iso = datetime.utcnow().isoformat()
    with closing(get_connection()) as conn, conn:
        cur = conn.execute(
            """
            INSERT INTO bookings (user_id, username, full_name, phone, service_id, slot_start, status, created_at, note, gift_id, gift_code)
            VALUES (?, ?, ?, ?, ?, ?, 'booked', ?, ?, ?, ?)
            """,
            (
                user_id,
                username,
                full_name,
                phone,
                service_id,
                slot_iso,
                now_iso,
                note,
                gift_id,
                gift_code,
            ),
        )
        return cur.lastrowid


def get_bookings_for_day(day: date) -> List[Dict]:
    start = datetime.combine(day, datetime.min.time(), tzinfo=settings.TZ).isoformat()
    end = datetime.combine(day, datetime.max.time(), tzinfo=settings.TZ).isoformat()
    with closing(get_connection()) as conn:
        rows = conn.execute(
            """
            SELECT id, user_id, username, full_name, phone, service_id, slot_start, status,
                   client_day_notified, client_morning_notified, review_prompt_sent
            FROM bookings
            WHERE slot_start BETWEEN ? AND ? AND status != 'canceled'
            ORDER BY slot_start
            """,
            (start, end),
        ).fetchall()
    return [
        {
            "id": r[0],
            "user_id": r[1],
            "username": r[2],
            "full_name": r[3],
            "phone": r[4],
            "service_id": r[5],
            "slot_start": r[6],
            "status": r[7],
            "client_day_notified": r[8],
            "client_morning_notified": r[9],
            "review_prompt_sent": r[10],
        }
        for r in rows
    ]


def get_bookings_between(start_dt: datetime, end_dt: datetime) -> List[Dict]:
    """
    Returns bookings between start_dt and end_dt (inclusive), ordered by slot_start.
    Excludes canceled.
    """
    start_iso = start_dt.astimezone(settings.TZ).isoformat() if start_dt.tzinfo else start_dt.isoformat()
    end_iso = end_dt.astimezone(settings.TZ).isoformat() if end_dt.tzinfo else end_dt.isoformat()
    with closing(get_connection()) as conn:
        rows = conn.execute(
            """
            SELECT b.id, b.user_id, b.username, b.full_name, b.phone, b.service_id, b.slot_start, b.status,
                   b.gift_code,
                   s.title, s.price_text
            FROM bookings b
            JOIN services s ON s.id = b.service_id
            WHERE b.slot_start BETWEEN ? AND ? AND b.status != 'canceled'
            ORDER BY b.slot_start
            """,
            (start_iso, end_iso),
        ).fetchall()
    return [
        {
            "id": r[0],
            "user_id": r[1],
            "username": r[2],
            "full_name": r[3],
            "phone": r[4],
            "service_id": r[5],
            "slot_start": r[6],
            "status": r[7],
            "gift_code": r[8],
            "service_title": r[9],
            "price_text": r[10],
        }
        for r in rows
    ]


def get_upcoming_bookings_for_user(user_id: int, now_dt: datetime) -> List[Dict]:
    now_iso = now_dt.astimezone(settings.TZ).isoformat() if now_dt.tzinfo else now_dt.isoformat()
    with closing(get_connection()) as conn:
        rows = conn.execute(
            """
            SELECT b.id, b.full_name, b.phone, b.slot_start, b.status, b.gift_code,
                   s.title, s.price_text
            FROM bookings b
            JOIN services s ON s.id = b.service_id
            WHERE b.user_id=? AND b.slot_start >= ? AND b.status != 'canceled'
            ORDER BY b.slot_start
            """,
            (user_id, now_iso),
        ).fetchall()
    return [
        {
            "id": r[0],
            "full_name": r[1],
            "phone": r[2],
            "slot_start": r[3],
            "status": r[4],
            "gift_code": r[5],
            "service_title": r[6],
            "price_text": r[7],
        }
        for r in rows
    ]


def cancel_booking(booking_id: int, canceled_by_user_id: int) -> bool:
    canceled_at = datetime.utcnow().isoformat()
    with closing(get_connection()) as conn, conn:
        cur = conn.execute(
            """
            UPDATE bookings
            SET status='canceled', canceled_at=?, canceled_by_user_id=?
            WHERE id=? AND status != 'canceled'
            """,
            (canceled_at, canceled_by_user_id, booking_id),
        )
        return cur.rowcount > 0


def get_booking_by_id(booking_id: int) -> Optional[Dict]:
    with closing(get_connection()) as conn:
        row = conn.execute(
            """
            SELECT b.id, b.user_id, b.full_name, b.phone, b.slot_start, b.status, b.gift_code,
                   b.review_text, b.review_at,
                   s.title, s.price_text
            FROM bookings b
            JOIN services s ON s.id = b.service_id
            WHERE b.id=?
            """,
            (booking_id,),
        ).fetchone()
    if not row:
        return None
    return {
        "id": row[0],
        "user_id": row[1],
        "full_name": row[2],
        "phone": row[3],
        "slot_start": row[4],
        "status": row[5],
        "gift_code": row[6],
        "review_text": row[7],
        "review_at": row[8],
        "service_title": row[9],
        "price_text": row[10],
    }


def save_review(booking_id: int, user_id: int, text: str) -> bool:
    review_at = datetime.utcnow().isoformat()
    with closing(get_connection()) as conn, conn:
        cur = conn.execute(
            """
            UPDATE bookings
            SET review_text=?, review_at=?
            WHERE id=? AND user_id=? AND status != 'canceled' AND (review_at IS NULL OR review_at = '')
            """,
            (text, review_at, booking_id, user_id),
        )
        return cur.rowcount > 0
def get_taken_slots_for_day(day: date) -> List[str]:
    start = datetime.combine(day, datetime.min.time(), tzinfo=settings.TZ).isoformat()
    end = datetime.combine(day, datetime.max.time(), tzinfo=settings.TZ).isoformat()
    with closing(get_connection()) as conn:
        rows = conn.execute(
            "SELECT slot_start FROM bookings WHERE slot_start BETWEEN ? AND ? AND status != 'canceled'",
            (start, end),
        ).fetchall()
    return [row[0] for row in rows]


def mark_notified(booking_id: int, field: str):
    if field not in {"client_day_notified", "client_morning_notified", "review_prompt_sent"}:
        raise ValueError("Unknown notification field")
    with closing(get_connection()) as conn, conn:
        conn.execute(f"UPDATE bookings SET {field}=1 WHERE id=?", (booking_id,))


def ensure_daily_notification_row(day: date):
    day_str = day.isoformat()
    with closing(get_connection()) as conn, conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO daily_notifications (day, evening_sent, morning_sent)
            VALUES (?, 0, 0)
            """,
            (day_str,),
        )


def get_daily_notification(day: date) -> Dict:
    ensure_daily_notification_row(day)
    with closing(get_connection()) as conn:
        row = conn.execute(
            "SELECT day, evening_sent, morning_sent FROM daily_notifications WHERE day=?",
            (day.isoformat(),),
        ).fetchone()
    return {"day": row[0], "evening_sent": row[1], "morning_sent": row[2]}


def set_daily_notification(day: date, field: str):
    if field not in {"evening_sent", "morning_sent"}:
        raise ValueError("Unknown field")
    ensure_daily_notification_row(day)
    with closing(get_connection()) as conn, conn:
        conn.execute(
            f"UPDATE daily_notifications SET {field}=1 WHERE day=?",
            (day.isoformat(),),
        )


def create_gift_certificate(
    buyer_user_id: int,
    buyer_username: Optional[str],
    buyer_full_name: Optional[str],
    recipient_name: str,
    service_id: int,
    valid_from: date,
    valid_to: date,
) -> int:
    now_iso = datetime.utcnow().isoformat()
    with closing(get_connection()) as conn, conn:
        code = _generate_unique_gift_code(conn)
        cur = conn.execute(
            """
            INSERT INTO gift_certificates (
                code,
                buyer_user_id, buyer_username, buyer_full_name,
                recipient_name, service_id, valid_from, valid_to,
                status, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending_payment', ?)
            """,
            (
                code,
                buyer_user_id,
                buyer_username,
                buyer_full_name,
                recipient_name,
                service_id,
                valid_from.isoformat(),
                valid_to.isoformat(),
                now_iso,
            ),
        )
        return cur.lastrowid


def _generate_unique_gift_code(conn: sqlite3.Connection) -> str:
    # Human-friendly, copyable code: JM-XXXXXXXX (digits)
    alphabet = "0123456789"
    for _ in range(20):
        digits = "".join(secrets.choice(alphabet) for _ in range(8))
        code = f"JM-{digits}"
        exists = conn.execute(
            "SELECT 1 FROM gift_certificates WHERE code=? LIMIT 1", (code,)
        ).fetchone()
        if not exists:
            return code
    # Extremely unlikely fallback: include time component
    return f"JM-{int(datetime.utcnow().timestamp())}"


def mark_gift_paid(gift_id: int):
    paid_at = datetime.utcnow().isoformat()
    with closing(get_connection()) as conn, conn:
        conn.execute(
            "UPDATE gift_certificates SET status='paid', paid_at=? WHERE id=?",
            (paid_at, gift_id),
        )


def mark_gift_sent(gift_id: int):
    sent_at = datetime.utcnow().isoformat()
    with closing(get_connection()) as conn, conn:
        conn.execute(
            "UPDATE gift_certificates SET status='sent', sent_at=? WHERE id=?",
            (sent_at, gift_id),
        )


def ensure_gift_code(gift_id: int) -> Optional[str]:
    """
    Ensures gift certificate has a code. Useful for databases created before codes existed.
    """
    with closing(get_connection()) as conn, conn:
        row = conn.execute(
            "SELECT code FROM gift_certificates WHERE id=?",
            (gift_id,),
        ).fetchone()
        if not row:
            return None
        code = row[0]
        if code:
            return code
        code = _generate_unique_gift_code(conn)
        conn.execute("UPDATE gift_certificates SET code=? WHERE id=?", (code, gift_id))
        return code


def redeem_gift_certificate(gift_id: int, redeemer_user_id: int, booking_id: int) -> bool:
    redeemed_at = datetime.utcnow().isoformat()
    with closing(get_connection()) as conn, conn:
        cur = conn.execute(
            """
            UPDATE gift_certificates
            SET status='redeemed', redeemed_at=?, redeemed_by_user_id=?, redeemed_booking_id=?
            WHERE id=? AND status IN ('paid','sent')
            """,
            (redeemed_at, redeemer_user_id, booking_id, gift_id),
        )
        return cur.rowcount > 0


def get_gift_by_code(code: str) -> Optional[Dict]:
    with closing(get_connection()) as conn:
        row = conn.execute(
            """
            SELECT id, code, buyer_user_id, buyer_username, buyer_full_name,
                   recipient_name, service_id, valid_from, valid_to,
                   status, created_at, paid_at, sent_at, redeemed_at, redeemed_by_user_id, redeemed_booking_id
            FROM gift_certificates
            WHERE code=?
            """,
            (code,),
        ).fetchone()
    if not row:
        return None
    return {
        "id": row[0],
        "code": row[1],
        "buyer_user_id": row[2],
        "buyer_username": row[3],
        "buyer_full_name": row[4],
        "recipient_name": row[5],
        "service_id": row[6],
        "valid_from": row[7],
        "valid_to": row[8],
        "status": row[9],
        "created_at": row[10],
        "paid_at": row[11],
        "sent_at": row[12],
        "redeemed_at": row[13],
        "redeemed_by_user_id": row[14],
        "redeemed_booking_id": row[15],
    }


def get_gift_certificate(gift_id: int) -> Optional[Dict]:
    with closing(get_connection()) as conn:
        row = conn.execute(
            """
            SELECT id, code, buyer_user_id, buyer_username, buyer_full_name,
                   recipient_name, service_id, valid_from, valid_to,
                   status, created_at, paid_at, sent_at
            FROM gift_certificates
            WHERE id=?
            """,
            (gift_id,),
        ).fetchone()
    if not row:
        return None
    return {
        "id": row[0],
        "code": row[1],
        "buyer_user_id": row[2],
        "buyer_username": row[3],
        "buyer_full_name": row[4],
        "recipient_name": row[5],
        "service_id": row[6],
        "valid_from": row[7],
        "valid_to": row[8],
        "status": row[9],
        "created_at": row[10],
        "paid_at": row[11],
        "sent_at": row[12],
    }
