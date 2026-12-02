"""Level system.

* XP for text messages (limited by a per-member cooldown) and for every minute
  spent in a voice channel with an open microphone.
* A fixed, localized message when a member reaches a new level.
* /level       - gradient level card (avatar, level, XP, server rank).
* /levels ...  - per-guild configuration.

Only total XP is stored. Levels are derived from it with the guild's formula,
so changing the formula never loses anyone's progress.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field

import disnake
from disnake.ext import commands, tasks

import i18n
from db import db_cursor
from discord_i18n import add_remove_choices, localized
from paths import env_float, env_int
from permissions import Permission, require_permissions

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

# ---------------------------------------------------------------------------
# Tunables
# ---------------------------------------------------------------------------
DEFAULT_MESSAGE_XP = 15
DEFAULT_VOICE_XP = 10
MAX_XP_PER_EVENT = 1000        # upper bound for the configurable XP values
MAX_BLACKLIST_ENTRIES = 30     # per type (roles / channels) and guild
MAX_REWARDS = 25               # rewards per guild
MAX_VOICE_REWARD_MINUTES = 1_000_000
REWARD_KINDS = ("level", "voice")   # what a reward is for: a level / minutes of voice activity
LEADERBOARD_PAGE_SIZE = 10
LEADERBOARD_COLOR = disnake.Color(0xB45CFF)
MEDALS = {1: "🥇", 2: "🥈", 3: "🥉"}

# Seconds between XP-earning messages of one member
MESSAGE_COOLDOWN = max(0.0, env_float("LEVELS_MESSAGE_COOLDOWN", 60.0))
# Humans (non-bots) that must be in a voice channel for its members to earn XP.
# 2 stops solo AFK farming, 1 disables the check.
VOICE_MIN_HUMANS = max(1, env_int("LEVELS_VOICE_MIN_HUMANS", 2))

DEFAULT_FORMULA_OBJ = compile_formula(DEFAULT_FORMULA)
MANAGE_LEVELS = [{Permission.ManageLevelSystem: True}, {disnake.Permissions(administrator=True): True}]

_SETTING_COLUMNS = frozenset(
    {"enabled", "text_enabled", "voice_enabled", "message_xp", "voice_xp", "formula"}
)
_COUNTED_MESSAGE_TYPES = {disnake.MessageType.default, disnake.MessageType.reply}
_NO_MENTIONS = disnake.AllowedMentions.none()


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
    # (kind, threshold) -> (role to add, role to remove); at least one of them is set.
    # kind is "level" or "voice" (minutes of voice activity)
    rewards: dict[tuple[str, int], tuple[int | None, int | None]] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _t(key: str, locale, **kwargs) -> str:
    return i18n.t(f"levels_cog.{key}", locale=locale, **kwargs)


def _number(value: int) -> str:
    return f"{value:,}".replace(",", " ")


def _duration(minutes: int, locale) -> str:
    """12345 -> "205 h 45 min" (units come from the locale)."""
    hours, mins = divmod(max(0, int(minutes)), 60)
    hour, minute = _t("units.hour", locale), _t("units.minute", locale)
    if hours and mins:
        return f"{_number(hours)} {hour} {mins} {minute}"
    if hours:
        return f"{_number(hours)} {hour}"
    return f"{mins} {minute}"


def _reward_target(kind: str, value: int, locale) -> str:
    """Short text of what a reward is for: "Level 5" / "Voice activity 10 h"."""
    return _t(f"rewards.target.{kind}", locale, value=_duration(value, locale) if kind == "voice" else value)


def _reward_reason(kind: str, value: int, locale) -> str:
    """Text for notifications: "for reaching level 5" / "for 10 h of voice activity"."""
    return _t(f"rewards.reason.{kind}", locale, value=_duration(value, locale) if kind == "voice" else value)


def _channel_ids(channel) -> set[int]:
    """IDs that can match the channel blacklist: the channel, its category,
    and for threads also the parent channel (and its category)."""
    ids = {channel.id}
    if isinstance(channel, disnake.Thread):
        ids.add(channel.parent_id)
        parent = channel.parent
        if parent is not None and parent.category_id:
            ids.add(parent.category_id)
    else:
        category_id = getattr(channel, "category_id", None)
        if category_id:
            ids.add(category_id)
    return ids


def _mic_open(state: disnake.VoiceState | None) -> bool:
    """True if the member is actually able to talk."""
    if state is None:
        return False
    if state.self_mute or state.mute or state.self_deaf or state.deaf:
        return False
    return not getattr(state, "suppress", False)  # stage audience


class LeaderboardView(disnake.ui.View):
    """Paged server ranking: one embed field per member, loaded from the database page by page."""

    def __init__(self, cog: "LevelsCog", inter: disnake.ApplicationCommandInteraction, sort: str = "level"):
        super().__init__(timeout=180)
        self.cog = cog
        self.inter = inter
        self.sort = sort  # "level" or "voice"
        self.page = 0
        self.pages = 1

    def _sync_buttons(self) -> None:
        self.previous_page.disabled = self.page == 0
        self.next_page.disabled = self.page >= self.pages - 1

    def _member_name(self, user_id: int) -> str:
        guild = self.inter.guild
        member = guild.get_member(user_id)
        if member is not None:
            return member.display_name
        user = self.cog.bot.get_user(user_id)
        if user is not None:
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
    def _fetch_leaderboard(
        guild_id: int, offset: int, limit: int, sort: str
    ) -> tuple[list[tuple[int, int, int]], int]:
        """Returns ([(user_id, xp, voice_minutes), ...] for one page, number of ranked members).

        sort is "level" (by XP) or "voice" (by minutes of voice activity); only members with a value above 0 are ranked.
        """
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
            if row is None:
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
        """Sets (not adds) the member's total XP. Voice activity is left untouched."""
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
    def _due_rewards(
        settings: GuildSettings, old_level: int, new_level: int, old_minutes: int, new_minutes: int
    ) -> list[tuple[str, int]]:
        """Reward keys reached between the old and the new values: levels first, then voice minutes, both ascending."""
        due = [key for key in settings.rewards if key[0] == "level" and old_level < key[1] <= new_level]
        due += [key for key in settings.rewards if key[0] == "voice" and old_minutes < key[1] <= new_minutes]
        return sorted(due, key=lambda key: (key[0] != "level", key[1]))

    async def _grant_rewards(
        self, member: disnake.Member, settings: GuildSettings, due: list[tuple[str, int]]
    ) -> list[str]:
        """Applies the rewards in `due` (see _due_rewards) and returns one notification line per change.

        Steps are simulated on a local role set first, so a member who jumps over several
        rewards gets the same result as if they had reached them one by one.
        """
        guild = member.guild
        gid = guild.id
        me = guild.me
        if not due or me is None or not me.guild_permissions.manage_roles:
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

    async def _award(
        self,
        rows: list[tuple[int, int, int, int]],
        channels: dict[tuple[int, int], disnake.abc.Messageable],
    ) -> None:
        """Adds XP and voice minutes (rows: guild_id, user_id, xp, minutes), then announces new levels and
        granted rewards in `channels[(guild_id, user_id)]`."""
        results = await asyncio.to_thread(self._add_xp, rows)
        deltas = {(guild_id, user_id): (xp, minutes) for guild_id, user_id, xp, minutes in rows}

        for guild_id, user_id, total_xp, total_minutes in results:
            settings = self._settings.get(guild_id)
            channel = channels.get((guild_id, user_id))
            if settings is None or channel is None:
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
            if member is None:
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
                await channel.send("\n".join(parts), allowed_mentions=disnake.AllowedMentions(users=[member]))
            except (disnake.Forbidden, disnake.HTTPException):
                pass

    @commands.Cog.listener()
    async def on_message(self, message: disnake.Message):
        if message.guild is None or message.author.bot or message.webhook_id:
            return
        if message.type not in _COUNTED_MESSAGE_TYPES:
            return

        s = self._settings.get(message.guild.id)
        if s is None or not (s.enabled and s.text_enabled) or s.message_xp <= 0:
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
        """One row (guild_id, user_id, xp, minutes) for every member who earns a minute of voice activity now.
        The minute is saved as voice activity even when the voice XP amount is 0."""
        rows: list[tuple[int, int, int, int]] = []
        channels: dict[tuple[int, int], disnake.abc.Messageable] = {}

        for guild in self.bot.guilds:
            s = self._settings.get(guild.id)
            if s is None or not (s.enabled and s.voice_enabled):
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

            # Drop expired cooldown entries so the dict does not grow forever
            now = time.monotonic()
            self._last_message = {k: t for k, t in self._last_message.items() if now - t < MESSAGE_COOLDOWN}
        except Exception:  # an unhandled error would stop the loop for good
            log.exception("Voice XP tick failed")

    @voice_loop.before_loop
    async def before_voice_loop(self):
        await self.bot.wait_until_ready()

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

        if s is None or not s.enabled:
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
            )
        except Exception:
            log.exception("Failed to render the level card")
            return await inter.edit_original_response(content=alt_text, allowed_mentions=_NO_MENTIONS)

        await inter.edit_original_response(
            file=disnake.File(card, filename="level.png", description=alt_text[:1024]),
        )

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

        if s is None or not s.enabled:
            return await inter.response.send_message(_t("disabled", gid), ephemeral=True)

        await inter.response.defer()

        view = LeaderboardView(self, inter, sort)
        embed = await view.build_embed()

        if view.pages > 1:
            await inter.edit_original_response(embed=embed, view=view)
        else:  # nothing to page through
            await inter.edit_original_response(embed=embed)

    # ------------------------------------------------------------------ /levels

    @commands.slash_command(
        name="levels",
        description=localized("commands.levels.description"),
        contexts=disnake.InteractionContextTypes(guild=True),
    )
    async def levels_command(self, inter: disnake.ApplicationCommandInteraction):
        # Command group. Permissions are checked on every subcommand: disnake runs
        # the subcommand even if this callback answered "access denied".
        pass

    async def _set_flag(self, inter: disnake.ApplicationCommandInteraction, column: str, value: bool, key: str):
        gid = inter.guild_id
        await asyncio.to_thread(self._save_setting, gid, column, value)
        setattr(self._guild_settings(gid), column, value)
        await inter.response.send_message(_t(f"{key}_{'on' if value else 'off'}", gid), ephemeral=True)

    @levels_command.sub_command(name="system", description=localized("commands.levels_system.description"))
    @require_permissions(MANAGE_LEVELS)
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
    @require_permissions(MANAGE_LEVELS)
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
    @require_permissions(MANAGE_LEVELS)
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
    @require_permissions(MANAGE_LEVELS)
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

        await inter.response.send_message(_t(key, gid, target=target.mention), ephemeral=True)

    @levels_blacklist.sub_command(name="role", description=localized("commands.levels_blacklist_role.description"))
    @require_permissions(MANAGE_LEVELS)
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
    @require_permissions(MANAGE_LEVELS)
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
    @require_permissions(MANAGE_LEVELS)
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

    @levels_command.sub_command_group(name="formula", description=localized("commands.levels_formula.description"))
    async def levels_formula(self, inter: disnake.ApplicationCommandInteraction):
        pass

    @levels_formula.sub_command(name="set", description=localized("commands.levels_formula_set.description"))
    @require_permissions(MANAGE_LEVELS)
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

        await inter.response.send_message(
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
    @require_permissions(MANAGE_LEVELS)
    async def levels_formula_reset(self, inter: disnake.ApplicationCommandInteraction):
        gid = inter.guild_id
        await asyncio.to_thread(self._save_setting, gid, "formula", None)
        self._guild_settings(gid).formula = DEFAULT_FORMULA_OBJ
        await inter.response.send_message(_t("formula_reset", gid, formula=DEFAULT_FORMULA), ephemeral=True)

    # --- /levels reward | rewards ---------------------------------------------------

    @levels_command.sub_command(name="reward", description=localized("commands.levels_reward.description"))
    @require_permissions(MANAGE_LEVELS)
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
        s = self._guild_settings(gid)
        key = (reward_type, value)

        if reward_type == "level" and value > MAX_LEVEL:
            return await inter.response.send_message(_t("rewards.level_range", gid, max=MAX_LEVEL), ephemeral=True)

        target = _reward_target(reward_type, value, gid)

        # Both roles empty: delete the reward of this goal
        if role_to_add is None and role_to_remove is None:
            if key not in s.rewards:
                return await inter.response.send_message(_t("rewards.not_found", gid, target=target), ephemeral=True)

            await asyncio.to_thread(self._delete_reward, gid, reward_type, value)
            del s.rewards[key]
            return await inter.response.send_message(_t("rewards.deleted", gid, target=target), ephemeral=True)

        for role in (role_to_add, role_to_remove):
            if role is None:
                continue
            if role.is_default() or role.managed:
                return await inter.response.send_message(
                    _t("rewards.role_not_allowed", gid, role=role.mention), ephemeral=True, allowed_mentions=_NO_MENTIONS
                )
            if role >= inter.guild.me.top_role:
                return await inter.response.send_message(
                    _t("rewards.too_high", gid, role=role.mention), ephemeral=True, allowed_mentions=_NO_MENTIONS
                )

        if role_to_add is not None and role_to_remove is not None and role_to_add.id == role_to_remove.id:
            return await inter.response.send_message(_t("rewards.same_role", gid), ephemeral=True)

        if key not in s.rewards and len(s.rewards) >= MAX_REWARDS:
            return await inter.response.send_message(_t("rewards.limit", gid, limit=MAX_REWARDS), ephemeral=True)

        add_id = role_to_add.id if role_to_add else None
        remove_id = role_to_remove.id if role_to_remove else None
        await asyncio.to_thread(self._save_reward, gid, reward_type, value, add_id, remove_id)
        s.rewards[key] = (add_id, remove_id)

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

        await inter.response.send_message(message, ephemeral=True, allowed_mentions=_NO_MENTIONS)

    @levels_command.sub_command(name="rewards", description=localized("commands.levels_rewards.description"))
    @require_permissions(MANAGE_LEVELS)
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
        await inter.response.send_message(
            _t("rewards.list", gid, lines="\n".join(lines)), ephemeral=True, allowed_mentions=_NO_MENTIONS
        )

    # --- /levels set level | xp -------------------------------------------------------

    @levels_command.sub_command_group(name="set", description=localized("commands.levels_set.description"))
    async def levels_set(self, inter: disnake.ApplicationCommandInteraction):
        pass

    @levels_set.sub_command(name="level", description=localized("commands.levels_set_level.description"))
    @require_permissions(MANAGE_LEVELS)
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
        if target.bot:
            return await inter.response.send_message(_t("bot_target", gid), ephemeral=True)

        # The member starts the new level with no progress inside it
        xp = self._guild_settings(gid).formula.thresholds[level]
        await asyncio.to_thread(self._write_total_xp, gid, target.id, xp)

        await inter.response.send_message(
            _t("set.level_done", gid, member=target.mention, level=level, xp=_number(xp)),
            ephemeral=True,
            allowed_mentions=_NO_MENTIONS,
        )

    @levels_set.sub_command(name="xp", description=localized("commands.levels_set_xp.description"))
    @require_permissions(MANAGE_LEVELS)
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
        if target.bot:
            return await inter.response.send_message(_t("bot_target", gid), ephemeral=True)

        formula = self._guild_settings(gid).formula
        total = await asyncio.to_thread(self._fetch_xp, gid, target.id)
        progress = formula.progress(total)

        if progress.maxed:
            return await inter.response.send_message(
                _t("set.max_level", gid, member=target.mention), ephemeral=True, allowed_mentions=_NO_MENTIONS
            )
        if xp >= progress.xp_needed:  # the level must not change, so the XP stays below the next level
            return await inter.response.send_message(
                _t(
                    "set.xp_out_of_range",
                    gid,
                    member=target.mention,
                    level=progress.level,
                    needed=_number(progress.xp_needed),
                    max=_number(progress.xp_needed - 1),
                ),
                ephemeral=True,
                allowed_mentions=_NO_MENTIONS,
            )

        new_total = formula.thresholds[progress.level] + xp
        await asyncio.to_thread(self._write_total_xp, gid, target.id, new_total)

        await inter.response.send_message(
            _t(
                "set.xp_done",
                gid,
                member=target.mention,
                level=progress.level,
                xp=_number(xp),
                needed=_number(progress.xp_needed),
                total=_number(new_total),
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
    @require_permissions(MANAGE_LEVELS)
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
    @require_permissions(MANAGE_LEVELS)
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


def setup(bot: commands.Bot):
    bot.add_cog(LevelsCog(bot))
