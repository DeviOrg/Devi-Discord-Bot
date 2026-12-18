"""Log system"""

from datetime import datetime, timezone
from enum import Enum

import disnake

from emojis import DEVI_EMOJIS, EMOJI_UNICODE_FALLBACKS, get_component_emoji

from db import db_cursor

class LogCategory(str, Enum):
    messages = "messages"
    voice = "voice"
    members = "members"
    roles = "roles"
    moderation = "moderation"
    warns = "warns"
    commands = "commands"
    music = "music"
    temp_voices = "temp_voices"
    channels = "channels"
    server = "server"
    invites = "invites"
    threads = "threads"
    events = "events"
    giveaways = "giveaways"
    permissions = "permissions"
    settings = "settings"


CATEGORY_ORDER: tuple[LogCategory, ...] = tuple(LogCategory)

# custom
CATEGORY_EMOJI: dict[LogCategory, str] = {
    LogCategory.messages: "chat",
    LogCategory.voice: "volume",
    LogCategory.members: "user",
    LogCategory.roles: "theater_masks",
    LogCategory.moderation: "hammer",
    LogCategory.warns: "warning",
    LogCategory.commands: "lightning",
    LogCategory.music: "music_note",
    LogCategory.temp_voices: "microphone",
    LogCategory.channels: "folder",
    LogCategory.server: "globe",
    LogCategory.invites: "inbox",
    LogCategory.threads: "scroll",
    LogCategory.events: "tv",
    LogCategory.giveaways: "party",
    LogCategory.permissions: "shield",
    LogCategory.settings: "gear",
}


def category_emoji(category: LogCategory) -> str:
    name = CATEGORY_EMOJI[LogCategory(category)]
    return DEVI_EMOJIS.get(name) or EMOJI_UNICODE_FALLBACKS.get(name, "")


def category_component_emoji(category: LogCategory):
    return get_component_emoji(CATEGORY_EMOJI[LogCategory(category)])


class LogColor:
    Voice = disnake.Color.blue()
    Stage = disnake.Color.purple()
    Message = disnake.Color.greyple()
    Warn = disnake.Color.orange()
    Moderation = disnake.Color.red()
    Member = disnake.Color.green()
    Bot = disnake.Color.gold()
    Command = disnake.Color.teal()
    Music = disnake.Color.dark_magenta()
    Channel = disnake.Color.blurple()
    Server = disnake.Color.dark_teal()
    Giveaway = disnake.Color.fuchsia()
    TempVoice = disnake.Color.dark_blue()

_log_channels: dict[int, int] = {}  # guild_id -> channel_id
_bot = None  # sets in init(bot) from main.py


def _load_log_channels() -> dict[int, int]:
    with db_cursor() as cur:
        cur.execute("SELECT guild_id, channel_id FROM log_channels")
        rows = cur.fetchall()
    return {row["guild_id"]: row["channel_id"] for row in rows}


def _save_log_channels(log_channels: dict[int, int]):
    with db_cursor(commit=True) as cur:
        cur.execute("DELETE FROM log_channels")
        cur.executemany(
            "INSERT INTO log_channels (guild_id, channel_id) VALUES (%s, %s)",
            list(log_channels.items()),
        )


_log_channels = None
_disabled_categories: dict[int, set[str]] = {}  # guild_id -> switched off categories (everything is on by default)


def _load_disabled_categories() -> dict[int, set[str]]:
    with db_cursor() as cur:
        cur.execute("SELECT guild_id, category FROM log_disabled_categories")
        rows = cur.fetchall()
    result: dict[int, set[str]] = {}
    for row in rows:
        result.setdefault(row["guild_id"], set()).add(row["category"])
    return result


def reload_disabled_categories():
    global _disabled_categories
    _disabled_categories = _load_disabled_categories()


def init(bot):
    global _bot, _log_channels
    _bot, _log_channels = bot, _load_log_channels()
    reload_disabled_categories()


def is_category_enabled(guild_id: int, category: "LogCategory | str") -> bool:
    return LogCategory(category).value not in _disabled_categories.get(guild_id, ())


def get_enabled_categories(guild_id: int) -> list[LogCategory]:
    return [c for c in CATEGORY_ORDER if is_category_enabled(guild_id, c)]


def set_enabled_categories(guild_id: int, enabled: "set[LogCategory | str] | list") -> None:
    """Replaces the guild's set of enabled categories. Unknown values raise ValueError."""
    enabled_values = {LogCategory(c).value for c in enabled}
    disabled = {c.value for c in CATEGORY_ORDER} - enabled_values

    with db_cursor(commit=True) as cur:
        cur.execute("DELETE FROM log_disabled_categories WHERE guild_id = %s", (guild_id,))
        if disabled:
            cur.executemany(
                "INSERT INTO log_disabled_categories (guild_id, category) VALUES (%s, %s)",
                [(guild_id, c) for c in sorted(disabled)],
            )

    if disabled:
        _disabled_categories[guild_id] = disabled
    else:
        _disabled_categories.pop(guild_id, None)


def get_log_channel_id(guild_id: int) -> int | None:
    return _log_channels.get(guild_id)


def set_log_channel_id(guild_id: int, channel_id: int):
    _log_channels[guild_id] = channel_id
    _save_log_channels(_log_channels)


def remove_log_channel(guild_id: int):
    if _log_channels.pop(guild_id, None):
        _save_log_channels(_log_channels)


async def send_log(guild: "disnake.Guild | int", title: str, description: str = "",
                    color: disnake.Color | None = None, fields: "list[tuple[str, str]] | None" = None,
                    thumbnail_url: str | None = None, channel_id: int | None = None,
                    file: "disnake.File | None" = None, category: "LogCategory | None" = None):
    """Sends an embed to the guild's log channel (or to `channel_id`).

    `category` is the log category of the event: nothing is sent when the guild switched it off.
    `None` means "always send".

    `file` is an optional image that is attached to the message and shown inside the embed.
    """
    guild_id = guild.id if isinstance(guild, disnake.Guild) else guild

    if not guild_id or not _bot:
        return

    if category and not is_category_enabled(guild_id, category):
        return

    channel_id = channel_id or _log_channels.get(guild_id)
    if not channel_id:
        return

    channel = _bot.get_channel(channel_id)
    if not channel:
        try:
            channel = await _bot.fetch_channel(channel_id)
        except (disnake.NotFound, disnake.Forbidden, disnake.HTTPException):
            return

    embed = disnake.Embed(
        title=title,
        description=description,
        color=color or disnake.Color.greyple(),
        timestamp=datetime.now(timezone.utc)
    )

    if fields:
        for name, value in fields:
            embed.add_field(name=name, value=value or "—", inline=False)

    if thumbnail_url:
        embed.set_thumbnail(url=thumbnail_url)

    if file:
        embed.set_image(url=f"attachment://{file.filename}")

    try:
        if file:
            await channel.send(embed=embed, file=file)
        else:
            await channel.send(embed=embed)
    except (disnake.Forbidden, disnake.HTTPException):
        pass


async def get_audit_executor(guild: "disnake.Guild", action: "disnake.AuditLogAction",
                              target_id: int, max_age_seconds: int = 15):
    if not guild:
        return None
    try:
        async for entry in guild.audit_logs(action=action, limit=5):
            target = entry.target
            entry_target_id = getattr(target, "id", None)
            if entry_target_id == target_id:
                age = (datetime.now(timezone.utc) - entry.created_at).total_seconds()
                if age <= max_age_seconds:
                    return entry.user
        return None
    except (disnake.Forbidden, disnake.HTTPException):
        return None