---
name: web-design-guidelines
description: Review UI code for Vercel Web Interface Guidelines compliance (100+ rules covering accessibility, focus states, forms, animation, typography, dark mode, touch & interaction, safe areas, and anti-patterns). Use when asked to review UI, check accessibility, audit design, review UX, or evaluate the web dashboard.
metadata:
  source: https://github.com/vercel-labs/agent-skills/tree/main/skills/web-design-guidelines
  upstream-snapshot: https://github.com/vercel-labs/web-interface-guidelines/blob/434b7f91364665f2f733b310ec54809bf8f37937/command.md
triggers:
  - ui
  - ux
  - web-design
  - accessibility
  - review ui
  - dashboard
  - ダッシュボード
  - 評価
---

# Web Interface Guidelines

Review HTML/Jinja2 templates, CSS, and JavaScript files for compliance with Web Interface Guidelines.

## How It Works

1. Read the bundled guidelines at [references/command.md](references/command.md).
2. Read the target UI files (`web/templates/*.html`, `web/static/*.css`, `web/static/*.js`, and relevant `web/routes/*.py`).
3. Check against all applicable rules in the guidelines.
4. Output concise, high-signal findings grouped by file in `file:line` format.
