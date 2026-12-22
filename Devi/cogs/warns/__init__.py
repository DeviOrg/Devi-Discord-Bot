from .warns import WarnsCog
from disnake.ext.commands import Bot


def setup(bot: Bot):
    bot.add_cog(WarnsCog(bot))