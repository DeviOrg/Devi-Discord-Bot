import disnake
from disnake.ext import commands

import permissions, i18n
from i18n import LocaleObject

from permissions import grant_permissions, revoke_permissions, get_permissions, Permission, PermissionCheckType, all_permissions, require_permissions, has_permissions
from discord_i18n import localized
from emojis import get_component_emoji, format_custom_emojis
from cogs.guild_logs.logs import LogCategory, LogColor, send_log

ALL_PERMISSIONS = list(filter(
    lambda flag: flag not in (
        Permission.SpecialAdminPermission,
        Permission.NONE,
        Permission.Developer,
    ),
    Permission,
))

print("Admin:", Permission.Admin)
print("Admin in ALL_PERMISSIONS:", Permission.Admin in ALL_PERMISSIONS)
print("ALL_PERMISSIONS:", ALL_PERMISSIONS)

def describe_permissions(guild_id: int, resolved: Permission) -> list[str]:
    """Returns human-readable permission names"""
    names = []

    for flag in ALL_PERMISSIONS:
        if flag == Permission.Admin:
            continue
        if flag in resolved:
            names.append(i18n.t(f"commands.permissions_manage.choices.{flag.name}", locale=guild_id))

    if (resolved & Permission.Admin) == Permission.Admin:
        names.append(i18n.t("commands.permissions_manage.choices.Admin", locale=guild_id))

    return names




def format_target_name(inter: disnake.Interaction, object_type: PermissionCheckType, id: int | None = None) -> str:
    """Returns object`s mention by ID"""
    match object_type:
        case PermissionCheckType.User:
            member = inter.guild.get_member(id)
            return member.mention if member else f"`{id}` ({i18n.t('permissions_cmd.unknown_user')})"
        case PermissionCheckType.Role:
            role = inter.guild.get_role(id)
            return role.mention if role else f"`{id}` ({i18n.t('permissions_cmd.unknown_role')})"
        case PermissionCheckType.Channel:
            channel = inter.guild.get_channel(id)
            return channel.mention if channel else f"`{id}` ({i18n.t('permissions_cmd.unknown_channel')})"
        case PermissionCheckType.Guild:
            return f"**{inter.guild.name}**"
        case _:
            raise ValueError("This PermissionCheckType is unsupported")


def format_permissions_block(inter: disnake.ApplicationCommandInteraction, guild_id: int, object_type: PermissionCheckType, entries: dict[int, Permission]) -> list[str]:
    """Formats all records of one type to category"""
    lines = []

    for target_id, permission in entries.items():
        names = describe_permissions(guild_id, permission)
        if not names:
            continue

        target_name = format_target_name(inter, object_type, target_id)
        lines.append(f"{target_name}: {', '.join(names)}")

    return lines


# ------------------------------------------------------ /permissions manage


def build_object_type_options(guild_id: int) -> list[disnake.SelectOption]:
    return [
        disnake.SelectOption(label=i18n.t("permissions_cmd.manage_type_user", locale=guild_id), value="User", emoji="👤"),
        disnake.SelectOption(label=i18n.t("permissions_cmd.manage_type_role", locale=guild_id), value="Role", emoji="🎭"),
        disnake.SelectOption(label=i18n.t("permissions_cmd.manage_type_channel", locale=guild_id), value="Channel", emoji="📺"),
        disnake.SelectOption(label=i18n.t("permissions_cmd.manage_type_guild", locale=guild_id), value="Guild", emoji="🌐"),
    ]


# Admin first: it already includes most of the rest.
_PANEL_FLAGS = [Permission.Admin] + [flag for flag in ALL_PERMISSIONS if flag != Permission.Admin]

_PERMISSION_EMOJIS = {
    "Admin": "crown", "ManageMention": "loudspeaker", "MentionBlackList": "bell_muted",
    "ManageTriggers": "chat", "TTS": "volume", "Send": "outbox", "AiBlackList": "robot",
    "Giveaways": "party", "Warnings": "warning", "MusicBlackList": "muted", "ManageLogs": "scroll",
    "ManageHoneypots": "no_entry", "ManageStickyRoles": "theater_masks",
    "ManageBotPersonalization": "pencil", "ManageLevelSystem": "chart",
}

