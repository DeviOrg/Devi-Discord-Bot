from __future__ import annotations

import asyncio
import io
import logging
import time
from dataclasses import dataclass, field

import disnake
from disnake.ext import commands, tasks

import i18n
from cogs.developer import moderation
from db import db_cursor
from discord_i18n import add_remove_choices, localized
from paths import env_float, env_int
from constants import TECHNICAL_SUPPORT_SERVER
from logs import LogColor, send_log
from permissions import Permission, require_permissions

from cogs.personalization import MAX_FILE_SIZE, ImageCheckError, SOURCE_COMMAND

from .cards import card_state, delete_card, load_card, save_card
from .formula import (
    DEFAULT_FORMULA,
    MAX_FORMULA_LENGTH,
    MAX_LEVEL,
    Formula,
    FormulaError,
    compile_formula,
)
from .renderer import CardLabels, render_level_card

log = logging.getLogger(__name__)

DEFAULT_MESSAGE_XP = 15
DEFAULT_VOICE_XP = 10
MAX_XP_PER_EVENT = 1000
MAX_BLACKLIST_ENTRIES = 30
MAX_REWARDS = 25
MAX_VOICE_REWARD_MINUTES = 1_000_000
REWARD_KINDS = ("level", "voice")
FORMULA_SAMPLE_LEVELS = (0, 1, 5, 10, 25, 50, 100)   # costs shown when a formula is previewed
FORMULA_REACH_LEVELS = (5, 10, 25, 50, 100)          # total XP needed to reach these levels
LEADERBOARD_PAGE_SIZE = 10
CARD_COOLDOWN = 10  # seconds between two background uploads of one server
LEADERBOARD_COLOR = disnake.Color(0xB45CFF)
MEDALS = {1: "🥇", 2: "🥈", 3: "🥉"}

MESSAGE_COOLDOWN = max(0.0, env_float("LEVELS_MESSAGE_COOLDOWN", 60.0))
VOICE_MIN_HUMANS = max(1, env_int("LEVELS_VOICE_MIN_HUMANS", 2))

DEFAULT_FORMULA_OBJ = compile_formula(DEFAULT_FORMULA)

_SETTING_COLUMNS = frozenset(
    {"enabled", "text_enabled", "voice_enabled", "message_xp", "voice_xp", "formula"}
)
_COUNTED_MESSAGE_TYPES = {disnake.MessageType.default, disnake.MessageType.reply}
_NO_MENTIONS = disnake.AllowedMentions.none()


class LevelsError(Exception):
    """A rule of the level system was broken"""

    def __init__(self, key: str | None, code: str, **fmt):
        super().__init__(code)
        self.key = key
        self.code = code
        self.fmt = fmt


@dataclass
class GuildSettings:
    enabled: bool = False
    text_enabled: bool = True
    voice_enabled: bool = True
    message_xp: int = DEFAULT_MESSAGE_XP
    voice_xp: int = DEFAULT_VOICE_XP
    formula: Formula = DEFAULT_FORMULA_OBJ
    blacklist_roles: set[int] = field(default_factory=set)
    blacklist_channels: set[int] = field(default_factory=set)
    rewards: dict[tuple[str, int], tuple[int | None, int | None]] = field(default_factory=dict) # (kind, threshold) -> (role to add, role to remove)

def _t(key: str, locale, **kwargs) -> str:
    return i18n.t(f"levels_cog.{key}", locale=locale, **kwargs)

def _number(value: int) -> str:
    return f"{value:,}".replace(",", " ")

def _duration(minutes: int, locale) -> str:
    hours, mins = divmod(max(0, int(minutes)), 60)
    hour, minute = _t("units.hour", locale), _t("units.minute", locale)
    if hours and mins:
        return f"{_number(hours)} {hour} {mins} {minute}"
    if hours:
        return f"{_number(hours)} {hour}"
    return f"{mins} {minute}"


def _reward_target(kind: str, value: int, locale) -> str:
    return _t(f"rewards.target.{kind}", locale, value=_duration(value, locale) if kind == "voice" else value)

def _reward_reason(kind: str, value: int, locale) -> str:
    return _t(f"rewards.reason.{kind}", locale, value=_duration(value, locale) if kind == "voice" else value)

def _channel_ids(channel) -> set[int]:
    ids = {channel.id}
    if isinstance(channel, disnake.Thread):
        ids.add(channel.parent_id)
        parent = channel.parent
        if parent and parent.category_id:
            ids.add(parent.category_id)
    else:
        category_id = getattr(channel, "category_id", None)
        if category_id:
            ids.add(category_id)
    return ids


def _mic_open(state: disnake.VoiceState | None) -> bool:
    if not state or state.self_deaf or state.deaf:
        return False
    return not getattr(state, "suppress", False)  # stage audience


