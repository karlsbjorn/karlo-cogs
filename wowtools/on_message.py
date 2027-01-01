import asyncio
import itertools
import logging
import re
from contextlib import ExitStack
from io import BytesIO
from typing import List, Optional

import discord
from aiohttp import ClientError
from PIL import Image
from redbot.core import commands

from wowtools.exceptions import InvalidBlizzardAPI
from wowtools.item_tooltip import render_item_tooltip

log = logging.getLogger("red.karlo-cogs.wowtools")


class OnMessage:
    @commands.Cog.listener()
    async def on_message_without_command(self, message: discord.Message):
        if not await self.is_valid(message):
            return
        if not await self.config.guild(message.guild).on_message():
            return

        search_strings = self.extract_search_string(message.content)
        if not search_strings:
            return

        try:
            embeds = await self.get_embeds(search_strings)
        except InvalidBlizzardAPI:
            log.warning(
                "The Blizzard API is not properly set up.\n"
                "Create a client on https://develop.battle.net/ and then type in "
                "`{prefix}set api blizzard client_id,whoops client_secret,whoops` "
                "filling in `whoops` with your client's ID and secret."
            )
            return
        if not embeds:
            return

        batch = []
        for embed in embeds:
            if len(batch) == 10 or sum(len(entry[0]) for entry in batch) + len(embed[0]) > 6000:
                await self.send_tooltips(message, batch)
                batch = []
            batch.append(embed)
        await self.send_tooltips(message, batch)

    async def send_tooltips(self, message: discord.Message, tooltips):
        permissions = message.channel.permissions_for(message.guild.me)
        if permissions.attach_files and any(image for _, image in tooltips):
            try:
                await self.post_tooltips(message, tooltips, with_images=True)
                return
            except discord.HTTPException as error:
                if error.status not in (400, 403, 413):
                    raise
                log.debug("Image tooltip upload failed, sending text instead", exc_info=True)
        try:
            await self.post_tooltips(message, tooltips, with_images=False)
        except discord.Forbidden:
            log.warning("Not allowed to send tooltips in channel %s", message.channel.id)

    async def post_tooltips(self, message, tooltips, *, with_images):
        try:
            await self.send_tooltip_batch(message.channel.send, tooltips, with_images)
        except discord.Forbidden:
            # Channels linked to a game refuse bots that have every permission they need, but
            # accept webhooks. Nothing else marks them, so don't use one if a permission is missing.
            permissions = message.channel.permissions_for(message.guild.me)
            has_embeds = not with_images or not all(image for _, image in tooltips)
            if isinstance(message.channel, discord.Thread) or (
                has_embeds and not permissions.embed_links
            ):
                raise
            webhooks = await message.channel.webhooks()
            webhook = next((hook for hook in webhooks if hook.name == "WoWTools"), None)
            if webhook is None:
                webhook = await message.channel.create_webhook(name="WoWTools")
            await self.send_tooltip_batch(
                webhook.send,
                tooltips,
                with_images,
                username=message.guild.me.display_name,
                avatar_url=message.guild.me.display_avatar.url,
            )

    @staticmethod
    async def send_tooltip_batch(send, tooltips, with_images, **kwargs):
        embeds = []
        files = []
        with ExitStack() as cleanup:
            for index, (embed, image) in enumerate(tooltips):
                if with_images and image:
                    filename = f"item-tooltip-{index + 1}.png"
                    buffer = cleanup.enter_context(BytesIO(image))
                    attachment = discord.File(
                        buffer,
                        filename=filename,
                        description=f"{embed.title}\n{embed.description or ''}"[:1024].strip(),
                    )
                    cleanup.callback(attachment.close)
                    files.append(attachment)
                else:
                    embeds.append(embed)
            if files:
                kwargs["files"] = files
            if embeds:
                kwargs["embeds"] = embeds
            await send(**kwargs)

    async def is_valid(self, message: discord.Message) -> bool:
        # check whether the message was sent in a guild
        if message.guild is None:
            return False
        # check whether the message author isn't a bot
        if message.author.bot:
            return False
        # check whether the bot can send and delete messages in the given channel
        channel_perms = message.channel.permissions_for(message.guild.me)
        if not channel_perms.send_messages:
            return False
        # check whether the cog isn't disabled
        if await self.bot.cog_disabled_in_guild(self, message.guild):
            return False
        # check whether the channel isn't on the ignore list
        if not await self.bot.ignored_channel_or_guild(message):
            return False
        # check whether the message author isn't on allowlist/blocklist
        if not await self.bot.allowed_by_whitelist_blacklist(message.author):
            return False
        return True

    @staticmethod
    def extract_search_string(string: str) -> List[str]:
        # rem whitespace
        string = re.sub(r"\[\s+", "[", string)
        string = re.sub(r"\s+\]", "]", string)

        pattern = r"\[(.*?)\]"  # "[item name]"
        return [match for match in re.findall(pattern, string) if match]

    async def get_embeds(
        self, search_strings: List[str]
    ) -> List[tuple[discord.Embed, Optional[bytes]]]:
        api_client = self.get_blizzard_client("us")

        embeds = []
        for search_string in search_strings[:5]:
            await self.search_for_string(api_client, embeds, search_string)

        return embeds

    async def search_for_string(self, api_client, embeds, search_string):
        search_params = {
            "name.en_US": search_string,
            "orderby": "id",
            "_page": 1,
            "_pageSize": 1000,
        }
        search_methods = [  # Currently only 1 method, but this is for future expansion
            [
                api_client.Retail.GameData.get_spell_search,
                api_client.Retail.GameData.get_spell_media,
                api_client.Retail.GameData.get_spell,
                "spell",
            ],
            [
                api_client.Retail.GameData.get_item_search,
                api_client.Retail.GameData.get_item_media,
                api_client.Retail.GameData.get_item,
                "item",
            ],
        ]
        await self.start_searching(embeds, search_methods, search_params, search_string)

    async def start_searching(self, embeds, search_methods, search_params, search_string):
        for method in search_methods:
            search_method = method[0]
            media_method = method[1]
            description_method = method[2]
            obj_type = method[3]

            try:
                await self.limiter.acquire()
                search_results = await search_method(search_params)
            except (ClientError, asyncio.TimeoutError):
                continue

            for result in search_results["results"]:
                if result["data"]["name"]["en_US"].lower() != search_string.lower():
                    continue
                result_id = result["data"]["id"]
                try:
                    embed = await self.get_or_fetch_embed(
                        media_method, description_method, result, result_id, obj_type
                    )
                except (ClientError, asyncio.TimeoutError, OSError):
                    # Still reply with whatever else was mentioned.
                    log.warning("Could not fetch %s %s", obj_type, result_id, exc_info=True)
                else:
                    embeds.append(embed)
                break

    async def get_or_fetch_embed(
        self, media_method, description_method, result, result_id, obj_type
    ):
        cache_key = (obj_type, result_id)
        embed = self.on_message_cache.get(cache_key)
        if embed is None:
            embed, is_complete = await self.make_embed(
                description_method, media_method, result, obj_type
            )
            if not is_complete:
                return embed
            if len(self.on_message_cache) >= 128:
                del self.on_message_cache[next(iter(self.on_message_cache))]
            self.on_message_cache[cache_key] = embed
        return embed

    async def make_embed(self, description_method, media_method, result, obj_type):
        result_description = await description_method(result["data"]["id"])
        result_icon = await media_method(result["data"]["id"])
        icon_url = result_icon["assets"][0]["value"]
        description = self.generate_description(result_description, obj_type)
        if description and len(description) > 4096:
            description = description[:4095].rstrip() + "…"
        embed = discord.Embed(
            title=result["data"]["name"]["en_US"],
            description=description,
            url=f"https://www.wowhead.com/{obj_type}={result['data']['id']}",
            colour=(
                await self.get_spell_colour(icon_url)
                if obj_type == "spell"
                else self.get_item_rarity_color(result_description.get("quality"))
            ),
        )
        embed.set_thumbnail(url=icon_url)
        image = None
        is_complete = True
        if obj_type == "item" and result_description.get("preview_item"):
            preview = result_description["preview_item"]
            if not preview.get("description") and result_description.get("description"):
                preview = {**preview, "description": result_description["description"]}
            icon_data = None
            try:
                async with self.session.get(icon_url, timeout=5) as response:
                    response.raise_for_status()
                    icon_data = await response.read()
            except (ClientError, asyncio.TimeoutError):
                # Don't cache it like this, the icon could be available next time.
                is_complete = False
                log.debug(
                    "Could not download item icon for %s", result["data"]["id"], exc_info=True
                )
            try:
                image = await asyncio.to_thread(
                    render_item_tooltip,
                    embed.title,
                    str(embed.colour),
                    preview,
                    self.format_sell_price(preview),
                    icon_data,
                )
            except (OSError, ValueError, TypeError):
                log.warning(
                    "Could not render item tooltip for %s", result["data"]["id"], exc_info=True
                )
        return (embed, image), is_complete

    def generate_description(self, description, obj_type):
        if obj_type == "spell":
            return description["description"]
        if obj_type != "item":
            return None

        preview = description.get("preview_item") or {}
        level = (preview.get("level") or {}).get("display_string")
        subclass = (preview.get("item_subclass") or {}).get("name")
        inventory_type = preview.get("inventory_type") or {}
        slot = inventory_type.get("name") if inventory_type.get("type") != "NON_EQUIP" else None
        if preview.get("is_subclass_hidden"):
            subclass = None

        separator = " · "
        weapon = preview.get("weapon") or {}
        weapon_details = (
            (weapon.get(key) or {}).get("display_string")
            for key in ("damage", "attack_speed", "dps")
        )
        identity = (
            f"**{level}**" if level else None,
            (preview.get("name_description") or {}).get("display_string"),
            slot,
            subclass,
        )
        restrictions = (
            (preview.get("binding") or {}).get("name"),
            preview.get("unique_equipped") or preview.get("limit_category"),
        )
        lines = [
            separator.join(filter(None, identity)),
            separator.join(filter(None, restrictions)),
            separator.join(filter(None, weapon_details)),
        ]
        stat_lines = [
            ((stat or {}).get("display") or {}).get("display_string")
            for stat in (
                preview.get("armor"),
                preview.get("shield_block"),
                *(preview.get("stats") or []),
            )
        ]
        stats = list(filter(None, stat_lines))
        lines.extend(separator.join(stats[index : index + 3]) for index in range(0, len(stats), 3))
        for socket in preview.get("sockets") or []:
            lines.append(
                socket.get("display_string") or (socket.get("socket_type") or {}).get("name")
            )
        lines.append(preview.get("socket_bonus"))
        effects = [
            self.highlight_effect_label(spell.get("description"))
            or (spell.get("spell") or {}).get("name")
            for spell in preview.get("spells") or []
        ]
        requirements = [
            requirement.get("display_string")
            for requirement in (preview.get("requirements") or {}).values()
            if isinstance(requirement, dict)
        ]
        flavor = preview.get("description") or description.get("description")

        item_set = preview.get("set") or {}
        set_name = item_set.get("display_string") or (item_set.get("item_set") or {}).get("name")
        piece_names = (
            (piece.get("item") or {}).get("name") for piece in item_set.get("items") or []
        )
        pieces = separator.join(filter(None, piece_names))
        set_lines = [f"**{set_name}**" if set_name else None, f"*{pieces}*" if pieces else None]
        set_lines.extend(
            self.highlight_effect_label(effect.get("display_string"))
            for effect in item_set.get("effects") or []
        )

        durability = (preview.get("durability") or {}).get("display_string")
        details = separator.join(filter(None, (durability, self.format_sell_price(preview))))
        sections = [
            "\n".join(filter(None, lines)),
            "\n".join(filter(None, effects)),
            "\n".join(filter(None, set_lines)),
            "\n".join(filter(None, (*requirements, details, f"*{flavor}*" if flavor else None))),
        ]
        return "\n\n".join(filter(None, sections)) or None

    @staticmethod
    def format_sell_price(preview):
        sell_price = (preview.get("sell_price") or {}).get("display_strings") or {}
        coins = " ".join(
            f"{sell_price[coin]}{suffix}"
            for coin, suffix in (("gold", "g"), ("silver", "s"), ("copper", "c"))
            if sell_price.get(coin) not in (None, "", "0", 0)
        )
        return f"{sell_price['header']} {coins}" if sell_price.get("header") and coins else None

    @staticmethod
    def highlight_effect_label(text: Optional[str]) -> Optional[str]:
        if not text:
            return text
        return re.sub(r"^(Equip|Use|Chance on hit|\(\d+\) Set)\s*:", r"**\1:**", text)

    async def get_spell_colour(self, url: str) -> discord.Color:
        """Get the average colour of an image by averaging the RGB values of all pixels."""
        async with self.session.get(url) as response:
            img = BytesIO(await response.read())
        img.seek(0)

        image = Image.open(img)
        width, height = image.size

        total_r = total_g = total_b = 0
        for x, y in itertools.product(range(width), range(height)):
            r, g, b = image.getpixel((x, y))
            total_r += r
            total_g += g
            total_b += b

        pixels = width * height
        avg_r = total_r // pixels
        avg_g = total_g // pixels
        avg_b = total_b // pixels
        return discord.Color.from_rgb(avg_r, avg_g, avg_b)

    def get_item_rarity_color(self, rarity: Optional[dict]) -> discord.Color:
        if not rarity:
            return discord.Color.blurple()
        else:
            rarity = rarity["type"]
        if rarity.lower() == "poor":
            return discord.Color.from_str("#9d9d9d")
        if rarity.lower() == "common":
            return discord.Color.from_str("#ffffff")
        if rarity.lower() == "uncommon":
            return discord.Color.from_str("#1eff00")
        if rarity.lower() == "rare":
            return discord.Color.from_str("#0070dd")
        if rarity.lower() == "epic":
            return discord.Color.from_str("#a335ee")
        if rarity.lower() == "legendary":
            return discord.Color.from_str("#ff8000")
        if rarity.lower() == "artifact":
            return discord.Color.from_str("#e6cc80")
        if rarity.lower() == "heirloom":
            return discord.Color.from_str("#00ccff")
        if rarity.lower() == "wow_token":
            return discord.Color.from_str("#00ccff")
        return discord.Color.blurple()
