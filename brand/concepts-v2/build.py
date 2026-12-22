"""Strongback 图标概念 v2：应用图标（深色圆角底板 + 暖白主体 + 琥珀点缀）。"""
from __future__ import annotations

from pathlib import Path

OUT = Path(__file__).parent
INK = "#14181D"
IVORY = "#F4EFE6"
AMBER = "#F2A33A"

HEAD = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 256 256" width="256" height="256" '
        'role="img" aria-labelledby="t">\n  <title id="t">{title}</title>\n'
        '  <rect width="256" height="256" rx="56" fill="{ink}"/>\n')


def write(name: str, title: str, body: str) -> None:
    (OUT / name).write_text(HEAD.format(title=title, ink=INK) + body + "</svg>\n", encoding="utf-8")
    print("wrote", name)


# ---------- 1：S 缎带 ----------
# 等宽 36 的圆角 S，底横末段整段为琥珀色：S 的轮廓完整，颜色收在最后一笔，
# 对应四阶段闭环走到“验证通过”。
def c1() -> None:
    T = 36
    R = 34
    top_y, mid_y, bot_y = 60, 128, 196
    # 完整 S：上横 → 右半圆 → 中横 → 左半圆 → 下横
    d_all = (f"M 64 {top_y} H 160 A {R} {R} 0 0 1 160 {mid_y} "
             f"H 96 A {R} {R} 0 0 0 96 {bot_y} H 190")
    # 只给下横的最后一段上琥珀色，覆盖在 S 上
    d_tail = f"M 132 {bot_y} H 190"
    body = f'''
  <path d="{d_all}" fill="none" stroke="{IVORY}" stroke-width="{T}" stroke-linecap="butt"/>
  <path d="{d_tail}" fill="none" stroke="{AMBER}" stroke-width="{T}" stroke-linecap="butt"/>'''
    write("concept-1-ribbon-s.svg", "概念 1：S 缎带", body)


# ---------- 2：承重勾 ----------
# 暖白对勾压在琥珀色脊柱立柱上：斜梁 45°、端点平切；立柱与宽脚座连成一体，
# 既是 strongback（脊柱）也是承重底座。
def c2() -> None:
    def seg(x0, y0, x1, y1, w):
        dx, dy = x1 - x0, y1 - y0
        ln = (dx * dx + dy * dy) ** 0.5
        nx, ny = -dy / ln * w / 2, dx / ln * w / 2
        pts = [(x0 + nx, y0 + ny), (x1 + nx, y1 + ny), (x1 - nx, y1 - ny), (x0 - nx, y0 - ny)]
        return "M " + " L ".join(f"{x:.1f} {y:.1f}" for x, y in pts) + " Z"

    w = 38
    vx, vy = 100, 166
    short = seg(60, 126, vx, vy, w)
    long_ = seg(vx, vy, 204, 62, w + 2)
    pillar = "M 84 156 H 116 V 200 H 84 Z"
    base = "M 50 200 H 150 V 220 H 50 Z"
    body = f'''
  <g fill="{IVORY}">
    <path d="{short}"/>
    <path d="{long_}"/>
  </g>
  <g fill="{AMBER}">
    <path d="{pillar}"/>
    <path d="{base}"/>
  </g>'''
    write("concept-2-load-check.svg", "概念 2：承重勾", body)


# ---------- 3：方括号 + 对勾 ----------
# 一对粗括号像 Harness 的护栏把琥珀色对勾夹在中间：外部安全边界，内部验证通过。
def c3() -> None:
    body = f'''
  <g fill="none" stroke="{IVORY}" stroke-width="24" stroke-linejoin="miter" stroke-linecap="butt">
    <path d="M 98 62 H 62 V 194 H 98"/>
    <path d="M 158 62 H 194 V 194 H 158"/>
  </g>
  <path d="M 94 126 L 118 150 L 160 104" fill="none" stroke="{AMBER}" stroke-width="22"
        stroke-linecap="round" stroke-linejoin="round"/>'''
    write("concept-3-bracket-check.svg", "概念 3：方括号 + 对勾", body)


# ---------- 4：四段闭环 + 对勾 ----------
# 圆环切成四段弧（四阶段闭环），每段间留 18° 缝；中央琥珀色对勾表示整条闭环验证通过。
def c4() -> None:
    import math
    cx, cy = 128, 128
    ro, ri = 92, 60
    gap = math.radians(9)        # 每侧缝隙半角
    segs = []
    for i in range(4):
        mid = math.radians(-90 + i * 90)
        a0 = mid - math.pi / 4 + gap
        a1 = mid + math.pi / 4 - gap
        x0, y0 = cx + ro * math.cos(a0), cy + ro * math.sin(a0)
        x1, y1 = cx + ro * math.cos(a1), cy + ro * math.sin(a1)
        x2, y2 = cx + ri * math.cos(a1), cy + ri * math.sin(a1)
        x3, y3 = cx + ri * math.cos(a0), cy + ri * math.sin(a0)
        segs.append(f'<path d="M {x0:.1f} {y0:.1f} A {ro} {ro} 0 0 1 {x1:.1f} {y1:.1f} '
                    f'L {x2:.1f} {y2:.1f} A {ri} {ri} 0 0 0 {x3:.1f} {y3:.1f} Z" fill="{IVORY}"/>')
    body = "\n  " + "\n  ".join(segs) + f'''
  <path d="M 100 131 L 120 151 L 154 111" fill="none" stroke="{AMBER}" stroke-width="20"
        stroke-linecap="round" stroke-linejoin="round"/>'''
    write("concept-4-loop-check.svg", "概念 4：四段闭环 + 对勾", body)


if __name__ == "__main__":
    c1(); c2(); c3(); c4()