_PERMISSIONS_FIELD_ID = "permissions"


def _permission_name(flag: Permission, guild_id: int) -> str:
    return i18n.t(f"commands.permissions_manage.choices.{flag.name}", locale=guild_id)


def _permission_description(flag: Permission, guild_id: int) -> str:
    return i18n.t(f"permissions_cmd.descriptions.{flag.name}", locale=guild_id)


def _is_granted(resolved: Permission, flag: Permission) -> bool:
    return (resolved & flag) == flag


def _can_manage(inter: disnake.Interaction) -> bool:
    member = inter.author
    return member.guild_permissions.administrator or has_permissions(member, inter.channel, Permission.Admin)


class _PermissionsModal(disnake.ui.Modal):
    """A multi-select of every permission: selected = granted."""

    def __init__(self, view: "ManagePanelView", guild_id: int):
        resolved = get_permissions(guild_id, view.object_type, view.target_id)
        is_admin = _is_granted(resolved, Permission.Admin)
        options = []
        for flag in _PANEL_FLAGS:
            # With Admin, the permissions it includes are not ticked on their own,
            # otherwise unticking Admin alone would change nothing.
            covered = is_admin and flag != Permission.Admin and _is_granted(Permission.Admin, flag)
            options.append(disnake.SelectOption(
                label=_permission_name(flag, guild_id)[:100],
                value=flag.name,
                description=_permission_description(flag, guild_id)[:100],
                emoji=get_component_emoji(_PERMISSION_EMOJIS[flag.name]),
                default=_is_granted(resolved, flag) and not covered,
            ))

        def text(key: str) -> str:
            return i18n.t(f"permissions_cmd.{key}", locale=guild_id, custom_emojis=False)

        super().__init__(
            title=text("modal_title")[:45],
            components=[
                disnake.ui.Label(
                    text("modal_label")[:45],
                    disnake.ui.StringSelect(
                        custom_id=_PERMISSIONS_FIELD_ID,
                        placeholder=text("modal_placeholder")[:100],
                        options=options,
                        min_values=0,
                        max_values=len(options),
                        required=False,
                    ),
                    description=text("modal_hint")[:100],
                ),
            ],
            timeout=600,
        )
        self.view = view

    async def callback(self, inter: disnake.ModalInteraction):
        if not _can_manage(inter):
            return await inter.response.send_message(
                i18n.t("settings_cog.no_access", locale=inter.guild_id), ephemeral=True
            )
        picked = inter.values.get(_PERMISSIONS_FIELD_ID) or []
        selected = 0
        for flag in _PANEL_FLAGS:
            if flag.name in picked:
                selected |= int(flag)
        await self.view.apply_permissions(inter, selected)


def build_manage_panel(
        inter: disnake.Interaction,
        object_type: PermissionCheckType,
        target_id: int,
        author_id: int,
        target_user: disnake.User | None = None,
) -> tuple[disnake.Embed, "ManagePanelView"]:
    guild_id = inter.guild_id
    resolved = get_permissions(guild_id, object_type, target_id)

    target_name = (
        target_user.mention
        if object_type == PermissionCheckType.User and target_user
        else format_target_name(inter, object_type, target_id)
    )
    def block(flags: list[Permission]) -> str:
        if not flags:
            return f"-# *{i18n.t('logs_cog.config.none', locale=guild_id)}*"
        return "\n".join(
            format_custom_emojis(f";{_PERMISSION_EMOJIS[flag.name]};")
            + f" **{_permission_name(flag, guild_id)}**\n-# {_permission_description(flag, guild_id)}"
            for flag in flags
        )

    granted = [flag for flag in _PANEL_FLAGS if _is_granted(resolved, flag)]
    missing = [flag for flag in _PANEL_FLAGS if not _is_granted(resolved, flag)]

    def title(key: str, flags: list[Permission]) -> str:
        return i18n.t(f"permissions_cmd.{key}", locale=guild_id, count=len(flags), total=len(_PANEL_FLAGS))

    embed = disnake.Embed(
        description="\n".join([
            f"## {i18n.t('permissions_cmd.manage_panel_title', locale=guild_id)}",
            "> " + i18n.t("permissions_cmd.manage_panel_target", locale=guild_id, target=target_name),
            "",
            f"### {title('granted_title', granted)}",
            block(granted),
            "",
            f"### {title('missing_title', missing)}",
            block(missing),
        ])[:4096],
        color=disnake.Color.purple(),
    )

    view = ManagePanelView(author_id, guild_id, object_type, target_id, resolved, target_user)
    return embed, view


