from __future__ import annotations

import contextlib
import math
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING

import discord
from redbot.core import commands
from redbot.core.i18n import Translator

from .stations import Mode, RadioError, Station, emoji_name

if TYPE_CHECKING:
    from .gtaradio import GTARadio

_ = Translator("GTARadio", __file__)

# Discord allows 40 components in a message, and every station needs 3 of them.
STATIONS_PER_PAGE = 9
SECONDS_UNTIL_TIMEOUT = 600

PLAY = "\N{BLACK RIGHT-POINTING TRIANGLE}\N{VARIATION SELECTOR-16}"
STOP = "\N{BLACK SQUARE FOR STOP}\N{VARIATION SELECTOR-16}"
BACK = "\N{LEFTWARDS ARROW WITH HOOK}\N{VARIATION SELECTOR-16}"
PREVIOUS_PAGE = "\N{LEFTWARDS BLACK ARROW}\N{VARIATION SELECTOR-16}"
NEXT_PAGE = "\N{BLACK RIGHTWARDS ARROW}\N{VARIATION SELECTOR-16}"


@dataclass
class Game:
    name: str  # The same name as in stations.json
    label: str
    color: int


GAME_GROUPS = {
    "Modern": [
        Game("GTA 6", "GTA 6", 0xFF5FA2),
        Game("GTA 5", "GTA 5", 0x5FAE4B),
        Game("GTA Online", "GTA Online", 0x3F8FD6),
        Game("GTA 4", "GTA 4", 0xC9A46B),
    ],
    "Classics": [
        Game("GTA San Andreas", "San Andreas", 0xE08A2E),
        Game("GTA Vice City", "Vice City", 0xF25FB5),
        Game("GTA 3", "GTA 3", 0x8FA3B8),
    ],
    "Handheld": [
        Game("GTA Chinatown Wars", "Chinatown Wars", 0xD6322F),
        Game("GTA Vice City Stories", "Vice City Stories", 0x36B5C9),
        Game("GTA Liberty City Stories", "Liberty City Stories", 0xB8483A),
    ],
    "Top-down": [
        Game("GTA Advance", "GTA Advance", 0xD9B13B),
        Game("GTA 2", "GTA 2", 0x9A6BD6),
        Game("GTA London", "GTA London", 0xC8414B),
        Game("GTA 1", "GTA 1", 0xE0C22E),
    ],
}


def find_game(name: str) -> Game | None:
    for games in GAME_GROUPS.values():
        for game in games:
            if game.name.lower() == name.lower():
                return game
    return None


