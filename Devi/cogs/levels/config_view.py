from __future__ import annotations

import asyncio

import disnake

import i18n
from emojis import format_custom_emojis, get_component_emoji
from permissions import Permission, has_permissions

from .formula import DEFAULT_FORMULA, MAX_FORMULA_LENGTH, MAX_LEVEL, FormulaError, compile_formula

Style = disnake.ButtonStyle

BUTTON_EMOJI = {
    "system": "gear", "text": "chat", "voice": "microphone", "xp": "lightning", "formula": "scroll",
    "card": "star", "blacklist": "no_entry", "rewards": "crown", "members": "user", "back": "door",
    "upload": "outbox", "reset": "trash", "add_level": "plus", "add_voice": "plus",
    "delete_level": "trash", "delete_voice": "trash", "set_level": "pencil", "set_xp": "writing",
}
PAGE_EMOJI = {"main": "gear", "card": "star", "blacklist": "no_entry", "rewards": "crown", "members": "user"}
BAR_LENGTH = 12


def _bar(done: int, total: int) -> str:
    filled = round(BAR_LENGTH * done / total) if total else 0
    return "▰" * filled + "▱" * (BAR_LENGTH - filled)


def _t(key: str, gid: int, **fmt) -> str:
    return i18n.t(f"levels_cog.{key}", locale=gid, **fmt)


def _number(value: int) -> str:
    return f"{value:,}".replace(",", " ")


def _allowed(inter: disnake.Interaction) -> bool:
    """Permissions are re-checked on every click"""
    member = inter.author
    return member.guild_permissions.administrator or has_permissions(member, inter.channel, Permission.ManageLevelSystem)


def _parse_int(raw: str, low: int, high: int) -> int | None:
    raw = raw.strip()
    if not (raw.isascii() and raw.isdigit() and len(raw) <= 12):
        return None
    value = int(raw)
    return value if low <= value <= high else None


class _Modal(disnake.ui.Modal):
    def __init__(self, title: str, components: list, handler):
        super().__init__(title=title[:45], components=components, timeout=600)
        self.handler = handler

    async def callback(self, inter: disnake.ModalInteraction):
        if not _allowed(inter):
            return await inter.response.send_message(_t("config.no_access", inter.guild_id), ephemeral=True)
        await self.handler(inter)


