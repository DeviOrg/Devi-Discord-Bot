import asyncio
import json
import logging
from datetime import timedelta

import disnake

import i18n
from cogs.temp_bans import TempBansCog
from db import db_cursor
from duration_utils import _duration_units_map

log = logging.getLogger(__name__)

MODE_RESET = "reset"
MODE_KEEP = "keep"
MODE_REPEAT = "repeat"
FINAL_MODES = (MODE_RESET, MODE_KEEP, MODE_REPEAT)

MAX_LEVELS = 25
MAX_WARNS_COUNT = 100
MAX_TIMEOUT = 28 * 86400
MAX_BAN = 3650 * 86400
MAX_XP = 1_000_000_000
MAX_ROLES = 10


def get_levels(guild_id: int) -> dict[int, dict]:
    """{number of active warnings: actions}, lowest first."""
    with db_cursor() as cur:
        cur.execute(
            "SELECT warn_count, actions FROM warn_punishments WHERE guild_id = %s ORDER BY warn_count",
            (guild_id,),
        )
        return {row["warn_count"]: json.loads(row["actions"]) for row in cur.fetchall()}


def save_level(guild_id: int, count: int, actions: dict) -> None:
    with db_cursor(commit=True) as cur:
        cur.execute(
            "INSERT INTO warn_punishments (guild_id, warn_count, actions) VALUES (%s, %s, %s) "
            "ON CONFLICT (guild_id, warn_count) DO UPDATE SET actions = EXCLUDED.actions",
            (guild_id, count, json.dumps(actions)),
        )


def delete_level(guild_id: int, count: int) -> None:
    with db_cursor(commit=True) as cur:
        cur.execute("DELETE FROM warn_punishments WHERE guild_id = %s AND warn_count = %s", (guild_id, count))


def get_final_mode(guild_id: int) -> str:
    with db_cursor() as cur:
        cur.execute("SELECT final_mode FROM warn_punishment_settings WHERE guild_id = %s", (guild_id,))
        row = cur.fetchone()
    return row["final_mode"] if row else MODE_RESET


def set_final_mode(guild_id: int, mode: str) -> None:
    if mode not in FINAL_MODES:
        raise ValueError(mode)
    with db_cursor(commit=True) as cur:
        cur.execute(
            "INSERT INTO warn_punishment_settings (guild_id, final_mode) VALUES (%s, %s) "
            "ON CONFLICT (guild_id) DO UPDATE SET final_mode = EXCLUDED.final_mode",
            (guild_id, mode),
        )


def replace_all(guild_id: int, levels: dict[int, dict], mode: str) -> None:
    if mode not in FINAL_MODES:
        raise ValueError(mode)
    with db_cursor(commit=True) as cur:
        cur.execute("DELETE FROM warn_punishments WHERE guild_id = %s", (guild_id,))
        for count, actions in levels.items():
            cur.execute(
                "INSERT INTO warn_punishments (guild_id, warn_count, actions) VALUES (%s, %s, %s)",
                (guild_id, count, json.dumps(actions)),
            )
        cur.execute(
            "INSERT INTO warn_punishment_settings (guild_id, final_mode) VALUES (%s, %s) "
            "ON CONFLICT (guild_id) DO UPDATE SET final_mode = EXCLUDED.final_mode",
            (guild_id, mode),
        )


def plan(levels: dict[int, dict], mode: str, count: int) -> tuple[dict | None, bool]:
    """actions to apply for the `count`-th active warning"""
    levels = {number: actions for number, actions in levels.items() if actions}
    if not levels:
        return None, False
    top = max(levels)
    if count < top:
        return levels.get(count), False
    if mode == MODE_REPEAT:
        return levels[top], False
    if mode == MODE_KEEP:
        return (levels[top] if count == top else None), False
    return levels[top], True


def format_duration(seconds: int, guild_id: int) -> str:
    units = {}
    for char, size in _duration_units_map(guild_id).items():
        units.setdefault(size, char)
    parts = []
    for size in (86400, 3600, 60, 1):
        amount, seconds = divmod(seconds, size)
        if amount and size in units:
            parts.append(f"{amount}{units[size]}")
    return " ".join(parts) or "0"


