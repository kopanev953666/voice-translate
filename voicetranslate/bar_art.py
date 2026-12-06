"""Smooth pictures for the input bar, drawn with Pillow.

Tk's canvas draws circles and rounded corners without smoothing (jagged edges). Everything here is drawn
at SS times the size and scaled down, so edges are smooth. Buttons are drawn on the bar colour, so their
edges blend into the bar. The bar's own outer edge blends into a dark EDGE colour: the window's transparent
key colour cannot be blended, and a dark rim looks fine on any desktop.
"""

from __future__ import annotations

from PIL import Image, ImageDraw, ImageFont

SS = 4                     # supersampling factor

KEY = (1, 2, 3)            # = input_bar.KEY: transparent pixels of the window
EDGE = (24, 24, 24)
BAR_BG = (43, 43, 43)
BAR_BORDER = (72, 72, 72)
GRIP = (120, 120, 120)

ACCENT = (217, 119, 87)        # send button when there is text (Claude's orange)
ACCENT_HOVER = (231, 138, 106)
IDLE_BG = (58, 58, 58)
IDLE_HOVER = (78, 78, 78)
DISABLED_BG = (60, 60, 60)
DISABLED_FG = (130, 130, 130)
ICON = (225, 225, 225)
REPLY_FG = (158, 203, 255)
WHITE = (255, 255, 255)


def hex_of(rgb: tuple[int, int, int]) -> str:
    return "#%02x%02x%02x" % rgb


def _font(px: int, bold: bool = False):
    for name in (("segoeuib.ttf" if bold else "segoeui.ttf"), "arial.ttf"):
        try:
            return ImageFont.truetype(name, px)
        except OSError:
            continue
    return ImageFont.load_default()


def _down(img: Image.Image, w: int, h: int) -> Image.Image:
    return img.resize((w, h), Image.LANCZOS)


def bar_background(w: int, h: int, radius: float, k: float, grip_x: float) -> Image.Image:
    """The bar: rounded rectangle with a thin border and the drag dots; outside it — KEY."""
    W, H, R = w * SS, h * SS, radius * SS
    bw = max(1, round(k)) * SS
    big = Image.new("RGB", (W, H), EDGE)
    d = ImageDraw.Draw(big)
    d.rounded_rectangle((0, 0, W - 1, H - 1), R, fill=BAR_BORDER)
    d.rounded_rectangle((bw, bw, W - 1 - bw, H - 1 - bw), max(0, R - bw), fill=BAR_BG)
    # drag handle: 2 columns x 3 rows of dots, vertically centred on the first line
    cy = H / 2 if h <= 70 * k else H - 32 * k * SS
    r = 1.7 * k * SS
    for dx in (0, 7 * k * SS):
        for dy in (-7 * k * SS, 0, 7 * k * SS):
            x, y = grip_x * SS + dx, cy + dy
            d.ellipse((x - r, y - r, x + r, y + r), fill=GRIP)
    content = _down(big, w, h)
    mask_big = Image.new("L", (W, H), 0)
    ImageDraw.Draw(mask_big).rounded_rectangle((0, 0, W - 1, H - 1), R, fill=255)
    mask = _down(mask_big, w, h).point(lambda a: 255 if a >= 40 else 0)
    out = Image.new("RGB", (w, h), KEY)
    out.paste(content, (0, 0), mask)
    return out


def _canvas(size: int):
    big = Image.new("RGB", (size * SS, size * SS), BAR_BG)
    return big, ImageDraw.Draw(big)


def _shade(rgb, f):
    return tuple(max(0, min(255, round(c * f))) for c in rgb)


def enter_key(h: float, enabled: bool, hover: bool) -> Image.Image:
    """A keyboard key labelled «Enter ↵» (same action as pressing Enter). Grey while the field is empty."""
    H = int(round(h))
    font = _font(round(H * 0.36) * SS, bold=True)
    label = "Enter"
    text_w = font.getlength(label)
    arrow_w = H * 0.34 * SS
    pad = H * 0.3 * SS
    gap = H * 0.14 * SS
    W = int((pad * 2 + text_w + gap + arrow_w) / SS + 1)
    big = Image.new("RGB", (W * SS, H * SS), BAR_BG)
    d = ImageDraw.Draw(big)
    top = (ACCENT_HOVER if hover else ACCENT) if enabled else (IDLE_HOVER if hover else DISABLED_BG)
    fg = WHITE if enabled else DISABLED_FG
    rad = H * 0.24 * SS
    lip = max(2, round(H * 0.09)) * SS          # darker bottom edge: looks like a key
    d.rounded_rectangle((0, 0, W * SS - 1, H * SS - 1), rad, fill=_shade(top, 0.68))
    d.rounded_rectangle((0, 0, W * SS - 1, H * SS - 1 - lip), rad, fill=top)
    cy = (H * SS - lip) / 2
    bbox = font.getbbox(label)
    d.text((pad, cy - (bbox[1] + bbox[3]) / 2), label, font=font, fill=fg)
    # return arrow ↵: down from the top right, then left, with an arrow head
    lw = max(SS, round(H * 0.07 * SS))
    x1 = pad + text_w + gap + arrow_w
    x0 = x1 - arrow_w
    yt, yb = cy - arrow_w * 0.45, cy + arrow_w * 0.25
    d.line((x1, yt, x1, yb, x0, yb), fill=fg, width=lw, joint="curve")
    ah = arrow_w * 0.32
    d.polygon([(x0 - lw * 0.6, yb), (x0 + ah, yb - ah * 0.8), (x0 + ah, yb + ah * 0.8)], fill=fg)
    return _down(big, W, H)


