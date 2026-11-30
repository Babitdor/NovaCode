# NovaCode Website

![NovaCode emblem](assets/emblem-256.png)

Marketing and documentation site for [NovaCode](https://github.com/Babitdor/NovaCode),
an open-source terminal coding agent with readable memory, specialist delegation,
verification evidence and explicit tool controls.

**Live:** [Website](https://babitdor.github.io/NovaCode/) ·
[Documentation](https://babitdor.github.io/NovaCode/docs/) ·
[Changelog](https://babitdor.github.io/NovaCode/changelog/) ·
[Source](https://github.com/Babitdor/NovaCode)

## Site structure

- `index.html` — landing page and CSS-built product walkthroughs.
- `docs/index.html` — product and operating documentation.
- `changelog/index.html` — generated release archive.
- `404.html`, `llms.txt`, `sitemap.xml` and `robots.txt` — supporting pages and metadata.
- `DESIGN.md`, `PRODUCT.md` and `FEATURES.md` — design and content source briefs.

Static HTML, CSS and JavaScript; no build step, framework or bundler. Assets are
self-hosted. The published files belong on `Babitdor/NovaCode`'s **gh-pages**
branch. Release sources belong on **main**, in `changelog/CHANGELOG-v*.md`.
All site navigation and asset paths are relative because GitHub Pages serves the
site under `/NovaCode/`.

## Local preview

Run from the repository root:

```powershell
python -m http.server 4400
```

Then visit <http://localhost:4400/>.

The landing page includes five scroll walkthroughs. The specialist and approval
captures render the actual Nova TUI with seeded demonstration content; they do
not represent live agent work. Regenerate their SVG sources and WebP assets with
a Python environment containing Nova's development dependencies, Pillow,
Playwright and installed Microsoft Edge:

```powershell
python tools/capture_tutorial_tui.py --repo <path-to-NovaCode-source>
python tools/verify_walkthrough.py
python tools/verify_agent_view.py
python tools/verify_theme.py
```

The capture uses a temporary profile, disables normal startup hooks, and blocks
external socket connections. It also checks Escape from a specialist preview and
Reject in the approval dialog. Website checks cover every walkthrough in both
scroll directions, viewport resizing, agent view, mobile, reduced motion and no JS.

The changelog embeds the complete saved archive and checks GitHub's main branch for
new and edited releases on each visit. It downloads only changed entries, at most four
at a time. GitHub API limits or network failures leave the saved archive available.
Native release disclosure controls also work without JavaScript. Existing release
links such as `#v1-0-30` and `#v1.0.30` open the matching entry.

Refresh the saved archive before publishing:

```powershell
python tools/make_changelog_page.py --source-dir <path-to-NovaCode-source>/changelog
```

Omit `--source-dir` to fetch the Markdown from GitHub instead. The Changelog workflow
also checks out main as its source and commits generated changes to gh-pages.
It runs when the generator/workflow changes, or by manual dispatch on gh-pages.
Scheduled workflows require a copy on the repository's default branch; a schedule
on gh-pages alone does not run. GitHub does not trigger a Pages build from a bot's
`GITHUB_TOKEN` commit, so publish the refreshed archive through your regular Pages
deployment. Browser updates do not depend on rebuilding the archive.

Regression checks require Python Playwright (`python -m pip install playwright`)
and installed Microsoft Edge:

```powershell
python tools/verify_site.py
python -m unittest tools.test_changelog_generator
```

Add `--live` to `tools/verify_site.py` to check the real main branch instead of
the deterministic network fixtures.

This checks every local link/asset, documentation topics and history, release
permalinks and keyboard controls, simulated live updates and network failures,
mobile layouts, reduced motion and reading without JavaScript. Screenshots and a
report are written to `.shots/repair/`.

Install optional accessibility checks with:

```powershell
npm install --no-save --no-package-lock --ignore-scripts axe-core
```

The browser check includes axe when it is present.
