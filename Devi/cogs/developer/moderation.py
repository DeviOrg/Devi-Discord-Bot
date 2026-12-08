from __future__ import annotations

import threading

from db import db_cursor

SCOPES = ("guild", "user")
FEATURES = ("card", "personalization", "ai")
MAX_REASON_LENGTH = 300

_lock = threading.Lock()
_blocks: dict[tuple[str, int, str], str] | None = None  # (scope, target_id, feature) -> reason


def load_blocks() -> None:
    global _blocks
    with db_cursor() as cur:
        cur.execute("SELECT scope, target_id, feature, reason FROM moderation_blocks")
        rows = cur.fetchall()
    _blocks = {(row[0], int(row[1]), row[2]): row[3] or "" for row in rows}


def _cache() -> dict[tuple[str, int, str], str]:
    if _blocks is None:
        with _lock:
            if _blocks is None:
                load_blocks()
    return _blocks


def blocked_scope(feature: str, guild_id: int, user_id: int) -> str | None:
    """Returns "user" or "guild" if the change is forbidden, otherwise None."""
    blocks = _cache()
    if ("user", user_id, feature) in blocks:
        return "user"
    if ("guild", guild_id, feature) in blocks:
        return "guild"
    return None


def add_block(scope: str, target_id: int, features: tuple[str, ...], reason: str, developer_id: int) -> None:
    cache = _cache()
    with db_cursor(commit=True) as cur:
        for feature in features:
            cur.execute(
                "INSERT INTO moderation_blocks (scope, target_id, feature, reason, created_by) "
                "VALUES (%s, %s, %s, %s, %s) "
                "ON CONFLICT (scope, target_id, feature) DO UPDATE "
                "SET reason = EXCLUDED.reason, created_by = EXCLUDED.created_by, created_at = now()",
                (scope, target_id, feature, reason, developer_id),
            )
    for feature in features:
        cache[(scope, target_id, feature)] = reason


def remove_block(scope: str, target_id: int, features: tuple[str, ...]) -> int:
    cache = _cache()
    with db_cursor(commit=True) as cur:
        for feature in features:
            cur.execute(
                "DELETE FROM moderation_blocks WHERE scope = %s AND target_id = %s AND feature = %s",
                (scope, target_id, feature),
            )
    return sum(cache.pop((scope, target_id, feature), None) is not None for feature in features)


def list_blocks() -> list[tuple[str, int, str, str]]:
    return sorted((scope, target, feature, reason) for (scope, target, feature), reason in _cache().items())