class _AuthorGuardedView(disnake.ui.View):
    """General logic: only respond to the session author, and remove the components from the ephemeral message
     after the timeout (the View itself will not disappear;
     it will simply become non-interactive so the user is not confused by dead buttons)."""

    def __init__(self, author_id: int, timeout: float = 300):
        super().__init__(timeout=timeout)
        self.author_id = author_id
        self.message: disnake.Message | None = None
        self.home = None  # set when the panel is opened from /settings

    async def interaction_check(self, inter: disnake.MessageInteraction) -> bool:
        if inter.author.id != self.author_id:
            await inter.response.send_message(
                i18n.t("permissions_cmd.manage_not_your_session", locale=inter.guild_id),
                ephemeral=True,
            )
            return False
        if self.home is not None and not self.home.allowed(inter):
            await inter.response.send_message(
                i18n.t("settings_cog.no_access", locale=inter.guild_id), ephemeral=True
            )
            return False
        return True

    def set_home(self, home, guild_id: int) -> None:
        self.home = home
        home.attach(self, guild_id)

    async def _show(self, inter: disnake.MessageInteraction, embed: disnake.Embed, view: "_AuthorGuardedView"):
        """Replaces this step with the next one."""
        if self.home is not None:
            view.set_home(self.home, inter.guild_id)
        self.stop()  # the timeout of a replaced step must not strip the new one
        await inter.response.edit_message(embed=embed, view=view)
        view.message = inter.message

    async def on_timeout(self):
        if self.message is not None:
            try:
                await self.message.edit(view=None)
            except disnake.HTTPException:
                pass

    def add_back_button(self, guild_id: int):
        """The "Back" button is on a separate row (row=1) so it does not interfere with the select menu,
         which always occupies its entire row."""
        button = disnake.ui.Button(
            label=i18n.t("permissions_cmd.manage_back_button", locale=guild_id),
            style=disnake.ButtonStyle.secondary,
            emoji="◀️",
            custom_id=f"permissions_manage_back_{id(self)}",
            row=1,
        )
        button.callback = self.on_back
        self.add_item(button)

    async def on_back(self, inter: disnake.MessageInteraction):
        raise NotImplementedError


class ObjectTypeSelectView(_AuthorGuardedView):
    """Step 1: select the object type (user / role / channel / guild)."""

    def __init__(self, author_id: int, guild_id: int):
        super().__init__(author_id)

        select = disnake.ui.StringSelect(
            placeholder=i18n.t("permissions_cmd.manage_select_type_placeholder", locale=guild_id),
            options=build_object_type_options(guild_id),
            custom_id="permissions_manage_type",
        )
        select.callback = self.on_type_selected
        self.add_item(select)

    async def on_type_selected(self, inter: disnake.MessageInteraction):
        object_type = PermissionCheckType[inter.values[0]]

        if object_type == PermissionCheckType.Guild:
            embed, view = build_manage_panel(inter, PermissionCheckType.Guild, inter.guild_id, self.author_id)
            await self._show(inter, embed, view)
            return

        view = ObjectSelectView(self.author_id, inter.guild_id, object_type)
        embed = disnake.Embed(
            description=i18n.t("permissions_cmd.manage_select_object_prompt", locale=inter.guild_id),
            color=disnake.Color.blurple(),
        )
        await self._show(inter, embed, view)


