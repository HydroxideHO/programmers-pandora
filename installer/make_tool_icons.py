"""Generates the app's pre-rendered images:

- Logo/ui/icons.json - every line icon the UI uses (search, home, target,
  ...), as an alpha mask at each pixel size from MIN_PX to MAX_PX. The app
  tints these to any palette color at runtime (pandora_ui.icon()), so it
  needs no image library of its own.
- Logo/ui/brand_<px>.png - the Pandora logo at the sizes the sidebar draws
  it at, for each common display scaling (Tk can't resample smoothly).
- Logo/tools/<tool>.ico / .png - each tool's own app icon (Windows taskbar
  and exe icons, macOS Dock when a tool runs standalone): its line icon in
  amber on the Pandora purple.

One-time/occasional build helper, not part of the app: needs Pillow. Run it
after changing an icon below or TOOL_META in pandora_home.py, and commit the
output.

    python installer/make_tool_icons.py
"""

import base64
import json
import math
import os
import sys
import zlib

from PIL import Image, ImageChops, ImageDraw, ImageFilter

PROJECT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, PROJECT_DIR)

from pandora_home import TOOL_META  # noqa: E402

TOOLS_DIR = os.path.join(PROJECT_DIR, "Logo", "tools")
UI_DIR = os.path.join(PROJECT_DIR, "Logo", "ui")
BRAND_SOURCE = os.path.join(PROJECT_DIR, "Logo", "pandora_1024.png")

GRID = 24          # icons are drawn on a 24-unit grid, like most line-icon sets
SUPERSAMPLE = 32   # drawing scale: 24 * 32 = 768px masters
STROKE = 1.8       # line weight in grid units
MIN_PX, MAX_PX = 10, 72

BRAND_LOGICAL_SIZES = (40,)
UI_SCALES = (1.0, 1.25, 1.5, 1.75, 2.0)

APP_ICON_BG = "#5B4FBF"
APP_ICON_FG = "#F4A93C"
ICO_SIZES = [(16, 16), (20, 20), (24, 24), (32, 32), (40, 40), (48, 48), (64, 64), (128, 128), (256, 256)]


class Pen:
    """Draws round-capped strokes on a supersampled grid."""

    def __init__(self):
        self.size = GRID * SUPERSAMPLE
        self.image = Image.new("L", (self.size, self.size), 0)
        self.draw = ImageDraw.Draw(self.image)
        self.width = STROKE * SUPERSAMPLE

    def p(self, x, y):
        return (x * SUPERSAMPLE, y * SUPERSAMPLE)

    def dot(self, x, y, r=None):
        r = (r if r is not None else STROKE / 2) * SUPERSAMPLE
        cx, cy = self.p(x, y)
        self.draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=255)

    def line(self, *points, closed=False):
        pts = [self.p(x, y) for x, y in points]
        if closed:
            pts.append(pts[0])
        self.draw.line(pts, fill=255, width=round(self.width))
        for x, y in points:
            self.dot(x, y)

    def circle(self, x, y, r):
        cx, cy = self.p(x, y)
        r *= SUPERSAMPLE
        half = self.width / 2
        self.draw.ellipse((cx - r - half, cy - r - half, cx + r + half, cy + r + half), fill=255)
        self.draw.ellipse((cx - r + half, cy - r + half, cx + r - half, cy + r - half), fill=0)

    def arc(self, x, y, rx, ry, start, end):
        """Arc in degrees, clockwise from 3 o'clock (PIL's convention)."""
        cx, cy = self.p(x, y)
        rx *= SUPERSAMPLE
        ry *= SUPERSAMPLE
        half = self.width / 2
        self.draw.arc((cx - rx - half, cy - ry - half, cx + rx + half, cy + ry + half), start, end,
                      fill=255, width=round(self.width))
        for angle in (start, end):
            rad = math.radians(angle)
            self.dot(x + rx / SUPERSAMPLE * math.cos(rad), y + ry / SUPERSAMPLE * math.sin(rad))

    def rect(self, x0, y0, x1, y1, radius=2.5):
        half = self.width / 2
        box = [v * SUPERSAMPLE for v in (x0, y0, x1, y1)]
        r = radius * SUPERSAMPLE
        self.draw.rounded_rectangle((box[0] - half, box[1] - half, box[2] + half, box[3] + half), r + half, fill=255)
        self.draw.rounded_rectangle((box[0] + half, box[1] + half, box[2] - half, box[3] - half), max(r - half, 0), fill=0)

    def fill_polygon(self, *points):
        self.draw.polygon([self.p(x, y) for x, y in points], fill=255)


