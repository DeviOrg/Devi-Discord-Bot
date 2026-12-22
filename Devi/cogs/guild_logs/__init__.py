from disnake.ext.commands import Bot


def setup(bot: Bot):
    from cogs.guild_logs.logging_events import LoggingEventsCog

    bot.add_cog(LoggingEventsCog(bot))
