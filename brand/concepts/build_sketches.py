"""生成 Strongback 三种图标概念草稿（草图阶段，单色描边/填充混用）。"""
from __future__ import annotations

from pathlib import Path

OUT = Path(__file__).parent
HEAD = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 256 256" width="256" height="256" '
        'role="img" aria-labelledby="t">\n  <title id="t">{title}</title>\n')


def write(name: str, title: str, body: str) -> None:
    (OUT / name).write_text(HEAD.format(title=title) + body + "</svg>\n", encoding="utf-8")
    print("wrote", name)


# ---------- A：字母形 · S 型钢 ----------
# 一个等宽 40 的圆角 S：上横 → 右半圆 → 中横 → 左半圆 → 下横。
# 三个横向笔画的圆心距各 66，半圆半径取 33 正好相切，是纯几何的 S。
T = 40
CX_R, CY_R = 155, 95    # 右半圆圆心
CX_L, CY_L = 101, 161   # 左半圆圆心
RR = 33                 # 半圆半径
TOP_Y, MID_Y, BOT_Y = 62, 128, 194
X_LEFT_END, X_RIGHT_END = 48, 208


def concept_a() -> None:
    d = (f"M {X_LEFT_END} {TOP_Y} "
         f"H {CX_R} A {RR} {RR} 0 0 1 {CX_R} {MID_Y} "
         f"H {CX_L} A {RR} {RR} 0 0 0 {CX_L} {BOT_Y} "
         f"H {X_RIGHT_END}")
    write("concept-a-sbeam.svg", "Strongback 概念 A：S 型钢",
          f'  <path d="{d}" fill="none" stroke="#111111" stroke-width="{T}"/>\n')


# ---------- B：图形 · 承重对勾 ----------
# 对勾：短臂 45° 向下 → 拐点 → 长臂 45° 向上；拐点下方直落一根立柱（strongback 脊柱）到脚座。
# 短臂比长臂短得多，保证 16px 仍读作 “✓”。
def concept_b() -> None:
    s2 = 2 ** 0.5
    w = 36                      # 臂的垂直宽度
    h = w * s2 / 2              # 垂直投影半宽 ≈ 25.46
    vx, vy = 89, 158           # 拐点（中线）
    p0 = (53, 122)              # 短臂起点（中线）
    p2 = (203, 44)              # 长臂终点（中线）

    def seg(x0, y0, x1, y1):
        dx, dy = x1 - x0, y1 - y0
        ln = (dx * dx + dy * dy) ** 0.5
        nx, ny = -dy / ln * w / 2, dx / ln * w / 2
        return [(x0 + nx, y0 + ny), (x1 + nx, y1 + ny), (x1 - nx, y1 - ny), (x0 - nx, y0 - ny)]

    def poly(pts):
        return "M " + " L ".join(f"{x:.1f} {y:.1f}" for x, y in pts) + " Z"

    short = poly(seg(*p0, vx, vy))
    long_ = poly(seg(vx, vy, *p2))
    pillar = "M 73 150 H 105 V 212 H 73 Z"
    base = "M 41 212 H 137 V 226 H 41 Z"
    write("concept-b-checkstrut.svg", "Strongback 概念 B：承重对勾",
          f'  <g fill="#111111"><path d="{short}"/><path d="{long_}"/><path d="{pillar}"/><path d="{base}"/></g>\n')


# ---------- C：徽章 · I 型钢四段 ----------
# 正视图的 I 型钢（也是汉字“工”）：上下翼缘 + 腹板被三道横缝切成四块，
# 对应四阶段闭环 / 追加式事件账本。四块腹板总高与翼缘同构，整体近正方形。
def concept_c() -> None:
    x0, x1 = 48, 208
    flange = 40
    top = f"M {x0} 40 H {x1} V {40+flange} H {x0} Z"
    bot = f"M {x0} {256-40-flange} H {x1} V {256-40} H {x0} Z"
    web_y0, web_y1 = 80, 176
    web_x0, web_x1 = 100, 156
    gap = 10
    n = 4
    total = web_y1 - web_y0 - gap * (n - 1)
    h = total / n
    blocks, y = [], web_y0
    for _ in range(n):
        blocks.append(f"M {web_x0} {y:.1f} H {web_x1} V {y+h:.1f} H {web_x0} Z")
        y += h + gap
    body = ''.join(f'<path d="{p}"/>' for p in [top, bot, *blocks])
    write("concept-c-ibeam4.svg", "Strongback 概念 C：I 型钢四段",
          f'  <g fill="#111111">{body}</g>\n')


if __name__ == "__main__":
    concept_a(); concept_b(); concept_c()