def icon_search(pen):
    pen.circle(10.5, 10.5, 6.5)
    pen.line((15.5, 15.5), (20.5, 20.5))


def icon_home(pen):
    pen.line((3.5, 11), (12, 3.8), (20.5, 11))
    pen.line((5.5, 9.5), (5.5, 20), (18.5, 20), (18.5, 9.5))
    pen.line((10, 20), (10, 14.5), (14, 14.5), (14, 20))


def icon_target(pen):
    pen.circle(12, 12, 9)
    pen.circle(12, 12, 5.2)
    pen.dot(12, 12, 1.9)


def icon_tag(pen):
    pen.line((3.5, 3.5), (11.5, 3.5), (20.5, 12.5), (12.5, 20.5), (3.5, 11.5), closed=True)
    pen.dot(8, 8, 1.6)


def icon_signal(pen):
    for x, top in ((4.5, 16.5), (9.5, 12.5), (14.5, 8), (19.5, 3.5)):
        pen.line((x, top), (x, 20))


def icon_spectrum(pen):
    # Overlapping channel "bumps", like the WiFi Spectrum chart itself.
    pen.arc(7.5, 19, 5, 12, 180, 360)
    pen.arc(13, 19, 4, 8, 180, 360)
    pen.arc(18.5, 19, 3.5, 5, 180, 360)


def icon_key(pen):
    pen.circle(7.5, 16.5, 4)
    pen.line((10.4, 13.6), (20.5, 3.5))
    pen.line((15.5, 8.5), (18.5, 11.5))
    pen.line((18, 6), (20.5, 8.5))


def icon_sun(pen):
    pen.circle(12, 12, 4)
    for i in range(8):
        a = math.radians(i * 45)
        pen.line((12 + 7 * math.cos(a), 12 + 7 * math.sin(a)), (12 + 9.3 * math.cos(a), 12 + 9.3 * math.sin(a)))


def icon_moon(pen):
    # Outline of a disc with an offset disc cut out of it.
    disc = Image.new("L", (pen.size, pen.size), 0)
    d = ImageDraw.Draw(disc)
    s = SUPERSAMPLE
    d.ellipse((3 * s, 3 * s, 21 * s, 21 * s), fill=255)
    d.ellipse((9.5 * s, -1.5 * s, 25 * s, 14 * s), fill=0)
    inner = disc.filter(ImageFilter.MinFilter(round(pen.width) | 1))
    outer = disc.filter(ImageFilter.MaxFilter(round(pen.width * 0.2) | 1))
    ring = ImageChops.subtract(outer, inner)
    pen.image.paste(255, mask=ring)


def icon_refresh(pen):
    start, end = 60, 330  # clockwise, ending at the arrowhead top right
    pen.arc(12, 12, 8, 8, start, end)
    a = math.radians(end)
    tip = (12 + 8 * math.cos(a), 12 + 8 * math.sin(a))
    heading = math.atan2(math.cos(a), -math.sin(a))  # clockwise tangent at the end of the arc
    wings = [
        (tip[0] - 4.5 * math.cos(heading + d), tip[1] - 4.5 * math.sin(heading + d))
        for d in (math.radians(45), math.radians(-45))
    ]
    pen.line(wings[0], tip, wings[1])


def icon_download(pen):
    pen.line((12, 3.5), (12, 15))
    pen.line((7.5, 10.5), (12, 15), (16.5, 10.5))
    pen.line((4, 15.5), (4, 20), (20, 20), (20, 15.5))


