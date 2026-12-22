"""The panels that already exist, shown inside the hub with a button that leads back to it."""

from __future__ import annotations

import disnake

import i18n
from cogs.guild_logs.logs_config import LogsView
from cogs.levels.config_view import LevelsConfigView
from cogs.permissions_commands import ObjectTypeSelectView, PermissionsListView, build_list_pages
from cogs.sticky_roles import StickyRolesView
from emojis import get_component_emoji

from .sections import SECTIONS


def _home_button(view: disnake.ui.View, open_hub, guild_id: int, row: int) -> None:
    button = disnake.ui.Button(
        label=i18n.t("settings_cog.back", locale=guild_id, custom_emojis=False)[:80],
        emoji=get_component_emoji("gear"),
        row=row,
    )

    async def callback(inter: disnake.MessageInteraction):
        view.stop()  # otherwise its timeout would later overwrite the hub
        await open_hub(inter)

    button.callback = callback
    view.add_item(button)


class HubLogsView(LogsView):
    def __init__(self, open_hub, inter):
        self.open_hub = open_hub  # _build() already needs it
        super().__init__(inter)

    def _build(self) -> None:
        super()._build()
        _home_button(self, self.open_hub, self.gid, 1)


class HubStickyRolesView(StickyRolesView):
    def __init__(self, open_hub, cog, inter):
        self.open_hub = open_hub
        super().__init__(cog, inter)

    def _build(self) -> None:
        super()._build()
        _home_button(self, self.open_hub, self.gid, 2)


class HubLevelsView(LevelsConfigView):
    # Row with free space on every page of the levels panel.
    ROWS = {"main": 3, "card": 0, "blacklist": 2, "rewards": 4, "members": 1}

    def __init__(self, open_hub, cog, inter):
        self.open_hub = open_hub
        super().__init__(cog, inter)

    def _build(self) -> None:
        super()._build()
        _home_button(self, self.open_hub, self.gid, self.ROWS[self.page])


class PermissionsHome:
    """Handed to the permission views, which pass it on from step to step."""

    def __init__(self, open_hub):
        self.open_hub = open_hub

    def allowed(self, inter) -> bool:
        return SECTIONS["permissions"].allowed(inter)

    def attach(self, view: disnake.ui.View, guild_id: int) -> None:
        if isinstance(view, ObjectTypeSelectView):
            button = disnake.ui.Button(
                label=i18n.t("settings_cog.btn_list", locale=guild_id, custom_emojis=False)[:80],
                emoji=get_component_emoji("clipboard"),
                row=1,
            )

            async def show_list(inter: disnake.MessageInteraction):
                view.stop()
                listing = HubPermissionsListView(self.open_hub, inter)
                await inter.response.edit_message(embed=listing.build_embed(), view=listing)

            button.callback = show_list
            view.add_item(button)
        _home_button(view, self.open_hub, guild_id, 2)


class HubPermissionsListView(PermissionsListView):
    """Everything that is granted on the server (was /permissions list)."""

    def __init__(self, open_hub, inter: disnake.MessageInteraction):
        gid = inter.guild_id
        super().__init__(
            pages=build_list_pages(inter) or [i18n.t("permissions_cmd.list_all_empty", locale=gid)],
            title=i18n.t("permissions_cmd.list_all_title", locale=gid),
            gid=gid,
            author_id=inter.author.id,
        )
        back = disnake.ui.Button(
            label=i18n.t("permissions_cmd.manage_back_button", locale=gid, custom_emojis=False)[:80],
            emoji="◀️",
            row=1,
        )

        async def go_back(click: disnake.MessageInteraction):
            self.stop()
            await open_embedded("permissions", click.bot, open_hub, click)

        back.callback = go_back
        self.add_item(back)
        _home_button(self, open_hub, gid, 1)

    async def interaction_check(self, inter: disnake.MessageInteraction) -> bool:
        if not SECTIONS["permissions"].allowed(inter):
            await inter.response.send_message(i18n.t("settings_cog.no_access", locale=self.gid), ephemeral=True)
            return False
        return await super().interaction_check(inter)


async def open_embedded(key: str, bot, open_hub, inter: disnake.MessageInteraction) -> None:
    gid = inter.guild_id

    if key == "logs":
        view = HubLogsView(open_hub, inter)
        embed = view.embed()
    elif key == "sticky_roles":
        view = HubStickyRolesView(open_hub, bot.get_cog("StickyRolesCog"), inter)
        embed = view.embed()
    elif key == "levels":
        await inter.response.defer()
        view = HubLevelsView(open_hub, bot.get_cog("LevelsCog"), inter)
        return await inter.edit_original_response(embed=await view.embed(), view=view)
    else:
        view = ObjectTypeSelectView(inter.author.id, gid)
        view.set_home(PermissionsHome(open_hub), gid)
        view.message = inter.message
        embed = disnake.Embed(
            description=i18n.t("permissions_cmd.manage_select_type_prompt", locale=gid),
            color=disnake.Color.purple(),
        )

    await inter.response.edit_message(embed=embed, view=view)
