"""Export the PepsiCode P>_ brand identity (optional dependency: Pillow).

python scripts/generate_app_icon.py
Palette lives in pepsicode/branding.py; the original brand sheet is preserved
in assets/brand-reference.png. Packaging uses committed exports.
"""

from __future__ import annotations

import math
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from pepsicode.branding import INK, INK_TEXT, LIME, PAPER

ICON_SIZE = 512
BANNER_SIZE = (880, 280)
FRAMES = 40

# Smooth vector mark coordinates measured from assets/brand-reference.png (117 x 127).
MARK_W = 117.0
MARK_H = 127.0
CHEVRON = (
    (44.0, 15.5),
    (74.5, 45.5),
    (44.0, 75.5),
    (32.0, 63.5),
    (50.0, 45.5),
    (32.0, 27.5),
)
UNDERSCORE = (50.0, 106.0, 112.0, 127.0)  # x0, y0, x1, y1
# Bounding box of the white "pepsicode" wordmark in assets/brand-reference.png.
WORDMARK_CROP = (348, 114, 836, 212)


def _hex_rgb(color: str) -> tuple[int, int, int]:
    return int(color[1:3], 16), int(color[3:5], 16), int(color[5:7], 16)


def _lerp_color(c0: str, c1: str, t: float) -> tuple[int, int, int]:
    r0, g0, b0 = _hex_rgb(c0)
    r1, g1, b1 = _hex_rgb(c1)
    t = max(0.0, min(1.0, t))
    return (round(r0 + (r1 - r0) * t), round(g0 + (g1 - g0) * t), round(b0 + (b1 - b0) * t))


def _rounded_p_polygon(ox: float, oy: float, s: float) -> list[tuple[float, float]]:
    """Sample the outer silhouette of the P stem + semicircular bowl."""

    def arc(cx: float, cy: float, r: float, a0: float, a1: float, steps: int) -> list[tuple[float, float]]:
        return [
            (
                ox + (cx + r * math.cos(a0 + (a1 - a0) * i / steps)) * s,
                oy + (cy + r * math.sin(a0 + (a1 - a0) * i / steps)) * s,
            )
            for i in range(steps + 1)
        ]

    r_corner = 5.0
    pts: list[tuple[float, float]] = []
    # Top-left rounded corner
    pts.extend(arc(r_corner, r_corner, r_corner, math.pi, 1.5 * math.pi, 10))
    # Semicircular bowl on the right (center 71.5, 45.5, radius 45.5)
    pts.extend(arc(71.5, 45.5, 45.5, -0.5 * math.pi, 0.5 * math.pi, 48))
    # Inner junction at bottom of bowl -> stem right edge
    pts.append((ox + 34.0 * s, oy + 91.0 * s))
    # Stem bottom-right rounded corner
    pts.extend(arc(34.0 - r_corner, 127.0 - r_corner, r_corner, 0.0, 0.5 * math.pi, 10))
    # Stem bottom-left rounded corner
    pts.extend(arc(r_corner, 127.0 - r_corner, r_corner, 0.5 * math.pi, math.pi, 10))
    return pts


def _mark_svg_group(*, animated: bool = False) -> str:
    p_path = (
        "M 5 0 L 71.5 0 A 45.5 45.5 0 0 1 71.5 91 "
        "L 34 91 L 34 122 A 5 5 0 0 1 29 127 "
        "L 5 127 A 5 5 0 0 1 0 122 L 0 5 A 5 5 0 0 1 5 0 Z"
    )
    chev_pts = " ".join(f"{x:g},{y:g}" for x, y in CHEVRON)
    x0, y0, x1, y1 = UNDERSCORE
    chev_cls = ' class="chevron"' if animated else ""
    cur_cls = ' class="cursor"' if animated else ""
    return "\n".join(
        [
            f'<path d="{p_path}" fill="{LIME}"/>',
            f'<polygon{chev_cls} points="{chev_pts}" fill="{INK}"/>',
            f'<rect{cur_cls} x="{x0:g}" y="{y0:g}" width="{x1 - x0:g}" height="{y1 - y0:g}" rx="3.5" fill="{LIME}"/>',
        ]
    )


