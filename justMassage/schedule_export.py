import os
import re
from dataclasses import dataclass
from datetime import date, datetime
from typing import Iterable, List, Optional

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font


@dataclass(frozen=True)
class ScheduleRow:
    dt: datetime
    service: str
    price: str
    client: str
    phone: str
    gift_code: Optional[str] = None


def parse_price_rub(price_text: str) -> Optional[int]:
    """
    Extracts an integer RUB amount from strings like:
      - "2000 р."
      - "от 1000 р."
    Returns None if no digits found.
    """
    if not price_text:
        return None
    m = re.search(r"\d+", str(price_text).replace(" ", ""))
    if not m:
        return None
    try:
        return int(m.group(0))
    except ValueError:
        return None


def build_rows(bookings: List[dict], tz) -> List[ScheduleRow]:
    rows: List[ScheduleRow] = []
    for b in bookings:
        dt = datetime.fromisoformat(b["slot_start"])
        if dt.tzinfo:
            dt = dt.astimezone(tz)
        rows.append(
            ScheduleRow(
                dt=dt,
                service=b.get("service_title") or "",
                price=b.get("price_text") or "",
                client=b.get("full_name") or (b.get("username") or ""),
                phone=b.get("phone") or "",
                gift_code=b.get("gift_code") or None,
            )
        )
    return rows


def export_schedule_xlsx(
    rows: List[ScheduleRow],
    start_day: date,
    end_day: date,
    out_path: str,
    title: str = "Schedule",
    include_summary: bool = False,
) -> str:
    wb = Workbook()
    ws = wb.active
    ws.title = "Расписание"

    header = [
        "Дата",
        "Время",
        "Услуга",
        "Цена",
        "Клиент",
        "Телефон",
        "Сертификат",
    ]
    ws.append([title])
    ws.append([f"Период: {start_day.strftime('%d.%m.%Y')} - {end_day.strftime('%d.%m.%Y')}"])
    ws.append([])
    ws.append(header)

    bold = Font(bold=True)
    ws["A1"].font = Font(bold=True, size=14)
    ws["A4"].font = bold
    for col in range(1, len(header) + 1):
        ws.cell(row=4, column=col).font = bold
        ws.cell(row=4, column=col).alignment = Alignment(horizontal="center", vertical="center")

    for row in rows:
        ws.append(
            [
                row.dt.strftime("%d.%m.%Y"),
                row.dt.strftime("%H:%M"),
                row.service,
                row.price,
                row.client,
                row.phone,
                row.gift_code or "",
            ]
        )

    # Freeze header
    ws.freeze_panes = "A5"

    # Column widths
    widths = {
        "A": 12,
        "B": 8,
        "C": 32,
        "D": 12,
        "E": 26,
        "F": 16,
        "G": 14,
    }
    for col, w in widths.items():
        ws.column_dimensions[col].width = w

    # Wrap long text
    for r in range(5, ws.max_row + 1):
        ws.cell(row=r, column=3).alignment = Alignment(wrap_text=True, vertical="top")
        ws.cell(row=r, column=5).alignment = Alignment(wrap_text=True, vertical="top")

    if include_summary:
        _add_summary_sheet(wb, rows, start_day, end_day)

    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
    wb.save(out_path)
    return out_path


def _add_summary_sheet(wb: Workbook, rows: List[ScheduleRow], start_day: date, end_day: date):
    ws = wb.create_sheet("Итоги")
    ws.append(["Итоги по услугам"])
    ws.append([f"Период: {start_day.strftime('%d.%m.%Y')} - {end_day.strftime('%d.%m.%Y')}"])
    ws.append([])
    header = ["Услуга", "Записей", "Выручка (руб)", "Сертификаты (шт)"]
    ws.append(header)

    bold = Font(bold=True)
    ws["A1"].font = Font(bold=True, size=14)
    for col in range(1, len(header) + 1):
        ws.cell(row=4, column=col).font = bold
        ws.cell(row=4, column=col).alignment = Alignment(horizontal="center", vertical="center")

    by_service: dict[str, dict] = {}
    total_count = 0
    total_revenue = 0
    total_gifts = 0

    for r in rows:
        key = r.service or "—"
        item = by_service.setdefault(key, {"count": 0, "revenue": 0, "gifts": 0})
        item["count"] += 1
        total_count += 1

        if r.gift_code:
            item["gifts"] += 1
            total_gifts += 1

        price = parse_price_rub(r.price)
        if price is not None:
            item["revenue"] += price
            total_revenue += price

    for service, item in sorted(by_service.items(), key=lambda x: (-x[1]["count"], x[0])):
        ws.append([service, item["count"], item["revenue"], item["gifts"]])

    ws.append([])
    ws.append(["ИТОГО", total_count, total_revenue, total_gifts])
    ws.cell(row=ws.max_row, column=1).font = bold
    ws.cell(row=ws.max_row, column=2).font = bold
    ws.cell(row=ws.max_row, column=3).font = bold
    ws.cell(row=ws.max_row, column=4).font = bold

    ws.column_dimensions["A"].width = 34
    ws.column_dimensions["B"].width = 10
    ws.column_dimensions["C"].width = 16
    ws.column_dimensions["D"].width = 18
