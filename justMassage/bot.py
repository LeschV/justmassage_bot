import asyncio
import logging
import re
import os
import calendar
from datetime import date, datetime, time, timedelta
from typing import List, Optional

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    FSInputFile,
)

from config import ADMIN_USER_IDS, parse_bool, settings
import db
from certificate import CertificateLayout, CertificateText, render_certificate
from instance_lock import InstanceLockError, acquire_lock
from schedule_export import build_rows, export_schedule_xlsx

logging.basicConfig(level=logging.INFO)

bot = Bot(settings.BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
storage = MemoryStorage()
dp = Dispatcher(storage=storage)


class BookingStates(StatesGroup):
    choosing_service = State()
    choosing_range = State()
    choosing_date = State()
    choosing_time = State()
    waiting_for_contact = State()


class GiftStates(StatesGroup):
    entering_recipient_name = State()
    choosing_service = State()
    choosing_validity = State()
    entering_valid_to = State()
    waiting_for_payment = State()


class RedeemStates(StatesGroup):
    entering_code = State()
    choosing_date = State()
    choosing_time = State()
    waiting_for_contact = State()


class ReviewStates(StatesGroup):
    waiting_for_text = State()


def main_menu_keyboard(user_id: Optional[int] = None, is_private: bool = True) -> ReplyKeyboardMarkup:
    keyboard = [
        [KeyboardButton(text="Записаться"), KeyboardButton(text="Прайс")],
        [KeyboardButton(text="Подарочный сертификат")],
        [KeyboardButton(text="У меня есть сертификат")],
    ]
    if is_private and user_id:
        try:
            upcoming = db.get_upcoming_bookings_for_user(user_id, datetime.now(settings.TZ))
            if upcoming:
                keyboard.append([KeyboardButton(text="Отменить запись")])
        except Exception:
            pass
    keyboard.append([KeyboardButton(text="Контакты"), KeyboardButton(text="Наш канал")])
    return ReplyKeyboardMarkup(keyboard=keyboard, resize_keyboard=True)


def in_master_chat(chat_id: int) -> bool:
    return chat_id in get_master_chat_ids()


def services_keyboard() -> InlineKeyboardMarkup:
    buttons = [
        [InlineKeyboardButton(text=f"{s['title']} - {s['price_text']}", callback_data=f"service:{s['id']}")]
        for s in db.list_services()
    ]
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def booking_range_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="На ближайшую неделю", callback_data="book_range:7"),
            ],
            [
                InlineKeyboardButton(text="На ближайший месяц", callback_data="book_range:30"),
            ],
        ]
    )

def gift_services_keyboard() -> InlineKeyboardMarkup:
    buttons = [
        [InlineKeyboardButton(text=f"{s['title']} - {s['price_text']}", callback_data=f"gift_service:{s['id']}")]
        for s in db.list_services()
    ]
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def add_months(d: date, months: int) -> date:
    month = d.month - 1 + months
    year = d.year + month // 12
    month = month % 12 + 1
    day = min(d.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def gift_validity_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="1 месяц", callback_data="gift_valid:1"),
                InlineKeyboardButton(text="2 месяца", callback_data="gift_valid:2"),
                InlineKeyboardButton(text="3 месяца", callback_data="gift_valid:3"),
            ],
            [InlineKeyboardButton(text="Ввести дату вручную", callback_data="gift_valid:custom")],
        ]
    )


def gift_payment_keyboard(gift_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Показать QR (СБП)", callback_data=f"gift_qr:{gift_id}")],
            [InlineKeyboardButton(text="Я оплатил(а)", callback_data=f"gift_paid:{gift_id}")],
        ]
    )


def safe_filename(name: str) -> str:
    name = re.sub(r"[^\w\s-]", "", name, flags=re.UNICODE)
    name = re.sub(r"\s+", "_", name).strip("_")
    return name[:40] or "certificate"


def is_admin(user_id: int) -> bool:
    if ADMIN_USER_IDS:
        return user_id in ADMIN_USER_IDS
    try:
        master_id = int(settings.MASTER_CHAT_ID or "0")
        return master_id > 0 and master_id == user_id
    except ValueError:
        return False


def get_master_chat_id() -> Optional[int]:
    """
    Returns master chat id as int or None if not set/invalid.
    """
    raw = db.get_bot_setting("master_chat_id") or settings.MASTER_CHAT_ID
    ids = parse_chat_ids(raw)
    return ids[0] if ids else None


def get_master_chat_ids() -> List[int]:
    """
    Returns a list of chat ids to notify (e.g. one group chat with master+owner).
    Supports values like:
      - "-1001234567890"
      - "-100123..., 123456789"
      - "-1001234567890 # comment"  (inline comments in .env)
    """
    raw = db.get_bot_setting("master_chat_id") or settings.MASTER_CHAT_ID
    return parse_chat_ids(raw)


def parse_chat_ids(raw: Optional[str]) -> List[int]:
    if not raw:
        return []
    raw = str(raw).strip()
    matches = re.findall(r"-?\d+", raw)
    ids: List[int] = []
    for m in matches:
        try:
            ids.append(int(m))
        except ValueError:
            continue
    # preserve order, remove duplicates
    unique: List[int] = []
    seen = set()
    for chat_id in ids:
        if chat_id in seen:
            continue
        seen.add(chat_id)
        unique.append(chat_id)
    return unique


async def safe_send_master(master_chat_id: int, text: str) -> tuple[bool, Optional[str]]:
    """
    Tries to send a message to master; returns True if sent, False otherwise.
    """
    try:
        await bot.send_message(master_chat_id, text)
        return True, None
    except Exception as exc:
        err = str(exc)
        logging.error("Failed to send message to master (chat_id=%s): %s", master_chat_id, err)
        return False, err


def generate_dates(days_ahead: int = 7) -> List[date]:
    today = datetime.now(settings.TZ).date()
    return [today + timedelta(days=i) for i in range(days_ahead)]


def generate_dates_between(start: date, end: date, limit_days: int = 120) -> List[date]:
    if end < start:
        return []
    dates: List[date] = []
    cur = start
    while cur <= end and len(dates) < limit_days:
        dates.append(cur)
        cur += timedelta(days=1)
    return dates