def describe(actions: dict, guild_id: int) -> dict[str, str]:
    """{action key: readable text}, in the order the actions are applied."""
    def t(key: str, **fmt) -> str:
        return i18n.t(f"warns_cog.actions.{key}", locale=guild_id, **fmt)

    def mentions(ids) -> str:
        return ", ".join(f"<@&{role_id}>" for role_id in ids)

    result = {}
    if actions.get("add_roles"):
        result["add_roles"] = t("add_roles", roles=mentions(actions["add_roles"]))
    if actions.get("remove_roles"):
        result["remove_roles"] = t("remove_roles", roles=mentions(actions["remove_roles"]))
    if actions.get("xp"):
        result["xp"] = t("xp", xp=actions["xp"])
    if actions.get("voice"):
        result["voice"] = t("voice", duration=format_duration(actions["voice"] * 60, guild_id))
    if actions.get("timeout"):
        result["timeout"] = t("timeout", duration=format_duration(actions["timeout"], guild_id))
    removal = actions.get("removal")
    if removal == "kick":
        result["removal"] = t("kick")
    elif removal == "ban":
        duration = actions.get("ban_duration")
        result["removal"] = t("tempban", duration=format_duration(duration, guild_id)) if duration else t("ban")
    return result


def _deduct_levels(guild_id: int, user_id: int, xp: int, minutes: int) -> None:
    with db_cursor(commit=True) as cur:
        cur.execute(
            "UPDATE level_users SET xp = GREATEST(xp - %s, 0), voice_minutes = GREATEST(voice_minutes - %s, 0) "
            "WHERE guild_id = %s AND user_id = %s",
            (xp, minutes, guild_id, user_id),
        )


def _forget_temp_bans(guild_id: int, user_id: int) -> None:
    with db_cursor(commit=True) as cur:
        cur.execute("DELETE FROM temp_bans WHERE guild_id = %s AND user_id = %s", (guild_id, user_id))


async def apply(bot, member: disnake.Member, moderator: disnake.Member, count: int,
                actions: dict) -> tuple[list[str], list[str]]:
    """Returns (texts of the applied actions, texts of the failed ones). Actions fail independently."""
    guild = member.guild
    gid = guild.id
    texts = describe(actions, gid)

    if member.id == guild.owner_id or (moderator.id != guild.owner_id and member.top_role >= moderator.top_role):
        return [], [i18n.t("warns_cog.punish.not_allowed", locale=gid)]

    reason = i18n.t("warns_cog.punish.reason", locale=gid, count=count)
    done, failed = [], []

    async def run(key: str, action) -> None:
        try:
            await action()
        except Exception:
            log.warning("Warning punishment %r failed in guild %s", key, gid, exc_info=True)
            failed.append(texts[key])
        else:
            done.append(texts[key])

    def roles_of(key: str) -> list[disnake.Role]:
        return [role for role in map(guild.get_role, actions[key]) if role]

    async def change_roles(key: str, method) -> None:
        roles = roles_of(key)
        if not roles:
            raise LookupError("the roles no longer exist")
        await method(*roles, reason=reason)

    if "add_roles" in texts:
        await run("add_roles", lambda: change_roles("add_roles", member.add_roles))
    if "remove_roles" in texts:
        await run("remove_roles", lambda: change_roles("remove_roles", member.remove_roles))

    levels_cog = bot.get_cog("LevelsCog")
    if levels_cog and levels_cog._guild_settings(gid).enabled:
        for key, xp, minutes in (("xp", actions.get("xp", 0), 0), ("voice", 0, actions.get("voice", 0))):
            if key in texts:
                await run(key, lambda: asyncio.to_thread(_deduct_levels, gid, member.id, xp, minutes))

    if "timeout" in texts:
        await run("timeout", lambda: member.timeout(duration=timedelta(seconds=actions["timeout"]), reason=reason))

    if "removal" in texts:
        async def remove() -> None:
            if actions["removal"] == "kick":
                return await member.kick(reason=reason)
            _forget_temp_bans(gid, member.id)
            if actions.get("ban_duration"):
                await TempBansCog.grant_temp_ban(guild, member, actions["ban_duration"], moderator.id, reason)
            else:
                await guild.ban(member, reason=reason)

        await run("removal", remove)

    return done, failed
