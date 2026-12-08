from __future__ import annotations

import io
from dataclasses import dataclass
from functools import lru_cache

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageOps

from paths import FONTS_DIR

FONT_REGULAR = FONTS_DIR / "NotoSans-Regular.ttf"
FONT_BOLD = FONTS_DIR / "NotoSans-Bold.ttf"

WIDTH, HEIGHT = 1000, 320
SCALE = 2

PINK = (255, 94, 172)
VIOLET = (110, 56, 230)
BAR_START = (255, 140, 210)
BAR_END = (170, 120, 255)
WHITE = (255, 255, 255)

PANEL = (40, 6, 70, 78)
PANEL_BORDER = (255, 255, 255, 60)
BAR_TRACK = (255, 255, 255, 46)

TEXT_X = 272
TEXT_RIGHT = 944
AVATAR_SIZE = 184


@dataclass(frozen=True)
class CardLabels:
    """Short localized captions drawn on the card."""
    level: str
    rank: str
    xp: str
    total: str
    voice: str
    maxed: str


def _s(value: float) -> int:
    return int(round(value * SCALE))


@lru_cache(maxsize=32)
def _font(bold: bool, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(FONT_BOLD if bold else FONT_REGULAR), _s(size))

def _glyph_bytes(font: ImageFont.FreeTypeFont, char: str) -> bytes:
    image = Image.new("L", (_s(80), _s(80)), 0)
    ImageDraw.Draw(image).text((_s(10), _s(10)), char, font=font, fill=255)
    return image.tobytes()


@lru_cache(maxsize=2)
def _notdef_glyph(bold: bool) -> bytes:
    """Image of the font's "missing glyph" box."""
    return _glyph_bytes(_font(bold, 40), "\U0010FFFF")


def _clean_text(text: str, bold: bool) -> str:
    """Drops characters the font has no glyph for (emoji, CJK...) instead of drawing empty boxes."""
    font = _font(bold, 40)
    notdef = _notdef_glyph(bold)
    kept = []
    for char in text:
        if char.isspace() or _glyph_bytes(font, char) != notdef:
            kept.append(char)
    return " ".join("".join(kept).split())


def _fit_text(text: str, bold: bool, size: int, max_width: int) -> str:
    """Shortens the text with an ellipsis"""
    font = _font(bold, size)
    limit = _s(max_width)
    if font.getlength(text) <= limit:
        return text
    while text and font.getlength(text + "…") > limit:
        text = text[:-1]
    return text.rstrip() + "…"


def _number(value: int) -> str:
    return f"{value:,}".replace(",", " ")


def _gradient(size: tuple[int, int], start, end, diagonal: bool = False) -> Image.Image:
    """Linear gradient from `start` to `end`"""
    width, height = size
    base = Image.linear_gradient("L")                      # black (top) -> white (bottom)
    horizontal = base.transpose(Image.Transpose.ROTATE_90).resize(size)  # black (left) -> white (right)
    if diagonal:
        vertical = base.resize(size)
        mask = ImageChops.add(horizontal, vertical, scale=2.0)
    else:
        mask = horizontal
    return Image.composite(Image.new("RGB", size, end), Image.new("RGB", size, start), mask)


def _rounded_mask(size: tuple[int, int], radius: int) -> Image.Image:
    mask = Image.new("L", size, 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, size[0] - 1, size[1] - 1), radius=radius, fill=255)
    return mask


def _circle_avatar(avatar_bytes: bytes | None, size: int, initial: str) -> Image.Image:
    avatar = None
    if avatar_bytes:
        try:
            avatar = Image.open(io.BytesIO(avatar_bytes)).convert("RGBA")
            side = min(avatar.size)
            left, top = (avatar.width - side) // 2, (avatar.height - side) // 2
            avatar = avatar.crop((left, top, left + side, top + side)).resize((size, size), Image.LANCZOS)
        except Exception:
            avatar = None

    if not avatar:
        avatar = _gradient((size, size), PINK, VIOLET, diagonal=True).convert("RGBA")
        letter = (initial or "?")[:1].upper()
        ImageDraw.Draw(avatar).text(
            (size / 2, size / 2), letter, font=_font(True, int(size / SCALE * 0.5)), fill=WHITE, anchor="mm"
        )

    big = Image.new("L", (size * 4, size * 4), 0)
    ImageDraw.Draw(big).ellipse((0, 0, size * 4 - 1, size * 4 - 1), fill=255)
    mask = big.resize((size, size), Image.LANCZOS)

    result = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    result.paste(avatar, (0, 0), mask)
    return result


def _custom_background(data: bytes | None, size: tuple[int, int]) -> Image.Image | None:
    if not data:
        return None
    try:
        with Image.open(io.BytesIO(data), formats=("PNG",)) as image:
            return ImageOps.fit(image.convert("RGBA"), size, Image.LANCZOS)
    except Exception:
        return None  # a damaged file


