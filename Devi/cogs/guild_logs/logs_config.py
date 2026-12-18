from __future__ import annotations

import disnake
from disnake.ext import commands

import i18n
from cogs.guild_logs.logs import (
    CATEGORY_ORDER,
    LogCategory,
    category_component_emoji,
    category_emoji,
    get_enabled_categories,
    get_log_channel_id,
    remove_log_channel,
    send_log,
    set_enabled_categories,
    set_log_channel_id,
)
from discord_i18n import localized
from emojis import get_component_emoji
from permissions import Permission, has_permissions, require_permissions

_MANAGE = [{Permission.ManageLogs: True}, {disnake.Permissions(manage_guild=True): True}]
_CATEGORIES_FIELD_ID = "log_categories"
_CHANNEL_FIELD_ID = "log_channel"


def _t(key: str, gid: int, **fmt) -> str:
    return i18n.t(f"logs_cog.{key}", locale=gid, **fmt)


def _cat_name(category: LogCategory, gid: int) -> str:
    return _t(f"categories.{category.value}.name", gid)


def _cat_desc(category: LogCategory, gid: int) -> str:
    return _t(f"categories.{category.value}.description", gid)


def _cat_list(categories, gid: int) -> str:
    return ", ".join(
        f"{category_emoji(c)} {_cat_name(c, gid)}" for c in CATEGORY_ORDER if c in categories
    ) or "—"


def _allowed(inter: disnake.Interaction) -> bool:
    """Permissions are re-checked on every click, like the commands do."""
    member = inter.author
    return member.guild_permissions.manage_guild or has_permissions(member, inter.channel, Permission.ManageLogs)


class _CategoriesModal(disnake.ui.Modal):
    """A multi-select of every category: selected = written to the log channel."""

    def __init__(self, view: "LogsView"):
        gid = view.gid
        enabled = set(get_enabled_categories(gid))
        options = [
            disnake.SelectOption(
                label=_cat_name(c, gid)[:100],
                value=c.value,
                description=_cat_desc(c, gid)[:100],
                emoji=category_component_emoji(c),
                default=c in enabled,
            )
            for c in CATEGORY_ORDER
        ]
        super().__init__(
            title=_t("config.modal_title", gid)[:45],
            components=[
                disnake.ui.Label(
                    _t("config.modal_label", gid)[:45],
                    disnake.ui.StringSelect(
                        custom_id=_CATEGORIES_FIELD_ID,
                        placeholder=_t("config.modal_placeholder", gid)[:100],
                        options=options,
                        min_values=0,
                        max_values=len(options),
                        required=False,
                    ),
                    description=_t("config.modal_hint", gid)[:100],
                ),
            ],
            timeout=600,
        )
        self.view = view

    async def callback(self, inter: disnake.ModalInteraction):
        if not _allowed(inter):
            return await inter.response.send_message(_t("config.no_access", inter.guild_id), ephemeral=True)

        picked = inter.values.get(_CATEGORIES_FIELD_ID) or []
        valid = {LogCategory(value) for value in picked if value in LogCategory._value2member_map_}
        return await self.view.apply_categories(inter, valid)


class _ChannelModal(disnake.ui.Modal):
    """A channel picker; leaving it empty turns the logs off."""

    def __init__(self, view: "LogsView"):
        gid = view.gid
        current = view.origin.guild.get_channel(get_log_channel_id(gid) or 0)
        super().__init__(
            title=_t("config.channel_modal_title", gid)[:45],
            components=[
                disnake.ui.Label(
                    _t("config.channel_modal_label", gid)[:45],
                    disnake.ui.ChannelSelect(
                        custom_id=_CHANNEL_FIELD_ID,
                        channel_types=[disnake.ChannelType.text, disnake.ChannelType.news],
                        min_values=0,
                        max_values=1,
                        required=False,
                        default_values=[current] if current else None,
                    ),
                    description=_t("config.channel_modal_hint", gid)[:100],
                ),
            ],
            timeout=600,
        )
        self.view = view

    async def callback(self, inter: disnake.ModalInteraction):
        if not _allowed(inter):
            return await inter.response.send_message(_t("config.no_access", inter.guild_id), ephemeral=True)

        picked = inter.values.get(_CHANNEL_FIELD_ID) or []
        channel = inter.guild.get_channel(int(picked[0])) if picked else None
        return await self.view.apply_channel(inter, channel)