class Picker(discord.ui.LayoutView):
    """A message with buttons to pick a game and then one of its stations."""

    def __init__(self, cog: GTARadio, ctx: commands.Context):
        super().__init__(timeout=SECONDS_UNTIL_TIMEOUT)
        self.cog = cog
        self.ctx = ctx
        self.message: discord.Message | None = None
        self.game: Game | None = None
        self.stations: list[Station] = []
        self.page = 0
        self.mode: Mode = "everything"

    async def start(self, game: Game | None = None):
        """Send the picker. It starts with the games, unless a game is given."""
        if game is None:
            self.show_games()
        else:
            await self.load_stations(game)
            self.show_stations()
        self.message = await self.ctx.send(view=self, ephemeral=True)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.ctx.author.id:
            return True
        await interaction.response.send_message(
            _("Only the person who opened this can use it."), ephemeral=True
        )
        return False

    async def on_timeout(self):
        for item in self.walk_children():
            if isinstance(item, discord.ui.Button):
                item.disabled = True
        # The message may be deleted, or too old to edit.
        with contextlib.suppress(discord.HTTPException):
            await self.message.edit(view=self)

    # These methods draw the screens.

    def show_games(self):
        container = discord.ui.Container()
        for group, games in GAME_GROUPS.items():
            if container.children:
                container.add_item(discord.ui.Separator())
            container.add_item(discord.ui.TextDisplay(f"-# **{group}**"))
            row = discord.ui.ActionRow()
            for game in games:
                row.add_item(
                    self.make_button(
                        partial(self.pick_game, game),
                        label=game.label,
                        emoji=self.cog.emojis.get(emoji_name(game.name)),
                    )
                )
            container.add_item(row)
        self.show(container)

    def show_stations(self):
        container = discord.ui.Container(accent_color=self.game.color)
        logo = self.cog.emojis.get(emoji_name(self.game.name), "")
        container.add_item(discord.ui.TextDisplay(f"## {logo} {self.game.label}"))
        container.add_item(discord.ui.Separator())

        first = self.page * STATIONS_PER_PAGE
        for station in self.stations[first : first + STATIONS_PER_PAGE]:
            play_button = self.make_button(partial(self.pick_station, station), emoji=PLAY)
            container.add_item(
                discord.ui.Section(self.describe_station(station), accessory=play_button)
            )

        container.add_item(discord.ui.Separator())
        row = discord.ui.ActionRow(self.make_button(self.back_to_games, emoji=BACK))
        pages = math.ceil(len(self.stations) / STATIONS_PER_PAGE)
        if pages > 1:
            is_first = self.page == 0
            is_last = self.page == pages - 1
            row.add_item(
                self.make_button(self.previous_page, emoji=PREVIOUS_PAGE, disabled=is_first)
            )
            row.add_item(discord.ui.Button(label=f"{self.page + 1} / {pages}", disabled=True))
            row.add_item(self.make_button(self.next_page, emoji=NEXT_PAGE, disabled=is_last))
        container.add_item(row)
        self.show(container)

    def show_now_playing(self, station: Station, channel: discord.abc.GuildChannel):
        container = discord.ui.Container(accent_color=self.game.color)
        # A thumbnail would cut off the sides of wide logos, but an emoji doesn't.
        logo = self.cog.emojis.get(station.emoji_name, "")
        text = f"# {logo} {station.name}\n{self.game.label}\n-# {channel.mention}"
        container.add_item(discord.ui.TextDisplay(text))
        container.add_item(discord.ui.Separator())

        modes: dict[Mode, str] = {
            "everything": _("Everything"),
            "no ads": _("No ads"),
            "only music": _("Only music"),
        }
        mode_row = discord.ui.ActionRow()
        for mode, label in modes.items():
            style = discord.ButtonStyle.secondary
            if mode == self.mode:
                style = discord.ButtonStyle.primary
            mode_row.add_item(
                self.make_button(partial(self.pick_mode, station, mode), label=label, style=style)
            )
        container.add_item(mode_row)
        container.add_item(
            discord.ui.ActionRow(
                self.make_button(self.back_to_stations, emoji=BACK),
                self.make_button(self.stop_radio, emoji=STOP, style=discord.ButtonStyle.danger),
            )
        )
        self.show(container)

    def show(self, container: discord.ui.Container):
        """Replace what is on the screen."""
        self.clear_items()
        self.add_item(container)

    @staticmethod
    def make_button(callback, **options) -> discord.ui.Button:
        button = discord.ui.Button(**options)
        button.callback = callback
        return button

    def describe_station(self, station: Station) -> str:
        """Get the text for a station: its logo, its name and the song on air."""
        logo = self.cog.emojis.get(station.emoji_name, "")
        song = station.song_at(station.live_position())
        if song:
            on_air = f"\N{EIGHTH NOTE} {discord.utils.escape_markdown(song)}"
        elif station.songs:
            on_air = _("Ads or hosts")
        else:
            on_air = _("No song info")
        return f"{logo} **{station.name}**\n-# {on_air}"

    async def load_stations(self, game: Game):
        self.game = game
        self.page = 0
        self.stations = [
            station
            for station in self.cog.stations
            if station.game == game.name and await self.cog.is_available(station)
        ]
        # Sort by name, but put the stations without song info last.
        self.stations.sort(key=lambda station: (not station.songs, station.name.lower()))

    # These methods run when a button is pressed.

    async def pick_game(self, game: Game, interaction: discord.Interaction):
        await self.load_stations(game)
        self.show_stations()
        await interaction.response.edit_message(view=self)

    async def previous_page(self, interaction: discord.Interaction):
        self.page -= 1
        self.show_stations()
        await interaction.response.edit_message(view=self)

    async def next_page(self, interaction: discord.Interaction):
        self.page += 1
        self.show_stations()
        await interaction.response.edit_message(view=self)

    async def back_to_games(self, interaction: discord.Interaction):
        self.show_games()
        await interaction.response.edit_message(view=self)

    async def back_to_stations(self, interaction: discord.Interaction):
        self.show_stations()
        await interaction.response.edit_message(view=self)

    async def pick_mode(self, station: Station, mode: Mode, interaction: discord.Interaction):
        self.mode = mode
        await self.pick_station(station, interaction)

    async def pick_station(self, station: Station, interaction: discord.Interaction):
        # Loading a station can take longer than the 3 seconds that Discord allows.
        await interaction.response.defer()
        try:
            if interaction.user.voice is None:
                raise RadioError(_("Join a voice channel first, then press play again."))
            player = await self.cog.start_station(interaction.user, station, self.mode)
        except RadioError as error:
            await interaction.followup.send(str(error), ephemeral=True)
            return
        self.show_now_playing(station, player.channel)
        await interaction.edit_original_response(view=self)

    async def stop_radio(self, interaction: discord.Interaction):
        await interaction.response.defer()
        player = self.cog.pylav.get_player(interaction.guild.id)
        if player is not None:
            await player.stop(requester=interaction.user)
        self.show_stations()
        await interaction.edit_original_response(view=self)