def render_level_card(
    avatar_bytes: bytes | None,
    name: str,
    username: str,
    level: int,
    xp_in_level: int,
    xp_needed: int,
    total_xp: int,
    voice_text: str,
    rank: int | None,
    maxed: bool,
    labels: CardLabels,
    background_bytes: bytes | None = None,
) -> io.BytesIO:
    size = (_s(WIDTH), _s(HEIGHT))
    radius = _s(40)

    canvas = _custom_background(background_bytes, size)
    panel_fill = (0, 0, 0, 130)  # darker panel keeps the text readable on any picture
    if not canvas:
        panel_fill = PANEL
        background = _gradient(size, PINK, VIOLET, diagonal=True).convert("RGBA")
        glows = Image.new("RGBA", size, (0, 0, 0, 0))
        glow_draw = ImageDraw.Draw(glows)
        glow_draw.ellipse((_s(700), _s(-120), _s(1060), _s(200)), fill=(255, 255, 255, 70))
        glow_draw.ellipse((_s(-80), _s(220), _s(240), _s(440)), fill=(255, 190, 240, 80))
        glows = glows.filter(ImageFilter.GaussianBlur(_s(45)))
        canvas = Image.alpha_composite(background, glows)

    # --- dark glass panel ---
    layer = Image.new("RGBA", size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    panel_box = (_s(24), _s(24), _s(WIDTH - 24), _s(HEIGHT - 24))
    draw.rounded_rectangle(panel_box, radius=_s(30), fill=panel_fill, outline=PANEL_BORDER, width=_s(2))
    canvas = Image.alpha_composite(canvas, layer)

    # --- avatar with a white ring ---
    avatar_size = _s(AVATAR_SIZE)
    avatar_x, avatar_y = _s(56), _s((HEIGHT - AVATAR_SIZE) / 2)
    ring = _s(6)
    layer = Image.new("RGBA", size, (0, 0, 0, 0))
    ImageDraw.Draw(layer).ellipse(
        (avatar_x - ring, avatar_y - ring, avatar_x + avatar_size + ring, avatar_y + avatar_size + ring),
        fill=(255, 255, 255, 235),
    )
    canvas = Image.alpha_composite(canvas, layer)

    display = _clean_text(name, True) or _clean_text(username, True)
    canvas.alpha_composite(_circle_avatar(avatar_bytes, avatar_size, display), (avatar_x, avatar_y))

    layer = Image.new("RGBA", size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)

    # --- level and rank blocks (right side) ---
    level_text = str(level)
    level_font, level_label_font = _font(True, 64), _font(False, 22)
    draw.text((_s(TEXT_RIGHT), _s(76)), labels.level.upper(), font=level_label_font, fill=(255, 255, 255, 190), anchor="rs")
    draw.text((_s(TEXT_RIGHT), _s(138)), level_text, font=level_font, fill=WHITE, anchor="rs")
    level_width = max(level_font.getlength(level_text), level_label_font.getlength(labels.level.upper())) / SCALE

    rank_text = f"#{rank}" if rank else "—"
    rank_right = TEXT_RIGHT - level_width - 44
    rank_font = _font(True, 44)
    draw.text((_s(rank_right), _s(76)), labels.rank.upper(), font=level_label_font, fill=(255, 255, 255, 190), anchor="rs")
    draw.text((_s(rank_right), _s(138)), rank_text, font=rank_font, fill=WHITE, anchor="rs")
    rank_width = max(rank_font.getlength(rank_text), level_label_font.getlength(labels.rank.upper())) / SCALE

    # --- name ---
    name_max_width = int(rank_right - rank_width - 32 - TEXT_X)
    draw.text(
        (_s(TEXT_X), _s(104)),
        _fit_text(display or "?", True, 40, name_max_width),
        font=_font(True, 40), fill=WHITE, anchor="ls",
    )

    # --- XP line ---
    if maxed:
        xp_line = labels.maxed.upper()
    else:
        xp_line = f"{_number(xp_in_level)} / {_number(xp_needed)} {labels.xp}"
    draw.text((_s(TEXT_X), _s(166)), xp_line, font=_font(False, 28), fill=(255, 255, 255, 235), anchor="ls")

    # --- progress bar ---
    bar_x0, bar_x1 = TEXT_X, 866
    bar_y0, bar_y1 = 182, 214
    bar_box = (_s(bar_x0), _s(bar_y0), _s(bar_x1), _s(bar_y1))
    draw.rounded_rectangle(bar_box, radius=_s((bar_y1 - bar_y0) / 2), fill=BAR_TRACK)
    canvas = Image.alpha_composite(canvas, layer)

    fraction = 1.0 if maxed or not xp_needed else min(1.0, xp_in_level / xp_needed)
    if fraction > 0:
        bar_height = _s(bar_y1 - bar_y0)
        fill_width = max(bar_height, int(_s(bar_x1 - bar_x0) * fraction))  # never thinner than a pill
        fill = _gradient((fill_width, bar_height), BAR_START, BAR_END).convert("RGBA")
        fill.putalpha(_rounded_mask((fill_width, bar_height), bar_height // 2))
        canvas.alpha_composite(fill, (_s(bar_x0), _s(bar_y0)))

    layer = Image.new("RGBA", size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    percent = 100 if maxed or not xp_needed else int(fraction * 100)
    draw.text(
        (_s(TEXT_RIGHT), _s((bar_y0 + bar_y1) / 2)), f"{percent}%",
        font=_font(True, 26), fill=WHITE, anchor="rm",
    )

    # --- total XP (left) and voice activity (right) ---
    footer_font = _font(False, 22)
    draw.text(
        (_s(TEXT_X), _s(262)), f"{labels.total.upper()}: {_number(total_xp)} {labels.xp}",
        font=footer_font, fill=(255, 255, 255, 170), anchor="ls",
    )
    draw.text(
        (_s(TEXT_RIGHT), _s(262)), f"{labels.voice.upper()}: {voice_text}",
        font=footer_font, fill=(255, 255, 255, 170), anchor="rs",
    )
    canvas = Image.alpha_composite(canvas, layer)

    # --- clip to rounded corners and downscale ---
    canvas.putalpha(_rounded_mask(size, radius))
    canvas = canvas.resize((WIDTH, HEIGHT), Image.LANCZOS)

    buffer = io.BytesIO()
    canvas.save(buffer, format="PNG", optimize=True)
    buffer.seek(0)
    return buffer
