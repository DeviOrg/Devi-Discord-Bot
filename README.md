# Devi

A multifunctional Discord bot built on [disnake](https://github.com/DisnakeDev/disnake), providing moderation, automation, an AI assistant, voice features, giveaways and a flexible permission system. It has own [site](https://github.com/security-camera/Devi-Site) with dashboard.

## Table of Contents

- [Features](#features)
- [Configuration](#configuration)
- [Permission System](#-permission-system)
- [i18n System](#i18n-system)
- [Data Persistence](#-work-with-data-saveload)
- [Parsing & Encryption](#-data-parsing-and-encryption)
- [APIs integration](#-other-apis-integration)
- [Cogs details](#cogs-details)
- [Project Structure](#-project-structure)

## Features

|    |                                                                                                                                     |
|----|-------------------------------------------------------------------------------------------------------------------------------------|
| 📣 | User and role mentions                                                                                                              |
| 💬 | Auto-reply system (triggers)                                                                                                        |
| ⚠️ | Warning system (Warns)                                                                                                              |
| 🎭 | Temporary roles and bans                                                                                                            |
| 🔊 | Voice commands, music and TTS                                                                                                       |
| 🔐 | Flexible custom permission system                                                                                                   |
| 📝 | Action logging with 17 switchable categories                                                                                        |
| 🎲 | Fun commands                                                                                                                        |
| 🎉 | Giveaway system                                                                                                                     |
| 🎂 | Birthday tracking                                                                                                                   |
| 💬 | AI assistant powered by ProxyAPI, DeepSeek or Qwen                                                                                  |
| 🛡 | Honeypot channels                                                                                                                   |
| 🎭 | Sticky roles (roles survive leaving and rejoining)                                                                                  |
| 🏆 | Levels: XP for messages and voice, voice activity tracking, role rewards (by level or voice time), leaderboard, gradient level card |

## Configuration

The bot is configured via `config/.env`. Two parallel sets of values are supported — production and test — selected at startup by `TEST_ENABLED`.

| Variable                                                     | Description                                                                                                                     |
|--------------------------------------------------------------|---------------------------------------------------------------------------------------------------------------------------------|
| `TEST_ENABLED`                                               | Set to `1`/`true` to run the bot in test mode (uses the `*_TEST` variables below). Defaults to production mode.                 |
| `BOT_TOKEN` / `BOT_TOKEN_TEST`                               | Discord bot token, from the [Discord Developer Portal](https://discord.com/developers/applications).                            |
| `TECHNICAL_SUPPORT_SERVER` / `TECHNICAL_SUPPORT_SERVER_TEST` | Guild ID used for support-related features.                                                                                     |
| `AI_SIGNAL_CHANNEL` / `AI_SIGNAL_CHANNEL_TEST`               | Channel ID the AI cog uses for status/signal messages.                                                                          |
| `TEST_SERVER`                                                | Guild ID used to register commands instantly while developing (guild-scoped commands sync immediately, unlike global commands). |
| `DATABASE_URL`                                               | URL to PostgreSQL DB.                                                                                                           |
| `ENCRYPTION_KEY`                                             | Key for [encryption](#-data-parsing-and-encryption).                                                                            |
| `TOP_GG_TOKEN`                                               | [Top.gg API token](#topgg-api-apis_integrationtopggpy).                                                                         |
| `DASHBOARD_API_TOKEN`                                        | Shared secret of the [dashboard API](#-dashboard-api-cogsdashboard_apipy) (24+ characters). Empty — the API is off.             |
| `DASHBOARD_API_HOST` / `DASHBOARD_API_PORT`                  | Address the dashboard API listens on. Default `127.0.0.1:8765`.                                                                 |
| `AI_PROVIDER`                                                | `proxyapi` (default), `deepseek` or `qwen`. See [AI](#-ai-cogsai).                                                              |
| `AI_API_KEY`                                                 | The single API key shared by all servers and users. All other `AI_*` settings are optional, see [AI](#-ai-cogsai).              |
| `HEARTBEAT_BOT_BETTERSTACK_KEY`                              | [Better Stack heartbeat key](#better-stack-apis_integrationbetterstackpy) for the Discord bot.                                  |
| `HEARTBEAT_API_BETTERSTACK_KEY`                              | [Better Stack heartbeat key](#better-stack-apis_integrationbetterstackpy) for the Dashboard API.                                |
| `HEARTBEAT_AI_BETTERSTACK_KEY`                               | [Better Stack heartbeat key](#better-stack-apis_integrationbetterstackpy) for the AI provider.                                  |

> ⚠️ `TEST_ENABLED` is read as a raw string and compared case-insensitively against `1`/`true`/`yes`/`on`. Any other non-empty value (including the literal string `"False"`) is treated as **disabled** — double-check this variable if the bot boots in the wrong mode.

## 🔐 Permission System

The bot uses its own custom permission system, independent of Discord's native role permissions.

### Available permissions

| Permission                             | Description                                                                                                          |
|----------------------------------------|----------------------------------------------------------------------------------------------------------------------|
| `ManageMention`                        | Manage mention commands                                                                                              |
| `MentionBlackList`                     | Blacklisted from using mention commands                                                                              |
| `AiBlackList`                          | Blacklisted from using AI commands                                                                                   |
| `ManageTriggers`                       | Manage auto-replies (triggers)                                                                                       |
| `TTS`                                  | Use text-to-speech                                                                                                   |
| `Send`                                 | Send messages in servers and DMs on behalf of the bot                                                                |
| `Giveaways`                            | Manage giveaways                                                                                                     |
| `Warnings`                             | Manage warnings                                                                                                      |
| `ManageStickyRoles`                    | Configure sticky roles                                                                                               |
| `ManageBotPersonalization`             | Change the bot's avatar and banner on the server                                                                     |
| `ManageLevelSystem`                    | Configure the level system, rewards and member levels                                                                |
| `Admin` (and `SpecialAdminPermission`) | Administrative permission set — grants all permissions except blacklist permissions                                  |
| `Developer`                            | Developer permission set. Does **not** include `Admin`. Cannot be granted via command — hardcoded by Discord user ID |

### Permission scopes

| Type      | Description                                                                                                          |
|-----------|----------------------------------------------------------------------------------------------------------------------|
| `User`    | Assigned to a specific user (`user_id`) — personal to that user within the guild                                     |
| `Role`    | Assigned to a role (`role_id`) — applies to all members holding that role                                            |
| `Channel` | Assigned to a channel (`channel_id`) — applies to actions performed in that channel, regardless of who performs them |
| `Guild`   | Assigned to the entire guild (`guild_id`) — the base level, applying to all members by default                       |

### Management functions

#### `save()`
Saves permissions to DB.

#### `load()`
Loads permissions from DB.

#### `get_permissions(guild_id: int, object_type: PermissionCheckType, id: int)`
Returns the permissions of object `id` (of type `object_type`) on guild `guild_id`.

#### `set_permissions(guild_id: int, object_type: PermissionCheckType, id: int, permissions: Permission)`
Sets the permissions of object `id` (of type `object_type`) on guild `guild_id` to `permissions`.

#### `grant_permissions(guild_id: int, object_type: PermissionCheckType, id: int, permission: Permission)`
Grants `permission` to an object of type `object_type` with the given `id` on guild `guild_id`.

#### `revoke_permissions(guild_id: int, object_type: PermissionCheckType, id: int, permission: Permission)`
Revokes `permission` from an object of type `object_type` with the given `id` on guild `guild_id`.

#### `has_permissions(member: disnake.Member, channel: disnake.abc.GuildChannel, permission: Permission, check_type: PermissionCheckType = PermissionCheckType.NONE)`
Returns `True` if `member` has `permission` in `channel`, evaluated with the given `check_type`.

#### `clear_permissions(guild_id: int, object_type: PermissionCheckType, id: int)`
Clears all permissions of object `id` (of type `object_type`) on guild `guild_id`.

#### `validate_permissions(inter, permissions, member=None, channel=None)`

```python
def validate_permissions(
    inter: disnake.ApplicationCommandInteraction,
    permissions: list[dict[Permission | disnake.Permissions | int | flag_value[disnake.Permissions], bool | tuple[bool, PermissionCheckType]]]
                | dict[Permission | disnake.Permissions | int | flag_value[disnake.Permissions], bool | tuple[bool, PermissionCheckType]],
    member: disnake.Member | None = None,
    channel: disnake.abc.GuildChannel | None = None,
)
```

Checks a list of permissions (of **any** type) and returns an error message if `member` doesn't satisfy them.

**Example** — command proceeds only if the user can use AI and either has `TTS` or the `administrator` permission:

```python
if not await validate_permissions(inter, [
    {Permission.AiBlackList: False, Permission.TTS: True},
    {Permission.AiBlackList: False, disnake.Permissions(administrator=True): True},
]):
    return None

# command code...
```

> See `permissions.py` for the full documentation of this function.

#### `@require_permissions(permissions, *, member: str | None = None, channel: str | None = None)`
Method proceeds only if `validate_permissions(inter, permissions, member, channel)` is `true`

---

## i18n System

Bot string localization system.

Each language is stored as a separate JSON file under `locales/`:

```
locales/
    ru.json
    en-US.json
    ...
```

The file name (without `.json`) is the disnake locale code (`ru`, `en-US`, …).

The file format is an arbitrarily nested dictionary of strings:

```json
{
    "_meta": {
        "name": "English"
    },
    "warns": {
        "created": "{member} received a warning (ID {id}).",
        "removed": "Warning ID {id} has been removed."
    }
}
```

The `"_meta"` key is reserved for locale metadata and is never returned as a translatable string.

### Types
LocaleLike (object with locale name) - `disnake.Locale | str`

GuildLike (object with guild id) - `disnake.Guild | disnake.Channel | int`

LocaleObject (object which can contain locale) - `LocaleLike (locale name) | GuildLike (guild locale) | Interaction[ClientT] (inter.locale) | None (DEFAULT_LOCALE)`

### Functions

#### `load_locales()`
(Re)loads all locale files from disk into memory

#### `is_valid_locale(locale: LocaleLike) -> bool`
Returns `true` if locale is existing

#### `available_locales() -> list[str]`
Returns all available locales

#### `get_locale_display_name(locale: LocaleLike, with_flag: bool = True) -> str`
Returns human-readable locale name

#### `t(key, locale) -> str`
Returns translated `key`, where it’s a dot-separated path, e.g. `"warns.created"`.

#### `get_raw(key, locale) -> Any`
Returns raw `key` value

> Localization content itself is not part of the codebase — `locales/*.json` files are created empty (aside from `"_meta"`) and must be filled in with translations separately.

### `discord_i18n.py`

Bridge between `i18n.py` and Discord. Contains reusable `disnake.Localized` templates such as `yes_no_choices()`, `add_remove_check_choices()` and `localization_choices()`.

#### `localized(key: str)`
Creates a `disnake.Localized` object from an i18n key, e.g. `localized("commands.help.description")`.

#### `bool_to_yes_no_str(b, locale: LocaleObject = None, inversed: bool = False) -> str`
Converts any object to localized `yes` or `no`

---

## 📁 Work with Data Save/Load

### Work with JSON (`json_storage.py`)

Safely loads and saves JSON.

#### `save_json_atomic(path, data, **json_kwargs)`
Atomically saves JSON: writes to a temporary file in the same directory, flushes it to disk (`fsync`), then replaces the target file via `os.replace`.

Since `os.replace` is atomic at the OS level, an interrupted write (e.g. `ENOSPC` — "No space left on device") never leaves the target file partially written: either the write fully succeeds and the file is updated, or it fails and the original data is preserved untouched.

```python
save_json_atomic(default_path, {"_meta": {"name": "English", "flag": "🇺🇸"}}, indent=2)
```

#### `load_json_safe(path, default)`
Safely loads JSON. If the file is missing or contains invalid data, returns `default` without modifying anything on disk.

```python
data = load_json_safe(_locale_file_path(locale), None)
```

### Work with the Database (`db.py`)

Devi stores its data in PostgreSQL. Access goes through [psycopg 3](https://www.psycopg.org/psycopg3/) with a connection pool (`psycopg_pool`). The connection string is read from the `DATABASE_URL` environment variable (see [Configuration](#configuration)):

```env
DATABASE_URL=postgresql://botuser:password@localhost:5432/botdb
```

How it works:

- The pool is created lazily on the first query (1 to 10 connections) and is thread-safe.
- Autocommit is off. Changes are saved only when a cursor is opened with `commit=True`.
- Rows are returned as `Row` objects that can be accessed by index and by column name, like `sqlite3.Row`.
- All calls are blocking (synchronous), so keep queries short inside event handlers and commands.

#### `get_dsn() -> str`

Returns the connection string from `DATABASE_URL`

#### `db_cursor(commit: bool = False)`

Context manager that yields a cursor and returns the connection to the pool afterwards. Pass `commit=True` for any operation that writes data.

```python
# Read
with db_cursor() as cur:
    cur.execute("SELECT channel_id FROM log_channels WHERE guild_id = %s", (guild_id,))
    row = cur.fetchone()
    if row:
        channel_id = row["channel_id"]  # same as row[0]

# Write
with db_cursor(commit=True) as cur:
    cur.execute("DELETE FROM log_channels")
    cur.executemany(
        "INSERT INTO log_channels (guild_id, channel_id) VALUES (%s, %s)",
        list(log_channels.items()),
    )
```

#### `Row`

Result row type. It is a `tuple` subclass that also supports access by column name:

```python
row[0]              # by index
row["channel_id"]   # by column name
row.keys()          # list of column names
dict(row)           # {"guild_id": ..., "channel_id": ...}
```

Accessing a column that does not exist raises `IndexError`.

#### `get_connection() -> psycopg.Connection`

Opens a standalone (non-pooled) connection that returns `Row` objects. The caller is responsible for closing it.

#### `close()`

Closes the connection pool. Call it when the bot shuts down. It is safe to call even if the pool was never opened.

---

## 🔒 Data Parsing and Encryption

### Encryption (`crypto_utils.py`)

#### `encrypte(plaintext: str)`
Encrypts a string and returns a text token safe for storage in a `TEXT` column.

#### `decrypte(token: str)`
Decrypts a token produced by `encrypte()`. Raises `ValueError` if the token is corrupted or was encrypted with a different key — including if it isn't a Fernet token at all (e.g. an unencrypted value).

### Duration Parsing (`duration_utils.py`)

#### `parse_duration_seconds(duration_str: str)`
Parses strings like `'10м'`, `'2ч'`, `'7d'`, `'30s'`, `'4w'` into seconds. (supports duration chars from ANY locale by `duration_utils.~~~` code)

#### `parse_timedelta(duration_str: str)`
Parses a duration string into a `timedelta`.

#### `parse_duration(duration_str: str)`
Returns `(expires_at_iso, error)`. `expires_at_iso = None` means "forever".

---

## 🖥️ Other APIs integration

### [top.gg API](https://docs.top.gg/api/v1/introduction) `apis_integration/topgg.py`

#### `is_voted(user: disnake.User | disnake.Member | int) -> bool`
Checks status of user’s vote.

#### `validate_vote(inter: disnake.ApplicationCommandInteraction)`
Returns a message `top_gg_cog.locked_command` if `is_voted` is `false`.

**Example** — command proceeds only if the user is voted

```python
if not await validate_vote(inter):
    return None

# command code...
```

#### `@require_vote`
Method proceeds only if `validate_vote(inter.author)`

#### `vote_value(user: disnake.User | disnake.Member | int, voted, not_voted, locale: LocaleObject = None) -> tuple[object, str]`
Returns `(voted, None)` if `is_voted` is `true`. Returns `(not_voted, top_gg_cog.voting_ad message)` if `is_voted` is `false`.

**Example**

```python
max_count, ad = await vote_value(user, MAX_COUNT_VOTED, MAX_COUNT, locale=locale)
if count > max_count:
    return inter.response.send_message(i18n.t("...", locale=locale) + ad)
```
### [Better Stack](https://betterstack.com/uptime) `apis_integration/betterstack.py`

Monitors Devi's infrastructure using [Better Stack Heartbeats](https://betterstack.com/docs/uptime/heartbeat-monitoring/). Each heartbeat is independent and reports the availability of its own service.

#### Configuration

Create a separate Heartbeat Monitor in Better Stack for each service and add its generated key to `config/.env`:

| Variable                        | Description                   |
|---------------------------------|-------------------------------|
| `HEARTBEAT_BOT_BETTERSTACK_KEY` | Discord bot process heartbeat |
| `HEARTBEAT_API_BETTERSTACK_KEY` | Dashboard API heartbeat       |
| `HEARTBEAT_AI_BETTERSTACK_KEY`  | AI provider heartbeat         |

The integration reads the Dashboard API address from the existing configuration

#### Functions

##### `send_heartbeat()`

Sends one successful heartbeat for the Discord bot. Call it from the bot's background monitoring task.

##### `send_api_heartbeat()`

Checks the Dashboard API locally using `GET /v1/ping`. Sends a successful heartbeat only if the API responds with HTTP `200`.

The API is checked directly over the local interface, so it does not depend on the website or its Nginx configuration.

##### `send_ai_service_heartbeat(ai_client: AiClient, use_tokens: bool = False)`

Checks the configured AI provider and reports its availability.

| `use_tokens`      | Behaviour                                                                                                                                                         |
|-------------------|-------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `False` (default) | Requests the provider's `/models` endpoint and verifies that both configured text and vision models are listed. Does not generate a completion or consume tokens. |
| `True`            | Sends a real chat completion request through `AiClient.chat()` to verify text generation. This consumes provider tokens.                                          |

The AI check also verifies that the client is configured and not temporarily blocked.

#### Failure reporting

All heartbeat functions send a normal heartbeat when their checks succeed.

When a service check fails, the integration sends a `/fail` request to Better Stack and raises `HeartbeatError`. The exception should be caught by the caller and logged without terminating the bot.

A successful heartbeat after a failure reports service recovery.

#### Usage example

```python
from apis_integration.betterstack import (
    send_heartbeat,
    send_api_heartbeat,
    send_ai_service_heartbeat,
    HeartbeatError,
)

# Discord bot
await send_heartbeat()

# Dashboard API
await send_api_heartbeat()

# AI provider (no token-consuming generation)
ai_cog = bot.get_cog("AiCog")
if ai_cog:
    await send_ai_service_heartbeat(ai_cog.client)
```

These functions perform a single check per invocation. They do not create background tasks or schedule periodic requests. Run them from a monitoring task at an interval matching the Heartbeat Monitor's configured check interval and grace period.

> **Note:** The AI `/models` check confirms API authentication and model-list availability, but does not guarantee that the provider can currently generate a completion. Use `use_tokens=True` for an actual generation check.

---

## Cogs details

### 🔊 Text-To-Speech (`cogs/voice.py`)

`/tts` speaks text in the voice channel the bot is connected to. Synthesis is done **fully offline** by [Piper](https://github.com/OHF-voice/piper1-gpl) (`piper-tts`): no API keys, no network calls at runtime, no per-character costs.

#### Commands

| Command                  | Description                                                                            |
|--------------------------|----------------------------------------------------------------------------------------|
| `/join [channel]`        | Connects to the given voice channel (or the one the author is in)                      |
| `/leave`                 | Disconnects and clears the TTS queue                                                   |
| `/tts <text> [language]` | Queues `text` for speech. `language` is optional and defaults to the server's language |

`/tts` requires the `TTS` permission (or Discord's `administrator`). Text length is limited to `MAX_TTS_LENGTH` characters, or `MAX_TTS_LENGTH_VOTED` for users who [voted on top.gg](#-other-apis-integration). The bot leaves automatically after `EMPTY_CHANNEL_TIMEOUT` seconds in an empty channel.

#### How it works

- Every guild has its own queue and a background worker. Items are `(text, voice)` pairs, so messages in the same queue can use different languages.
- The next item is synthesized while the current one is playing.
- If music is playing on the same voice client, it is paused for the TTS clip and resumed afterwards.
- Loaded models are cached in memory (the first use of a voice takes a few seconds).
- All Piper calls go through a **single-thread executor**: Piper phonemizes via espeak-ng, whose C API is not thread-safe.

#### Voice selection

The voice is a Piper model name (file name without `.onnx`) stored in each locale file under the `voice_cog.tts-voice` key:

```json
{
    "voice_cog": {
        "tts-voice": "en_US-ryan-high"
    }
}
```

Resolution order for a request:

1. The `language` chosen in `/tts`, or the server's locale if none was chosen
2. `DEFAULT_LOCALE`
3. The `FALLBACK_VOICE` optional environment variable

Each step is used only if the model file actually exists in `PIPER_VOICES_DIR`.

#### Setup new voices

1. Download voices from [rhasspy/piper-voices](https://huggingface.co/rhasspy/piper-voices/tree/main). **Both files** are required per voice: `<name>.onnx` and `<name>.onnx.json`. Put them into `PIPER_VOICES_DIR` (`config/voices` by default).
2. Set `voice_cog.tts-voice` in every locale file you want to support.

| Variable                | Default  | Description                                                              |
|-------------------------|----------|--------------------------------------------------------------------------|
| `FALLBACK_VOICE`        | `(None)` | Fallback voice used when a locale has no usable voice                    |
| `MAX_TTS_LENGTH`        | `400`    | Max text length for regular users                                        |
| `MAX_TTS_LENGTH_VOTED`  | `800`    | Max text length for users who voted on top.gg                            |
| `EMPTY_CHANNEL_TIMEOUT` | `60`     | Seconds in an empty voice channel before the bot leaves                  |
| `TTS_PLAYBACK_TIMEOUT`  | `60`     | Safety net: force-stops playback if the clip never reports completion    |

> ⚠️ On Windows,  keep the virtual environment (and preferably `PIPER_VOICES_DIR`) at a path with **only ASCII characters**. espeak-ng cannot read its data from paths with e.g. Cyrillic letters and fails with `Error processing file '...\phontab': No such file or directory`.

### 🖥️ Dashboard API (`cogs/dashboard_api.py`)

Internal HTTP API used by the [website](https://github.com/security-camera/Devi-Site) dashboard. The site signs users in with Discord OAuth2 and calls this API with a shared secret and the id of the signed-in user; it never touches the database or the bot token.

Changes go through the same in-memory caches and checks as the slash commands (the bot keeps permissions, log channels and triggers in memory and rewrites the whole table on every save, so the site must not write to the database directly). Access mirrors the commands:

| Dashboard section                   | Required                                          |
|-------------------------------------|---------------------------------------------------|
| Permissions, birthdays, voice lobby | `bot.Admin` or Discord `Administrator`            |
| Sticky roles                        | `bot.ManageStickyRoles` or `Administrator`        |
| Levels                              | `bot.ManageLevelSystem` or `Administrator`        |
| Bot profile (avatar, banner)        | `bot.ManageBotPersonalization` or `Administrator` |
| Triggers                            | `bot.ManageTriggers` or `Administrator`           |
| Honeypots                           | `bot.ManageHoneypots` or `Administrator`          |
| Logs                                | `bot.ManageLogs` or `Administrator`               |

Every change is also written to the server's log channel.

#### Log categories

Logs are split into 17 categories (`LogCategory` in `cogs/guild_logs/logs.py`): `messages`, `voice`, `members`, `roles`, `moderation`, `warns`, `commands`, `music`, `temp_voices`, `channels`, `server`, `invites`, `threads`, `events`, `giveaways`, `permissions` and `settings`. All of them are on by default; a server uses `/settings` → Logs, which opens a panel with the enabled/disabled lists and buttons for the categories (a multi-select modal), the log channel (a channel-select modal) and "enable/disable all". The same settings are in the dashboard's Logs section. Only the switched-off categories are stored (table `log_disabled_categories`), so a new category is on for everybody after an update.

`send_log(..., category=LogCategory.X)` silently skips the event when the server switched `X` off. Events passed with `category=None` are always sent: support server logs, the bot being added or removed, and changes to the log settings themselves (so nobody can silence the log without a trace). Channel changes made by the bot itself (temporary voice channels) are not logged.

To add a category, extend `LogCategory`, `CATEGORY_EMOJI` (a name from `assets/emojis`) and the `logs_cog.categories.<id>` locale keys (and the site's `logs.categories.<id>`).

Enable it by setting `DASHBOARD_API_TOKEN` (24+ characters) in `config/.env`; use the same value as `BOT_API_TOKEN` on the site. The API has no TLS and no rate limiting — keep it on `127.0.0.1` or a private network.

| Method and path                                                 | Description                                                                                                            |
|-----------------------------------------------------------------|------------------------------------------------------------------------------------------------------------------------|
| `POST /v1/access`                                               | Which of the given guilds have the bot and which sections the user may open                                            |
| `GET /v1/guilds/{id}`                                           | Settings, channels, roles and limits of one guild                                                                      |
| `PUT /v1/guilds/{id}/log-channel`                               | Set or clear the log channel                                                                                           |
| `PUT /v1/guilds/{id}/log-categories`                            | Replace the list of enabled log categories (`{"enabled": ["messages", ...]}`)                                          |
| `PUT /v1/guilds/{id}/birthday-channel`                          | Set or clear the birthday channel                                                                                      |
| `PUT /v1/guilds/{id}/temp-voice`                                | Set or clear the lobby channel, category and name template                                                             |
| `PUT /v1/guilds/{id}/honeypot`                                  | Set or clear the honeypot channel and its punishment and duration                                                      |
| `PUT /v1/guilds/{id}/warns`                                     | Replace the warning punishments: all levels and what happens at the highest one                                        |
| `PUT /v1/guilds/{id}/sticky-roles`                              | Turn sticky roles on/off, set the mode and replace the role lists (`enabled`, `mode`, `role_ids`, `excluded_role_ids`) |
| `PUT /v1/guilds/{id}/levels`                                    | Save all level system settings at once (switches, XP, formula, both blacklists)                                        |
| `POST /v1/guilds/{id}/levels/formula`                           | Check a formula without saving it and get a preview (`formula`)                                                        |
| `PUT /v1/guilds/{id}/levels/rewards`, `POST .../rewards/delete` | Create / replace and delete the reward of a goal (`kind`, `threshold`, roles)                                          |
| `GET /v1/guilds/{id}/levels/leaderboard?sort=&page=`            | One page of the ranking (`sort`: `level` or `voice`)                                                                   |
| `GET/POST /v1/guilds/{id}/levels/member`                        | A member's level card data / set their level or XP inside the level (`action`, `value`)                                |
| `PUT /v1/guilds/{id}/personalization/{avatar\|banner}`          | Upload the bot's avatar/banner for the server (`multipart/form-data`, file in `image`)                                 |
| `POST /v1/guilds/{id}/personalization-reset`                    | Reset the avatar and/or banner (`target`: `avatar`, `banner` or `all`)                                                 |
| `PUT /v1/guilds/{id}/language`                                  | Set the server language (`locale`)                                                                                     |
| `PATCH /v1/guilds/{id}/permissions`                             | Set permission masks for the server, roles, channels and users                                                         |
| `GET /v1/guilds/{id}/members?q=`                                | Search members by name or id (sections Permissions and Levels)                                                         |
| `POST/PUT /v1/guilds/{id}/triggers`, `POST .../triggers/delete` | Create, edit and delete triggers                                                                                       |

All requests need `Authorization: Bearer <token>` and `X-Discord-User-Id`. Snowflake ids are strings.

The personalization endpoints share the rules of the bot profile page of `/settings` (see below). Their errors are `{"error": code, "params": {...}}`: `rate_limited_user`, `rate_limited_guild` and `discord_rate_limited` come with HTTP `429` (`params.retry_after` is in seconds), `busy` with `409`, `too_large` with `413`, `bot_forbidden` and `discord_error` with `502`, the image checks (`not_image`, `bad_format`, `bad_animation`, `too_big_dimensions`, `too_many_frames`, `corrupted`) with `400`. `GET /v1/guilds/{id}` returns the current pictures, the file limits and the remaining rate limit in `settings.personalization`.

The levels endpoints use the very same code as `/levels` and `/level` (`LevelsCog.apply_settings`, `put_reward`, `set_member_level`, ...), so the rules cannot differ between Discord and the website. A rejected request changes nothing. Errors are `{"error": code, "params": {...}}`: invalid formulas come as `formula_syntax`, `formula_too_long`, `formula_too_complex`, `formula_forbidden`, `formula_unknown_name`, `formula_unknown_function`, `formula_bad_arguments`, `formula_math` and `formula_range` (`detail` names the problem, e.g. `N = 100`), reward problems as `reward_roles_required`, `reward_role_not_allowed`, `reward_role_too_high`, `reward_same_role`, `too_many_rewards`, `invalid_threshold` and `reward_not_found` (`404`), manual changes as `xp_out_of_range`, `max_level` (`409`), `bot_target` and `invalid_level`, settings as `invalid_xp_amount`, `invalid_role`, `invalid_channel` and `too_many_blacklist`.

---

### 🎨 Personalization (`cogs/personalization.py`)

`/settings` → Bot profile changes the bot's avatar and banner **on one server only** (PNG, JPEG, WEBP or GIF up to 10 MB; the file is fully decoded and verified first). The website dashboard uses the same code.

- **Access:** `bot.ManageBotPersonalization` or Discord `Administrator`
- **Rate limit:** one attempt per member per server every 20 s and at most 5 successful changes per server per hour (`USER_COOLDOWN`, `GUILD_LIMIT`, `GUILD_WINDOW` in the cog). Counters are kept in memory. A limited member does not make the bot download anything.
- **Logs:** every change goes to the server's log channel and to the log channel of `TECHNICAL_SUPPORT_SERVER` (who, which server, source — command or dashboard — and a copy of the image).

---

### 🏆 Level system (`cogs/levels`)

Members earn XP for text messages and for time in voice channels; levels, rewards and the ranking come from that. Only the **total XP** and the **minutes of voice activity** are stored, a level is calculated from them with the server's formula, so changing the formula never loses progress.

| Command                                              | What it does                                                                                                |
|------------------------------------------------------|-------------------------------------------------------------------------------------------------------------|
| `/level [user]`                                      | Gradient card with avatar, level, XP, voice activity and server rank                                        |
| `/leaderboard [sort]`                                | Paged ranking, by level (default) or by voice activity                                                      |
| `/levels system\|text\|voice`                        | Turn the system (off by default), XP for messages (on) and XP for voice (on) on or off                      |
| `/levels xp message\|voice`                          | XP per message (15) and per minute in voice (10), 0–1000                                                    |
| `/levels formula set\|reset`                         | XP needed to go from level `N` to `N + 1`, default `100 + 45 * N + 7 * N ** 2`                              |
| `/levels blacklist role\|channel\|list`              | Roles, channels and categories that earn nothing (30 entries of each kind)                                  |
| `/levels reward`, `/levels rewards`                  | Role rewards for a level or for minutes of voice activity (give and/or take away a role), up to 25          |
| `/levels set level\|xp`                              | Set a member's level, or their XP inside the current level (no rewards, no announcements)                   |

- **Access:** `/levels` needs `bot.ManageLevelSystem` or Discord `Administrator`. `/level` and `/leaderboard` are for everyone.
- **XP rules:** a message earns XP at most once per `LEVELS_MESSAGE_COOLDOWN` seconds. A minute in voice counts when the microphone is on (not muted or deafened, not an audience member of a stage), the channel is not the AFK channel and at least `LEVELS_VOICE_MIN_HUMANS` humans are in it. Every counted minute is saved as voice activity even when voice XP is 0. Blacklisted roles and channels (a category covers its channels, a thread its parent) earn neither XP nor voice minutes.
- **Formula:** numbers, `N`, `+ - * / // % **`, parentheses and `sqrt`, `log`, `log2`, `log10`, `floor`, `ceil`, `round`, `abs`, `min`, `max`. It is parsed into an AST and checked against a whitelist (no `eval`), and dry-run for every level up to 1000 (the maximum level): the result must always be a finite number of at least 1. Levels are looked up with a binary search over precomputed XP thresholds.
- **Rewards:** when a member reaches a level or an amount of voice minutes the bot gives and/or takes away the configured roles and announces it together with the level-up message (in the channel of the message, or in the chat of the voice channel). Jumping over several rewards gives the same result as reaching them one by one. Rewards are not given retroactively. The bot needs *Manage Roles* and its top role must be above the reward roles.
- **Storage:** `level_settings`, `level_blacklist`, `level_users` (`xp`, `voice_minutes`) and `level_rewards` (`kind`, `threshold`); see `SCHEMA` in `db.py`. Member data is not deleted when the bot leaves a server.

---

### 💬 AI (`cogs/ai`)

Answers to `@Bot ...` mentions and `/ai ask text|voice`, with per-user memory (`/ai clear`). **One API key (`AI_API_KEY`) serves every server and user**. Three providers are supported through their OpenAI-compatible chat APIs, pick one with `AI_PROVIDER`:

| `AI_PROVIDER`        | Default model        | Where to get the key                                                                               | Good to know                                                                                                                                                                                 |
|----------------------|----------------------|----------------------------------------------------------------------------------------------------|----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `proxyapi` (default) | `qwen/qwen3.7-flash` | [Keys](https://console.proxyapi.ru/keys), top up at [billing](https://console.proxyapi.ru/billing) | Prices in rubles (VAT included), cards of Russian banks and SBP, no VPN. One key opens 400+ models (`vendor/model` ids). The key itself can carry a budget, a model list and an IP whitelist |
| `deepseek`           | `deepseek-flash`     | [Deepseek API keys](https://platform.deepseek.com/api_keys)                                        | Prepaid balance (the bill can never exceed what you topped up), automatic prompt caching, image input                                                                                        |
| `qwen`               | `qwen3.7-flash`      | [Alibaba Cloud Model Studio](https://modelstudio.console.alibabacloud.com)                         | Pay-as-you-go after the free quota. Set `AI_BASE_URL` to your workspace endpoint (`https://<WorkspaceId>.ap-southeast-1.maas.aliyuncs.com/compatible-mode/v1`)                               |

Prices and model names change, check the provider pricing pages before you rely on them. Any other OpenAI-compatible provider can be used with `AI_BASE_URL`, `AI_TEXT_MODEL`, `AI_VISION_MODEL`, `AI_EXTRA_BODY` and `AI_MAX_TOKENS_PARAM`.

#### Cost protection

Every request passes `AiCog._gate()` first and costs nothing if it is refused.

- Hidden "thinking" is switched off (it is billed as output tokens) and the answer is capped by `AI_MAX_OUTPUT_TOKENS`. For ProxyAPI the client tries several spellings of the switch in turn and remembers the one that works; `/ai usage` shows whether reasoning tokens still appear.
- Prompts longer than `AI_MAX_INPUT_CHARS` are rejected, at most `AI_MAX_IMAGES` images are sent and images are **never stored** in the history.
- The history is limited by messages (`AI_MAX_MESSAGES`, `AI_MAX_MESSAGES_VOTED`) and by characters (`AI_HISTORY_MAX_CHARS`, `AI_HISTORY_MAX_CHARS_VOTED`). It is trimmed in batches, so most requests extend an unchanged prompt prefix and the provider bills it at the cheap cache-hit price.
- Daily limits (reset at 00:00 UTC, `0` = unlimited): `AI_USER_DAILY_REQUESTS`, `AI_USER_DAILY_REQUESTS_VOTED`, `AI_GUILD_DAILY_REQUESTS` and the global `AI_DAILY_BUDGET` (rubles for ProxyAPI, dollars for the others), an estimate built from the real token usage the API reports.
- `AI_COOLDOWN_SECONDS` / `AI_COOLDOWN_SECONDS_VOTED` between requests of one user and `AI_MAX_CONCURRENCY` parallel provider calls.
- A 401/402/403 (or a quota 429) from the provider pauses all AI calls for `AI_PROVIDER_BLOCK_SECONDS` instead of repeating failing requests.
- `/ai usage` (developers) shows today's requests, tokens, cache-hit rate, estimated cost, the provider balance (ProxyAPI, needs the "balance request" permission on the key), the most expensive servers and the provider state. Usage is stored in the `ai_usage` table.

Prices used for the estimate are per 1M tokens in the provider's currency: `AI_PRICE_INPUT` (cache miss), `AI_PRICE_CACHED` (cache hit), `AI_PRICE_OUTPUT`. The defaults of the chosen provider are in `cogs/ai/ai_client.py`.

---

## 📁 Project Structure

```
bot_project/
├── README.md
├── LICENSE.md
├── CONTRIBUTING.md
├── SECURITY.md
├── .gitignore
└── Devi/                          # Core directory
    ├── main.py                    # Entry point
    ├── paths.py                   # Single source of truth for paths
    ├── constants.py                 # Global constants
    ├── json_storage.py            # load_json_safe(), save_json_atomic()
    ├── logs.py                    # (moved to cogs/guild_logs/logs.py)
    ├── duration_utils.py          # Parsing "30s"/"10м"/"2ч"/"7d"/"4w"
    ├── permissions.py             # Permission system
    ├── requirements.txt           # Dependencies
    ├── i18n.py                    # i18n system
    ├── discord_i18n.py            # Bridge between i18n and Discord
    ├── db.py                      # Database access
    ├── crypto_utils.py            # Encryption helpers
    ├── apis_integration/                # Work with APIs of other projects
    │   └──topgg.py
    ├── config/                    # Bot data
    │   ├── .env                   # Environment variables
    │   ├── voices/                # TTS voices
    │   │   ├── voice-1.onnx
    │   │   ├── voice-1.onnx.json
    │   │   └── ...
    │   ├── fonts/
    │   │   ├── font-1.ttf
    │   │   ├── font-2.ttf
    │   │   └── ...
    │   └── locales/               # Localizations
    │       ├── disnake-locale-code_1.json
    │       ├── disnake-locale-code_2.json
    │       └── ...
    └── cogs/
        ├── ai/
        │   ├── __init__.py
        │   ├── memory.py           # Context for ai.py
        │   ├── ai.py                  # @Mention AI, /ai commands
        │   ├── prompts.py          # Prompts and custom user instructions
        │   ├── client.py           # DeepSeek / Qwen / ProxyAPI client, cost accounting
        │   └── limits.py           # Daily quotas, budget guard, usage accounting
        ├── quotes/                    # Make quote from a message (message_command)
        │   ├── __init__.py
        │   ├── renderer.py 
        │   └── quotes.py              # Quote view & commands
        ├── captions/                  # Add caption to media (message_command)
        │   ├── __init__.py
        │   ├── renderer.py 
        │   └── captions.py
        ├── levels/                    # Level system (XP for messages and voice time)
        │   ├── __init__.py
        │   ├── formula.py             # Safe level formula parser, XP thresholds
        │   ├── renderer.py            # Gradient /level card (Pillow)
        │   ├── cards.py
        │   ├── config_view.py
        │   ├── levels.py              # /level, /leaderboard, /levels config, rewards, manual set, XP and voice time accrual
        │   └── custom_cards/          # custom images for /level card
        │       ├── guild_id.png
        │       └── ...
        ├── developer/                 # Developer instruments
        │   ├── __init__.py
        │   ├── developer.py           
        │   └── moderation.py          # Restrictions of features for specififc users
        ├── guild_logs/                # Server logs
        │   ├── __init__.py
        │   ├── logs.py                # Log channel, categories, send_log(), get_audit_executor()
        │   ├── logging_events.py      # Gateway events: messages, voice, members, channels, roles, server, invites, threads, events
        │   └── logs_config.py         # logs panel (categories, channel), opened from /settings
        ├── settings/
        │   ├── __init__.py
        │   ├── embedded.py
        │   ├── hub.py
        │   ├── sections.py
        │   └── settings.py 
        ├── warns/
        │   ├── __init__.py
        │   ├── pages.py
        │   ├── punishments.py
        │   └── warns.py 
        ├── welcome.py                 # welcome message      
        ├── admin.py                   # /set_language
        ├── mentions.py                # /mention commands
        ├── triggers.py                # trigger logic (managed in /settings)
        ├── utils.py                     # /random, /coin, /ball, /qr, /preview, /avatar
        ├── temp_roles.py              # /temp_role + logic
        ├── sticky_roles.py            # restore roles on rejoin + panel for /settings
        ├── clear.py                   # /clear
        ├── permissions_commands.py    # permission panels for /settings + message command
        ├── giveaways.py               # /giveaway commands + logic
        ├── send.py                    # /send commands
        ├── help.py                    # /help, /command_id
        ├── birthdays.py               # /birthday commands + logic
        ├── personalization.py         # per-guild bot profile: core for /settings and the dashboard
        ├── music.py                   # /music commands + logic
        ├── topgg.py                   # /vote
        ├── temp_voices.py             # /voice commands + temp voices logic
        ├── temp_bans.py               # /temp_ban + logic
        ├── traps.py                   # /trap commands + logic
        ├── dashboard_api.py           # Internal HTTP API for the website dashboard
        ├── gif.py                     # Convert video and images to .gif (message_command)
        └── voice.py                   # /join, /leave, /tts
```