def dates_keyboard(days_ahead: int = 7) -> InlineKeyboardMarkup:
    buttons = []
    for d in generate_dates(days_ahead=days_ahead):
        buttons.append(
            [
                InlineKeyboardButton(
                    text=d.strftime("%a %d.%m"), callback_data=f"date:{d.isoformat()}"
                )
            ]
        )
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def dates_keyboard_between(start: date, end: date) -> InlineKeyboardMarkup:
    buttons = []
    for d in generate_dates_between(start, end):
        buttons.append(
            [
                InlineKeyboardButton(
                    text=d.strftime("%a %d.%m"), callback_data=f"redeem_date:{d.isoformat()}"
                )
            ]
        )
    if not buttons:
        buttons = [[InlineKeyboardButton(text="Нет доступных дат", callback_data="noop")]]
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def work_slot_times() -> List[time]:
    return [
        time(hour=h, minute=0)
        for h in range(
            settings.WORK_START_HOUR, settings.WORK_END_HOUR, settings.SLOT_STEP_HOURS
        )
    ]


def iso_to_local_time(iso_str: str) -> time:
    dt = datetime.fromisoformat(iso_str)
    if dt.tzinfo:
        dt = dt.astimezone(settings.TZ)
    return dt.time().replace(tzinfo=None)


def available_times_for_day(day: date) -> List[time]:
    taken_iso = db.get_taken_slots_for_day(day)
    taken = {iso_to_local_time(t) for t in taken_iso}
    free = [t for t in work_slot_times() if t not in taken]
    now = datetime.now(settings.TZ)
    if day == now.date():
        free = [t for t in free if datetime.combine(day, t, tzinfo=settings.TZ) > now]
    return free


def time_keyboard(day: date) -> InlineKeyboardMarkup:
    free_times = available_times_for_day(day)
    if not free_times:
        return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Нет свободных слотов", callback_data="noop")]])
    buttons = []
    row = []
    for t in free_times:
        row.append(
            InlineKeyboardButton(
                text=t.strftime("%H:%M"), callback_data=f"time:{t.strftime('%H:%M')}"
            )
        )
        if len(row) == 3:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def redeem_time_keyboard(day: date) -> InlineKeyboardMarkup:
    free_times = available_times_for_day(day)
    if not free_times:
        return InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="Нет свободных слотов", callback_data="noop")]]
        )
    buttons = []
    row = []
    for t in free_times:
        row.append(
            InlineKeyboardButton(
                text=t.strftime("%H:%M"), callback_data=f"redeem_time:{t.strftime('%H:%M')}"
            )
        )
        if len(row) == 3:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def format_booking_message(service_title: str, slot_dt: datetime) -> str:
    return (
        "Запись подтверждена.\n"
        f"Услуга: <b>{service_title}</b>\n"
        f"Дата и время: <b>{slot_dt.strftime('%d.%m %H:%M')}</b>\n"
        f"Мастер: имя мастера\n"
        f"Адрес: место\n"
        f"Если нужно перенести или отменить — ответьте на это сообщение."
    )


@dp.callback_query(F.data == "noop")
async def noop(callback: CallbackQuery):
    await callback.answer()


@dp.message(Command("myid"))
async def cmd_myid(message: Message):
    await message.answer(f"chat_id: {message.chat.id}\nuser_id: {message.from_user.id}")


@dp.message(Command("admin_status"))
async def cmd_admin_status(message: Message):
    await message.answer(
        "Проверка прав:\n"
        f"- ваш user_id: {message.from_user.id}\n"
        f"- ADMIN_USER_IDS (из .env): {settings.ADMIN_USER_IDS}\n"
        f"- распарсенные админы: {sorted(ADMIN_USER_IDS) if ADMIN_USER_IDS else []}\n"
        f"- is_admin: {is_admin(message.from_user.id)}\n"
        "Если поменяли .env — перезапустите бота (Ctrl+C, потом py bot.py)."
    )


@dp.message(Command("get_schedule_for_w"))
async def cmd_get_schedule_week(message: Message):
    if not in_master_chat(message.chat.id):
        return
    await send_schedule_xlsx(message, period="week")


@dp.message(Command("get_schedule_for_m"))
async def cmd_get_schedule_month(message: Message):
    if not in_master_chat(message.chat.id):
        return
    await send_schedule_xlsx(message, period="month")


async def send_schedule_xlsx(message: Message, period: str):
    now = datetime.now(settings.TZ)
    start_day = now.date()
    if period == "week":
        end_day = start_day + timedelta(days=6)
        title = "Расписание на неделю"
    else:
        end_day = start_day + timedelta(days=29)
        title = "Расписание на месяц"

    start_dt = datetime.combine(start_day, time(0, 0), tzinfo=settings.TZ)
    end_dt = datetime.combine(end_day, time(23, 59, 59), tzinfo=settings.TZ)

    bookings = db.get_bookings_between(start_dt, end_dt)
    rows = build_rows(bookings, settings.TZ)

    os.makedirs("generated/schedules", exist_ok=True)
    stamp = now.strftime("%Y%m%d_%H%M%S")
    out_path = os.path.join("generated", "schedules", f"schedule_{period}_{stamp}.xlsx")
    export_schedule_xlsx(
        rows,
        start_day,
        end_day,
        out_path,
        title=title,
        include_summary=(period == "month"),
    )

    await message.answer_document(
        document=FSInputFile(out_path),
        caption=f"{title}\nПериод: {start_day.strftime('%d.%m.%Y')} - {end_day.strftime('%d.%m.%Y')}",
    )


@dp.message(Command("set_master_here"))
async def cmd_set_master_here(message: Message):
    if not is_admin(message.from_user.id):
        await message.answer("Команда доступна только администратору. Настройте ADMIN_USER_IDS в .env.")
        return
    db.set_bot_setting("master_chat_id", str(message.chat.id))
    await message.answer(f"Готово. Уведомления мастеру будут приходить сюда.\nmaster_chat_id: {message.chat.id}")


@dp.message(Command("unset_master"))
async def cmd_unset_master(message: Message):
    if not is_admin(message.from_user.id):
        await message.answer("Команда доступна только администратору.")
        return
    db.delete_bot_setting("master_chat_id")
    await message.answer("Ок. Настройка master_chat_id удалена (бот будет использовать MASTER_CHAT_ID из .env).")


