# v1.2.155 — Manual-only skills

**Released 2026-12-27** · PyPI `novacode-cli==1.2.155` · tag `v1.2.155`

Every skill's name and description takes room in the agent's context, whether or not you need it. Now you can keep a skill out until you call it.

## New

- **`disable-model-invocation: true` in a skill's frontmatter.** The model never sees that skill: it is left out of the skills listing, the per-turn suggestions and `skills_search`, and `skills_load` refuses it. You still run it with `/name` (or `$name`), and once you do, its reference files and tools work as before.
- **Mark any skill manual-only from the skills manager.** Press **M** or click **Manual** in `/skills`. This works for plugin and Claude skills you don't want to edit. The mark is saved per scope in `skills_prefs.json` (a new `"manual"` list next to `"disabled"`), and takes effect on the next turn. Marked skills show a "manual" label, and the preview says how to run them.

## Install

```bash
uv tool upgrade novacode-cli
```
