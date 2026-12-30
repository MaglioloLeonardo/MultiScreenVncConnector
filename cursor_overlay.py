"""Small, cached collaborator cursors for the built-in viewer."""
from collections import Counter

COLORS = ("#22c6bc", "#9781ff", "#ff687e", "#389aff", "#ffad36", "#cf75f6", "#72ce55", "#ff8056")


class CursorOverlay:
    def __init__(self, pg, font):
        self.pg, self.font = pg, font
        self.arrows = {}
        self.tags = {}
        self.identities = {}

    def identify(self, peers):
        # Keep each participant's color and duplicate-name number when others leave.
        keys = {key for key, *_ in peers}
        self.identities = {k: v for k, v in self.identities.items() if k in keys}
        self.tags = {k: v for k, v in self.tags.items() if k in keys}
        for key, name, *_ in peers:
            if key in self.identities and self.identities[key][0] == name:
                continue
            used = Counter(color for _, color, _ in self.identities.values())
            offset = int(key, 16) % len(COLORS)
            color = min(COLORS[offset:] + COLORS[:offset], key=used.__getitem__)
            numbers = {n for login, _, n in self.identities.values() if login == name}
            number = 1
            while number in numbers:
                number += 1
            self.identities[key] = name, color, number

    def arrow(self, color, pressed):
        pg = self.pg
        if (color, pressed) not in self.arrows:
            # Supersample once. The visible tip stays at the reported coordinate.
            art = pg.Surface((40 * 4, 42 * 4), pg.SRCALPHA)
            tip = 52
            if pressed:
                pg.draw.circle(art, (*pg.Color(color)[:3], 70), (tip, tip), 46)
                pg.draw.circle(art, (*pg.Color(color)[:3], 200), (tip, tip), 44, 6)
            outline = [(0, 0), (74, 44), (42, 51), (27, 82)]
            for dx, dy, weight, ink in ((1, 6, 18, (5, 10, 25, 80)), (0, 1, 12, (7, 12, 24, 125)),
                                        (0, 0, 7, "#ffffff"), (0, 0, 1, color)):
                points = [(tip + x + dx, tip + y + dy) for x, y in outline]
                pg.draw.polygon(art, ink, points)
                pg.draw.lines(art, ink, True, points, weight * 2)
                for pos in points:
                    pg.draw.circle(art, ink, pos, weight)
            self.arrows[color, pressed] = pg.transform.smoothscale(art.premul_alpha(), (40, 42))
        return self.arrows[color, pressed]

    def tag(self, key, name, color, suffix, max_width):
        pg = self.pg
        spec = name, color, suffix, max_width
        if key in self.tags and self.tags[key][0] == spec:
            return self.tags[key][1]
        text = name + suffix
        if self.font.size(text)[0] + 30 > max_width:
            while name and self.font.size(name + "..." + suffix)[0] + 30 > max_width:
                name = name[:-1]
            text = name + "..." + suffix
        label = self.font.render(text, True, "#f7f9ff")
        w, h = label.get_width() + 30, max(24, label.get_height() + 8)
        art = pg.Surface((4 * w, 4 * (h + 3)), pg.SRCALPHA)
        rect = pg.Rect(4, 2, w * 4 - 8, h * 4)
        pg.draw.rect(art, (0, 0, 0, 65), rect.move(0, 7).inflate(6, 4), border_radius=36)
        pg.draw.rect(art, (19, 24, 36, 245), rect, border_radius=34)
        pg.draw.rect(art, (89, 99, 120, 239), rect, width=3, border_radius=34)
        pg.draw.circle(art, color, (46, h * 2 + 2), 14)
        tag = pg.transform.smoothscale(art.premul_alpha(), (w, h + 3))
        tag.blit(label, label.get_rect(midleft=(20, h // 2 + 1)))
        self.tags[key] = spec, tag
        return tag

    @staticmethod
    def place(area, occupied, size, x, y):
        w, h = size
        if w > area.width or h > area.height:
            return None
        candidates = ((x + 13, y + 25), (x + 12, y - h - 5), (x - w - 6, y + 15),
                      (x - w - 6, y - h - 4), (x + 12, y + h + 21), (x - w - 6, y - 2 * h - 5))
        for left, top in candidates:
            rect = area.copy()
            rect.size = size
            rect.topleft = left, top
            rect.clamp_ip(area)
            if rect.collidelist(occupied) < 0:
                return rect
        return None  # Always keep the click targets clear on a crowded screen.

    def draw(self, surface, view, size, peers):
        pg = self.pg
        left, top, width, height = view
        area = surface.get_rect().clip(view)
        old_clip = surface.get_clip()
        surface.set_clip(area.clip(old_clip))
        self.identify(peers)
        counts = Counter(name for _, name, *_ in peers)
        visible = []
        occupied = []
        for key, name, px, py, buttons in peers:
            x, y = left + px * width // size[0], top + py * height // size[1]
            if area.collidepoint(x, y):
                visible.append((key, name, x, y, buttons))
                occupied.append(pg.Rect(x - 4, y - 4, 27, 29))
        for key, name, x, y, buttons in visible:
            _, color, number = self.identities[key]
            suffix = f" · {number}" if counts[name] > 1 else ""
            tag = self.tag(key, name, color, suffix, min(180, area.w))
            rect = self.place(area, occupied, tag.get_size(), x, y)
            if rect:
                occupied.append(rect.inflate(4, 2))
                surface.blit(tag, rect, special_flags=pg.BLEND_PREMULTIPLIED)
            arrow = self.arrow(color, bool(buttons & 7))
            surface.blit(arrow, (x - 13, y - 13), special_flags=pg.BLEND_PREMULTIPLIED)
        surface.set_clip(old_clip)
