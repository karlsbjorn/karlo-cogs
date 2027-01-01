import asyncio
import logging
import re
import time
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Awaitable, Callable, Iterable, Optional, TypeVar

import discord
from aiohttp import ClientError, ClientResponseError
from aiowowapi import ApiResponse
from discord import app_commands
from discord.ext import tasks
from rapidfuzz import fuzz, process
from redbot.core.i18n import Translator, set_contextual_locales_from_guild

from .exceptions import InvalidBlizzardAPI

_ = Translator("WoWTools", __file__)
log = logging.getLogger("red.karlo-cogs.wowtools")

T = TypeVar("T")

BLIZZARD_ERRORS = (ClientError, asyncio.TimeoutError)

HOUR = 60 * 60
DAY = 24 * HOUR
MEMBERS_INTERVAL = 3 * HOUR
RECIPES_INTERVAL = 7 * DAY
GEAR_INTERVAL = 7 * DAY
RETRY_INTERVAL = HOUR

# Recipes and gear always come from the US API, so that their names are in English.
STATIC_REGION = "us"
GATHERING_PROFESSIONS = (182, 186, 393)  # Herbalism, Mining, Skinning

# Recipe groups, most important first
TOP_GEAR, CAULDRON, PVP_GEAR, OTHER_GEAR = range(1, 5)
# Recipes don't say what they make, but the optional slots they have give gear away.
GEAR_SLOTS = (
    (TOP_GEAR, {"Spark"}),
    (PVP_GEAR, {"Competitor's Heraldry"}),
    (OTHER_GEAR, {"Empower", "Infuse with Power", "Add Embellishment"}),
)

# Area 52, Illidan, Stormrage, Tichondrius, Zul'jin
LEADERBOARD_REALMS = (3676, 57, 60, 11, 61)
PLAYERS_PER_SPEC = 12
MIN_PLAYERS = 100

LEVEL_RANGE = 10
MAX_CHOICES = 25
MAX_CRAFTERS = 25
MAX_DISCORD_MATCHES = 2
# What people put between their characters' names on Discord
NAME_SEPARATORS = re.compile(r"[/\\|,&()\[\]]")
MAX_LIST_LENGTH = 3500  # Discord allows 4000 characters in all of a message's text


class ScanError(Exception):
    """Too many requests failed for the results to be trusted."""


@dataclass
class Recipe:
    id: int
    name: str
    profession: str
    category: str
    group: int
    score: float = 0
    slot: Optional[str] = None
    item_id: Optional[int] = None
    icon: Optional[str] = None

    def __post_init__(self):
        self.search_text = normalize(
            f" {self.name} {self.category} {self.profession} {self.slot or ''}"
        )

    @property
    def details(self) -> str:
        return " · ".join(filter(None, (self.profession, self.slot)))


def normalize(text: str) -> str:
    return text.casefold().replace("'", "").replace("’", "").replace("-", " ")


def get_recipe_group(category: str, slots: set[str]) -> Optional[int]:
    """Get the group of a recipe, or None if it isn't worth looking up a crafter for."""
    for group, slot_names in GEAR_SLOTS:
        if slots & slot_names:
            return group
    return CAULDRON if category == "Cauldrons" else None


def search_recipes(recipes: list[Recipe], query: str) -> list[Recipe]:
    """Find recipes by name, category, profession or slot, keeping their order."""
    words = normalize(query).split()
    # Only match the start of words, or "ring" would find everything from Tailoring.
    matches = [
        recipe for recipe in recipes if all(f" {word}" in recipe.search_text for word in words)
    ]
    if matches or not words:
        return matches
    similar = process.extract(
        normalize(query),
        [normalize(recipe.name) for recipe in recipes],
        scorer=fuzz.WRatio,
        score_cutoff=75,
        limit=MAX_CHOICES,
    )
    return [recipes[index] for __, __, index in similar]


def normalize_realm(realm: str) -> str:
    """Make a realm's name and its slug comparable."""
    return "".join(character for character in realm.casefold() if character.isalnum())


def get_character_names(text: str) -> set[tuple[str, str]]:
    """Get the characters someone could mean by a name like `Anna (Bob-Silvermoon)`.

    The realm is empty for those that don't have one.
    """
    characters = set()
    for part in NAME_SEPARATORS.split(text):
        name, __, realm = part.partition("-")
        characters.add((name.strip().casefold(), normalize_realm(realm)))
    return characters