@dp.message(Command("master_status"))
async def cmd_master_status(message: Message):
    if not is_admin(message.from_user.id):
        await message.answer("Команда доступна только администратору.")
        return
    stored = db.get_bot_setting("master_chat_id")
    env_raw = settings.MASTER_CHAT_ID
    current_ids = get_master_chat_ids()
    await message.answer(
        "Настройка чата мастера:\n"
        f"- сохранено в базе: {stored}\n"
        f"- .env MASTER_CHAT_ID: {env_raw}\n"
        f"- используется сейчас: {current_ids}\n"
        "Назначить текущий чат: /set_master_here\n"
        "Тест отправки: /test_master_send"
    )


@dp.message(Command("test_master"))
async def cmd_test_master(message: Message):
    master_chat_ids = get_master_chat_ids()
    if not master_chat_ids:
        await message.answer("Чат мастера не задан. Укажите MASTER_CHAT_ID в .env или выполните /set_master_here.")
        return
    info = f"Настроенные MASTER_CHAT_ID: {master_chat_ids}\nТекущий chat_id: {message.chat.id}"
    if message.chat.id not in master_chat_ids:
        await message.answer(info + "\nЭта команда должна выполняться из чата мастера.")
        return
    today = datetime.now(settings.TZ).date()
    text = format_day_schedule(today)
    ok, err = await safe_send_master(message.chat.id, f"Тест уведомления мастеру:\n{text}")
    if ok:
        await message.answer("Тестовое уведомление отправлено в этот чат.")
    else:
        await message.answer(f"Не удалось отправить уведомление: {err}")


@dp.message(Command("test_master_send"))
async def cmd_test_master_send(message: Message):
    if not is_admin(message.from_user.id):
        await message.answer("Команда доступна только администратору.")
        return
    master_chat_ids = get_master_chat_ids()
    if not master_chat_ids:
        await message.answer("Чат мастера не задан. Укажите MASTER_CHAT_ID в .env или выполните /set_master_here.")
        return
    today = datetime.now(settings.TZ).date()
    text = format_day_schedule(today)
    results = []
    for chat_id in master_chat_ids:
        ok, err = await safe_send_master(chat_id, f"Тест уведомления мастеру:\n{text}")
        results.append((chat_id, ok, err))
    lines = ["Результат отправки:"]
    for chat_id, ok, err in results:
        lines.append(f"- {chat_id}: {'ok' if ok else f'fail ({err})'}")
    await message.answer("\n".join(lines))

@dp.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(
        "Привет! Я помогу записаться на массаж.\nВыберите действие:",
        reply_markup=main_menu_keyboard(message.from_user.id, message.chat.type == "private"),
    )


@dp.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(
        "Ок, отменил текущую запись.",
        reply_markup=main_menu_keyboard(message.from_user.id, message.chat.type == "private"),
    )


@dp.message(F.text == "Наш канал")
async def send_channel(message: Message):
    await message.answer(
        f"Новости и акции: {settings.CHANNEL_URL}",
        reply_markup=main_menu_keyboard(message.from_user.id, message.chat.type == "private"),
    )


@dp.message(F.text == "Контакты")
async def send_contacts(message: Message):
    await message.answer(
        settings.CONTACTS_TEXT,
        reply_markup=main_menu_keyboard(message.from_user.id, message.chat.type == "private"),
    )


@dp.message(F.text == "Прайс")
async def send_price(message: Message):
    lines = [f"- {s['title']} - {s['price_text']}" for s in db.list_services()]
    await message.answer(
        "Наши услуги:\n" + "\n".join(lines),
        reply_markup=main_menu_keyboard(message.from_user.id, message.chat.type == "private"),
    )


@dp.message(F.text == "Записаться")
async def start_booking(message: Message, state: FSMContext):
    await state.set_state(BookingStates.choosing_service)
    await message.answer("Выберите услугу:", reply_markup=services_keyboard())


@dp.message(F.text == "Подарочный сертификат")
async def start_gift(message: Message, state: FSMContext):
    await state.clear()
    await state.set_state(GiftStates.entering_recipient_name)
    await message.answer(
        "Подарочный сертификат.\nВведите имя получателя (как должно быть на сертификате):"
    )


@dp.message(F.text == "У меня есть сертификат")
async def start_redeem(message: Message, state: FSMContext):
    await state.clear()
    await state.set_state(RedeemStates.entering_code)
    await message.answer("Введите уникальный номер сертификата (например JM-12345678):")


