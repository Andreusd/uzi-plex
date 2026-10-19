#!/usr/bin/env python3
"""Generate tray icons for Plex Stream Monitor."""

import os
from pathlib import Path
import cairo

ICONS_DIR = Path(__file__).resolve().parent
_icon = Path(os.path.expanduser("~/.config/plex-stream-monitor/plex-icon.png"))
if not _icon.exists():
    _icon = Path(os.path.expanduser("~/.config/plex-auto-downloader/plex-icon.png"))
PLEX_ICON = _icon


def make_icons():
    ICONS_DIR.mkdir(parents=True, exist_ok=True)
    if not PLEX_ICON.exists():
        print(f"Warning: {PLEX_ICON} not found")
        return

    src = cairo.ImageSurface.create_from_png(str(PLEX_ICON))
    sw, sh = src.get_width(), src.get_height()

    def make_icon(out_path: Path, badge_color=None):
        surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, 24, 24)
        ctx = cairo.Context(surf)

        target_size = 22.0
        scale = target_size / max(sw, sh)
        offset_x = (24.0 - sw * scale) / 2.0
        offset_y = (24.0 - sh * scale) / 2.0

        ctx.save()
        ctx.translate(offset_x, offset_y)
        ctx.scale(scale, scale)
        ctx.set_source_surface(src, 0, 0)
        ctx.get_source().set_filter(cairo.FILTER_BEST)
        ctx.paint()
        ctx.restore()

        if badge_color:
            ctx.arc(19.0, 19.0, 3.2, 0, 6.28)
            ctx.set_source_rgba(0.12, 0.12, 0.12, 0.95)
            ctx.fill()
            ctx.arc(19.0, 19.0, 2.5, 0, 6.28)
            ctx.set_source_rgba(*badge_color)
            ctx.fill()
            ctx.set_line_width(0.6)
            ctx.set_source_rgba(0.1, 0.1, 0.1, 0.7)
            ctx.stroke()

        surf.write_to_png(str(out_path))
        print(f"Generated {out_path.name}")

    make_icon(ICONS_DIR / "plex-tray.png")
    make_icon(ICONS_DIR / "plex-tray-active.png", badge_color=(0.2, 0.85, 0.3, 1.0))
    make_icon(ICONS_DIR / "plex-tray-downloading.png", badge_color=(0.2, 0.6, 1.0, 1.0))
    make_icon(ICONS_DIR / "plex-tray-error.png", badge_color=(0.9, 0.25, 0.2, 1.0))

    # Symbolic: generate clean chevron shape in Plex amber/gold
    from PIL import Image
    src_img = Image.open(str(PLEX_ICON)).convert("RGBA")
    sym_img = Image.new("RGBA", (144, 144), (0, 0, 0, 0))
    for y in range(144):
        for x in range(144):
            r, g, b, a = src_img.getpixel((x, y))
            # Extract chevron (high brightness / amber color)
            if a > 0 and r > 80:
                t = min(1.0, max(0.0, (r - 40) / 180.0))
                sym_img.putpixel((x, y), (229, 160, 13, int(255 * t)))

    # Scale chevron to 24x24
    sym_small = sym_img.resize((24, 24), Image.Resampling.LANCZOS)
    sym_small.save(str(ICONS_DIR / "plex-tray-symbolic.png"))
    print("Generated plex-tray-symbolic.png")


if __name__ == "__main__":
    make_icons()
