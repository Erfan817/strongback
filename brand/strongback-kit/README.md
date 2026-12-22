# Strongback 图标包

**方案**：D · 四段闭环校验  
**核心概念**：四段圆弧 = `Issue Diagnosis → Coding → Review → Validation` 四阶段闭环；中央琥珀色对勾 = 闭环验证通过。

## 色彩

| 名称 | HEX | 用途 |
|---|---|---|
| Ink 墨黑 | `#14181D` | 圆角底板 |
| Ivory 暖白 | `#F4EFE6` | 四段圆环、浅底字标 |
| Amber 琥珀 | `#F2A33A` | 中央对勾、品牌点缀 |

对比度：Ivory / Ink ≈ 15.9 : 1，Amber / Ink ≈ 8.6 : 1，均满足 WCAG AA。

## 文件清单

| 文件 | 说明 |
|---|---|
| `strongback-icon.svg` | 应用图标母版（256×256，深色圆角底板） |
| `strongback-icon-small.svg` | 小尺寸精简版（环更粗、缝更宽、对勾更粗，供 16/32/48 使用） |
| `strongback-symbol-color.svg` | 透明底品牌色符号 |
| `strongback-symbol-black.svg` / `strongback-symbol-white.svg` | 单色黑 / 反白符号 |
| `strongback-horizontal.svg` | 横向组合（浅色字标，深底用） |
| `strongback-horizontal-on-light.svg` | 横向组合（深色字标，浅底用） |
| `build_kit.py` | 可重建全部 SVG 的脚本 |
| `exports/` | 导出的 PNG 与 `favicon.ico` |
| `brand-board.html` / `render/board/` | 展示板 |

### exports/

- `icon-1024.png`、`icon-512.png`、`strongback-icon.png`（256）、`icon-64.png`、`icon-32.png`、`icon-16.png`
- `apple-touch-icon.png`（180×180）
- `favicon.ico`（16/32/48/64）、`favicon-16.png`、`favicon-32.png`、`favicon-48.png`

## 使用规则

- 最小尺寸：≤ 32px 时使用 `strongback-icon-small.svg`；≥ 48px 使用母版。
- 安全边距：四周至少留出图标宽度 10% 的空白，不贴边、不加投影或渐变。
- 允许：单色黑、反白、透明底符号；底色只能使用 Ink 或纯白/纯黑。
- 禁止：更改三段色值、旋转/倾斜、拉伸、把对勾改成其他颜色、在圆环上添加文字或额外图形。
- 字标由几何单线路径自绘，不依赖任何字体；横向组合的比例（图标 : 字标间距 : 字标高度）请勿单独调整。

## 待办

- 待 `desktop/`（Electron）初始化后，接入 `build.appId` 与图标路径，并重新用 `electron-builder` 生成平台图标。
- 对勾使用圆头描边，交付印刷前可在矢量编辑器里扩展为填充轮廓（`svg_audit.py` 已提示）。
- 本图标包未做商标近似检索，正式发布前建议做一次专业检索。

## 重建

```powershell
Set-Location brand/strongback-kit
python build_kit.py
```

需要 `C:\Users\aire\.claude\skills\logo-design\scripts\render_png.py` 时，按需重新导出 PNG。
