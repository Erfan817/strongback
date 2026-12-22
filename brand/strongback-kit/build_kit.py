"""Strongback 图标包构建脚本：母版、小尺寸版、横向 lockup、字标。"""
from __future__ import annotations

import math
from pathlib import Path

OUT = Path(__file__).parent
INK = "#14181D"
IVORY = "#F4EFE6"
AMBER = "#F2A33A"

SVG_HEAD = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="{vb}" width="{w}" height="{h}" '
            'role="img" aria-labelledby="t">\n  <title id="t">{title}</title>\n')


def write(name: str, title: str, body: str, vb: str = "0 0 256 256", w: int = 256, h: int = 256) -> None:
    txt = SVG_HEAD.format(vb=vb, w=w, h=h, title=title) + body + "</svg>\n"
    (OUT / name).write_text(txt, encoding="utf-8")
    print("wrote", name)


# ---------------- 符号几何 ----------------
def loop_ring(cx: float, cy: float, ro: float, ri: float, gap_deg: float, n: int = 4, fill: str = IVORY) -> str:
    """n 段圆弧组成的环，每段之间留 gap_deg（单侧）角的缝。"""
    gap = math.radians(gap_deg)
    segs = []
    for i in range(n):
        mid = math.radians(-90 + i * 360 / n)
        a0 = mid - math.pi / n + gap
        a1 = mid + math.pi / n - gap
        p = []
        p.append((cx + ro * math.cos(a0), cy + ro * math.sin(a0)))
        p.append((cx + ro * math.cos(a1), cy + ro * math.sin(a1)))
        p.append((cx + ri * math.cos(a1), cy + ri * math.sin(a1)))
        p.append((cx + ri * math.cos(a0), cy + ri * math.sin(a0)))
        segs.append(
            f'<path d="M {p[0][0]:.1f} {p[0][1]:.1f} A {ro} {ro} 0 0 1 {p[1][0]:.1f} {p[1][1]:.1f} '
            f'L {p[2][0]:.1f} {p[2][1]:.1f} A {ri} {ri} 0 0 0 {p[3][0]:.1f} {p[3][1]:.1f} Z" fill="{fill}"/>')
    return "\n  ".join(segs)


def check_path(stroke: float, dx: float = 0, dy: float = 0) -> str:
    """中心对勾：圆头圆角描边。"""
    return (f'<path d="M {100 + dx} {131 + dy} L {120 + dx} {151 + dy} L {154 + dx} {111 + dy}" '
            f'fill="none" stroke="{AMBER}" stroke-width="{stroke}" stroke-linecap="round" '
            f'stroke-linejoin="round"/>')


# ---------------- 1. 应用图标母版（带底板） ----------------
def master() -> None:
    body = (f'  <rect width="256" height="256" rx="56" fill="{INK}"/>\n  '
            + loop_ring(128, 128, 92, 60, 9) + "\n  " + check_path(20) + "\n")
    write("strongback-icon.svg", "Strongback 应用图标", body)


# ---------------- 2. 小尺寸精简版（16/32/48 用） ----------------
# 环更粗、缝更宽、对勾更粗，保证 16px 下四段与对勾都还分得开。
def small() -> None:
    body = (f'  <rect width="256" height="256" rx="52" fill="{INK}"/>\n  '
            + loop_ring(128, 128, 100, 58, 11) + "\n  "
            + check_path(30, -2, 0) + "\n")
    write("strongback-icon-small.svg", "Strongback 小尺寸图标", body)


# ---------------- 3. 透明底符号（单色 / 反白 / 品牌色） ----------------
def symbol_transparent(fill_ring: str, fill_check: str, name: str, title: str) -> None:
    ring = loop_ring(128, 128, 92, 60, 9, fill=fill_ring)
    chk = (f'<path d="M 100 131 L 120 151 L 154 111" fill="none" stroke="{fill_check}" '
           f'stroke-width="20" stroke-linecap="round" stroke-linejoin="round"/>')
    write(name, title, f"  {ring}\n  {chk}\n")


# ---------------- 4. 字标（几何单线小写字） ----------------
STROKE = 24


