import disnake
from disnake.ext import commands, tasks

import i18n
from db import db_cursor
from discord_i18n import localized
from cogs.guild_logs.logs import LogCategory, LogColor, send_log
from emojis import get_component_emoji
from paths import env_int
from permissions import Permission, has_permissions, require_permissions

# Saved roles older than this are deleted. 0 or less keeps them until the member returns.
RETENTION_DAYS = env_int("STICKY_ROLES_RETENTION_DAYS", 180)

MAX_LISTED_ROLES = 250
MAX_PICKED_AT_ONCE = 25
MAX_NOTICE_LINES = 8

MODE_INCLUDE = "include"
MODE_EXCLUDE = "exclude"
MODES = (MODE_INCLUDE, MODE_EXCLUDE)
LIST_TABLES = {MODE_INCLUDE: "sticky_roles_list", MODE_EXCLUDE: "sticky_roles_excluded"}
MAX_ROLES_TEXT = 3000

def _t(key: str, gid: int, **fmt) -> str:
    return i18n.t(f"sticky_roles_cog.{key}", locale=gid, **fmt)

def _allowed(inter: disnake.Interaction) -> bool:
    member = inter.author
    return member.guild_permissions.administrator or has_permissions(member, inter.channel, Permission.ManageStickyRoles)

