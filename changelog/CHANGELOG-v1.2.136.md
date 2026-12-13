# v1.2.136 — One tool search that finds the tool you mean

**Released 2026-12-13** · PyPI `novacode-cli==1.2.136` · tag `v1.2.136`

## Changed

- **One tool-search tool instead of three.** `search_tools` now covers names, wildcards, plain-language searches and regex (write `re:<pattern>`). The separate regex and keyword tools are gone: in recorded use the keyword one was never called and the regex one once in more than 8,000 tool calls, and three of them made the model choose between them. Old sessions that called them still load.
- **A search hit shows its arguments.** Each result lists the tool's arguments with `*` on the required ones (`queries*: [{use_case*, known_fields}], session: {id}`), in `search_tools` and in `tools.search` inside `eval`. Models stop guessing fields that do not exist, which caused most of the failed Composio calls in real bot sessions.
- **A name finds that tool and only that tool.** An exact name such as `COMPOSIO_MULTI_EXECUTE_TOOL` resolves with or without its server prefix (`nova-desktop_`). A name that matches nothing says `No registered tools match ...` and lists the closest real names, instead of returning unrelated tools whose descriptions share a word with it.

## Added

- **Several phrasings in one search.** `search_tools` takes a `queries` list (up to five) next to `query`: when unsure of the wording, send synonyms and verbs together. Tools that several phrasings find rank first.
- **Tools get search synonyms written for them.** A model writes 6 to 10 everyday phrasings for each tool once ("look something up online" for `web_search`, "kill the dev server" for `terminate_task`) and they are kept in `tool_synonyms.json` in the Nova home folder, so every later search stays local and offline. The writing runs in the background the first time a tool inventory appears, uses the configured subagent model when there is one, covers at most 600 tools per run, and stops after two failed batches. **It sends each tool's name and the start of its description to your model provider once.** Turn it off by setting `"tool_synonyms_enabled": false` in `Nova.config.json` in the Nova home folder; search then works as before.

## Fixed

- **Faster tool search.** The name check no longer compiles a pattern per tool on every search, and the search index is built in the background as soon as an inventory is known.

## Install

```bash
uv tool upgrade novacode-cli
```
