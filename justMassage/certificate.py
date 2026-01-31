import os
from dataclasses import dataclass
from datetime import date
from typing import Optional

from PIL import Image, ImageDraw, ImageFont


@dataclass(frozen=True)
class CertificateText:
    service_title: str
    recipient_name: str
    valid_from: date
    valid_to: date


@dataclass(frozen=True)
class CertificateLayout:
    service_y: float = 0.56
    name_y: float = 0.64
    dates_y: float = 0.755
    date_start_x: float = 0.32
    date_end_x: float = 0.59
    service_font_size: float = 0.04
    name_font_size: float = 0.065
    dates_font_size: float = 0.038
    clear_service: bool = True
    clear_name: bool = True
    clear_padding_px: int = 10
    align_end_date: bool = True


def _default_font_path() -> Optional[str]:
    candidates = [
        r"C:\Windows\Fonts\arial.ttf",
        r"C:\Windows\Fonts\calibri.ttf",
        r"C:\Windows\Fonts\segoeui.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/Library/Fonts/Arial.ttf",
    ]
    for path in candidates:
        if os.path.exists(path):
            return path
    return None


def _default_bold_font_path() -> Optional[str]:
    candidates = [
        r"C:\Windows\Fonts\arialbd.ttf",
        r"C:\Windows\Fonts\calibrib.ttf",
        r"C:\Windows\Fonts\segoeuib.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/Library/Fonts/Arial Bold.ttf",
    ]
    for path in candidates:
        if os.path.exists(path):
            return path
    return None


