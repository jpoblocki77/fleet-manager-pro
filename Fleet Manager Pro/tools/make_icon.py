"""Make fmpro/static/img/fmp.ico: the shield-and-truck logo (the same as the browser tab icon) for the tray and the .exe.

    python tools/make_icon.py
"""
import os

from PIL import Image, ImageDraw

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "..", "fmpro", "static", "img", "fmp.ico")
NAVY, RED, WHITE = (10, 26, 51, 255), (200, 16, 46, 255), (255, 255, 255, 255)


def bezier(p0, p1, p2, p3, n=24):
    pts = []
    for i in range(1, n + 1):
        t = i / n
        a, b, c, d = (1 - t) ** 3, 3 * (1 - t) ** 2 * t, 3 * (1 - t) * t ** 2, t ** 3
        pts.append((a * p0[0] + b * p1[0] + c * p2[0] + d * p3[0], a * p0[1] + b * p1[1] + c * p2[1] + d * p3[1]))
    return pts


def draw(size):
    k = size * 4 / 48                                           # drawn 4x larger, then scaled down (smooth edges)
    big = Image.new("RGBA", (size * 4, size * 4), (0, 0, 0, 0))
    d = ImageDraw.Draw(big)
    shield = [(24, 2), (44, 10), (44, 23)] + bezier((44, 23), (44, 35), (35.5, 43), (24, 46)) \
        + bezier((24, 46), (12.5, 43), (4, 35), (4, 23)) + [(4, 10)]
    d.polygon([(x * k, y * k) for x, y in shield], fill=NAVY, outline=RED, width=max(1, round(3 * k)))
    truck = [(11, 27), (26, 27), (26, 18), (31.5, 18), (36.5, 23), (36.5, 27), (38, 27), (38, 30), (11, 30)]
    d.polygon([(x * k, y * k) for x, y in truck], fill=WHITE)
    return big.resize((size, size), Image.LANCZOS)


if __name__ == "__main__":
    sizes = [16, 20, 24, 32, 40, 48, 64, 128, 256]
    imgs = [draw(s) for s in sizes]
    imgs[-1].save(OUT, format="ICO", sizes=[(s, s) for s in sizes], append_images=imgs[:-1])
    print("written:", os.path.abspath(OUT), os.path.getsize(OUT), "bytes")
