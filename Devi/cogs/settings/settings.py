import disnake
from disnake.ext import commands

import i18n
from discord_i18n import localized

from .hub import SettingsView


class SettingsCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @commands.slash_command(
        name="settings",
        description=localized("commands.settings.description"),
        contexts=disnake.InteractionContextTypes(guild=True),
    )
    async def settings_command(self, inter: disnake.ApplicationCommandInteraction):
        await inter.response.defer(ephemeral=True)
        view = SettingsView(self.bot, inter)

        if not view.available():
            return await inter.edit_original_response(
                content=i18n.t("settings_cog.no_access", locale=inter.guild_id)
            )

        return await inter.edit_original_response(embed=view.embed(), view=view)