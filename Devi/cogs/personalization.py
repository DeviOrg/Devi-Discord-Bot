import asyncio
import base64
import contextlib
import io
import logging
import math
import time
from collections import deque
from dataclasses import dataclass
from typing import Awaitable, Callable

import disnake
from disnake.ext import commands
from disnake.http import Route
from PIL import Image, UnidentifiedImageError

import i18n
from cogs.developer import moderation
from constants import TECHNICAL_SUPPORT_SERVER
from apis_integration.topgg import require_vote
from discord_i18n import localized
from cogs.guild_logs.logs import LogCategory, LogColor, send_log
from permissions import Permission, require_permissions

logger = logging.getLogger(__name__)

MAX_FILE_SIZE = 10 * 1024 * 1024  # bytes
MAX_STATIC_SIDE = 4096            # px per side, static images
MAX_ANIMATED_SIDE = 2048          # px per side, animated GIFs
MAX_ANIMATED_FRAMES = 500

ALLOWED_FORMATS = {
    "PNG": "image/png",
    "JPEG": "image/jpeg",
    "GIF": "image/gif",
    "WEBP": "image/webp",
}
FILE_EXTENSIONS = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/gif": "gif",
    "image/webp": "webp",
}

FIELDS = ("avatar", "banner")
RESET_TARGETS = ("avatar", "banner", "all")


USER_COOLDOWN = 20        # between two attempts of one member on one server
GUILD_LIMIT = 5           # successful profile changes per server...
GUILD_WINDOW = 60 * 60    # ...within this many seconds
DISCORD_TIMEOUT = 20      # do not hang on Discord's own rate limit, tell the person instead
MAX_PARALLEL_CHECKS = 2   # images decoded at the same time
MAX_TRACKED_USERS = 2000

SUPPORT_ATTACHMENT_LIMIT = 8 * 1024 * 1024

SOURCE_COMMAND = "command"
SOURCE_DASHBOARD = "dashboard"

class PersonalizationError(Exception):
    """A change was refused or failed.

    `key` is the suffix of the i18n key `personalization_cog.errors.<key>`,
    `fmt` holds the placeholders of that string.
    """

    def __init__(self, key: str, **fmt):
        super().__init__(key)
        self.key = key
        self.fmt = fmt


class ImageCheckError(PersonalizationError):
    """The attachment is not an acceptable image."""


@dataclass(frozen=True)
class ImageInfo:
    mime: str
    format: str
    width: int
    height: int
    size: int  # bytes

    @property
    def extension(self) -> str:
        return FILE_EXTENSIONS[self.mime]