def ellipse(cx: float, cy: float, rx: float, ry: float) -> str:
    return (f"M {cx} {cy - ry} A {rx} {ry} 0 1 1 {cx} {cy + ry} "
            f"A {rx} {ry} 0 1 1 {cx} {cy - ry} Z")


# 每个字形：(advance, [path d...])，y 向下，x-height 顶 0，基线 96
GLYPHS: dict[str, tuple[int, list[str]]] = {
    "s": (68, ["M 50 30 C 42 14, 14 14, 14 32 C 14 50, 50 46, 50 66 C 50 84, 18 84, 10 70"]),
    "t": (54, ["M 16 4 V 74 C 16 90, 28 90, 38 84", "M 2 22 H 42"]),
    "r": (60, ["M 12 84 V 12", "M 12 52 C 12 24, 36 12, 50 20"]),
    "o": (96, [ellipse(48, 48, 36, 36)]),
    "n": (84, ["M 12 84 V 12", "M 12 56 V 46 C 12 8, 66 8, 66 46 V 84"]),
    "g": (96, [ellipse(48, 48, 36, 36),
               "M 84 84 V 98 C 84 114, 40 116, 20 104"]),
    "b": (96, ["M 12 -30 V 84", ellipse(48, 48, 36, 36)]),
    "a": (90, [ellipse(44, 48, 34, 36), "M 78 84 V 12"]),
    "c": (82, ["M 68 22 A 34 36 0 1 0 68 74"]),
    "k": (86, ["M 12 -30 V 84", "M 68 12 L 16 56", "M 38 40 L 74 84"]),
}
SPACING = 20


def wordmark(fg: str, x: float, scale: float, stroke: float = STROKE) -> tuple[str, float]:
    """返回 (svg 片段, 缩放后总宽)。基线落在全局 y = WORDMARK_BASELINE。"""
    parts = []
    cur = 0.0
    for ch in "strongback":
        adv, paths = GLYPHS[ch]
        for d in paths:
            parts.append(
                f'<path d="{d}" transform="translate({cur:.1f} 0)" fill="none" stroke="{fg}" '
                f'stroke-width="{stroke}" stroke-linecap="round" stroke-linejoin="round"/>')
        cur += adv + SPACING
    cur -= SPACING
    # 字标字形范围：上伸 -42（b 的 -30 减半描边），下伸 116（g 钩底）
    top, bottom = -42.0, 116.0
    ty = 128 - (top + bottom) / 2 * scale
    inner = "\n    ".join(parts)
    frag = f'<g transform="translate({x:.1f} {ty:.1f}) scale({scale})">\n    {inner}\n  </g>'
    return frag, cur * scale


def horizontal(name: str, fg: str, check_color: str, title: str, with_tile: bool = True) -> None:
    icon_size = 256
    gap = 56
    wm_x = icon_size + gap if with_tile else 0
    wm, wm_w = wordmark(fg, wm_x, 1.04)
    total_w = int(wm_x + wm_w + 32)
    vb = f"0 0 {total_w} 256"
    parts = []
    if with_tile:
        parts.append(f'<rect width="256" height="256" rx="56" fill="{INK}"/>')
        parts.append(loop_ring(128, 128, 92, 60, 9))
        parts.append(f'<path d="M 100 131 L 120 151 L 154 111" fill="none" stroke="{check_color}" '
                     f'stroke-width="20" stroke-linecap="round" stroke-linejoin="round"/>')
    parts.append(wm)
    write(name, title, "  " + "\n  ".join(parts) + "\n", vb=vb, w=total_w, h=256)


if __name__ == "__main__":
    master()
    small()
    symbol_transparent("#111111", "#111111", "strongback-symbol-black.svg", "Strongback 符号（黑）")
    symbol_transparent("#FFFFFF", "#FFFFFF", "strongback-symbol-white.svg", "Strongback 符号（反白）")
    symbol_transparent(INK, AMBER, "strongback-symbol-color.svg", "Strongback 符号（品牌色）")
    horizontal("strongback-horizontal.svg", IVORY, AMBER, "Strongback 横向组合")
    horizontal("strongback-horizontal-on-light.svg", INK, AMBER, "Strongback 横向组合（浅底）", with_tile=True)
