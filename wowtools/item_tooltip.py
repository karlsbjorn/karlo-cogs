from io import BytesIO

from PIL import Image, ImageDraw, ImageFont, ImageOps, UnidentifiedImageError


TEXT = "#eef0f7"
GOLD = "#ffda79"
GREEN = "#72e593"
MUTED = "#a9b1c8"


def render_item_tooltip(title, rarity, item, price, icon_data=None):
    """Render a compact, game-style card from Blizzard's item preview."""
    width, padding = 440, 16
    content_width = width - 2 * padding
    body = ImageFont.load_default(size=17)
    heading = ImageFont.load_default(size=22)
    ruler = ImageDraw.Draw(Image.new("RGB", (1, 1)))
    rows = []
    icon_size = 56
    icon = None
    if icon_data:
        try:
            with Image.open(BytesIO(icon_data)) as source:
                icon = ImageOps.fit(source.convert("RGBA"), (icon_size, icon_size))
        except (UnidentifiedImageError, OSError, Image.DecompressionBombError):
            pass

    def add(text, color=TEXT, *, right=None, font=body, gap=0):
        if not (text or right):
            return
        rows.append((text or "", right, color, font, gap))

    add(title, rarity, font=heading)
    add((item.get("name_description") or {}).get("display_string"), GREEN, gap=3)
    add((item.get("level") or {}).get("display_string"), GOLD, gap=3)
    add((item.get("binding") or {}).get("name"))
    add(item.get("unique_equipped") or item.get("limit_category"))

    inventory = item.get("inventory_type") or {}
    slot = inventory.get("name") if inventory.get("type") != "NON_EQUIP" else None
    subclass = (item.get("item_subclass") or {}).get("name")
    add(slot, right=None if item.get("is_subclass_hidden") else subclass, gap=6)
    weapon = item.get("weapon") or {}
    add(
        (weapon.get("damage") or {}).get("display_string"),
        right=(weapon.get("attack_speed") or {}).get("display_string"),
    )
    add((weapon.get("dps") or {}).get("display_string"), MUTED)
    for stat in (item.get("armor"), item.get("shield_block"), *(item.get("stats") or [])):
        if stat:
            display = stat.get("display") or {}
            color = display.get("color") or {}
            is_green = color.get("g", 0) > max(color.get("r", 0), color.get("b", 0))
            stat_color = GREEN if stat.get("is_equip_bonus") or is_green else TEXT
            add(display.get("display_string"), stat_color)
    for socket in item.get("sockets") or []:
        add(socket.get("display_string") or (socket.get("socket_type") or {}).get("name"), MUTED)
    add(item.get("socket_bonus"), GREEN)
    add((item.get("durability") or {}).get("display_string"), MUTED)
    for index, spell in enumerate(item.get("spells") or []):
        add(
            spell.get("description") or (spell.get("spell") or {}).get("name"),
            GREEN,
            gap=8 if index == 0 else 0,
        )
    for requirement in (item.get("requirements") or {}).values():
        if isinstance(requirement, dict):
            add(requirement.get("display_string"))
    add(item.get("description"), GOLD, gap=6)

    item_set = item.get("set") or {}
    add(
        item_set.get("display_string") or (item_set.get("item_set") or {}).get("name"),
        GOLD,
        gap=10,
    )
    for piece in item_set.get("items") or []:
        add((piece.get("item") or {}).get("name"), MUTED)
    for effect in item_set.get("effects") or []:
        add(effect.get("display_string"), GREEN if effect.get("is_active") else MUTED, gap=4)
    add(price, GOLD, gap=10)

    positions = []
    y = padding
    for index, (left, right, color, font, gap) in enumerate(rows):
        y += gap
        right_width = ruler.textlength(right, font=font) if right else 0
        if right and ruler.textlength(left, font=font) + right_width + 12 > content_width:
            left = "\n".join(filter(None, (left, right)))
            right = None
        row_width = content_width - icon_size - 12 if index == 0 and icon else content_width
        lines = list(wrap_pixels(left, row_width, ruler, font))
        line_height = sum(font.getmetrics()) + 3
        for line in lines:
            positions.append((padding, y, line, font, color, "lt"))
            y += line_height
        if right:
            positions.append((width - padding, y - line_height, right, font, color, "rt"))
        if index == 0 and icon:
            y = max(y, padding + icon_size + 4)

    height = y + padding
    scale = 4
    size = (width * scale, height * scale)
    radius = 10 * scale
    trim = 2 * scale
    silhouette = Image.new("L", size)
    ImageDraw.Draw(silhouette).rounded_rectangle(
        (0, 0, size[0] - 1, size[1] - 1), radius=radius, fill=255
    )
    interior_mask = Image.new("L", size)
    ImageDraw.Draw(interior_mask).rounded_rectangle(
        (trim, trim, size[0] - trim - 1, size[1] - trim - 1),
        radius=radius - trim,
        fill=255,
    )
    interior = Image.new("RGB", size, "#131824")
    ImageDraw.Draw(interior).rectangle((0, 0, trim + 4 * scale - 1, size[1] - 1), fill=rarity)
    frame = Image.new("RGB", size, "#434e66")
    frame.paste(interior, mask=interior_mask)
    image = frame.resize((width, height), Image.Resampling.BOX)
    image.putalpha(silhouette.resize((width, height), Image.Resampling.BOX))
    draw = ImageDraw.Draw(image)
    if icon:
        image.alpha_composite(icon, (width - padding - icon_size, padding))
    for x, top, text, font, color, anchor in positions:
        draw.text((x, top), text, font=font, fill=color, anchor=anchor)
    output = BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def wrap_pixels(text, width, draw, font):
    for paragraph in text.split("\n"):
        line = ""
        for word in paragraph.split():
            candidate = f"{line} {word}" if line else word
            if line and draw.textlength(candidate, font=font) > width:
                yield line
                line = word
            else:
                line = candidate
            while draw.textlength(line, font=font) > width:
                end = 1
                while end < len(line) and draw.textlength(line[:end + 1], font=font) <= width:
                    end += 1
                yield line[:end]
                line = line[end:]
        yield line