@dp.message(F.text == "Отменить запись")
async def start_cancel_booking(message: Message):
    now = datetime.now(settings.TZ)
    upcoming = db.get_upcoming_bookings_for_user(message.from_user.id, now)
    if not upcoming:
        await message.answer(
            "У вас нет активных записей.",
            reply_markup=main_menu_keyboard(message.from_user.id, message.chat.type == "private"),
        )
        return

    def fmt(b: dict) -> str:
        dt = datetime.fromisoformat(b["slot_start"]).astimezone(settings.TZ)
        return f"{dt.strftime('%d.%m %H:%M')} — {b['service_title']} ({b['price_text']})"

    if len(upcoming) == 1:
        b = upcoming[0]
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="Отменить запись", callback_data=f"cancel_booking:{b['id']}")],
                [InlineKeyboardButton(text="Не отменять", callback_data="noop")],
            ]
        )
        await message.answer(f"Подтвердите отмену:\n{fmt(b)}", reply_markup=kb)
        return

    buttons = [[InlineKeyboardButton(text=fmt(b), callback_data=f"cancel_booking:{b['id']}")] for b in upcoming[:10]]
    buttons.append([InlineKeyboardButton(text="Закрыть", callback_data="noop")])
    await message.answer(
        "Выберите запись для отмены:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )


@dp.callback_query(F.data.startswith("cancel_booking:"))
async def cancel_booking_callback(callback: CallbackQuery):
    try:
        booking_id = int(callback.data.split(":", 1)[1])
    except Exception:
        await callback.answer("Не удалось прочитать запись", show_alert=True)
        return

    booking = db.get_booking_by_id(booking_id)
    if not booking:
        await callback.answer("Запись не найдена", show_alert=True)
        return
    if booking["user_id"] != callback.from_user.id:
        await callback.answer("Нет доступа", show_alert=True)
        return
    if booking["status"] == "canceled":
        await callback.answer("Уже отменено", show_alert=True)
        return

    slot_dt = datetime.fromisoformat(booking["slot_start"]).astimezone(settings.TZ)
    if slot_dt < datetime.now(settings.TZ):
        await callback.answer("Нельзя отменить прошедшую запись", show_alert=True)
        return

    ok = db.cancel_booking(booking_id, callback.from_user.id)
    if not ok:
        await callback.answer("Не удалось отменить", show_alert=True)
        return

    await callback.answer("Отменено")
    await callback.message.answer(
        "Запись отменена ✅\n"
        f"Дата и время: <b>{slot_dt.strftime('%d.%m %H:%M')}</b>\n"
        f"Услуга: <b>{booking['service_title']}</b>",
        reply_markup=main_menu_keyboard(callback.from_user.id, callback.message.chat.type == "private"),
    )

    await notify_master_cancellation(booking, slot_dt)


async def notify_master_cancellation(booking: dict, slot_dt: datetime):
    master_chat_ids = get_master_chat_ids()
    if not master_chat_ids:
        return
    gift = f"\nСертификат: {booking['gift_code']}" if booking.get("gift_code") else ""
    text = (
        "Отмена записи ❌\n"
        f"Время: {slot_dt.strftime('%d.%m %H:%M')}\n"
        f"Услуга: {booking['service_title']} ({booking['price_text']})\n"
        f"Клиент: {booking.get('full_name')}\n"
        f"Телефон: {booking.get('phone')}{gift}\n"
        f"ID записи: {booking.get('id')}"
    )
    for chat_id in master_chat_ids:
        await safe_send_master(chat_id, text)


@dp.callback_query(F.data.startswith("service:"))
async def pick_service(callback: CallbackQuery, state: FSMContext):
    if not await state.get_state():
        await state.set_state(BookingStates.choosing_service)
    service_id = int(callback.data.split(":")[1])
    service = db.get_service(service_id)
    if not service:
        await callback.answer("Не удалось найти услугу", show_alert=True)
        return
    await state.update_data(service_id=service_id)
    await state.set_state(BookingStates.choosing_range)
    await callback.message.edit_text(
        f"Отлично, вы выбрали: {service['title']} ({service['price_text']}).\nНа какой период показать даты?",
        reply_markup=booking_range_keyboard(),
    )


@dp.callback_query(BookingStates.choosing_range, F.data.startswith("book_range:"))
async def pick_booking_range(callback: CallbackQuery, state: FSMContext):
    try:
        days_ahead = int(callback.data.split(":", 1)[1])
    except Exception:
        await callback.answer("Не удалось выбрать период", show_alert=True)
        return
    data = await state.get_data()
    service = db.get_service(int(data.get("service_id") or 0))
    if not service:
        await callback.answer("Сначала выберите услугу", show_alert=True)
        return
    await state.update_data(days_ahead=days_ahead)
    await state.set_state(BookingStates.choosing_date)
    await callback.message.edit_text(
        f"Услуга: {service['title']} ({service['price_text']}).\nВыберите дату:",
        reply_markup=dates_keyboard(days_ahead=days_ahead),
    )
    await callback.answer()


@dp.message(GiftStates.entering_recipient_name)
async def gift_recipient_name(message: Message, state: FSMContext):
    name = (message.text or "").strip()
    if len(name) < 2:
        await message.answer("Введите, пожалуйста, имя получателя (минимум 2 символа).")
        return
    await state.update_data(gift_recipient_name=name)
    await state.set_state(GiftStates.choosing_service)
    await message.answer("Выберите вид массажа для сертификата:", reply_markup=gift_services_keyboard())


@dp.message(RedeemStates.entering_code)
async def redeem_enter_code(message: Message, state: FSMContext):
    code = (message.text or "").strip().upper()
    if not code:
        await message.answer("Введите номер сертификата.")
        return
    gift = db.get_gift_by_code(code)
    if not gift:
        await message.answer("Сертификат не найден. Проверьте номер и попробуйте снова.")
        return
    if gift["status"] == "redeemed":
        await message.answer("Этот сертификат уже использован.")
        return
    if gift["status"] not in {"paid", "sent"}:
        await message.answer("Этот сертификат ещё не активирован. Если вы покупатель — завершите оплату.")
        return

    valid_from = date.fromisoformat(gift["valid_from"])
    valid_to = date.fromisoformat(gift["valid_to"])
    today = datetime.now(settings.TZ).date()
    start = max(today, valid_from)
    end = valid_to
    if end < start:
        await message.answer(
            f"Сертификат просрочен.\nСрок действия: {valid_from.strftime('%d.%m.%Y')} - {valid_to.strftime('%d.%m.%Y')}"
        )
        await state.clear()
        return

    service = db.get_service(gift["service_id"])
    await state.update_data(redeem_code=gift["code"], redeem_gift_id=gift["id"], redeem_service_id=gift["service_id"])
    await state.set_state(RedeemStates.choosing_date)
    await message.answer(
        "Сертификат найден ✅\n"
        f"Услуга: <b>{service['title']}</b>\n"
        f"Срок действия: <b>{valid_from.strftime('%d.%m.%Y')} - {valid_to.strftime('%d.%m.%Y')}</b>\n"
        "Выберите дату записи (только в пределах срока сертификата):",
        reply_markup=dates_keyboard_between(start, end),
    )


@dp.callback_query(F.data.startswith("gift_service:"))
async def gift_pick_service(callback: CallbackQuery, state: FSMContext):
    service_id = int(callback.data.split(":", 1)[1])
    service = db.get_service(service_id)
    if not service:
        await callback.answer("Не удалось найти услугу", show_alert=True)
        return
    await state.update_data(gift_service_id=service_id)
    await state.set_state(GiftStates.choosing_validity)
    await callback.message.edit_text(
        f"Услуга: {service['title']} ({service['price_text']})\nВыберите срок действия сертификата:",
        reply_markup=gift_validity_keyboard(),
    )
    await callback.answer()


@dp.callback_query(GiftStates.choosing_validity, F.data.startswith("gift_valid:"))
async def gift_pick_validity(callback: CallbackQuery, state: FSMContext):
    kind = callback.data.split(":", 1)[1]
    today = datetime.now(settings.TZ).date()
    if kind == "custom":
        await state.set_state(GiftStates.entering_valid_to)
        await callback.message.answer("Введите дату окончания в формате ДД.ММ.ГГГГ (например 18.12.2025):")
        await callback.answer()
        return
    months = int(kind)
    valid_to = add_months(today, months)
    await state.update_data(gift_valid_from=today.isoformat(), gift_valid_to=valid_to.isoformat())
    await callback.answer()
    await gift_prepare_payment(callback.message, state)


@dp.message(GiftStates.entering_valid_to)
async def gift_custom_valid_to(message: Message, state: FSMContext):
    raw = (message.text or "").strip()
    try:
        valid_to = datetime.strptime(raw, "%d.%m.%Y").date()
    except Exception:
        await message.answer("Не понял дату. Введите в формате ДД.ММ.ГГГГ (например 18.12.2025).")
        return
    today = datetime.now(settings.TZ).date()
    if valid_to <= today:
        await message.answer("Дата окончания должна быть позже сегодняшнего дня. Попробуйте снова.")
        return
    await state.update_data(gift_valid_from=today.isoformat(), gift_valid_to=valid_to.isoformat())
    await gift_prepare_payment(message, state)


async def gift_prepare_payment(message: Message, state: FSMContext):
    data = await state.get_data()
    recipient_name = data.get("gift_recipient_name")
    service_id = int(data.get("gift_service_id") or 0)
    valid_from = date.fromisoformat(data.get("gift_valid_from"))
    valid_to = date.fromisoformat(data.get("gift_valid_to"))
    service = db.get_service(service_id)
    if not recipient_name or not service:
        await message.answer("Не хватает данных для сертификата. Начните заново: Подарочный сертификат")
        await state.clear()
        return

    gift_id = db.create_gift_certificate(
        buyer_user_id=message.from_user.id,
        buyer_username=message.from_user.username,
        buyer_full_name=message.from_user.full_name,
        recipient_name=recipient_name,
        service_id=service_id,
        valid_from=valid_from,
        valid_to=valid_to,
    )
    await state.update_data(gift_id=gift_id)
    await state.set_state(GiftStates.waiting_for_payment)

    summary = (
        "Сертификат почти готов.\n\n"
        f"Получатель: <b>{recipient_name}</b>\n"
        f"Услуга: <b>{service['title']}</b>\n"
        f"Срок действия: <b>{valid_from.strftime('%d.%m.%Y')} - {valid_to.strftime('%d.%m.%Y')}</b>\n"
        f"Стоимость: <b>{service['price_text']}</b>\n\n"
        "Оплата (заглушка): покажу QR и кнопка подтверждения."
    )
    await message.answer(summary, reply_markup=gift_payment_keyboard(gift_id))


@dp.callback_query(F.data.startswith("gift_qr:"))
async def gift_show_qr(callback: CallbackQuery):
    gift_id = int(callback.data.split(":", 1)[1])
    if os.path.exists(settings.SBP_QR_PATH):
        await callback.message.answer_photo(
            photo=FSInputFile(settings.SBP_QR_PATH),
            caption="Оплата по СБП (заглушка). После оплаты нажмите «Я оплатил(а)».",
        )
    else:
        await callback.message.answer(
            "QR-код СБП пока не загружен.\n"
            "Для теста нажмите «Я оплатил(а)» — бот пришлет сертификат."
        )
    await callback.answer()


@dp.callback_query(F.data.startswith("gift_paid:"))
async def gift_mark_paid(callback: CallbackQuery):
    gift_id = int(callback.data.split(":", 1)[1])
    gift = db.get_gift_certificate(gift_id)
    if not gift:
        await callback.answer("Сертификат не найден", show_alert=True)
        return
    if gift["buyer_user_id"] != callback.from_user.id and not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return

    if gift["status"] in {"paid", "sent"}:
        await callback.answer("Уже оплачено", show_alert=True)
    else:
        db.mark_gift_paid(gift_id)
        await callback.answer("Оплата отмечена")

    await send_gift_certificate(callback.message, gift_id)


@dp.callback_query(F.data.startswith("review:"))
async def start_review(callback: CallbackQuery, state: FSMContext):
    try:
        booking_id = int(callback.data.split(":", 1)[1])
    except Exception:
        await callback.answer("Не удалось открыть отзыв", show_alert=True)
        return
    booking = db.get_booking_by_id(booking_id)
    if not booking:
        await callback.answer("Запись не найдена", show_alert=True)
        return
    if booking["user_id"] != callback.from_user.id:
        await callback.answer("Нет доступа", show_alert=True)
        return
    if booking.get("review_at"):
        await callback.answer("Отзыв уже отправлен", show_alert=True)
        return
    slot_dt = datetime.fromisoformat(booking["slot_start"]).astimezone(settings.TZ)
    await state.clear()
    await state.set_state(ReviewStates.waiting_for_text)
    await state.update_data(review_booking_id=booking_id)
    await callback.message.answer(
        "Напишите отзыв одним сообщением.\n"
        f"Запись: <b>{slot_dt.strftime('%d.%m %H:%M')}</b>, <b>{booking['service_title']}</b>\n"
        "Для отмены: /cancel",
    )
    await callback.answer()


@dp.message(ReviewStates.waiting_for_text)
async def submit_review(message: Message, state: FSMContext):
    text = (message.text or "").strip()
    if not text or len(text) < 3:
        await message.answer("Введите, пожалуйста, текст отзыва (минимум 3 символа).")
        return
    if len(text) > 1500:
        await message.answer("Отзыв слишком длинный. Пожалуйста, сократите до 1500 символов.")
        return
    data = await state.get_data()
    booking_id = int(data.get("review_booking_id") or 0)
    booking = db.get_booking_by_id(booking_id)
    if not booking or booking["user_id"] != message.from_user.id:
        await message.answer(
            "Не удалось привязать отзыв к записи. Попробуйте позже.",
            reply_markup=main_menu_keyboard(message.from_user.id, message.chat.type == "private"),
        )
        await state.clear()
        return
    ok = db.save_review(booking_id, message.from_user.id, text)
    if not ok:
        await message.answer(
            "Отзыв уже был отправлен или запись недоступна.",
            reply_markup=main_menu_keyboard(message.from_user.id, message.chat.type == "private"),
        )
        await state.clear()
        return

    slot_dt = datetime.fromisoformat(booking["slot_start"]).astimezone(settings.TZ)
    await message.answer(
        "Спасибо! Отзыв отправлен ✅",
        reply_markup=main_menu_keyboard(message.from_user.id, message.chat.type == "private"),
    )
    await state.clear()

    await forward_review_to_master(booking, slot_dt, message, text)


async def forward_review_to_master(booking: dict, slot_dt: datetime, message: Message, review_text: str):
    master_chat_ids = get_master_chat_ids()
    if not master_chat_ids:
        return
    user_ref = f"@{message.from_user.username}" if message.from_user.username else str(message.from_user.id)
    text = (
        "Новый отзыв ⭐\n"
        f"Запись: {slot_dt.strftime('%d.%m %H:%M')} — {booking['service_title']}\n"
        f"Клиент: {message.from_user.full_name} ({user_ref})\n"
        f"Телефон: {booking.get('phone')}\n"
        "Отзыв:\n"
        f"{review_text}\n"
        f"ID записи: {booking['id']}"
    )
    for chat_id in master_chat_ids:
        await safe_send_master(chat_id, text)

async def send_gift_certificate(message: Message, gift_id: int):
    gift = db.get_gift_certificate(gift_id)
    if not gift:
        return
    if not gift.get("code"):
        db.ensure_gift_code(gift_id)
        gift = db.get_gift_certificate(gift_id) or gift
    service = db.get_service(gift["service_id"])
    valid_from = date.fromisoformat(gift["valid_from"])
    valid_to = date.fromisoformat(gift["valid_to"])
    payload = CertificateText(
        service_title=service["title"],
        recipient_name=gift["recipient_name"],
        valid_from=valid_from,
        valid_to=valid_to,
    )

    os.makedirs(settings.CERT_OUTPUT_DIR, exist_ok=True)
    out_name = f"gift_{gift_id}_{safe_filename(gift['recipient_name'])}.jpg"
    out_path = os.path.join(settings.CERT_OUTPUT_DIR, out_name)
    render_certificate(
        template_path=settings.CERT_TEMPLATE_PATH,
        out_path=out_path,
        payload=payload,
        font_path=(settings.CERT_FONT_PATH or None),
        bold_font_path=(getattr(settings, "CERT_FONT_BOLD_PATH", "") or None),
        layout=CertificateLayout(
            service_y=float(settings.CERT_SERVICE_Y),
            name_y=float(settings.CERT_NAME_Y),
            dates_y=float(settings.CERT_DATES_Y),
            date_start_x=float(settings.CERT_DATE_START_X),
            date_end_x=float(settings.CERT_DATE_END_X),
            service_font_size=float(settings.CERT_SERVICE_FONT_SIZE),
            name_font_size=float(settings.CERT_NAME_FONT_SIZE),
            dates_font_size=float(settings.CERT_DATES_FONT_SIZE),
            clear_service=parse_bool(settings.CERT_CLEAR_SERVICE),
            clear_name=parse_bool(settings.CERT_CLEAR_NAME),
            clear_padding_px=int(settings.CERT_CLEAR_PADDING_PX),
            align_end_date=parse_bool(settings.CERT_ALIGN_END_DATE, default=True),
        ),
    )

    caption = (
        "Ваш подарочный сертификат готов.\n"
        f"Получатель: {gift['recipient_name']}\n"
        f"Услуга: {service['title']}\n"
        f"Срок: {valid_from.strftime('%d.%m.%Y')} - {valid_to.strftime('%d.%m.%Y')}\n"
        f"Номер сертификата: {gift['code']}"
    )
    await message.answer_photo(photo=FSInputFile(out_path), caption=caption)
    await message.answer(f"Номер сертификата: <b>{gift['code']}</b>\nСохраните его и передайте получателю.")
    db.mark_gift_sent(gift_id)

    await notify_master_gift(gift_id, out_path)


async def notify_master_gift(gift_id: int, cert_path: str):
    master_chat_ids = get_master_chat_ids()
    if not master_chat_ids:
        return
    gift = db.get_gift_certificate(gift_id)
    if not gift:
        return
    service = db.get_service(gift["service_id"])
    text = (
        f"Подарочный сертификат #{gift_id}\n"
        f"Номер: {gift.get('code')}\n"
        f"Получатель: {gift['recipient_name']}\n"
        f"Услуга: {service['title']} ({service['price_text']})\n"
        f"Срок: {gift['valid_from']} - {gift['valid_to']}\n"
        f"Покупатель: {gift.get('buyer_full_name') or gift.get('buyer_username')}"
    )
    for chat_id in master_chat_ids:
        ok, _ = await safe_send_master(chat_id, text)
        if ok and os.path.exists(cert_path):
            try:
                await bot.send_photo(chat_id, photo=FSInputFile(cert_path), caption="Сертификат (копия)")
            except Exception as exc:
                logging.error("Failed to send certificate image to master (chat_id=%s): %s", chat_id, exc)


@dp.callback_query(F.data.startswith("date:"))
async def pick_date(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    if not data.get("service_id"):
        await callback.answer("Сначала выберите услугу", show_alert=True)
        return
    day = date.fromisoformat(callback.data.split(":")[1])
    await state.update_data(day=day.isoformat())
    kb = time_keyboard(day)
    await state.set_state(BookingStates.choosing_time)
    await callback.message.edit_text(
        f"Дата: {day.strftime('%d.%m')}\nВыберите время:",
        reply_markup=kb,
    )


@dp.callback_query(F.data.startswith("redeem_date:"))
async def redeem_pick_date(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    if not data.get("redeem_gift_id") or not data.get("redeem_code"):
        await callback.answer("Сначала введите номер сертификата", show_alert=True)
        return
    chosen = date.fromisoformat(callback.data.split(":", 1)[1])
    gift = db.get_gift_by_code(data["redeem_code"])
    if not gift or gift["status"] == "redeemed":
        await callback.answer("Сертификат недоступен", show_alert=True)
        await state.clear()
        return
    valid_from = date.fromisoformat(gift["valid_from"])
    valid_to = date.fromisoformat(gift["valid_to"])
    if chosen < valid_from or chosen > valid_to:
        await callback.answer("Дата вне срока действия сертификата", show_alert=True)
        return
    await state.update_data(redeem_day=chosen.isoformat())
    await state.set_state(RedeemStates.choosing_time)
    await callback.message.edit_text(
        f"Дата: {chosen.strftime('%d.%m')}\nВыберите время:",
        reply_markup=redeem_time_keyboard(chosen),
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("time:"))
async def pick_time(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    if not data.get("service_id") or not data.get("day"):
        await callback.answer("Сначала выберите услугу и дату", show_alert=True)
        return
    day = date.fromisoformat(data["day"])
    try:
        time_str = callback.data.split(":", 1)[1]
        selected_time = datetime.strptime(time_str, "%H:%M").time()
    except Exception:
        await callback.answer("Не удалось прочитать время, выберите слот еще раз", show_alert=True)
        return
    if selected_time not in available_times_for_day(day):
        await callback.answer("Слот уже занят, выберите другой", show_alert=True)
        return
    slot_dt = datetime.combine(day, selected_time, tzinfo=settings.TZ)
    await state.update_data(slot_dt=slot_dt.isoformat())
    await state.set_state(BookingStates.waiting_for_contact)
    contact_kb = ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="Отправить телефон", request_contact=True)]],
        resize_keyboard=True,
    )
    await callback.message.answer(
        "Отправьте, пожалуйста, номер телефона для подтверждения.",
        reply_markup=contact_kb,
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("redeem_time:"))
async def redeem_pick_time(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    if not data.get("redeem_day") or not data.get("redeem_code") or not data.get("redeem_service_id"):
        await callback.answer("Сначала выберите дату", show_alert=True)
        return
    day = date.fromisoformat(data["redeem_day"])
    try:
        time_str = callback.data.split(":", 1)[1]
        selected_time = datetime.strptime(time_str, "%H:%M").time()
    except Exception:
        await callback.answer("Не удалось прочитать время", show_alert=True)
        return
    if selected_time not in available_times_for_day(day):
        await callback.answer("Слот уже занят, выберите другой", show_alert=True)
        return
    slot_dt = datetime.combine(day, selected_time, tzinfo=settings.TZ)
    await state.update_data(redeem_slot_dt=slot_dt.isoformat())
    await state.set_state(RedeemStates.waiting_for_contact)
    contact_kb = ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="Отправить телефон", request_contact=True)]],
        resize_keyboard=True,
    )
    await callback.message.answer(
        "Отправьте, пожалуйста, номер телефона для записи по сертификату.",
        reply_markup=contact_kb,
    )
    await callback.answer()


