import random
import re
import time

import disnake
from disnake.ext import commands

import i18n
from db import db_cursor
from apis_integration.topgg import vote_value
from paths import env_int
from crypto_utils import encrypt, decrypt

RESPONSE_COOLDOWN = env_int("RESPONSE_COOLDOWN", 3)
RESPONSE_COOLDOWN_VOTED = env_int("RESPONSE_COOLDOWN_VOTED", 0)


def load_triggers() -> dict[int, dict[str, list[str]]]:
    """Loads and decrypts triggers from DB."""

    with db_cursor() as cur:
        cur.execute("SELECT id, guild_id, pattern FROM triggers ORDER BY guild_id, sort_order, id")
        trigger_rows = cur.fetchall()

        cur.execute("SELECT trigger_id, response FROM trigger_responses ORDER BY trigger_id, sort_order, id")
        response_rows = cur.fetchall()

    responses_by_trigger: dict[int, list[str]] = {}

    for row in response_rows:
        responses_by_trigger.setdefault(row["trigger_id"], []).append(decrypt(row["response"]))

    result: dict[int, dict[str, list[str]]] = {}

    for row in trigger_rows:
        guild_triggers = result.setdefault(row["guild_id"], {})
        pattern = decrypt(row["pattern"])

        guild_triggers[pattern] = responses_by_trigger.get(row["id"], [])

    if not result:
        print("⚠️ Triggers table is empty!")

    return result


def save_triggers(triggers: dict[int, dict[str, list[str]]]):
    """Encrypts and saves all triggers to DB."""
    encrypted_triggers = []

    for guild_id, guild_triggers in triggers.items():
        for order, (pattern, responses) in enumerate(guild_triggers.items()):
            encrypted_triggers.append((guild_id, encrypt(pattern), order, [encrypt(response) for response in responses]))

    with db_cursor(commit=True) as cur:
        cur.execute("DELETE FROM triggers")

        for guild_id, encrypted_pattern, order, responses in encrypted_triggers:
            cur.execute(
                "INSERT INTO triggers (guild_id, pattern, sort_order) VALUES (%s, %s, %s) RETURNING id",
                (guild_id, encrypted_pattern, order),
            )

            trigger_id = cur.fetchone()["id"]

            if responses:
                cur.executemany(
                    "INSERT INTO trigger_responses (trigger_id, response, sort_order) VALUES (%s, %s, %s)",
                    [(trigger_id, response, i) for i, response in enumerate(responses)],
                )


class TriggersCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.triggers: dict[int, dict[str, list[str]]] = load_triggers()
        self.last_response_time: dict[int, float] = {}

    def reload_triggers_from_disk(self) -> int:
        self.triggers = load_triggers()

        return sum(
            len(guild_triggers)
            for guild_triggers in self.triggers.values()
        )

    def get_guild_triggers(self, guild_id: int) -> dict[str, list[str]]:
        return self.triggers.setdefault(guild_id, {})

    @staticmethod
    def _find_trigger_key(guild_triggers: dict[str, list[str]], trigger: str) -> str | None:
        """Finds an existing trigger case-insensitively. This preserves compatibility with old triggers that were stored in lowercase."""
        trigger_lower = trigger.lower()

        for existing_trigger in guild_triggers:
            if existing_trigger.lower() == trigger_lower:
                return existing_trigger

        return None

    @staticmethod
    def _normalize_message(content: str) -> str:
        """Normalizes Discord mentions without changing regex content."""
        return re.sub(r'<@!(\d+)>', r'<@\1>', content.strip())

    @staticmethod
    def _validate_regex(pattern: str, guild_id: int) -> str | None:
        """Validates a regex pattern. Returns an error message or None if the pattern is valid."""
        if not pattern:
            return i18n.t("triggers_cog.empty_regex", guild_id=guild_id)

        try:
            re.compile(pattern, re.IGNORECASE)
        except re.error as e:
            return str(e)

        return None

    @staticmethod
    def _regex_matches(pattern: str, text: str) -> bool:
        """Checks whether a trigger regex matches the message."""
        try:
            return re.search(pattern, text, re.IGNORECASE) is not None
        except re.error:
            return False # Invalid regex should normally be impossible because validation happens when adding a trigger.

    @commands.Cog.listener()
    async def on_message(self, message: disnake.Message):
        if message.author.bot:
            return None

        if message.guild is None:
            return await self.bot.process_commands(message)

        guild_id = message.guild.id
        guild_triggers = self.triggers.get(guild_id, {})

        msg_text = self._normalize_message(message.content)

        now = time.time()
        last_time = self.last_response_time.get(guild_id, 0)

        for trigger, responses in guild_triggers.items():

            if not self._regex_matches(trigger, msg_text):
                continue

            response_cooldown, _ = await vote_value(message.author.id, RESPONSE_COOLDOWN_VOTED, RESPONSE_COOLDOWN)

            if now - last_time >= response_cooldown:
                try:
                    response = random.choice(responses)

                    await message.reply(response)

                    self.last_response_time[guild_id] = now

                    print(f"💬 Trigger LOG [{trigger}] | {message.author} on guild {guild_id}")

                except Exception as e:
                    print(f"❌ Trigger error: {e}")

            break

        return await self.bot.process_commands(message)

def setup(bot: commands.Bot):
    bot.add_cog(TriggersCog(bot))