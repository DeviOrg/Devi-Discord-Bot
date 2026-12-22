from enum import IntEnum

import disnake
import i18n
from i18n import available_locales, get_locale_display_name
from disnake.ext import commands

from db import db_cursor
from cogs.send import SendCog, get_sticky_message, remove_sticky_message, set_sticky_message
from paths import env_int
from cogs.guild_logs.logs import LogCategory, LogColor, send_log

DEFAULT_TIMEOUT = env_int("HONEYPOTS_DEFAULT_TIMEOUT", 300)
MAX_TIMEOUT = 28 * 24 * 60 * 60


class PunishmentType(IntEnum):
    Timeout = 0
    Ban = 1
    Role = 2


class HoneypotCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def _delete_sticky_message(self, channel_id: int) -> None:
        existing = get_sticky_message(channel_id)
        if not existing:
            return

        if existing["message_id"]:
            channel = self.bot.get_channel(channel_id)
            if channel is not None:
                try:
                    old = await channel.fetch_message(existing["message_id"])
                    await old.delete()
                except (disnake.NotFound, disnake.Forbidden):
                    pass

        remove_sticky_message(channel_id)

    @staticmethod
    def get_honeypot_channel(guild_id: int) -> tuple[int, PunishmentType, int, int] | None:
        with db_cursor() as cur:
            cur.execute(
                """SELECT channel_id, punishment_type, punishment_duration, role_id FROM honeypot_channels WHERE guild_id = %s""",
                (guild_id,)
            )
            row = cur.fetchone()

        if not row:
            return None

        return row["channel_id"], PunishmentType(row["punishment_type"]), row["punishment_duration"], row["role_id"]

    async def set_honeypot_channel(self, guild_id: int, channel: disnake.TextChannel, punishment_type: PunishmentType, punishment_duration: int = DEFAULT_TIMEOUT, role_id: int = 0) -> bool:
        try:
            # Replace whatever sticky message (honeypot sticky or an unrelated
            # /send sticky) is currently tracked for this channel, so we
            # never end up with two stickies competing in the same channel.
            await self._delete_sticky_message(channel.id)

            content = "\n\n".join([f"**{get_locale_display_name(locale)}**\n{i18n.t('honeypot_cog.sticky', locale=locale)}" for locale in available_locales()])
            sent = await channel.send(SendCog.format_sticky(content, locale=guild_id, sent_by_user=False))
            set_sticky_message(channel.id, guild_id, content, sent.id, self.bot.user.id)

            with db_cursor(commit=True) as cur:
                cur.execute(
                    """INSERT INTO honeypot_channels (guild_id, channel_id, punishment_type, punishment_duration, role_id)
                    VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (guild_id) DO UPDATE SET
                        channel_id = EXCLUDED.channel_id,
                        punishment_type = EXCLUDED.punishment_type,
                        punishment_duration = EXCLUDED.punishment_duration,
                        role_id = EXCLUDED.role_id""",
                    (guild_id, channel.id, int(punishment_type), punishment_duration, role_id,),
                )

            return True

        except disnake.Forbidden:
            return False

    async def configure_honeypot(self, guild_id: int, channel: disnake.TextChannel, punishment_type: PunishmentType, duration: int, role_id: int = 0) -> bool:
        """Create or update the whole honeypot of a guild in one step (used by the website dashboard)."""
        current = self.get_honeypot_channel(guild_id)

        if current and current[0] == channel.id:
            with db_cursor(commit=True) as cur:
                cur.execute(
                    """UPDATE honeypot_channels SET punishment_type = %s, punishment_duration = %s, role_id = %s WHERE guild_id = %s""",
                    (int(punishment_type), duration, role_id, guild_id),
                )
            return True

        if current:
            await self._delete_sticky_message(current[0])

        return await self.set_honeypot_channel(guild_id, channel, punishment_type, duration, role_id)

    async def remove_honeypot_channel(self, guild_id: int) -> bool:
        config = self.get_honeypot_channel(guild_id)

        if not config:
            return False

        channel_id = config[0]

        try:
            await self._delete_sticky_message(channel_id)

            with db_cursor(commit=True) as cur:
                cur.execute(
                    "DELETE FROM honeypot_channels WHERE guild_id = %s",
                    (guild_id,),
                )

                return cur.rowcount > 0

        except disnake.Forbidden:
            return False

    @commands.Cog.listener()
    async def on_message(self, message: disnake.Message):
        if not message.guild:
            return

        if self.bot.user and message.author.id == self.bot.user.id:
            return

        config = self.get_honeypot_channel(message.guild.id)

        if not config:
            return

        channel_id, punishment, duration, role_id = config

        if message.channel.id != channel_id:
            return

        reason = i18n.t("honeypot_cog.punish_reason", locale=message.guild.id)

        try:
            match punishment:
                case PunishmentType.Timeout:
                    if not 1 <= duration <= MAX_TIMEOUT:
                        return

                    await message.author.timeout(duration=duration, reason=reason,)

                case PunishmentType.Ban:
                    if duration > 0:
                        temp_bans_cog = self.bot.get_cog("TempBansCog")
                        if temp_bans_cog:
                            await temp_bans_cog.grant_temp_ban(message.guild, message.author, duration, self.bot.user.id, reason=reason)
                        else:
                            # Fallback if TempBansCog isn't loaded: ban permanently
                            await message.guild.ban(message.author, reason=reason)
                    else:
                        await message.author.kick(reason=reason)

                case PunishmentType.Role:
                    if not role_id:
                        return

                    role = message.guild.get_role(role_id) or await message.guild.fetch_role(role_id)

                    if duration > 0:
                        temp_roles_cog = self.bot.get_cog("TempRolesCog")
                        if temp_roles_cog:
                            await temp_roles_cog.grant_temp_role(message.guild, message.author, role, duration, self.bot.user.id, reason=reason)
                        else:
                            # Fallback if TempRolesCog isn't loaded: grant permanently
                            await message.author.add_roles(role, reason=reason)
                    else:
                        await message.author.add_roles(role, reason=reason)

            gid = message.guild.id
            await send_log(
                message.guild,
                i18n.t("logs_cog.titles.honeypot_triggered", locale=gid),
                color=LogColor.Moderation,
                category=LogCategory.moderation,
                fields=[
                    (i18n.t("logs_cog.fields.member", locale=gid), f"{message.author.mention} ({message.author.id})"),
                    (i18n.t("logs_cog.fields.channel", locale=gid), message.channel.mention),
                    (i18n.t("logs_cog.fields.punishment", locale=gid),
                     i18n.t(f"honeypot_cog.punishment_types.{int(punishment):02d}", locale=gid)),
                ],
            )

            await message.channel.send(f":hammer: {message.author.mention}")
            await message.delete()

        except (disnake.Forbidden, disnake.NotFound):
            return
        except disnake.HTTPException as e:
            print(e)

def setup(bot):
    bot.add_cog(HoneypotCog(bot))