class LogsView(disnake.ui.View):
    def __init__(self, origin: disnake.ApplicationCommandInteraction):
        super().__init__(timeout=600)
        self.origin = origin
        self.gid = origin.guild_id
        self._build()

    def _build(self) -> None:
        self.clear_items()
        enabled = len(get_enabled_categories(self.gid))
        total = len(CATEGORY_ORDER)

        buttons = (
            ("btn_edit", "writing", disnake.ButtonStyle.primary, self._edit, False),
            ("btn_channel", "map", disnake.ButtonStyle.secondary, self._channel, False),
            ("btn_enable_all", "mark", disnake.ButtonStyle.success, self._enable_all, enabled == total),
            ("btn_disable_all", "no", disnake.ButtonStyle.danger, self._disable_all, enabled == 0),
        )
        for key, emoji, style, handler, disabled in buttons:
            button = disnake.ui.Button(
                label=_t(f"config.{key}", self.gid)[:80],
                style=style,
                emoji=get_component_emoji(emoji),
                disabled=disabled,
            )
            button.callback = handler
            self.add_item(button)

    def embed(self) -> disnake.Embed:
        gid = self.gid
        enabled = get_enabled_categories(gid)
        disabled = [c for c in CATEGORY_ORDER if c not in enabled]
        total = len(CATEGORY_ORDER)

        channel_id = get_log_channel_id(gid)
        channel_line = (
            _t("config.channel_set", gid, channel=f"<#{channel_id}>")
            if channel_id else _t("config.channel_missing", gid)
        )

        def block(categories: list[LogCategory]) -> str:
            if not categories:
                return f"-# *{_t('config.none', gid)}*"
            return "\n".join(
                f"{category_emoji(c)} **{_cat_name(c, gid)}**\n-# {_cat_desc(c, gid)}" for c in categories
            )

        description = "\n".join([
            f"## {_t('config.title', gid)}",
            f"-# {_t('config.subtitle', gid)}",
            "",
            channel_line,
            "",
            f"### {_t('config.enabled_title', gid, count=len(enabled), total=total)}",
            block(enabled),
            "",
            f"### {_t('config.disabled_title', gid, count=len(disabled), total=total)}",
            block(disabled),
            "",
            f"-# {_t('config.always_note', gid)}",
        ])

        return disnake.Embed(description=description, color=disnake.Color.purple())

    async def interaction_check(self, inter: disnake.MessageInteraction) -> bool:
        if inter.author.id == self.origin.author.id and _allowed(inter):
            return True
        await inter.response.send_message(_t("config.no_access", self.gid), ephemeral=True)
        return False

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True
        try:
            await self.origin.edit_original_response(view=self)
        except disnake.HTTPException:
            pass

    async def _refresh(self, inter: disnake.Interaction) -> None:
        self._build()
        await inter.response.edit_message(embed=self.embed(), view=self)

    async def _edit(self, inter: disnake.MessageInteraction):
        await inter.response.send_modal(_CategoriesModal(self))

    async def _channel(self, inter: disnake.MessageInteraction):
        await inter.response.send_modal(_ChannelModal(self))

    async def _enable_all(self, inter: disnake.MessageInteraction):
        await self.apply_categories(inter, set(CATEGORY_ORDER))

    async def _disable_all(self, inter: disnake.MessageInteraction):
        await self.apply_categories(inter, set())

    async def apply_categories(self, inter: disnake.Interaction, enabled: set[LogCategory]) -> None:
        before = set(get_enabled_categories(self.gid))
        if enabled != before:
            set_enabled_categories(self.gid, enabled)
        await self._refresh(inter)

        if enabled == before:
            return

        # Changing the log settings is always logged (it cannot be switched off), so nobody can
        # silence the log without a trace.
        gid = self.gid
        await send_log(
            inter.guild,
            _t("config.log_title", gid),
            color=disnake.Color.blurple(),
            fields=[
                (_t("fields.moderator", gid), f"{inter.author.mention} ({inter.author.id})"),
                (_t("config.log_enabled", gid), _cat_list(enabled - before, gid)),
                (_t("config.log_disabled", gid), _cat_list(before - enabled, gid)),
            ],
        )

    async def apply_channel(self, inter: disnake.Interaction, channel: disnake.abc.GuildChannel | None) -> None:
        gid = self.gid

        if channel is None:
            remove_log_channel(gid)
            return await self._refresh(inter)

        permissions = channel.permissions_for(inter.guild.me)
        if not (permissions.view_channel and permissions.send_messages and permissions.embed_links):
            return await inter.response.send_message(
                _t("config.channel_no_access", gid, channel=channel.mention), ephemeral=True
            )

        set_log_channel_id(gid, channel.id)
        await self._refresh(inter)

        # The first message of the new channel also proves that the bot can write there.
        await send_log(
            inter.guild,
            _t("config.channel_log_title", gid),
            color=disnake.Color.blurple(),
            fields=[(_t("fields.moderator", gid), f"{inter.author.mention} ({inter.author.id})")],
        )


class LogsCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @commands.slash_command(
        name="logs",
        description=localized("commands.logs.description"),
        contexts=disnake.InteractionContextTypes(guild=True),
    )
    @require_permissions(_MANAGE)
    async def logs_command(self, inter: disnake.ApplicationCommandInteraction):
        await inter.response.defer(ephemeral=True)
        view = LogsView(inter)
        await inter.edit_original_response(embed=view.embed(), view=view)
