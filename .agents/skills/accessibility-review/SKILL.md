---
name: accessibility-review
description: Run a WCAG 2.1 / 2.2 AA accessibility audit on a web page or template. Use when auditing color contrast, keyboard navigation, focus indicators, touch targets, ARIA landmarks, screen reader labels, zoom/reflow, or form accessibility.
metadata:
  source: https://github.com/anthropics/knowledge-work-plugins/blob/main/design/skills/accessibility-review/SKILL.md
triggers:
  - accessibility
  - a11y
  - wcag
  - アクセシビリティ
  - コントラスト
  - キーボード操作
---

# Accessibility Review (WCAG 2.1 / 2.2 AA)

Audit HTML/Jinja2 templates, CSS, and client-side JS against WCAG 2.1 / 2.2 AA.

## Core Checklist

### Perceivable
- **1.1.1 Non-text content**: meaningful images have `alt`; decorative icons/emoji have `aria-hidden="true"`
- **1.3.1 Info & relationships**: semantic landmarks (`header`, `nav`, `main`, `footer`), table headers (`th scope`), form fieldsets/legends
- **1.4.3 Contrast (minimum)**: normal text >= 4.5:1, large text (>=18pt / bold >=14pt) >= 3:1 — check **both light and dark themes**
- **1.4.10 Reflow**: usable at 320 CSS px width without horizontal page scrolling (data tables may scroll inside their own wrapper)
- **1.4.11 Non-text contrast**: UI component borders, focus rings, icons, and active tab indicators >= 3:1

### Operable
- **2.1.1 Keyboard**: every interactive action reachable and operable via keyboard (Tab, Enter, Space, Escape for menus/modals)
- **2.4.1 Bypass blocks**: skip link to `<main>` content when top navigation/tabs are repeated
- **2.4.3 Focus order**: logical order matching visual flow; no focus traps outside open modals
- **2.4.7 Focus visible**: clear `:focus-visible` indicator across light and dark modes
- **2.5.8 / 2.5.5 Target size**: minimum 24×24 CSS px (WCAG 2.2 AA); 44×44 CSS px recommended for mobile touch controls. Before flagging a smaller target as noncompliant or deducting points, verify the WCAG 2.2 SC 2.5.8 exceptions: **spacing** (24px circle does not intersect other targets), **equivalent** (another >=24px control achieves the same action on the page), **inline** (link inside a sentence/block of text), **user-agent control** (unmodified native browser input), and **essential** (presentation is legally or functionally required).

### Understandable
- **3.2.1 On focus**: no unexpected navigation or context change on focus alone
- **3.3.1 Error identification**: clear Japanese error text identifying what failed and how to fix it
- **3.3.2 Labels or instructions**: every input has an explicit `<label>` or `aria-label` plus format hint when needed

### Robust
- **4.1.2 Name, role, value**: custom widgets (`details/summary`, multiselect, dropdowns, toggles, tabs) expose accurate state (`aria-expanded`, `aria-selected`, `aria-current="page"`, `aria-live`)

## Verification Discipline

- Report exact foreground/background hex pairs and calculated contrast ratios when flagging contrast issues.
- Clearly distinguish **verified from CSS/HTML source** vs **verified in a real rendered browser** vs **unverified**.