class ObjectSelectView(_AuthorGuardedView):
    """Step 2 (skipped for guild): select the specific object using Discord's native picker (members/roles/channels)"""

    def __init__(self, author_id: int, guild_id: int, object_type: PermissionCheckType):
        super().__init__(author_id)
        self.object_type = object_type

        if object_type == PermissionCheckType.User:
            select = disnake.ui.UserSelect(
                placeholder=i18n.t("permissions_cmd.manage_select_user_placeholder", locale=guild_id),
                custom_id="permissions_manage_object_user",
            )
        elif object_type == PermissionCheckType.Role:
            select = disnake.ui.RoleSelect(
                placeholder=i18n.t("permissions_cmd.manage_select_role_placeholder", locale=guild_id),
                custom_id="permissions_manage_object_role",
            )
        else:  # Channel
            select = disnake.ui.ChannelSelect(
                placeholder=i18n.t("permissions_cmd.manage_select_channel_placeholder", locale=guild_id),
                custom_id="permissions_manage_object_channel",
            )

        select.callback = self.on_object_selected
        self.add_item(select)
        self.add_back_button(guild_id)

    async def on_object_selected(self, inter: disnake.MessageInteraction):
        # For UserSelect/RoleSelect/ChannelSelect, Discord provides RAW IDs (strings) in values,
        # not resolved objects — .id does not exist here.
        target_id = int(inter.values[0])

        embed, view = build_manage_panel(inter, self.object_type, target_id, self.author_id)
        await self._show(inter, embed, view)

    async def on_back(self, inter: disnake.MessageInteraction):
        view = ObjectTypeSelectView(self.author_id, inter.guild_id)
        embed = disnake.Embed(
            description=i18n.t("permissions_cmd.manage_select_type_prompt", locale=inter.guild_id),
            color=disnake.Color.blurple(),
        )
        await self._show(inter, embed, view)


class ManagePanelView(_AuthorGuardedView):
    """Step 3: the object's permissions, edited in a modal like the log categories."""

    def __init__(
            self,
            author_id: int,
            guild_id: int,
            object_type: PermissionCheckType,
            target_id: int,
            resolved: Permission,
            target_user: disnake.User | None = None,
    ):
        super().__init__(author_id)
        self.object_type = object_type
        self.target_id = target_id
        self.target_user = target_user

        buttons = (
            ("btn_edit", "writing", disnake.ButtonStyle.primary, self.on_edit, False),
            ("btn_revoke_all", "no", disnake.ButtonStyle.danger, self.on_revoke_all,
             not any(int(resolved) & int(flag) for flag in _PANEL_FLAGS)),
        )
        for key, emoji, style, handler, disabled in buttons:
            button = disnake.ui.Button(
                label=i18n.t(f"permissions_cmd.{key}", locale=guild_id, custom_emojis=False)[:80],
                emoji=get_component_emoji(emoji),
                style=style,
                disabled=disabled,
                row=0,
            )
            button.callback = handler
            self.add_item(button)
        self.add_back_button(guild_id)

    async def on_edit(self, inter: disnake.MessageInteraction):
        await inter.response.send_modal(_PermissionsModal(self, inter.guild_id))

    async def on_revoke_all(self, inter: disnake.MessageInteraction):
        await self.apply_permissions(inter, 0)

    async def apply_permissions(self, inter: disnake.Interaction, selected: int) -> None:
        guild_id = inter.guild_id
        managed = 0
        for flag in _PANEL_FLAGS:
            managed |= int(flag)

        before = int(get_permissions(guild_id, self.object_type, self.target_id))
        after = (before & ~managed) | selected
        granted, revoked = after & ~before, before & ~after

        if revoked:
            revoke_permissions(guild_id, self.object_type, self.target_id, Permission(revoked))
        if granted:
            grant_permissions(guild_id, self.object_type, self.target_id, Permission(granted))

        embed, view = build_manage_panel(
            inter,
            self.object_type,
            self.target_id,
            self.author_id,
            target_user=self.target_user,
        )
        await self._show(inter, embed, view)

        for changed, title in ((granted, "permissions_granted"), (revoked, "permissions_revoked")):
            if not changed:
                continue
            names = ", ".join(f"`{flag.name}`" for flag in _PANEL_FLAGS if (changed & int(flag)) == int(flag))
            await send_log(
                inter.guild,
                i18n.t(f"logs_cog.titles.{title}", locale=guild_id),
                color=LogColor.Bot,
                category=LogCategory.permissions,
                fields=[
                    (i18n.t("logs_cog.fields.target", locale=guild_id),
                     format_target_name(inter, self.object_type, self.target_id)),
                    # Part of Admin can change without any whole permission doing so.
                    (i18n.t("logs_cog.fields.permission", locale=guild_id), names or f"`{Permission(changed)!r}`"),
                    (i18n.t("logs_cog.fields.moderator", locale=guild_id),
                     f"{inter.author.mention} ({inter.author.id})"),
                ],
            )

    async def on_back(self, inter: disnake.MessageInteraction):
        guild_id = inter.guild_id

        if self.object_type == PermissionCheckType.Guild:
            # For guild, step 2 (object selection) was not shown — return directly to step 1.
            view = ObjectTypeSelectView(self.author_id, guild_id)
            embed = disnake.Embed(
                description=i18n.t("permissions_cmd.manage_select_type_prompt", locale=guild_id),
                color=disnake.Color.blurple(),
            )
        else:
            view = ObjectSelectView(self.author_id, guild_id, self.object_type)
            embed = disnake.Embed(
                description=i18n.t("permissions_cmd.manage_select_object_prompt", locale=guild_id),
                color=disnake.Color.blurple(),
            )

        await self._show(inter, embed, view)


