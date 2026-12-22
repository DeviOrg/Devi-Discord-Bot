from .settings import SettingsCog
from disnake.ext.commands import Bot


def setup(bot: Bot):
    bot.add_cog(SettingsCog(bot))
