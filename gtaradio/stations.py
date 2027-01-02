import json
import re
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal

Mode = Literal["everything", "no ads", "only music"]


class RadioError(Exception):
    """Something went wrong, and the user should see the message."""


@dataclass
class Station:
    """A radio station. All times are in seconds."""

    game: str
    name: str
    file_id: str
    logo: str
    length: int
    # The lists below are parts of the recording, as [start, end] pairs in order.
    # Parts that are never played:
    skip: list[list[float]]
    # Ads and promos:
    ads: list[list[float]]
    # Everything that isn't music, such as ads, hosts and news:
    not_music: list[list[float]]
    # Songs, as [start, end, name]. Empty if we don't know them:
    songs: list[list]
    # The recording isn't on the website. It has to be in PyLav's music folder:
    is_local: bool = False

    @property
    def url(self) -> str:
        if self.is_local:
            return f"{self.game}/{self.name}.m4a"  # The path inside the music folder
        return f"https://audio.gtamusic.fun/stations/{self.file_id}.m4a"

    @property
    def logo_url(self) -> str | None:
        if not self.logo:
            return None
        return f"https://gtamusic.fun{self.logo}"

    @property
    def emoji_name(self) -> str:
        # For example, "/logos/vc/flash-fm.webp" becomes "gta_vc_flash_fm".
        name = self.logo.removeprefix("/logos/").removesuffix(".webp")
        return emoji_name(f"gta {name}")

    def in_mode(self, mode: Mode) -> "Station":
        """Get a copy of this station that skips what the mode leaves out."""
        if mode == "no ads":
            return self.without_ads()
        if mode == "only music":
            return self.only_music()
        return self

    def without_ads(self) -> "Station":
        """Get a copy of this station that also skips the ads."""
        return replace(self, skip=sorted(self.skip + self.ads))

    def only_music(self) -> "Station":
        """Get a copy of this station that also skips everything that isn't music."""
        return replace(self, skip=sorted(self.skip + self.not_music))

    def live_position(self) -> float:
        """Get the position in the recording that is "on air" right now.

        The recording repeats forever, so the position only depends on the clock.
        This is how the website does it too.
        """
        playable_length = self.length
        for start, end in self.skip:
            playable_length -= end - start

        position = int(time.time()) % playable_length
        for start, end in self.skip:
            if position >= start:
                position += end - start
        return position

    def after_skip(self, position: float) -> float:
        """Get the end of the skipped part at this position.

        Returns the same position if it isn't inside a skipped part.
        """
        for start, end in self.skip:
            if start <= position < end:
                position = end
        return position

    def time_until_skip(self, position: float) -> float | None:
        """Get the seconds until the next skipped part, or None if there isn't one."""
        for start, _end in self.skip:
            if start > position:
                return start - position
        return None

    def song_at(self, position: float) -> str | None:
        """Get the name of the song at this position, or None if there isn't one."""
        for start, end, name in self.songs:
            if start <= position < end:
                return name
        return None


@dataclass
class NowPlaying:
    """What a server is listening to."""

    station: Station
    # The position we last started at or jumped to, in seconds.
    start: float
    # The song shown in the name of the track.
    song: str | None = None


def emoji_name(text: str) -> str:
    """Turn text into a name that Discord allows for an emoji."""
    return re.sub(r"\W", "_", text.lower())[:32]


def load_stations(data_path: Path) -> list[Station]:
    stations = json.loads((data_path / "stations.json").read_text(encoding="utf-8"))
    songs = json.loads((data_path / "songs.json").read_text(encoding="utf-8"))
    return [Station(**station, songs=songs.get(station["file_id"], [])) for station in stations]