def _split_long_line(line: str, max_length: int) -> list[str]:
    """Split a single line that's too long to fit on one page.

    Breaks on spaces (so comma/space-separated lists like guild
    permissions don't get cut mid-word). If a single "word" is somehow
    still longer than max_length on its own, hard-splits it by character
    as a last resort so we never produce an oversized chunk.
    """
    if len(line) <= max_length:
        return [line]

    words = line.split(" ")
    chunks: list[str] = []
    current = ""

    for word in words:
        piece = f"{current} {word}" if current else word

        if len(piece) > max_length:
            if current:
                chunks.append(current)
                current = word
            else:
                for i in range(0, len(word), max_length):
                    chunks.append(word[i:i + max_length])
                current = ""
        else:
            current = piece

    if current:
        chunks.append(current)

    return chunks

def paginate_sections(sections: list[str], max_page_length: int = 3800) -> list[str]:
    """Pack section blocks into pages within Discord's embed description limit.

    Sections are kept whole when possible (joined with a blank line). If a
    section is bigger than max_page_length, it's split by line; and if a
    single line is itself bigger than max_page_length (e.g. one huge
    comma-separated list with no newlines), that line is further split by
    word so no page ever exceeds the limit.
    """
    pages: list[str] = []
    current = ""

    def flush():
        nonlocal current
        if current:
            pages.append(current)
            current = ""

    for section in sections:
        candidate = f"{current}\n\n{section}" if current else section

        if len(candidate) <= max_page_length:
            current = candidate
            continue

        flush()

        if len(section) <= max_page_length:
            current = section
            continue

        # Section itself is too big — split by line, expanding any
        # individual line that's too long on its own.
        lines: list[str] = []
        for raw_line in section.split("\n"):
            lines.extend(_split_long_line(raw_line, max_page_length))

        chunk = ""

        for line in lines:
            piece = f"{chunk}\n{line}" if chunk else line

            if len(piece) > max_page_length:
                if chunk:
                    pages.append(chunk)
                chunk = line
            else:
                chunk = piece

        if chunk:
            current = chunk

    flush()

    return pages or [""]


