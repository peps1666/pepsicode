"""Export the PepsiCode P>_ brand identity (optional dependency: Pillow).

python scripts/generate_app_icon.py
Palette lives in pepsicode/branding.py. Packaging uses committed exports.
"""

from __future__ import annotations

import math
import sys
from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from pepsicode.branding import INK, INK_TEXT, LIME, PAPER

ICON_SIZE = 512
BANNER_SIZE = (820, 220)

# Refined vector mark coordinates (114 x 126).
MARK_W = 114.0
MARK_H = 126.0
CHEVRON = (
    (42.0, 14.0),
    (74.0, 45.0),
    (42.0, 76.0),
    (30.0, 64.0),
    (49.0, 45.0),
    (30.0, 26.0),
)
UNDERSCORE = (50.0, 107.0, 112.0, 126.0)  # x0, y0, x1, y1


def _hex_rgb(color: str) -> tuple[int, int, int]:
    return int(color[1:3], 16), int(color[3:5], 16), int(color[5:7], 16)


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

    r_corner = 5.5
    pts: list[tuple[float, float]] = []
    pts.extend(arc(r_corner, r_corner, r_corner, math.pi, 1.5 * math.pi, 10))
    pts.extend(arc(69.0, 45.0, 45.0, -0.5 * math.pi, 0.5 * math.pi, 48))
    pts.append((ox + 34.0 * s, oy + 90.0 * s))
    pts.extend(arc(34.0 - r_corner, 126.0 - r_corner, r_corner, 0.0, 0.5 * math.pi, 10))
    pts.extend(arc(r_corner, 126.0 - r_corner, r_corner, 0.5 * math.pi, math.pi, 10))
    return pts


def _mark_svg_group(*, animated: bool = False) -> str:
    p_path = (
        "M 5.5 0 L 69 0 A 45 45 0 0 1 69 90 "
        "L 34 90 L 34 120.5 A 5.5 5.5 0 0 1 28.5 126 "
        "L 5.5 126 A 5.5 5.5 0 0 1 0 120.5 L 0 5.5 A 5.5 5.5 0 0 1 5.5 0 Z"
    )
    chev_pts = " ".join(f"{x:g},{y:g}" for x, y in CHEVRON)
    x0, y0, x1, y1 = UNDERSCORE
    if animated:
        return "\n".join(
            [
                '<g class="mark-p">',
                f'  <path d="{p_path}" fill="{LIME}"/>',
                f'  <polygon class="mark-chevron" points="{chev_pts}" fill="{INK}"/>',
                "</g>",
                f'<rect class="mark-underscore" x="{x0:g}" y="{y0:g}" width="{x1 - x0:g}" height="{y1 - y0:g}" rx="4.5" fill="{LIME}"/>',
            ]
        )
    return "\n".join(
        [
            f'<path d="{p_path}" fill="{LIME}"/>',
            f'<polygon points="{chev_pts}" fill="{INK}"/>',
            f'<rect x="{x0:g}" y="{y0:g}" width="{x1 - x0:g}" height="{y1 - y0:g}" rx="4.5" fill="{LIME}"/>',
        ]
    )


