# Web Interface Guidelines (Curated Partial Snapshot)

Source: `https://github.com/vercel-labs/web-interface-guidelines/blob/434b7f91364665f2f733b310ec54809bf8f37937/command.md`

> Note: This file is a curated partial snapshot adapted for Jinja2/HTML/CSS/JS dashboards. Do not claim 100% upstream coverage unless the upstream document itself is fetched and checked.

Review target files for compliance. Output concise, high-signal findings in `file:line` format.

## Accessibility

- Icon-only buttons need `aria-label`
- Form controls need `<label>` or `aria-label`
- Interactive elements need keyboard handlers (`keydown`/`keyup`)
- `<button>` for actions, `<a>` for navigation (not clickable `<div>`/`<span>`)
- Images need `alt` (or `alt=""` if decorative)
- Decorative icons/emoji need `aria-hidden="true"`
- Async updates (toasts, validation, status messages) need `aria-live="polite"`
- Prefer semantic HTML (`<button>`, `<a>`, `<label>`, `<table>`, `<nav>`, `<main>`, `<header>`) before ARIA
- Headings hierarchical `<h1>`–`<h6>`; include skip link for main content
- `scroll-margin-top` on heading anchors

## Focus States

- Interactive elements need visible focus (`:focus-visible` outline/ring)
- Never `outline: none` without a visible focus replacement
- Use `:focus-visible` over `:focus`
- Group focus with `:focus-within` for compound controls
- Sticky headers/footers/overlays must not cover the focused element

## Forms

- Inputs need `autocomplete` and meaningful `name`
- Use correct `type` (`email`, `tel`, `url`, `number`, `search`) and `inputmode`
- Never block paste
- Labels clickable (`for` or wrapping control)
- Disable spellcheck on codes, IDs, usernames (`spellcheck="false"`)
- Checkboxes/radios: label + control share a single hit target (no dead zones)
- Submit button stays enabled until request starts; show pending state during request
- Errors inline next to fields; focus first error on submit
- Placeholders end with `…` and show example patterns
- `autocomplete="off"` on non-auth fields where appropriate
- Warn before navigation with unsaved changes when editing long settings forms

## Animation

- Honor `prefers-reduced-motion`
- Animate `transform`/`opacity` only (compositor-friendly)
- Never `transition: all` — list properties explicitly
- Set correct `transform-origin`
- Animations interruptible and short

## Typography

- `…` not `...`
- Loading states end with `…` (e.g. `保存中…`, `読み込み中…`)
- `font-variant-numeric: tabular-nums` for number columns/stats/comparisons
- `text-wrap: balance` or `text-pretty` on headings where helpful

## Content Handling

- Text containers handle long user-generated content (`text-overflow: ellipsis`, `overflow-wrap: anywhere`)
- Flex children need `min-w-0` to allow text truncation
- Handle empty states cleanly (no broken layout for empty lists/strings)

## Images

- `<img>` needs explicit `width` and `height` (prevents CLS)
- Below-fold images: `loading="lazy"`

## Performance

- Large lists (>50 items): pagination, filtering, or `content-visibility: auto`
- No interleaved layout reads/writes in JS
- Cache-bust static assets (`?v=<hash>`)

## Navigation & State

- URL reflects state (filters, tabs, pagination, expanded panels in query params)
- Links use `<a href>` (supports middle-click / Ctrl+click)
- Destructive actions need confirmation modal or undo window — never immediate

## Touch & Interaction

- `touch-action: manipulation` (prevents double-tap zoom delay)
- `-webkit-tap-highlight-color` set intentionally
- `overscroll-behavior: contain` in modals/drawers/menus
- `autofocus` sparingly — desktop only; avoid on mobile

## Safe Areas & Layout

- Full-bleed layouts account for `env(safe-area-inset-*)`
- Avoid unwanted horizontal scrollbars on containers (`overflow-x`)
- Flex/grid over JS measurement for layout

## Dark Mode & Theming

- `color-scheme: light dark` (or `dark`/`light`) on `<html>` / meta
- `<meta name="theme-color">` matches active background
- Native `<select>`: explicit `background-color` and `color` (Windows dark mode)
- All colors via CSS custom properties — avoid hard-coded colors that break dark mode

## Locale & i18n

- Format dates/times and numbers consistently (e.g. `Intl.DateTimeFormat` / `Intl.NumberFormat` or consistent JP format)
- Brand names, code tokens, IDs protected from awkward breaking/translation where needed

## Anti-patterns (flag these)

- `user-scalable=no` or `maximum-scale=1`
- `transition: all`
- `outline: none` without `:focus-visible` replacement
- `<div>`/`<span>` with click handlers instead of `<button>`
- Images without `width`/`height`
- Form inputs without `<label>` / `aria-label`
- Icon buttons without `aria-label`
- Hardcoded colors outside CSS theme variables