def find_discord_members(
    guild: discord.Guild, characters: Iterable[tuple[str, str]]
) -> dict[tuple[str, str], list[discord.Member]]:
    """Find the members who have a character in their nickname, display name or username."""
    matches = {character: [] for character in characters}
    wanted = defaultdict(set)
    for name, realm in matches:
        wanted[name.casefold(), ""].add((name, realm))
        wanted[name.casefold(), normalize_realm(realm)].add((name, realm))

    for member in guild.members:
        if member.bot:
            continue
        found = set()
        for text in filter(None, (member.nick, member.global_name, member.name)):
            for character in get_character_names(text):
                found |= wanted.get(character, set())
        for character in found:
            matches[character].append(member)
    return matches


class Crafters:
    @app_commands.command(name="crafters")
    @app_commands.guild_only()
    @app_commands.describe(
        recipe="The gear you want crafted",
        ephemeral="Show the reply only to you",
    )
    async def crafters(
        self, interaction: discord.Interaction, recipe: str, ephemeral: bool = True
    ):
        """Find out who in the guild can craft something."""
        guild = interaction.guild
        await set_contextual_locales_from_guild(self.bot, guild)

        data = await self.get_crafter_data(guild)
        if not self.crafter_recipes or not data:
            await interaction.response.send_message(
                await self.get_crafters_unavailable_reason(guild), ephemeral=True
            )
            return

        found = self.find_crafter_recipe(recipe)
        if not found:
            await interaction.response.send_message(
                _("No gear or cauldron recipe matches that name."), ephemeral=True
            )
            return

        await interaction.response.send_message(
            view=CraftersView(found, data, guild, await self.bot.get_embed_color(guild)),
            ephemeral=ephemeral,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @crafters.autocomplete("recipe")
    async def crafters_recipe_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        data = await self.get_crafter_data(interaction.guild)
        if not data:
            return []
        await set_contextual_locales_from_guild(self.bot, interaction.guild)

        known = Counter(
            recipe_id for member in data["members"].values() for recipe_id in member["recipes"]
        )
        choices = []
        for recipe in search_recipes(self.crafter_recipes, current)[:MAX_CHOICES]:
            name = _("{recipe} · {details} · crafters: {count}").format(
                recipe=recipe.name, details=recipe.details, count=known[recipe.id]
            )
            choices.append(app_commands.Choice(name=name[:100], value=str(recipe.id)))
        return choices

    def find_crafter_recipe(self, query: str) -> Optional[Recipe]:
        """Find a recipe by the ID from autocomplete, or by name if none was picked."""
        for recipe in self.crafter_recipes:
            if query == str(recipe.id) or normalize(query) == normalize(recipe.name):
                return recipe
        return next(iter(search_recipes(self.crafter_recipes, query)), None)

    async def get_crafters_unavailable_reason(self, guild: discord.Guild) -> str:
        prefix = (await self.bot.get_valid_prefixes(guild))[0]
        if not await self.config.guild(guild).crafters_enabled():
            return _(
                "The crafter search is off in this server. "
                "An admin can turn it on with `{prefix}gmset crafters`."
            ).format(prefix=prefix)
        source = await self.get_crafter_source(guild)
        if not source:
            return _(
                "An admin needs to set the guild with `{prefix}gmset guild_name` and "
                "`{prefix}gmset guild_realm`, and the region with `{prefix}serverset region`."
            ).format(prefix=prefix)
        if source[0] not in self.blizzard:
            return _("The Blizzard API is not properly set up.")
        return _("The guild's recipes haven't been collected yet. Please try again later.")

    # Stored data

    async def load_crafter_recipes(self) -> None:
        """Build the recipe list, in order of importance, from the stored data."""
        recipes = (await self.config.crafter_recipes()).get("recipes", {})
        gear = (await self.config.crafter_gear()).get("items", {})
        self.crafter_recipes = sorted(
            (
                Recipe(id=int(recipe_id), **recipe, **gear.get(recipe["name"], {}))
                for recipe_id, recipe in recipes.items()
            ),
            key=lambda recipe: (recipe.group, -recipe.score, recipe.name),
        )

    async def get_crafter_source(self, guild: discord.Guild) -> Optional[list[str]]:
        """Get the region, realm and name of the in-game guild, or None if one isn't set."""
        config = self.config.guild(guild)
        source = [
            await config.region(),
            await config.gmanage_realm(),
            await config.gmanage_guild(),
        ]
        return [value.lower() for value in source] if all(source) else None

    async def get_crafter_data(self, guild: discord.Guild) -> Optional[dict[str, Any]]:
        """Get the stored crafters, or None if there are none for the current in-game guild."""
        data = await self.config.guild(guild).crafters()
        if not data or data["source"] != await self.get_crafter_source(guild):
            return None
        return data

    # Collecting data

    @tasks.loop(minutes=1)
    async def update_crafters(self):
        guilds = [
            guild
            for guild in self.bot.guilds
            if await self.config.guild(guild).crafters_enabled()
            and not await self.bot.cog_disabled_in_guild(self, guild)
        ]
        if not guilds:
            return

        updated = (await self.config.crafter_recipes()).get("updated", 0)
        await self.scan_if_due("recipes", updated, RECIPES_INTERVAL, self.scan_recipes)
        if not self.crafter_recipes:
            return

        for guild in guilds:
            if not await self.get_crafter_source(guild):
                continue
            updated = (await self.get_crafter_data(guild) or {}).get("updated", 0)
            await self.scan_if_due(
                guild.id, updated, MEMBERS_INTERVAL, lambda guild=guild: self.scan_members(guild)
            )

        updated = (await self.config.crafter_gear()).get("updated", 0)
        await self.scan_if_due("gear", updated, GEAR_INTERVAL, self.scan_gear)

    @update_crafters.before_loop
    async def before_update_crafters(self):
        await self.bot.wait_until_red_ready()

    async def scan_if_due(
        self, key: str | int, updated: float, interval: int, scan: Callable[[], Awaitable[None]]
    ) -> None:
        now = time.time()
        if now - updated < interval or now - self.crafter_attempts.get(key, 0) < RETRY_INTERVAL:
            return
        self.crafter_attempts[key] = now
        try:
            await scan()
        except InvalidBlizzardAPI:
            log.warning("Blizzard API credentials are unavailable for the crafter scan.")
        except (ScanError, *BLIZZARD_ERRORS) as e:
            log.warning("Crafter scan %s failed: %s %s", key, type(e).__name__, e)
        except Exception:
            log.exception("Crafter scan %s failed.", key)
        else:
            log.debug("Crafter scan %s finished.", key)

    async def wait_for_scan_request(self) -> None:
        """Wait until the scan can make another request to Blizzard."""
        await self.crafter_limiter.acquire()
        await self.limiter.acquire()

    async def fetch_each(
        self, items: list[T], fetch: Callable[[T], Awaitable[dict]]
    ) -> AsyncIterator[tuple[T, Optional[dict]]]:
        """Fetch something for each item, slowly enough to stay clear of Blizzard's rate limit.

        Yields an empty dict for what Blizzard doesn't have, and None for a failed request.
        """
        allowed_failures = len(items) // 10 + 1
        failures = 0
        for item in items:
            await self.wait_for_scan_request()
            try:
                data = await fetch(item)
            except BLIZZARD_ERRORS as e:
                if isinstance(e, ClientResponseError) and e.status == 404:
                    data = ApiResponse({})
                else:
                    data = None
                    failures += 1
                    if failures > allowed_failures:
                        raise ScanError(f"{failures} requests failed") from e
            yield item, data

    async def scan_recipes(self) -> None:
        """Store the current expansion's gear and cauldron recipes."""
        api = self.get_blizzard_client(STATIC_REGION).Retail.GameData
        old_recipes = (await self.config.crafter_recipes()).get("recipes", {})

        tiers = {}
        found = []
        await self.wait_for_scan_request()
        for profession in (await api.get_professions_index())["professions"]:
            if profession["id"] in GATHERING_PROFESSIONS:
                continue
            await self.wait_for_scan_request()
            details = await api.get_profession(profession["id"])
            if details["type"]["type"] != "PRIMARY" or not details.get("skill_tiers"):
                continue
            tier_id = max(tier["id"] for tier in details["skill_tiers"])
            await self.wait_for_scan_request()
            tier = await api.get_profession_skill_tier(profession["id"], tier_id)
            tiers[details["name"]] = tier_id
            for category in tier.get("categories", []):
                if category["name"].startswith("Appendix") or category["name"] == "House Decor":
                    continue
                found.extend(
                    (recipe["id"], recipe["name"], details["name"], category["name"])
                    for recipe in category["recipes"]
                )

        recipes = {}
        async for (recipe_id, name, profession, category), data in self.fetch_each(
            found, lambda recipe: api.get_recipe(recipe[0])
        ):
            if data is None:
                if str(recipe_id) in old_recipes:
                    recipes[str(recipe_id)] = old_recipes[str(recipe_id)]
                continue
            slots = {slot["slot_type"]["name"] for slot in data.get("modified_crafting_slots", [])}
            group = get_recipe_group(category, slots)
            if group:
                recipes[str(recipe_id)] = {
                    "name": name,
                    "profession": profession,
                    "category": category,
                    "group": group,
                }
        if not recipes:
            raise ScanError("No gear recipes found")

        await self.config.crafter_recipes.set(
            {"updated": time.time(), "tiers": tiers, "recipes": recipes}
        )
        await self.load_crafter_recipes()

    async def scan_members(self, guild: discord.Guild) -> None:
        """Store which of the recipes each member of the in-game guild knows."""
        source = await self.get_crafter_source(guild)
        api = self.get_blizzard_client(source[0]).Retail.Profile
        old_members = (await self.get_crafter_data(guild) or {}).get("members", {})
        recipes_data = await self.config.crafter_recipes()
        tiers = set(recipes_data["tiers"].values())
        recipe_ids = {recipe.id for recipe in self.crafter_recipes}

        await self.wait_for_scan_request()
        roster = [member["character"] for member in await self.fetch_guild_roster(guild)]
        top_level = max((character["level"] for character in roster), default=0)
        roster = [char for char in roster if char["level"] >= top_level - LEVEL_RANGE]

        def get_key(character: dict) -> str:
            return f"{character['name']}:{character['realm']['slug']}"

        def fetch_professions(character: dict) -> Awaitable[dict]:
            old_member = old_members.get(get_key(character), {})
            last_online = None
            # Characters can only learn recipes while they're online, so the ones who haven't
            # been since don't need their recipes again, unless the recipes we look for changed.
            if old_member.get("last_online") and old_member["updated"] > recipes_data["updated"]:
                last_online = datetime.fromtimestamp(old_member["last_online"], timezone.utc)
            return api.get_character_professions_summary(
                realm_slug=character["realm"]["slug"],
                character_name=character["name"].lower(),
                if_modified_since=last_online,
            )

        members = {}
        async for character, data in self.fetch_each(roster, fetch_professions):
            key = get_key(character)
            if data is None or data.not_modified:
                if key in old_members:
                    members[key] = old_members[key]
                continue
            if not data:
                continue
            recipes = []
            for profession in data.get("primaries", []):
                for tier in profession.get("tiers", []):
                    if tier["tier"]["id"] not in tiers:
                        continue
                    recipes.extend(
                        recipe["id"]
                        for recipe in tier.get("known_recipes", [])
                        if recipe["id"] in recipe_ids
                    )
            members[key] = {
                "recipes": recipes,
                # Blizzard updates characters when they log out.
                "last_online": data.last_modified and int(data.last_modified.timestamp()),
                "updated": time.time(),
            }

        # The settings could have changed while this was running.
        if (
            await self.config.guild(guild).crafters_enabled()
            and await self.get_crafter_source(guild) == source
        ):
            await self.config.guild(guild).crafters.set(
                {"updated": time.time(), "source": source, "members": members}
            )

    async def scan_gear(self) -> None:
        """Store how much the best Mythic+ players of each spec wear the crafted gear."""
        api = self.get_blizzard_client(STATIC_REGION).Retail
        recipe_names = {recipe.name for recipe in self.crafter_recipes}
        old_items = (await self.config.crafter_gear()).get("items", {})

        # This week's leaderboards start out empty, so use last week's.
        await self.wait_for_scan_request()
        periods = await api.GameData.get_mythic_keystone_periods_index()
        period = periods["current_period"]["id"] - 1
        boards = []
        for realm_id in LEADERBOARD_REALMS:
            await self.wait_for_scan_request()
            index = await api.GameData.get_mythic_keystone_leaderboards_index(realm_id)
            boards.extend((realm_id, board["id"]) for board in index["current_leaderboards"])

        best_keys: dict[tuple[str, str], tuple[int, int]] = {}
        async for __, data in self.fetch_each(
            boards, lambda board: api.GameData.get_mythic_keystone_leaderboard(*board, period)
        ):
            for group in (data or {}).get("leading_groups", []):
                for member in group["members"]:
                    profile = member["profile"]
                    player = (profile["realm"]["slug"], profile["name"].lower())
                    key = (group["keystone_level"], member["specialization"]["id"])
                    best_keys[player] = max(key, best_keys.get(player, key))

        specs = defaultdict(list)
        for player, (level, spec) in best_keys.items():
            specs[spec].append((level, player))
        players = [
            (spec, player)
            for spec, spec_players in specs.items()
            for __, player in sorted(spec_players, reverse=True)[:PLAYERS_PER_SPEC]
        ]

        checked = Counter()
        worn = defaultdict(Counter)
        items = {}
        async for (spec, __), data in self.fetch_each(
            players, lambda player: api.Profile.get_character_equipment_summary(*player[1])
        ):
            if not data:
                continue
            checked[spec] += 1
            equipped = {
                item["name"]: item
                for item in data.get("equipped_items", [])
                if item["name"] in recipe_names
            }
            worn[spec].update(equipped.keys())
            for name, item in equipped.items():
                items[name] = {
                    "slot": item["inventory_type"]["name"],
                    "item_id": item["item"]["id"],
                }
        if checked.total() < MIN_PLAYERS:
            raise ScanError(f"Only found gear for {checked.total()} players")

        for name, item in items.items():
            # Every spec counts the same, no matter how popular it is.
            shares = (worn[spec][name] / checked[spec] for spec in checked)
            item["score"] = sum(shares) / len(checked)
            old_item = old_items.get(name, {})
            if old_item.get("item_id") == item["item_id"]:
                item["icon"] = old_item.get("icon")

        missing_icons = [item for item in items.values() if not item.get("icon")]
        async for item, data in self.fetch_each(
            missing_icons, lambda item: api.GameData.get_item_media(item["item_id"])
        ):
            assets = (data or {}).get("assets", [])
            item["icon"] = next((a["value"] for a in assets if a["key"] == "icon"), None)

        await self.config.crafter_gear.set({"updated": time.time(), "items": items})
        await self.load_crafter_recipes()


class CraftersView(discord.ui.LayoutView):
    def __init__(
        self, recipe: Recipe, data: dict[str, Any], guild: discord.Guild, color: discord.Color
    ):
        super().__init__(timeout=None)
        crafters = [
            (*key.split(":"), member.get("last_online"))
            for key, member in data["members"].items()
            if recipe.id in member["recipes"]
        ]
        crafters.sort(key=lambda crafter: (-(crafter[2] or 0), crafter[0], crafter[1]))
        if len(crafters) == 1:
            summary = _("1 guild member can craft this")
        elif crafters:
            summary = _("{count} guild members can craft this").format(count=len(crafters))
        else:
            summary = _("Nobody in the guild knows this recipe")

        header = [
            discord.ui.TextDisplay(f"### {recipe.name}\n-# {recipe.details}"),
            discord.ui.TextDisplay(summary),
        ]
        container = discord.ui.Container(accent_color=color)
        if recipe.icon:
            thumbnail = discord.ui.Thumbnail(recipe.icon, description=recipe.name)
            container.add_item(discord.ui.Section(*header, accessory=thumbnail))
        else:
            for item in header:
                container.add_item(item)

        container.add_item(discord.ui.Separator())
        if crafters:
            container.add_item(
                discord.ui.TextDisplay(self.list_crafters(crafters, data["source"][1], guild))
            )
            container.add_item(discord.ui.Separator())
        last_checked = discord.ui.TextDisplay(
            _("-# Last checked <t:{timestamp}:R>").format(timestamp=int(data["updated"]))
        )
        if recipe.item_id:
            button = discord.ui.Button(
                label="Wowhead", url=f"https://www.wowhead.com/item={recipe.item_id}"
            )
            container.add_item(discord.ui.Section(last_checked, accessory=button))
        else:
            container.add_item(last_checked)
        self.add_item(container)

    @staticmethod
    def list_crafters(
        crafters: list[tuple[str, str, Optional[int]]], guild_realm: str, guild: discord.Guild
    ) -> str:
        shown = crafters[:MAX_CRAFTERS]
        discord_members = find_discord_members(guild, [crafter[:2] for crafter in shown])
        lines = []
        for name, realm, last_online in shown:
            full_name = name
            if realm != guild_realm:
                # The way the game writes it, for whispers
                full_name += "-" + "".join(part.capitalize() for part in realm.split("-"))
            line = f"**{full_name}**"
            if last_online:
                line += f" · <t:{last_online}:R>"
            for member in discord_members[name, realm][:MAX_DISCORD_MATCHES]:
                line += f" · {member.mention} (`{member.name}`)"
            if len("\n".join((*lines, line))) > MAX_LIST_LENGTH:
                break
            lines.append(line)
        if len(crafters) > len(lines):
            lines.append(_("and {count} more").format(count=len(crafters) - len(lines)))
        return "\n".join(lines)