def svg(*, banner: bool = False, animated: bool = False) -> str:
    width, height = BANNER_SIZE if banner else (ICON_SIZE, ICON_SIZE)
    if banner:
        style = (
            f"""<style>
.wordmark {{ fill: {INK_TEXT}; }}
@media (prefers-color-scheme: dark) {{
  .wordmark {{ fill: {PAPER}; }}
}}
"""
            + (
                """
.mark-p {
  transform-box: fill-box;
  transform-origin: 20% 100%;
  animation: p-jump 4s cubic-bezier(0.25, 0.8, 0.3, 1) infinite;
}
.mark-chevron {
  animation: chevron-push 4s ease-in-out infinite;
}
.mark-underscore {
  transform-box: fill-box;
  transform-origin: 50% 50%;
  animation: underscore-bounce 4s ease-out infinite;
}
@keyframes p-jump {
  0%, 100% { transform: translate(0, 0) scale(1, 1); }
  4% { transform: translate(0, 2.5px) scale(1.04, 0.94); }
  11% { transform: translate(0, -10px) scale(0.97, 1.03); }
  18% { transform: translate(0, 1.5px) scale(1.02, 0.97); }
  23% { transform: translate(0, 0) scale(1, 1); }
}
@keyframes chevron-push {
  0%, 8%, 24%, 100% { transform: translateX(0); }
  13% { transform: translateX(6px); }
  20% { transform: translateX(-1px); }
}
@keyframes underscore-bounce {
  0%, 17%, 26%, 100% { transform: translateY(0) scaleY(1); }
  18% { transform: translateY(3.5px) scaleY(0.85); }
  22% { transform: translateY(-2.5px) scaleY(1.05); }
}
@media (prefers-reduced-motion: reduce) {
  .mark-p, .mark-chevron, .mark-underscore { animation: none; }
}
"""
                if animated
                else ""
            )
            + "</style>"
        )
        badge_x, badge_y, badge_s = 48, 34, 152
        mark_scale = 0.76
        mark_x = badge_x + (badge_s - MARK_W * mark_scale) / 2.0
        mark_y = badge_y + (badge_s - MARK_H * mark_scale) / 2.0
        defs = (
            '<defs><filter id="badge-shadow" x="-15%" y="-10%" width="130%" height="135%">'
            '<feDropShadow dx="0" dy="6" stdDeviation="8" flood-color="#0A0D10" flood-opacity="0.22"/>'
            "</filter></defs>"
        )
        body = (
            f"{defs}\n"
            f'<rect x="{badge_x}" y="{badge_y}" width="{badge_s}" height="{badge_s}" rx="34" '
            f'fill="{INK}" stroke="#262C34" stroke-width="2" filter="url(#badge-shadow)"/>\n'
            f'<g transform="translate({mark_x:.2f} {mark_y:.2f}) scale({mark_scale:g})">\n{_mark_svg_group(animated=animated)}\n</g>\n'
            f'<text class="wordmark" x="236" y="143" '
            f"font-family=\"'Inter','SF Pro Display','Plus Jakarta Sans','Segoe UI','Helvetica Neue',Arial,sans-serif\" "
            f'font-weight="800" font-size="104" letter-spacing="-4">pepsicode</text>'
        )
    else:
        style = ""
        mark_scale = 2.58
        mark_x = (ICON_SIZE - MARK_W * mark_scale) / 2.0
        mark_y = (ICON_SIZE - MARK_H * mark_scale) / 2.0
        body = (
            f'<rect width="512" height="512" rx="116" fill="{INK}"/>\n'
            f'<g transform="translate({mark_x:.2f} {mark_y:.2f}) scale({mark_scale:g})">\n{_mark_svg_group()}\n</g>'
        )
    style_block = f"\n{style}" if style else ""
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" role="img" aria-labelledby="logo-title">\n'
        f'<title id="logo-title">PepsiCode</title>{style_block}\n{body}\n</svg>\n'
    )


def _draw_mark(draw: ImageDraw.ImageDraw, ox: float, oy: float, scale: float) -> None:
    draw.polygon(_rounded_p_polygon(ox, oy, scale), fill=_hex_rgb(LIME))
    chev = [(ox + x * scale, oy + y * scale) for x, y in CHEVRON]
    draw.polygon(chev, fill=_hex_rgb(INK))
    x0, y0, x1, y1 = UNDERSCORE
    draw.rounded_rectangle(
        (ox + x0 * scale, oy + y0 * scale, ox + x1 * scale, oy + y1 * scale),
        radius=4.5 * scale,
        fill=_hex_rgb(LIME),
    )


def render_icon() -> Image.Image:
    scale = 4
    w, h = ICON_SIZE * scale, ICON_SIZE * scale
    image = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((0, 0, w - 1, h - 1), radius=116 * scale, fill=_hex_rgb(INK))
    mark_scale = 2.58
    ox = (ICON_SIZE - MARK_W * mark_scale) / 2.0
    oy = (ICON_SIZE - MARK_H * mark_scale) / 2.0
    _draw_mark(draw, ox * scale, oy * scale, mark_scale * scale)
    return image.resize((ICON_SIZE, ICON_SIZE), Image.Resampling.LANCZOS)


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


if __name__ == "__main__":
    main()
