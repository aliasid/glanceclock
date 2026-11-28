#!/usr/bin/env python3
"""
Bedside quarter-hour clock for a small framebuffer LCD (e.g. a 3.5" SPI screen).

- Shows the current hour, as large as will fit, in the centre of the screen.
- Rounds the minutes up to the next quarter hour and lights the one corner
  for the current quarter, clockwise like a clock face:
      minutes  0-15 -> top-right
      minutes 16-30 -> bottom-right
      minutes 31-45 -> bottom-left
      minutes 46-59 -> top-left
  (Set LIGHT_NEXT_QUARTER = True to shift this one position clockwise.)
  Each corner covers 25% of the screen's perimeter.
- Drawn in portrait orientation (rotated 90 degrees).
- Everything is drawn in red on black.
- Tries to set the LCD backlight very dim.

Writes straight to the framebuffer with Pillow (no X, no SDL needed).
Needs:  sudo apt install python3-pil fonts-dejavu-core
Run:    sudo python3 bedside_clock.py
"""

import glob
import os
import signal
import sys
import time
from datetime import datetime

from PIL import Image, ImageDraw, ImageFont

# ---------------------------------------------------------------- settings --
FB_NAME_MATCH = "ili9486"     # find the small screen by its driver name, since
                              # its /dev/fbN number changes with HDMI plugged/unplugged
FB_DEVICE = None              # or force a device, e.g. "/dev/fb1"
ROTATE = 0                    # 0 or 180 for landscape, 90 or 270 for portrait
                              # (pick whichever is upright for how the Pi sits)
USE_24_HOUR = False           # False -> 1..12, True -> 0..23
LIGHT_NEXT_QUARTER = False    # False: 5:40 lights bottom-left (current quarter)
                              # True:  5:40 lights top-left (next quarter)
RED_LEVEL = 255               # 1-255: how bright the red pixels are drawn
BACKLIGHT_FRACTION = 0.02     # fraction of max backlight (very, very dim)
BGR_PANEL = False             # set True if "red" shows up blue on your panel
CHECK_INTERVAL = 5            # seconds between clock checks
REFRESH_EVERY = 60            # force a full redraw this often (seconds)

FONT_PATHS = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
]

# Corner order, clockwise from top-right (like a clock face).
CORNERS = [("right", "top"), ("right", "bottom"),
           ("left", "bottom"), ("left", "top")]


# ------------------------------------------------------------ framebuffer --
def read_sys(path):
    with open(path) as fh:
        return fh.read().strip()


def fb_info(device):
    """Return (width, height, bits_per_pixel, stride) for a framebuffer."""
    base = "/sys/class/graphics/" + os.path.basename(device)
    width, height = (int(v) for v in read_sys(base + "/virtual_size").split(","))
    bpp = int(read_sys(base + "/bits_per_pixel"))
    try:
        stride = int(read_sys(base + "/stride"))
    except (OSError, ValueError):
        stride = width * bpp // 8
    try:
        name = read_sys(base + "/name")
    except OSError:
        name = "unknown"
    return width, height, bpp, stride, name


