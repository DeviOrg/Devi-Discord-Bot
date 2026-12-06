from cogs.levels.levels import LevelsCog
from disnake.ext.commands import Bot

def setup(bot: Bot):
    bot.add_cog(LevelsCog(bot))