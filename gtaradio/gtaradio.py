import logging

import discord
from discord import app_commands
from pylav.events.track import TrackEndEvent
from pylav.extension.red.utils.decorators import invoker_is_dj
from pylav.nodes.api.responses.rest_api import TrackResponse
from pylav.players.player import Player
from pylav.players.query.obj import Query
from pylav.players.tracks.decoder import decode_track
from pylav.players.tracks.encoder import encode_track
from redbot.core import commands
from redbot.core.bot import Red
from redbot.core.data_manager import bundled_data_path
from redbot.core.i18n import Translator, cog_i18n

from .stations import Station, load_stations

log = logging.getLogger("red.karlo-cogs.gtaradio")
_ = Translator("GTARadio", __file__)

MAX_AUTOCOMPLETE_CHOICES = 25


@cog_i18n(_)
class GTARadio(commands.Cog):
    """Listen to the radio stations from the Grand Theft Auto games."""

    def __init__(self, bot: Red):
        self.bot = bot
        self.stations = load_stations(bundled_data_path(self) / "stations.json")

    async def red_delete_data_for_user(self, **kwargs):
        """This cog doesn't store any user data."""
        return

    @commands.hybrid_command()
    @commands.guild_only()
    @commands.bot_has_permissions(embed_links=True)
    @invoker_is_dj()
    @app_commands.describe(game="The game the station is from", station="The station to play")
    async def gtaradio(self, ctx: commands.Context, game: str, *, station: str):
        """Play a radio station from a Grand Theft Auto game.

        Put the name of the game in quotes if you don't use the slash command.

        **Example:**
        - `[p]gtaradio "GTA Vice City" Flash FM`
        """
        await ctx.defer(ephemeral=True)

        chosen_station = self.find_station(game, station)
        if chosen_station is None:
            await self.send_message(ctx, _("I don't know that station. Pick one from the list."))
            return

        player = self.pylav.get_player(ctx.guild.id)
        if player is None:
            player = await self.connect(ctx)
        if player is None:
            return  # connect() has already told the user why

        if not await self.play_station(player, chosen_station, ctx.author):
            await self.send_message(
                ctx,
                _(
                    "I couldn't load this station. The website may be down, "
                    "or my Lavalink node may not allow HTTP links."
                ),
            )
            return

        await self.send_message(
            ctx,
            _("Now playing **{station}** from {game}.").format(
                station=chosen_station.name, game=chosen_station.game
            ),
            thumbnail=chosen_station.logo_url,
        )

    @gtaradio.autocomplete("game")
    async def autocomplete_game(self, interaction: discord.Interaction, current: str):
        games = []
        for station in self.stations:
            if station.game not in games and current.lower() in station.game.lower():
                games.append(station.game)
        return [
            app_commands.Choice(name=game, value=game) for game in games[:MAX_AUTOCOMPLETE_CHOICES]
        ]

    @gtaradio.autocomplete("station")
    async def autocomplete_station(self, interaction: discord.Interaction, current: str):
        game = interaction.namespace.game or ""
        names = []
        for station in self.stations:
            if station.game.lower() == game.lower() and current.lower() in station.name.lower():
                names.append(station.name)
        return [
            app_commands.Choice(name=name, value=name) for name in names[:MAX_AUTOCOMPLETE_CHOICES]
        ]

    @commands.Cog.listener()
    async def on_pylav_track_end_event(self, event: TrackEndEvent):
        """Keep the station playing when its recording ends."""
        if event.reason != "finished":
            return
        station = self.find_station_by_url(await event.track.uri())
        if station is None:
            return
        player = event.player
        if await self.bot.cog_disabled_in_guild(self, player.guild):
            return

        # PyLav has already started the next track by now, if there is one.
        # Leave it alone if a member queued it. If PyLav's autoplay picked it,
        # the bot is the requester, and the station should play instead.
        next_track = player.current
        if next_track and next_track.requester_id != self.bot.user.id:
            return

        if not await self.play_station(player, station, player.guild.me):
            log.warning("Could not continue %s in guild %s", station.name, player.guild.id)

    def find_station(self, game: str, name: str) -> Station | None:
        for station in self.stations:
            if station.game.lower() == game.lower() and station.name.lower() == name.lower():
                return station
        return None

    def find_station_by_url(self, url: str) -> Station | None:
        for station in self.stations:
            if station.url == url:
                return station
        return None

    async def connect(self, ctx: commands.Context) -> Player | None:
        """Join a voice channel. Tells the user and returns None if that isn't possible."""
        # Server admins can make PyLav always use the same voice channel.
        config = self.pylav.player_config_manager.get_config(ctx.guild.id)
        channel = ctx.guild.get_channel(await config.fetch_forced_channel_id())
        if channel is None and ctx.author.voice:
            channel = ctx.author.voice.channel
        if channel is None:
            await self.send_message(ctx, _("You need to be in a voice channel."))
            return None

        permissions = channel.permissions_for(ctx.guild.me)
        if not permissions.connect or not permissions.speak:
            await self.send_message(
                ctx,
                _("I don't have permission to connect or speak in {channel}.").format(
                    channel=channel.mention
                ),
            )
            return None
        return await self.pylav.connect_player(requester=ctx.author, channel=channel)

    async def play_station(
        self, player: Player, station: Station, requester: discord.Member
    ) -> bool:
        """Play a station from its live position. Returns False if it can't be loaded."""
        query = await Query.from_string(station.url)
        # Skip the cache, so that we notice when the recording is gone from the website.
        response = await self.pylav.search_query(query, bypass_cache=True, player=player)
        if not isinstance(response, TrackResponse):
            return False
        track = self.add_station_info(response.data.encoded, station)

        # PyLav uses milliseconds.
        position = station.live_position()
        end = station.next_skip(position)
        await player.play(
            track=track,
            query=query,
            requester=requester,
            start_time=position * 1000,
            end_time=end * 1000 if end else None,
        )
        return True

    @staticmethod
    def add_station_info(encoded_track: str, station: Station) -> str:
        """Add the station's name, game and logo to a track.

        The recordings have no title, so PyLav would show "Unknown title".
        Lavalink keeps the title inside the encoded track, so we have to encode it again.
        """
        track = decode_track(encoded_track)
        return encode_track(
            title=station.name,
            author=station.game,
            artworkUrl=station.logo_url,
            length=track.info.length,
            identifier=track.info.identifier,
            isStream=track.info.isStream,
            uri=track.info.uri,
            sourceName=track.info.sourceName,
            probe=track.pluginInfo.probeInfo,
        )

    async def send_message(self, ctx: commands.Context, text: str, thumbnail: str | None = None):
        embed = await self.pylav.construct_embed(
            description=text, thumbnail=thumbnail, messageable=ctx
        )
        await ctx.send(embed=embed, ephemeral=True)