def build_list_pages(inter: disnake.Interaction) -> list[str]:
    """Every permission granted on the server, split into embed-sized pages."""
    snapshot = all_permissions(inter.guild_id)

    sections: list[str] = []

    guild_names = describe_permissions(inter.guild_id, snapshot["guild"])
    if guild_names:
        sections.append(
            f"**{i18n.t('permissions_cmd.section_guild', locale=inter.guild_id)}**\n"
            + ", ".join(guild_names)
        )

    user_lines = format_permissions_block(inter, inter.guild_id, PermissionCheckType.User, snapshot["users"])
    if user_lines:
        sections.append(
            f"**{i18n.t('permissions_cmd.section_users', locale=inter.guild_id)}**\n"
            + "\n".join(f"• {line}" for line in user_lines)
        )

    role_lines = format_permissions_block(inter, inter.guild_id, PermissionCheckType.Role, snapshot["roles"])
    if role_lines:
        sections.append(
            f"**{i18n.t('permissions_cmd.section_roles', locale=inter.guild_id)}**\n"
            + "\n".join(f"• {line}" for line in role_lines)
        )

    channel_lines = format_permissions_block(inter, inter.guild_id, PermissionCheckType.Channel, snapshot["channels"])
    if channel_lines:
        sections.append(
            f"**{i18n.t('permissions_cmd.section_channels', locale=inter.guild_id)}**\n"
            + "\n".join(f"• {line}" for line in channel_lines)
        )

    return paginate_sections(sections) if sections else []


class PermissionsListView(disnake.ui.View):
    def __init__(self, pages: list[str], title: str, gid: int, author_id: int):
        super().__init__(timeout=180)
        self.pages = pages
        self.title = title
        self.gid = gid
        self.author_id = author_id
        self.index = 0
        self.message: disnake.Message | None = None

        self.previous_button = disnake.ui.Button(
            label="◀",
            style=disnake.ButtonStyle.secondary,
            custom_id="permissions_list_previous",
        )
        self.previous_button.callback = self.on_previous

        self.next_button = disnake.ui.Button(
            label="▶",
            style=disnake.ButtonStyle.secondary,
            custom_id="permissions_list_next",
        )
        self.next_button.callback = self.on_next

        self.add_item(self.previous_button)
        self.add_item(self.next_button)
        self.update_buttons()

    def update_buttons(self):
        self.previous_button.disabled = self.index == 0
        self.next_button.disabled = self.index >= len(self.pages) - 1

    def build_embed(self) -> disnake.Embed:
        embed = disnake.Embed(
            title=self.title,
            description=self.pages[self.index],
            color=disnake.Color.blurple(),
        )

        if len(self.pages) > 1:
            embed.set_footer(text=f"{self.index + 1}/{len(self.pages)}")

        return embed

    async def interaction_check(self, interaction: disnake.MessageInteraction) -> bool:
        if interaction.author.id != self.author_id:
            await interaction.response.send_message(
                i18n.t("permissions_cmd.page_not_yours", locale=self.gid),
                ephemeral=True,
            )
            return False

        return True

    async def on_previous(self, interaction: disnake.MessageInteraction):
        self.index = max(0, self.index - 1)
        self.update_buttons()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    async def on_next(self, interaction: disnake.MessageInteraction):
        self.index = min(len(self.pages) - 1, self.index + 1)
        self.update_buttons()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    async def on_timeout(self):
        if self.message is None:
            return

        for item in self.children:
            item.disabled = True

        try:
            await self.message.edit(view=self)
        except disnake.HTTPException:
            pass

class PermissionCog(commands.Cog):
    def __init__(self, bot):
        self.bot: commands.Bot = bot

    @commands.message_command(
        name=localized("commands.permissions_manage_message.name"),
        install_types=disnake.ApplicationInstallTypes.all(),
        contexts=disnake.InteractionContextTypes(guild=True),
    )
    @require_permissions([{Permission.Admin: True}, {disnake.Permissions(administrator=True): True}])
    async def permissions_manage_message(self, inter: disnake.MessageCommandInteraction, message: disnake.Message,):
        embed, view = build_manage_panel(
            inter,
            PermissionCheckType.User,
            message.author.id,
            inter.author.id,
            target_user=message.author,
        )

        await inter.response.send_message(embed=embed, view=view, ephemeral=True)
        view.message = await inter.original_message()
        return None

def setup(bot):
    bot.add_cog(PermissionCog(bot))