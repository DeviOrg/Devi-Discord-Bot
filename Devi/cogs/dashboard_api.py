"""Internal HTTP API for the Devi website dashboard.

The website never touches the database or the bot token. It signs the user in
with Discord OAuth2 and then calls this API with a shared secret and the id of
the signed-in user. Every change therefore goes through the same in-memory
caches, validation and permission rules as the slash commands.

Setup (config/.env):

    DASHBOARD_API_TOKEN=<random string, 24+ characters>   # enables the API
    DASHBOARD_API_HOST=127.0.0.1                          # default
    DASHBOARD_API_PORT=8765                               # default

The same token must be configured on the website (BOT_API_TOKEN).
Bind the API to a loopback or private address only: it is not meant to be public.

Access mirrors the slash commands:
    permissions, birthdays, voice, language -> bot.Admin or Discord "Administrator"
    triggers                                                -> bot.ManageTriggers or Discord "Administrator"
    honeypot                                      -> bot.ManageHoneypots or Discord "Administrator"
    logs                                          -> bot.ManageLogs or Discord "Administrator"
    sticky_roles                                  -> bot.ManageStickyRoles or Discord "Administrator"
    personalization                               -> bot.ManageBotPersonalization or Discord "Administrator"
    levels                                        -> bot.ManageLevelSystem or Discord "Administrator"

All snowflake ids are sent as strings: JavaScript cannot hold 64-bit integers.
"""

import asyncio
import hmac
import json
import re
from types import SimpleNamespace

import disnake
from aiohttp import web
from disnake import ChannelType
from disnake.ext import commands

from cogs.warns import punishments as warn_punishments
from cogs.birthdays import (
    BIRTHDAY_CHECK_HOUR_UTC,
    get_birthday_channel,
    remove_birthday_channel,
    set_birthday_channel,
)
from cogs.honeypots import (
    PunishmentType,
    DEFAULT_TIMEOUT as HONEYPOT_DEFAULT_TIMEOUT,
    MAX_TIMEOUT as HONEYPOT_MAX_TIMEOUT
)
from cogs.levels.formula import (
    FormulaError,
    MAX_FORMULA_LENGTH as LEVELS_MAX_FORMULA,
    MAX_LEVEL as LEVELS_MAX_LEVEL
)
from cogs.levels.levels import (
    LevelsError,
    LEADERBOARD_PAGE_SIZE as LEVELS_PAGE_SIZE,
    REWARD_KINDS as LEVELS_REWARD_KINDS
)
from cogs.personalization import (
    SOURCE_DASHBOARD,
    PersonalizationError,
    FIELDS as PERSONALIZATION_FIELDS,
    MAX_FILE_SIZE as PERSONALIZATION_MAX_FILE_SIZE,
    RESET_TARGETS as PERSONALIZATION_RESET_TARGETS
)
from cogs.guild_logs.logs import (
    CATEGORY_ORDER, LogCategory, category_emoji, LogColor, get_enabled_categories, get_log_channel_id, remove_log_channel,
    send_log, set_enabled_categories, set_log_channel_id,
)

from cogs.permissions_commands import ALL_PERMISSIONS, describe_permissions
from cogs.temp_voices import DEFAULT_NAME_TEMPLATE, get_guild_config, set_guild_config
from cogs.triggers import save_triggers

import i18n
import permissions
from db import db_cursor
from localization import get_localization, set_localization
from paths import env_var, env_int
from permissions import Permission, PermissionCheckType, has_permissions

API_TOKEN = env_var("DASHBOARD_API_TOKEN")
API_HOST = env_var("DASHBOARD_API_HOST", "127.0.0.1")
API_PORT = env_int("DASHBOARD_API_PORT", 8765)
MIN_TOKEN_LENGTH = 24

SECTIONS = ("permissions", "logs", "birthdays", "voice", "honeypot", "warns", "sticky_roles", "levels", "personalization",
            "triggers", "language")
ADMIN_SECTIONS = {"permissions", "birthdays", "voice", "language", "warns"}

MAX_TRIGGERS_PER_GUILD = 100
MAX_RESPONSES_PER_TRIGGER = 25
MAX_PATTERN_LENGTH = 500
MAX_RESPONSE_LENGTH = 2000  # Discord message limit
MAX_NAME_TEMPLATE_LENGTH = 100  # Discord channel name limit
MAX_PERMISSION_CHANGES = 25
MAX_STICKY_ROLES = 250  # Discord allows at most 250 roles per server
MEMBER_SEARCH_LIMIT = 10
# Status codes of the level system errors; everything not listed is the sender's fault (400).
LEVELS_STATUS = {
    "reward_not_found": 404, "max_level": 409,
    "card_blocked_guild": 403, "card_blocked_user": 403,
    "card_too_large": 413, "card_cooldown": 429, "card_save_failed": 500,
}
MAX_BODY_BYTES = 64 * 1024
UPLOAD_CHUNK_BYTES = 64 * 1024
# Status codes of the personalization errors; everything not listed is the sender's fault (400).
PERSONALIZATION_STATUS = {
    "blocked_guild": 403,
    "blocked_user": 403,
    "too_large": 413,
    "rate_limited_user": 429,
    "rate_limited_guild": 429,
    "discord_rate_limited": 429,
    "busy": 409,
    "forbidden": 502,
    "discord_error": 502,
}
MAX_PUNISHMENT_SECONDS = 10 * 365 * 24 * 60 * 60  # keeps "now + duration" far away from datetime's limits

# Every bit the dashboard may write: exactly the toggles of the bot's own /permissions manage panel.
ALLOWED_MASK = 0
for _flag in ALL_PERMISSIONS:
    ALLOWED_MASK |= int(_flag)
ALLOWED_MASK |= int(Permission.Admin)

SCOPES = {
    "guild": PermissionCheckType.Guild,
    "role": PermissionCheckType.Role,
    "channel": PermissionCheckType.Channel,
    "user": PermissionCheckType.User,
}
SCOPE_EMOJI = {"guild": "🌐", "role": "🎭", "channel": "📺", "user": "👤"}


class ApiError(Exception):
    """Error that is returned to the website as {"error": code, "detail": ...}."""

    def __init__(self, status: int, code: str, detail: str | None = None, params: dict | None = None):
        super().__init__(code)
        self.status = status
        self.code = code
        self.detail = detail
        self.params = params  # machine-readable details, e.g. {"retry_after": 12}


# ------------------------------------------------------------------ helpers


class _NoChannel:
    """Dashboard actions are not performed in any channel, so channel-scoped grants never apply."""

    id = 0


_NO_CHANNEL = _NoChannel()


def _sid(value) -> str | None:
    return None if not value else str(value)


def _parse_id(raw, *, code: str = "invalid_id") -> int:
    if isinstance(raw, bool) or not isinstance(raw, (str, int)):
        raise ApiError(400, code)
    try:
        value = int(raw)
    except ValueError:
        raise ApiError(400, code) from None
    if value <= 0 or value >= 1 << 63:
        raise ApiError(400, code)
    return value


def _channel_kind(channel) -> str | None:
    kind = channel.type
    if kind in (ChannelType.text, ChannelType.news):
        return "text"
    if kind == ChannelType.voice:
        return "voice"
    if kind == ChannelType.stage_voice:
        return "stage"
    # ChannelType.media only exists in newer disnake releases.
    if kind in (ChannelType.forum, getattr(ChannelType, "media", ChannelType.forum)):
        return "forum"
    if kind == ChannelType.category:
        return "category"
    return None


