from dataclasses import dataclass

import disnake

from permissions import Permission, has_permissions


@dataclass(frozen=True)
class Section:
    key: str
    emoji: str          # application emoji name
    cog: str            # the section is hidden while this cog is not loaded
    permission: Permission
    discord_permission: str

    def allowed(self, inter: disnake.Interaction) -> bool:
        member = inter.author
        return (
            getattr(member.guild_permissions, self.discord_permission)
            or has_permissions(member, inter.channel, self.permission)
        )


SECTIONS = {
    section.key: section
    for section in (
        Section("language", "globe", "SettingsCog", Permission.Admin, "manage_guild"),
        Section("permissions", "shield", "PermissionCog", Permission.Admin, "administrator"),
        Section("logs", "scroll", "LoggingEventsCog", Permission.ManageLogs, "manage_guild"),
        Section("levels", "crown", "LevelsCog", Permission.ManageLevelSystem, "administrator"),
        Section("triggers", "chat", "TriggersCog", Permission.ManageTriggers, "administrator"),
        Section("sticky_roles", "theater_masks", "StickyRolesCog", Permission.ManageStickyRoles, "administrator"),
        Section("voice", "microphone", "TempVoicesCog", Permission.Admin, "administrator"),
        Section("honeypot", "no_entry", "HoneypotCog", Permission.ManageHoneypots, "administrator"),
        Section("warns", "warning", "WarnsCog", Permission.Admin, "administrator"),
        Section("birthdays", "cake", "BirthdayCog", Permission.Admin, "manage_guild"),
        Section("personalization", "pencil", "PersonalizationCog", Permission.ManageBotPersonalization, "administrator"),
    )
}