class StickyRolesView(disnake.ui.View):
    def __init__(self, cog: "StickyRolesCog", origin: disnake.ApplicationCommandInteraction):
        super().__init__(timeout=600)
        self.cog = cog
        self.origin = origin
        self.gid = origin.guild_id
        self.confirming = False  # waiting for "Yes, disable"
        self.notice: str | None = None
        self._build()

    def t(self, key: str, **fmt) -> str:
        return _t(f"config.{key}", self.gid, **fmt)

    @property
    def mode(self) -> str:
        return self.cog.get_mode(self.gid)

    def mode_name(self, mode: str) -> str:
        return self.t(f"mode_{mode}_name")

    # ------------------------------------------------------------------ layout

    def _button(self, key: str, handler, style: disnake.ButtonStyle, emoji: str, disabled: bool = False, **fmt) -> None:
        button = disnake.ui.Button(
            label=self.t(key, **fmt)[:80],
            style=style,
            emoji=get_component_emoji(emoji),
            disabled=disabled,
            row=0,
        )
        button.callback = handler
        self.add_item(button)

    def _build(self) -> None:
        self.clear_items()
        style = disnake.ButtonStyle

        if self.confirming:
            self._button("btn_confirm_disable", self._confirm_disable, style.danger, "mark")
            self._button("btn_cancel", self._cancel, style.secondary, "no")
            return

        if self.cog.is_enabled(self.gid):
            self._button("btn_disable", self._toggle, style.danger, "no")
        else:
            self._button("btn_enable", self._toggle, style.success, "mark")
        self._button("btn_mode", self._switch_mode, style.primary, "gear", mode=self.mode_name(self.mode))
        self._button(
            "btn_clear" if self.mode == MODE_INCLUDE else "btn_clear_excluded",
            self._clear, style.secondary, "trash", disabled=not self.cog.get_roles(self.gid),
        )

        select = disnake.ui.RoleSelect(
            placeholder=self.t("ph_roles")[:150],
            min_values=1,
            max_values=MAX_PICKED_AT_ONCE,
            row=1,
        )

        async def on_pick(inter: disnake.MessageInteraction):
            await self._toggle_roles(inter, list(select.values))

        select.callback = on_pick
        self.add_item(select)

    def embed(self) -> disnake.Embed:
        gid = self.gid
        guild = self.origin.guild
        cog = self.cog

        enabled = cog.is_enabled(gid)
        listed = cog.get_roles(gid)

        lines = [f"## {self.t('title')}", f"-# {self.t('subtitle')}", ""]

        if self.notice:
            lines += [self.notice, ""]

        lines.append(self.t("status_on" if enabled else "status_off"))
        if enabled:
            lines.append(self.t("saved_count", count=cog.saved_count(gid)))
            if not guild.me.guild_permissions.manage_roles:
                lines.append(self.t("warn_no_manage_roles"))
        lines.append("")

        mode = self.mode
        exclude = mode == MODE_EXCLUDE

        has_unassignable = False
        if not listed:
            lines.append(self.t("mode_exclude_all" if exclude else "mode_all"))
        else:
            lines += [
                self.t("mode_exclude_list" if exclude else "mode_list", count=len(listed), max=MAX_LISTED_ROLES),
                "",
                f"### {self.t('roles_title_exclude' if exclude else 'roles_title')}",
            ]

            entries: list[str] = []
            for role_id in listed:
                role = guild.get_role(role_id)
                if not role:
                    entries.append(f"`{role_id}` ({self.t('unknown_role')})")
                elif not exclude and not cog._can_give(guild, role):
                    entries.append(f"{role.mention} ⚠️")
                    has_unassignable = True
                else:
                    entries.append(role.mention)

            text, used = "", 0
            for entry in entries:
                if len(text) + len(entry) + 1 > MAX_ROLES_TEXT:
                    break
                text += entry + " "
                used += 1
            if used < len(entries):
                text += f"… +{len(entries) - used}"
            lines.append(text.strip())

        lines += ["", f"-# {self.t('hint_exclude' if exclude else 'hint')}"]
        lines.append(
            f"-# {self.t('retention_days', days=RETENTION_DAYS)}" if RETENTION_DAYS > 0
            else f"-# {self.t('retention_forever')}"
        )

        embed = disnake.Embed(description="\n".join(lines), color=disnake.Color.purple())
        if has_unassignable:
            embed.set_footer(text=self.t("footer_unassignable", custom_emojis=False))
        return embed

    # ------------------------------------------------------------------ plumbing

    async def interaction_check(self, inter: disnake.MessageInteraction) -> bool:
        if inter.author.id == self.origin.author.id and _allowed(inter):
            return True
        await inter.response.send_message(self.t("no_access"), ephemeral=True)
        return False

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True
        try:
            await self.origin.edit_original_response(view=self)
        except disnake.HTTPException:
            pass

    async def _refresh(self, inter: disnake.Interaction, notice: str | None = None) -> None:
        self.notice = notice
        self._build()
        await inter.response.edit_message(embed=self.embed(), view=self)

    async def _log(self, inter: disnake.Interaction, changes: list[str]) -> None:
        if not changes:
            return
        gid = self.gid
        text = "\n".join(changes)
        await send_log(
            inter.guild,
            _t("logs.config_title", gid),
            color=LogColor.Member,
            category=LogCategory.roles,
            fields=[
                (i18n.t("logs_cog.fields.moderator", locale=gid), f"{inter.author.mention} ({inter.author.id})"),
                (_t("logs.config_changes", gid), text[:1000]),
            ],
        )

    # ------------------------------------------------------------------ on / off

    async def _toggle(self, inter: disnake.MessageInteraction):
        gid = self.gid

        if not self.cog.is_enabled(gid):
            return await self._set_enabled(inter, True)

        count = self.cog.saved_count(gid)
        if not count:
            return await self._set_enabled(inter, False)

        self.confirming = True
        return await self._refresh(inter, self.t("confirm_disable", count=count))

    async def _confirm_disable(self, inter: disnake.MessageInteraction):
        await self._set_enabled(inter, False)

    async def _cancel(self, inter: disnake.MessageInteraction):
        self.confirming = False
        await self._refresh(inter)

    async def _set_enabled(self, inter: disnake.MessageInteraction, enabled: bool) -> None:
        self.confirming = False
        changed = self.cog.is_enabled(self.gid) != enabled
        self.cog.set_enabled(self.gid, enabled)
        await self._refresh(inter)
        if changed:
            await self._log(inter, ["✅" if enabled else "⛔"])

    # ------------------------------------------------------------------ role list

    async def _switch_mode(self, inter: disnake.MessageInteraction):
        new_mode = MODE_EXCLUDE if self.mode == MODE_INCLUDE else MODE_INCLUDE
        self.cog.set_mode(self.gid, new_mode)
        await self._refresh(inter)
        await self._log(inter, [f"🔀 {self.mode_name(new_mode)}"])

    async def _clear(self, inter: disnake.MessageInteraction):
        gid = self.gid
        mode = self.mode
        removed = self.cog.get_roles(gid, mode)
        enabled = self.cog.is_enabled(gid)
        if mode == MODE_INCLUDE:
            self.cog.configure(gid, enabled, [])
        else:
            self.cog.configure(gid, enabled, self.cog.get_roles(gid, MODE_INCLUDE), excluded_ids=[])
        await self._refresh(inter, self.t("list_now_empty"))
        await self._log(inter, [f"➖ <@&{role_id}>" for role_id in removed])

    async def _toggle_roles(self, inter: disnake.MessageInteraction, roles: list[disnake.Role]) -> None:
        gid = self.gid
        cog = self.cog
        me = inter.guild.me

        mode = self.mode
        exclude = mode == MODE_EXCLUDE
        was_empty = not cog.get_roles(gid, mode)
        notes: list[str] = []
        changes: list[str] = []

        def note(text: str) -> None:
            if text not in notes:
                notes.append(text)

        for role in roles:
            if role.id in cog.get_roles(gid, mode):
                cog.remove_role(gid, role.id, mode)
                note(self.t("role_removed", role=role.mention))
                changes.append(f"➖ {role.mention}")
            elif role.is_default() or role.managed:
                note(self.t("role_never_kept" if exclude else "role_not_allowed"))
            elif not exclude and role >= me.top_role:
                note(self.t("role_too_high", role=role.mention))
            elif len(cog.get_roles(gid, mode)) >= MAX_LISTED_ROLES:
                note(self.t("list_full", max=MAX_LISTED_ROLES))
                break
            else:
                cog.add_role(gid, role.id, mode)
                note(self.t("role_added", role=role.mention))
                changes.append(f"➕ {role.mention}")

        if not was_empty and not cog.get_roles(gid, mode):
            note(self.t("list_now_empty"))

        if len(notes) > MAX_NOTICE_LINES:
            notes = notes[:MAX_NOTICE_LINES] + ["…"]

        await self._refresh(inter, "\n".join(notes))
        await self._log(inter, changes)

class StickyRolesCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

        self._enabled: set[int] = set()
        self._modes: dict[int, str] = {}
        self._lists: dict[str, dict[int, set[int]]] = {mode: {} for mode in MODES}
        self._load_settings()

        self.cleanup_loop.start()

    def cog_unload(self):
        self.cleanup_loop.cancel()

    # ------------------------------------------------------------------ settings storage

    def _load_settings(self) -> None:
        with db_cursor() as cur:
            cur.execute("SELECT guild_id, enabled, mode FROM sticky_roles_config")
            config = cur.fetchall()

            rows = {}
            for mode, table in LIST_TABLES.items():
                cur.execute(f"SELECT guild_id, role_id FROM {table}")
                rows[mode] = cur.fetchall()

        self._enabled = {row["guild_id"] for row in config if row["enabled"]}
        self._modes = {row["guild_id"]: row["mode"] for row in config if row["mode"] in MODES}

        self._lists = {mode: {} for mode in MODES}
        for mode, mode_rows in rows.items():
            for row in mode_rows:
                self._lists[mode].setdefault(row["guild_id"], set()).add(row["role_id"])

    def is_enabled(self, guild_id: int) -> bool:
        return guild_id in self._enabled

    def get_mode(self, guild_id: int) -> str:
        return self._modes.get(guild_id, MODE_INCLUDE)

    def get_roles(self, guild_id: int, mode: str | None = None) -> list[int]:
        mode = mode or self.get_mode(guild_id)
        return sorted(self._lists[mode].get(guild_id, ()))

    def set_enabled(self, guild_id: int, enabled: bool) -> None:
        with db_cursor(commit=True) as cur:
            cur.execute(
                """INSERT INTO sticky_roles_config (guild_id, enabled) VALUES (%s, %s)
                   ON CONFLICT (guild_id) DO UPDATE SET enabled = EXCLUDED.enabled""",
                (guild_id, enabled),
            )
            if not enabled:
                cur.execute("DELETE FROM sticky_roles_saved WHERE guild_id = %s", (guild_id,))

        if enabled:
            self._enabled.add(guild_id)
        else:
            self._enabled.discard(guild_id)

    def set_mode(self, guild_id: int, mode: str) -> None:
        if mode not in MODES:
            raise ValueError(f"Unknown sticky roles mode: {mode!r}")

        with db_cursor(commit=True) as cur:
            cur.execute(
                """INSERT INTO sticky_roles_config (guild_id, enabled, mode) VALUES (%s, FALSE, %s)
                   ON CONFLICT (guild_id) DO UPDATE SET mode = EXCLUDED.mode""",
                (guild_id, mode),
            )
        self._modes[guild_id] = mode

    def add_role(self, guild_id: int, role_id: int, mode: str | None = None) -> bool:
        mode = mode or self.get_mode(guild_id)
        with db_cursor(commit=True) as cur:
            cur.execute(
                f"""INSERT INTO {LIST_TABLES[mode]} (guild_id, role_id) VALUES (%s, %s)
                    ON CONFLICT DO NOTHING""",
                (guild_id, role_id),
            )
            added = cur.rowcount > 0

        if added:
            self._lists[mode].setdefault(guild_id, set()).add(role_id)
        return added

    def remove_role(self, guild_id: int, role_id: int, mode: str | None = None) -> bool:
        mode = mode or self.get_mode(guild_id)
        with db_cursor(commit=True) as cur:
            cur.execute(
                f"DELETE FROM {LIST_TABLES[mode]} WHERE guild_id = %s AND role_id = %s",
                (guild_id, role_id),
            )
            removed = cur.rowcount > 0

        if removed:
            roles = self._lists[mode].get(guild_id)
            if roles:
                roles.discard(role_id)
                if not roles:
                    del self._lists[mode][guild_id]
        return removed

    def remove_role_everywhere(self, guild_id: int, role_id: int) -> None:
        for mode in MODES:
            if role_id in self._lists[mode].get(guild_id, ()):
                self.remove_role(guild_id, role_id, mode)

    def configure(self, guild_id: int, enabled: bool, role_ids: list[int], mode: str | None = None, excluded_ids: list[int] | None = None) -> None:
        if mode and mode not in MODES:
            raise ValueError(f"Unknown sticky roles mode: {mode!r}")

        mode = mode or self.get_mode(guild_id)
        new_lists = {MODE_INCLUDE: sorted(set(role_ids))}
        if excluded_ids is not None:
            new_lists[MODE_EXCLUDE] = sorted(set(excluded_ids))

        with db_cursor(commit=True) as cur:
            cur.execute(
                """INSERT INTO sticky_roles_config (guild_id, enabled, mode) VALUES (%s, %s, %s)
                   ON CONFLICT (guild_id) DO UPDATE SET enabled = EXCLUDED.enabled, mode = EXCLUDED.mode""",
                (guild_id, enabled, mode),
            )
            for list_mode, ids in new_lists.items():
                table = LIST_TABLES[list_mode]
                cur.execute(f"DELETE FROM {table} WHERE guild_id = %s", (guild_id,))
                if ids:
                    cur.executemany(
                        f"INSERT INTO {table} (guild_id, role_id) VALUES (%s, %s)",
                        [(guild_id, role_id) for role_id in ids],
                    )
            if not enabled:
                cur.execute("DELETE FROM sticky_roles_saved WHERE guild_id = %s", (guild_id,))

        if enabled:
            self._enabled.add(guild_id)
        else:
            self._enabled.discard(guild_id)

        self._modes[guild_id] = mode
        for list_mode, ids in new_lists.items():
            if ids:
                self._lists[list_mode][guild_id] = set(ids)
            else:
                self._lists[list_mode].pop(guild_id, None)

    @staticmethod
    def saved_count(guild_id: int) -> int:
        """How many former members have roles waiting for them."""
        with db_cursor() as cur:
            cur.execute("SELECT count(*) AS total FROM sticky_roles_saved WHERE guild_id = %s", (guild_id,))
            row = cur.fetchone()
        return int(row["total"]) if row else 0

    @staticmethod
    def _temp_role_ids(guild_id: int, user_id: int) -> set[int]:
        with db_cursor() as cur:
            cur.execute(
                "SELECT role_id FROM temp_roles WHERE guild_id = %s AND user_id = %s",
                (guild_id, user_id),
            )
            return {row["role_id"] for row in cur.fetchall()}

    @staticmethod
    def _save_member(guild_id: int, user_id: int, role_ids: list[int]) -> None:
        with db_cursor(commit=True) as cur:
            if not role_ids:
                cur.execute(
                    "DELETE FROM sticky_roles_saved WHERE guild_id = %s AND user_id = %s",
                    (guild_id, user_id),
                )
                return

            cur.execute(
                """INSERT INTO sticky_roles_saved (guild_id, user_id, role_ids, saved_at)
                   VALUES (%s, %s, %s::bigint[], now())
                   ON CONFLICT (guild_id, user_id) DO UPDATE SET
                       role_ids = EXCLUDED.role_ids,
                       saved_at = EXCLUDED.saved_at""",
                (guild_id, user_id, role_ids),
            )

    @staticmethod
    def _take_member(guild_id: int, user_id: int) -> list[int]:
        """Returns the saved roles of a member and deletes the record in the same statement."""
        with db_cursor(commit=True) as cur:
            cur.execute(
                """DELETE FROM sticky_roles_saved WHERE guild_id = %s AND user_id = %s
                   RETURNING role_ids""",
                (guild_id, user_id),
            )
            row = cur.fetchone()
        return list(row["role_ids"]) if row else []

    @staticmethod
    def _can_give(guild: disnake.Guild, role: disnake.Role) -> bool:
        me = guild.me
        return bool(
            me
            and me.guild_permissions.manage_roles
            and not role.is_default()
            and not role.managed
            and role < me.top_role
        )

    def _should_keep(self, guild_id: int, role_id: int) -> bool:
        listed = self._lists[self.get_mode(guild_id)].get(guild_id)

        if self.get_mode(guild_id) == MODE_EXCLUDE:
            return not listed or role_id not in listed
        return not listed or role_id in listed

    # ------------------------------------------------------------------ events

    @commands.Cog.listener()
    async def on_member_remove(self, member: disnake.Member):
        guild = member.guild

        if member.bot or not self.is_enabled(guild.id):
            return

        temp_role_ids = self._temp_role_ids(guild.id, member.id)

        role_ids = [role.id for role in member.roles
            if not role.is_default()
            and not role.managed
            and role.id not in temp_role_ids
            and self._should_keep(guild.id, role.id)
        ]

        self._save_member(guild.id, member.id, role_ids)

    @commands.Cog.listener()
    async def on_member_join(self, member: disnake.Member):
        guild = member.guild
        gid = guild.id

        if member.bot or not self.is_enabled(gid):
            return None

        me = guild.me
        if not me or not me.guild_permissions.manage_roles:
            return await send_log(
                gid,
                i18n.t("sticky_roles_cog.logs.failed_title", locale=gid),
                color=LogColor.Member,
                category=LogCategory.roles,
                fields=[
                    (i18n.t("logs_cog.fields.member", locale=gid), f"{member.mention} ({member.id})"),
                    (i18n.t("logs_cog.fields.reason", locale=gid), i18n.t("sticky_roles_cog.logs.no_manage_roles", locale=gid)),
                ],
            )

        saved_ids = self._take_member(gid, member.id)

        if not saved_ids:
            return None

        to_give: list[disnake.Role] = []

        for role_id in saved_ids:
            role = guild.get_role(role_id)

            if not role or role in member.roles or not self._should_keep(gid, role_id) or not self._can_give(guild, role):
                continue

            to_give.append(role)

        if not to_give:
            return None

        try:
            await member.add_roles(
                *to_give,
                reason=i18n.t("sticky_roles_cog.audit_reason", locale=gid, custom_emojis=False),
                atomic=False,
            )
        except (disnake.Forbidden, disnake.HTTPException) as error:
            return await send_log(
                gid,
                i18n.t("sticky_roles_cog.logs.failed_title", locale=gid),
                color=LogColor.Member,
                category=LogCategory.roles,
                fields=[
                    (i18n.t("logs_cog.fields.member", locale=gid), f"{member.mention} ({member.id})"),
                    (i18n.t("logs_cog.fields.reason", locale=gid), str(error)[:1000]),
                ],
            )

        return await send_log(
            gid,
            i18n.t("sticky_roles_cog.logs.restored_title", locale=gid),
            color=LogColor.Member,
            category=LogCategory.roles,
            fields=[
                (i18n.t("logs_cog.fields.member", locale=gid), f"{member.mention} ({member.id})"),
                (i18n.t("logs_cog.fields.role", locale=gid), " ".join(role.mention for role in to_give)),
            ],
        )

    @commands.Cog.listener()
    async def on_guild_role_delete(self, role: disnake.Role):
        self.remove_role_everywhere(role.guild.id, role.id)

    @commands.Cog.listener()
    async def on_guild_remove(self, guild: disnake.Guild):
        with db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM sticky_roles_saved WHERE guild_id = %s", (guild.id,))

    @tasks.loop(hours=24)
    async def cleanup_loop(self):
        if RETENTION_DAYS <= 0:
            return

        with db_cursor(commit=True) as cur:
            cur.execute(
                "DELETE FROM sticky_roles_saved WHERE saved_at < now() - make_interval(days => %s)",
                (RETENTION_DAYS,),
            )

    @cleanup_loop.before_loop
    async def before_cleanup_loop(self):
        await self.bot.wait_until_ready()

    # ------------------------------------------------------------------ commands

    @commands.slash_command(
        name="sticky_roles",
        description=localized("commands.sticky_roles.description"),
        contexts=disnake.InteractionContextTypes(guild=True),
    )
    @require_permissions([{Permission.ManageStickyRoles: True}, {disnake.Permissions(administrator=True): True}])
    async def sticky_roles_command(self, inter: disnake.ApplicationCommandInteraction):
        await inter.response.defer(ephemeral=True)
        view = StickyRolesView(self, inter)
        await inter.edit_original_response(embed=view.embed(), view=view)


def setup(bot: commands.Bot):
    bot.add_cog(StickyRolesCog(bot))
