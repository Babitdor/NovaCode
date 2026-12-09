# v1.2.125 — Install plugins the way Claude Code does; agents answer as themselves

**Released 2026-12-09** · PyPI `novacode-cli==1.2.125` · tag `v1.2.125`

## Plugins and marketplaces

Tested against Anthropic's official marketplace (316 plugins): 55 installed before this release, 312 install now.

- **Every source type the official catalog uses.** `url` and `git-subdir` plugins (260 of the 316) failed with "Unsupported marketplace source type". They install now, along with `sha` pins (a full commit wins over `ref`), a `path` on `github` and `url` sources, and bare plugin names under `metadata.pluginRoot`. `npm`, `archive` and `command` sources say they are not supported yet.
- **`marketplace add` takes Claude Code's forms:** `owner/repo`, `owner/repo#ref` or `owner/repo@ref`, a Git URL (with `#ref`), a local folder, a local `marketplace.json`, or an https link to one.
- **Marketplace commands match Claude Code.** `marketplace update` with no name updates every marketplace. `marketplace remove` uninstalls that marketplace's plugins and then removes it, instead of refusing. New aliases: `i`, `rm`, `ls`, `market`, and `marketplace rm`.
- **Plugin variables.** `${CLAUDE_PLUGIN_DATA}` (a per-plugin folder that survives updates, in `~/.nova/plugins/data/`) and `${CLAUDE_PROJECT_DIR}` now resolve in commands, agents, MCP configs and hooks. An MCP config that used either one failed to load.
- **Validation no stricter than Claude Code's.** These used to fail the whole install and now load:
  - hooks declared inline in `plugin.json`
  - MCP server and agent names with spaces (`"Mintlify Search"`)
  - frontmatter that is not strict YAML
  - hook timeouts up to 600 seconds

  `prompt`, `http` and `agent` hooks and JavaScript mods are skipped with a warning; skipped hooks never deny a tool call.
- **Windows.**
  - The official marketplace failed to add because its paths exceed 260 characters; Git now uses long paths.
  - Plugin hooks ran in WSL's `bash` (the first one on `PATH`); they now use Git Bash, as the bash tool has since v1.2.123.
  - `nova plugin` output no longer stops at the first `→` or `—`.
- **Git fetches never wait for a password.** A private repository without credentials fails at once instead of hanging. Large repositories get 5 minutes instead of 2.
- **Reserved names.** Claude Code's full list of official marketplace names now needs an `anthropics/` source, not only the `claude-` and `anthropic-` prefixes.

## Agents

- **A selected agent no longer answers as Nova.** Every system prompt opened with "You are **Nova**", and a selected agent's identity was only appended at the end: with Nora selected, the model read "You are Nova" at character 24 and "You are Nora" at character 27,823. It did the work and replied as Nova while the header said Nora. The opening line now names the selected agent (Serena, Ralph, Nora or Bambi); Nova and Team mode are unchanged.

## Verified

- Every plugin in Anthropic's official marketplace was installed in an isolated home folder: 312 of 316 succeed. Of the rest:
  - `xcode` uses a `command` source, which is macOS-only.
  - `sumup`'s repository no longer exists.
  - `sap-ux-fiori-tools` has a symlinked `.mcp.json` that Git on Windows checks out as plain text.
  - One large repository timed out under the old 2-minute limit and was not re-run.
- 23 new tests, across these areas:
  - each source form
  - the `add` forms
  - reserved names
  - removal with uninstall
  - plugin variables
  - Git Bash for hooks
  - aliases
  - the real catalog shapes above
  - the selected agent's identity, which also checks that the template still opens with the sentence being renamed
- The profile and plugin suites pass (181).

## Not verified

- A live Nora session with a real model: the prompt is fixed, but the replies have not been watched.
- The `/plugin` panel clicked through by hand. It uses the same service as `nova plugin`, which was tested.
- Still unsupported: plugin `userConfig` prompts, LSP servers, plugin `dependencies` and auto-update. Each is reported as a warning at install.

## Install

```sh
uv tool install --python 3.11 --force novacode-cli
# optional extras, for example voice and Bedrock:
uv tool install --python 3.11 --force "novacode-cli[voice,voice-kokoro,bedrock]"
```

Extras: `browser`, `voice`, `voice-orpheus`, `voice-parakeet`, `voice-pocket`,
`voice-whistle`, `voice-kokoro`, `voice-sano`, `bedrock`, `server`,
`agents-server`, `computer`.
