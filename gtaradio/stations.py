import json
import time
from dataclasses import dataclass
from pathlib import Path


@dataclass
class Station:
    """A radio station. All times are in seconds."""

    game: str
    name: str
    file_id: str
    logo: str
    length: int
    # Parts of the recording that are never played, as [start, end] pairs in order.
    skip: list[list[int]]

    @property
    def url(self) -> str:
        return f"https://audio.gtamusic.fun/stations/{self.file_id}.m4a"

    @property
    def logo_url(self) -> str:
        return f"https://gtamusic.fun{self.logo}"

    def live_position(self) -> int:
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

    def next_skip(self, position: int) -> int | None:
        """Get the start of the next part to skip, or None if there isn't one."""
        for start, _end in self.skip:
            if start > position:
                return start
        return None


def load_stations(path: Path) -> list[Station]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return [Station(**station) for station in data]