class LevelsConfigView(disnake.ui.View):
    def __init__(self, cog, inter: disnake.ApplicationCommandInteraction):
        super().__init__(timeout=600)
        self.cog = cog
        self.origin = inter
        self.gid = inter.guild_id
        self.page = "main"
        self.notice: str | None = None
        self.add_role: disnake.Role | None = None
        self.remove_role: disnake.Role | None = None
        self.member: disnake.Member | None = None
        self._build()

    # ------------------------------------------------------------------ helpers

    @property
    def settings(self):
        return self.cog._guild_settings(self.gid)

    def t(self, key: str, **fmt) -> str:
        return _t(key, self.gid, **fmt)

    async def interaction_check(self, inter: disnake.MessageInteraction) -> bool:
        if inter.author.id == self.origin.author.id and _allowed(inter):
            return True
        await inter.response.send_message(self.t("config.no_access"), ephemeral=True)
        return False

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True
        try:
            await self.origin.edit_original_response(view=self)
        except disnake.HTTPException:
            pass

    async def refresh(self, inter, notice: str | None = None) -> None:
        self.notice = notice
        self._build()
        embed = await self.embed()
        if inter.response.is_done():
            await inter.edit_original_response(embed=embed, view=self)
        else:
            await inter.response.edit_message(embed=embed, view=self)

    def _button(self, key: str, handler, row: int, style=Style.secondary, disabled: bool = False):
        button = disnake.ui.Button(
            label=self.t(f"config.{key}")[:80], style=style, row=row, disabled=disabled,
            emoji=get_component_emoji(BUTTON_EMOJI.get(key)),
        )
        button.callback = handler
        self.add_item(button)

    def _select(self, cls, key: str, handler, row: int):
        select = cls(placeholder=self.t(f"config.{key}")[:150], min_values=0, max_values=1, row=row)

        async def callback(inter: disnake.MessageInteraction):
            await handler(inter, select.values[0] if select.values else None)

        select.callback = callback
        self.add_item(select)

    def _goto(self, page: str):
        async def handler(inter: disnake.MessageInteraction):
            self.page = page
            self.add_role = self.remove_role = self.member = None
            await self.refresh(inter)

        return handler

    def _input(self, key: str, custom_id: str, value: str = "", required: bool = True, max_length: int = 12):
        return disnake.ui.Label(
            self.t(f"config.{key}")[:45],
            disnake.ui.TextInput(custom_id=custom_id, value=value or None, required=required, max_length=max_length),
        )

    # ------------------------------------------------------------------ layout

    def _build(self) -> None:
        self.clear_items()
        s = self.settings

        if self.page == "main":
            for column, key in (("enabled", "system"), ("text_enabled", "text"), ("voice_enabled", "voice")):
                style = Style.success if getattr(s, column) else Style.secondary
                self._button(key, self._toggle(column), 0, style)
            self._button("xp", self._xp_modal, 1, Style.primary)
            self._button("formula", self._formula_modal, 1, Style.primary)
            self._button("card", self._goto("card"), 1, Style.primary)
            for page in ("blacklist", "rewards", "members"):
                self._button(page, self._goto(page), 2)
            return

        back_row = 1
        if self.page == "card":
            self._button("upload", self._card_modal, 0, Style.primary)
            self._button("reset", self._card_reset, 0, Style.danger)
            back_row = 0
        elif self.page == "blacklist":
            self._select(disnake.ui.RoleSelect, "ph_role_toggle", self._toggle_blacklist("role"), 0)
            self._select(disnake.ui.ChannelSelect, "ph_channel_toggle", self._toggle_blacklist("channel"), 1)
            back_row = 2
        elif self.page == "rewards":
            self._select(disnake.ui.RoleSelect, "ph_add", self._pick("add_role"), 0)
            self._select(disnake.ui.RoleSelect, "ph_remove", self._pick("remove_role"), 1)
            self._button("add_level", self._reward_modal("level", False), 2, Style.success)
            self._button("add_voice", self._reward_modal("voice", False), 2, Style.success)
            self._button("delete_level", self._reward_modal("level", True), 3, Style.danger)
            self._button("delete_voice", self._reward_modal("voice", True), 3, Style.danger)
            back_row = 4
        elif self.page == "members":
            self._select(disnake.ui.UserSelect, "ph_member", self._pick("member"), 0)
            self._button("set_level", self._member_modal("level"), 1, Style.primary, self.member is None)
            self._button("set_xp", self._member_modal("xp"), 1, Style.primary, self.member is None)
        self._button("back", self._goto("main"), back_row)

    async def embed(self) -> disnake.Embed:
        s = self.settings
        gid = self.gid
        none = self.t("blacklist.none")

        if self.page == "blacklist":
            text = self.t(
                "blacklist.list",
                roles=" ".join(f"<@&{i}>" for i in sorted(s.blacklist_roles)) or none,
                channels=" ".join(f"<#{i}>" for i in sorted(s.blacklist_channels)) or none,
            )
        elif self.page == "rewards":
            lines = [
                self.t(
                    "rewards.line",
                    target=self.cog.describe_goal(kind, threshold, gid),
                    added=f"<@&{add_id}>" if add_id else self.t("rewards.none"),
                    removed=f"<@&{remove_id}>" if remove_id else self.t("rewards.none"),
                )
                for (kind, threshold), (add_id, remove_id) in sorted(
                    s.rewards.items(), key=lambda item: (item[0][0] != "level", item[0][1])
                )
            ]
            text = self.t("rewards.list", lines="\n".join(lines)) if lines else self.t("rewards.empty")
            picked = [f"➕ {self.add_role.mention}" if self.add_role else "", f"➖ {self.remove_role.mention}" if self.remove_role else ""]
            text += "\n\n" + "  ".join(filter(None, picked))
        elif self.page == "members":
            if self.member:
                stats = await self.cog.stats_of(gid, self.member.id)
                text = self.t(
                    "config.member_info", member=self.member.mention, level=stats["level"],
                    xp=stats["xp_in_level"], needed=stats["xp_needed"], total=stats["total_xp"],
                    bar=_bar(stats["xp_in_level"], stats["xp_needed"]),
                )
            else:
                text = self.t("config.ph_member")
        elif self.page == "card":
            custom = self.cog.has_card(gid)
            text = self.t("config.card_custom" if custom else "config.card_default")
        else:
            def state(value: bool) -> str:
                return self.t("state.on" if value else "state.off")

            text = self.t(
                "settings",
                system=state(s.enabled), text=state(s.text_enabled), voice=state(s.voice_enabled),
                message_xp=s.message_xp, voice_xp=s.voice_xp,
                formula=s.formula.expression,
                roles=len(s.blacklist_roles), channels=len(s.blacklist_channels),
                **self.cog.timing(),
            )

        label = self.t("config.title" if self.page == "main" else f"config.{self.page}")
        title = format_custom_emojis(f";{PAGE_EMOJI[self.page]}; {label}")
        embed = disnake.Embed(title=title[:256], description=text.strip()[:4096], color=disnake.Color.purple())
        guild = self.origin.guild
        if guild:
            embed.set_footer(text=guild.name, icon_url=guild.icon.url if guild.icon else None)
        if self.notice:
            embed.add_field(name="\u200b", value=self.notice[:1024], inline=False)
        return embed

    # ------------------------------------------------------------------ main page

    def _toggle(self, column: str):
        async def handler(inter: disnake.MessageInteraction):
            await inter.response.defer()
            value = not getattr(self.settings, column)
            await asyncio.to_thread(self.cog._save_setting, self.gid, column, value)
            setattr(self.settings, column, value)
            await self.refresh(inter)

        return handler

    async def _xp_modal(self, inter: disnake.MessageInteraction):
        limit = self.cog.max_xp

        async def submit(modal: disnake.ModalInteraction):
            values = {name: _parse_int(modal.text_values[name], 0, limit) for name in ("message_xp", "voice_xp")}
            if None in values.values():
                return await self.refresh(modal, self.t("config.bad_number", min=0, max=limit))
            await modal.response.defer(with_message=False)
            for column, amount in values.items():
                await asyncio.to_thread(self.cog._save_setting, self.gid, column, amount)
                setattr(self.settings, column, amount)
            await self.refresh(modal)

        s = self.settings
        await inter.response.send_modal(_Modal(self.t("config.xp"), [
            self._input("f_message_xp", "message_xp", str(s.message_xp)),
            self._input("f_voice_xp", "voice_xp", str(s.voice_xp)),
        ], submit))

    async def _formula_modal(self, inter: disnake.MessageInteraction):
        async def submit(modal: disnake.ModalInteraction):
            expression = modal.text_values["formula"].strip()
            await modal.response.defer(with_message=False)
            try:
                formula = await asyncio.to_thread(compile_formula, expression or DEFAULT_FORMULA)
            except FormulaError as error:
                return await self.refresh(modal, self.t(f"formula_errors.{error.code}", detail=error.detail, max=MAX_LEVEL))

            is_default = formula.expression == compile_formula(DEFAULT_FORMULA).expression
            await asyncio.to_thread(self.cog._save_setting, self.gid, "formula", None if is_default else formula.expression)
            self.settings.formula = formula
            if is_default:
                notice = self.t("formula_reset", formula=DEFAULT_FORMULA)
            else:
                notice = self.t(
                    "formula_set", formula=formula.expression,
                    l0=_number(formula.step(0)), l10=_number(formula.step(10)), l50=_number(formula.step(50)),
                )
            await self.refresh(modal, notice)

        await inter.response.send_modal(_Modal(self.t("config.formula"), [
            self._input("f_formula", "formula", self.settings.formula.expression, False, MAX_FORMULA_LENGTH),
        ], submit))

    # ------------------------------------------------------------------ card

    async def _card_modal(self, inter: disnake.MessageInteraction):
        async def submit(modal: disnake.ModalInteraction):
            attachment = modal.resolved_values["image"][0]
            await modal.response.defer(with_message=False)
            await self.refresh(modal, await self.cog.upload_card(modal.guild, modal.author, attachment))

        upload = disnake.ui.Label(self.t("config.f_image")[:45], disnake.ui.FileUpload(custom_id="image"))
        await inter.response.send_modal(_Modal(self.t("config.card"), [upload], submit))

    async def _card_reset(self, inter: disnake.MessageInteraction):
        await inter.response.defer()
        await self.refresh(inter, await self.cog.remove_card(inter.guild, inter.author))

    # ------------------------------------------------------------------ blacklist

    def _toggle_blacklist(self, kind: str):
        async def handler(inter: disnake.MessageInteraction, target):
            if target is None:
                return await self.refresh(inter)
            await inter.response.defer()
            await self.refresh(inter, await self.cog.toggle_blacklist(self.gid, kind, target))

        return handler

    # ------------------------------------------------------------------ rewards and members

    def _pick(self, attribute: str):
        async def handler(inter: disnake.MessageInteraction, value):
            setattr(self, attribute, value)
            await self.refresh(inter)

        return handler

    def _reward_modal(self, kind: str, delete: bool):
        async def handler(inter: disnake.MessageInteraction):
            if not delete and not (self.add_role or self.remove_role):
                return await self.refresh(inter, self.t("config.pick_role"))
            limit = MAX_LEVEL if kind == "level" else self.cog.max_voice_minutes

            async def submit(modal: disnake.ModalInteraction):
                value = _parse_int(modal.text_values["value"], 1, limit)
                if value is None:
                    return await self.refresh(modal, self.t("config.bad_number", min=1, max=limit))
                await modal.response.defer(with_message=False)
                notice = await self.cog.change_reward(
                    modal.guild, kind, value, delete, self.add_role, self.remove_role
                )
                await self.refresh(modal, notice)

            key = "f_level" if kind == "level" else "f_minutes"
            await inter.response.send_modal(_Modal(self.t("config.rewards"), [self._input(key, "value")], submit))

        return handler

    def _member_modal(self, what: str):
        async def handler(inter: disnake.MessageInteraction):
            async def submit(modal: disnake.ModalInteraction):
                high = MAX_LEVEL if what == "level" else 10 ** 12 - 1
                value = _parse_int(modal.text_values["value"], 0, high)
                if value is None:
                    return await self.refresh(modal, self.t("config.bad_number", min=0, max=high))
                await modal.response.defer(with_message=False)
                await self.refresh(modal, await self.cog.change_member(self.gid, self.member, what, value))

            key = "f_level" if what == "level" else "f_xp"
            await inter.response.send_modal(_Modal(self.t(f"config.set_{what}"), [self._input(key, "value")], submit))

        return handler