def _mic_icon(d, cx, cy, R, fg):
    hw = R * 0.2
    top, bot = cy - R * 0.5, cy + R * 0.12
    d.rounded_rectangle((cx - hw, top, cx + hw, bot), hw, fill=fg)
    lw = max(SS, round(R * 0.09))
    ar = R * 0.36
    d.arc((cx - ar, cy - R * 0.36, cx + ar, cy + R * 0.3), 0, 180, fill=fg, width=lw)
    d.line((cx, cy + R * 0.3, cx, cy + R * 0.5), fill=fg, width=lw)
    d.line((cx - R * 0.24, cy + R * 0.5, cx + R * 0.24, cy + R * 0.5), fill=fg, width=lw)


ANIM_FRAMES = 30          # one loop of the recording / busy animations (x 40 ms = 1.2 s)


def _mix(c1, c2, t):
    return tuple(round(c1[i] + (c2[i] - c1[i]) * t) for i in range(3))


def mic_button(r: float, state: str, hover: bool, frame: int = 0, ring: float = 7.0) -> Image.Image:
    """Microphone: idle — mic icon; recording — four orange sound bars moving around a white stop square;
    busy (recognising / translating) — three dots hopping one after another.
    The picture is larger than the button by `ring` on each side (keeps the layout of the bar)."""
    import math
    size = int(2 * (r + ring) + 2)
    big, d = _canvas(size)
    c = size * SS / 2
    R = r * SS
    t = (frame % ANIM_FRAMES) / ANIM_FRAMES
    d.ellipse((c - R, c - R, c + R, c + R), fill=IDLE_HOVER if hover else IDLE_BG)
    if state == "recording":
        # four orange sound bars, two on each side of a white stop square (a click stops the recording)
        w = R * 0.08
        for i, slot in enumerate((-2, -1, 1, 2)):
            ph = 2 * math.pi * t - i * 0.9
            h = R * (0.1 + 0.26 * (0.5 + 0.5 * math.sin(ph)))
            x = c + (0.4 if abs(slot) == 1 else 0.62) * R * (1 if slot > 0 else -1)
            d.rounded_rectangle((x - w, c - h, x + w, c + h), w, fill=ACCENT)
        side = R * 0.2
        d.rounded_rectangle((c - side, c - side, c + side, c + side), side * 0.28, fill=WHITE)
    elif state == "busy":
        dr = R * 0.13
        for i in range(3):
            ph = (t - i * 0.15) % 1.0
            lift = math.sin(ph * 2 * math.pi) if ph < 0.5 else 0.0
            x = c + (i - 1) * R * 0.42
            y = c - lift * R * 0.25
            d.ellipse((x - dr, y - dr, x + dr, y + dr), fill=_mix((140, 140, 140), ACCENT, max(0.0, lift)))
    else:
        _mic_icon(d, c, c, R, ICON)
    return _down(big, size, size)


def reply_button(h: float, label: str, hover: bool) -> Image.Image:
    """Pill «🗨 RU»: translate Claude's last reply into the user's language."""
    H = int(round(h))
    font_px = round(H * 0.4) * SS
    font = _font(font_px, bold=True)
    text_w = font.getlength(label)
    icon_w = H * 0.42 * SS
    pad = H * 0.32 * SS
    gap = H * 0.16 * SS
    W = int((pad * 2 + icon_w + gap + text_w) / SS + 1)
    big = Image.new("RGB", (W * SS, H * SS), BAR_BG)
    d = ImageDraw.Draw(big)
    d.rounded_rectangle((0, 0, W * SS - 1, H * SS - 1), H * SS / 2, fill=IDLE_HOVER if hover else IDLE_BG)
    # speech bubble with three dots
    cy = H * SS / 2
    bx0, bx1 = pad, pad + icon_w
    by0, by1 = cy - icon_w * 0.42, cy + icon_w * 0.3
    d.rounded_rectangle((bx0, by0, bx1, by1), icon_w * 0.18, fill=REPLY_FG)
    d.polygon([(bx0 + icon_w * 0.18, by1 - 1), (bx0 + icon_w * 0.45, by1 - 1), (bx0 + icon_w * 0.12, by1 + icon_w * 0.28)],
              fill=REPLY_FG)
    dr = icon_w * 0.07
    for i in (-1, 0, 1):
        x, y = (bx0 + bx1) / 2 + i * icon_w * 0.24, (by0 + by1) / 2
        d.ellipse((x - dr, y - dr, x + dr, y + dr), fill=IDLE_HOVER if hover else IDLE_BG)
    tx = bx1 + gap
    bbox = font.getbbox(label)
    ty = cy - (bbox[1] + bbox[3]) / 2
    d.text((tx, ty), label, font=font, fill=REPLY_FG)
    return _down(big, W, H)
