import asyncio
from datetime import datetime, timezone

import disnake
from disnake.ext import commands

import i18n
from cogs.guild_logs.logs import send_log, get_audit_executor, LogColor, LogCategory
from cogs.clear import purging_channels
from constants import TECHNICAL_SUPPORT_SERVER


def _guild_id_of(guild_or_id) -> int | None:
    if isinstance(guild_or_id, disnake.Guild):
        return guild_or_id.id
    return guild_or_id


def _clip(text: str, limit: int = 1000) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _t(key: str, gid: int, **fmt) -> str:
    return i18n.t(f"logs_cog.{key}", locale=gid, **fmt)


def _fmt(gid: int, value) -> str:
    """Formats a value of a changed property for the "Changes" field."""
    if value is None or value == "":
        return "—"
    if isinstance(value, bool):
        return _t("common.yes" if value else "common.no", gid)
    if isinstance(value, (disnake.Role, disnake.abc.GuildChannel, disnake.Thread)):
        return value.mention
    if isinstance(value, datetime):
        return f"<t:{int(value.timestamp())}:f>"
    if isinstance(value, disnake.Colour):
        return f"`#{value.value:06x}`"
    if isinstance(value, disnake.Member | disnake.User):
        return value.mention
    if hasattr(value, "name") and not isinstance(value, str):  # enums (verification level, ...)
        return f"`{str(value.name).replace('_', ' ')}`"
    return "`" + _clip(str(value).replace("`", "'"), 200) + "`"


def _changes(gid: int, pairs: list[tuple[str, object, object]]) -> str:
    return "\n".join(
        f"**{_t(f'props.{key}', gid)}:** {_fmt(gid, old)} → {_fmt(gid, new)}"
        for key, old, new in pairs if old != new
    )


_CHANNEL_TYPES = {"text", "voice", "category", "news", "stage_voice", "forum", "media"}


def _channel_type(gid: int, channel) -> str:
    name = channel.type.name
    return _t(f"channel_types.{name}", gid) if name in _CHANNEL_TYPES else name.replace("_", " ")


def _mention(user, gid: int) -> str:
    return user.mention if user else _t("common.unknown", gid)


async def _executor(guild: disnake.Guild, action: disnake.AuditLogAction, target_id: int) -> str:
    return _mention(await get_audit_executor(guild, action, target_id), guild.id)


def _overwrite_targets(before, after) -> str:
    changed = [t for t in {*before.overwrites, *after.overwrites} if before.overwrites.get(t) != after.overwrites.get(t)]
    return ", ".join(t.mention for t in changed[:20])


def _permission_names(permissions: disnake.Permissions) -> set[str]:
    return {name for name, value in permissions if value}


def _humanize(names) -> str:
    return ", ".join(f"`{n.replace('_', ' ')}`" for n in sorted(names)) or "—"


class LoggingEventsCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    # ----------------- VOICE CHANNELS -----------------
    @commands.Cog.listener()
    async def on_voice_state_update(self, member: disnake.Member, before: disnake.VoiceState, after: disnake.VoiceState):
        gid = member.guild.id
        before_channel = before.channel
        after_channel = after.channel

        before_is_stage = isinstance(before_channel, disnake.StageChannel)
        after_is_stage = isinstance(after_channel, disnake.StageChannel)

        if before_channel is not None and after_channel is not None and before_channel.id == after_channel.id:
            return

        member_field = i18n.t("logs_cog.fields.member", locale=gid)
        channel_field = i18n.t("logs_cog.fields.channel", locale=gid)

        if before_channel is None and after_channel is not None:
            if after_is_stage:
                await send_log(
                    member.guild,
                    i18n.t("logs_cog.titles.stage_joined", locale=gid),
                    color=LogColor.Stage,
                    category=LogCategory.voice,
                    fields=[(member_field, f"{member.mention} ({member.id})"), (channel_field, after_channel.mention)]
                )
            else:
                await send_log(
                    member.guild,
                    i18n.t("logs_cog.titles.voice_joined", locale=gid),
                    color=LogColor.Voice,
                    category=LogCategory.voice,
                    fields=[(member_field, f"{member.mention} ({member.id})"), (channel_field, after_channel.mention)]
                )
            return

        if before_channel is not None and after_channel is None:
            if before_is_stage:
                await send_log(
                    member.guild,
                    i18n.t("logs_cog.titles.stage_left", locale=gid),
                    color=LogColor.Stage,
                    category=LogCategory.voice,
                    fields=[(member_field, f"{member.mention} ({member.id})"), (channel_field, before_channel.mention)]
                )
            else:
                await send_log(
                    member.guild,
                    i18n.t("logs_cog.titles.voice_left", locale=gid),
                    color=LogColor.Voice,
                    category=LogCategory.voice,
                    fields=[(member_field, f"{member.mention} ({member.id})"), (channel_field, before_channel.mention)]
                )
            return

        if before_channel is not None and after_channel is not None and before_channel.id != after_channel.id:
            if before_is_stage and not after_is_stage:
                await send_log(
                    member.guild,
                    i18n.t("logs_cog.titles.stage_left", locale=gid),
                    color=LogColor.Stage,
                    category=LogCategory.voice,
                    fields=[(member_field, f"{member.mention} ({member.id})"), (channel_field, before_channel.mention)]
                )
                await send_log(
                    member.guild,
                    i18n.t("logs_cog.titles.voice_joined", locale=gid),
                    color=LogColor.Voice,
                    category=LogCategory.voice,
                    fields=[(member_field, f"{member.mention} ({member.id})"), (channel_field, after_channel.mention)]
                )
            elif after_is_stage and not before_is_stage:
                await send_log(
                    member.guild,
                    i18n.t("logs_cog.titles.voice_left", locale=gid),
                    color=LogColor.Voice,
                    category=LogCategory.voice,
                    fields=[(member_field, f"{member.mention} ({member.id})"), (channel_field, before_channel.mention)]
                )
                await send_log(
                    member.guild,
                    i18n.t("logs_cog.titles.stage_joined", locale=gid),
                    color=LogColor.Stage,
                    category=LogCategory.voice,
                    fields=[(member_field, f"{member.mention} ({member.id})"), (channel_field, after_channel.mention)]
                )
            else:
                await send_log(
                    member.guild,
                    i18n.t("logs_cog.titles.voice_moved", locale=gid),
                    color=LogColor.Voice,
                    category=LogCategory.voice,
                    fields=[
                        (member_field, f"{member.mention} ({member.id})"),
                        (i18n.t("logs_cog.fields.from_channel", locale=gid), before_channel.mention),
                        (i18n.t("logs_cog.fields.to_channel", locale=gid), after_channel.mention),
                    ]
                )

    @commands.Cog.listener()
    async def on_stage_instance_create(self, stage_instance: disnake.StageInstance):
        gid = stage_instance.guild.id
        executor = await get_audit_executor(
            stage_instance.guild, disnake.AuditLogAction.stage_instance_create, stage_instance.channel_id
        )
        unknown = i18n.t("logs_cog.common.unknown", locale=gid)
        await send_log(
            stage_instance.guild,
            i18n.t("logs_cog.titles.stage_opened", locale=gid),
            color=LogColor.Stage,
            category=LogCategory.voice,
            fields=[
                (i18n.t("logs_cog.fields.channel", locale=gid),
                 stage_instance.channel.mention if stage_instance.channel else str(stage_instance.channel_id)),
                (i18n.t("logs_cog.fields.topic", locale=gid),
                 stage_instance.topic or i18n.t("logs_cog.common.dash", locale=gid)),
                (i18n.t("logs_cog.fields.opened_by", locale=gid), executor.mention if executor else unknown),
            ]
        )

    @commands.Cog.listener()
    async def on_stage_instance_delete(self, stage_instance: disnake.StageInstance):
        gid = stage_instance.guild.id
        executor = await get_audit_executor(
            stage_instance.guild, disnake.AuditLogAction.stage_instance_delete, stage_instance.channel_id
        )
        unknown = i18n.t("logs_cog.common.unknown", locale=gid)
        await send_log(
            stage_instance.guild,
            i18n.t("logs_cog.titles.stage_closed", locale=gid),
            color=LogColor.Stage,
            category=LogCategory.voice,
            fields=[
                (i18n.t("logs_cog.fields.channel", locale=gid),
                 stage_instance.channel.mention if stage_instance.channel else str(stage_instance.channel_id)),
                (i18n.t("logs_cog.fields.closed_by", locale=gid), executor.mention if executor else unknown),
            ]
        )

    @commands.Cog.listener()
    async def on_stage_instance_update(self, before: disnake.StageInstance, after: disnake.StageInstance):
        if before.topic == after.topic:
            return
        gid = before.guild.id
        executor = await get_audit_executor(
            after.guild, disnake.AuditLogAction.stage_instance_update, after.channel_id
        )
        dash = i18n.t("logs_cog.common.dash", locale=gid)
        unknown = i18n.t("logs_cog.common.unknown", locale=gid)
        await send_log(
            before.guild,
            i18n.t("logs_cog.titles.stage_updated", locale=gid),
            color=LogColor.Stage,
            category=LogCategory.voice,
            fields=[
                (i18n.t("logs_cog.fields.channel", locale=gid),
                 after.channel.mention if after.channel else str(after.channel_id)),
                (i18n.t("logs_cog.fields.old_topic", locale=gid), before.topic or dash),
                (i18n.t("logs_cog.fields.new_topic", locale=gid), after.topic or dash),
                (i18n.t("logs_cog.fields.updated_by", locale=gid), executor.mention if executor else unknown),
            ]
        )

    # ----------------- MESSAGES -----------------
    @commands.Cog.listener()
    async def on_message(self, message: disnake.Message):
        if message.author.bot:
            return

        if not isinstance(message.channel, disnake.DMChannel):
            return

        print(f"{message.author} ({message.author.id}): {message.content}")

        gid = TECHNICAL_SUPPORT_SERVER
        await send_log(
            gid,
            i18n.t("logs_cog.titles.dm_received", locale=gid),
            color=LogColor.Bot,
            fields=[
                (i18n.t("logs_cog.fields.member", locale=gid), str(message.author.mention)),
                (i18n.t("logs_cog.fields.text", locale=gid), str(message.content)),
                (i18n.t("logs_cog.fields.attachments", locale=gid),
                 str(message.attachments) or i18n.t("logs_cog.common.dash", locale=gid)),
            ]
        )

    @commands.Cog.listener()
    async def on_raw_message_edit(self, payload: disnake.RawMessageUpdateEvent):
        gid = payload.guild_id
        data = payload.data or {}

        if "content" not in data:
            return  # text not changed

        new_content = data.get("content", "")
        cached = payload.cached_message

        if cached is not None:
            if cached.author.bot:
                return
            if cached.content == new_content:
                return
            before_content = cached.content
            author_display = f"{cached.author.mention} ({cached.author.id})"
        else:
            author_data = data.get("author") or {}
            if author_data.get("bot"):
                return
            author_id = author_data.get("id")
            author_display = f"<@{author_id}>" if author_id else i18n.t("logs_cog.common.unknown_not_cached", locale=gid)
            before_content = i18n.t("logs_cog.common.content_not_cached", locale=gid)

        def trunc(text: str) -> str:
            text = text or i18n.t("logs_cog.common.dash", locale=gid)
            return text if len(text) <= 1000 else text[:1000] + "…"

        channel = self.bot.get_channel(payload.channel_id)
        channel_display = channel.mention if channel is not None and hasattr(channel, "mention") else str(payload.channel_id)
        jump_url = f"https://discord.com/channels/{payload.guild_id or '@me'}/{payload.channel_id}/{payload.message_id}"

        await send_log(
            payload.guild_id,
            i18n.t("logs_cog.titles.message_edited", locale=gid),
            color=LogColor.Message,
            category=LogCategory.messages,
            fields=[
                (i18n.t("logs_cog.fields.author", locale=gid), author_display),
                (i18n.t("logs_cog.fields.channel", locale=gid), channel_display),
                (i18n.t("logs_cog.fields.before", locale=gid), trunc(before_content)),
                (i18n.t("logs_cog.fields.after", locale=gid), trunc(new_content)),
                (i18n.t("logs_cog.fields.link", locale=gid), i18n.t("logs_cog.common.jump_to_message", locale=gid, jump_url=jump_url)),
            ]
        )

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, payload: disnake.RawBulkMessageDeleteEvent):
        if payload.channel_id in purging_channels or payload.guild_id is None:
            return  # /clear already logs this

        guild = self.bot.get_guild(payload.guild_id)
        if guild is None:
            return

        gid = guild.id
        await send_log(
            guild,
            _t("titles.messages_bulk_deleted", gid),
            color=LogColor.Message,
            category=LogCategory.messages,
            fields=[
                (_t("fields.channel", gid), f"<#{payload.channel_id}>"),
                (_t("fields.count", gid), str(len(payload.message_ids))),
            ],
        )

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: disnake.RawMessageDeleteEvent):
        if payload.channel_id in purging_channels:
            return  # part of /clear — already logged

        gid = payload.guild_id
        message = payload.cached_message

        if message is not None and message.author.bot:
            return

        def trunc(text: str) -> str:
            text = text or i18n.t("logs_cog.common.dash", locale=gid)
            return text if len(text) <= 1000 else text[:1000] + "…"

        channel = self.bot.get_channel(payload.channel_id)
        channel_display = channel.mention if channel is not None and hasattr(channel, "mention") else str(payload.channel_id)

        if message is None:
            await send_log(
                payload.guild_id,
                i18n.t("logs_cog.titles.message_deleted", locale=gid),
                color=LogColor.Message,
                category=LogCategory.messages,
                fields=[
                    (i18n.t("logs_cog.fields.author", locale=gid), i18n.t("logs_cog.common.unknown_not_cached", locale=gid)),
                    (i18n.t("logs_cog.fields.channel", locale=gid), channel_display),
                    (i18n.t("logs_cog.fields.content", locale=gid), i18n.t("logs_cog.common.content_not_cached", locale=gid)),
                    (i18n.t("logs_cog.fields.deleted_by", locale=gid), i18n.t("logs_cog.common.unknown", locale=gid)),
                ]
            )
            return

        await asyncio.sleep(1)

        executor = None
        if payload.guild_id is not None:
            guild = self.bot.get_guild(payload.guild_id)
            executor = await get_audit_executor(
                guild, disnake.AuditLogAction.message_delete, message.author.id, max_age_seconds=10
            )

        deleted_by_text = (
            executor.mention if executor and executor.id != message.author.id
            else i18n.t("logs_cog.common.message_author", locale=gid)
        )

        await send_log(
            payload.guild_id,
            i18n.t("logs_cog.titles.message_deleted", locale=gid),
            color=LogColor.Message,
            category=LogCategory.messages,
            fields=[
                (i18n.t("logs_cog.fields.author", locale=gid), f"{message.author.mention} ({message.author.id})"),
                (i18n.t("logs_cog.fields.channel", locale=gid), channel_display),
                (i18n.t("logs_cog.fields.content", locale=gid), trunc(message.content)),
                (i18n.t("logs_cog.fields.deleted_by", locale=gid), deleted_by_text),
            ]
        )

    # ----------------- GUILD MEMBERS -----------------
    @commands.Cog.listener()
    async def on_member_join(self, member: disnake.Member):
        gid = member.guild.id
        await send_log(
            member.guild,
            i18n.t("logs_cog.titles.member_joined", locale=gid),
            color=LogColor.Member,
            category=LogCategory.members,
            fields=[
                (i18n.t("logs_cog.fields.member", locale=gid), f"{member.mention} ({member.id})"),
                (i18n.t("logs_cog.fields.account_created", locale=gid), f"<t:{int(member.created_at.timestamp())}:R>"),
            ],
            thumbnail_url=member.display_avatar.url
        )

    @commands.Cog.listener()
    async def on_member_remove(self, member: disnake.Member):
        guild = member.guild
        gid = guild.id
        await asyncio.sleep(1.5)

        kicker = await get_audit_executor(guild, disnake.AuditLogAction.kick, member.id)
        if kicker is not None:
            await send_log(
                guild,
                i18n.t("logs_cog.titles.member_kicked", locale=gid),
                color=LogColor.Moderation,
                category=LogCategory.moderation,
                fields=[
                    (i18n.t("logs_cog.fields.member", locale=gid), f"{member} ({member.id})"),
                    (i18n.t("logs_cog.fields.kicked_by", locale=gid), f"{kicker.mention} ({kicker.id})"),
                ],
                thumbnail_url=member.display_avatar.url
            )
            return

        banner = await get_audit_executor(guild, disnake.AuditLogAction.ban, member.id)
        if banner is not None:
            return  # on_member_ban log this

        await send_log(
            guild,
            i18n.t("logs_cog.titles.member_left", locale=gid),
            color=LogColor.Member,
            category=LogCategory.members,
            fields=[(i18n.t("logs_cog.fields.member", locale=gid), f"{member} ({member.id})")],
            thumbnail_url=member.display_avatar.url
        )

    @commands.Cog.listener()
    async def on_member_ban(self, guild: disnake.Guild, user: disnake.User):
        gid = guild.id
        executor = await get_audit_executor(guild, disnake.AuditLogAction.ban, user.id)
        await send_log(
            guild,
            i18n.t("logs_cog.titles.member_banned", locale=gid),
            color=LogColor.Moderation,
            category=LogCategory.moderation,
            fields=[
                (i18n.t("logs_cog.fields.member", locale=gid), f"{user} ({user.id})"),
                (i18n.t("logs_cog.fields.banned_by", locale=gid),
                 executor.mention if executor else i18n.t("logs_cog.common.unknown", locale=gid)),
            ],
            thumbnail_url=user.display_avatar.url
        )

    @commands.Cog.listener()
    async def on_member_unban(self, guild: disnake.Guild, user: disnake.User):
        gid = guild.id
        executor = await get_audit_executor(guild, disnake.AuditLogAction.unban, user.id)
        await send_log(
            guild,
            i18n.t("logs_cog.titles.member_unbanned", locale=gid),
            color=LogColor.Moderation,
            category=LogCategory.moderation,
            fields=[
                (i18n.t("logs_cog.fields.member", locale=gid), f"{user} ({user.id})"),
                (i18n.t("logs_cog.fields.unbanned_by", locale=gid),
                 executor.mention if executor else i18n.t("logs_cog.common.unknown", locale=gid)),
            ],
            thumbnail_url=user.display_avatar.url
        )

    @commands.Cog.listener()
    async def on_member_update(self, before: disnake.Member, after: disnake.Member):
        guild = after.guild
        gid = guild.id

        if before.nick != after.nick:
            executor = await get_audit_executor(guild, disnake.AuditLogAction.member_update, after.id)
            await send_log(
                guild,
                i18n.t("logs_cog.titles.nickname_changed", locale=gid),
                color=LogColor.Member,
                category=LogCategory.members,
                fields=[
                    (i18n.t("logs_cog.fields.member", locale=gid), f"{after.mention} ({after.id})"),
                    (i18n.t("logs_cog.fields.old_nickname", locale=gid), before.nick or before.name),
                    (i18n.t("logs_cog.fields.new_nickname", locale=gid), after.nick or after.name),
                    (i18n.t("logs_cog.fields.changed_by_nickname", locale=gid),
                     executor.mention if executor else i18n.t("logs_cog.common.unknown_or_self", locale=gid)),
                ]
            )

        if set(before.roles) != set(after.roles):
            added = [r for r in after.roles if r not in before.roles]
            removed = [r for r in before.roles if r not in after.roles]
            executor = await get_audit_executor(guild, disnake.AuditLogAction.member_role_update, after.id)
            dash = i18n.t("logs_cog.common.dash", locale=gid)
            await send_log(
                guild,
                i18n.t("logs_cog.titles.roles_updated", locale=gid),
                color=LogColor.Member,
                category=LogCategory.roles,
                fields=[
                    (i18n.t("logs_cog.fields.member", locale=gid), f"{after.mention} ({after.id})"),
                    (i18n.t("logs_cog.fields.added", locale=gid), ", ".join(r.mention for r in added) if added else dash),
                    (i18n.t("logs_cog.fields.removed", locale=gid), ", ".join(r.mention for r in removed) if removed else dash),
                    (i18n.t("logs_cog.fields.changed_by_roles", locale=gid),
                     executor.mention if executor else i18n.t("logs_cog.common.unknown", locale=gid)),
                ]
            )

        before_timeout = before.current_timeout
        after_timeout = after.current_timeout
        now = datetime.now(timezone.utc)

        before_muted = before_timeout is not None and before_timeout > now
        after_muted = after_timeout is not None and after_timeout > now

        if not before_muted and after_muted:
            executor = await get_audit_executor(guild, disnake.AuditLogAction.member_update, after.id)
            await send_log(
                guild,
                i18n.t("logs_cog.titles.member_muted", locale=gid),
                color=LogColor.Moderation,
                category=LogCategory.moderation,
                fields=[
                    (i18n.t("logs_cog.fields.member", locale=gid), f"{after.mention} ({after.id})"),
                    (i18n.t("logs_cog.fields.before", locale=gid), f"<t:{int(after_timeout.timestamp())}:f>"),
                    (i18n.t("logs_cog.fields.muted_by", locale=gid),
                     executor.mention if executor else i18n.t("logs_cog.common.unknown", locale=gid)),
                ]
            )
        elif before_muted and not after_muted:
            executor = await get_audit_executor(guild, disnake.AuditLogAction.member_update, after.id)
            await send_log(
                guild,
                i18n.t("logs_cog.titles.member_unmuted", locale=gid),
                color=LogColor.Moderation,
                category=LogCategory.moderation,
                fields=[
                    (i18n.t("logs_cog.fields.member", locale=gid), f"{after.mention} ({after.id})"),
                    (i18n.t("logs_cog.fields.unmuted_by", locale=gid),
                     executor.mention if executor else i18n.t("logs_cog.common.unknown_or_expired", locale=gid)),
                ]
            )

    # ----------------- COMMAND USAGE -----------------
    @commands.Cog.listener()
    async def on_slash_command_completion(self, inter: disnake.ApplicationCommandInteraction):
        gid = inter.guild_id

        if "key" in inter.application_command.qualified_name: #Do not log secret information
            options_text = i18n.t("logs_cog.common.dash", locale=gid)
        else:
            options_text = ", ".join(
                f"{k}: {v}" for k, v in inter.filled_options.items()
            ) if inter.filled_options else i18n.t("logs_cog.common.dash", locale=gid)

        await send_log(
            inter.guild,
            i18n.t("logs_cog.titles.command_used", locale=gid),
            color=LogColor.Command,
            category=LogCategory.commands,
            fields=[
                (i18n.t("logs_cog.fields.command", locale=gid), f"/{inter.application_command.qualified_name}"),
                (i18n.t("logs_cog.fields.user", locale=gid), f"{inter.author.mention} ({inter.author.id})"),
                (i18n.t("logs_cog.fields.channel", locale=gid),
                 inter.channel.mention if hasattr(inter.channel, "mention") else str(inter.channel.id)),
                (i18n.t("logs_cog.fields.params", locale=gid), options_text),
            ]
        )

    # ----------------- BOT ADDED / REMOVED -----------------
    # ----------------- CHANNELS -----------------
    @commands.Cog.listener()
    async def on_guild_channel_create(self, channel: disnake.abc.GuildChannel):
        guild, gid = channel.guild, channel.guild.id
        executor = await get_audit_executor(guild, disnake.AuditLogAction.channel_create, channel.id)
        if executor and executor.id == self.bot.user.id:
            return  # created by the bot itself (temporary voice channels)

        fields = [
            (_t("fields.channel", gid), f"{channel.mention} ({channel.id})"),
            (_t("fields.type", gid), _channel_type(gid, channel)),
        ]
        if channel.category:
            fields.append((_t("fields.category", gid), channel.category.name))
        fields.append((_t("fields.created_by", gid), _mention(executor, gid)))
        await send_log(guild, _t("titles.channel_created", gid), color=LogColor.Channel,
                       category=LogCategory.channels, fields=fields)

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: disnake.abc.GuildChannel):
        guild, gid = channel.guild, channel.guild.id
        executor = await get_audit_executor(guild, disnake.AuditLogAction.channel_delete, channel.id)
        if executor and executor.id == self.bot.user.id:
            return  # deleted by the bot itself (temporary voice channels)

        fields = [
            (_t("fields.name", gid), f"{channel.name} ({channel.id})"),
            (_t("fields.type", gid), _channel_type(gid, channel)),
        ]
        if channel.category:
            fields.append((_t("fields.category", gid), channel.category.name))
        fields.append((_t("fields.deleted_by", gid), _mention(executor, gid)))
        await send_log(guild, _t("titles.channel_deleted", gid), color=LogColor.Moderation,
                       category=LogCategory.channels, fields=fields)

    @commands.Cog.listener()
    async def on_guild_channel_update(self, before: disnake.abc.GuildChannel, after: disnake.abc.GuildChannel):
        guild, gid = after.guild, after.guild.id
        pairs = [
            ("name", before.name, after.name),
            ("category", before.category.name if before.category else None, after.category.name if after.category else None),
            ("topic", getattr(before, "topic", None), getattr(after, "topic", None)),
            ("slowmode", getattr(before, "slowmode_delay", None), getattr(after, "slowmode_delay", None)),
            ("nsfw", getattr(before, "nsfw", None), getattr(after, "nsfw", None)),
            ("bitrate", getattr(before, "bitrate", None), getattr(after, "bitrate", None)),
            ("user_limit", getattr(before, "user_limit", None), getattr(after, "user_limit", None)),
        ]
        text = _changes(gid, pairs)
        overwrites = _overwrite_targets(before, after)

        if not text and not overwrites:
            return  # position changes and the like are too noisy

        fields = [(_t("fields.channel", gid), f"{after.mention} ({after.id})")]
        if text:
            fields.append((_t("fields.changes", gid), _clip(text)))
        if overwrites:
            fields.append((_t("props.overwrites", gid), _clip(overwrites)))
        executor = await get_audit_executor(guild, disnake.AuditLogAction.channel_update, after.id)
        if executor and executor.id == self.bot.user.id:
            return  # the bot's own edits are logged by the feature that made them

        fields.append((_t("fields.updated_by", gid), _mention(executor, gid)))
        await send_log(guild, _t("titles.channel_updated", gid), color=LogColor.Channel,
                       category=LogCategory.channels, fields=fields)

    # ----------------- SERVER ROLES -----------------
    @commands.Cog.listener()
    async def on_guild_role_create(self, role: disnake.Role):
        guild, gid = role.guild, role.guild.id
        await send_log(
            guild, _t("titles.role_created", gid), color=LogColor.Member, category=LogCategory.roles,
            fields=[
                (_t("fields.role", gid), f"{role.mention} ({role.id})"),
                (_t("fields.created_by", gid), await _executor(guild, disnake.AuditLogAction.role_create, role.id)),
            ],
        )

    @commands.Cog.listener()
    async def on_guild_role_delete(self, role: disnake.Role):
        guild, gid = role.guild, role.guild.id
        await send_log(
            guild, _t("titles.role_deleted", gid), color=LogColor.Moderation, category=LogCategory.roles,
            fields=[
                (_t("fields.name", gid), f"{role.name} ({role.id})"),
                (_t("props.color", gid), _fmt(gid, role.colour)),
                (_t("fields.deleted_by", gid), await _executor(guild, disnake.AuditLogAction.role_delete, role.id)),
            ],
        )

    @commands.Cog.listener()
    async def on_guild_role_update(self, before: disnake.Role, after: disnake.Role):
        guild, gid = after.guild, after.guild.id
        text = _changes(gid, [
            ("name", before.name, after.name),
            ("color", before.colour, after.colour),
            ("hoisted", before.hoist, after.hoist),
            ("mentionable", before.mentionable, after.mentionable),
        ])
        added = _permission_names(after.permissions) - _permission_names(before.permissions)
        removed = _permission_names(before.permissions) - _permission_names(after.permissions)

        if not (text or added or removed):
            return

        fields = [(_t("fields.role", gid), f"{after.mention} ({after.id})")]
        if text:
            fields.append((_t("fields.changes", gid), _clip(text)))
        if added:
            fields.append((_t("props.permissions_added", gid), _clip(_humanize(added))))
        if removed:
            fields.append((_t("props.permissions_removed", gid), _clip(_humanize(removed))))
        fields.append((_t("fields.updated_by", gid), await _executor(guild, disnake.AuditLogAction.role_update, after.id)))
        await send_log(guild, _t("titles.role_updated", gid), color=LogColor.Member,
                       category=LogCategory.roles, fields=fields)

    # ----------------- SERVER -----------------
    @commands.Cog.listener()
    async def on_guild_update(self, before: disnake.Guild, after: disnake.Guild):
        gid = after.id
        text = _changes(gid, [
            ("name", before.name, after.name),
            ("description", before.description, after.description),
            ("owner", before.owner, after.owner),
            ("verification", before.verification_level, after.verification_level),
            ("content_filter", before.explicit_content_filter, after.explicit_content_filter),
            ("notifications", before.default_notifications, after.default_notifications),
            ("afk_channel", before.afk_channel, after.afk_channel),
            ("afk_timeout", before.afk_timeout, after.afk_timeout),
            ("system_channel", before.system_channel, after.system_channel),
            ("icon", before.icon.key if before.icon else None, after.icon.key if after.icon else None),
            ("banner", before.banner.key if before.banner else None, after.banner.key if after.banner else None),
        ])
        if not text:
            return

        await send_log(
            after, _t("titles.server_updated", gid), color=LogColor.Server, category=LogCategory.server,
            thumbnail_url=after.icon.url if after.icon else None,
            fields=[
                (_t("fields.changes", gid), _clip(text)),
                (_t("fields.updated_by", gid), await _executor(after, disnake.AuditLogAction.guild_update, after.id)),
            ],
        )

    @commands.Cog.listener()
    async def on_guild_emojis_update(self, guild: disnake.Guild, before, after):
        gid = guild.id
        old, new = {e.id: e for e in before}, {e.id: e for e in after}
        added = [str(e) for i, e in new.items() if i not in old]
        removed = [f"`:{e.name}:`" for i, e in old.items() if i not in new]
        renamed = [f"{e} `:{old[i].name}:` → `:{e.name}:`" for i, e in new.items() if i in old and old[i].name != e.name]

        fields = []
        if added:
            fields.append((_t("fields.added", gid), _clip(" ".join(added))))
        if removed:
            fields.append((_t("fields.removed", gid), _clip(" ".join(removed))))
        if renamed:
            fields.append((_t("fields.renamed", gid), _clip("\n".join(renamed))))
        if fields:
            await send_log(guild, _t("titles.emojis_updated", gid), color=LogColor.Server,
                           category=LogCategory.server, fields=fields)

    @commands.Cog.listener()
    async def on_guild_stickers_update(self, guild: disnake.Guild, before, after):
        gid = guild.id
        old, new = {s.id: s for s in before}, {s.id: s for s in after}
        added = [f"`{s.name}`" for i, s in new.items() if i not in old]
        removed = [f"`{s.name}`" for i, s in old.items() if i not in new]
        renamed = [f"`{old[i].name}` → `{s.name}`" for i, s in new.items() if i in old and old[i].name != s.name]

        fields = []
        if added:
            fields.append((_t("fields.added", gid), _clip(", ".join(added))))
        if removed:
            fields.append((_t("fields.removed", gid), _clip(", ".join(removed))))
        if renamed:
            fields.append((_t("fields.renamed", gid), _clip("\n".join(renamed))))
        if fields:
            await send_log(guild, _t("titles.stickers_updated", gid), color=LogColor.Server,
                           category=LogCategory.server, fields=fields)

    # ----------------- INVITES -----------------
    @commands.Cog.listener()
    async def on_invite_create(self, invite: disnake.Invite):
        guild = invite.guild
        if not isinstance(guild, disnake.Guild):
            return
        gid = guild.id
        expires = f"<t:{int(invite.expires_at.timestamp())}:R>" if invite.expires_at else _t("common.never", gid)
        await send_log(
            guild, _t("titles.invite_created", gid), color=LogColor.Member, category=LogCategory.invites,
            fields=[
                (_t("fields.code", gid), f"`{invite.code}`"),
                (_t("fields.channel", gid), invite.channel.mention if invite.channel else "—"),
                (_t("fields.inviter", gid), invite.inviter.mention if invite.inviter else _t("common.unknown", gid)),
                (_t("fields.max_uses", gid), str(invite.max_uses) if invite.max_uses else _t("common.unlimited", gid)),
                (_t("fields.expires", gid), expires),
                (_t("fields.temporary", gid), _t("common.yes" if invite.temporary else "common.no", gid)),
            ],
        )

    @commands.Cog.listener()
    async def on_invite_delete(self, invite: disnake.Invite):
        guild = invite.guild
        if not isinstance(guild, disnake.Guild):
            return
        gid = guild.id
        await send_log(
            guild, _t("titles.invite_deleted", gid), color=LogColor.Moderation, category=LogCategory.invites,
            fields=[
                (_t("fields.code", gid), f"`{invite.code}`"),
                (_t("fields.channel", gid), invite.channel.mention if invite.channel else "—"),
            ],
        )

    # ----------------- THREADS -----------------
    @commands.Cog.listener()
    async def on_thread_create(self, thread: disnake.Thread):
        guild, gid = thread.guild, thread.guild.id
        owner = thread.owner or (guild.get_member(thread.owner_id) if thread.owner_id else None)
        await send_log(
            guild, _t("titles.thread_created", gid), color=LogColor.Channel, category=LogCategory.threads,
            fields=[
                (_t("fields.thread", gid), f"{thread.mention} ({thread.id})"),
                (_t("fields.channel", gid), thread.parent.mention if thread.parent else "—"),
                (_t("fields.created_by", gid), owner.mention if owner else _t("common.unknown", gid)),
            ],
        )

    @commands.Cog.listener()
    async def on_thread_delete(self, thread: disnake.Thread):
        guild, gid = thread.guild, thread.guild.id
        await send_log(
            guild, _t("titles.thread_deleted", gid), color=LogColor.Moderation, category=LogCategory.threads,
            fields=[
                (_t("fields.name", gid), f"{thread.name} ({thread.id})"),
                (_t("fields.channel", gid), thread.parent.mention if thread.parent else "—"),
                (_t("fields.deleted_by", gid), await _executor(guild, disnake.AuditLogAction.thread_delete, thread.id)),
            ],
        )

    @commands.Cog.listener()
    async def on_thread_update(self, before: disnake.Thread, after: disnake.Thread):
        guild, gid = after.guild, after.guild.id
        text = _changes(gid, [
            ("name", before.name, after.name),
            ("archived", before.archived, after.archived),
            ("locked", before.locked, after.locked),
        ])
        if not text:
            return
        await send_log(
            guild, _t("titles.thread_updated", gid), color=LogColor.Channel, category=LogCategory.threads,
            fields=[
                (_t("fields.thread", gid), f"{after.mention} ({after.id})"),
                (_t("fields.changes", gid), _clip(text)),
            ],
        )

    # ----------------- SCHEDULED EVENTS -----------------
    @staticmethod
    def _event_location(event: disnake.GuildScheduledEvent) -> str | None:
        metadata = event.entity_metadata
        return getattr(metadata, "location", None) or (event.channel.mention if getattr(event, "channel", None) else None)

    @commands.Cog.listener()
    async def on_guild_scheduled_event_create(self, event: disnake.GuildScheduledEvent):
        guild, gid = event.guild, event.guild.id
        await send_log(
            guild, _t("titles.event_created", gid), color=LogColor.Server, category=LogCategory.events,
            fields=[
                (_t("fields.name", gid), f"{event.name} ({event.id})"),
                (_t("props.start", gid), f"<t:{int(event.scheduled_start_time.timestamp())}:f>"),
                (_t("props.location", gid), self._event_location(event) or "—"),
                (_t("fields.created_by", gid), event.creator.mention if event.creator else _t("common.unknown", gid)),
            ],
        )

    @commands.Cog.listener()
    async def on_guild_scheduled_event_delete(self, event: disnake.GuildScheduledEvent):
        guild, gid = event.guild, event.guild.id
        await send_log(
            guild, _t("titles.event_deleted", gid), color=LogColor.Moderation, category=LogCategory.events,
            fields=[
                (_t("fields.name", gid), f"{event.name} ({event.id})"),
                (_t("fields.deleted_by", gid), await _executor(guild, disnake.AuditLogAction.guild_scheduled_event_delete, event.id)),
            ],
        )

    @commands.Cog.listener()
    async def on_guild_scheduled_event_update(self, before: disnake.GuildScheduledEvent, after: disnake.GuildScheduledEvent):
        guild, gid = after.guild, after.guild.id
        text = _changes(gid, [
            ("name", before.name, after.name),
            ("description", before.description, after.description),
            ("start", before.scheduled_start_time, after.scheduled_start_time),
            ("location", self._event_location(before), self._event_location(after)),
            ("status", before.status, after.status),
        ])
        if not text:
            return
        await send_log(
            guild, _t("titles.event_updated", gid), color=LogColor.Server, category=LogCategory.events,
            fields=[
                (_t("fields.name", gid), f"{after.name} ({after.id})"),
                (_t("fields.changes", gid), _clip(text)),
            ],
        )

    @commands.Cog.listener()
    async def on_guild_join(self, guild: disnake.Guild):
        gid = guild.id
        await send_log(
            guild,
            i18n.t("logs_cog.titles.bot_added", locale=gid),
            color=LogColor.Bot,
            fields=[
                (i18n.t("logs_cog.fields.server", locale=gid), f"{guild.name} ({guild.id})"),
                (i18n.t("logs_cog.fields.members_count", locale=gid), str(guild.member_count)),
            ]
        )

        await send_log(
            TECHNICAL_SUPPORT_SERVER,
            i18n.t("logs_cog.titles.bot_added", guild_id=TECHNICAL_SUPPORT_SERVER),
            color=LogColor.Bot,
            fields=[
                (i18n.t("logs_cog.fields.server", guild_id=TECHNICAL_SUPPORT_SERVER), f"{guild.name} ({guild.id})"),
                (i18n.t("logs_cog.fields.members_count", guild_id=TECHNICAL_SUPPORT_SERVER), str(guild.member_count)),
            ]
        )

    @commands.Cog.listener()
    async def on_guild_remove(self, guild: disnake.Guild):
        gid = guild.id
        await send_log(
            guild,
            i18n.t("logs_cog.titles.bot_removed", locale=gid),
            color=LogColor.Bot,
            fields=[(i18n.t("logs_cog.fields.server", locale=gid), f"{guild.name} ({guild.id})")]
        )

