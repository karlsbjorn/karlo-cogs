"""Private chart navigation for the permanent Mythic+ scoreboard."""

import asyncio
import io
import logging
import time
from weakref import WeakSet

import discord
from redbot.core.i18n import Translator, get_locale, set_contextual_locales_from_guild

from .score_charts import Chart, Season, titles

_ = Translator("WoWTools", __file__)
log = logging.getLogger("red.karlo-cogs.wowtools")
BUTTON_ID = "wowtools:scoreboard:stats"
DEFAULTS = {"heat": 12, "race": 8, "rank": 8, "winners": 1}


def select_options(mode=None):
    return [
        discord.SelectOption(label=label, value=key, default=key == mode)
        for key, label in titles().items()
    ]


class Statistics(discord.ui.View):
    """One persistent dispatcher for all public boards, independent of their refreshes."""

    def __init__(self, cog):
        super().__init__(timeout=None)
        self.cog = cog
        self.rosters = {}
        self.cache = {}
        self.cooldowns = {}
        self.private_views = WeakSet()
        button = self.stats_button()
        button.callback = self.open_chart
        self.add_item(button)

    def stop(self):
        for view in list(self.private_views):
            view.stop()
        super().stop()

    @staticmethod
    def stats_button():
        return discord.ui.Button(
            custom_id=BUTTON_ID,
            label=_("Extra stats"),
            style=discord.ButtonStyle.primary,
        )

    async def file(self, guild, mode="heat", weeks=12):
        config = self.cog.config.guild(guild)
        region = await config.region()
        guild_name = await config.real_guild_name()
        blacklist = set(await config.scoreboard_blacklist())
        if guild.id not in self.rosters:
            # A user can click the button before the first post-restart refresh.
            await self.cog._get_dungeon_scores(
                guild_name,
                20,
                await config.realm(),
                region,
                list(blacklist),
                False,
                guild,
            )
        raw = self.cog.prune_not_current_season(await config.scoreboard_chart_score_cache())
        now = int(time.time())
        history = {}
        for name in self.rosters[guild.id]:
            if name.lower() in blacklist:
                continue
            points = sorted((int(t), v) for t, v in raw.get(name, {}).items() if int(t) <= now)
            if points:
                history[name] = points
        season = Season(history, region, now)
        # A reset, day change, roster reorder or new observation invalidates all charts.
        key = (now // 86400, season.reset, get_locale(), guild_name, list(history), history)
        previous, images = self.cache.get(guild.id, (None, {}))
        if key != previous:
            images = {}
            self.cache[guild.id] = (key, images)
        if (mode, weeks) not in images:
            chart = Chart(season, mode, weeks, guild_name)
            images[mode, weeks] = await asyncio.to_thread(chart.render)
        return discord.File(io.BytesIO(images[mode, weeks]), filename=f"mythic-{mode}.png")

    async def open_chart(self, interaction):
        await self.show(interaction, "winners", DEFAULTS["winners"])

    async def show(self, interaction, mode, weeks, *, private=False):
        if private and not interaction.message.flags.ephemeral:
            return
        await interaction.response.defer(ephemeral=True, thinking=not private)
        guild = interaction.guild
        try:
            await set_contextual_locales_from_guild(self.cog.bot, guild)
            message_id = await self.cog.config.guild(guild).scoreboard_message()
            if (
                not message_id
                or (not private and message_id != interaction.message.id)
                or await self.cog.bot.cog_disabled_in_guild(self.cog, guild)
            ):
                await interaction.followup.send(
                    _("This scoreboard is no longer active."), ephemeral=True
                )
                return
            now = time.monotonic()
            self.cooldowns = {k: v for k, v in self.cooldowns.items() if v > now}
            # Opening the panel shouldn't delay the first private selection.
            cooldown_key = (interaction.user.id, private)
            if cooldown_key in self.cooldowns:
                await interaction.followup.send(
                    _("Please wait a few seconds between charts."), ephemeral=True
                )
                return
            self.cooldowns[cooldown_key] = now + 3
            file = await self.file(guild, mode, weeks)
            view = PrivateCharts(self, mode, weeks)
            self.private_views.add(view)
            if private:
                await interaction.edit_original_response(attachments=[file], view=view)
            else:
                await interaction.followup.send(file=file, view=view, ephemeral=True)
        except Exception:
            log.exception("Failed to display Mythic+ statistics in guild %s", guild.id)
            await interaction.followup.send(
                _("Could not load statistics. Please try again later."), ephemeral=True
            )


class PrivateCharts(discord.ui.View):
    def __init__(self, stats, mode, weeks):
        super().__init__(timeout=600)
        self.stats = stats
        self.mode = mode
        menu = discord.ui.Select(options=select_options(mode))
        menu.callback = self.change_chart
        self.add_item(menu)
        if mode == "milestones":
            return
        if mode == "winners":
            ranges = {1: _("This week"), 2: _("Last week")}
        else:
            ranges = {n: _("Last {n} weeks").format(n=n) for n in (4, 8, 12)}
            if mode not in ("heat", "rank"):
                ranges[0] = _("Full season")
        period = discord.ui.Select(
            options=[
                discord.SelectOption(label=label, value=str(n), default=n == weeks)
                for n, label in ranges.items()
            ]
        )
        period.callback = self.change_period
        self.add_item(period)

    async def change_chart(self, interaction):
        mode = interaction.data["values"][0]
        await self.stats.show(interaction, mode, DEFAULTS.get(mode, 0), private=True)

    async def change_period(self, interaction):
        await self.stats.show(
            interaction, self.mode, int(interaction.data["values"][0]), private=True
        )
