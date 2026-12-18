"""One ASCII shark swimming across the empty terminal home screen.

Shape proportions follow ascii-sharks (src/renderer.ts, src/world.ts),
Copyright (c) 2026 drewdi, MIT License:

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
"""

import math
from dataclasses import dataclass
from functools import cache, lru_cache

from .chrome import RESET, string_display_width, strip_ansi
from .theme import CYAN

FRAME_INTERVAL = 0.1
MIN_WIDTH, MIN_HEIGHT, MIN_VISIBLE_ROWS, MAX_CELLS = 50, 16, 8, 120_000
ROW_UNITS, _NODES, _MAX_BEND, _HISTORY_STEP, _MAX_HISTORY = 2.0, 24, 0.11, 0.05, 640
_BLOCK_TOP, _BLOCK_BOTTOM, _BODY_TINT, _QUANT, _MAX_LEVEL = "▀", "▄", (0.94, 0.98, 1.08), 13, 250
_PECTORAL, _PELVIC, _CAUDAL = (0.15, 0.43, 0.55, 0.26), (0.57, 0.65, 0.69, 0.085), 0.085
_DORSAL, _SECOND_DORSAL, _EYE, _GILLS = (0.33, 0.47), (0.71, 0.76), (0.10, 0.14), (0.19, 0.29)


def can_render(width: int, height: int) -> bool:
    return width >= MIN_WIDTH and height >= MIN_HEIGHT and width * height <= MAX_CELLS


def _clamp(value: float, low: float, high: float) -> float:
    return low if value < low else high if value > high else value


def _smoothstep(edge0: float, edge1: float, x: float) -> float:
    t = _clamp((x - edge0) / (edge1 - edge0), 0.0, 1.0)
    return t * t * (3.0 - 2.0 * t)


@lru_cache(maxsize=128)
def _half_width(s: float) -> float:
    if s < 0.13:
        return 0.09 * math.pow(math.sin((s / 0.13) * math.pi / 2), 0.95)
    if s < 0.3:
        return 0.09 + 0.016 * _smoothstep(0.13, 0.3, s)
    if s < 0.84:
        return 0.019 + 0.087 * math.pow(1 - (s - 0.3) / 0.54, 1.25)
    k = (s - 0.84) / 0.16
    return 0.019 * (1 - k) + 0.012 * math.sin(k * math.pi)


def _length(width: int, rows: int) -> float:
    return _clamp(min(width * 0.33, rows * 1.45), 16.0, 42.0)


@lru_cache(maxsize=1024)
def _swim_path(t: float, width: float, height: float) -> tuple[float, float]:
    cx = width * (0.5 + 0.04 * math.sin(t * 0.013 + 0.5))
    cy = height * (0.5 + 0.03 * math.sin(t * 0.017 - 1.1))
    ry = height * 0.24 * (1.0 + 0.08 * math.sin(t * 0.027 + 1.7))
    hx = width * 0.20 * (1.0 + 0.07 * math.sin(t * 0.023 + 0.9))
    straight, turn = 2.0 * hx, math.pi * ry
    p = (6.2 * t + 2.4 * math.sin(t * 0.07)) % (2.0 * (straight + turn))
    if p < straight:
        return cx - hx + p, cy - ry
    p -= straight
    if p < turn:
        a = -math.pi / 2 + p / ry
        return cx + hx + ry * math.cos(a), cy + ry * math.sin(a)
    p -= turn
    if p < straight:
        return cx + hx - p, cy + ry
    a = math.pi / 2 + (p - straight) / ry
    return cx - hx + ry * math.cos(a), cy + ry * math.sin(a)


def _body_nodes(t: float, width: float, height: float, length: float) -> list[tuple[float, float]]:
    seg = length / (_NODES - 1)
    px, py = _swim_path(t, width, height)
    when, arcs, angles, total, need = t, [0.0], [0.0], 0.0, seg * (_NODES - 1) * 1.05
    while total < need and len(arcs) < _MAX_HISTORY:
        when -= _HISTORY_STEP
        x, y = _swim_path(when, width, height)
        if (step := math.hypot(x - px, y - py)) < 1e-6:
            continue
        total += step
        arcs.append(total)
        angles.append(math.atan2(y - py, x - px))
        px, py = x, y
    nodes = [_swim_path(t, width, height)]
    angle, idx = (angles[1] if len(angles) > 1 else 0.0), 0
    for k in range(1, _NODES):
        while idx + 1 < len(arcs) - 1 and arcs[idx + 1] < k * seg:
            idx += 1
        delta = math.atan2(math.sin(angles[idx] - angle), math.cos(angles[idx] - angle))
        angle += _clamp(delta, -_MAX_BEND, _MAX_BEND)
        nodes.append((nodes[-1][0] + math.cos(angle) * seg, nodes[-1][1] + math.sin(angle) * seg))
    return nodes


