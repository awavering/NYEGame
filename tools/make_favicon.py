"""Draw the disco-ball favicon (the little picture in the browser tab).

    python tools/make_favicon.py

Writes two files to pages/assets/:

  favicon.png           32x32 pixel art, shown in browser tabs
  apple-touch-icon.png  180x180, the same picture blown up with sharp pixels
                        on a dark square, for "Add to Home Screen" on phones
                        (iPhones fill see-through areas with black, so we pick
                        the background ourselves)

The ball is drawn by maths rather than by hand: for every pixel inside the
circle we work out where it sits on a sphere, which mirror tile that is, and
how much light the tile catches. Change the numbers below and re-run to tweak
it. Uses Pillow (already installed by requirements-dev.txt).
"""

import math
import random
from pathlib import Path

from PIL import Image

SIZE = 32  # favicon size in pixels
CENTER_X, CENTER_Y = 15.5, 17.5  # middle of the ball (a bit low, to fit the string)
RADIUS = 13.5
TILE = 0.27  # size of one mirror tile, as an angle on the sphere (smaller = more tiles)
LIGHT = (-0.55, -0.6, 0.6)  # where the light comes from: left, top, front

# Colours (red, green, blue). Mostly silver tiles, with a few catching party lights.
GROUT = (52, 48, 78)  # the dark lines between tiles
SILVER = [(96, 96, 124), (138, 140, 168), (182, 186, 210), (222, 226, 242), (250, 250, 255)]
PARTY = [(255, 110, 199), (90, 220, 255), (255, 204, 51)]  # pink, cyan, gold (the game's accent)
OUTLINE = (40, 36, 64)
STRING = (169, 163, 201)
SPARKLE = (255, 204, 51)  # gold, so it shows on light and dark tabs
HOME_SCREEN_BACKGROUND = (18, 16, 31)  # the pages' --bg colour

OUT = Path(__file__).resolve().parent.parent / "pages" / "assets"


def tile_colour(row, col, brightness):
    """Colour of one mirror tile. Each tile gets a fixed random tilt (seeded by
    its position, so the picture is the same every run): real disco-ball
    mirrors never line up perfectly, and that's what makes them glitter."""
    rnd = random.Random(row * 1000 + col)
    if rnd.random() < 0.16:
        return rnd.choice(PARTY)
    level = brightness + rnd.uniform(-0.25, 0.25)
    index = round(max(0.0, min(1.0, level)) * (len(SILVER) - 1))
    return SILVER[index]


def draw_ball(img):
    length = math.sqrt(sum(v * v for v in LIGHT))
    light = [v / length for v in LIGHT]
    for y in range(SIZE):
        for x in range(SIZE):
            # Position on the ball, from -1 to 1 (pixel centres, hence the +0.5).
            nx = (x + 0.5 - CENTER_X) / RADIUS
            ny = (y + 0.5 - CENTER_Y) / RADIUS
            if nx * nx + ny * ny > 1:
                continue  # outside the circle: leave see-through
            nz = math.sqrt(1 - nx * nx - ny * ny)  # how far the surface bulges towards us
            # Which tile: latitude (up/down) and longitude (around).
            lat = math.asin(-ny)
            lon = math.atan2(nx, nz)
            row = lat / TILE
            # Rings near the top and bottom are shorter, so they get fewer tiles.
            col = lon * math.cos(lat) / TILE
            on_line = (row % 1) < 0.25 or (col % 1) < 0.25
            brightness = 0.25 + 0.75 * max(0.0, nx * light[0] + ny * light[1] + nz * light[2])
            colour = GROUT if on_line else tile_colour(math.floor(row), math.floor(col), brightness)
            # A dark rim so the ball stands out on light and dark browser tabs.
            if nx * nx + ny * ny > 0.86:
                colour = OUTLINE
            img.putpixel((x, y), colour + (255,))


def draw_extras(img):
    # The string the ball hangs from.
    top = round(CENTER_Y - RADIUS)
    for y in range(0, top + 1):
        img.putpixel((15, y), STRING + (255,))
    # Sparkles: little four-pointed stars where the light hits.
    for sx, sy, arm in ((5, 6, 2), (27, 5, 1), (28, 27, 1)):
        for d in range(-arm, arm + 1):
            img.putpixel((sx + d, sy), SPARKLE + (255,))
            img.putpixel((sx, sy + d), SPARKLE + (255,))


def main():
    img = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    draw_ball(img)
    draw_extras(img)
    img.save(OUT / "favicon.png")

    # Home-screen icon: scale up with NEAREST so pixels stay crisp squares.
    scale = 5  # 32 * 5 = 160, leaving a 10px border inside 180
    big = img.resize((SIZE * scale, SIZE * scale), Image.NEAREST)
    icon = Image.new("RGBA", (180, 180), HOME_SCREEN_BACKGROUND + (255,))
    icon.alpha_composite(big, (10, 10))
    icon.convert("RGB").save(OUT / "apple-touch-icon.png")
    print(f"Wrote {OUT / 'favicon.png'} and {OUT / 'apple-touch-icon.png'}")


if __name__ == "__main__":
    main()
