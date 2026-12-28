# v1.2.156 — Themes that reach everything

**Released 2026-12-28** · PyPI `novacode-cli==1.2.156` · tag `v1.2.156`

`/theme` now changes more of the screen, the light themes are readable, and the composer and status bar have a lighter design.

## New

- **The theme picker previews as you move.** Highlighting a theme applies it; Esc restores the one you had. Nova's own themes are listed first, then other dark themes, then light ones, with color swatches.
- **Your own themes.** Put a `.toml` file in `~/.nova/themes/` and it is listed in `/theme`. It needs a `name` and a `primary` color. A file that does not parse is skipped.

## Changed

- **Messages follow the theme.** Errors, warnings, success notes and highlights in the terminal UI use the active theme's colors instead of fixed ones.
- **Composer and status bar.** A `❯` prompt with a placeholder hint, a border that lights while you type, flatter mode toggles (an off toggle only lifts on hover), and a thinner context meter.
- **Code blocks** sit on the theme's surface with light or dark syntax colors, instead of the same dark box on every theme.
- **Headings** are bold rather than underlined.

## Fixed

- Warning and success text on the softened light themes was hard to read; status colors are now darkened to 4.5:1.
- `nova-obsidian` had navy panels on a warm theme.
- Secondary text in `nova-obsidian` and `nova-editorial` now clears 4.5:1.

## Install

```bash
uv tool upgrade novacode-cli
```