class LeaderboardView(disnake.ui.View):
    """Paged server ranking"""

    def __init__(self, cog: "LevelsCog", inter: disnake.ApplicationCommandInteraction, sort: str = "level"):
        super().__init__(timeout=180)
        self.cog = cog
        self.inter = inter
        self.sort = sort  # by kind
        self.page = 0
        self.pages = 1

    def _sync_buttons(self) -> None:
        self.previous_page.disabled = self.page == 0
        self.next_page.disabled = self.page >= self.pages - 1

    def _member_name(self, user_id: int) -> str:
        guild = self.inter.guild
        member = guild.get_member(user_id)
        if member:
            return member.display_name
        user = self.cog.bot.get_user(user_id)
        if user:
            return user.name
        return _t("leaderboard.unknown_user", guild.id, id=user_id)

    async def build_embed(self) -> disnake.Embed:
        guild = self.inter.guild
        gid = guild.id
        settings = self.cog._settings.get(gid) or GuildSettings()

        rows, total = await asyncio.to_thread(
            self.cog._fetch_leaderboard, gid, self.page * LEADERBOARD_PAGE_SIZE, LEADERBOARD_PAGE_SIZE, self.sort
        )
        self.pages = max(1, -(-total // LEADERBOARD_PAGE_SIZE))
        if self.page >= self.pages:  # members were removed while the message was open
            self.page = self.pages - 1
            rows, total = await asyncio.to_thread(
                self.cog._fetch_leaderboard, gid, self.page * LEADERBOARD_PAGE_SIZE, LEADERBOARD_PAGE_SIZE, self.sort
            )
        self._sync_buttons()

        suffix = "_voice" if self.sort == "voice" else ""
        embed = disnake.Embed(title=_t(f"leaderboard.title{suffix}", gid), color=LEADERBOARD_COLOR)
        if guild.icon:
            embed.set_thumbnail(url=guild.icon.url)
        if not rows:
            embed.description = _t(f"leaderboard.empty{suffix}", gid)

        first_place = self.page * LEADERBOARD_PAGE_SIZE + 1
        for place, (user_id, xp, voice_minutes) in enumerate(rows, start=first_place):
            embed.add_field(
                name=f"{MEDALS.get(place, f'#{place}')} {self._member_name(user_id)}"[:256],
                value=_t(
                    "leaderboard.entry",
                    gid,
                    level=settings.formula.level(xp),
                    xp=_number(xp),
                    voice=_duration(voice_minutes, gid),
                ),
                inline=False,
            )

        embed.set_footer(text=_t("leaderboard.footer", gid, page=self.page + 1, pages=self.pages, members=total))
        return embed

    async def interaction_check(self, inter: disnake.MessageInteraction) -> bool:
        if inter.author.id == self.inter.author.id:
            return True
        await inter.response.send_message(_t("leaderboard.not_yours", inter.guild_id), ephemeral=True)
        return False

    @disnake.ui.button(emoji="◀️", style=disnake.ButtonStyle.secondary)
    async def previous_page(self, button: disnake.ui.Button, inter: disnake.MessageInteraction):
        self.page = max(0, self.page - 1)
        await inter.response.edit_message(embed=await self.build_embed(), view=self)

    @disnake.ui.button(emoji="▶️", style=disnake.ButtonStyle.secondary)
    async def next_page(self, button: disnake.ui.Button, inter: disnake.MessageInteraction):
        self.page += 1
        await inter.response.edit_message(embed=await self.build_embed(), view=self)

    async def on_timeout(self):
        for child in self.children:
            child.disabled = True
        try:
            await self.inter.edit_original_message(view=self)
        except disnake.HTTPException:
            pass


class LevelsCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self._card_uploads: dict[int, float] = {}  # guild_id -> monotonic time of the last attempt
        self._card_lock = asyncio.Lock()
        self.bot = bot

        self._settings: dict[int, GuildSettings] = {}
        self._last_message: dict[tuple[int, int], float] = {}
        self._load_settings()

        self.voice_loop.start()

    def cog_unload(self):
        self.voice_loop.cancel()

    # ------------------------------------------------------------------ storage

    def _load_settings(self) -> None:
        settings: dict[int, GuildSettings] = {}

        with db_cursor() as cur:
            cur.execute(
                "SELECT guild_id, enabled, text_enabled, voice_enabled, message_xp, voice_xp, formula "
                "FROM level_settings"
            )
            for row in cur.fetchall():
                formula = DEFAULT_FORMULA_OBJ
                if row["formula"]:
                    try:
                        formula = compile_formula(row["formula"])
                    except FormulaError:
                        log.warning("Bad stored level formula for guild %s, using the default", row["guild_id"])

                settings[row["guild_id"]] = GuildSettings(
                    enabled=row["enabled"],
                    text_enabled=row["text_enabled"],
                    voice_enabled=row["voice_enabled"],
                    message_xp=row["message_xp"],
                    voice_xp=row["voice_xp"],
                    formula=formula,
                )

            cur.execute("SELECT guild_id, target_type, target_id FROM level_blacklist")
            for row in cur.fetchall():
                guild_settings = settings.setdefault(row["guild_id"], GuildSettings())
                if row["target_type"] == "role":
                    guild_settings.blacklist_roles.add(row["target_id"])
                else:
                    guild_settings.blacklist_channels.add(row["target_id"])

            cur.execute("SELECT guild_id, kind, threshold, add_role_id, remove_role_id FROM level_rewards")
            for row in cur.fetchall():
                guild_settings = settings.setdefault(row["guild_id"], GuildSettings())
                guild_settings.rewards[(row["kind"], row["threshold"])] = (row["add_role_id"], row["remove_role_id"])

        self._settings = settings

    def _guild_settings(self, guild_id: int) -> GuildSettings:
        return self._settings.setdefault(guild_id, GuildSettings())

    @staticmethod
    def _save_setting(guild_id: int, column: str, value) -> None:
        if column not in _SETTING_COLUMNS:  # the column name is never user input
            raise ValueError(column)

        with db_cursor(commit=True) as cur:
            cur.execute(
                f"INSERT INTO level_settings (guild_id, {column}) VALUES (%s, %s) "
                f"ON CONFLICT (guild_id) DO UPDATE SET {column} = EXCLUDED.{column}",
                (guild_id, value),
            )

    @staticmethod
    def _blacklist_add(guild_id: int, target_type: str, target_id: int) -> None:
        with db_cursor(commit=True) as cur:
            cur.execute(
                "INSERT INTO level_blacklist (guild_id, target_type, target_id) VALUES (%s, %s, %s) "
                "ON CONFLICT DO NOTHING",
                (guild_id, target_type, target_id),
            )

    @staticmethod
    def _blacklist_remove(guild_id: int, target_type: str, target_id: int) -> None:
        with db_cursor(commit=True) as cur:
            cur.execute(
                "DELETE FROM level_blacklist WHERE guild_id = %s AND target_type = %s AND target_id = %s",
                (guild_id, target_type, target_id),
            )

    @staticmethod
    def _save_reward(guild_id: int, kind: str, threshold: int, add_role_id: int | None, remove_role_id: int | None) -> None:
        with db_cursor(commit=True) as cur:
            cur.execute(
                "INSERT INTO level_rewards (guild_id, kind, threshold, add_role_id, remove_role_id) "
                "VALUES (%s, %s, %s, %s, %s) "
                "ON CONFLICT (guild_id, kind, threshold) DO UPDATE SET "
                "add_role_id = EXCLUDED.add_role_id, remove_role_id = EXCLUDED.remove_role_id",
                (guild_id, kind, threshold, add_role_id, remove_role_id),
            )

    @staticmethod
    def _delete_reward(guild_id: int, kind: str, threshold: int) -> None:
        with db_cursor(commit=True) as cur:
            cur.execute(
                "DELETE FROM level_rewards WHERE guild_id = %s AND kind = %s AND threshold = %s",
                (guild_id, kind, threshold),
            )

    @staticmethod
    def _fetch_leaderboard(guild_id: int, offset: int, limit: int, sort: str) -> tuple[list[tuple[int, int, int]], int]:
        """Returns ([(user_id, xp, voice_minutes), ...] for one page, number of ranked members)"""
        if sort == "voice":
            where, order = "voice_minutes > 0", "voice_minutes DESC, xp DESC, user_id"
        else:
            where, order = "xp > 0", "xp DESC, user_id"

        with db_cursor() as cur:
            cur.execute(f"SELECT COUNT(*) AS total FROM level_users WHERE guild_id = %s AND {where}", (guild_id,))
            total = cur.fetchone()["total"]
            cur.execute(
                f"SELECT user_id, xp, voice_minutes FROM level_users WHERE guild_id = %s AND {where} "
                f"ORDER BY {order} LIMIT %s OFFSET %s",
                (guild_id, limit, offset),
            )
            rows = [(row["user_id"], row["xp"], row["voice_minutes"]) for row in cur.fetchall()]
        return rows, total

    @staticmethod
    def _add_xp(rows: list[tuple[int, int, int, int]]) -> list[tuple[int, int, int, int]]:
        """rows: (guild_id, user_id, xp_to_add, voice_minutes_to_add).
        Returns (guild_id, user_id, new_total_xp, new_total_voice_minutes)."""
        results = []
        with db_cursor(commit=True) as cur:
            for guild_id, user_id, xp, minutes in rows:
                cur.execute(
                    "INSERT INTO level_users (guild_id, user_id, xp, voice_minutes) VALUES (%s, %s, %s, %s) "
                    "ON CONFLICT (guild_id, user_id) DO UPDATE SET "
                    "xp = level_users.xp + EXCLUDED.xp, "
                    "voice_minutes = level_users.voice_minutes + EXCLUDED.voice_minutes "
                    "RETURNING xp, voice_minutes",
                    (guild_id, user_id, xp, minutes),
                )
                row = cur.fetchone()
                results.append((guild_id, user_id, row["xp"], row["voice_minutes"]))
        return results

    @staticmethod
    def _fetch_stats(guild_id: int, user_id: int) -> tuple[int, int | None, int]:
        """Returns (total_xp, rank, voice_minutes). Rank is None for members without XP."""
        with db_cursor() as cur:
            cur.execute(
                "SELECT xp, voice_minutes FROM level_users WHERE guild_id = %s AND user_id = %s",
                (guild_id, user_id),
            )
            row = cur.fetchone()
            if not row:
                return 0, None, 0

            xp, voice_minutes = row["xp"], row["voice_minutes"]
            if xp <= 0:
                return 0, None, voice_minutes

            cur.execute(
                "SELECT COUNT(*) AS ahead FROM level_users WHERE guild_id = %s AND xp > %s",
                (guild_id, xp),
            )
            ahead = cur.fetchone()["ahead"]
        return xp, ahead + 1, voice_minutes

    @staticmethod
    def _fetch_xp(guild_id: int, user_id: int) -> int:
        with db_cursor() as cur:
            cur.execute("SELECT xp FROM level_users WHERE guild_id = %s AND user_id = %s", (guild_id, user_id))
            row = cur.fetchone()
        return row["xp"] if row else 0

    @staticmethod
    def _write_total_xp(guild_id: int, user_id: int, xp: int) -> None:
        """Sets (not adds) the member's total XP"""
        with db_cursor(commit=True) as cur:
            cur.execute(
                "INSERT INTO level_users (guild_id, user_id, xp) VALUES (%s, %s, %s) "
                "ON CONFLICT (guild_id, user_id) DO UPDATE SET xp = EXCLUDED.xp",
                (guild_id, user_id, xp),
            )

    # ------------------------------------------------------------------ XP accrual

    @staticmethod
    def _is_blocked(s: GuildSettings, channel, member: disnake.Member) -> bool:
        if s.blacklist_channels and not s.blacklist_channels.isdisjoint(_channel_ids(channel)):
            return True
        if s.blacklist_roles and any(role.id in s.blacklist_roles for role in member.roles):
            return True
        return False

    @staticmethod
    def _can_manage_role(guild: disnake.Guild, role: disnake.Role | None) -> bool:
        me = guild.me
        return bool(role and me and not role.is_default() and not role.managed and role < me.top_role)

    @staticmethod
    def _due_rewards(settings: GuildSettings, old_level: int, new_level: int, old_minutes: int, new_minutes: int) -> list[tuple[str, int]]:
        """Reward keys reached between the old and the new values: levels first, then voice minutes, both ascending."""
        due = [key for key in settings.rewards if key[0] == "level" and old_level < key[1] <= new_level]
        due += [key for key in settings.rewards if key[0] == "voice" and old_minutes < key[1] <= new_minutes]
        return sorted(due, key=lambda key: (key[0] != "level", key[1]))

    async def _grant_rewards(self, member: disnake.Member, settings: GuildSettings, due: list[tuple[str, int]]) -> list[str]:
        """Applies the rewards in `due` (see _due_rewards) and returns one notification line per change."""
        guild = member.guild
        gid = guild.id
        me = guild.me
        if not due or not me or not me.guild_permissions.manage_roles:
            return []

        original = {role.id for role in member.roles}
        current = set(original)
        known: dict[int, disnake.Role] = {}
        steps: list[tuple[tuple[str, int], disnake.Role | None, disnake.Role | None]] = []

        for key in due:
            add_id, remove_id = settings.rewards[key]
            add_role = guild.get_role(add_id) if add_id else None
            remove_role = guild.get_role(remove_id) if remove_id else None
            # Roles deleted or moved above the bot since the reward was set are skipped
            add_role = add_role if self._can_manage_role(guild, add_role) else None
            remove_role = remove_role if self._can_manage_role(guild, remove_role) else None

            added = add_role if add_role and add_role.id not in current else None
            removed = remove_role if remove_role and remove_role.id in current else None
            if added:
                current.add(added.id)
                known[added.id] = added
            if removed:
                current.discard(removed.id)
                known[removed.id] = removed
            if added or removed:
                steps.append((key, added, removed))

        if not steps:
            return []

        to_add = [known[i] for i in current - original]
        to_remove = [known[i] for i in original - current]
        reason = i18n.t("levels_cog.rewards.audit_reason", locale=gid, custom_emojis=False)

        try:
            if to_add:
                await member.add_roles(*to_add, reason=reason, atomic=False)
            if to_remove:
                await member.remove_roles(*to_remove, reason=reason, atomic=False)
        except (disnake.Forbidden, disnake.HTTPException):
            log.warning("Could not apply level rewards to %s in guild %s", member.id, gid)
            return []

        lines = []
        for (kind, threshold), added, removed in steps:
            key = "swapped" if added and removed else "given" if added else "taken"
            lines.append(
                _t(
                    f"rewards.{key}",
                    gid,
                    member=member.mention,
                    added=added.mention if added else "",
                    removed=removed.mention if removed else "",
                    reason=_reward_reason(kind, threshold, gid),
                )
            )
        return lines

    async def _award(self, rows: list[tuple[int, int, int, int]], channels: dict[tuple[int, int], disnake.abc.Messageable]) -> None:
        """Adds XP and voice minutes (rows: guild_id, user_id, xp, minutes), then announces new levels and
        granted rewards in `channels[(guild_id, user_id)]`."""
        results = await asyncio.to_thread(self._add_xp, rows)
        deltas = {(guild_id, user_id): (xp, minutes) for guild_id, user_id, xp, minutes in rows}

        for guild_id, user_id, total_xp, total_minutes in results:
            settings = self._settings.get(guild_id)
            channel = channels.get((guild_id, user_id))
            if not settings or not channel:
                continue

            delta_xp, delta_minutes = deltas[(guild_id, user_id)]
            level = settings.formula.level(total_xp)
            old_level = settings.formula.level(total_xp - delta_xp)
            due = self._due_rewards(settings, old_level, level, total_minutes - delta_minutes, total_minutes)
            leveled_up = level > old_level
            if not leveled_up and not due:
                continue

            guild = self.bot.get_guild(guild_id)
            member = guild.get_member(user_id) if guild else None
            if not member:
                continue

            parts = []
            if leveled_up:
                parts.append(
                    _t(
                        "level_up",
                        guild_id,
                        member=member.mention,
                        name=disnake.utils.escape_markdown(member.display_name),
                        level=level,
                        total_xp=_number(total_xp),
                    )
                )
            parts += await self._grant_rewards(member, settings, due)
            if not parts:
                continue

            try:
                embed = disnake.Embed(color=disnake.Color.purple(), description="\n".join(parts))
                await channel.send(embed=embed, allowed_mentions=disnake.AllowedMentions(users=[member]))
            except (disnake.Forbidden, disnake.HTTPException):
                pass

    @commands.Cog.listener()
    async def on_message(self, message: disnake.Message):
        if not message.guild or message.author.bot or message.webhook_id:
            return
        if message.type not in _COUNTED_MESSAGE_TYPES:
            return

        s = self._settings.get(message.guild.id)
        if not s or not (s.enabled and s.text_enabled) or s.message_xp <= 0:
            return

        member = message.author
        if not isinstance(member, disnake.Member):
            return

        key = (message.guild.id, member.id)
        now = time.monotonic()
        if now - self._last_message.get(key, float("-inf")) < MESSAGE_COOLDOWN:
            return
        if self._is_blocked(s, message.channel, member):
            return

        self._last_message[key] = now
        await self._award([(message.guild.id, member.id, s.message_xp, 0)], {key: message.channel})

    def _collect_voice_xp(self) -> tuple[list[tuple[int, int, int, int]], dict[tuple[int, int], disnake.abc.Messageable]]:
        """One row (guild_id, user_id, xp, minutes) for every member who earns a minute of voice activity now"""
        rows: list[tuple[int, int, int, int]] = []
        channels: dict[tuple[int, int], disnake.abc.Messageable] = {}

        for guild in self.bot.guilds:
            s = self._settings.get(guild.id)
            if not s or not (s.enabled and s.voice_enabled):
                continue

            for channel in (*guild.voice_channels, *guild.stage_channels):
                if channel == guild.afk_channel:
                    continue
                if not s.blacklist_channels.isdisjoint(_channel_ids(channel)):
                    continue

                humans = [m for m in channel.members if not m.bot]
                if len(humans) < VOICE_MIN_HUMANS:
                    continue

                for member in humans:
                    if not _mic_open(member.voice):
                        continue
                    if s.blacklist_roles and any(role.id in s.blacklist_roles for role in member.roles):
                        continue
                    rows.append((guild.id, member.id, s.voice_xp, 1))
                    channels[(guild.id, member.id)] = channel  # announcements go to the channel's own chat

        return rows, channels

    @tasks.loop(minutes=1)
    async def voice_loop(self):
        if self.voice_loop.current_loop == 0:
            return  # skip the immediate first run (no XP burst on start / reload)

        try:
            rows, channels = self._collect_voice_xp()
            if rows:
                await self._award(rows, channels)

            now = time.monotonic()
            self._last_message = {k: t for k, t in self._last_message.items() if now - t < MESSAGE_COOLDOWN}
        except Exception:
            log.exception("Voice XP tick failed")

    @voice_loop.before_loop
    async def before_voice_loop(self):
        await self.bot.wait_until_ready()

    # ------------------------------------------------------------------ shared operations

    @staticmethod
    def error_text(error: LevelsError, locale) -> str:
        """The message of a LevelsError for a Discord reply."""
        fmt = {
            name: value.mention if isinstance(value, (disnake.Role, disnake.Member))
            else _number(value) if name in ("needed", "max") else value
            for name, value in error.fmt.items()
        }
        return _t(error.key, locale, **fmt)

    @staticmethod
    def describe_goal(kind: str, threshold: int, locale) -> str:
        return _reward_target(kind, threshold, locale)

    @staticmethod
    def formula_error_text(error: FormulaError, locale) -> str:
        return _t(f"formula_errors.{error.code}", locale, detail=error.detail, max=MAX_LEVEL)

    @staticmethod
    def sample_formula(formula: Formula) -> dict:
        return {
            "samples": [[n, formula.step(n)] for n in FORMULA_SAMPLE_LEVELS],
            "reach": [[n, formula.thresholds[n]] for n in FORMULA_REACH_LEVELS],
        }

    async def preview_formula(self, expression: str) -> dict:
        formula = await asyncio.to_thread(compile_formula, expression)
        return {"expression": formula.expression, **self.sample_formula(formula)}

    @staticmethod
    def _save_all_settings(guild_id: int, values: dict, role_ids: list[int], channel_ids: list[int]) -> None:
        with db_cursor(commit=True) as cur:
            cur.execute(
                "INSERT INTO level_settings (guild_id, enabled, text_enabled, voice_enabled, message_xp, voice_xp, formula) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (guild_id) DO UPDATE SET enabled = EXCLUDED.enabled, "
                "text_enabled = EXCLUDED.text_enabled, voice_enabled = EXCLUDED.voice_enabled, "
                "message_xp = EXCLUDED.message_xp, voice_xp = EXCLUDED.voice_xp, formula = EXCLUDED.formula",
                (
                    guild_id,
                    values["enabled"],
                    values["text_enabled"],
                    values["voice_enabled"],
                    values["message_xp"],
                    values["voice_xp"],
                    values["formula"],
                ),
            )
            cur.execute("DELETE FROM level_blacklist WHERE guild_id = %s", (guild_id,))
            rows = [(guild_id, "role", role_id) for role_id in role_ids]
            rows += [(guild_id, "channel", channel_id) for channel_id in channel_ids]
            if rows:
                cur.executemany(
                    "INSERT INTO level_blacklist (guild_id, target_type, target_id) VALUES (%s, %s, %s)", rows
                )

    @staticmethod
    def _clean_ids(raw, guild: disnake.Guild, *, kept: set[int], exists, code: str) -> list[int]:
        if not isinstance(raw, list) or len(raw) > MAX_BLACKLIST_ENTRIES:
            raise LevelsError(None, "too_many_blacklist" if isinstance(raw, list) else "invalid_body")

        cleaned: list[int] = []
        for item in raw:
            if isinstance(item, bool) or not isinstance(item, (str, int)) or not str(item).isdigit():
                raise LevelsError(None, code)
            value = int(item)
            if not 0 < value < 1 << 63 or (value not in kept and not exists(value)):
                raise LevelsError(None, code)
            if value not in cleaned:
                cleaned.append(value)
        return cleaned

    async def apply_settings(self, guild: disnake.Guild, raw: dict) -> GuildSettings:
        current = self._guild_settings(guild.id)
        values: dict = {}

        for name in ("enabled", "text_enabled", "voice_enabled"):
            if not isinstance(raw.get(name), bool):
                raise LevelsError(None, "invalid_body")
            values[name] = raw[name]

        for name in ("message_xp", "voice_xp"):
            amount = raw.get(name)
            if isinstance(amount, bool) or not isinstance(amount, int):
                raise LevelsError(None, "invalid_body")
            if not 0 <= amount <= MAX_XP_PER_EVENT:
                raise LevelsError(None, "invalid_xp_amount")
            values[name] = amount

        expression = raw.get("formula")
        if expression and not isinstance(expression, str):
            raise LevelsError(None, "invalid_body")
        expression = (expression or "").strip()
        if expression and expression != DEFAULT_FORMULA:
            formula = await asyncio.to_thread(compile_formula, expression)  # raises FormulaError
            values["formula"] = formula.expression
        else:
            formula = DEFAULT_FORMULA_OBJ
            values["formula"] = None  # NULL = the default formula

        role_ids = self._clean_ids(
            raw.get("blacklist_roles", []), guild, kept=current.blacklist_roles,
            exists=lambda i: (role := guild.get_role(i)) and not role.is_default(), code="invalid_role",
        )
        channel_ids = self._clean_ids(
            raw.get("blacklist_channels", []), guild, kept=current.blacklist_channels,
            exists=lambda i: guild.get_channel(i), code="invalid_channel",
        )

        await asyncio.to_thread(self._save_all_settings, guild.id, values, role_ids, channel_ids)

        current.enabled = values["enabled"]
        current.text_enabled = values["text_enabled"]
        current.voice_enabled = values["voice_enabled"]
        current.message_xp = values["message_xp"]
        current.voice_xp = values["voice_xp"]
        current.formula = formula
        current.blacklist_roles = set(role_ids)
        current.blacklist_channels = set(channel_ids)
        return current

    def serialize(self, guild: disnake.Guild) -> dict:
        """Everything the dashboard shows about the level system of one server."""
        s = self._settings.get(guild.id) or GuildSettings()
        me = guild.me
        return {
            "enabled": s.enabled,
            "text_enabled": s.text_enabled,
            "voice_enabled": s.voice_enabled,
            "message_xp": s.message_xp,
            "voice_xp": s.voice_xp,
            "formula": s.formula.expression,
            "default_formula": DEFAULT_FORMULA,
            "formula_preview": self.sample_formula(s.formula),
            "blacklist_roles": [str(i) for i in sorted(s.blacklist_roles)],
            "blacklist_channels": [str(i) for i in sorted(s.blacklist_channels)],
            "rewards": [
                {
                    "kind": kind,
                    "threshold": threshold,
                    "add_role_id": str(add_id) if add_id else None,
                    "remove_role_id": str(remove_id) if remove_id else None,
                }
                for (kind, threshold), (add_id, remove_id) in sorted(
                    s.rewards.items(), key=lambda item: (item[0][0] != "level", item[0][1])
                )
            ],
            "limits": {
                "max_xp": MAX_XP_PER_EVENT,
                "max_level": MAX_LEVEL,
                "max_rewards": MAX_REWARDS,
                "max_blacklist": MAX_BLACKLIST_ENTRIES,
                "max_voice_minutes": MAX_VOICE_REWARD_MINUTES,
                "max_formula": MAX_FORMULA_LENGTH,
            },
            "message_cooldown": int(MESSAGE_COOLDOWN),
            "voice_min_humans": VOICE_MIN_HUMANS,
            "card": card_state(guild.id),
            "bot_can_manage_roles": bool(me and me.guild_permissions.manage_roles),
        }

    @staticmethod
    def _check_card_block(guild_id: int, user_id: int) -> None:
        scope = moderation.blocked_scope("card", guild_id, user_id)
        if scope:
            raise LevelsError(f"card_errors.blocked_{scope}", f"card_blocked_{scope}")

    @staticmethod
    async def _log_card(guild: disnake.Guild, user: disnake.abc.User, action: str, source: str, image: bytes | None = None) -> None:
        support_id = TECHNICAL_SUPPORT_SERVER
        if not support_id:
            return
        try:
            await send_log(
                support_id,
                _t(f"card_logs.{action}", support_id),
                color=LogColor.Bot,
                fields=[
                    (i18n.t("logs_cog.fields.server", locale=support_id), f"{guild.name} (`{guild.id}`)"),
                    (i18n.t("logs_cog.fields.user", locale=support_id), f"{user.mention} (`{user.id}`)"),
                    (
                        i18n.t("personalization_cog.fields.source", locale=support_id),
                        i18n.t(f"personalization_cog.sources.{source}", locale=support_id),
                    ),
                ],
                thumbnail_url=guild.icon.url if guild.icon else None,
                file=disnake.File(io.BytesIO(image), filename="level_card.png") if image else None,
            )
        except Exception:
            log.exception("Could not write the level card log to the support server (guild %s)", guild.id)

    async def set_card(self, guild: disnake.Guild, user: disnake.abc.User, load, *, source: str) -> None:
        guild_id = guild.id
        self._check_card_block(guild_id, user.id)

        now = time.monotonic()
        if now - self._card_uploads.get(guild_id, -CARD_COOLDOWN) < CARD_COOLDOWN:
            raise LevelsError("card_errors.cooldown", "card_cooldown", seconds=CARD_COOLDOWN)
        self._card_uploads[guild_id] = now

        data = await load()
        try:
            async with self._card_lock:  # one image is decoded at a time
                await asyncio.to_thread(save_card, guild_id, data)
                # Read under the lock, so the log shows exactly this upload.
                saved = await asyncio.to_thread(load_card, guild_id)
        except ImageCheckError as e:
            raise LevelsError(f"card_errors.{e.key}", f"card_{e.key}", **e.fmt) from None
        except OSError:
            log.exception("Could not save the level card of guild %s", guild_id)
            raise LevelsError("card_errors.save_failed", "card_save_failed") from None

        await self._log_card(guild, user, "set", source, saved)

    async def reset_card(self, guild: disnake.Guild, user: disnake.abc.User, *, source: str) -> bool:
        self._check_card_block(guild.id, user.id)
        async with self._card_lock:
            removed = await asyncio.to_thread(delete_card, guild.id)
        if removed:
            await self._log_card(guild, user, "reset", source)
        return removed

    # --- rewards

    @staticmethod
    def _check_reward_role(guild: disnake.Guild, role: disnake.Role | None) -> None:
        if not role:
            return
        if role.is_default() or role.managed:
            raise LevelsError("rewards.role_not_allowed", "reward_role_not_allowed", role=role)
        if not guild.me or role >= guild.me.top_role:
            raise LevelsError("rewards.too_high", "reward_role_too_high", role=role)

    async def put_reward(
        self,
        guild: disnake.Guild,
        kind: str,
        threshold: int,
        add_role: disnake.Role | None,
        remove_role: disnake.Role | None,
    ) -> None:
        """Creates or replaces the reward of one goal (a level / minutes of voice activity)."""
        s = self._guild_settings(guild.id)
        key = (kind, threshold)

        limit = MAX_LEVEL if kind == "level" else MAX_VOICE_REWARD_MINUTES
        if kind not in REWARD_KINDS or not 1 <= threshold <= limit:
            raise LevelsError("rewards.level_range", "invalid_threshold", max=MAX_LEVEL)
        if not add_role and not remove_role:
            raise LevelsError(None, "reward_roles_required")

        self._check_reward_role(guild, add_role)
        self._check_reward_role(guild, remove_role)
        if add_role and remove_role and add_role.id == remove_role.id:
            raise LevelsError("rewards.same_role", "reward_same_role")
        if key not in s.rewards and len(s.rewards) >= MAX_REWARDS:
            raise LevelsError("rewards.limit", "too_many_rewards", limit=MAX_REWARDS)

        add_id = add_role.id if add_role else None
        remove_id = remove_role.id if remove_role else None
        await asyncio.to_thread(self._save_reward, guild.id, kind, threshold, add_id, remove_id)
        s.rewards[key] = (add_id, remove_id)

    async def remove_reward(self, guild_id: int, kind: str, threshold: int) -> None:
        s = self._guild_settings(guild_id)
        if (kind, threshold) not in s.rewards:
            raise LevelsError("rewards.not_found", "reward_not_found", target=_reward_target(kind, threshold, guild_id))

        await asyncio.to_thread(self._delete_reward, guild_id, kind, threshold)
        del s.rewards[(kind, threshold)]

    # --- members

    def member_stats(self, guild_id: int, xp: int, rank: int | None, voice_minutes: int) -> dict:
        progress = self._guild_settings(guild_id).formula.progress(xp)
        return {
            "level": progress.level,
            "xp_in_level": progress.xp_in_level,
            "xp_needed": progress.xp_needed,
            "maxed": progress.maxed,
            "total_xp": xp,
            "voice_minutes": voice_minutes,
            "rank": rank,
        }

    async def stats_of(self, guild_id: int, user_id: int) -> dict:
        xp, rank, voice_minutes = await asyncio.to_thread(self._fetch_stats, guild_id, user_id)
        return self.member_stats(guild_id, xp, rank, voice_minutes)

    async def set_member_level(self, guild_id: int, member: disnake.Member, level: int) -> dict:
        """Puts the member at the start of `level`. Voice activity is left untouched."""
        if member.bot:
            raise LevelsError("bot_target", "bot_target")
        if not 0 <= level <= MAX_LEVEL:
            raise LevelsError(None, "invalid_level")

        xp = self._guild_settings(guild_id).formula.thresholds[level]
        await asyncio.to_thread(self._write_total_xp, guild_id, member.id, xp)
        return await self.stats_of(guild_id, member.id)

    async def set_member_xp(self, guild_id: int, member: disnake.Member, xp: int) -> dict:
        """Sets the XP inside the member's current level; the level itself never changes."""
        if member.bot:
            raise LevelsError("bot_target", "bot_target")

        formula = self._guild_settings(guild_id).formula
        total = await asyncio.to_thread(self._fetch_xp, guild_id, member.id)
        progress = formula.progress(total)

        if progress.maxed:
            raise LevelsError("set.max_level", "max_level", member=member)
        if not 0 <= xp < progress.xp_needed:
            raise LevelsError(
                "set.xp_out_of_range", "xp_out_of_range",
                member=member, level=progress.level, needed=progress.xp_needed, max=progress.xp_needed - 1,
            )

        await asyncio.to_thread(self._write_total_xp, guild_id, member.id, formula.thresholds[progress.level] + xp)
        return await self.stats_of(guild_id, member.id)

    async def leaderboard_page(self, guild_id: int, sort: str, page: int) -> tuple[list[tuple[int, int, int]], int, int]:
        """One page of the ranking: ([(user_id, xp, voice_minutes), ...], members ranked, pages)"""
        sort = "voice" if sort == "voice" else "level"
        page = max(0, page)
        rows, total = await asyncio.to_thread(
            self._fetch_leaderboard, guild_id, page * LEADERBOARD_PAGE_SIZE, LEADERBOARD_PAGE_SIZE, sort
        )
        pages = max(1, -(-total // LEADERBOARD_PAGE_SIZE))
        if page >= pages:
            rows, total = await asyncio.to_thread(
                self._fetch_leaderboard, guild_id, (pages - 1) * LEADERBOARD_PAGE_SIZE, LEADERBOARD_PAGE_SIZE, sort
            )
        return rows, total, pages

    # ------------------------------------------------------------------ /level

    @commands.slash_command(
        name="level",
        description=localized("commands.level.description"),
        contexts=disnake.InteractionContextTypes(guild=True),
    )
    async def level_command(
        self,
        inter: disnake.ApplicationCommandInteraction,
        user: disnake.Member = commands.Param(
            default=None,
            name=localized("commands.level.param_user_name"),
            description=localized("commands.level.param_user"),
        ),
    ):
        gid = inter.guild_id
        s = self._settings.get(gid)

        if not s or not s.enabled:
            return await inter.response.send_message(_t("disabled", gid), ephemeral=True)

        target = user or inter.author
        if target.bot:
            return await inter.response.send_message(_t("bot_target", gid), ephemeral=True)

        await inter.response.defer()

        total_xp, rank, voice_minutes = await asyncio.to_thread(self._fetch_stats, gid, target.id)
        progress = s.formula.progress(total_xp)
        voice_text = _duration(voice_minutes, gid)

        avatar_bytes = None
        try:
            avatar_bytes = await target.display_avatar.with_size(256).with_format("png").read()
        except (disnake.HTTPException, disnake.NotFound):
            pass  # the card falls back to a letter avatar

        labels = CardLabels(
            level=_t("card.level", gid),
            rank=_t("card.rank", gid),
            xp=_t("card.xp", gid),
            total=_t("card.total", gid),
            voice=_t("card.voice", gid),
            maxed=_t("card.max", gid),
        )
        alt_key = "card.alt_max" if progress.maxed else "card.alt"
        alt_text = _t(
            alt_key,
            gid,
            name=target.display_name,
            level=progress.level,
            xp=_number(progress.xp_in_level),
            needed=_number(progress.xp_needed),
            total=_number(total_xp),
            voice=voice_text,
            rank=f"#{rank}" if rank else "—",
        )

        try:
            card = await asyncio.to_thread(
                render_level_card,
                avatar_bytes,
                target.display_name,
                target.name,
                progress.level,
                progress.xp_in_level,
                progress.xp_needed,
                total_xp,
                voice_text,
                rank,
                progress.maxed,
                labels,
                await asyncio.to_thread(load_card, gid),
            )
        except Exception:
            log.exception("Failed to render the level card")
            return await inter.edit_original_response(content=alt_text, allowed_mentions=_NO_MENTIONS)

        return await inter.edit_original_response(file=disnake.File(card, filename="level.png", description=alt_text[:1024]))

    # ------------------------------------------------------------------ /leaderboard

    @commands.slash_command(
        name="leaderboard",
        description=localized("commands.leaderboard.description"),
        contexts=disnake.InteractionContextTypes(guild=True),
    )
    async def leaderboard_command(
        self,
        inter: disnake.ApplicationCommandInteraction,
        sort: str = commands.Param(
            default="level",
            name=localized("commands.leaderboard.param_sort_name"),
            description=localized("commands.leaderboard.param_sort"),
            choices=[
                disnake.OptionChoice(name=localized("commands.leaderboard.choice_level"), value="level"),
                disnake.OptionChoice(name=localized("commands.leaderboard.choice_voice"), value="voice"),
            ],
        ),
    ):
        gid = inter.guild_id
        s = self._settings.get(gid)

        if not s or not s.enabled:
            return await inter.response.send_message(_t("disabled", gid), ephemeral=True)

        await inter.response.defer()

        view = LeaderboardView(self, inter, sort)
        embed = await view.build_embed()

        if view.pages > 1:
            return await inter.edit_original_response(embed=embed, view=view)
        else:  # nothing to page through
            return await inter.edit_original_response(embed=embed)

    # ------------------------------------------------------------------ /levels

    @commands.slash_command(
        name="levels",
        description=localized("commands.levels.description"),
        contexts=disnake.InteractionContextTypes(guild=True),
    )
    @require_permissions([{Permission.ManageLevelSystem: True}, {disnake.Permissions(administrator=True): True}])
    async def levels_command(self, inter: disnake.ApplicationCommandInteraction):
        # Command group
        pass

    async def _set_flag(self, inter: disnake.ApplicationCommandInteraction, column: str, value: bool, key: str):
        gid = inter.guild_id
        await asyncio.to_thread(self._save_setting, gid, column, value)
        setattr(self._guild_settings(gid), column, value)
        await inter.response.send_message(_t(f"{key}_{'on' if value else 'off'}", gid), ephemeral=True)

    @levels_command.sub_command(name="system", description=localized("commands.levels_system.description"))
    async def levels_system(
        self,
        inter: disnake.ApplicationCommandInteraction,
        enabled: bool = commands.Param(
            name=localized("commands.levels_system.param_enabled_name"),
            description=localized("commands.levels_system.param_enabled"),
        ),
    ):
        await self._set_flag(inter, "enabled", enabled, "system")

    @levels_command.sub_command(name="text", description=localized("commands.levels_text.description"))
    async def levels_text(
        self,
        inter: disnake.ApplicationCommandInteraction,
        enabled: bool = commands.Param(
            name=localized("commands.levels_text.param_enabled_name"),
            description=localized("commands.levels_text.param_enabled"),
        ),
    ):
        await self._set_flag(inter, "text_enabled", enabled, "text")

    @levels_command.sub_command(name="voice", description=localized("commands.levels_voice.description"))
    async def levels_voice(
        self,
        inter: disnake.ApplicationCommandInteraction,
        enabled: bool = commands.Param(
            name=localized("commands.levels_voice.param_enabled_name"),
            description=localized("commands.levels_voice.param_enabled"),
        ),
    ):
        await self._set_flag(inter, "voice_enabled", enabled, "voice")

    @levels_command.sub_command(name="settings", description=localized("commands.levels_settings.description"))
    async def levels_settings(self, inter: disnake.ApplicationCommandInteraction):
        gid = inter.guild_id
        s = self._settings.get(gid) or GuildSettings()

        def state(value: bool) -> str:
            return _t("state.on" if value else "state.off", gid)

        await inter.response.send_message(
            _t(
                "settings",
                gid,
                system=state(s.enabled),
                text=state(s.text_enabled),
                voice=state(s.voice_enabled),
                message_xp=s.message_xp,
                voice_xp=s.voice_xp,
                cooldown=int(MESSAGE_COOLDOWN),
                min_humans=VOICE_MIN_HUMANS,
                formula=s.formula.expression,
                roles=len(s.blacklist_roles),
                channels=len(s.blacklist_channels),
            ),
            ephemeral=True,
        )

    # --- /levels blacklist ----------------------------------------------------

    @levels_command.sub_command_group(
        name="blacklist", description=localized("commands.levels_blacklist.description")
    )
    async def levels_blacklist(self, inter: disnake.ApplicationCommandInteraction):
        pass

    async def _blacklist_change(
        self,
        inter: disnake.ApplicationCommandInteraction,
        kind: str,  # "role" | "channel"
        action: str,  # "add" | "remove"
        target: disnake.Role | disnake.abc.GuildChannel,
    ):
        gid = inter.guild_id
        s = self._guild_settings(gid)
        ids = s.blacklist_roles if kind == "role" else s.blacklist_channels

        if action == "add":
            if kind == "role" and target.is_default():  # @everyone would block everybody
                error = "blacklist.everyone"
            elif target.id in ids:
                error = "blacklist.already"
            elif len(ids) >= MAX_BLACKLIST_ENTRIES:
                error = "blacklist.limit"
            else:
                error = None

            if error:
                return await inter.response.send_message(_t(error, gid, limit=MAX_BLACKLIST_ENTRIES), ephemeral=True)

            await asyncio.to_thread(self._blacklist_add, gid, kind, target.id)
            ids.add(target.id)
            key = f"blacklist.{kind}_added"
        else:
            if target.id not in ids:
                return await inter.response.send_message(_t("blacklist.not_in", gid), ephemeral=True)

            await asyncio.to_thread(self._blacklist_remove, gid, kind, target.id)
            ids.discard(target.id)
            key = f"blacklist.{kind}_removed"

        return await inter.response.send_message(_t(key, gid, target=target.mention), ephemeral=True)

    @levels_blacklist.sub_command(name="role", description=localized("commands.levels_blacklist_role.description"))
    async def levels_blacklist_role(
        self,
        inter: disnake.ApplicationCommandInteraction,
        action: str = commands.Param(
            name=localized("commands.levels_blacklist_role.param_action_name"),
            description=localized("commands.levels_blacklist_role.param_action"),
            choices=add_remove_choices(),
        ),
        role: disnake.Role = commands.Param(
            name=localized("commands.levels_blacklist_role.param_role_name"),
            description=localized("commands.levels_blacklist_role.param_role"),
        ),
    ):
        await self._blacklist_change(inter, "role", action, role)

    @levels_blacklist.sub_command(name="channel", description=localized("commands.levels_blacklist_channel.description"))
    async def levels_blacklist_channel(
        self,
        inter: disnake.ApplicationCommandInteraction,
        action: str = commands.Param(
            name=localized("commands.levels_blacklist_channel.param_action_name"),
            description=localized("commands.levels_blacklist_channel.param_action"),
            choices=add_remove_choices(),
        ),
        channel: disnake.abc.GuildChannel = commands.Param(
            name=localized("commands.levels_blacklist_channel.param_channel_name"),
            description=localized("commands.levels_blacklist_channel.param_channel"),
        ),
    ):
        await self._blacklist_change(inter, "channel", action, channel)

    @levels_blacklist.sub_command(name="list", description=localized("commands.levels_blacklist_list.description"))
    async def levels_blacklist_list(self, inter: disnake.ApplicationCommandInteraction):
        gid = inter.guild_id
        s = self._settings.get(gid) or GuildSettings()
        none = _t("blacklist.none", gid)

        await inter.response.send_message(
            _t(
                "blacklist.list",
                gid,
                roles=" ".join(f"<@&{i}>" for i in sorted(s.blacklist_roles)) or none,
                channels=" ".join(f"<#{i}>" for i in sorted(s.blacklist_channels)) or none,
            ),
            ephemeral=True,
            allowed_mentions=_NO_MENTIONS,
        )

    # --- /levels formula --------------------------------------------------------

    @levels_command.sub_command_group(name="card", description=localized("commands.levels_card.description"))
    async def levels_card(self, inter: disnake.ApplicationCommandInteraction):
        pass

    @levels_card.sub_command(name="set", description=localized("commands.levels_card_set.description"))
    async def levels_card_set(
        self,
        inter: disnake.ApplicationCommandInteraction,
        image: disnake.Attachment = commands.Param(
            name=localized("commands.levels_card_set.param_image_name"),
            description=localized("commands.levels_card_set.param_image"),
        ),
    ):
        gid = inter.guild_id
        await inter.response.defer(ephemeral=True)

        async def load() -> bytes:
            max_mb = MAX_FILE_SIZE // (1024 * 1024)
            if image.size > MAX_FILE_SIZE:
                raise LevelsError("card_errors.too_large", "card_too_large", max_mb=max_mb)
            try:
                return await image.read()
            except disnake.HTTPException:
                raise LevelsError("card_errors.download_failed", "card_download_failed") from None

        try:
            await self.set_card(inter.guild, inter.author, load, source=SOURCE_COMMAND)
        except LevelsError as e:
            return await inter.edit_original_response(content=self.error_text(e, gid))
        return await inter.edit_original_response(content=_t("card_set", gid))

    @levels_card.sub_command(name="reset", description=localized("commands.levels_card_reset.description"))
    async def levels_card_reset(self, inter: disnake.ApplicationCommandInteraction):
        gid = inter.guild_id
        await inter.response.defer(ephemeral=True)
        try:
            removed = await self.reset_card(inter.guild, inter.author, source=SOURCE_COMMAND)
        except LevelsError as e:
            return await inter.edit_original_response(content=self.error_text(e, gid))
        await inter.edit_original_response(content=_t("card_reset" if removed else "card_not_set", gid))

    @levels_command.sub_command_group(name="formula", description=localized("commands.levels_formula.description"))
    async def levels_formula(self, inter: disnake.ApplicationCommandInteraction):
        pass

    @levels_formula.sub_command(name="set", description=localized("commands.levels_formula_set.description"))
    async def levels_formula_set(
        self,
        inter: disnake.ApplicationCommandInteraction,
        expression: str = commands.Param(
            max_length=MAX_FORMULA_LENGTH,
            name=localized("commands.levels_formula_set.param_expression_name"),
            description=localized("commands.levels_formula_set.param_expression"),
        ),
    ):
        gid = inter.guild_id

        try:
            formula = await asyncio.to_thread(compile_formula, expression)
        except FormulaError as error:
            return await inter.response.send_message(
                _t(f"formula_errors.{error.code}", gid, detail=error.detail, max=MAX_LEVEL),
                ephemeral=True,
            )

        await asyncio.to_thread(self._save_setting, gid, "formula", formula.expression)
        self._guild_settings(gid).formula = formula

        return await inter.response.send_message(
            _t(
                "formula_set",
                gid,
                formula=formula.expression,
                l0=_number(formula.step(0)),
                l10=_number(formula.step(10)),
                l50=_number(formula.step(50)),
            ),
            ephemeral=True,
        )

    @levels_formula.sub_command(name="reset", description=localized("commands.levels_formula_reset.description"))
    async def levels_formula_reset(self, inter: disnake.ApplicationCommandInteraction):
        gid = inter.guild_id
        await asyncio.to_thread(self._save_setting, gid, "formula", None)
        self._guild_settings(gid).formula = DEFAULT_FORMULA_OBJ
        await inter.response.send_message(_t("formula_reset", gid, formula=DEFAULT_FORMULA), ephemeral=True)

    # --- /levels reward | rewards ---------------------------------------------------

    @levels_command.sub_command(name="reward", description=localized("commands.levels_reward.description"))
    async def levels_reward(
        self,
        inter: disnake.ApplicationCommandInteraction,
        reward_type: str = commands.Param(
            name=localized("commands.levels_reward.param_type_name"),
            description=localized("commands.levels_reward.param_type"),
            choices=[
                disnake.OptionChoice(name=localized("commands.levels_reward.choice_level"), value="level"),
                disnake.OptionChoice(name=localized("commands.levels_reward.choice_voice"), value="voice"),
            ],
        ),
        value: int = commands.Param(
            min_value=1,
            max_value=MAX_VOICE_REWARD_MINUTES,
            name=localized("commands.levels_reward.param_value_name"),
            description=localized("commands.levels_reward.param_value"),
        ),
        role_to_add: disnake.Role = commands.Param(
            default=None,
            name=localized("commands.levels_reward.param_role_to_add_name"),
            description=localized("commands.levels_reward.param_role_to_add"),
        ),
        role_to_remove: disnake.Role = commands.Param(
            default=None,
            name=localized("commands.levels_reward.param_role_to_remove_name"),
            description=localized("commands.levels_reward.param_role_to_remove"),
        ),
    ):
        gid = inter.guild_id
        target = _reward_target(reward_type, value, gid)

        try:
            # Both roles empty: delete the reward of this goal
            if not role_to_add and not role_to_remove:
                await self.remove_reward(gid, reward_type, value)
                return await inter.response.send_message(_t("rewards.deleted", gid, target=target), ephemeral=True)

            await self.put_reward(inter.guild, reward_type, value, role_to_add, role_to_remove)
        except LevelsError as error:
            return await inter.response.send_message(
                self.error_text(error, gid), ephemeral=True, allowed_mentions=_NO_MENTIONS
            )

        none = _t("rewards.none", gid)
        message = _t(
            "rewards.set",
            gid,
            target=target,
            added=role_to_add.mention if role_to_add else none,
            removed=role_to_remove.mention if role_to_remove else none,
        )
        if not inter.guild.me.guild_permissions.manage_roles:
            message += "\n" + _t("rewards.missing_permission", gid)

        return await inter.response.send_message(message, ephemeral=True, allowed_mentions=_NO_MENTIONS)

    @levels_command.sub_command(name="rewards", description=localized("commands.levels_rewards.description"))
    async def levels_rewards(self, inter: disnake.ApplicationCommandInteraction):
        gid = inter.guild_id
        s = self._settings.get(gid) or GuildSettings()

        if not s.rewards:
            return await inter.response.send_message(_t("rewards.empty", gid), ephemeral=True)

        none = _t("rewards.none", gid)
        lines = [
            _t(
                "rewards.line",
                gid,
                target=_reward_target(kind, threshold, gid),
                added=f"<@&{add_id}>" if add_id else none,
                removed=f"<@&{remove_id}>" if remove_id else none,
            )
            for (kind, threshold), (add_id, remove_id) in sorted(
                s.rewards.items(), key=lambda item: (item[0][0] != "level", item[0][1])
            )
        ]
        return await inter.response.send_message(
            _t("rewards.list", gid, lines="\n".join(lines)), ephemeral=True, allowed_mentions=_NO_MENTIONS
        )

    # --- /levels set level | xp -------------------------------------------------------

    @levels_command.sub_command_group(name="set", description=localized("commands.levels_set.description"))
    async def levels_set(self, inter: disnake.ApplicationCommandInteraction):
        pass

    @levels_set.sub_command(name="level", description=localized("commands.levels_set_level.description"))
    async def levels_set_level(
        self,
        inter: disnake.ApplicationCommandInteraction,
        level: int = commands.Param(
            min_value=0,
            max_value=MAX_LEVEL,
            name=localized("commands.levels_set_level.param_level_name"),
            description=localized("commands.levels_set_level.param_level"),
        ),
        user: disnake.Member = commands.Param(
            default=None,
            name=localized("commands.levels_set_level.param_user_name"),
            description=localized("commands.levels_set_level.param_user"),
        ),
    ):
        gid = inter.guild_id
        target = user or inter.author

        try:
            stats = await self.set_member_level(gid, target, level)
        except LevelsError as error:
            return await inter.response.send_message(
                self.error_text(error, gid), ephemeral=True, allowed_mentions=_NO_MENTIONS
            )

        return await inter.response.send_message(
            _t("set.level_done", gid, member=target.mention, level=level, xp=_number(stats["total_xp"])),
            ephemeral=True,
            allowed_mentions=_NO_MENTIONS,
        )

    @levels_set.sub_command(name="xp", description=localized("commands.levels_set_xp.description"))
    async def levels_set_xp(
        self,
        inter: disnake.ApplicationCommandInteraction,
        xp: int = commands.Param(
            min_value=0,
            name=localized("commands.levels_set_xp.param_xp_name"),
            description=localized("commands.levels_set_xp.param_xp"),
        ),
        user: disnake.Member = commands.Param(
            default=None,
            name=localized("commands.levels_set_xp.param_user_name"),
            description=localized("commands.levels_set_xp.param_user"),
        ),
    ):
        gid = inter.guild_id
        target = user or inter.author

        try:
            stats = await self.set_member_xp(gid, target, xp)
        except LevelsError as error:
            return await inter.response.send_message(
                self.error_text(error, gid), ephemeral=True, allowed_mentions=_NO_MENTIONS
            )

        return await inter.response.send_message(
            _t(
                "set.xp_done",
                gid,
                member=target.mention,
                level=stats["level"],
                xp=_number(stats["xp_in_level"]),
                needed=_number(stats["xp_needed"]),
                total=_number(stats["total_xp"]),
            ),
            ephemeral=True,
            allowed_mentions=_NO_MENTIONS,
        )

    # --- /levels xp ---------------------------------------------------------------

    @levels_command.sub_command_group(name="xp", description=localized("commands.levels_xp.description"))
    async def levels_xp(self, inter: disnake.ApplicationCommandInteraction):
        pass

    async def _set_xp(self, inter: disnake.ApplicationCommandInteraction, column: str, amount: int, key: str):
        gid = inter.guild_id
        await asyncio.to_thread(self._save_setting, gid, column, amount)
        setattr(self._guild_settings(gid), column, amount)
        await inter.response.send_message(
            _t(key, gid, amount=amount, cooldown=int(MESSAGE_COOLDOWN), min_humans=VOICE_MIN_HUMANS),
            ephemeral=True,
        )

    @levels_xp.sub_command(name="message", description=localized("commands.levels_xp_message.description"))
    async def levels_xp_message(
        self,
        inter: disnake.ApplicationCommandInteraction,
        amount: int = commands.Param(
            min_value=0,
            max_value=MAX_XP_PER_EVENT,
            name=localized("commands.levels_xp_message.param_amount_name"),
            description=localized("commands.levels_xp_message.param_amount"),
        ),
    ):
        await self._set_xp(inter, "message_xp", amount, "xp_message_set")

    @levels_xp.sub_command(name="voice", description=localized("commands.levels_xp_voice.description"))
    async def levels_xp_voice(
        self,
        inter: disnake.ApplicationCommandInteraction,
        amount: int = commands.Param(
            min_value=0,
            max_value=MAX_XP_PER_EVENT,
            name=localized("commands.levels_xp_voice.param_amount_name"),
            description=localized("commands.levels_xp_voice.param_amount"),
        ),
    ):
        await self._set_xp(inter, "voice_xp", amount, "xp_voice_set")