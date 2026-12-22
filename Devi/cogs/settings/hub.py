"""The hub itself: the overview and the pages of the features that had no panel of their own."""

from __future__ import annotations

import re

import disnake

import i18n
from apis_integration.topgg import validate_vote
from cogs.birthdays import get_birthday_channel, remove_birthday_channel, set_birthday_channel
from cogs.dashboard_api import (
    MAX_NAME_TEMPLATE_LENGTH,
    MAX_PATTERN_LENGTH,
    MAX_PUNISHMENT_SECONDS,
    MAX_RESPONSE_LENGTH,
    MAX_RESPONSES_PER_TRIGGER,
    MAX_TRIGGERS_PER_GUILD,
)
from cogs.guild_logs.logs import LogCategory, LogColor, get_log_channel_id, send_log
from cogs.honeypots import DEFAULT_TIMEOUT, MAX_TIMEOUT, PunishmentType
from cogs.personalization import SOURCE_COMMAND, PersonalizationError
from cogs.temp_voices import DEFAULT_NAME_TEMPLATE, get_guild_config, set_guild_config
from cogs.triggers import save_triggers
from cogs.warns.punishments import get_levels
from db import db_cursor
from duration_utils import parse_duration_seconds
from emojis import component_option_kwargs, format_custom_emojis, get_component_emoji
from localization import get_localization, set_localization
from permissions import all_permissions

from .embedded import open_embedded
from .sections import SECTIONS, Section
from cogs.warns.pages import WarnPagesMixin

Style = disnake.ButtonStyle
EMBEDDED = ("permissions", "logs", "levels", "sticky_roles")
TRIGGERS_PER_PAGE = 25
RESPONSES_TEXT_LIMIT = 3500


def _emoji(name: str) -> str:
    return format_custom_emojis(f";{name};")


def _code(text: str, limit: int = 80) -> str:
    text = text.replace("`", "'").replace("\n", " ")
    return f"`{text[:limit]}{'…' if len(text) > limit else ''}`"


class _Modal(disnake.ui.Modal):
    def __init__(self, view: "SettingsView", title: str, components: list, handler):
        super().__init__(title=title[:45], components=components, timeout=600)
        self.view = view
        self.section = view.page
        self.handler = handler

    async def callback(self, inter: disnake.ModalInteraction):
        if not SECTIONS[self.section].allowed(inter):
            return await inter.response.send_message(self.view.t("no_access"), ephemeral=True)
        await self.handler(inter)