@dp.message(BookingStates.waiting_for_contact, F.contact)
async def got_contact(message: Message, state: FSMContext):
    phone = message.contact.phone_number
    await finalize_booking(message, state, phone)


@dp.message(BookingStates.waiting_for_contact)
async def got_phone_text(message: Message, state: FSMContext):
    phone = message.text.strip()
    await finalize_booking(message, state, phone)


@dp.message(RedeemStates.waiting_for_contact, F.contact)
async def redeem_got_contact(message: Message, state: FSMContext):
    phone = message.contact.phone_number
    await finalize_redeem_booking(message, state, phone)


@dp.message(RedeemStates.waiting_for_contact)
async def redeem_got_phone_text(message: Message, state: FSMContext):
    phone = (message.text or "").strip()
    await finalize_redeem_booking(message, state, phone)


async def finalize_redeem_booking(message: Message, state: FSMContext, phone: str):
    data = await state.get_data()
    code = data.get("redeem_code")
    slot_dt = datetime.fromisoformat(data.get("redeem_slot_dt"))
    gift_id = int(data.get("redeem_gift_id"))
    service_id = int(data.get("redeem_service_id"))

    gift = db.get_gift_by_code(code)
    if not gift or gift["status"] == "redeemed":
        await message.answer(
            "Сертификат недоступен или уже использован.",
            reply_markup=main_menu_keyboard(message.from_user.id, message.chat.type == "private"),
        )
        await state.clear()
        return
    valid_from = date.fromisoformat(gift["valid_from"])
    valid_to = date.fromisoformat(gift["valid_to"])
    local_day = slot_dt.astimezone(settings.TZ).date() if slot_dt.tzinfo else slot_dt.date()
    if local_day < valid_from or local_day > valid_to:
        await message.answer(
            "Дата записи вне срока действия сертификата. Выберите дату в пределах срока.",
            reply_markup=main_menu_keyboard(message.from_user.id, message.chat.type == "private"),
        )
        await state.clear()
        return
    if db.slot_taken(slot_dt.isoformat()):
        await message.answer(
            "Упс, этот слот только что заняли. Выберите другой.",
            reply_markup=main_menu_keyboard(message.from_user.id, message.chat.type == "private"),
        )
        await state.clear()
        return

    booking_id = db.create_booking(
        user_id=message.from_user.id,
        username=message.from_user.username,
        full_name=message.from_user.full_name,
        phone=phone,
        service_id=service_id,
        slot_iso=slot_dt.isoformat(),
        gift_id=gift_id,
        gift_code=code,
        note=f"Запись по сертификату {code}",
    )
    redeemed = db.redeem_gift_certificate(gift_id, message.from_user.id, booking_id)
    service = db.get_service(service_id)
    await state.clear()

    if not redeemed:
        await message.answer(
            "Не удалось активировать сертификат (возможно, его уже использовали).",
            reply_markup=main_menu_keyboard(message.from_user.id, message.chat.type == "private"),
        )
        return

    await message.answer(
        "Запись по сертификату подтверждена ✅\n"
        f"Сертификат: <b>{code}</b>\n"
        f"Услуга: <b>{service['title']}</b>\n"
        f"Дата и время: <b>{slot_dt.astimezone(settings.TZ).strftime('%d.%m %H:%M')}</b>\n"
        "Мастер: имя мастера\n"
        "Адрес: место",
        reply_markup=main_menu_keyboard(message.from_user.id, message.chat.type == "private"),
    )
    await notify_master_new_booking(booking_id, f"{service['title']} (сертификат {code})", slot_dt, message, phone)


