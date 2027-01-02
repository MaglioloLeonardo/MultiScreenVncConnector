"""Local viewer preferences, keyboard mapping and floating SDL toolbar."""
from __future__ import annotations

import json
import os
import re
import tempfile
import time
from pathlib import Path

DEFAULT_KEY = "Ctrl+Alt+Enter"
DEFAULTS = dict(shortcut=DEFAULT_KEY, enabled=True, auto_hide=True, opacity=70, size=100)
SIZES = (80, 100, 125, 150)
MODIFIERS = ("Ctrl", "Alt", "Shift")
SPECIAL = {"Return": "Enter", "KP_Enter": "Enter", "Escape": "Esc", "space": "Space",
           "BackSpace": "Backspace", "Prior": "Page Up", "Next": "Page Down",
           "Home": "Home", "End": "End", "Insert": "Insert", "Delete": "Delete",
           "Left": "Left", "Right": "Right", "Up": "Up", "Down": "Down"}


def valid_key(value):
    if not isinstance(value, str):
        return False
    *mods, key = value.split("+")
    if mods != [m for m in MODIFIERS if m in mods]:
        return False
    if value in ("Alt+F4", "Ctrl+Alt+Delete"):
        return False
    if key == "Esc" or re.fullmatch(r"F(?:[1-9]|1[0-9]|2[0-4])", key):
        return True
    return bool(("Ctrl" in mods or "Alt" in mods) and
                (key in SPECIAL.values() or re.fullmatch("[A-Z0-9]", key)))


def capture_key(keysym, state):
    """Normalize Tk's different Alt bits on Windows and X11."""
    key = SPECIAL.get(keysym, keysym.upper())
    flags = [m for m, mask in zip(MODIFIERS, (4, 8 | 0x20000, 1)) if state & mask]
    value = "+".join(flags + [key])
    return value if valid_key(value) else None


def matches_key(pg, event, shortcut):
    if event.mod & (pg.KMOD_GUI | pg.KMOD_MODE):
        return False
    flags = [m for m, mask in zip(MODIFIERS, (pg.KMOD_CTRL, pg.KMOD_ALT, pg.KMOD_SHIFT))
             if event.mod & mask]
    key = pg.key.name(event.key)
    if event.key in (pg.K_RETURN, pg.K_KP_ENTER):
        key = "Enter"
    elif event.key == pg.K_ESCAPE:
        key = "Esc"
    return "+".join(flags + [key]).lower().replace(" ", "") == shortcut.lower().replace(" ", "")


def preferences(raw):
    result = DEFAULTS.copy()
    if isinstance(raw, dict):
        for name in result:
            if type(raw.get(name)) is type(result[name]):
                result[name] = raw[name]
    if not valid_key(result["shortcut"]):
        result["shortcut"] = DEFAULT_KEY
    if result["size"] not in SIZES:
        result["size"] = DEFAULTS["size"]
    result["opacity"] = max(20, min(100, result["opacity"]))
    return result


def position_file(settings, display):
    # Each viewer is a separate process. Never rewrite another viewer's position
    # or the main process's settings file (which also contains the connection).
    return Path(settings).parent / f"toolbar-{int(display)}.json"


def write_position(path, point):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as out:
        tmp = Path(out.name)
        try:
            json.dump(point, out)
            out.close()
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