def _pose(t: float, width: float, height: float) -> tuple[list[tuple[float, float]], dict]:
    length = _length(int(width), int(round(height / ROW_UNITS)))
    nodes = _body_nodes(t, width, height, length)
    (x0, y0), (x1, y1), (x2, y2) = (_swim_path(t - dt, width, height) for dt in (0.0, 0.1, 0.45))
    speed = math.hypot(x0 - x1, y0 - y1) / 0.1
    heading, turned = math.atan2(y0 - y1, x0 - x1), math.atan2(y1 - y2, x1 - x2)
    turn = math.atan2(math.sin(heading - turned), math.cos(heading - turned)) / 0.35
    phase, swim, count = t * (2.2 + speed * 0.10), _clamp(speed / 4.5, 0.55, 1.3), len(nodes)
    waved: list[tuple[float, float]] = []
    for k, (px, py) in enumerate(nodes):
        s = k / (count - 1)
        a, b = max(0, k - 1), min(count - 1, k + 1)
        tx, ty = nodes[a][0] - nodes[b][0], nodes[a][1] - nodes[b][1]
        norm = math.hypot(tx, ty) or 1.0
        off = length * 0.055 * (0.1 + 0.9 * math.pow(s, 1.8)) * swim * math.sin(phase - s * 5.2)
        waved.append((px - ty / norm * off, py + tx / norm * off))
    return waved, {
        "length": length,
        "speed": speed,
        "phase": phase,
        "bank": _clamp(turn * 0.45, -0.35, 0.35),
        "flex": 1.0 + 0.06 * math.sin(phase * 0.5),
    }


def _in_triangle(px, py, a, b, c) -> bool:
    d1 = (px - b[0]) * (a[1] - b[1]) - (a[0] - b[0]) * (py - b[1])
    d2 = (px - c[0]) * (b[1] - c[1]) - (b[0] - c[0]) * (py - c[1])
    d3 = (px - a[0]) * (c[1] - a[1]) - (c[0] - a[0]) * (py - a[1])
    return not ((d1 < 0 or d2 < 0 or d3 < 0) and (d1 > 0 or d2 > 0 or d3 > 0))


def _fill_triangle(marks, width: int, sub_rows: int, a, b, c, notch=None) -> None:
    xs, ys = (a[0], b[0], c[0]), (a[1], b[1], c[1])
    c0, c1 = max(0, int(math.floor(min(xs)))), min(width - 1, int(math.ceil(max(xs))))
    r0, r1 = max(0, int(math.floor(min(ys)))), min(sub_rows - 1, int(math.ceil(max(ys))))
    for row in range(r0, r1 + 1):
        py = row + 0.5
        for col in range(c0, c1 + 1):
            if _in_triangle(col + 0.5, py, a, b, c) and (notch is None or not _in_triangle(col + 0.5, py, *notch)):
                marks.setdefault((row, col), (1, 0.0, 0.0, 0.0, 0.0, 0.0))


def _fin_geom(spine, normals, count: int, s0: float, s1: float, length: float, sweep: float, tip: float, side: float):
    k0, k1 = min(count - 2, int(round(s0 * (count - 1)))), min(count - 2, int(round(s1 * (count - 1))))
    p0, p1 = spine[k0], spine[k1]
    bx, by = p1[0] - p0[0], p1[1] - p0[1]
    blen, (nx, ny) = math.hypot(bx, by) or 1.0, normals[k1]
    apex = (p1[0] + bx / blen * length * sweep + nx * tip * side, p1[1] + by / blen * length * sweep + ny * tip * side)
    return p0, p1, apex, nx, ny


