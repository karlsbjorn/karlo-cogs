import os
import re
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageOps, UnidentifiedImageError


TEXT = "#ffffff"
GOLD = "#ffd100"
GREEN = "#1eff00"
MUTED = "#909090"
COINS = {"g": "#ffc52a", "s": "#c4d2da", "c": "#d87a38"}


def tooltip_fonts():
    """Use a locally supplied copy of WoW's Friz Quadrata when available."""
    path = os.getenv("WOWTOOLS_FONT_PATH") or Path(__file__).with_name("data") / "FRIZQT__.TTF"
    try:
        return ImageFont.truetype(path, 18), ImageFont.truetype(path, 20)
    except OSError:
        return ImageFont.load_default(size=18), ImageFont.load_default(size=20)


def render_item_tooltip(title, rarity, item, price, icon_data=None):
    """Render a compact, game-style card from Blizzard's item preview."""
    width, padding = 374, 12
    content_width = width - 2 * padding
    body, heading = tooltip_fonts()
    positions = []
    y = padding
    section_gap = 18
    icon_size = 56
    icon = None
    if icon_data:
        try:
            with Image.open(BytesIO(icon_data)) as source:
                icon = ImageOps.fit(source.convert("RGBA"), (icon_size, icon_size))
        except (UnidentifiedImageError, OSError, Image.DecompressionBombError):
            pass

    icon_bottom = padding + icon_size if icon else 0

    def available_width():
        return content_width - (icon_size + 10 if y < icon_bottom else 0)

    def add(text, color=TEXT, *, right=None, font=body, gap=0, indent=0, align_right=False):
        nonlocal y
        if not (text or right):
            return
        y += gap
        # Keep paired columns on the same baseline, flush with the outer margins.
        if right:
            y = max(y, icon_bottom + 4)
            if not text or font.getlength(text) + font.getlength(right) + 12 > content_width:
                add(text, color, font=font)
                return add(right, color, font=font, align_right=True)

        for line in wrap_pixels(text, lambda: available_width() - indent, font):
            baseline = y + (16 if font is heading else 14)
            if align_right:
                positions.append((width - padding, baseline, line, font, color, "rs"))
            else:
                positions.append((padding + indent, baseline, line, font, color, "ls"))
            y += 21 if font is heading else 19
        if right:
            positions.append((width - padding, baseline, right, font, color, "rs"))
        y += 2

    add(title, rarity, font=heading)
    add((item.get("name_description") or {}).get("display_string"), GREEN)
    add((item.get("level") or {}).get("display_string"), GOLD)
    add((item.get("binding") or {}).get("name"))
    add(item.get("unique_equipped") or item.get("limit_category"))

    inventory = item.get("inventory_type") or {}
    slot = inventory.get("name") if inventory.get("type") != "NON_EQUIP" else None
    subclass = (item.get("item_subclass") or {}).get("name")
    if item.get("is_subclass_hidden"):
        subclass = None
    add(slot or subclass, right=subclass if slot else None)
    weapon = item.get("weapon") or {}
    add(
        (weapon.get("damage") or {}).get("display_string"),
        right=(weapon.get("attack_speed") or {}).get("display_string"),
    )
    add((weapon.get("dps") or {}).get("display_string"))
    for stat in (item.get("armor"), item.get("shield_block"), *(item.get("stats") or [])):
        if stat:
            display = stat.get("display") or {}
            color = display.get("color") or {}
            is_green = color.get("g", 0) > max(color.get("r", 0), color.get("b", 0))
            stat_color = GREEN if stat.get("is_equip_bonus") or is_green else TEXT
            add(display.get("display_string"), stat_color)
    for index, socket in enumerate(item.get("sockets") or []):
        add(
            socket.get("display_string") or (socket.get("socket_type") or {}).get("name"),
            MUTED,
            gap=section_gap if index == 0 else 0,
        )
    add(item.get("socket_bonus"), GREEN)
    for index, spell in enumerate(item.get("spells") or []):
        add(
            spell.get("description") or (spell.get("spell") or {}).get("name"),
            GREEN,
            gap=section_gap if index == 0 else 0,
        )

    item_set = item.get("set") or {}
    add(
        item_set.get("display_string") or (item_set.get("item_set") or {}).get("name"),
        GOLD,
        gap=section_gap,
    )
    for piece in item_set.get("items") or []:
        add((piece.get("item") or {}).get("name"), MUTED, indent=12)
    for index, effect in enumerate(item_set.get("effects") or []):
        add(
            effect.get("display_string"),
            GREEN if effect.get("is_active") else MUTED,
            gap=section_gap if index == 0 else 0,
        )
    add((item.get("durability") or {}).get("display_string"), gap=section_gap if item_set else 0)
    for requirement in (item.get("requirements") or {}).values():
        if isinstance(requirement, dict):
            add(requirement.get("display_string"))
    add(item.get("description"), GOLD)
    # Replace the embed's g/s/c suffixes with coins when the whole price fits.
    coins = []
    match = re.fullmatch(r"(.+?) ((?:[\d,]+[gsc] ){0,2}[\d,]+[gsc])", price or "")
    if match:
        header, amounts = match.groups()
        x = padding + body.getlength(header) + 12
        for token in amounts.split():
            amount = token[:-1]
            coins.append((x, amount, COINS[token[-1]]))
            x += body.getlength(amount) + 26
        if x - padding - 8 > available_width():
            coins.clear()
    price_baseline = y + 14
    add(match[1] if coins else price)
    for x, amount, _ in coins:
        positions.append((x, price_baseline, amount, body, TEXT, "ls"))

    height = max(y - 2, icon_bottom) + padding
    image = Image.new("RGBA", (width, height))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle(
        (0, 0, width - 1, height - 1), radius=5, fill="#080810", outline="#55545d"
    )
    draw.rounded_rectangle((1, 1, width - 2, height - 2), radius=4, outline="#a09fa5")
    draw.rounded_rectangle((3, 3, width - 4, height - 4), radius=2, fill="#10101c")
    if icon:
        image.alpha_composite(icon, (width - padding - icon_size, padding))
    for x, baseline, text, font, color, anchor in positions:
        draw.text((x + 1, baseline + 1), text, font=font, fill="black", anchor=anchor)
        draw.text((x, baseline), text, font=font, fill=color, anchor=anchor)
    for x, amount, color in coins:
        left, top = round(x + body.getlength(amount)) + 3, price_baseline - 13
        draw.ellipse((left, top, left + 13, top + 13), fill=color, outline="#4a3724")
        draw.arc((left + 2, top + 2, left + 10, top + 10), 190, 280, fill="#fff9ce", width=2)
    output = BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def wrap_pixels(text, available_width, font):
    for paragraph in text.split("\n"):
        line = ""
        for word in paragraph.split():
            candidate = f"{line} {word}" if line else word
            if line and font.getlength(candidate) > available_width():
                yield line
                line = word
            else:
                line = candidate
            while font.getlength(line) > available_width():
                end = 1
                while end < len(line) and font.getlength(line[: end + 1]) <= available_width():
                    end += 1
                yield line[:end]
                line = line[end:]
        yield line