def build_channel_tables(bpp):
    """
    Lookup tables that turn an 8-bit intensity (0-255) into the bytes of one
    red pixel. One table per byte of the pixel, in memory order.
    """
    if bpp == 16:  # RGB565, little-endian
        lo, hi = bytearray(256), bytearray(256)
        for v in range(256):
            r5 = (v * RED_LEVEL * 31 + 255 * 255 // 2) // (255 * 255)
            val = r5 if BGR_PANEL else (r5 << 11)
            lo[v], hi[v] = val & 0xFF, val >> 8
        return [bytes(lo), bytes(hi)]

    zero = bytes(256)
    red = bytes(v * RED_LEVEL // 255 for v in range(256))
    if bpp == 24:  # BGR in memory
        return [red, zero, zero] if BGR_PANEL else [zero, zero, red]
    if bpp == 32:  # BGRX in memory
        return [red, zero, zero, zero] if BGR_PANEL else [zero, zero, red, zero]
    sys.exit(f"Unsupported framebuffer depth: {bpp} bpp")


def to_fb_bytes(img, tables, width, height, stride):
    """Convert an 'L' (intensity) image into raw red framebuffer bytes."""
    px = img.tobytes()
    n = len(tables)
    out = bytearray(len(px) * n)
    for i, table in enumerate(tables):
        out[i::n] = px.translate(table)
    row = width * n
    if stride != row:  # pad each row if the driver uses a wider line length
        pad = bytes(stride - row)
        out = b"".join(bytes(out[y * row:(y + 1) * row]) + pad
                       for y in range(height))
    return bytes(out)


def find_framebuffer():
    """Wait until the small screen's framebuffer exists and return its path."""
    if FB_DEVICE:
        candidates = lambda: [FB_DEVICE] if os.path.exists(FB_DEVICE) else []
    else:
        def candidates():
            found = []
            for base in sorted(glob.glob("/sys/class/graphics/fb[0-9]*")):
                try:
                    if FB_NAME_MATCH in read_sys(base + "/name"):
                        found.append("/dev/" + os.path.basename(base))
                except OSError:
                    pass
            return found

    waited = 0
    while True:
        found = candidates()
        if found:
            return found[0]
        if waited % 30 == 0:
            print(f"Waiting for the screen's framebuffer "
                  f"({FB_DEVICE or FB_NAME_MATCH})...", flush=True)
        time.sleep(1)
        waited += 1


def write_fb(data):
    with open(FB_DEVICE, "r+b") as fb:
        fb.seek(0)
        fb.write(data)


# -------------------------------------------------------------- backlight --
def set_backlight_dim():
    devices = glob.glob("/sys/class/backlight/*")
    if not devices:
        print("No controllable backlight found in /sys/class/backlight "
              "(many 3.5\" SPI screens have it wired permanently on).")
        print("Lower RED_LEVEL in the script to make the digits dimmer.")
        return
    for dev in devices:
        try:
            max_b = int(read_sys(dev + "/max_brightness"))
            if max_b <= 1:
                print(f"{dev}: backlight is on/off only, cannot dim it.")
                continue
            level = max(1, round(max_b * BACKLIGHT_FRACTION))
            with open(dev + "/brightness", "w") as fh:
                fh.write(str(level))
            print(f"{dev}: backlight set to {level}/{max_b}")
        except (OSError, ValueError) as err:
            print(f"{dev}: could not set backlight ({err}). Run with sudo?")


def hide_console_cursor():
    try:
        with open("/sys/class/graphics/fbcon/cursor_blink", "w") as fh:
            fh.write("0")
    except OSError:
        pass


# ---------------------------------------------------------------- drawing --
def find_font():
    for path in FONT_PATHS:
        if os.path.exists(path):
            return path
    sys.exit("No TrueType font found. Install one with:\n"
             "  sudo apt install fonts-dejavu-core")


def text_size(font, text):
    left, top, right, bottom = font.getbbox(text)
    return right - left, bottom - top


def fit_font_size(path, text, max_w, max_h):
    """Largest font size whose ink box for `text` fits in max_w x max_h."""
    lo, hi, best = 8, 2000, 8
    while lo <= hi:
        mid = (lo + hi) // 2
        w, h = text_size(ImageFont.truetype(path, mid), text)
        if w <= max_w and h <= max_h:
            best, lo = mid, mid + 1
        else:
            hi = mid - 1
    return best


def layout(width, height):
    """Corner geometry plus the biggest font that doesn't hit the corners."""
    short = min(width, height)
    margin = max(2, short // 40)
    thick = round(max(3, short // 30) * 1.5)   # corner line thickness
    gap = max(4, short // 40)

    # Each corner runs halfway along both edges it touches, so it covers
    # exactly 25% of the border; the four corners together form a full frame.
    arm_x = width // 2 - margin
    arm_y = height // 2 - margin

    # Digits fit inside the frame. "88" is the widest two-digit hour.
    font_path = find_font()
    inner_w = width - 2 * (margin + thick + gap)
    inner_h = height - 2 * (margin + thick + gap)
    size_two = fit_font_size(font_path, "88", inner_w, inner_h)

    # Single-digit hours are drawn twice as large, capped so they still fit
    # inside the frame ("8" is the widest single digit).
    size_one = min(2 * size_two, fit_font_size(font_path, "8", inner_w, inner_h))
    if size_one < 2 * size_two:
        print(f"Note: single digits capped at {size_one}pt "
              f"(2x would be {2 * size_two}pt) to fit the screen.")

    fonts = {1: ImageFont.truetype(font_path, size_one),
             2: ImageFont.truetype(font_path, size_two)}
    return fonts, margin, arm_x, arm_y, thick


def draw_corner(draw, horiz, vert, width, height, margin, arm_x, arm_y, thick):
    x_out = width - margin - 1 if horiz == "right" else margin
    y_out = height - margin - 1 if vert == "bottom" else margin
    dx = -1 if horiz == "right" else 1
    dy = -1 if vert == "bottom" else 1

    def rect(len_x, len_y):
        xa, xb = sorted((x_out, x_out + dx * (len_x - 1)))
        ya, yb = sorted((y_out, y_out + dy * (len_y - 1)))
        draw.rectangle([xa, ya, xb, yb], fill=255)

    rect(arm_x, thick)   # horizontal arm
    rect(thick, arm_y)   # vertical arm


def quarters_for(minute):
    if minute <= 15:
        return 1
    if minute <= 30:
        return 2
    if minute <= 45:
        return 3
    return 4


def hour_text(now):
    if USE_24_HOUR:
        return str(now.hour)
    return str(now.hour % 12 or 12)


def render(width, height, text, quarters, fonts, margin, arm_x, arm_y, thick):
    font = fonts[1] if len(text) == 1 else fonts[2]
    img = Image.new("L", (width, height), 0)
    draw = ImageDraw.Draw(img)
    # Light exactly one corner: the current quarter (or the next one).
    index = quarters % 4 if LIGHT_NEXT_QUARTER else quarters - 1
    horiz, vert = CORNERS[index]
    draw_corner(draw, horiz, vert, width, height,
                margin, arm_x, arm_y, thick)
    left, top, right, bottom = draw.textbbox((0, 0), text, font=font)
    x = (width - (right - left)) // 2 - left
    y = (height - (bottom - top)) // 2 - top
    draw.text((x, y), text, font=font, fill=255)
    return img


# ------------------------------------------------------------------- main --
def main():
    global FB_DEVICE
    FB_DEVICE = find_framebuffer()

    width, height, bpp, stride, name = fb_info(FB_DEVICE)
    print(f"Using {FB_DEVICE} ({name}): {width}x{height}, {bpp} bpp",
          flush=True)

    tables = build_channel_tables(bpp)

    # Draw on a "logical" canvas in the viewing orientation, then rotate it
    # to match the framebuffer.
    if ROTATE in (90, 270):
        log_w, log_h = height, width
    else:
        log_w, log_h = width, height
    fonts, margin, arm_x, arm_y, thick = layout(log_w, log_h)
    set_backlight_dim()
    hide_console_cursor()

    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))

    last_key, last_draw = None, 0.0
    try:
        while True:
            now = datetime.now()
            key = (hour_text(now), quarters_for(now.minute))
            if key != last_key or time.monotonic() - last_draw > REFRESH_EVERY:
                img = render(log_w, log_h, key[0], key[1],
                             fonts, margin, arm_x, arm_y, thick)
                if ROTATE:
                    img = img.rotate(ROTATE, expand=True)
                write_fb(to_fb_bytes(img, tables, width, height, stride))
                last_key, last_draw = key, time.monotonic()
            time.sleep(CHECK_INTERVAL)
    except KeyboardInterrupt:
        pass
    finally:
        blank = Image.new("L", (width, height), 0)
        try:
            write_fb(to_fb_bytes(blank, tables, width, height, stride))
        except OSError:
            pass


if __name__ == "__main__":
    main()
