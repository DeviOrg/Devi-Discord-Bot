from disnake.ext.commands import Bot


def setup(bot: Bot):
    from cogs.guild_logs.logging_events import LoggingEventsCog
    from cogs.guild_logs.logs_config import LogsCog

    bot.add_cog(LoggingEventsCog(bot))
    bot.add_cog(LogsCog(bot))