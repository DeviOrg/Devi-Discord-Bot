from __future__ import annotations

import base64
import io
import os
import tempfile
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageOps

from cogs.personalization import MAX_FILE_SIZE, ImageCheckError, check_image

from .renderer import HEIGHT, SCALE, WIDTH

CARDS_DIR: Path = Path(__file__).parent / "custom_cards"
CARD_SIZE = (WIDTH * SCALE, HEIGHT * SCALE)
ALLOWED_CARD_FORMATS = ("PNG", "JPEG", "WEBP")


def card_path(guild_id: int) -> Path:
    return CARDS_DIR / f"{int(guild_id)}.png"


def save_card(guild_id: int, data: bytes) -> None:
    info = check_image(data)
    if info.format not in ALLOWED_CARD_FORMATS:
        raise ImageCheckError("bad_format")

    try:
        with Image.open(io.BytesIO(data)) as source:
            if getattr(source, "is_animated", False):
                raise ImageCheckError("bad_animation")
            image = ImageOps.exif_transpose(source).convert("RGBA")
    except (OSError, SyntaxError, ValueError, EOFError):
        raise ImageCheckError("corrupted") from None

    flat = Image.alpha_composite(Image.new("RGBA", image.size, (30, 20, 45, 255)), image)
    card = ImageOps.fit(flat.convert("RGB"), CARD_SIZE, Image.LANCZOS)

    CARDS_DIR.mkdir(parents=True, exist_ok=True)
    handle, temp = tempfile.mkstemp(dir=CARDS_DIR, suffix=".tmp")
    try:
        with os.fdopen(handle, "wb") as file:
            card.save(file, format="PNG")
        os.replace(temp, card_path(guild_id))
    finally:
        if os.path.exists(temp):
            os.remove(temp)


def load_card(guild_id: int) -> bytes | None:
    try:
        return card_path(guild_id).read_bytes()
    except OSError:
        return None


def delete_card(guild_id: int) -> bool:
    try:
        card_path(guild_id).unlink()
        return True
    except FileNotFoundError:
        return False


@lru_cache(maxsize=64)
def _preview(path: str, mtime_ns: int) -> str:
    with Image.open(path) as image:
        image.thumbnail((500, 160))
        buffer = io.BytesIO()
        image.convert("RGB").save(buffer, format="JPEG", quality=80)
    return "data:image/jpeg;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


def card_state(guild_id: int) -> dict:
    path = card_path(guild_id)
    try:
        preview = _preview(str(path), path.stat().st_mtime_ns)
    except OSError:
        preview = None
    return {"custom": preview is not None, "preview": preview, "max_file_bytes": MAX_FILE_SIZE}
