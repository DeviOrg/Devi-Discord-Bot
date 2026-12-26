from __future__ import annotations

import disnake

from cogs.warns import punishments
from duration_utils import parse_duration_seconds
from emojis import get_component_emoji

Style = disnake.ButtonStyle
MAX_XP = punishments.MAX_XP
MAX_ROLES = punishments.MAX_ROLES


class WarnPagesMixin:
    warn_level: int | None = None  # the opened level; None = the list

    def _warn_text(self, key: str, **fmt) -> str:
        return self.t(f"warns.{key}", **fmt)

    def _warn_plain(self, key: str) -> str:
        return self.plain(f"warns.{key}")

    def _levels_enabled(self) -> bool:
        cog = self.bot.get_cog("LevelsCog")
        return bool(cog and cog._guild_settings(self.gid).enabled)

    # ------------------------------------------------------------------ layout

    def _build_warns(self):
        levels = punishments.get_levels(self.gid)
        if self.warn_level not in levels:
            self.warn_level = None

        if self.warn_level is None:
            if levels:
                options = [
                    disnake.SelectOption(
                        label=f"{self._warn_plain('count_label')}: {count}"[:100],
                        value=str(count),
                        emoji=get_component_emoji("warning"),
                    )
                    for count in levels
                ]
                self._add(disnake.ui.StringSelect(placeholder=self._warn_plain("pick_level")[:150],
                                                  options=options, row=0), self._open_warn_level)
            self._button(self._warn_plain("btn_add"), self._add_level_modal, 1, "plus", Style.success,
                         len(levels) >= punishments.MAX_LEVELS)

            current = punishments.get_final_mode(self.gid)
            modes = [
                disnake.SelectOption(
                    label=self._warn_plain(f"modes.{mode}.name")[:100],
                    description=self._warn_plain(f"modes.{mode}.description")[:100],
                    value=mode,
                    default=mode == current,
                )
                for mode in punishments.FINAL_MODES
            ]
            self._add(disnake.ui.StringSelect(options=modes, row=2), self._set_final_mode)
            return

        self._button(self._warn_plain("btn_timeout"), self._timeout_modal, 0, "hourglass_end")
        self._button(self._warn_plain("btn_removal"), self._removal_modal, 0, "boot")
        self._button(self._warn_plain("btn_roles"), self._roles_modal, 0, "theater_masks")
        self._button(self._warn_plain("btn_xp"), self._xp_modal, 0, "chart", disabled=not self._levels_enabled())
        self._button(self._warn_plain("btn_delete"), self._delete_warn_level, 1, "trash", Style.danger)
        self._button(self._warn_plain("btn_to_list"), self._to_warn_list, 1, "door")

    def _text_warns(self):
        levels = punishments.get_levels(self.gid)
        nothing = f"-# {self._warn_text('no_actions')}"

        if self.warn_level in levels:
            lines = [f"### {self._warn_text('level_title', count=self.warn_level)}"]
            texts = punishments.describe(levels[self.warn_level], self.gid)
            lines += [f"- {text}" for text in texts.values()] or [nothing]
            if not self._levels_enabled():
                lines += ["", f"-# {self._warn_text('levels_off')}"]
            return lines

        lines = []
        for count, actions in levels.items():
            texts = punishments.describe(actions, self.gid)
            lines.append(f"**{count}** → " + (" · ".join(texts.values()) or nothing.removeprefix("-# ")))
        lines = lines or [self._warn_text("empty")]
        mode = punishments.get_final_mode(self.gid)
        return lines + ["", self._warn_text("final", mode=self._warn_text(f"modes.{mode}.name"))]

    # ------------------------------------------------------------------ actions

    async def _open_warn_level(self, inter, values):
        self.warn_level = int(values[0])
        await self.refresh(inter)

    async def _to_warn_list(self, inter):
        self.warn_level = None
        await self.refresh(inter)

    async def _set_final_mode(self, inter, values):
        punishments.set_final_mode(self.gid, values[0])
        await self.saved(inter, self._warn_text(f"modes.{values[0]}.name"))

    async def _delete_warn_level(self, inter):
        count, self.warn_level = self.warn_level, None
        punishments.delete_level(self.gid, count)
        await self.saved(inter, f"{self._warn_text('level_title', count=count)}: ✕")

    async def _save_actions(self, inter, count: int, keys: tuple[str, ...], values: dict):
        """Replaces the `keys` of the level with `values`; an empty value removes the action."""
        levels = punishments.get_levels(self.gid)
        if count not in levels:
            return await self.refresh(inter)
        actions = {k: v for k, v in levels[count].items() if k not in keys}
        actions.update({k: v for k, v in values.items() if v})
        punishments.save_level(self.gid, count, actions)
        texts = " · ".join(punishments.describe(actions, self.gid).values()) or "—"
        await self.saved(inter, f"{self._warn_text('level_title', count=count)}: {texts}")

    async def _warn_modal(self, inter, title: str, components: list, submit):
        from cogs.settings.hub import _Modal

        await inter.response.send_modal(_Modal(self, self._warn_plain(title), components, submit))

    def _number_input(self, label: str, custom_id: str, value: str = "", required: bool = False):
        kwargs = {"value": value} if value else {}
        return self._text_input(self._warn_plain(label), custom_id, required=required, max_length=30, **kwargs)

    async def _add_level_modal(self, inter):
        async def submit(modal):
            raw = modal.text_values["count"].strip()
            count = int(raw) if raw.isdecimal() else 0
            if not 1 <= count <= punishments.MAX_WARNS_COUNT:
                return await self.refresh(modal, self._warn_text("bad_number"))
            levels = punishments.get_levels(self.gid)
            if count not in levels:
                if len(levels) >= punishments.MAX_LEVELS:
                    return await self.refresh(modal, self.t("limit"))
                punishments.save_level(self.gid, count, {})
            self.warn_level = count
            await self.refresh(modal)

        await self._warn_modal(inter, "btn_add", [self._number_input("count_label", "count", required=True)], submit)

    async def _duration(self, modal, raw: str, limit: int):
        raw = raw.strip()
        if not raw:
            return 0, None
        seconds, error = parse_duration_seconds(raw, locale=self.gid)
        if error:
            return None, error
        if seconds > limit:
            return None, self._warn_text("bad_number")
        return seconds, None

    def _current(self, count: int) -> dict:
        return punishments.get_levels(self.gid).get(count, {})

    def _as_input(self, seconds: int) -> str:
        return punishments.format_duration(seconds, self.gid) if seconds else ""

    async def _timeout_modal(self, inter):
        count = self.warn_level

        async def submit(modal):
            seconds, error = await self._duration(modal, modal.text_values["duration"], punishments.MAX_TIMEOUT)
            if error:
                return await self.refresh(modal, error)
            await self._save_actions(modal, count, ("timeout",), {"timeout": seconds})

        await self._warn_modal(inter, "btn_timeout", [
            self._number_input("timeout_label", "duration", self._as_input(self._current(count).get("timeout", 0))),
        ], submit)

    async def _removal_modal(self, inter):
        count = self.warn_level
        actions = self._current(count)
        current = actions.get("removal", "none")
        options = [
            disnake.SelectOption(label=self._warn_plain(f"removal_{kind}")[:100], value=kind, default=kind == current)
            for kind in ("none", "kick", "ban")
        ]

        async def submit(modal):
            kind = (modal.values.get("kind") or ["none"])[0]
            seconds, error = await self._duration(modal, modal.text_values["duration"], punishments.MAX_BAN)
            if error:
                return await self.refresh(modal, error)
            await self._save_actions(modal, count, ("removal", "ban_duration"), {
                "removal": kind if kind != "none" else None,
                "ban_duration": seconds if kind == "ban" else 0,
            })

        await self._warn_modal(inter, "btn_removal", [
            disnake.ui.Label(self._warn_plain("btn_removal")[:45],
                             disnake.ui.StringSelect(custom_id="kind", options=options)),
            self._number_input("ban_label", "duration", self._as_input(actions.get("ban_duration", 0))),
        ], submit)

    async def _roles_modal(self, inter):
        count = self.warn_level
        actions = self._current(count)

        def role_select(key: str):
            current = [r for r in map(inter.guild.get_role, actions.get(key, [])) if r]
            return disnake.ui.Label(self._warn_plain(f"{key}_label")[:45], disnake.ui.RoleSelect(
                custom_id=key, min_values=0, max_values=MAX_ROLES, required=False,
                default_values=current or None,
            ))

        async def submit(modal):
            values, rejected = {}, False
            guild, author = modal.guild, modal.author
            for key in ("add_roles", "remove_roles"):
                values[key] = []
                for raw in modal.values.get(key) or []:
                    role = guild.get_role(int(raw))

                    if (role is None or role.is_default() or role.managed or role >= guild.me.top_role
                            or (author.id != guild.owner_id and role >= author.top_role)):
                        rejected = True
                    else:
                        values[key].append(role.id)
            if rejected:
                return await self.refresh(modal, self.t("bad_role"))
            await self._save_actions(modal, count, ("add_roles", "remove_roles"), values)

        await self._warn_modal(inter, "btn_roles", [role_select("add_roles"), role_select("remove_roles")], submit)

    async def _xp_modal(self, inter):
        count = self.warn_level
        actions = self._current(count)

        async def submit(modal):
            raw = modal.text_values["xp"].strip() or "0"
            seconds, error = await self._duration(modal, modal.text_values["voice"], punishments.MAX_BAN)
            if error:
                return await self.refresh(modal, error)
            if not raw.isdecimal() or int(raw) > MAX_XP or (seconds and seconds < 60):
                return await self.refresh(modal, self._warn_text("bad_number"))
            await self._save_actions(modal, count, ("xp", "voice"), {"xp": int(raw), "voice": seconds // 60})

        await self._warn_modal(inter, "btn_xp", [
            self._number_input("xp_label", "xp", str(actions.get("xp") or "")),
            self._number_input("voice_label", "voice", self._as_input(actions.get("voice", 0) * 60)),
        ], submit)
