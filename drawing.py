"""The small pictures of the window, drawn in code: no image files to carry around."""
from __future__ import annotations

import tkinter as tk
from tkinter import ttk


def paint(root: tk.Misc, width: int, height: int, background: str, *layers) -> tk.PhotoImage:
    """A layer is a color and a function that gives how far a point is from the edge of its shape,
    negative inside: the pixels on the edge are mixed, so it comes out smooth."""
    def rgb(color):
        return [int(color[i:i + 2], 16) for i in (1, 3, 5)]

    layers = [(rgb(color), distance) for color, distance in layers]
    rows = []
    for y in range(height):
        row = []
        for x in range(width):
            pixel = rgb(background)
            for color, distance in layers:
                share = min(1.0, max(0.0, 0.5 - distance(x + 0.5, y + 0.5)))
                pixel = [old + (new - old) * share for old, new in zip(pixel, color)]
            row.append("#%02x%02x%02x" % tuple(round(value) for value in pixel))
        rows.append("{" + " ".join(row) + "}")
    image = tk.PhotoImage(master=root, width=width, height=height)
    image.put(" ".join(rows))
    return image


def segment(x1: float, y1: float, x2: float, y2: float, radius: float):
    """A line with round ends. With no length it is a circle."""
    length = (x2 - x1) ** 2 + (y2 - y1) ** 2

    def distance(x, y):
        along = ((x - x1) * (x2 - x1) + (y - y1) * (y2 - y1)) / length if length else 0
        along = min(1, max(0, along))
        return ((x - x1 - along * (x2 - x1)) ** 2 + (y - y1 - along * (y2 - y1)) ** 2) ** 0.5 - radius
    return distance


def make_dot(root: tk.Misc, background: str, color: str, size: int) -> tk.PhotoImage:
    """The status of a display."""
    return paint(root, size, size, background, (color, segment(*[size / 2] * 4, size / 2 - 1)))


def make_switch(root: tk.Misc, background: str, color: str, on: bool) -> tk.PhotoImage:
    """A pill with a contrasting knob, on the right when it is on."""
    height = max(12, round(root.winfo_fpixels("1i") / 96 * 16))
    width, gap, radius = height * 2 - height // 4, height // 7 + 1, height / 2
    knob = width - radius if on else radius
    return paint(root, width + height // 2, height, background,         # some room before the text
                 (color, segment(radius, radius, width - radius, radius, radius)),
                 ("#10151e" if on else "#afbed1", segment(knob, radius, knob, radius, radius - gap)))


def icon_parts(colors: dict) -> tuple:
    """A screen with a green dot inside, 32 by 32: rectangles, from the first to the last to draw."""
    screen = ((colors["accent"], (2, 5, 30, 24)), (colors["bg"], (4, 7, 28, 22)),
              (colors["accent"], (13, 24, 19, 27)), (colors["accent"], (9, 27, 23, 29)))
    return screen + tuple((colors["ok"], (16 - half, 9 + y, 16 + half, 10 + y))
                          for y, half in enumerate((2, 4, 4, 5, 5, 5, 5, 4, 4, 2)))


def make_icon(root: tk.Misc, colors: dict) -> tk.PhotoImage:
    icon = tk.PhotoImage(master=root, width=32, height=32)
    for color, corners in icon_parts(colors):
        icon.put(color, to=corners)
    return icon


# ───────────────────────── Check boxes and radio buttons ─────────────────────────
def make_mark(root: tk.Misc, colors: dict, round_one: bool, on: bool) -> tk.PhotoImage:
    """A check box or a radio button, with some room before the text."""
    size = max(13, round(root.winfo_fpixels("1i") / 96 * 15))
    middle, thick, unit = size / 2, max(1.0, size / 15), size / 15

    def box(shrink, corner):            # a square with round corners; a circle when they are half its side
        half = middle - shrink
        corner = min(corner, half)

        def distance(x, y):
            dx, dy = abs(x - middle) - half + corner, abs(y - middle) - half + corner
            return (max(dx, 0) ** 2 + max(dy, 0) ** 2) ** 0.5 + min(max(dx, dy), 0) - corner
        return distance

    corner = middle if round_one else size / 5
    layers = [(colors["accent" if on else "muted"], box(0, corner))]
    if not on:
        layers.append((colors["card"], box(thick, corner - thick)))
    elif round_one:
        layers.append((colors["card"], box(size * 0.3, corner)))
    else:
        tick = segment(3.6 * unit, 7.8 * unit, 6.3 * unit, 10.5 * unit, thick)
        end = segment(6.3 * unit, 10.5 * unit, 11.4 * unit, 4.9 * unit, thick)
        layers.append((colors["card"], lambda x, y: min(tick(x, y), end(x, y))))
    return paint(root, size + size // 2, size, colors["bg"], *layers)


def draw_marks(root: tk.Misc, style: ttk.Style, colors: dict) -> None:
    """The tick of "clam" is an X, which reads as a no: check boxes and radio buttons get their own."""
    root.marks = []                     # Tk forgets the images nobody holds
    for name, round_one in (("Checkbutton", False), ("Radiobutton", True)):
        off, on = (make_mark(root, colors, round_one, on) for on in (False, True))
        root.marks += off, on
        style.element_create(f"Drawn.{name}", "image", off, ("selected", on))
        style.layout(f"T{name}", [(f"{name}.padding", {"sticky": "nswe", "children": [
            (f"Drawn.{name}", {"side": "left", "sticky": ""}),
            (f"{name}.focus", {"side": "left", "sticky": "w", "children": [
                (f"{name}.label", {"sticky": "nswe"})]})]})])
        style.configure(f"T{name}", padding=(0, 2))
        style.map(f"T{name}", background=[("active", colors["bg"])])
