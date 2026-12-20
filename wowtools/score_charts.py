"""Mythic+ statistics drawn from the existing guild score history."""

import io
from bisect import bisect_left
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont
from redbot.core.i18n import Translator

_ = Translator("WoWTools", __file__)

SEASON_START = 1787112000  # Midnight season 2
WEEK = 7 * 86400
TEAM = ("Epulis", "Zudu", "Alestrox", "Yasko", "Ilianna")
INK, MUTED, GRID = "#f6f4ff", "#b3b0cb", "#34334d"
GOLD, MINT, PURPLE = "#ffd07e", "#57e1cb", "#be9aff"
COLORS = (GOLD, MINT, PURPLE, "#ff839d", "#72baff")


def titles():
    return {
        "heat": _("Weekly gains"),
        "progress": _("Season progression"),
        "race": _("Race for first"),
        "rank": _("Ranking history"),
        "winners": _("Weekly winners"),
        "milestones": _("Milestones"),
        "team": "Elitisti",
    }


def date(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%d %b").lstrip("0")


def before(points, boundary):
    """Last observation strictly before the next reset. Missing is distinct from zero."""
    index = bisect_left(points, (boundary,))
    return points[index - 1][1] if index else None


class Season:
    def __init__(self, history, region, now):
        self.history = history
        self.top = list(history)[:10]
        # Match the EU and US reset hours in raiderio.py. KR resets Thursday UTC.
        offset = {"eu": 3, "us": -13, "kr": 20}.get(region, 0)
        self.start = SEASON_START + offset * 3600
        self.now = now
        self.week = max(1, (now - self.start) // WEEK + 1)
        self.reset = self.start + (self.week - 1) * WEEK

    def change(self, name, start):
        points = self.history[name]
        old = before(points, start)
        if old is None:
            return None
        return round(before(points, start + WEEK) - old, 1)

    def winners(self, start):
        gains = [(name, self.change(name, start)) for name in self.history]
        return sorted(
            [(name, gain) for name, gain in gains if gain and gain > 0],
            key=lambda row: -row[1],
        )[:10]


@lru_cache(maxsize=32)
def font(size):
    return ImageFont.truetype(str(Path(__file__).parent / "data" / "Roboto-Bold.ttf"), size)


class Chart:
    """Coordinates are in Discord preview pixels, rendered at triple resolution."""

    def __init__(self, season, mode, weeks, guild_name=None):
        self.s = season
        self.mode = mode
        self.guild_name = guild_name
        self.weeks = min(weeks or season.week, season.week)
        self.start = season.reset - (self.weeks - 1) * WEEK
        if not weeks:
            self.start = SEASON_START
        self.end = season.now
        if mode == "winners" and weeks == 2:
            self.start = season.reset - WEEK
            self.end = season.reset - 1
        self.image = Image.new("RGB", (840, 1080), "#171629")
        self.draw = ImageDraw.Draw(self.image)

    def text(self, x, y, value, size=12, color=INK, align="l", width=95):
        value = str(value)
        while size > 7 and self.draw.textlength(value, font=font(size * 3)) > width * 3:
            size -= 1
        self.draw.text((x * 3, y * 3), value, font=font(size * 3), fill=color, anchor=align + "m")

    def line(self, points, color=GRID, width=1):
        self.draw.line(
            [(x * 3, y * 3) for x, y in points], fill=color, width=width * 3, joint="curve"
        )

    def dot(self, x, y, color, radius=2):
        self.draw.ellipse(
            ((x - radius) * 3, (y - radius) * 3, (x + radius) * 3, (y + radius) * 3), fill=color
        )

    def render(self):
        period = f"{date(self.start)} – {date(self.end)} UTC"
        available = 256 - 8 - self.draw.textlength(period, font=font(30)) / 3
        label = "MYTHIC+"
        if self.guild_name:
            name = self.guild_name.upper()
            if name in ("JAHACI RUMENE KADULJE", "JAHAČI RUMENE KADULJE"):
                name = "JAHAČI"
            suffix = " / MYTHIC+"
            while (
                len(name) > 1
                and self.draw.textlength(name + suffix, font=font(24)) > available * 3
            ):
                name = name[:-2] + "…"
            label = name + suffix
        self.text(12, 16, label, 10, GOLD, width=available)
        self.text(268, 16, period, 10, MUTED, "r", 190)
        self.text(12, 40, titles()[self.mode], 20, width=256)
        self.line([(12, 58), (268, 58)])
        if not self.s.top:
            self.text(140, 170, _("No scores recorded yet."), 14, MUTED, "m", 250)
        elif self.mode == "heat":
            self.heat()
        elif self.mode == "winners":
            self.winners()
        elif self.mode == "milestones":
            self.milestones()
        elif self.mode == "rank":
            self.ranks()
        else:
            self.trends()
        stream = io.BytesIO()
        self.image.save(stream, format="PNG")
        return stream.getvalue()

    def heat(self):
        palette = (GRID, "#316869", "#3db6a6", "#9ff8ca", GOLD)
        self.text(12, 75, _("Week"), 10, MUTED)
        step = 176 / max(4, self.weeks)
        missing_baseline = False
        for i in range(self.weeks):
            x = 92 + step * (i + 0.5)
            week = self.s.week - self.weeks + i + 1
            self.text(
                x, 75, str(week) + ("*" if week == self.s.week else ""), 10, MUTED, "m", step
            )
            for j, name in enumerate(self.s.top):
                y = 96 + j * 21
                gain = self.s.change(name, self.start + i * WEEK)
                if gain is None:
                    missing_baseline = True
                    self.dot(x, y, MUTED, 1)
                    continue
                color = palette[bisect_left([0, 24.9, 74.9, 149.9], gain)]
                dx = step / 2 - 1
                self.draw.rounded_rectangle(
                    ((x - dx) * 3, (y - 8) * 3, (x + dx) * 3, (y + 8) * 3), 5, color
                )
        for j, name in enumerate(self.s.top):
            self.text(12, 96 + j * 21, name, width=76)
        for i, label in enumerate(("≤0", "<25", "25+", "75+", "150+")):
            x = 17 + 51 * i
            self.dot(x, 311, palette[i], 5)
            self.text(x + 9, 311, label, 10, MUTED)
        legend = (
            _("•  No baseline      *  Current week") if missing_baseline else _("*  Current week")
        )
        self.text(12, 339, legend, 11, MUTED, width=256)

    def winners(self):
        rows = self.s.winners(self.start)
        if not rows:
            self.text(140, 165, _("No gains with a prior score this week."), 13, MUTED, "m", 250)
            return
        for x, label in [(143, _("Start")), (201, _("End")), (268, _("Gained"))]:
            self.text(x, 78, label, 10, MUTED, "r", 50)
        for j, (name, gain) in enumerate(rows):
            y = 103 + 25 * j
            old = before(self.s.history[name], self.start)
            self.text(12, y, name, width=79)
            self.text(143, y, f"{old:.1f}", 11, MUTED, "r")
            self.text(201, y, f"{old + gain:.1f}", 11, INK, "r")
            color = GOLD if not j else MINT
            self.text(268, y, f"+{gain:.1f}", 12, color, "r")
            self.line([(12, y + 10), (12 + 255 * gain / rows[0][1], y + 10)], color, 2)

    def milestones(self):
        for i, score in enumerate((3000, 3500, 3750, 3850)):
            x = 108 + i * 45
            self.text(x, 76, score, 11, COLORS[i], "m")
            for j, name in enumerate(self.s.top):
                y = 100 + 24 * j
                if not i:
                    self.text(12, y, name, width=74)
                ts = next((t for t, v in self.s.history[name] if v >= score), None)
                self.text(x, y, date(ts) if ts else "–", 10, INK if ts else MUTED, "m")
        self.text(12, 342, _("First recorded date at or above each score"), 10, MUTED, width=256)

    def ranks(self):
        names = self.s.top[:5]
        self.text(12, 76, _("Relative rank among today's top five"), 11, MUTED, width=256)
        paths = {name: [] for name in names}
        for i in range(self.weeks):
            x = 38 + 224 * i / max(1, self.weeks - 1)
            self.text(x, 100, f"W{self.s.week - self.weeks + i + 1}", 9, MUTED, "m", 18)
            values = {n: before(self.s.history[n], self.start + (i + 1) * WEEK) for n in names}
            for rank, name in enumerate(sorted(names, key=lambda n: -(values[n] or 0))):
                if values[name] is not None:
                    paths[name].append((x, 122 + 28 * rank))
        for i, name in enumerate(names):
            self.text(12, 122 + i * 28, i + 1, 11, MUTED)
            self.line(paths[name], COLORS[i], 2)
            for x, y in paths[name]:
                self.dot(x, y, COLORS[i], 3)
            x, y = 16 + 130 * (i % 2), 274 + 28 * (i // 2)
            self.dot(x, y, COLORS[i], 4)
            self.text(x + 9, y, name)

    def trends(self):
        names = self.s.top
        if self.mode == "team":
            names = [name for name in TEAM if name in self.s.history]
            if not names:
                self.text(140, 160, _("No team scores available."), 13, MUTED, "m", 250)
                return
        if self.mode == "race":
            names = names[:3]
        series = {}
        for name in names:
            points = self.s.history[name]
            previous = before(points, self.start)
            series[name] = ([(self.start, previous)] if previous is not None else []) + [
                (t, v) for t, v in points if t >= self.start
            ]
        if self.mode == "team":
            times = sorted({t for points in series.values() for t, v in points})
            avg = []
            for t in times:
                scores = [before(self.s.history[n], t + 1) for n in names]
                known = [v for v in scores if v is not None]
                avg.append((t, sum(known) / len(known)))
            series[_("Average")] = avg
        race = self.mode == "race"
        values = [v for points in series.values() for t, v in points]
        low, high = int(min(values) // 50) * 50, int(max(values) // 50 + 1) * 50
        if race:
            for i in range(5):
                y = 225 - 36 * i
                self.text(40, y, round(low + (high - low) * i / 4), 10, MUTED, "r")
                self.line([(45, y), (265, y)])
        else:
            self.text(
                12,
                76,
                _("Shared scale: {low}–{high}").format(low=low, high=high),
                11,
                MUTED,
                width=250,
            )
        for i, (name, points) in enumerate(series.items()):
            y = 270 + 30 * i if race else 101 + 25 * i
            color = COLORS[i] if race else MINT
            left, right = (45, 265) if race else (96, 215)
            path = []
            for t, v in points:
                x = left + (right - left) * (t - self.start) / max(1, self.end - self.start)
                level = (225 if race else y + 9) - (144 if race else 18) * (v - low) / (high - low)
                if path:
                    path.append((x, path[-1][1]))
                path.append((x, level))
            path.append((right, path[-1][1]))
            self.line(path, color, 2)
            self.dot(*path[-2], color)
            self.text(12, y, name, 12, color if race else INK, width=80)
            self.text(267, y, f"{points[-1][1]:.1f}", 12, INK, "r")
            if race:
                gap = max(row[-1][1] for row in series.values()) - points[-1][1]
                self.text(184, y, f"{-gap:+.1f}" if gap else _("Leader"), 11, color, "r", 70)
        if race:
            self.text(45, 241, date(self.start), 10, MUTED)
            self.text(265, 241, date(self.end), 10, MUTED, "r")
