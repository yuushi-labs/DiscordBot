---
name: frontend-design
description: Evaluate or guide distinctive, intentional, human-crafted visual design instead of generic AI-template aesthetics. Use when assessing visual polish, typography, spacing, color palette cohesion, brand personality, and structural clarity of a web UI.
metadata:
  source: https://github.com/anthropics/skills/blob/main/skills/frontend-design/SKILL.md
triggers:
  - design
  - visual
  - ui
  - ux
  - デザイン
  - 見た目
  - 評価
---

# Frontend Design (Aesthetic Craft & Anti-Template Audit)

Evaluate a UI as a senior design lead who rejects generic, templated defaults and looks for cohesive, warm, human-crafted visual identity grounded in the product itself.

## What to Evaluate

1. **Product Grounding & Brand Personality**
   - Does the dashboard feel unmistakably like **Moriq** (calm, approachable, trustworthy Japanese Discord server management), or like an interchangeable generic admin template?
   - Are brand marks, headings, accent colors, and tone of copy consistent across login, overview, settings, feature tabs, and error pages?

2. **Color & Surface Hierarchy**
   - Are surfaces layered clearly (background → card/panel → inset/control → border) in **both light and dark themes** without muddy contrast or harsh white glare?
   - Is accent color used with restraint so primary actions, active tabs, and alerts stand out immediately?
   - Flag hard-coded colors that bypass design tokens (CSS variables).

3. **Typography & Information Density**
   - Clear heading hierarchy (`h1` / `h2` / `h3`), readable Japanese line-height (typically 1.5–1.75), line lengths comfortable for reading (<= ~80 chars for prose).
   - `font-variant-numeric: tabular-nums` on stats, timestamps, counts, and tables.
   - Avoid gratuitous ALL-CAPS eyebrows, overly decorative numbering, or visual clutter.

4. **Structural Restraint (Anti-AI-Slop)**
   - Avoid chopping every single control into identical rounded SaaS cards with heavy drop shadows.
   - Borders, dividers, and spacing should encode grouping and meaning rather than decorate.
   - Motion should answer user actions (open/expand/save/toast) rather than scatter fade-in effects everywhere.

5. **Copy as Design**
   - Clear, concise, natural Japanese labels ("変更を保存", "設定をリセット" rather than vague "送信" / "実行").
   - Helpful empty states and reassuring destructive-action prompts.
