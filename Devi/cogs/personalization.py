#TODO: Rate limit

import asyncio
import base64
import io
import logging

import disnake
from disnake.ext import commands
from disnake.http import Route
from PIL import Image, UnidentifiedImageError

import i18n
from discord_i18n import localized
from logs import LogColor, send_log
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

RESET_TARGETS = ("avatar", "banner", "all")


class ImageCheckError(Exception):
    """The attachment is not an acceptable image.

    `key` is the suffix of the i18n key `personalization_cog.errors.<key>`,
    `fmt` holds the placeholders of that string.
    """

    def __init__(self, key: str, **fmt):
        super().__init__(key)
        self.key = key
        self.fmt = fmt


def check_image(data: bytes) -> str:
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

    return ALLOWED_FORMATS[fmt]


def reset_choices() -> list[disnake.OptionChoice]:
    return [
        disnake.OptionChoice(name=localized(f"personalization_cog.reset_targets.{target}"), value=target)
        for target in RESET_TARGETS
    ]


class PersonalizationCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @commands.slash_command(
        name="personalization",
        description=localized("commands.personalization.description"),
        contexts=disnake.InteractionContextTypes(guild=True),
    )
    async def personalization_command(self, inter: disnake.ApplicationCommandInteraction):
        # Command group
        pass

    @personalization_command.sub_command(
        name="avatar",
        description=localized("commands.personalization_avatar.description"),
    )
    @require_permissions({Permission.Developer: True})
    async def personalization_avatar(
        self,
        inter: disnake.ApplicationCommandInteraction,
        image: disnake.Attachment = commands.Param(
            name=localized("commands.personalization_avatar.param_image_name"),
            description=localized("commands.personalization_avatar.param_image"),
        ),
    ):
        await self._set_image(inter, "avatar", image)

    @personalization_command.sub_command(
        name="banner",
        description=localized("commands.personalization_banner.description"),
    )
    @require_permissions({Permission.Developer: True})
    async def personalization_banner(
        self,
        inter: disnake.ApplicationCommandInteraction,
        image: disnake.Attachment = commands.Param(
            name=localized("commands.personalization_banner.param_image_name"),
            description=localized("commands.personalization_banner.param_image"),
        ),
    ):
        await self._set_image(inter, "banner", image)

    @personalization_command.sub_command(
        name="reset",
        description=localized("commands.personalization_reset.description"),
    )
    @require_permissions({Permission.Developer: True})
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

        # `null` removes the per-guild avatar/banner, so the bot's global profile is shown again.
        fields = ["avatar", "banner"] if target == "all" else [target]
        if not await self._patch_profile(inter, {field: None for field in fields}):
            return None

        await self._notify_success(inter, f"reset_{target}")
        return None

    async def _set_image(self, inter: disnake.ApplicationCommandInteraction, field: str, attachment: disnake.Attachment) -> None:
        await inter.response.defer(ephemeral=True)

        if attachment.size > MAX_FILE_SIZE:
            await self._error(inter, "too_large", max_mb=MAX_FILE_SIZE // (1024 * 1024))
            return None

        try:
            data = await attachment.read()
        except disnake.HTTPException:
            await self._error(inter, "download_failed")
            return None

        try:
            mime = await asyncio.to_thread(check_image, data)
        except ImageCheckError as e:
            await self._error(inter, e.key, **e.fmt)
            return None

        encoded = base64.b64encode(data).decode("ascii")
        if not await self._patch_profile(inter, {field: f"data:{mime};base64,{encoded}"}):
            return None

        await self._notify_success(inter, f"{field}_set")
        return None

    async def _patch_profile(self, inter: disnake.ApplicationCommandInteraction, payload: dict) -> bool:
        route = Route("PATCH", "/guilds/{guild_id}/members/@me", guild_id=inter.guild_id)
        changed = ", ".join(payload)

        try:
            await self.bot.http.request(
                route,
                json=payload,
                reason=f"/personalization ({changed}) by {inter.author} ({inter.author.id})",
            )
        except disnake.Forbidden:
            await self._error(inter, "forbidden")
            return False
        except disnake.HTTPException as e:
            logger.warning("Failed to update the bot profile (%s) in guild %s: %s", changed, inter.guild_id, e)
            await self._error(inter, "discord_error", error=(e.text or str(e.status))[:300])
            return False

        return True

    @staticmethod
    async def _error(inter: disnake.ApplicationCommandInteraction, key: str, **fmt) -> None:
        await inter.edit_original_response(content=i18n.t(f"personalization_cog.errors.{key}", locale=inter.guild_id, **fmt))

    @staticmethod
    async def _notify_success(inter: disnake.ApplicationCommandInteraction, key: str) -> None:
        gid = inter.guild_id

        await inter.edit_original_response(content=i18n.t(f"personalization_cog.{key}", locale=gid))

        await send_log(
            gid,
            i18n.t(f"personalization_cog.logs.{key}", locale=gid),
            color=LogColor.Bot,
            fields=[
                (i18n.t("logs_cog.fields.user", locale=gid), f"{inter.author.mention} ({inter.author.id})"),
            ],
        )


def setup(bot: commands.Bot):
    bot.add_cog(PersonalizationCog(bot))