async def finalize_booking(message: Message, state: FSMContext, phone: str):
    data = await state.get_data()
    service = db.get_service(int(data["service_id"]))
    slot_dt = datetime.fromisoformat(data["slot_dt"])
    if db.slot_taken(slot_dt.isoformat()):
        await message.answer(
            "Упс, этот слот только что заняли. Выберите другой.",
            reply_markup=main_menu_keyboard(message.from_user.id, message.chat.type == "private"),
        )
        await state.clear()
        return
    booking_id = db.create_booking(
        user_id=message.from_user.id,
        username=message.from_user.username,
        full_name=message.from_user.full_name,
        phone=phone,
        service_id=service["id"],
        slot_iso=slot_dt.isoformat(),
    )
    await state.clear()
    await message.answer(
        format_booking_message(service["title"], slot_dt),
        reply_markup=main_menu_keyboard(message.from_user.id, message.chat.type == "private"),
    )
    await notify_master_new_booking(booking_id, service["title"], slot_dt, message, phone)


async def notify_master_new_booking(
    booking_id: int, service_title: str, slot_dt: datetime, message: Message, phone: str
):
    master_chat_ids = get_master_chat_ids()
    if not master_chat_ids:
        return
    text = (
        f"Новая запись #{booking_id}\n"
        f"Услуга: {service_title}\n"
        f"Время: {slot_dt.strftime('%d.%m %H:%M')}\n"
        f"Клиент: {message.from_user.full_name or message.from_user.username}\n"
        f"Телефон: {phone}"
    )
    for chat_id in master_chat_ids:
        await safe_send_master(chat_id, text)