def _rasterize(spine, width: int, sub_rows: int, info: dict) -> dict:
    marks: dict[tuple[int, int], tuple] = {}
    length, count = info["length"], len(spine)
    centers, normals, widths = [], [], []
    for k, (px, py) in enumerate(spine):
        a, b = max(0, k - 1), min(count - 1, k + 1)
        tx, ty = spine[b][0] - spine[a][0], spine[b][1] - spine[a][1]
        norm, s = math.hypot(tx, ty) or 1.0, k / (count - 1)
        centers.append((px, py, s))
        normals.append((-ty / norm, tx / norm))
        widths.append(_half_width(s) * length)
    for k in range(count - 1):
        (ax, ay, sa), (bx, by, sb) = centers[k], centers[k + 1]
        wa, wb, (nax, nay), (nbx, nby) = widths[k], widths[k + 1], normals[k], normals[k + 1]
        for j in range(3):
            f = j / 3.0
            px, py, s, w = ax + (bx - ax) * f, ay + (by - ay) * f, sa + (sb - sa) * f, max(0.3, wa + (wb - wa) * f)
            nx, ny = nax + (nbx - nax) * f, nay + (nby - nay) * f
            norm = math.hypot(nx, ny) or 1.0
            nx, ny, v = nx / norm, ny / norm, -w
            while v <= w:
                gx, gy = px + nx * v, py + ny * v
                if 0 <= gy < sub_rows and 0 <= gx < width:
                    key, margin = (int(gy), int(gx)), w - abs(v)
                    cur = marks.get(key)
                    if cur is None or cur[0] < 2 or (cur[0] == 2 and margin > cur[1]):
                        marks[key] = (2, margin, s, v, nx, ny)
                v += 0.5
    k3, k4 = min(count - 2, int(round(0.86 * (count - 1)))), min(count - 2, int(round(0.95 * (count - 1))))
    tnx, tny = normals[-1]
    for side in (1.0, -1.0):
        tip = length * _PECTORAL[3] * info["flex"] * (1.0 - side * info["bank"])
        p0, p1, apex, nx, ny = _fin_geom(spine, normals, count, _PECTORAL[0], _PECTORAL[1], length, 0.12, tip, side)
        mid = (
            p1[0] + (apex[0] - p1[0]) * 0.45 - nx * tip * side * 0.16,
            p1[1] + (apex[1] - p1[1]) * 0.45 - ny * tip * side * 0.16,
        )
        _fill_triangle(marks, width, sub_rows, p0, p1, apex, (p1, mid, apex))
        p0, p1, apex, _, _ = _fin_geom(
            spine, normals, count, _PELVIC[0], _PELVIC[1], length, 0.02, length * _PELVIC[3], side
        )
        _fill_triangle(marks, width, sub_rows, p0, p1, apex)
        tail = (spine[-1][0] + tnx * length * _CAUDAL * side, spine[-1][1] + tny * length * _CAUDAL * side)
        _fill_triangle(marks, width, sub_rows, spine[k3], spine[k4], tail)
    return marks


def _body_level(s: float, v: float, w: float, nx: float, ny: float, margin: float) -> int:
    across = 1.0 if w <= 1e-6 else min(1.0, abs(v) / w)
    side = 1.0 if v >= 0.0 else -1.0
    shade = _clamp(0.60 - across * across * 0.50 + (nx * side * -0.6 + ny * side * -0.8) * across * 0.30, 0.0, 1.0)
    if _EYE[0] <= s <= _EYE[1] and across > 0.5:
        return 14
    if _GILLS[0] <= s <= _GILLS[1] and across > 0.46 and int((s - _GILLS[0]) / (_GILLS[1] - _GILLS[0]) * 5) % 2 == 0:
        return 30
    if _DORSAL[0] <= s <= _DORSAL[1] and across < 0.2:
        return 158
    if _SECOND_DORSAL[0] <= s <= _SECOND_DORSAL[1] and across < 0.36:
        shade = max(shade, 0.84)
    return max(4, int((16 + 140 * math.pow(shade, 0.9)) * (0.32 + 0.68 * _clamp(margin / 0.8, 0.0, 1.0))))


def _level_rgb(level: int) -> tuple[int, int, int]:
    return (
        min(255, int(level * _BODY_TINT[0])),
        min(255, int(level * _BODY_TINT[1])),
        min(255, int(level * _BODY_TINT[2])),
    )