def _load_font(font_path: Optional[str], size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    path = font_path or _default_font_path()
    if path and os.path.exists(path):
        return ImageFont.truetype(path, size=size)
    return ImageFont.load_default()


def _fit_font(
    draw: ImageDraw.ImageDraw,
    text: str,
    font_path: Optional[str],
    max_width_px: int,
    start_size: int,
    min_size: int = 18,
) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    size = start_size
    while size >= min_size:
        font = _load_font(font_path, size)
        bbox = draw.textbbox((0, 0), text, font=font)
        width = bbox[2] - bbox[0]
        if width <= max_width_px:
            return font
        size -= 2
    return _load_font(font_path, min_size)


def _ensure_dir(path: str):
    os.makedirs(path, exist_ok=True)


def _text_size(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.ImageFont) -> tuple[int, int]:
    bbox = draw.textbbox((0, 0), text, font=font)
    return bbox[2] - bbox[0], bbox[3] - bbox[1]


def _draw_centered_line(
    draw: ImageDraw.ImageDraw,
    img_w: int,
    y_center: int,
    text: str,
    font: ImageFont.ImageFont,
    fill=(0, 0, 0),
    clear_pad_px: int = 0,
):
    text_w, text_h = _text_size(draw, text, font)
    x = (img_w - text_w) // 2
    y = y_center - text_h // 2
    if clear_pad_px > 0:
        pad = clear_pad_px
        draw.rectangle(
            [max(0, x - pad), max(0, y - pad), min(img_w, x + text_w + pad), y + text_h + pad],
            fill=(255, 255, 255),
        )
    draw.text((x, y), text, font=font, fill=fill)


def _draw_left_text(
    draw: ImageDraw.ImageDraw,
    x: int,
    y_center: int,
    text: str,
    font: ImageFont.ImageFont,
    fill=(0, 0, 0),
    clear_rect: Optional[tuple[int, int, int, int]] = None,
):
    text_w, text_h = _text_size(draw, text, font)
    y = y_center - text_h // 2
    if clear_rect is not None:
        draw.rectangle(clear_rect, fill=(255, 255, 255))
    draw.text((x, y), text, font=font, fill=fill)


def _find_right_edge(img: Image.Image, y0: int, y1: int, threshold: int = 80) -> int:
    """
    Returns the max X coordinate of dark pixels (< threshold) in the given band.
    If nothing found, returns -1.
    """
    gray = img.convert("L")
    w, h = gray.size
    y0 = max(0, min(h, y0))
    y1 = max(0, min(h, y1))
    if y1 <= y0:
        return -1
    px = gray.load()
    right_edge = -1
    for y in range(y0, y1):
        for x in range(w - 1, -1, -1):
            if px[x, y] < threshold:
                if x > right_edge:
                    right_edge = x
                break
    return right_edge


def render_certificate(
    template_path: str,
    out_path: str,
    payload: CertificateText,
    font_path: Optional[str] = None,
    bold_font_path: Optional[str] = None,
    layout: Optional[CertificateLayout] = None,
) -> str:
    """
    Renders a certificate by overlaying text on a template image.

    If template_path doesn't exist, a simple white fallback is generated.
    """
    if os.path.exists(template_path):
        img = Image.open(template_path).convert("RGB")
    else:
        img = Image.new("RGB", (1400, 900), color=(255, 255, 255))

    w, h = img.size
    draw = ImageDraw.Draw(img)

    # Layout tuned for the provided template (1016x732) and scales with size.
    # If you tweak the template, adjust these relative positions.
    # The template has "с ... до ..." on the last line; place dates on that same line.
    layout = layout or CertificateLayout()
    service_center_y = int(h * layout.service_y)
    name_center_y = int(h * layout.name_y)
    dates_center_y = int(h * layout.dates_y)

    service_line = f'на оказание услуги "{payload.service_title}"'
    name_line = payload.recipient_name
    start_date = payload.valid_from.strftime("%d.%m.%Y")
    end_date = payload.valid_to.strftime("%d.%m.%Y")

    margin = int(w * 0.08)
    max_width = w - 2 * margin

    service_font = _fit_font(
        draw,
        service_line,
        font_path,
        max_width,
        start_size=max(18, int(h * layout.service_font_size)),
        min_size=14,
    )

    bold_path = bold_font_path or _default_bold_font_path() or font_path
    name_font = _fit_font(
        draw,
        name_line,
        bold_path,
        max_width,
        start_size=max(24, int(h * layout.name_font_size)),
        min_size=18,
    )

    dates_font = _fit_font(
        draw,
        end_date,
        font_path,
        max_width,
        start_size=max(16, int(h * layout.dates_font_size)),
        min_size=14,
    )

    # Clear only the specific lines we rewrite to keep the rest of the template intact.
    _draw_centered_line(
        draw,
        w,
        service_center_y,
        service_line,
        service_font,
        clear_pad_px=(layout.clear_padding_px if layout.clear_service else 0),
    )
    _draw_centered_line(
        draw,
        w,
        name_center_y,
        name_line,
        name_font,
        clear_pad_px=(layout.clear_padding_px if layout.clear_name else 0),
    )

    # The template has: "с            до" on one line; we insert dates after "с" and after "до".
    start_x = int(w * layout.date_start_x)
    end_w, _ = _text_size(draw, end_date, dates_font)
    end_x = int(w * layout.date_end_x)
    if layout.align_end_date:
        # Align end date right edge with the right edge of the upper line ("срок действия сертификата")
        # in the original template. This makes the last digit land under the last character.
        anchor_right = _find_right_edge(img, y0=int(h * 0.70), y1=int(h * 0.78), threshold=80)
        if anchor_right >= 0:
            end_x = max(0, anchor_right - end_w + 1)
    # On a clean template, clearing is not required and can accidentally wipe other text.
    dates_y = dates_center_y + 11
    _draw_left_text(draw, start_x, dates_y, start_date, dates_font)
    _draw_left_text(draw, end_x, dates_y, end_date, dates_font)

    # Put "до" centered between dates.
    mid_text = "до"
    start_w, _ = _text_size(draw, start_date, dates_font)
    mid_w, _ = _text_size(draw, mid_text, dates_font)
    gap = max(10, int(w * 0.02))
    mid_x = start_x + start_w + gap
    if mid_x + mid_w > end_x - gap:
        mid_x = (start_x + start_w + end_x - mid_w) // 2
    _draw_left_text(draw, mid_x, dates_y, mid_text, dates_font)

    _ensure_dir(os.path.dirname(out_path) or ".")
    img.save(out_path, format="JPEG", quality=92)
    return out_path
