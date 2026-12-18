import disnake
from disnake.ext import commands

import i18n

from discord_i18n import localized, locale_choices
from permissions import Permission, require_permissions
from localization import set_localization


class AdminCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @commands.slash_command(
        name="language",
        description=localized("commands.language.description"),
        contexts=disnake.InteractionContextTypes(guild=True)
    )
    @require_permissions([{Permission.Admin: True}, {disnake.Permissions(manage_guild=True): True}])
    async def language(
            self,
            inter: disnake.ApplicationCommandInteraction,
            language: str = commands.Param(
                name=localized("commands.language.param_language_name"),
                description=localized("commands.language.param_language"),
                choices=locale_choices()
            ),
    ):
        gid = inter.guild_id

        set_localization(gid, language)

        return await inter.response.send_message(
            i18n.t("language_cmd.set", locale=gid, language=i18n.get_locale_display_name(language)),
            ephemeral=True
        )


def setup(bot: commands.Bot):
    bot.add_cog(AdminCog(bot))