def svg(*, banner: bool = False, animated: bool = False) -> str:
    width, height = BANNER_SIZE if banner else (ICON_SIZE, ICON_SIZE)
    style = (
        """<style>
.cursor { animation: blink 1.4s ease-in-out infinite; }
.chevron { animation: nudge 2.8s ease-in-out infinite; }
@keyframes blink { 0%,45%,100% { opacity: 1; } 55%,85% { opacity: 0.08; } }
@keyframes nudge { 0%,18%,42%,100% { transform: translateX(0); } 28% { transform: translateX(3px); } }
@media (prefers-reduced-motion: reduce) { .cursor, .chevron { animation: none; } }
</style>"""
        if animated
        else ""
    )
    if banner:
        badge_x, badge_y, badge_s = 114, 68, 144
        mark_scale = 0.708
        mark_x = badge_x + 32.0
        mark_y = badge_y + 27.0
        defs = (
            '<defs><filter id="badge-shadow" x="-15%" y="-10%" width="130%" height="135%">'
            '<feDropShadow dx="0" dy="6" stdDeviation="8" flood-color="#0D1616" flood-opacity="0.14"/>'
            "</filter></defs>"
        )
        body = (
            f"{defs}\n"
            f'<rect width="{width}" height="{height}" fill="{PAPER}"/>\n'
            f'<rect x="{badge_x}" y="{badge_y}" width="{badge_s}" height="{badge_s}" rx="32" fill="{INK}" filter="url(#badge-shadow)"/>\n'
            f'<g transform="translate({mark_x:g} {mark_y:g}) scale({mark_scale:g})">\n{_mark_svg_group(animated=animated)}\n</g>\n'
            f"<text x=\"294\" y=\"168\" font-family=\"'Plus Jakarta Sans','Century Gothic','Segoe UI','DejaVu Sans',sans-serif\" "
            f'font-weight="700" font-size="90" letter-spacing="-1.5" fill="{INK_TEXT}">pepsicode</text>'
        )
    else:
        body = (
            f'<rect width="512" height="512" rx="112" fill="{INK}"/>\n'
            f'<g transform="translate(114 96) scale(2.52)">\n{_mark_svg_group()}\n</g>'
        )
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" role="img" aria-labelledby="logo-title">\n'
        f'<title id="logo-title">PepsiCode</title>\n'
        f"{style}\n{body}\n</svg>\n"
    )


def _cursor_opacity(phase: float | None) -> float:
    """Two crisp terminal blinks per loop with soft 2-frame transitions."""
    if phase is None:
        return 1.0
    sub = (phase * 2.0) % 1.0
    if sub < 0.45:
        return 1.0
    if sub < 0.55:
        return 1.0 - 0.92 * ((sub - 0.45) / 0.10)
    if sub < 0.85:
        return 0.08
    if sub < 0.95:
        return 0.08 + 0.92 * ((sub - 0.85) / 0.10)
    return 1.0


def _chevron_shift(phase: float | None) -> float:
    """Subtle prompt chevron nudge once per loop."""
    if phase is None:
        return 0.0
    if 0.14 <= phase <= 0.38:
        t = (phase - 0.14) / 0.24
        return 3.2 * math.sin(math.pi * t)
    return 0.0


def _draw_mark(draw: ImageDraw.ImageDraw, ox: float, oy: float, scale: float, *, phase: float | None = None) -> None:
    draw.polygon(_rounded_p_polygon(ox, oy, scale), fill=_hex_rgb(LIME))
    shift = _chevron_shift(phase)
    chev = [(ox + (x + shift) * scale, oy + y * scale) for x, y in CHEVRON]
    draw.polygon(chev, fill=_hex_rgb(INK))
    x0, y0, x1, y1 = UNDERSCORE
    opacity = _cursor_opacity(phase)
    cursor_color = _lerp_color(INK, LIME, opacity)
    draw.rounded_rectangle(
        (ox + x0 * scale, oy + y0 * scale, ox + x1 * scale, oy + y1 * scale),
        radius=3.5 * scale,
        fill=cursor_color,
    )


def _extract_reference_wordmark(target_height: int) -> Image.Image | None:
    """Extract the crisp wordmark alpha from assets/brand-reference.png and tint to INK_TEXT."""
    ref_path = ROOT / "assets/brand-reference.png"
    if not ref_path.is_file():
        return None
    ref = Image.open(ref_path).convert("RGB").crop(WORDMARK_CROP)
    # Luminance over the dark #111316 background cleanly yields anti-aliased alpha.
    bg = 26.0
    fg = 246.0
    gray = ref.convert("L")
    alpha = gray.point(lambda p: max(0, min(255, round((p - bg) * 255.0 / (fg - bg)))))
    bbox = alpha.getbbox()
    if bbox is None:
        return None
    alpha = alpha.crop(bbox)
    w, h = alpha.size
    new_w = round(w * target_height / h)
    alpha = alpha.resize((new_w, target_height), Image.Resampling.LANCZOS)
    tinted = Image.new("RGBA", alpha.size, (*_hex_rgb(INK_TEXT), 255))
    tinted.putalpha(alpha)
    return tinted