def _colors_enabled() -> bool:
    return bool(CYAN)


@cache
def _ansi(top: int, bottom: int) -> str:
    if not _colors_enabled():
        return ""
    r, g, b = _level_rgb(top * _QUANT)
    bg = "\x1b[49m" if bottom < 0 else (lambda r2, g2, b2: f"\x1b[48;2;{r2};{g2};{b2}m")(*_level_rgb(bottom * _QUANT))
    return f"{RESET}\x1b[38;2;{r};{g};{b}m{bg}"


def _cells(width: int, height: int, elapsed: float) -> dict[int, dict[int, tuple[str, str]]]:
    if not can_render(width, height):
        return {}
    spine, info = _pose(max(0.0, elapsed), float(width), height * ROW_UNITS)
    marks, length = _rasterize(spine, width, height * 2, info), info["length"]
    levels: dict[tuple[int, int], list[int]] = {}
    for (row, col), hit in marks.items():
        level = 64 if hit[0] == 1 else _body_level(hit[2], hit[3], _half_width(hit[2]) * length, hit[4], hit[5], hit[1])
        levels.setdefault((row // 2, col), [-1, -1])[row % 2] = max(0, min(_MAX_LEVEL // _QUANT, level // _QUANT))
    grid: dict[int, dict[int, tuple[str, str]]] = {}
    for (row, col), (top, bottom) in levels.items():
        grid.setdefault(row, {})[col] = (
            (_BLOCK_TOP, _ansi(top, bottom)) if top >= 0 else (_BLOCK_BOTTOM, _ansi(bottom, -1))
        )
    return grid


def render_ocean(width: int, height: int, elapsed: float) -> list[str]:
    grid = _cells(width, height, elapsed)
    if not grid:
        return []
    water = " " * width
    result = [water] * height
    for y, row in grid.items():
        parts, pos = [], 0
        for col, (char, _) in sorted(row.items()):
            parts.extend((water[pos:col], char))
            pos = col + 1
        result[y] = "".join(parts) + water[pos:]
    return result


def _paint(cells: list[tuple[str, str]]) -> str:
    parts, prev = [], ""
    for char, style in cells:
        if style != prev:
            parts.append(style or RESET)
            prev = style
        parts.append(char)
    if prev:
        parts.append(RESET)
    return "".join(parts)


def compose_ocean(
    foreground: list[str], width: int, height: int, elapsed: float, protected_rows: set[int]
) -> list[str]:
    visible = max(0, min(height, min(protected_rows) if protected_rows else height))
    if visible < MIN_VISIBLE_ROWS or not (grid := _cells(width, visible, elapsed)):
        return foreground
    water, result = " " * width, []
    for y in range(height):
        text = foreground[y] if y < len(foreground) else ""
        if y >= visible or y in protected_rows:
            result.append(text)
            continue
        opaque = bool(strip_ansi(text).strip())
        start, prefix = (min(width, string_display_width(text)), text + RESET) if opaque else (0, "")
        if isinstance(grid, list):
            result.append(prefix + _paint(grid[y][start:]))
            continue
        if not (row := grid.get(y)):
            result.append(prefix + water[start:])
            continue
        parts, prev, pos = [prefix], "", start
        for col, (char, style) in sorted(row.items()):
            if col < start:
                continue
            if pos < col:
                if prev:
                    parts.append(RESET)
                    prev = ""
                parts.append(water[pos:col])
            if style != prev:
                parts.append(style or RESET)
                prev = style
            parts.append(char)
            pos = col + 1
        if prev:
            parts.append(RESET)
        result.append("".join(parts) + water[pos:])
    return result


@dataclass
class IdleSharks:
    started_at: float | None = None
    last_frame_at: float | None = None

    def due(self, now: float) -> bool:
        return self.last_frame_at is None or now - self.last_frame_at >= FRAME_INTERVAL

    def _elapsed(self, now: float) -> float:
        if self.started_at is None:
            self.started_at = now
        self.last_frame_at = now
        return now - self.started_at

    def render(self, width: int, height: int, now: float) -> list[str]:
        return render_ocean(width, height, self._elapsed(now))

    def compose(self, frame: list[str], width: int, height: int, now: float, protected_rows: set[int]) -> list[str]:
        return compose_ocean(frame, width, height, self._elapsed(now), protected_rows)
