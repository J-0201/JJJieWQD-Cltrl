# -*- coding: utf-8 -*-
"""Generate the multi-resolution Windows icon for JJJieWQD-Cltrl.

Source artwork lives beside this script as ``app_icon_source.png``.  The image
is center-cropped to a square, given a rounded-square alpha mask and exported
as ``app.ico`` (16-256 px) plus ``app.png`` (256 px preview).
"""
from pathlib import Path
from PIL import Image, ImageDraw

HERE = Path(__file__).resolve().parent
SRC = HERE / "app_icon_source.png"
OUT = HERE / "app.ico"


def load_icon(size: int = 512, radius_ratio: float = 0.22) -> Image.Image:
    img = Image.open(SRC).convert("RGBA")
    w, h = img.size
    side = min(w, h)
    left, top = (w - side) // 2, (h - side) // 2
    img = img.crop((left, top, left + side, top + side))

    # Render at 4x for a crisp anti-aliased rounded-square mask.
    big = size * 4
    img_big = img.resize((big, big), Image.LANCZOS)
    mask = Image.new("L", (big, big), 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        (0, 0, big - 1, big - 1), radius=int(big * radius_ratio), fill=255
    )
    alpha = Image.composite(img_big.getchannel("A"), Image.new("L", (big, big), 0), mask)
    img_big.putalpha(alpha)
    return img_big.resize((size, size), Image.LANCZOS)


def main():
    if not SRC.exists():
        raise SystemExit(f"icon source missing: {SRC}")
    img = load_icon(512)
    sizes = [(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (24, 24), (16, 16)]
    img.save(OUT, format="ICO", sizes=sizes)
    png = OUT.with_suffix(".png")
    img.resize((256, 256), Image.LANCZOS).save(png)
    print(f"icon written: {OUT} ({OUT.stat().st_size} bytes)")


if __name__ == "__main__":
    main()