def _fallback_wordmark_font(size: int) -> ImageFont.FreeTypeFont:
    for path in (
        "C:/Windows/Fonts/GOTHICB.TTF",
        "C:/Windows/Fonts/segoeuib.ttf",
        "C:/Windows/Fonts/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/System/Library/Fonts/Helvetica.ttc",
    ):
        if Path(path).is_file():
            return ImageFont.truetype(path, size)
    raise RuntimeError("Install a bold sans-serif font or keep assets/brand-reference.png to export the wordmark.")


def render_icon() -> Image.Image:
    scale = 4
    w, h = ICON_SIZE * scale, ICON_SIZE * scale
    image = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((0, 0, w - 1, h - 1), radius=112 * scale, fill=_hex_rgb(INK))
    _draw_mark(draw, 114 * scale, 96 * scale, 2.52 * scale)
    return image.resize((ICON_SIZE, ICON_SIZE), Image.Resampling.LANCZOS)


def render_banner(*, phase: float | None = None, wordmark: Image.Image | None = None) -> Image.Image:
    scale = 2
    width, height = BANNER_SIZE
    w, h = width * scale, height * scale
    canvas = Image.new("RGBA", (w, h), (*_hex_rgb(PAPER), 255))

    badge_size = 144 * scale
    badge_radius = 32 * scale
    gap = 36 * scale

    if wordmark is None:
        wordmark = _extract_reference_wordmark(88 * scale)

    wm_width = wordmark.width if wordmark is not None else 450 * scale
    group_w = badge_size + gap + wm_width
    badge_x = (w - group_w) // 2
    badge_y = (h - badge_size) // 2

    # Subtle soft elevation shadow under the dark desktop badge (matching 02 DESKTOP).
    shadow_layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    sdraw = ImageDraw.Draw(shadow_layer)
    sdraw.rounded_rectangle(
        (badge_x, badge_y + 6 * scale, badge_x + badge_size, badge_y + badge_size + 6 * scale),
        radius=badge_radius,
        fill=(*_hex_rgb(INK), 38),
    )
    shadow_layer = shadow_layer.filter(ImageFilter.GaussianBlur(radius=10 * scale))
    canvas.alpha_composite(shadow_layer)

    draw = ImageDraw.Draw(canvas)
    draw.rounded_rectangle(
        (badge_x, badge_y, badge_x + badge_size, badge_y + badge_size),
        radius=badge_radius,
        fill=_hex_rgb(INK),
    )
    mark_scale = 0.708 * scale
    _draw_mark(draw, badge_x + 32.0 * scale, badge_y + 27.0 * scale, mark_scale, phase=phase)

    wm_x = badge_x + badge_size + gap
    if wordmark is not None:
        # Optical center: descender on "p" sits slightly below cap/x-height center.
        wm_y = (h - wordmark.height) // 2 + 4 * scale
        canvas.alpha_composite(wordmark, (wm_x, wm_y))
    else:
        font = _fallback_wordmark_font(86 * scale)
        draw.text((wm_x, h // 2 + 26 * scale), "pepsicode", font=font, fill=_hex_rgb(INK_TEXT), anchor="ls")

    return canvas.resize((width, height), Image.Resampling.LANCZOS).convert("RGB")


def main() -> None:
    public = ROOT / "pepsicode-client/public"
    desktop = ROOT / "pepsicode-client/assets"
    assets = ROOT / "assets"
    for directory in (public, desktop, assets):
        directory.mkdir(exist_ok=True)

    icon_svg = svg()
    (public / "app-icon.svg").write_text(icon_svg, encoding="utf-8")
    (public / "brand-mark.svg").write_text(icon_svg, encoding="utf-8")
    (assets / "logo.svg").write_text(svg(banner=True, animated=True), encoding="utf-8")

    icon = render_icon()
    icon.save(public / "app-icon.png")
    icon.save(desktop / "app-icon.ico", sizes=[(n, n) for n in (16, 24, 32, 48, 64, 128, 256)])

    wordmark = _extract_reference_wordmark(88 * 2)
    render_banner(wordmark=wordmark).save(assets / "logo.png")

    frames = [render_banner(phase=n / FRAMES, wordmark=wordmark) for n in range(FRAMES)]
    frames[0].save(
        assets / "logo.gif",
        save_all=True,
        append_images=frames[1:],
        duration=70,
        loop=0,
        disposal=2,
        optimize=True,
    )


if __name__ == "__main__":
    main()