class Toolbar:
    """Own only pointer gestures that began on this viewer's controls."""
    def __init__(self, pg, settings, display):
        self.pg = pg
        self.settings = Path(settings) if settings else None
        self.path = position_file(settings, display) if settings else None
        self.config = DEFAULTS.copy()
        self.anchor = (1., 1.)
        self.stamps = {}
        self.next_check = 0.
        self.pointer = None
        self.pressed = None
        self.drag = None
        self.hover = None
        self.last_active = time.monotonic()
        self.compact = False
        self.cache = {}
        self.error = None
        self.refresh(self.last_active)

    def refresh(self, now):
        """Read only on change. Never drop a local drag on a preferences refresh."""
        if not self.settings or now < self.next_check:
            return False
        self.next_check = now + .12
        changed = False
        for path in (self.settings, self.path):
            if path == self.path and self.drag:
                continue
            try:
                try:
                    stat = path.stat()
                    stamp = stat.st_mtime_ns, stat.st_size, stat.st_ino
                except FileNotFoundError:
                    stamp = None
                if path in self.stamps and self.stamps[path] == stamp:
                    continue
                data = json.loads(path.read_text(encoding="utf-8")) if stamp is not None else {}
            except (OSError, ValueError):
                continue
            self.stamps[path] = stamp
            if path == self.settings:
                config = preferences(data.get("controls") if isinstance(data, dict) else None)
                if self.config == config:
                    continue
                self.config = config
                self.cache.clear()
            else:
                if isinstance(data, list) and len(data) == 2 and all(
                        type(v) in (int, float) and 0 <= v <= 1 for v in data):
                    self.anchor = tuple(data)
                else:
                    self.anchor = (1., 1.)
            self.compact = False
            self.last_active = now
            changed = True
        return changed

    def layout(self, size):
        # Normalize within the travel of the complete bar, not the whole display.
        w, h = size
        scale = min(self.config["size"] / 100, w / 102, h / 38)
        height = max(1, round(38 * scale))
        width = min(w, max(3, round(102 * scale)))
        margin = max(0, min(round(14 * scale), (w - width) // 2, (h - height) // 2))
        travel = (max(0, w - width - 2 * margin), max(0, h - height - 2 * margin))
        x, y = [margin + round(r * length) for r, length in zip(self.anchor, travel)]
        return self.pg.Rect(x, y, width, height), margin, travel

    def rect(self, size):
        bar = self.layout(size)[0]
        if self.compact:
            bar.x += round((bar.w - bar.h) * self.anchor[0])
            bar.w = bar.h
        return bar

    def hit(self, pos, size):
        if not self.config["enabled"] or pos is None:
            return None
        bar = self.rect(size)
        if not bar.collidepoint(pos):
            return None
        if self.compact:
            return "expand"
        x = (pos[0] - bar.x) / bar.w
        return "grip" if x < .29 else "minimize" if x < .64 else "fullscreen"

    def tick(self, size, now):
        redraw = self.refresh(now)
        before = self.compact, self.hover
        self.hover = self.hit(self.pointer, size)
        if self.hover or self.pressed:
            self.last_active = now
        self.compact = self.config["auto_hide"] and now - self.last_active >= 2
        if before[0] != self.compact:
            self.hover = self.hit(self.pointer, size)
        return redraw or before != (self.compact, self.hover)

    def cancel(self):
        self.pointer = self.drag = self.pressed = self.hover = None

    def move(self, pos, size):
        self.pointer = pos
        if self.drag:
            origin, anchor = self.drag
            travel = self.layout(size)[2]
            self.anchor = tuple(max(0., min(1., a + (v - u) / length)) if length else a
                                for a, v, u, length in zip(anchor, pos, origin, travel))
        return bool(self.pressed or self.hit(pos, size))

    def mouse(self, event, size):
        """Return None for a remote event, or a local action name."""
        pg = self.pg
        if event.type == pg.MOUSEWHEEL:
            pos = ((event.mouse_x, event.mouse_y) if hasattr(event, "mouse_x") and hasattr(event, "mouse_y") else self.pointer)
            return "consume" if self.pressed or self.hit(pos, size) else None
        self.move(event.pos, size)
        hit = self.hit(event.pos, size)
        if event.type == pg.MOUSEBUTTONDOWN:
            if self.pressed:
                return "consume"
            if not hit:
                return None
            self.last_active = time.monotonic()
            if event.button == 1:
                self.pressed = hit
                if hit in ("grip", "expand"):
                    self.drag = (event.pos, self.anchor)
                self.compact = False
            return "consume"
        if event.button == 1 and self.pressed:
            action, self.pressed = self.pressed, None
            if self.drag:
                if self.path and self.anchor != self.drag[1]:
                    try:
                        write_position(self.path, self.anchor)
                        self.stamps.pop(self.path, None)
                    except OSError:
                        self.error = "Could not save toolbar position."
                self.drag = None
            elif action == hit:
                return action
            return "consume"
        return "consume" if hit or self.pressed else None

    def draw(self, surface, full):
        if not self.config["enabled"]:
            return
        rect = self.rect(surface.get_size())
        hover = self.hover
        if not self.compact and self.pointer is not None and hover == "expand":
            hover = self.hit(self.pointer, surface.get_size())
        active = hover is not None or self.pressed is not None
        key = (rect.size, self.compact, full, hover, active)
        if key not in self.cache:
            if len(self.cache) >= 32:
                self.cache.clear()
            image = self.artwork(self.compact, full, hover)
            icon = self.pg.transform.smoothscale(image, rect.size)
            if not active:
                icon.set_alpha(round(255 * self.config["opacity"] / 100))
            self.cache[key] = icon
        surface.blit(self.cache[key], rect)

    def artwork(self, compact, full, hover):
        # Vector shapes drawn at 3x, independent of fonts and remote pixels.
        pg = self.pg
        width = 114 if compact else 306
        image = pg.Surface((width, 114), pg.SRCALPHA)
        bg, ink, light = "#161d2a", "#f0f5ff", "#8cc9ff"
        pg.draw.rect(image, "#556277", image.get_rect(), border_radius=38)
        pg.draw.rect(image, bg, (3, 3, width - 6, 108), border_radius=36)
        if compact:
            pg.draw.rect(image, light, (29, 34, 56, 38), 6, border_radius=8)
            pg.draw.line(image, light, (45, 82), (69, 82), 5)
            return image
        for i, action in enumerate(("grip", "minimize", "fullscreen")):
            if hover == action:
                left, right = ((9, 83), (93, 191), (198, 297))[i]
                pg.draw.rect(image, "#344968", (left, 10, right-left, 94), border_radius=28)
        for x in (37, 53):
            for y in (40, 57, 74):
                pg.draw.circle(image, light if hover == "grip" else "#a5b2c7", (x, y), 5)
        pg.draw.line(image, "#445167", (87, 30), (87, 84), 3)
        pg.draw.line(image, ink, (120, 71), (164, 71), 6)
        for dx in (-1, 1):
            for dy in (-1, 1):
                x, y = 247 + dx * (8 if full else 22), 57 + dy * (6 if full else 20)
                k = 15 if full else -15
                pg.draw.lines(image, ink, False, [(x + dx*k, y), (x, y), (x, y + dy*k)], 6)
        return image