async def reminder_loop():
    while True:
        try:
            await process_reminders()
        except Exception as exc:
            logging.exception("Reminder loop error: %s", exc)
        await asyncio.sleep(60)


async def process_reminders():
    now = datetime.now(settings.TZ)
    await client_day_before_reminders(now)
    await client_morning_reminders(now)
    await review_prompts(now)
    await master_evening_summary(now)
    await master_morning_summary(now)


async def client_day_before_reminders(now: datetime):
    target_date = now.date() + timedelta(days=1)
    send_time = datetime.combine(target_date - timedelta(days=1), settings.CLIENT_DAY_BEFORE_TIME, tzinfo=settings.TZ)
    if now < send_time:
        return
    for booking in db.get_bookings_for_day(target_date):
        if booking["client_day_notified"]:
            continue
        slot_dt = datetime.fromisoformat(booking["slot_start"]).astimezone(settings.TZ)
        await bot.send_message(
            booking["user_id"],
            f"Напоминание: завтра в {slot_dt.strftime('%H:%M')} у вас массаж ({db.get_service(booking['service_id'])['title']}).\nАдрес: место",
        )
        db.mark_notified(booking["id"], "client_day_notified")


async def client_morning_reminders(now: datetime):
    target_date = now.date()
    send_time = datetime.combine(target_date, settings.CLIENT_MORNING_TIME, tzinfo=settings.TZ)
    if now < send_time:
        return
    for booking in db.get_bookings_for_day(target_date):
        if booking["client_morning_notified"]:
            continue
        slot_dt = datetime.fromisoformat(booking["slot_start"]).astimezone(settings.TZ)
        await bot.send_message(
            booking["user_id"],
            f"Доброе утро! Сегодня в {slot_dt.strftime('%H:%M')} ждем вас на массаж ({db.get_service(booking['service_id'])['title']}).\nАдрес: место",
        )
        db.mark_notified(booking["id"], "client_morning_notified")