def _asset_url(asset, size: int = 64) -> str | None:
    if not asset:
        return None
    try:
        return asset.with_size(size).url
    except Exception:  # noqa: BLE001 - an avatar must never break an API answer
        return None

def _serialize_member(member) -> dict:
    return {
        "id": str(member.id),
        "name": member.display_name,
        "username": member.name,
        "avatar": _asset_url(member.display_avatar),
        "bot": bool(member.bot),
    }


def _levels_api_error(error: LevelsError) -> ApiError:
    """Level system errors for the website: a code and the plain values the message may mention."""
    params = {}
    for name, value in error.fmt.items():
        if isinstance(value, disnake.Role):
            params["role"] = value.name
        elif isinstance(value, (int, str)) and not isinstance(value, bool):
            params[name] = value
    return ApiError(LEVELS_STATUS.get(error.code, 400), error.code, params=params or None)


def _formula_api_error(error: FormulaError) -> ApiError:
    params = {"max": LEVELS_MAX_LEVEL, "length": LEVELS_MAX_FORMULA}
    return ApiError(400, f"formula_{error.code}", error.detail or None, params)


def _clip(text: str, limit: int = 1000) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _flag_defs() -> list[dict]:
    """Permission toggles available in the dashboard."""

    defs = [{"name": Permission.Admin.name, "value": int(Permission.Admin), "kind": "admin"}]

    for flag in ALL_PERMISSIONS:
        if flag == Permission.Admin:
            continue

        kind = "restrict" if flag.name.endswith("BlackList") else "allow"

        defs.append({"name": flag.name, "value": int(flag), "kind": kind})

    return defs


def _sections_for(member) -> set[str]:
    """Which dashboard sections the member may use. Mirrors the checks of the slash commands."""
    if member.guild_permissions.administrator:
        return set(SECTIONS)

    sections: set[str] = set()
    if has_permissions(member, _NO_CHANNEL, Permission.Admin):
        sections |= ADMIN_SECTIONS
    if has_permissions(member, _NO_CHANNEL, Permission.ManageHoneypots):
        sections.add("honeypot")
    if has_permissions(member, _NO_CHANNEL, Permission.ManageStickyRoles):
        sections.add("sticky_roles")
    if has_permissions(member, _NO_CHANNEL, Permission.ManageBotPersonalization):
        sections.add("personalization")
    if has_permissions(member, _NO_CHANNEL, Permission.ManageLevelSystem):
        sections.add("levels")
    if has_permissions(member, _NO_CHANNEL, Permission.ManageTriggers):
        sections.add("triggers")
    if has_permissions(member, _NO_CHANNEL, Permission.ManageLogs):
        sections.add("logs")
    return sections


async def _get_member(guild, user_id: int, *, fetch: bool = True):
    member = guild.get_member(user_id)
    if member is None and fetch:
        try:
            member = await guild.fetch_member(user_id)
        except (disnake.NotFound, disnake.HTTPException):
            return None
    return member


async def _read_json(request: web.Request) -> dict:
    try:
        body = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise ApiError(400, "invalid_json") from None
    if not isinstance(body, dict):
        raise ApiError(400, "invalid_json")
    return body


def _pick_channel(guild, raw, kinds: set[str], *, nullable: bool = True):
    """Resolves a channel id from a request body, checking that it belongs to the guild and has the right type."""
    if raw is None or raw == "":
        if nullable:
            return None
        raise ApiError(400, "invalid_channel")

    channel = guild.get_channel(_parse_id(raw, code="invalid_channel"))
    if channel is None or _channel_kind(channel) not in kinds:
        raise ApiError(400, "invalid_channel")
    return channel