def icon_copy(pen):
    pen.rect(8.5, 8.5, 20, 20, 2.2)
    pen.line((4, 15.5), (4, 6), (4.6, 4.6), (6, 4), (15.5, 4))


def icon_eye(pen):
    pen.arc(12, 17.5, 10.5, 11, 212, 328)
    pen.arc(12, 6.5, 10.5, 11, 32, 148)
    pen.circle(12, 12, 3)


def icon_external(pen):
    pen.line((14, 3.8), (20.2, 3.8), (20.2, 10))
    pen.line((20.2, 3.8), (11, 13))
    pen.line((18, 13.5), (18, 20), (4, 20), (4, 6), (10.5, 6))


def icon_monitor(pen):
    pen.rect(2.5, 4, 21.5, 16, 2.2)
    pen.line((12, 16), (12, 20))
    pen.line((8, 20), (16, 20))


def icon_chevron_down(pen):
    pen.line((6, 9), (12, 15), (18, 9))


def icon_arrow_up_right(pen):
    pen.line((6.5, 17.5), (17.5, 6.5))
    pen.line((8, 6.5), (17.5, 6.5), (17.5, 16))


def icon_play(pen):
    pen.line((7, 4.5), (19, 12), (7, 19.5), closed=True)


def icon_stop(pen):
    pen.rect(5.5, 5.5, 18.5, 18.5, 2.5)


def icon_check(pen):
    pen.line((4.5, 12.5), (9.5, 17.5), (19.5, 6.5))


ICONS = {
    name[len("icon_"):].replace("_", "-"): fn
    for name, fn in globals().items() if name.startswith("icon_") and callable(fn)
}


def render_mask(name: str) -> Image.Image:
    pen = Pen()
    ICONS[name](pen)
    return pen.image


def write_icon_masks():
    data = {"sizes": [MIN_PX, MAX_PX], "icons": {}}
    for name in sorted(ICONS):
        master = render_mask(name)
        sizes = {}
        for px in range(MIN_PX, MAX_PX + 1):
            mask = master.resize((px, px), Image.LANCZOS)
            sizes[str(px)] = base64.b64encode(zlib.compress(mask.tobytes(), 9)).decode("ascii")
        data["icons"][name] = sizes
    os.makedirs(UI_DIR, exist_ok=True)
    with open(os.path.join(UI_DIR, "icons.json"), "w", encoding="utf-8") as f:
        json.dump(data, f, separators=(",", ":"))
    print(f"wrote {len(ICONS)} icons to Logo/ui/icons.json")


def hex_rgb(color: str):
    color = color.lstrip("#")
    return tuple(int(color[i:i + 2], 16) for i in (0, 2, 4))


def render_app_icon(icon_name: str) -> Image.Image:
    size = 1024
    tile = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    ImageDraw.Draw(tile).rounded_rectangle((0, 0, size - 1, size - 1), radius=int(size * 0.22), fill=APP_ICON_BG)
    glyph = render_mask(icon_name).resize((int(size * 0.6),) * 2, Image.LANCZOS)
    color = Image.new("RGBA", glyph.size, hex_rgb(APP_ICON_FG) + (255,))
    offset = (size - glyph.width) // 2
    tile.paste(color, (offset, offset), glyph)
    return tile


def main():
    write_icon_masks()

    brand = Image.open(BRAND_SOURCE).convert("RGBA")
    for px in sorted({round(s * k) for s in BRAND_LOGICAL_SIZES for k in UI_SCALES}):
        brand.resize((px, px), Image.LANCZOS).save(os.path.join(UI_DIR, f"brand_{px}.png"))
    print("wrote brand logos")

    os.makedirs(TOOLS_DIR, exist_ok=True)
    for script, meta in TOOL_META.items():
        tool = os.path.splitext(script)[0]
        image = render_app_icon(meta["icon"])
        image.save(os.path.join(TOOLS_DIR, f"{tool}.ico"), sizes=ICO_SIZES)
        image.resize((512, 512), Image.LANCZOS).save(os.path.join(TOOLS_DIR, f"{tool}.png"))
        print(f"wrote {tool} app icon")


if __name__ == "__main__":
    main()
