from cogs.developer.developer import DeveloperCog
from disnake.ext.commands import Bot

def setup(bot: Bot):
    bot.add_cog(DeveloperCog(bot))