async def review_prompts(now: datetime):
    for day_offset in range(-1, 2):
        day = now.date() + timedelta(days=day_offset)
        for booking in db.get_bookings_for_day(day):
            if booking["review_prompt_sent"]:
                continue
            slot_dt = datetime.fromisoformat(booking["slot_start"]).astimezone(settings.TZ)
            end_dt = slot_dt + timedelta(minutes=settings.SLOT_DURATION_MINUTES + settings.REVIEW_DELAY_MINUTES_AFTER_END)
            if now >= end_dt:
                await bot.send_message(
                    booking["user_id"],
                    "Спасибо, что пришли! Хотите оставить отзыв? Нажмите кнопку и напишите текст — я передам его администратору.",
                    reply_markup=InlineKeyboardMarkup(
                        inline_keyboard=[[InlineKeyboardButton(text="Оставить отзыв", callback_data=f"review:{booking['id']}")]]
                    ),
                )
                db.mark_notified(booking["id"], "review_prompt_sent")


def format_day_schedule(day: date) -> str:
    bookings = db.get_bookings_for_day(day)
    if not bookings:
        return f"{day.strftime('%d.%m')}: свободно"
    lines = [f"График на {day.strftime('%d.%m')}:"]
    for b in bookings:
        slot_dt = datetime.fromisoformat(b["slot_start"]).astimezone(settings.TZ)
        service = db.get_service(b["service_id"])
        lines.append(
            f"{slot_dt.strftime('%H:%M')} — {service['title']} — {b['full_name']} ({b['phone']})"
        )
    return "\n".join(lines)


async def master_evening_summary(now: datetime):
    master_chat_ids = get_master_chat_ids()
    if not master_chat_ids:
        return
    tomorrow = now.date() + timedelta(days=1)
    send_time = datetime.combine(now.date(), settings.MASTER_EVENING_TIME, tzinfo=settings.TZ)
    if now < send_time:
        return
    notif = db.get_daily_notification(tomorrow)
    if notif["evening_sent"]:
        return
    text = format_day_schedule(tomorrow)
    results = []
    for chat_id in master_chat_ids:
        results.append(await safe_send_master(chat_id, f"Напоминание (вечер):\n{text}"))
    if any(ok for ok, _ in results):
        db.set_daily_notification(tomorrow, "evening_sent")


async def master_morning_summary(now: datetime):
    master_chat_ids = get_master_chat_ids()
    if not master_chat_ids:
        return
    today = now.date()
    send_time = datetime.combine(today, settings.MASTER_MORNING_TIME, tzinfo=settings.TZ)
    if now < send_time:
        return
    notif = db.get_daily_notification(today)
    if notif["morning_sent"]:
        return
    text = format_day_schedule(today)
    results = []
    for chat_id in master_chat_ids:
        results.append(await safe_send_master(chat_id, f"Напоминание (утро):\n{text}"))
    if any(ok for ok, _ in results):
        db.set_daily_notification(today, "morning_sent")


async def on_startup():
    db.init_db()
    db.seed_services()
    asyncio.create_task(reminder_loop())
    logging.info("Bot started")


def main():
    dp.startup.register(on_startup)
    try:
        acquire_lock(".bot.lock")
    except InstanceLockError as exc:
        logging.error(str(exc))
        return
    dp.run_polling(bot)


if __name__ == "__main__":
    main()
