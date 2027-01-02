import asyncio
import logging

import aiohttp
import discord
from discord import app_commands
from discord.ext import tasks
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

from .picker import Picker, find_game
from .stations import Mode, NowPlaying, RadioError, Station, load_stations

log = logging.getLogger("red.karlo-cogs.gtaradio")
_ = Translator("GTARadio", __file__)

MAX_AUTOCOMPLETE_CHOICES = 25
SECONDS_BETWEEN_UPDATES = 0.5


@cog_i18n(_)
class GTARadio(commands.Cog):
    """Listen to the radio stations from the Grand Theft Auto games."""

    def __init__(self, bot: Red):
        self.bot = bot
        self.stations = load_stations(bundled_data_path(self))
        self.now_playing: dict[int, NowPlaying] = {}  # The keys are server IDs
        self.emojis: dict[str, discord.Emoji] = {}  # The logos. The keys are emoji names

    async def cog_load(self):
        self.update_loop.start()
        self.load_emojis.start()

    async def cog_unload(self):
        self.load_emojis.cancel()
        self.update_loop.cancel()

    async def red_delete_data_for_user(self, **kwargs):
        """This cog doesn't store any user data."""
        return

    @commands.hybrid_command()
    @commands.guild_only()
    @commands.bot_has_permissions(embed_links=True)
    @invoker_is_dj()
    @app_commands.describe(
        game="The game the station is from",
        station="The station to play",
        mode="What to play: everything, no ads, or only music without hosts (default: everything)",
    )
    async def gtaradio(
        self,
        ctx: commands.Context,
        game: str | None = None,
        station: str | None = None,
        mode: Mode = "everything",
    ):
        """Play a radio station from a Grand Theft Auto game.

        Use the command on its own to pick a station with buttons.

        The mode can be one of these:
        - `everything` - the whole station. This is the default.
        - `no ads` - skip the ads, but keep the hosts and news.
        - `only music` - skip everything that isn't a song.

        Put the names and the mode in quotes if you don't use the slash command.

        **Examples:**
        - `[p]gtaradio` - pick a game and a station
        - `[p]gtaradio "GTA Vice City"` - pick a station from this game
        - `[p]gtaradio "GTA Vice City" "Flash FM"`
        - `[p]gtaradio "GTA Vice City" "Flash FM" "only music"`
        """
        await ctx.defer(ephemeral=True)

        if station is None:
            chosen_game = find_game(game) if game else None
            if game and chosen_game is None:
                await self.send_message(ctx, _("I don't know that game. Pick one from the list."))
                return
            await Picker(self, ctx).start(chosen_game)
            return

        chosen_station = self.find_station(game, station)
        if chosen_station is None or not await self.is_available(chosen_station):
            await self.send_message(ctx, _("I don't know that station. Pick one from the list."))
            return

        try:
            await self.start_station(ctx.author, chosen_station, mode)
        except RadioError as error:
            await self.send_message(ctx, str(error))
            return

        text = _("Now playing **{station}** from {game}.").format(
            station=chosen_station.name, game=chosen_station.game
        )
        if mode != "everything" and chosen_station.in_mode(mode) == chosen_station:
            text += "\n" + _("I don't know what to skip on this station, so I'll play it all.")
        await self.send_message(ctx, text, thumbnail=chosen_station.logo_url)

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
            if station.game.lower() != game.lower() or current.lower() not in station.name.lower():
                continue
            if await self.is_available(station):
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

        # Keep the mode that this server chose.
        now_playing = self.now_playing.get(player.guild.id)
        if now_playing and now_playing.station.url == station.url:
            station = now_playing.station

        # PyLav has already started the next track by now, if there is one.
        # Leave it alone if a member queued it. If PyLav's autoplay picked it,
        # the bot is the requester, and the station should play instead.
        next_track = player.current
        if next_track and next_track.requester_id != self.bot.user.id:
            return

        if not await self.play_station(player, station, player.guild.me):
            log.warning("Could not continue %s in guild %s", station.name, player.guild.id)

    @commands.command()
    @commands.is_owner()
    async def gtaradiowipe(self, ctx: commands.Context):
        """Delete the logos that this cog uploaded as emojis of the bot.

        The cog uploads them again the next time it loads.
        """
        self.load_emojis.cancel()
        names = {path.stem for path in (bundled_data_path(self) / "logos").glob("*.webp")}
        names.update(station.emoji_name for station in self.stations if station.logo_url)

        deleted = 0
        async with ctx.typing():
            for emoji in await self.bot.fetch_application_emojis():
                if emoji.name in names:
                    await emoji.delete()
                    self.emojis.pop(emoji.name, None)
                    deleted += 1
        await ctx.send(_("Deleted {number} logos.").format(number=deleted))

    @tasks.loop(count=1)
    async def load_emojis(self):
        """Upload the logos as emojis of the bot, because buttons can't show other pictures."""
        await self.bot.wait_until_red_ready()
        for emoji in await self.bot.fetch_application_emojis():
            self.emojis[emoji.name] = emoji

        for path in (bundled_data_path(self) / "logos").glob("*.webp"):
            if path.stem not in self.emojis:
                await self.upload_emoji(path.stem, path.read_bytes())

        # The newest games are last in the list, but their logos should be uploaded first.
        missing = [
            station
            for station in reversed(self.stations)
            if station.logo_url and station.emoji_name not in self.emojis
        ]
        if not missing:
            return
        log.info("Uploading %s station logos. This can take a while.", len(missing))
        async with aiohttp.ClientSession() as session:
            for station in missing:
                try:
                    async with session.get(station.logo_url, raise_for_status=True) as response:
                        image = await response.read()
                except (aiohttp.ClientError, asyncio.TimeoutError):
                    log.warning("Could not get the logo of %s", station.name)
                    continue
                await self.upload_emoji(station.emoji_name, image)
        log.info("Finished uploading the station logos.")

    async def upload_emoji(self, name: str, image: bytes):
        try:
            self.emojis[name] = await self.bot.create_application_emoji(name=name, image=image)
        except (discord.HTTPException, ValueError):
            log.warning("Could not upload the emoji %s", name, exc_info=True)

    @tasks.loop(seconds=SECONDS_BETWEEN_UPDATES)
    async def update_loop(self):
        """Skip parts of a station if needed, and show the song that is playing."""
        for guild_id, now_playing in list(self.now_playing.items()):
            try:
                await self.update_station(guild_id, now_playing)
            except Exception:
                # Don't let a problem in one server stop the loop for all of them.
                log.exception("Could not update the station in guild %s", guild_id)

    async def update_station(self, guild_id: int, now_playing: NowPlaying):
        player = self.pylav.get_player(guild_id)
        if player is None:
            # The bot has left the voice channel.
            self.now_playing.pop(guild_id, None)
            return
        if player.paused or player.current is None:
            return
        station = now_playing.station
        if await player.current.uri() != station.url:
            return

        # PyLav changes the position when a speed effect is on, so change it back.
        # It uses milliseconds, and we use seconds.
        position = player.timescale.reverse_position(await player.position()) / 1000
        # Right after a start or a jump, PyLav can briefly report a wrong position.
        if position < now_playing.start or position >= station.length - 1:
            return

        # If a part to skip starts before the next update, wait for it, so that we jump on time.
        time_left = station.time_until_skip(position)
        if time_left is not None and time_left < SECONDS_BETWEEN_UPDATES:
            await asyncio.sleep(time_left)
            # Check everything again, because someone may have paused or changed the station.
            await self.update_station(guild_id, now_playing)
            return

        new_position = station.after_skip(position)
        if new_position != position:
            if new_position >= station.length:
                # Nothing is left to play, so start over.
                new_position = station.live_position()
            now_playing.start = new_position
            await player.seek(
                player.timescale.adjust_position(new_position * 1000), requester=player.guild.me
            )
            return

        # Wait a moment after a start, so that other cogs can handle the new track first.
        song = station.song_at(position)
        if song != now_playing.song and position >= now_playing.start + 2:
            now_playing.song = song
            self.show_song(player, station, song)

    def show_song(self, player: Player, station: Station, song: str | None):
        """Show the song in the name of the track that is playing."""
        track = player.current
        renamed_track = self.add_station_info(track.encoded, station, song)
        # PyLav has no public way to rename a track while it plays.
        # This only changes the name that PyLav shows. The audio isn't touched.
        track._processed = decode_track(renamed_track)
        # Tell other cogs, such as PyLavChannelStatus, that the name has changed.
        self.bot.dispatch("gtaradio_song_change", player)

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

    @staticmethod
    async def is_available(station: Station) -> bool:
        """Check that a local recording is there. The other stations are always listed."""
        if not station.is_local:
            return True
        query = await Query.from_string(station.url)
        return query.is_local

    async def start_station(self, member: discord.Member, station: Station, mode: Mode) -> Player:
        """Play a station for a member. Raises RadioError if that isn't possible."""
        player = self.pylav.get_player(member.guild.id)
        if player is None:
            player = await self.connect(member)
        if not await self.play_station(player, station.in_mode(mode), member):
            raise RadioError(
                _(
                    "I couldn't load this station. The website may be down, "
                    "or my Lavalink node may not allow HTTP links."
                )
            )
        return player

    async def connect(self, member: discord.Member) -> Player:
        """Join a voice channel. Raises RadioError if that isn't possible."""
        # Server admins can make PyLav always use the same voice channel.
        config = self.pylav.player_config_manager.get_config(member.guild.id)
        channel = member.guild.get_channel(await config.fetch_forced_channel_id())
        if channel is None and member.voice:
            channel = member.voice.channel
        if channel is None:
            raise RadioError(_("You need to be in a voice channel."))

        permissions = channel.permissions_for(member.guild.me)
        if not permissions.connect or not permissions.speak:
            raise RadioError(
                _("I don't have permission to connect or speak in {channel}.").format(
                    channel=channel.mention
                )
            )
        return await self.pylav.connect_player(requester=member, channel=channel)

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

        position = station.live_position()
        await player.play(
            track=track,
            query=query,
            requester=requester,
            start_time=int(position * 1000),  # PyLav uses milliseconds
        )
        self.now_playing[player.guild.id] = NowPlaying(station, start=position)
        return True

    @staticmethod
    def add_station_info(encoded_track: str, station: Station, song: str | None = None) -> str:
        """Add the station's name, game, logo and current song to a track.

        The recordings have no title, so PyLav would show "Unknown title".
        Lavalink keeps the title inside the encoded track, so we have to encode it again.
        """
        track = decode_track(encoded_track)
        # For a local recording, Lavalink uses the full path. Our shorter path hides it.
        uri = station.url if station.is_local else track.info.uri
        # PyLav shows a track as "title - author".
        author = f"{station.game} - {song}" if song else station.game
        return encode_track(
            title=station.name,
            author=author,
            artworkUrl=station.logo_url,
            length=track.info.length,
            identifier=track.info.identifier,
            isStream=track.info.isStream,
            uri=uri,
            sourceName=track.info.sourceName,
            probe=track.pluginInfo.probeInfo,
        )

    async def send_message(self, ctx: commands.Context, text: str, thumbnail: str | None = None):
        embed = await self.pylav.construct_embed(
            description=text, thumbnail=thumbnail, messageable=ctx
        )
        await ctx.send(embed=embed, ephemeral=True)