def check_image(data: bytes) -> ImageInfo:
    if len(data) > MAX_FILE_SIZE:
        raise ImageCheckError("too_large", max_mb=MAX_FILE_SIZE // (1024 * 1024))

    try:
        with Image.open(io.BytesIO(data)) as img:
            fmt = img.format
            if fmt not in ALLOWED_FORMATS:
                raise ImageCheckError("bad_format")

            width, height = img.size
            frames = getattr(img, "n_frames", 1)
            animated = bool(getattr(img, "is_animated", False))

            if animated and fmt != "GIF":
                raise ImageCheckError("bad_animation")

            max_side = MAX_ANIMATED_SIDE if animated else MAX_STATIC_SIDE
            if width > max_side or height > max_side:
                raise ImageCheckError("too_big_dimensions", max_side=max_side)
            if animated and frames > MAX_ANIMATED_FRAMES:
                raise ImageCheckError("too_many_frames", max_frames=MAX_ANIMATED_FRAMES)

            img.verify()

        with Image.open(io.BytesIO(data)) as img:
            img.load()

    except ImageCheckError:
        raise
    except (UnidentifiedImageError, Image.DecompressionBombError):
        raise ImageCheckError("not_image")
    except (OSError, SyntaxError, ValueError, EOFError):
        # Truncated or malformed file.
        raise ImageCheckError("corrupted")

    return ImageInfo(mime=ALLOWED_FORMATS[fmt], format=fmt, width=width, height=height, size=len(data))


def reset_choices() -> list[disnake.OptionChoice]:
    return [
        disnake.OptionChoice(name=localized(f"personalization_cog.reset_targets.{target}"), value=target)
        for target in RESET_TARGETS
    ]


def _asset_url(asset, size: int) -> str | None:
    if not asset:
        return None
    try:
        return asset.with_size(size).url
    except Exception:
        return None


def _cdn_url(guild_id: int, user_id: int, kind: str, hash_: str | None, size: int) -> str | None:
    """URL of a per-server avatar/banner from the hash that Discord returned for the change."""
    if not hash_:
        return None
    extension = "gif" if hash_.startswith("a_") else "png"
    return f"https://cdn.discordapp.com/guilds/{guild_id}/users/{user_id}/{kind}/{hash_}.{extension}?size={size}"


class PersonalizationCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._guild_changes: dict[int, deque[float]] = {}   # guild_id -> monotonic times of successful changes
        self._user_attempts: dict[tuple[int, int], float] = {}  # (guild_id, user_id) -> last attempt
        self._locks: dict[int, asyncio.Lock] = {}
        self._checks = asyncio.Semaphore(MAX_PARALLEL_CHECKS)
        self._fresh: dict[int, dict[str, str | None]] = {}      # guild_id -> {"avatar"/"banner": hash or None} exactly as Discord answered our last change

    # ------------------------------------------------------------ rate limit

    def _guild_usage(self, guild_id: int) -> tuple[int, float]:
        """(changes inside the window, seconds until the oldest of them leaves it)."""
        changes = self._guild_changes.get(guild_id)
        if not changes:
            return 0, 0.0

        now = time.monotonic()
        while changes and now - changes[0] >= GUILD_WINDOW:
            changes.popleft()

        if not changes:
            del self._guild_changes[guild_id]
            return 0, 0.0
        return len(changes), max(0.0, GUILD_WINDOW - (now - changes[0]))

    def _user_wait(self, guild_id: int, user_id: int) -> float:
        last = self._user_attempts.get((guild_id, user_id))
        if not last:
            return 0.0
        return max(0.0, USER_COOLDOWN - (time.monotonic() - last))

    def check_limits(self, guild_id: int, user_id: int) -> None:
        wait = math.ceil(self._user_wait(guild_id, user_id))
        if wait > 0:
            raise PersonalizationError("rate_limited_user", seconds=wait, retry_after=wait)

        used, retry = self._guild_usage(guild_id)
        if used >= GUILD_LIMIT:
            raise PersonalizationError("rate_limited_guild", limit=GUILD_LIMIT, window=GUILD_WINDOW // 60, minutes=math.ceil(retry / 60), retry_after=math.ceil(retry))

    def _stamp_attempt(self, guild_id: int, user_id: int) -> None:
        if len(self._user_attempts) > MAX_TRACKED_USERS:
            now = time.monotonic()
            self._user_attempts = {key: t for key, t in self._user_attempts.items() if now - t < USER_COOLDOWN}
        self._user_attempts[(guild_id, user_id)] = time.monotonic()

    @contextlib.asynccontextmanager
    async def _slot(self, guild_id: int, user_id: int):
        """Everything that changes the profile runs inside: limits are checked and changes never overlap."""
        self.check_limits(guild_id, user_id)

        lock = self._locks.setdefault(guild_id, asyncio.Lock())
        if lock.locked():
            raise PersonalizationError("busy")

        async with lock:
            self._stamp_attempt(guild_id, user_id)
            yield

    # ------------------------------------------------------------ moderation

    @staticmethod
    def check_blocked(guild_id: int, user_id: int) -> None:
        scope = moderation.blocked_scope("personalization", guild_id, user_id)
        if scope:
            raise PersonalizationError(f"blocked_{scope}")

    # ----------------------------------------------------------- core

    async def set_image(self, guild: disnake.Guild, user: disnake.Member, field: str, load: Callable[[], Awaitable[bytes]], *, source: str) -> ImageInfo:
        """Sets the bot's avatar or banner on `guild`"""
        if field not in FIELDS:
            raise ValueError(f"Unknown field: {field}")

        self.check_blocked(guild.id, user.id)

        async with self._slot(guild.id, user.id):
            data = await load()

            async with self._checks:
                info = await asyncio.to_thread(check_image, data)

            encoded = base64.b64encode(data).decode("ascii")
            payload = {field: f"data:{info.mime};base64,{encoded}"}
            response = await self._patch_profile(guild, user, payload, source)
            self._record_change(guild.id, payload, response)

        await self._log(guild, user, f"{field}_set", source, data=data, info=info, field=field)
        return info

    async def reset(self, guild: disnake.Guild, user: disnake.Member, target: str, *, source: str) -> None:
        """Removes the per-server avatar and/or banner, so the bot's global profile is shown again."""
        if target not in RESET_TARGETS:
            raise ValueError(f"Unknown reset target: {target}")

        fields = FIELDS if target == "all" else (target,)

        self.check_blocked(guild.id, user.id)

        async with self._slot(guild.id, user.id):
            # `null` removes the per-guild value.
            payload = {field: None for field in fields}
            response = await self._patch_profile(guild, user, payload, source)
            self._record_change(guild.id, payload, response)

        await self._log(guild, user, f"reset_{target}", source)

    def serialize(self, guild: disnake.Guild, user_id: int | None = None) -> dict:
        """State for the website dashboard."""
        me = guild.me
        fresh = self._fresh.get(guild.id, {})
        bot_id = self.bot.user.id if self.bot.user else 0

        def url(field: str, size: int) -> str | None:
            if field in fresh:
                return _cdn_url(guild.id, bot_id, f"{field}s", fresh[field], size)
            asset = getattr(me, "guild_avatar" if field == "avatar" else "guild_banner", None) if me else None
            return _asset_url(asset, size)

        used, retry = self._guild_usage(guild.id)
        user_wait = math.ceil(self._user_wait(guild.id, user_id)) if user_id else 0

        avatar_url = url("avatar", 256)
        banner_url = url("banner", 512)

        return {
            "avatar_url": avatar_url,
            "banner_url": banner_url,
            "avatar_custom": avatar_url is not None,
            "banner_custom": banner_url is not None,
            "limits": {
                "max_file_bytes": MAX_FILE_SIZE,
                "formats": [name.lower() for name in ALLOWED_FORMATS],
                "max_static_side": MAX_STATIC_SIDE,
                "max_animated_side": MAX_ANIMATED_SIDE,
                "max_animated_frames": MAX_ANIMATED_FRAMES,
            },
            "rate_limit": {
                "user_cooldown": USER_COOLDOWN,
                "user_retry_after": user_wait,
                "guild_limit": GUILD_LIMIT,
                "guild_window": GUILD_WINDOW,
                "guild_used": used,
                "guild_retry_after": math.ceil(retry) if used >= GUILD_LIMIT else 0,
            },
        }

    # --------------------------------------------------------------- Discord

    async def _patch_profile(self, guild: disnake.Guild, user: disnake.Member, payload: dict, source: str):
        route = Route("PATCH", "/guilds/{guild_id}/members/@me", guild_id=guild.id)
        changed = ", ".join(payload)

        try:
            return await asyncio.wait_for(
                self.bot.http.request(
                    route,
                    json=payload,
                    reason=f"/personalization ({changed}) by {user} ({user.id}) via {source}",
                ),
                timeout=DISCORD_TIMEOUT,
            )
        except asyncio.TimeoutError:
            # disnake waits for Discord's rate limit on its own; do not keep the person waiting for minutes.
            logger.warning("Updating the bot profile (%s) in guild %s timed out", changed, guild.id)
            raise PersonalizationError("discord_rate_limited") from None
        except disnake.Forbidden:
            raise PersonalizationError("forbidden") from None
        except disnake.HTTPException as e:
            if e.status == 429:
                raise PersonalizationError("discord_rate_limited") from None
            logger.warning("Failed to update the bot profile (%s) in guild %s: %s", changed, guild.id, e)
            raise PersonalizationError("discord_error", error=(e.text or str(e.status))[:300]) from None

    def _record_change(self, guild_id: int, payload: dict, response) -> None:
        self._guild_changes.setdefault(guild_id, deque()).append(time.monotonic())

        fresh = self._fresh.setdefault(guild_id, {})
        for field, value in payload.items():
            if not value:
                fresh[field] = None
            elif isinstance(response, dict) and response.get(field):
                fresh[field] = response[field]
            else:
                fresh.pop(field, None)  # unknown: fall back to the member cache

    # ------------------------------------------------------------------ logs

    @staticmethod
    async def _log(guild: disnake.Guild, user: disnake.Member, key: str, source: str, *, data: bytes | None = None, info: ImageInfo | None = None, field: str | None = None) -> None:
        def make_file() -> disnake.File | None:
            if not data or not info or not field:
                return None
            return disnake.File(io.BytesIO(data), filename=f"{field}.{info.extension}")

        try:
            gid = guild.id
            await send_log(
                guild,
                i18n.t(f"personalization_cog.logs.{key}", locale=gid),
                color=LogColor.Bot,
                category=LogCategory.settings,
                fields=[
                    (i18n.t("logs_cog.fields.user", locale=gid), f"{user.mention} ({user.id})"),
                    (
                        i18n.t("personalization_cog.fields.source", locale=gid),
                        i18n.t(f"personalization_cog.sources.{source}", locale=gid),
                    ),
                ],
                file=make_file(),
            )
        except Exception:
            logger.exception("Could not write the personalization log of guild %s", guild.id)

        support_id = TECHNICAL_SUPPORT_SERVER
        if not support_id or support_id == guild.id:
            return

        try:
            fields = [
                (i18n.t("logs_cog.fields.server", locale=support_id), f"{guild.name} ({guild.id})"),
                (i18n.t("logs_cog.fields.user", locale=support_id), f"{user.mention} (`{user.id}`)"),
                (
                    i18n.t("personalization_cog.fields.source", locale=support_id),
                    i18n.t(f"personalization_cog.sources.{source}", locale=support_id),
                ),
            ]

            file = None
            if info:
                image_text = i18n.t("personalization_cog.image_info", locale=support_id, format=info.format, width=info.width, height=info.height, size=math.ceil(info.size / 1024))
                if info.size <= SUPPORT_ATTACHMENT_LIMIT:
                    file = make_file()
                else:
                    image_text += "\n" + i18n.t("personalization_cog.not_attached", locale=support_id)
                fields.append((i18n.t("personalization_cog.fields.image", locale=support_id), image_text))

            await send_log(support_id, i18n.t(f"personalization_cog.logs.{key}", locale=support_id), color=LogColor.Bot, fields=fields, thumbnail_url=guild.icon.url if guild.icon else None, file=file)
        except Exception:
            logger.exception("Could not write the personalization log to the support server (guild %s)", guild.id)

    # -------------------------------------------------------------- commands

    @commands.slash_command(
        name="personalization",
        description=localized("commands.personalization.description"),
        contexts=disnake.InteractionContextTypes(guild=True),
    )
    @require_permissions([{Permission.ManageBotPersonalization: True}, {disnake.Permissions(administrator=True): True}])
    @require_vote
    async def personalization_command(self, inter: disnake.ApplicationCommandInteraction):
        # Command group
        pass

    @personalization_command.sub_command(
        name="avatar",
        description=localized("commands.personalization_avatar.description"),
    )
    async def personalization_avatar(
        self,
        inter: disnake.ApplicationCommandInteraction,
        image: disnake.Attachment = commands.Param(
            name=localized("commands.personalization_avatar.param_image_name"),
            description=localized("commands.personalization_avatar.param_image"),
        ),
    ):
        await self._command_set(inter, "avatar", image)

    @personalization_command.sub_command(
        name="banner",
        description=localized("commands.personalization_banner.description"),
    )
    async def personalization_banner(
        self,
        inter: disnake.ApplicationCommandInteraction,
        image: disnake.Attachment = commands.Param(
            name=localized("commands.personalization_banner.param_image_name"),
            description=localized("commands.personalization_banner.param_image"),
        ),
    ):
        await self._command_set(inter, "banner", image)

    @personalization_command.sub_command(
        name="reset",
        description=localized("commands.personalization_reset.description"),
    )
    async def personalization_reset(
        self,
        inter: disnake.ApplicationCommandInteraction,
        target: str = commands.Param(
            default="all",
            name=localized("commands.personalization_reset.param_target_name"),
            description=localized("commands.personalization_reset.param_target"),
            choices=reset_choices(),
        ),
    ):
        await inter.response.defer(ephemeral=True)

        try:
            await self.reset(inter.guild, inter.author, target, source=SOURCE_COMMAND)
        except PersonalizationError as e:
            await self._error(inter, e.key, **e.fmt)
            return None

        await self._success(inter, f"reset_{target}")
        return None

    async def _command_set(self, inter: disnake.ApplicationCommandInteraction, field: str, attachment: disnake.Attachment) -> None:
        await inter.response.defer(ephemeral=True)

        async def load() -> bytes:
            if attachment.size > MAX_FILE_SIZE:
                raise PersonalizationError("too_large", max_mb=MAX_FILE_SIZE // (1024 * 1024))
            try:
                return await attachment.read()
            except disnake.HTTPException:
                raise PersonalizationError("download_failed") from None

        try:
            await self.set_image(inter.guild, inter.author, field, load, source=SOURCE_COMMAND)
        except PersonalizationError as e:
            await self._error(inter, e.key, **e.fmt)
            return None

        await self._success(inter, f"{field}_set")
        return None

    @staticmethod
    async def _error(inter: disnake.ApplicationCommandInteraction, key: str, **fmt) -> None:
        await inter.edit_original_response(content=i18n.t(f"personalization_cog.errors.{key}", locale=inter.guild_id, **fmt))

    @staticmethod
    async def _success(inter: disnake.ApplicationCommandInteraction, key: str) -> None:
        await inter.edit_original_response(content=i18n.t(f"personalization_cog.{key}", locale=inter.guild_id))


def setup(bot: commands.Bot):
    bot.add_cog(PersonalizationCog(bot))