class SettingsView(WarnPagesMixin, disnake.ui.View):
    def __init__(self, bot, inter: disnake.Interaction):
        super().__init__(timeout=600)
        self.bot = bot
        self.origin = inter
        self.gid = inter.guild_id
        self.page = "main"
        self.notice: str | None = None
        self.trigger_page = 0
        self.trigger: str | None = None  # the opened trigger; None = the list
        self.response_page = 0
        self._build()

    # ------------------------------------------------------------------ helpers

    def t(self, key: str, **fmt) -> str:
        return i18n.t(f"settings_cog.{key}", locale=self.gid, **fmt)

    def plain(self, key: str, **fmt) -> str:
        """For labels and placeholders: Discord does not render custom emojis there."""
        return i18n.t(f"settings_cog.{key}", locale=self.gid, custom_emojis=False, **fmt)

    def available(self) -> list[Section]:
        return [s for s in SECTIONS.values() if self.bot.get_cog(s.cog) and s.allowed(self.origin)]

    async def interaction_check(self, inter: disnake.MessageInteraction) -> bool:
        allowed = self.page == "main" or SECTIONS[self.page].allowed(inter)
        if inter.author.id == self.origin.author.id and allowed:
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

    async def refresh(self, inter: disnake.Interaction, notice: str | None = None) -> None:
        self.notice = notice
        self._build()
        if inter.response.is_done():
            await inter.edit_original_response(embed=self.embed(), view=self)
        else:
            await inter.response.edit_message(embed=self.embed(), view=self)

    async def log(self, inter: disnake.Interaction, details: str) -> None:
        await send_log(
            inter.guild,
            self.t("log_title"),
            color=LogColor.Bot,
            category=LogCategory.settings,
            fields=[
                (i18n.t("logs_cog.fields.moderator", locale=self.gid), f"{inter.author.mention} ({inter.author.id})"),
                (self.t(f"sections.{self.page}.name"), details[:1000]),
            ],
        )

    async def saved(self, inter: disnake.Interaction, details: str) -> None:
        await self.refresh(inter, self.t("saved"))
        await self.log(inter, details)

    async def open_hub(self, inter: disnake.MessageInteraction) -> None:
        view = SettingsView(self.bot, inter)
        await inter.response.edit_message(embed=view.embed(), view=view)

    # ------------------------------------------------------------------ components

    def _button(self, label: str, handler, row: int, emoji: str, style=Style.secondary, disabled: bool = False):
        button = disnake.ui.Button(
            label=label[:80], style=style, row=row, disabled=disabled, emoji=get_component_emoji(emoji)
        )
        button.callback = handler
        self.add_item(button)

    def _add(self, item, handler) -> None:
        async def callback(inter: disnake.MessageInteraction):
            await handler(inter, inter.values or [])

        item.callback = callback
        self.add_item(item)

    def _channel_select(self, placeholder: str, kind: disnake.ChannelType, current_id, handler, row: int):
        current = self.origin.guild.get_channel(current_id or 0)
        self._add(
            disnake.ui.ChannelSelect(
                placeholder=placeholder[:150], channel_types=[kind], min_values=0, max_values=1, row=row,
                default_values=[current] if current else None,
            ),
            handler,
        )

    def _picked_channel(self, inter, values):
        return inter.guild.get_channel(int(values[0])) if values else None

    def _text_input(self, label: str, custom_id: str, **kwargs):
        return disnake.ui.Label(label[:45], disnake.ui.TextInput(custom_id=custom_id, **kwargs))

    # ------------------------------------------------------------------ layout

    def _build(self) -> None:
        self.clear_items()
        if self.page == "main":
            options = [
                disnake.SelectOption(
                    label=self.plain(f"sections.{s.key}.name")[:100],
                    description=self.plain(f"sections.{s.key}.description")[:100],
                    value=s.key,
                    emoji=get_component_emoji(s.emoji),
                )
                for s in self.available()
            ]
            if options:
                self._add(disnake.ui.StringSelect(placeholder=self.plain("select_section")[:150], options=options),
                          self._open_section)
            return

        getattr(self, f"_build_{self.page}")()
        self._button(self.plain("back"), self._back, 4, "gear")

    def embed(self) -> disnake.Embed:
        if self.page == "main":
            lines = [f"## {self.t('title')}", f"-# {self.t('subtitle')}", ""]
            for s in self.available():
                lines.append(f"{_emoji(s.emoji)} **{self.t(f'sections.{s.key}.name')}** — {self._status(s.key)}")
        else:
            section = SECTIONS[self.page]
            lines = [
                f"## {_emoji(section.emoji)} {self.t(f'sections.{self.page}.name')}",
                f"-# {self.t(f'sections.{self.page}.description')}",
                "",
                *getattr(self, f"_text_{self.page}")(),
            ]

        if self.notice:
            lines += ["", f"> {self.notice}"]

        embed = disnake.Embed(description="\n".join(lines)[:4096], color=disnake.Color.purple())
        guild = self.origin.guild
        embed.set_footer(text=guild.name, icon_url=guild.icon.url if guild.icon else None)
        return embed

    def _channel_line(self, channel_id) -> str:
        return f"<#{channel_id}>" if channel_id else self.t("off")

    def _status(self, key: str) -> str:
        gid = self.gid
        cog = self.bot.get_cog(SECTIONS[key].cog)
        match key:
            case "language":
                return i18n.get_locale_display_name(get_localization(gid))
            case "permissions":
                grants = all_permissions(gid)
                count = len(grants["users"]) + len(grants["roles"]) + len(grants["channels"]) + bool(grants["guild"])
                return self.t("count", count=count)
            case "logs":
                return self._channel_line(get_log_channel_id(gid))
            case "levels":
                return self.t("on" if cog._guild_settings(gid).enabled else "off")
            case "sticky_roles":
                return self.t("on" if cog.is_enabled(gid) else "off")
            case "triggers":
                return self.t("count", count=len(cog.triggers.get(gid, {})))
            case "voice":
                config = get_guild_config(gid)
                return self._channel_line(config and config["lobby_channel_id"])
            case "honeypot":
                config = cog.get_honeypot_channel(gid)
                return self._channel_line(config and config[0])
            case "warns":
                return self.t("count", count=len(get_levels(gid)))
            case "birthdays":
                return self._channel_line(get_birthday_channel(gid))
            case _:
                state = cog.serialize(self.origin.guild)
                return self.t("custom" if state["avatar_custom"] or state["banner_custom"] else "default")

    async def _open_section(self, inter: disnake.MessageInteraction, values: list):
        key = values[0]
        section = SECTIONS[key]
        if not (self.bot.get_cog(section.cog) and section.allowed(inter)):
            return await inter.response.send_message(self.t("no_access"), ephemeral=True)

        if key in EMBEDDED:
            self.stop()
            return await open_embedded(key, self.bot, self.open_hub, inter)

        self.page = key
        await self.refresh(inter)

    async def _back(self, inter: disnake.MessageInteraction):
        self.page = "main"
        self.trigger = None
        self.warn_level = None
        await self.refresh(inter)

    # ------------------------------------------------------------------ language

    def _build_language(self):
        current = i18n.resolve_locale_code(get_localization(self.gid))
        options = []
        for code in i18n.available_locales():
            flag = re.search(r"<a?:\w+:\d+>", i18n.get_locale_display_name(code))
            options.append(disnake.SelectOption(
                label=i18n.get_locale_display_name(code, with_flag=False),
                value=code,
                default=code == current,
                emoji=disnake.PartialEmoji.from_str(flag[0]) if flag else None,
            ))
        self._add(disnake.ui.StringSelect(options=options, row=0), self._set_language)

    def _text_language(self):
        return [self.t("language_current", language=i18n.get_locale_display_name(get_localization(self.gid)))]

    async def _set_language(self, inter, values):
        set_localization(self.gid, values[0])
        await self.saved(inter, i18n.get_locale_display_name(values[0]))

    # ------------------------------------------------------------------ birthdays

    def _build_birthdays(self):
        self._channel_select(self.plain("pick_channel"), disnake.ChannelType.text,
                             get_birthday_channel(self.gid), self._set_birthday, 0)

    def _text_birthdays(self):
        return [self.t("channel", channel=self._channel_line(get_birthday_channel(self.gid)))]

    async def _set_birthday(self, inter, values):
        channel = self._picked_channel(inter, values)
        if channel is None:
            remove_birthday_channel(self.gid)
            return await self.saved(inter, self.t("off"))
        if not channel.permissions_for(inter.guild.me).send_messages:
            return await self.refresh(inter, self.t("cant_send", channel=channel.mention))
        set_birthday_channel(self.gid, channel.id)
        await self.saved(inter, channel.mention)

    # ------------------------------------------------------------------ temporary voice channels

    def _build_voice(self):
        config = get_guild_config(self.gid)
        self._channel_select(self.plain("pick_lobby"), disnake.ChannelType.voice,
                             config and config["lobby_channel_id"], self._set_lobby, 0)
        if config:
            self._channel_select(self.plain("pick_category"), disnake.ChannelType.category,
                                 config["category_id"], self._set_category, 1)
        self._button(self.plain("btn_template"), self._template_modal, 2, "writing", Style.primary, config is None)

    def _text_voice(self):
        config = get_guild_config(self.gid)
        if not config:
            return [self.t("voice_off")]
        category = self.origin.guild.get_channel(config["category_id"] or 0)
        return [
            self.t("voice_lobby", channel=self._channel_line(config["lobby_channel_id"])),
            self.t("voice_category", category=category.name if category else "—"),
            self.t("voice_template", template=_code(config["name_template"])),
        ]

    def _save_voice(self, **changes) -> None:
        config = get_guild_config(self.gid) or {"category_id": None, "name_template": DEFAULT_NAME_TEMPLATE}
        config.update(changes)
        set_guild_config(self.gid, config["lobby_channel_id"], config["category_id"], config["name_template"])

    async def _set_lobby(self, inter, values):
        channel = self._picked_channel(inter, values)
        if channel is None:
            with db_cursor(commit=True) as cur:
                cur.execute("DELETE FROM temp_voice_config WHERE guild_id = %s", (self.gid,))
            return await self.saved(inter, self.t("off"))
        self._save_voice(lobby_channel_id=channel.id)
        await self.saved(inter, channel.mention)

    async def _set_category(self, inter, values):
        if not get_guild_config(self.gid):
            return await self.refresh(inter)
        category = self._picked_channel(inter, values)
        self._save_voice(category_id=category.id if category else None)
        await self.saved(inter, category.name if category else "—")

    async def _template_modal(self, inter: disnake.MessageInteraction):
        config = get_guild_config(self.gid)
        if not config:
            return await self.refresh(inter)

        async def submit(modal: disnake.ModalInteraction):
            template = modal.text_values["template"].strip() or DEFAULT_NAME_TEMPLATE
            if not get_guild_config(self.gid):
                return await self.refresh(modal)
            self._save_voice(name_template=template)
            await self.saved(modal, _code(template))

        await inter.response.send_modal(_Modal(self, self.plain("btn_template"), [
            self._text_input(self.plain("template_label"), "template", value=config["name_template"],
                             required=False, max_length=MAX_NAME_TEMPLATE_LENGTH),
        ], submit))

    # ------------------------------------------------------------------ honeypot

    def _honeypot(self):
        return self.bot.get_cog("HoneypotCog").get_honeypot_channel(self.gid)

    def _build_honeypot(self):
        config = self._honeypot()
        self._channel_select(self.plain("pick_channel"), disnake.ChannelType.text,
                             config and config[0], self._set_honeypot_channel, 0)
        if not config:
            return
        options = [
            disnake.SelectOption(**component_option_kwargs(
                i18n.t(f"honeypot_cog.punishment_types.{int(kind):02d}", locale=self.gid, custom_emojis=False),
                value=str(int(kind)),
            ))
            for kind in (PunishmentType.Timeout, PunishmentType.Ban)
        ]
        self._add(disnake.ui.StringSelect(placeholder=self.plain("pick_punishment")[:150], options=options, row=1),
                  self._punishment_picked)
        self._add(disnake.ui.RoleSelect(placeholder=self.plain("pick_role")[:150], row=2), self._role_picked)

    def _text_honeypot(self):
        config = self._honeypot()
        if not config:
            return [self.t("honeypot_off"), "", f"-# {self.t('honeypot_warning')}"]
        channel_id, punishment, duration, role_id = config
        kind = i18n.t(f"honeypot_cog.punishment_types.{int(punishment):02d}", locale=self.gid)
        if punishment == PunishmentType.Role:
            kind += f" <@&{role_id}>"
        return [
            self.t("channel", channel=f"<#{channel_id}>"),
            self.t("punishment", punishment=kind, seconds=duration),
            "",
            f"-# {self.t('honeypot_warning')}",
        ]

    async def _apply_honeypot(self, inter, channel, punishment, duration, role_id):
        await inter.response.defer()
        cog = self.bot.get_cog("HoneypotCog")
        if not await cog.configure_honeypot(self.gid, channel, punishment, duration, role_id):
            return await self.refresh(inter, self.t("cant_send", channel=channel.mention))
        await self.saved(inter, f"{channel.mention} · {punishment.name} · {duration}s"
                                + (f" · <@&{role_id}>" if role_id else ""))

    async def _set_honeypot_channel(self, inter, values):
        channel = self._picked_channel(inter, values)
        config = self._honeypot()
        if channel is None:
            await inter.response.defer()
            if config and not await self.bot.get_cog("HoneypotCog").remove_honeypot_channel(self.gid):
                return await self.refresh(inter, self.t("cant_send", channel=f"<#{config[0]}>"))
            return await self.saved(inter, self.t("off"))
        _, punishment, duration, role_id = config or (0, PunishmentType.Timeout, DEFAULT_TIMEOUT, 0)
        await self._apply_honeypot(inter, channel, punishment, duration, role_id)

    async def _duration_modal(self, inter, punishment: PunishmentType, role_id: int = 0):
        async def submit(modal: disnake.ModalInteraction):
            raw = modal.text_values["duration"].strip()
            duration, error = parse_duration_seconds(raw, locale=self.gid) if raw else (0, None)
            if error:
                return await self.refresh(modal, error)
            limit = MAX_TIMEOUT if punishment == PunishmentType.Timeout else MAX_PUNISHMENT_SECONDS
            minimum = 1 if punishment == PunishmentType.Timeout else 0
            if not minimum <= duration <= limit:
                return await self.refresh(modal, self.t("bad_duration"))
            config = self._honeypot()
            channel = config and modal.guild.get_channel(config[0])
            if not channel:
                return await self.refresh(modal)
            await self._apply_honeypot(modal, channel, punishment, duration, role_id)

        await inter.response.send_modal(_Modal(self, self.plain("punishment_title"), [
            self._text_input(self.plain("duration_label"), "duration", required=False, max_length=30,
                             placeholder=self.plain("duration_hint")[:100]),
        ], submit))

    async def _punishment_picked(self, inter, values):
        await self._duration_modal(inter, PunishmentType(int(values[0])))

    async def _role_picked(self, inter, values):
        role = inter.guild.get_role(int(values[0])) if values else None
        author = inter.author
        # A honeypot hands the role to whoever writes there, so it must be a role the moderator could give.
        if (role is None or role.is_default() or role.managed or role >= inter.guild.me.top_role
                or (author.id != inter.guild.owner_id and role >= author.top_role)):
            return await self.refresh(inter, self.t("bad_role"))
        await self._duration_modal(inter, PunishmentType.Role, role.id)

    # ------------------------------------------------------------------ triggers

    def _triggers(self) -> dict[str, list[str]]:
        return self.bot.get_cog("TriggersCog").triggers.get(self.gid, {})

    def _trigger_slice(self) -> tuple[list[str], int]:
        patterns = list(self._triggers())
        pages = max(1, -(-len(patterns) // TRIGGERS_PER_PAGE))
        self.trigger_page = min(self.trigger_page, pages - 1)
        start = self.trigger_page * TRIGGERS_PER_PAGE
        return patterns[start:start + TRIGGERS_PER_PAGE], pages

    def _response_slice(self) -> tuple[int, list[str], int]:
        """(number of the first response on the page, the responses, number of pages)."""
        chunks: list[list[str]] = [[]]
        size = 0
        for response in self._triggers()[self.trigger]:
            length = min(len(response), RESPONSES_TEXT_LIMIT) + 10
            if chunks[-1] and (size + length > RESPONSES_TEXT_LIMIT or len(chunks[-1]) == 25):
                chunks.append([])
                size = 0
            chunks[-1].append(response)
            size += length
        self.response_page = min(self.response_page, len(chunks) - 1)
        first = sum(len(c) for c in chunks[:self.response_page]) + 1
        return first, chunks[self.response_page], len(chunks)

    def _pager(self, attribute: str, pages: int, row: int) -> None:
        if pages <= 1:
            return
        for label, step in (("◀", -1), ("▶", 1)):
            async def turn(inter, step=step):
                setattr(self, attribute, (getattr(self, attribute) + step) % pages)
                await self.refresh(inter)

            button = disnake.ui.Button(label=label, row=row)
            button.callback = turn
            self.add_item(button)

    def _build_triggers(self):
        if self.trigger not in self._triggers():
            self.trigger = None  # deleted meanwhile
        if self.trigger is None:
            self._build_trigger_list()
        else:
            self._build_trigger()

    def _build_trigger_list(self):
        patterns, pages = self._trigger_slice()
        if patterns:
            options = [disnake.SelectOption(label=p[:100] or "—", value=str(i)) for i, p in enumerate(patterns)]

            async def open_trigger(inter, values):
                # `patterns` is what the person saw, so a concurrent edit cannot shift the choice.
                self.trigger = patterns[int(values[0])]
                self.response_page = 0
                await self.refresh(inter)

            self._add(disnake.ui.StringSelect(placeholder=self.plain("pick_trigger")[:150], options=options, row=0),
                      open_trigger)
        self._button(self.plain("btn_add"), self._trigger_modal, 1, "plus", Style.success)
        self._pager("trigger_page", pages, 2)

    def _build_trigger(self):
        pattern = self.trigger
        first, responses, pages = self._response_slice()
        options = [
            disnake.SelectOption(label=f"{first + i}. {text}"[:100], value=str(i)) for i, text in enumerate(responses)
        ]

        async def delete_response(inter, values):
            await self._delete_response(inter, pattern, responses[int(values[0])])

        self._add(disnake.ui.StringSelect(placeholder=self.plain("pick_response")[:150], options=options, row=0),
                  delete_response)

        async def delete_trigger(inter):
            await self._delete_trigger(inter, pattern)

        async def to_list(inter):
            self.trigger = None
            await self.refresh(inter)

        self._button(self.plain("btn_add_response"), self._response_modal, 1, "plus", Style.success)
        self._button(self.plain("btn_delete_trigger"), delete_trigger, 1, "trash", Style.danger)
        self._button(self.plain("btn_reset_all"), self._reset("all"), 2, "trash", Style.danger)
        self._button(self.plain("btn_to_list"), to_list, 1, "door")
        self._pager("response_page", pages, 2)

    def _text_triggers(self):
        if self.trigger is not None:
            first, responses, _ = self._response_slice()
            return [
                f"### {_code(self.trigger, 200)}",
                *(f"**{first + i}.** {text[:RESPONSES_TEXT_LIMIT]}" for i, text in enumerate(responses)),
            ]
        patterns, _ = self._trigger_slice()
        if not patterns:
            return [self.t("triggers_empty")]
        triggers = self._triggers()
        start = self.trigger_page * TRIGGERS_PER_PAGE + 1
        lines = [self.t("count", count=len(triggers))]
        lines += [f"**{start + i}.** {_code(p, 60)} → {len(triggers[p])}" for i, p in enumerate(patterns)]
        return lines

    async def _delete_response(self, inter, pattern: str, response: str):
        cog = self.bot.get_cog("TriggersCog")
        triggers = cog.get_guild_triggers(self.gid)
        if response not in triggers.get(pattern, []):
            return await self.refresh(inter)
        triggers[pattern].remove(response)
        if not triggers[pattern]:
            del triggers[pattern]  # a trigger without responses cannot fire
        self._save_triggers(cog)
        await self.saved(inter, f"{_emoji('trash')} {_code(pattern)} → {_code(response)}")

    def _save_triggers(self, cog) -> None:
        try:
            save_triggers(cog.triggers)
        except Exception:
            cog.reload_triggers_from_disk()  # memory must match the database
            raise

    async def _delete_trigger(self, inter, pattern: str):
        cog = self.bot.get_cog("TriggersCog")
        if cog.get_guild_triggers(self.gid).pop(pattern, None) is None:
            return await self.refresh(inter)
        self._save_triggers(cog)
        await self.saved(inter, f"{_emoji('trash')} {_code(pattern)}")

    async def _trigger_modal(self, inter: disnake.MessageInteraction):
        async def submit(modal: disnake.ModalInteraction):
            pattern = modal.text_values["pattern"].strip()
            await self._add_response(modal, pattern, modal.text_values["response"].strip())

        await inter.response.send_modal(_Modal(self, self.plain("btn_add"), [
            self._text_input(self.plain("pattern_label"), "pattern", max_length=MAX_PATTERN_LENGTH),
            self._response_input(),
        ], submit))

    async def _response_modal(self, inter: disnake.MessageInteraction):
        pattern = self.trigger

        async def submit(modal: disnake.ModalInteraction):
            if pattern not in self._triggers():
                return await self.refresh(modal)
            await self._add_response(modal, pattern, modal.text_values["response"].strip())

        await inter.response.send_modal(_Modal(self, self.plain("btn_add_response"), [self._response_input()], submit))

    def _response_input(self):
        return self._text_input(self.plain("response_label"), "response", max_length=MAX_RESPONSE_LENGTH,
                                style=disnake.TextInputStyle.paragraph)

    async def _add_response(self, inter, pattern: str, response: str):
        cog = self.bot.get_cog("TriggersCog")
        triggers = cog.get_guild_triggers(self.gid)
        key = cog._find_trigger_key(triggers, pattern)
        if key is None:
            error = cog._validate_regex(pattern, self.gid)
            if error:
                return await self.refresh(inter, self.t("bad_regex", error=error))
        if not response:
            return await self.refresh(inter)
        if key is None:
            if len(triggers) >= MAX_TRIGGERS_PER_GUILD:
                return await self.refresh(inter, self.t("limit"))
            key = pattern
            triggers[key] = []
        elif response in triggers[key]:
            return await self.refresh(inter, self.t("duplicate"))
        elif len(triggers[key]) >= MAX_RESPONSES_PER_TRIGGER:
            return await self.refresh(inter, self.t("limit"))

        triggers[key].append(response)
        self._save_triggers(cog)
        await self.saved(inter, f"{_emoji('plus')} {_code(key)}")

    # ------------------------------------------------------------------ personalization

    def _build_personalization(self):
        for row, field in enumerate(("avatar", "banner")):
            self._button(self.plain(f"btn_upload_{field}"), self._upload(field), row, "outbox", Style.primary)
            self._button(self.plain(f"btn_reset_{field}"), self._reset(field), row, "trash", Style.danger)

    def _text_personalization(self):
        state = self.bot.get_cog("PersonalizationCog").serialize(self.origin.guild)
        lines = []
        for field in ("avatar", "banner"):
            url = state[f"{field}_url"]
            value = f"[{self.t('custom')}]({url})" if url else self.t("default")
            lines.append(self.t(f"{field}_line", value=value))
        return lines

    def _personalization_error(self, error: PersonalizationError) -> str:
        return i18n.t(f"personalization_cog.errors.{error.key}", locale=self.gid, **error.fmt)

    def _upload(self, field: str):
        async def handler(inter: disnake.MessageInteraction):
            async def submit(modal: disnake.ModalInteraction):
                if not await validate_vote(modal, self.gid):
                    return
                attachment = modal.resolved_values["image"][0]
                await modal.response.defer(with_message=False)
                cog = self.bot.get_cog("PersonalizationCog")

                async def load() -> bytes:
                    max_size = cog.serialize(modal.guild)["limits"]["max_file_bytes"]
                    if attachment.size > max_size:
                        raise PersonalizationError("too_large", max_mb=max_size // (1024 * 1024))
                    try:
                        return await attachment.read()
                    except disnake.HTTPException:
                        raise PersonalizationError("download_failed") from None

                try:
                    await cog.set_image(modal.guild, modal.author, field, load, source=SOURCE_COMMAND)
                except PersonalizationError as error:
                    return await self.refresh(modal, self._personalization_error(error))
                # The personalization cog writes its own log.
                await self.refresh(modal, self.t("saved"))

            title = self.plain(f"btn_upload_{field}")
            upload = disnake.ui.Label(self.plain("file_label")[:45], disnake.ui.FileUpload(custom_id="image"))
            await inter.response.send_modal(_Modal(self, title, [upload], submit))

        return handler

    def _reset(self, field: str):
        async def handler(inter: disnake.MessageInteraction):
            if not await validate_vote(inter, self.gid):
                return
            await inter.response.defer()
            try:
                await self.bot.get_cog("PersonalizationCog").reset(
                    inter.guild, inter.author, field, source=SOURCE_COMMAND
                )
            except PersonalizationError as error:
                return await self.refresh(inter, self._personalization_error(error))
            await self.refresh(inter, self.t("saved"))

        return handler
