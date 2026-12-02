"""Format a capture age and draw understated captions under a diptych."""

from calendar import monthrange
from datetime import date
from functools import lru_cache
from pathlib import Path

from PIL import ImageDraw, ImageFont

CAPTION_VERSION = 1


def month_anniversary(birth: date, months: int) -> date:
    year, month_index = divmod(birth.year * 12 + birth.month - 1 + months, 12)
    month = month_index + 1
    return date(year, month, min(birth.day, monthrange(year, month)[1]))


def age_caption(captured: date | None, birth: date, today: date) -> str:
    if captured is None or captured < birth or captured > today:
        return ""
    if captured < month_anniversary(birth, 1):
        weeks = (captured - birth).days // 7
        if weeks == 0:
            return "Under 1 week"
        return "1 week" if weeks == 1 else f"{weeks} weeks"

    months = (captured.year - birth.year) * 12 + captured.month - birth.month
    if month_anniversary(birth, months) > captured:
        months -= 1
    start = month_anniversary(birth, months)
    end = month_anniversary(birth, months + 1)
    if (captured - start).days * 2 >= (end - start).days:
        return f"{months}½ months"
    return "1 month" if months == 1 else f"{months} months"


@lru_cache(maxsize=12)
def age_font(size: int) -> ImageFont.FreeTypeFont:
    filename = Path(__file__).with_name("assets") / "CormorantGaramond.ttf"
    font = ImageFont.truetype(str(filename), size=size)
    font.set_variation_by_axes([600])
    return font


def draw_age_caption(
    draw: ImageDraw.ImageDraw, label: str, center_x: float, center_y: float,
    tile_width: int, caption_height: int,
) -> None:
    if not label:
        return
    available = max(1, tile_width - 8)
    size = max(10, round(caption_height * 0.60))
    font = age_font(size)
    length = font.getlength(label)
    if length > available:
        font = age_font(max(8, int(size * available / length)))
        if font.getlength(label) > available:
            return
    draw.text((center_x, center_y), label, font=font, fill=(245, 237, 223), anchor="mm")