async def _read_upload(request: web.Request, *, field: str = "image", max_bytes: int) -> bytes:
    """Reads one file of a multipart/form-data request without ever holding more than `max_bytes` of it.

    The ordinary body limit of the API (MAX_BODY_BYTES) is for JSON; images are streamed instead.
    """
    too_large = ApiError(413, "too_large", params={"max_mb": max_bytes // (1024 * 1024)})

    if request.content_type != "multipart/form-data":
        raise ApiError(400, "invalid_body")
    if request.content_length is not None and request.content_length > max_bytes + UPLOAD_CHUNK_BYTES:
        raise too_large

    try:
        reader = await request.multipart()
        part = await reader.next()
        if part is None or getattr(part, "name", None) != field:
            raise ApiError(400, "invalid_body")

        data = bytearray()
        while True:
            chunk = await part.read_chunk(UPLOAD_CHUNK_BYTES)
            if not chunk:
                break
            data += chunk
            if len(data) > max_bytes:
                raise too_large
    except (ValueError, AssertionError):
        raise ApiError(400, "invalid_body") from None

    if not data:
        raise ApiError(400, "invalid_body")
    return bytes(data)


def _personalization_api_error(error: PersonalizationError) -> ApiError:
    # "forbidden" would be mistaken for "the website user may not do this" (HTTP 403 of this API).
    code = "bot_forbidden" if error.key == "forbidden" else error.key
    return ApiError(PERSONALIZATION_STATUS.get(error.key, 400), code, params=error.fmt or None)


# ---------------------------------------------------------------- serializers


def _serialize_channels(guild) -> tuple[list[dict], list[dict]]:
    me = guild.me
    categories, channels = [], []

    for channel in guild.channels:
        kind = _channel_kind(channel)
        if kind is None:
            continue

        if kind == "category":
            categories.append({"id": str(channel.id), "name": channel.name, "position": channel.position})
            continue

        can_send = False
        if kind == "text" and me is not None:
            perms = channel.permissions_for(me)
            can_send = bool(perms.view_channel and perms.send_messages)

        category = getattr(channel, "category", None)
        channels.append({
            "id": str(channel.id),
            "name": channel.name,
            "kind": kind,
            "category_id": _sid(category.id) if category else None,
            "position": channel.position,
            "can_send": can_send,
        })

    categories.sort(key=lambda item: (item["position"], int(item["id"])))
    order = {item["id"]: index for index, item in enumerate(categories)}
    channels.sort(key=lambda item: (order.get(item["category_id"], -1), item["kind"] != "text", item["position"], int(item["id"])))
    return channels, categories


def _can_assign(guild, role) -> bool:
    """Whether the bot could hand this role out: it needs Manage Roles and the role must sit below its own."""
    me = guild.me
    return bool(me and me.guild_permissions.manage_roles and not role.managed and role < me.top_role)


def _serialize_roles(guild) -> list[dict]:
    roles = []
    for role in sorted(guild.roles, key=lambda r: r.position, reverse=True):
        if role.id == guild.id:  # @everyone is covered by the server-wide scope
            continue
        color = role.color.value
        roles.append({
            "id": str(role.id),
            "name": role.name,
            "color": f"#{color:06x}" if color else None,
            "managed": bool(role.managed),
            "assignable": _can_assign(guild, role),
        })
    return roles


def _serialize_permissions(guild) -> dict:
    snapshot = permissions.all_permissions(guild.id)

    users = []
    for user_id, mask in snapshot["users"].items():
        if not int(mask):
            continue
        member = guild.get_member(user_id)
        users.append({
            "id": str(user_id),
            "mask": int(mask),
            "name": member.display_name if member else None,
            "username": member.name if member else None,
            "avatar": _asset_url(member.display_avatar) if member else None,
        })

    return {
        "guild": int(snapshot["guild"]),
        "roles": {str(rid): int(mask) for rid, mask in snapshot["roles"].items() if int(mask)},
        "channels": {str(cid): int(mask) for cid, mask in snapshot["channels"].items() if int(mask)},
        "users": users,
    }


def _serialize_triggers(cog, guild_id: int) -> list[dict]:
    return [
        {"pattern": pattern, "responses": list(responses)}
        for pattern, responses in cog.triggers.get(guild_id, {}).items()
    ]


def _serialize_voice(guild) -> dict:
    config = get_guild_config(guild.id)
    me = guild.me
    can_manage = bool(me and me.guild_permissions.manage_channels and me.guild_permissions.move_members)
    return {
        "lobby_channel_id": _sid(config["lobby_channel_id"]) if config else None,
        "category_id": _sid(config["category_id"]) if config else None,
        "name_template": config["name_template"] if config else None,
        "default_name_template": DEFAULT_NAME_TEMPLATE,
        "bot_can_manage": can_manage,
    }


def _serialize_honeypot(guild, cog) -> dict:
    config = cog.get_honeypot_channel(guild.id)
    channel_id, punishment, duration, role_id = config if config else (None, PunishmentType.Timeout, HONEYPOT_DEFAULT_TIMEOUT, 0)

    me = guild.me
    perms = me.guild_permissions if me else disnake.Permissions.none()
    return {
        "channel_id": _sid(channel_id),
        "punishment": int(punishment),
        "duration": int(duration),  # seconds; 0 = kick (ban) or permanent (role)
        "role_id": _sid(role_id or None),
        "default_duration": HONEYPOT_DEFAULT_TIMEOUT,
        "max_timeout": HONEYPOT_MAX_TIMEOUT,
        "max_duration": MAX_PUNISHMENT_SECONDS,
        "bot_can": {
            "timeout": bool(perms.moderate_members),
            "ban": bool(perms.ban_members),
            "kick": bool(perms.kick_members),
            "role": bool(perms.manage_roles),
        },
    }


def _serialize_sticky_roles(guild, cog) -> dict:
    me = guild.me
    return {
        "enabled": cog.is_enabled(guild.id),
        "mode": cog.get_mode(guild.id),  # "include": only role_ids are kept; "exclude": everything but excluded_role_ids
        "role_ids": [str(role_id) for role_id in cog.get_roles(guild.id, "include")],  # empty = every role is remembered
        "excluded_role_ids": [str(role_id) for role_id in cog.get_roles(guild.id, "exclude")],
        "max_roles": MAX_STICKY_ROLES,
        "bot_can_manage": bool(me and me.guild_permissions.manage_roles),
    }


def _serialize_logs(guild_id: int) -> dict:
    enabled = set(get_enabled_categories(guild_id))
    return {
        "channel_id": _sid(get_log_channel_id(guild_id)),
        "categories": [{"id": category.value, "enabled": category in enabled} for category in CATEGORY_ORDER],
    }


def _serialize_language(guild) -> dict:
    return {
        "locale": i18n.resolve_locale_code(get_localization(guild.id)),
        "available": [
            {
                "code": code,
                "name": i18n.get_locale_display_name(code, with_flag=False),
                "label": i18n.get_locale_display_name(code, use_custom_flag=False),
            }
            for code in i18n.available_locales()
        ],
    }


def _serialize_warns(bot, guild) -> dict:
    me = guild.me.guild_permissions
    levels_cog = bot.get_cog("LevelsCog")
    levels = []
    for count, actions in warn_punishments.get_levels(guild.id).items():
        item = {
            "count": count,
            "timeout": actions.get("timeout", 0),
            "removal": actions.get("removal"),
            "ban_duration": actions.get("ban_duration", 0),
            "add_role_ids": [str(role_id) for role_id in actions.get("add_roles", [])],
            "remove_role_ids": [str(role_id) for role_id in actions.get("remove_roles", [])],
            "xp": actions.get("xp", 0),
            "voice": actions.get("voice", 0),  # minutes
        }
        levels.append(item)

    return {
        "levels": levels,
        "final_mode": warn_punishments.get_final_mode(guild.id),
        "level_system": bool(levels_cog and levels_cog._guild_settings(guild.id).enabled),
        "bot_can": {
            "timeout": me.moderate_members, "kick": me.kick_members,
            "ban": me.ban_members, "roles": me.manage_roles,
        },
        "limits": {
            "levels": warn_punishments.MAX_LEVELS,
            "count": warn_punishments.MAX_WARNS_COUNT,
            "timeout": warn_punishments.MAX_TIMEOUT,
            "ban": warn_punishments.MAX_BAN,
            "xp": warn_punishments.MAX_XP,
            "roles": warn_punishments.MAX_ROLES,
        },
    }


def _whole(value, maximum: int, code: str, minimum: int = 0) -> int:
    if value is None:
        value = 0
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
        raise ApiError(400, code)
    return value


def _clean_warn_roles(guild, member, raw, saved: list[int]) -> list[int]:
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > warn_punishments.MAX_ROLES:
        raise ApiError(400, "invalid_role")

    role_ids: list[int] = []
    for item in raw:
        role_id = _parse_id(item, code="invalid_role")
        if role_id not in saved:
            role = guild.get_role(role_id)
            if role is None or role.is_default() or role.managed:
                raise ApiError(400, "invalid_role")
            if role >= guild.me.top_role or (member.id != guild.owner_id and role >= member.top_role):
                raise ApiError(400, "warn_role_too_high")
        if role_id not in role_ids:
            role_ids.append(role_id)
    return role_ids


def _clean_warn_level(guild, member, raw: dict, saved: dict) -> dict:

    removal = raw.get("removal")
    if removal not in (None, "kick", "ban"):
        raise ApiError(400, "invalid_body")

    actions = {
        "add_roles": _clean_warn_roles(guild, member, raw.get("add_role_ids"), saved.get("add_roles", [])),
        "remove_roles": _clean_warn_roles(guild, member, raw.get("remove_role_ids"), saved.get("remove_roles", [])),
        "xp": _whole(raw.get("xp"), warn_punishments.MAX_XP, "invalid_xp_amount"),
        "voice": _whole(raw.get("voice"), warn_punishments.MAX_BAN // 60, "invalid_duration"),
        "timeout": _whole(raw.get("timeout"), warn_punishments.MAX_TIMEOUT, "invalid_timeout"),
        "removal": removal,
    }
    if removal == "ban":
        actions["ban_duration"] = _whole(raw.get("ban_duration"), warn_punishments.MAX_BAN, "invalid_duration")
    return {key: value for key, value in actions.items() if value}


def _compact_duration(seconds: int) -> str:
    parts = []
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60), ("s", 1)):
        amount, seconds = divmod(seconds, size)
        if amount:
            parts.append(f"{amount}{unit}")
    return " ".join(parts) or "0s"


# ------------------------------------------------------------------- the API


class DashboardApi:
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    # -- plumbing

    def triggers_cog(self):
        cog = self.bot.get_cog("TriggersCog")
        if cog is None:
            raise ApiError(503, "triggers_unavailable")
        return cog

    def honeypot_cog(self):
        cog = self.bot.get_cog("HoneypotCog")
        if cog is None:
            raise ApiError(503, "honeypot_unavailable")
        return cog

    def sticky_roles_cog(self):
        cog = self.bot.get_cog("StickyRolesCog")
        if cog is None:
            raise ApiError(503, "sticky_roles_unavailable")
        return cog

    def levels_cog(self):
        cog = self.bot.get_cog("LevelsCog")
        if cog is None:
            raise ApiError(503, "levels_unavailable")
        return cog

    def personalization_cog(self):
        cog = self.bot.get_cog("PersonalizationCog")
        if cog is None:
            raise ApiError(503, "personalization_unavailable")
        return cog

    @staticmethod
    def user_id(request: web.Request) -> int:
        return _parse_id(request.headers.get("X-Discord-User-Id"), code="invalid_user")

    async def context(self, request: web.Request, section: str | None):
        """Resolves guild + member for a request and checks that the member may use `section`."""
        guild = self.bot.get_guild(_parse_id(request.match_info["guild_id"], code="invalid_guild"))
        if guild is None:
            raise ApiError(404, "guild_not_found")

        member = await _get_member(guild, self.user_id(request))
        if member is None:
            raise ApiError(403, "forbidden")

        sections = _sections_for(member)
        if not sections or (section is not None and section not in sections):
            raise ApiError(403, "forbidden")

        return guild, member, sections

    async def audit(self, guild, member, section: str, details: str) -> None:
        """Writes the change to the guild's log channel, like the slash commands do."""
        text = i18n.get_raw("dashboard_api_logs", locale=guild)
        try:
            await send_log(
                guild,
                text["title"],
                color=LogColor.Bot,
                category=None if section == "logs" else LogCategory.settings,
                fields=[
                    (i18n.t("logs_cog.fields.moderator", locale=guild.id), f"{member.mention} ({member.id})"),
                    (text["section"], text["sections"][section]),
                    ("—", _clip(details) or "—"),
                ],
            )
        except Exception as error:  # noqa: BLE001 - an audit failure must not fail the change itself
            print(f"[dashboard_api] audit log failed: {error}")

    # -- endpoints

    @staticmethod
    async def ping(request: web.Request) -> web.Response:
        return web.json_response({"ok": True})

    async def access(self, request: web.Request) -> web.Response:
        """Which of the given guilds have the bot, and which sections the user may open in each."""
        user_id = self.user_id(request)
        body = await _read_json(request)

        raw_ids = body.get("guild_ids")
        if not isinstance(raw_ids, list) or len(raw_ids) > 400:
            raise ApiError(400, "invalid_guild_ids")

        result = {}
        for raw in raw_ids:
            guild = self.bot.get_guild(_parse_id(raw, code="invalid_guild_ids"))
            if guild is None:
                continue
            member = guild.get_member(user_id)  # cache only: never one REST call per guild
            result[str(guild.id)] = {"sections": sorted(_sections_for(member)) if member else []}

        return web.json_response({"guilds": result})

    async def snapshot(self, request: web.Request) -> web.Response:
        guild, member, sections = await self.context(request, None)

        honeypot = self.bot.get_cog("HoneypotCog")
        if honeypot is None:  # the cog is switched off: do not offer a section that cannot work
            sections = sections - {"honeypot"}

        sticky_roles = self.bot.get_cog("StickyRolesCog")
        if sticky_roles is None:
            sections = sections - {"sticky_roles"}

        personalization = self.bot.get_cog("PersonalizationCog")
        if personalization is None:
            sections = sections - {"personalization"}

        levels = self.bot.get_cog("LevelsCog")
        if levels is None:
            sections = sections - {"levels"}

        if self.bot.get_cog("WarnsCog") is None:
            sections = sections - {"warns"}

        settings: dict = {}
        if "logs" in sections:
            settings["logs"] = _serialize_logs(guild.id)
        if "birthdays" in sections:
            settings["birthdays"] = {
                "channel_id": _sid(get_birthday_channel(guild.id)),
                "hour_utc": BIRTHDAY_CHECK_HOUR_UTC,
            }
        if "voice" in sections:
            settings["voice"] = _serialize_voice(guild)
        if "permissions" in sections:
            settings["permissions"] = _serialize_permissions(guild)
        if "honeypot" in sections:
            settings["honeypot"] = _serialize_honeypot(guild, honeypot)
        if "warns" in sections:
            settings["warns"] = _serialize_warns(self.bot, guild)
        if "sticky_roles" in sections:
            settings["sticky_roles"] = _serialize_sticky_roles(guild, sticky_roles)
        if "levels" in sections:
            settings["levels"] = levels.serialize(guild)
        if "personalization" in sections:
            settings["personalization"] = personalization.serialize(guild, member.id)
        if "language" in sections:
            settings["language"] = _serialize_language(guild)
        if "triggers" in sections:
            settings["triggers"] = _serialize_triggers(self.triggers_cog(), guild.id)

        data = {
            "guild": {"id": str(guild.id), "name": guild.name, "icon": _asset_url(guild.icon, 128)},
            "sections": [name for name in SECTIONS if name in sections],
            "settings": settings,
            "permission_flags": _flag_defs(),
            "limits": {
                "max_triggers": MAX_TRIGGERS_PER_GUILD,
                "max_responses": MAX_RESPONSES_PER_TRIGGER,
                "max_pattern": MAX_PATTERN_LENGTH,
                "max_response": MAX_RESPONSE_LENGTH,
                "max_name_template": MAX_NAME_TEMPLATE_LENGTH,
            },
            "channels": [],
            "categories": [],
            "roles": [],
        }

        # Channel and role names are only for people who configure the bot; a triggers-only
        # editor does not need to see private channels.
        if sections & (ADMIN_SECTIONS | {"honeypot", "logs", "sticky_roles", "levels"}):
            data["channels"], data["categories"] = _serialize_channels(guild)
            data["roles"] = _serialize_roles(guild)

        return web.json_response(data)

    async def put_log_channel(self, request: web.Request) -> web.Response:
        guild, member, _ = await self.context(request, "logs")
        channel = _pick_channel(guild, (await _read_json(request)).get("channel_id"), {"text"})

        if channel is None:
            remove_log_channel(guild.id)
        else:
            set_log_channel_id(guild.id, channel.id)

        await self.audit(guild, member, "logs", channel.mention if channel else "—")
        return web.json_response(_serialize_logs(guild.id))

    async def put_log_categories(self, request: web.Request) -> web.Response:
        """Body: {"enabled": ["messages", ...]} - the complete list of categories that stay on."""
        guild, member, _ = await self.context(request, "logs")
        raw = (await _read_json(request)).get("enabled")

        if not isinstance(raw, list) or len(raw) > len(CATEGORY_ORDER) or not all(isinstance(item, str) for item in raw):
            raise ApiError(400, "invalid_body")
        try:
            enabled = {LogCategory(item) for item in raw}
        except ValueError:
            raise ApiError(400, "invalid_category") from None

        before = set(get_enabled_categories(guild.id))
        set_enabled_categories(guild.id, enabled)

        def names(items) -> str:
            return ", ".join(
                f"{category_emoji(c)} {i18n.t(f'logs_cog.categories.{c.value}.name', locale=guild.id)}"
                for c in CATEGORY_ORDER if c in items
            ) or "—"

        await self.audit(
            guild, member, "logs",
            f"✅ {names(enabled - before)}\n⛔ {names(before - enabled)}",
        )
        return web.json_response(_serialize_logs(guild.id))

    async def put_birthday_channel(self, request: web.Request) -> web.Response:
        guild, member, _ = await self.context(request, "birthdays")
        channel = _pick_channel(guild, (await _read_json(request)).get("channel_id"), {"text"})

        if channel is None:
            remove_birthday_channel(guild.id)
        else:
            set_birthday_channel(guild.id, channel.id)

        await self.audit(guild, member, "birthdays", channel.mention if channel else "—")
        return web.json_response({"channel_id": _sid(channel.id if channel else None)})

    async def put_temp_voice(self, request: web.Request) -> web.Response:
        guild, member, _ = await self.context(request, "voice")
        body = await _read_json(request)

        lobby = _pick_channel(guild, body.get("lobby_channel_id"), {"voice"})

        if lobby is None:
            # No lobby means "turn temporary voice channels off for this server".
            with db_cursor(commit=True) as cur:
                cur.execute("DELETE FROM temp_voice_config WHERE guild_id = %s", (guild.id,))
            details = "—"
        else:
            category = _pick_channel(guild, body.get("category_id"), {"category"})

            template = body.get("name_template")
            if template is not None and not isinstance(template, str):
                raise ApiError(400, "invalid_name_template")
            template = (template or "").strip() or None
            if template and len(template) > MAX_NAME_TEMPLATE_LENGTH:
                raise ApiError(400, "name_template_too_long")

            set_guild_config(guild.id, lobby.id, category.id if category else None, template)

            details = f"🔊 {lobby.mention}"
            if category:
                details += f"\n📁 {category.name}"
            if template:
                details += "\n`" + template.replace("`", "'") + "`"

        await self.audit(guild, member, "voice", details)
        return web.json_response(_serialize_voice(guild))

    @staticmethod
    def _clean_punishment(guild, body: dict):
        """Validates the punishment part of a honeypot request; mirrors /honeypot punishment."""
        raw_type = body.get("punishment")
        if isinstance(raw_type, bool) or not isinstance(raw_type, int) or raw_type not in {int(kind) for kind in PunishmentType}:
            raise ApiError(400, "invalid_punishment")
        punishment = PunishmentType(raw_type)

        duration = body.get("duration")
        if isinstance(duration, bool) or not isinstance(duration, int) or not 0 <= duration <= MAX_PUNISHMENT_SECONDS:
            raise ApiError(400, "invalid_duration")

        role = None
        match punishment:
            case PunishmentType.Timeout:
                if not 1 <= duration <= HONEYPOT_MAX_TIMEOUT:
                    raise ApiError(400, "invalid_timeout")
            case PunishmentType.Role:
                raw_role = body.get("role_id")
                if raw_role is None or raw_role == "":
                    raise ApiError(400, "role_required")
                role = guild.get_role(_parse_id(raw_role, code="invalid_role"))
                if role is None or role.is_default() or role.managed:
                    raise ApiError(400, "invalid_role")

        return punishment, duration, role

    async def put_honeypot(self, request: web.Request) -> web.Response:
        guild, member, _ = await self.context(request, "honeypot")
        body = await _read_json(request)
        cog = self.honeypot_cog()

        channel = _pick_channel(guild, body.get("channel_id"), {"text"})

        if channel is None:
            # No channel means "switch the honeypot off for this server".
            await cog.remove_honeypot_channel(guild.id)
            details = "—"
        else:
            punishment, duration, role = self._clean_punishment(guild, body)

            if not await cog.configure_honeypot(guild.id, channel, punishment, duration, role.id if role else 0):
                raise ApiError(409, "cant_send")

            kind = i18n.t(f"honeypot_cog.punishment_types.{int(punishment):02d}", locale=guild.id)
            parts = [kind]
            if role:
                parts.append(role.mention)
            if duration:
                parts.append(_compact_duration(duration))
            details = f"🍯 {channel.mention}\n⚖️ " + " · ".join(parts)

        await self.audit(guild, member, "honeypot", details)
        return web.json_response(_serialize_honeypot(guild, cog))

    async def put_warns(self, request: web.Request) -> web.Response:
        """Body: {"final_mode": "reset" | "keep" | "repeat", "levels": [...]}"""
        guild, member, _ = await self.context(request, "warns")
        if self.bot.get_cog("WarnsCog") is None:
            raise ApiError(503, "warns_unavailable")
        body = await _read_json(request)

        mode, raw_levels = body.get("final_mode"), body.get("levels")
        if mode not in warn_punishments.FINAL_MODES or not isinstance(raw_levels, list):
            raise ApiError(400, "invalid_body")
        if len(raw_levels) > warn_punishments.MAX_LEVELS:
            raise ApiError(400, "too_many_warn_levels")

        saved = warn_punishments.get_levels(guild.id)
        levels: dict[int, dict] = {}
        for raw in raw_levels:
            if not isinstance(raw, dict):
                raise ApiError(400, "invalid_body")
            count = _whole(raw.get("count"), warn_punishments.MAX_WARNS_COUNT, "invalid_warn_count", minimum=1)
            if count in levels:
                raise ApiError(400, "duplicate_warn_count")
            levels[count] = _clean_warn_level(guild, member, raw, saved.get(count, {}))

        levels = dict(sorted(levels.items()))
        warn_punishments.replace_all(guild.id, levels, mode)

        lines = [
            f"**{count}** → " + (" · ".join(warn_punishments.describe(actions, guild.id).values()) or "—")
            for count, actions in levels.items()
        ]
        final = i18n.t(f"settings_cog.warns.modes.{mode}.name", locale=guild.id)
        await self.audit(guild, member, "warns", "\n".join(lines + [final]))
        return web.json_response(_serialize_warns(self.bot, guild))

    async def put_sticky_roles(self, request: web.Request) -> web.Response:
        guild, member, _ = await self.context(request, "sticky_roles")
        body = await _read_json(request)
        cog = self.sticky_roles_cog()

        enabled = body.get("enabled")
        raw_roles = body.get("role_ids", [])
        mode = body.get("mode")
        raw_excluded = body.get("excluded_role_ids")

        if not isinstance(enabled, bool) or not isinstance(raw_roles, list) or len(raw_roles) > MAX_STICKY_ROLES:
            raise ApiError(400, "invalid_body")
        if mode and mode not in ("include", "exclude"):
            raise ApiError(400, "invalid_body")
        if raw_excluded and (not isinstance(raw_excluded, list) or len(raw_excluded) > MAX_STICKY_ROLES):
            raise ApiError(400, "invalid_body")

        role_ids: list[int] = []
        for raw in raw_roles:
            role = guild.get_role(_parse_id(raw, code="invalid_role"))
            # Same rules as the /sticky_roles panel: never @everyone, integration roles or roles above the bot.
            # A role that is already listed may be kept even if it became unassignable since.
            keep = role is not None and role.id in cog.get_roles(guild.id, "include")
            if role is None or role.is_default() or role.managed or not (keep or _can_assign(guild, role)):
                raise ApiError(400, "invalid_role")
            if role.id not in role_ids:
                role_ids.append(role.id)

        excluded_ids: list[int] | None = None
        if raw_excluded is not None:
            excluded_ids = []
            for raw in raw_excluded:
                role = guild.get_role(_parse_id(raw, code="invalid_role"))
                if role is None or role.is_default() or role.managed:
                    raise ApiError(400, "invalid_role")
                if role.id not in excluded_ids:
                    excluded_ids.append(role.id)

        cog.configure(guild.id, enabled, role_ids, mode=mode, excluded_ids=excluded_ids)

        active = cog.get_mode(guild.id)
        active_ids = cog.get_roles(guild.id, active)
        details = ("✅ " if enabled else "⛔ ") + ("🚫 " if active == "exclude" else "") + (
            " ".join(f"<@&{role_id}>" for role_id in active_ids) if active_ids else "—"
        )
        await self.audit(guild, member, "sticky_roles", details)
        return web.json_response(_serialize_sticky_roles(guild, cog))

    async def put_personalization(self, request: web.Request) -> web.Response:
        """Sets the bot's avatar or banner on the server. multipart/form-data with the file in `image`."""
        guild, member, _ = await self.context(request, "personalization")
        cog = self.personalization_cog()

        field = request.match_info["field"]
        if field not in PERSONALIZATION_FIELDS:
            raise ApiError(404, "invalid_field")

        async def load() -> bytes:
            # Called by the cog only after its rate limits passed: a limited member uploads nothing.
            return await _read_upload(request, max_bytes=PERSONALIZATION_MAX_FILE_SIZE)

        try:
            await cog.set_image(guild, member, field, load, source=SOURCE_DASHBOARD)
        except PersonalizationError as error:
            raise _personalization_api_error(error) from None

        return web.json_response(cog.serialize(guild, member.id))

    async def reset_personalization(self, request: web.Request) -> web.Response:
        """Removes the per-server avatar and/or banner. JSON: {"target": "avatar" | "banner" | "all"}."""
        guild, member, _ = await self.context(request, "personalization")
        cog = self.personalization_cog()

        target = (await _read_json(request)).get("target", "all")
        if target not in PERSONALIZATION_RESET_TARGETS:
            raise ApiError(400, "invalid_target")

        try:
            await cog.reset(guild, member, target, source=SOURCE_DASHBOARD)
        except PersonalizationError as error:
            raise _personalization_api_error(error) from None

        return web.json_response(cog.serialize(guild, member.id))

    async def put_language(self, request: web.Request) -> web.Response:
        guild, member, _ = await self.context(request, "language")
        locale = (await _read_json(request)).get("locale")

        if not isinstance(locale, str) or locale not in i18n.available_locales():
            raise ApiError(400, "invalid_locale")

        set_localization(guild.id, locale)

        await self.audit(guild, member, "language", i18n.get_locale_display_name(locale))
        return web.json_response(_serialize_language(guild))

    async def patch_permissions(self, request: web.Request) -> web.Response:
        guild, member, _ = await self.context(request, "permissions")
        body = await _read_json(request)

        changes = body.get("changes")
        if not isinstance(changes, list) or not changes:
            raise ApiError(400, "invalid_changes")
        if len(changes) > MAX_PERMISSION_CHANGES:
            raise ApiError(400, "too_many_changes")

        planned = []  # (scope, check type, target id, mask, display text)
        seen = set()

        for change in changes:
            if not isinstance(change, dict):
                raise ApiError(400, "invalid_changes")

            scope = change.get("scope")
            if scope not in SCOPES:
                raise ApiError(400, "invalid_scope")

            mask = change.get("mask")
            if isinstance(mask, bool) or not isinstance(mask, int) or mask < 0 or mask & ~ALLOWED_MASK:
                raise ApiError(400, "invalid_mask")

            if scope == "guild":
                target_id, label = guild.id, f"**{guild.name}**"
            else:
                target_id = _parse_id(change.get("id"), code="invalid_target")
                label = None

                if scope == "role":
                    role = guild.get_role(target_id)
                    if target_id == guild.id or (role is None and mask):
                        raise ApiError(400, "invalid_target")
                    label = role.mention if role else f"`{target_id}`"

                elif scope == "channel":
                    channel = guild.get_channel(target_id)
                    if mask and (channel is None or _channel_kind(channel) in (None, "category")):
                        raise ApiError(400, "invalid_target")
                    label = channel.mention if channel else f"`{target_id}`"

                else:  # user
                    if mask and await _get_member(guild, target_id) is None:
                        raise ApiError(400, "unknown_user")
                    label = f"<@{target_id}>"

            if (scope, target_id) in seen:
                raise ApiError(400, "duplicate_target")
            seen.add((scope, target_id))
            planned.append((scope, SCOPES[scope], target_id, mask, label))

        try:
            for _scope, check_type, target_id, mask, _label in planned:
                if mask:
                    permissions.set_permissions(guild.id, check_type, target_id, Permission(mask))
                else:
                    permissions.clear_permissions(guild.id, check_type, target_id)
        except Exception:
            permissions.load_permissions()  # drop half-applied changes: memory must match the database
            raise

        lines = []
        for scope, _check_type, _target_id, mask, label in planned:
            names = describe_permissions(guild.id, Permission(mask)) if mask else []
            lines.append(f"{SCOPE_EMOJI[scope]} {label}: {', '.join(names) if names else '—'}")
        await self.audit(guild, member, "permissions", "\n".join(lines))

        return web.json_response(_serialize_permissions(guild))

    async def search_members(self, request: web.Request) -> web.Response:
        guild, _member, sections = await self.context(request, None)
        if not sections & {"permissions", "levels"}:  # the pickers of both sections search members
            raise ApiError(403, "forbidden")
        query = request.query.get("q", "").strip()
        found = []

        if query.isdigit() and len(query) >= 15:
            candidate = await _get_member(guild, _parse_id(query, code="invalid_id"))
            found = [candidate] if candidate else []
        elif len(query) >= 2:
            needle = query.lower()
            for candidate in guild.members:
                names = (candidate.display_name, candidate.name, getattr(candidate, "global_name", None))
                if any(name and needle in name.lower() for name in names):
                    found.append(candidate)
                    if len(found) >= MEMBER_SEARCH_LIMIT:
                        break

        return web.json_response({"members": [_serialize_member(item) for item in found]})

    # -- levels

    @staticmethod
    def _pick_role(guild, raw):
        """A role from a request body: None for "no role", ApiError if it does not exist."""
        if raw is None or raw == "":
            return None
        role = guild.get_role(_parse_id(raw, code="invalid_role"))
        if role is None:
            raise ApiError(400, "invalid_role")
        return role

    @staticmethod
    def _reward_goal(body: dict) -> tuple[str, int]:
        kind, threshold = body.get("kind"), body.get("threshold")
        if kind not in LEVELS_REWARD_KINDS or isinstance(threshold, bool) or not isinstance(threshold, int):
            raise ApiError(400, "invalid_body")
        return kind, threshold

    async def _levels_member(self, guild, raw_id):
        member = await _get_member(guild, _parse_id(raw_id, code="invalid_id"))
        if member is None:
            raise ApiError(404, "unknown_user")
        return member

    async def put_levels(self, request: web.Request) -> web.Response:
        """Saves all level system settings at once: switches, XP amounts, formula and both blacklists."""
        guild, member, _ = await self.context(request, "levels")
        cog = self.levels_cog()

        try:
            await cog.apply_settings(guild, await _read_json(request))
        except LevelsError as error:
            raise _levels_api_error(error) from None
        except FormulaError as error:
            raise _formula_api_error(error) from None

        data = cog.serialize(guild)
        on = lambda flag: "✅" if flag else "⛔"  # noqa: E731
        lines = [
            f"{on(data['enabled'])} ⚙️  {on(data['text_enabled'])} 💬  {on(data['voice_enabled'])} 🔊",
            f"💬 {data['message_xp']} XP · 🔊 {data['voice_xp']} XP",
            "📐 `" + data["formula"].replace("`", "'") + "`",
            "🚫 " + (" ".join([f"<@&{i}>" for i in data["blacklist_roles"]] + [f"<#{i}>" for i in data["blacklist_channels"]]) or "—"),
        ]
        await self.audit(guild, member, "levels", "\n".join(lines))
        return web.json_response(data)

    async def put_levels_card(self, request: web.Request) -> web.Response:
        """Sets the level card background. multipart/form-data with the file in `image`."""
        guild, member, _ = await self.context(request, "levels")
        cog = self.levels_cog()

        async def load() -> bytes:
            return await _read_upload(request, max_bytes=PERSONALIZATION_MAX_FILE_SIZE)

        try:
            await cog.set_card(guild, member, load, source=SOURCE_DASHBOARD)
        except LevelsError as error:
            raise _levels_api_error(error) from None

        await self.audit(guild, member, "levels", i18n.t("levels_cog.card_set", locale=guild.id))
        return web.json_response(cog.serialize(guild))

    async def reset_levels_card(self, request: web.Request) -> web.Response:
        guild, member, _ = await self.context(request, "levels")
        cog = self.levels_cog()
        try:
            removed = await cog.reset_card(guild, member, source=SOURCE_DASHBOARD)
        except LevelsError as error:
            raise _levels_api_error(error) from None
        if removed:
            await self.audit(guild, member, "levels", i18n.t("levels_cog.card_reset", locale=guild.id))
        return web.json_response(cog.serialize(guild))

    async def post_levels_formula(self, request: web.Request) -> web.Response:
        """Checks a formula without saving it and shows what it does (for the live preview)."""
        await self.context(request, "levels")
        expression = (await _read_json(request)).get("formula")
        if not isinstance(expression, str):
            raise ApiError(400, "invalid_body")

        try:
            return web.json_response(await self.levels_cog().preview_formula(expression))
        except FormulaError as error:
            raise _formula_api_error(error) from None

    async def put_level_reward(self, request: web.Request) -> web.Response:
        guild, member, _ = await self.context(request, "levels")
        body = await _read_json(request)
        cog = self.levels_cog()

        kind, threshold = self._reward_goal(body)
        add_role = self._pick_role(guild, body.get("add_role_id"))
        remove_role = self._pick_role(guild, body.get("remove_role_id"))

        try:
            await cog.put_reward(guild, kind, threshold, add_role, remove_role)
        except LevelsError as error:
            raise _levels_api_error(error) from None

        await self.audit(
            guild, member, "levels",
            f"🎁 {cog.describe_goal(kind, threshold, guild.id)}\n➕ {add_role.mention if add_role else '—'}  ➖ {remove_role.mention if remove_role else '—'}",
        )
        return web.json_response({"rewards": cog.serialize(guild)["rewards"]})

    async def delete_level_reward(self, request: web.Request) -> web.Response:
        guild, member, _ = await self.context(request, "levels")
        cog = self.levels_cog()
        kind, threshold = self._reward_goal(await _read_json(request))

        try:
            await cog.remove_reward(guild.id, kind, threshold)
        except LevelsError as error:
            raise _levels_api_error(error) from None

        await self.audit(guild, member, "levels", f"🗑️ {cog.describe_goal(kind, threshold, guild.id)}")
        return web.json_response({"rewards": cog.serialize(guild)["rewards"]})

    async def get_levels_leaderboard(self, request: web.Request) -> web.Response:
        guild, _member, _ = await self.context(request, "levels")
        cog = self.levels_cog()

        sort = request.query.get("sort", "level")
        if sort not in ("level", "voice"):
            raise ApiError(400, "invalid_body")
        try:
            page = int(request.query.get("page", "1")) - 1
        except ValueError:
            raise ApiError(400, "invalid_body") from None

        rows, total, pages = await cog.leaderboard_page(guild.id, sort, page)
        page = min(max(page, 0), pages - 1)

        entries = []
        for place, (user_id, xp, voice_minutes) in enumerate(rows, start=page * LEVELS_PAGE_SIZE + 1):
            holder = guild.get_member(user_id) or self.bot.get_user(user_id)  # cache only: no REST call per row
            entries.append({
                "place": place,
                "id": str(user_id),
                "name": getattr(holder, "display_name", None) or getattr(holder, "name", None),
                "username": getattr(holder, "name", None),
                "avatar": _asset_url(holder.display_avatar) if holder else None,
                "level": cog.member_stats(guild.id, xp, None, voice_minutes)["level"],
                "xp": xp,
                "voice_minutes": voice_minutes,
            })

        return web.json_response({"sort": sort, "page": page + 1, "pages": pages, "total": total, "entries": entries})

    async def get_level_member(self, request: web.Request) -> web.Response:
        guild, _member, _ = await self.context(request, "levels")
        target = await self._levels_member(guild, request.query.get("user_id"))
        stats = await self.levels_cog().stats_of(guild.id, target.id)
        return web.json_response({"member": _serialize_member(target), "stats": stats})

    async def post_level_member(self, request: web.Request) -> web.Response:
        """Sets a member's level, or their XP inside the current level (/levels config -> members)."""
        guild, member, _ = await self.context(request, "levels")
        body = await _read_json(request)
        cog = self.levels_cog()

        action, value = body.get("action"), body.get("value")
        if action not in ("level", "xp") or isinstance(value, bool) or not isinstance(value, int):
            raise ApiError(400, "invalid_body")
        target = await self._levels_member(guild, body.get("user_id"))

        try:
            if action == "level":
                stats = await cog.set_member_level(guild.id, target, value)
            else:
                stats = await cog.set_member_xp(guild.id, target, value)
        except LevelsError as error:
            raise _levels_api_error(error) from None

        await self.audit(
            guild, member, "levels",
            f"🛠️ {target.mention}: 🏆 {stats['level']} · {stats['xp_in_level']} / {stats['xp_needed']} XP",
        )
        return web.json_response({"member": _serialize_member(target), "stats": stats})

    # -- triggers

    @staticmethod
    def _clean_pattern(raw) -> str:
        if not isinstance(raw, str):
            raise ApiError(400, "empty_pattern")
        pattern = raw.strip()
        if not pattern:
            raise ApiError(400, "empty_pattern")
        if len(pattern) > MAX_PATTERN_LENGTH:
            raise ApiError(400, "pattern_too_long")
        try:
            re.compile(pattern, re.IGNORECASE)  # the bot matches with re.IGNORECASE
        except re.error as error:
            raise ApiError(400, "invalid_regex", str(error)) from None
        return pattern

    @staticmethod
    def _clean_responses(raw) -> list[str]:
        if not isinstance(raw, list) or not raw:
            raise ApiError(400, "no_responses")
        if len(raw) > MAX_RESPONSES_PER_TRIGGER:
            raise ApiError(400, "too_many_responses")

        cleaned: list[str] = []
        for item in raw:
            if not isinstance(item, str) or not item.strip():
                raise ApiError(400, "empty_response")
            text = item.strip()
            if len(text) > MAX_RESPONSE_LENGTH:
                raise ApiError(400, "response_too_long")
            if text in cleaned:
                raise ApiError(400, "duplicate_response")
            cleaned.append(text)
        return cleaned

    @staticmethod
    def _find_key(guild_triggers: dict, pattern: str) -> str | None:
        lowered = pattern.lower()
        return next((key for key in guild_triggers if key.lower() == lowered), None)

    @staticmethod
    def _save_triggers(cog) -> None:
        try:
            save_triggers(cog.triggers)
        except Exception:
            cog.reload_triggers_from_disk()  # drop the unsaved change: memory must match the database
            raise

    async def create_trigger(self, request: web.Request) -> web.Response:
        guild, member, _ = await self.context(request, "triggers")
        body = await _read_json(request)
        cog = self.triggers_cog()

        pattern = self._clean_pattern(body.get("pattern"))
        responses = self._clean_responses(body.get("responses"))

        guild_triggers = cog.get_guild_triggers(guild.id)
        if self._find_key(guild_triggers, pattern) is not None:
            raise ApiError(409, "trigger_exists")
        if len(guild_triggers) >= MAX_TRIGGERS_PER_GUILD:
            raise ApiError(400, "too_many_triggers")

        guild_triggers[pattern] = responses
        self._save_triggers(cog)

        await self.audit(guild, member, "triggers", "➕ `" + pattern.replace("`", "'") + "`")
        return web.json_response({"triggers": _serialize_triggers(cog, guild.id)})

    async def update_trigger(self, request: web.Request) -> web.Response:
        guild, member, _ = await self.context(request, "triggers")
        body = await _read_json(request)
        cog = self.triggers_cog()

        guild_triggers = cog.get_guild_triggers(guild.id)
        old_pattern = body.get("pattern")
        key = self._find_key(guild_triggers, old_pattern) if isinstance(old_pattern, str) else None
        if key is None:
            raise ApiError(404, "trigger_not_found")

        new_pattern = key
        if body.get("new_pattern") is not None:
            new_pattern = self._clean_pattern(body.get("new_pattern"))
            clash = self._find_key(guild_triggers, new_pattern)
            if clash is not None and clash != key:
                raise ApiError(409, "trigger_exists")

        responses = self._clean_responses(body.get("responses"))

        # Rebuild the dict so the trigger keeps its position (/trigger addresses triggers by position).
        cog.triggers[guild.id] = {
            (new_pattern if existing == key else existing): (responses if existing == key else existing_responses)
            for existing, existing_responses in guild_triggers.items()
        }
        self._save_triggers(cog)

        await self.audit(guild, member, "triggers", "✏️ `" + new_pattern.replace("`", "'") + "`")
        return web.json_response({"triggers": _serialize_triggers(cog, guild.id)})

    async def delete_trigger(self, request: web.Request) -> web.Response:
        guild, member, _ = await self.context(request, "triggers")
        body = await _read_json(request)
        cog = self.triggers_cog()

        guild_triggers = cog.get_guild_triggers(guild.id)
        pattern = body.get("pattern")
        key = self._find_key(guild_triggers, pattern) if isinstance(pattern, str) else None
        if key is None:
            raise ApiError(404, "trigger_not_found")

        del guild_triggers[key]
        self._save_triggers(cog)

        await self.audit(guild, member, "triggers", "🗑️ `" + key.replace("`", "'") + "`")
        return web.json_response({"triggers": _serialize_triggers(cog, guild.id)})


def build_app(bot: commands.Bot, token: str | None = None) -> web.Application:
    secret = (token if token is not None else API_TOKEN).encode()

    @web.middleware
    async def errors(request: web.Request, handler):
        try:
            return await handler(request)
        except ApiError as error:
            payload = {"error": error.code}
            if error.detail:
                payload["detail"] = error.detail
            if error.params:
                payload["params"] = error.params
            return web.json_response(payload, status=error.status)
        except web.HTTPRequestEntityTooLarge:
            return web.json_response({"error": "payload_too_large"}, status=413)
        except web.HTTPException as error:
            return web.json_response({"error": "http_error", "detail": error.reason}, status=error.status)
        except Exception as error:  # noqa: BLE001
            print(f"[dashboard_api] {request.method} {request.path} failed: {error!r}")
            return web.json_response({"error": "internal"}, status=500)

    @web.middleware
    async def auth(request: web.Request, handler):
        scheme, _, supplied = request.headers.get("Authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not hmac.compare_digest(supplied.strip().encode(), secret):
            raise ApiError(401, "unauthorized")
        return await handler(request)

    api = DashboardApi(bot)
    app = web.Application(middlewares=[errors, auth], client_max_size=MAX_BODY_BYTES)
    app.add_routes([
        web.get("/v1/ping", api.ping),
        web.post("/v1/access", api.access),
        web.get("/v1/guilds/{guild_id}", api.snapshot),
        web.put("/v1/guilds/{guild_id}/log-channel", api.put_log_channel),
        web.put("/v1/guilds/{guild_id}/log-categories", api.put_log_categories),
        web.put("/v1/guilds/{guild_id}/birthday-channel", api.put_birthday_channel),
        web.put("/v1/guilds/{guild_id}/temp-voice", api.put_temp_voice),
        web.put("/v1/guilds/{guild_id}/honeypot", api.put_honeypot),
        web.put("/v1/guilds/{guild_id}/warns", api.put_warns),
        web.put("/v1/guilds/{guild_id}/sticky-roles", api.put_sticky_roles),
        web.put("/v1/guilds/{guild_id}/levels", api.put_levels),
        web.put("/v1/guilds/{guild_id}/levels/card", api.put_levels_card),
        web.post("/v1/guilds/{guild_id}/levels/card-reset", api.reset_levels_card),
        web.post("/v1/guilds/{guild_id}/levels/formula", api.post_levels_formula),
        web.put("/v1/guilds/{guild_id}/levels/rewards", api.put_level_reward),
        web.post("/v1/guilds/{guild_id}/levels/rewards/delete", api.delete_level_reward),
        web.get("/v1/guilds/{guild_id}/levels/leaderboard", api.get_levels_leaderboard),
        web.get("/v1/guilds/{guild_id}/levels/member", api.get_level_member),
        web.post("/v1/guilds/{guild_id}/levels/member", api.post_level_member),
        web.put("/v1/guilds/{guild_id}/personalization/{field}", api.put_personalization),
        web.post("/v1/guilds/{guild_id}/personalization-reset", api.reset_personalization),
        web.put("/v1/guilds/{guild_id}/language", api.put_language),
        web.patch("/v1/guilds/{guild_id}/permissions", api.patch_permissions),
        web.get("/v1/guilds/{guild_id}/members", api.search_members),
        web.post("/v1/guilds/{guild_id}/triggers", api.create_trigger),
        web.put("/v1/guilds/{guild_id}/triggers", api.update_trigger),
        web.post("/v1/guilds/{guild_id}/triggers/delete", api.delete_trigger),
    ])
    return app


class DashboardApiCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._runner: web.AppRunner | None = None

    @commands.Cog.listener()
    async def on_ready(self):
        if self._runner is not None:  # on_ready fires again after every reconnect
            return

        try:
            runner = web.AppRunner(build_app(self.bot))
            await runner.setup()
            await web.TCPSite(runner, API_HOST, API_PORT).start()
        except OSError as error:
            print(f"❌ Dashboard API could not listen on {API_HOST}:{API_PORT}: {error}")
            return

        self._runner = runner
        print(f"✅ Dashboard API listening on http://{API_HOST}:{API_PORT}")

    def cog_unload(self):
        if self._runner is not None:
            asyncio.ensure_future(self._runner.cleanup())
            self._runner = None


def setup(bot: commands.Bot):
    if len(API_TOKEN) < MIN_TOKEN_LENGTH:
        print(f"ℹ️ Dashboard API is off: set DASHBOARD_API_TOKEN ({MIN_TOKEN_LENGTH}+ characters) in config/.env to enable it.")
        return

    bot.add_cog(DashboardApiCog(bot))
