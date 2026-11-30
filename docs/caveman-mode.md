# Caveman mode and token-efficiency research

## Available now

The **Caveman: off/on** button below the prompt composer activates the selected features.
Click it, focus it and press Enter, or use `/caveman`, `/caveman on`,
`/caveman off`, or `/caveman status`. The adjacent **Options** button and
`/caveman settings` open six independent switches. Each is selected by default;
the master mode remains opt-in. Save applies options; Cancel discards them.

Say less follows the installed Caveman skill's **full** intensity by default.
Select `lite`, `full`, `ultra`, `wenyan-lite`, `wenyan-full`, or `wenyan-ultra`
in Options, or run `/caveman <level>` to select a level and enable the master
switch. The level is saved as `caveman_level`, independently of the six switches.
Changing intensity does not re-enable a separately disabled Say less switch.
Options saves intensity and switches together; Cancel saves neither.

The preference is off by default and saved as `caveman_enabled` in the user's
`Nova.config.json`. It applies to subsequent model calls through Nova's core
agent builder, including existing graphs; an answer already streaming finishes
with the instructions it started with. Per-feature preferences are saved under
`caveman_features`. This is a global preference, shared by
Nova sessions using the same configuration. Another running UI reads it at its
next startup, while its agent reads the current value before each model call.

The Say less instruction asks for concise prose, exact technical details and full clarity
when needed. User requests for detail take precedence. It does not rewrite user
messages, code or standing instructions. Read less, Browse and Waste fixes change
only the model's copy of tool results. Auto can override the model for a run;
it leaves the saved session model and global effort setting alone.
Async calls read preferences on a worker thread, keeping filesystem access off
the TUI event loop. No new package, proxy, account or background request is added.
Actual model compliance and token savings depend on the model and task.

### Skill alignment audit, 2026-10-24

The local `caveman/SKILL.md` specifies response style, rather than the six-part
compression/routing system. Nova's Say less now implements its rules:

- `full` drops articles and filler; `lite` keeps full sentences; `ultra` compresses
  prose further. All levels preserve the user's dominant language unless the user
  explicitly requests another language. Wenyan uses classical Chinese only for
  Chinese replies; other languages use the matching Lite, Full or Ultra intensity.
  Selecting Wenyan alone never requests translation.
- No tool-call narration, decorative tables/emoji, invented abbreviations,
  style announcements, duplicate recaps, or unsolicited raw log dumps.
- Preserve exact code, identifiers, commands, paths, errors, negations, numbers,
  units, qualifications, and technical substance. Code, commits, and PRs use
  normal prose and exact syntax.
- Use full clarity for security warnings, irreversible confirmations, ambiguous
  procedure ordering, and repeated questions/requests for clarification. Resume
  terseness afterward. Honor requests for normal mode or to stop the style.
- Apply the selected rule on every model call, without storing it in chat
  history. Nova-managed local, dynamic, background, and team agents receive the
  selected prose style. Local/background subagents retain their configured
  models and tool behavior; they do not gain routing or compression from this
  style-only integration.

When the system prompt contains Nova's exact bundled `<response_style>` block,
Say less replaces it in the request copy instead of appending a second style
directive. Custom style blocks are preserved. Security rules, original history,
and structured system-block metadata remain intact. This reduces duplicated
instruction overhead; it does not mechanically enforce the generated prose.

Nova intentionally keeps its existing opt-in, globally persisted toggle and
preferences, rather than enabling itself automatically from a keyword. The
skill's session-only level lifetime is extended to persist across Nova sessions.
Use `/caveman off` or the composer toggle to disable all six features; asking
for normal prose changes the requested response style, not compression settings.
Levels are instructions, not a post-generation rewrite, so model compliance
requires live evaluation. The upstream percentage is not a Nova guarantee.

Run the optional paired provider check with:

```powershell
.venv/Scripts/python.exe -m scripts.check_caveman_style --live
```

It makes nine bounded calls using the saved main model: three synthetic tasks
with mode off, full, and ultra. It reads saved credentials through normal startup
loading and never saves configuration changes. Responses and provider-reported
input/output/cache/total usage go to ignored `reports/caveman-style-live.json`.
Review correctness and finish reasons, and compare **total** tokens as well as
output tokens: the style instruction adds input tokens, especially for short
requests. A character reduction or one paired result does not establish savings
across a session. Auto is not used in this check so every pair uses the same model.
The script uses Nova's packaged core and security instructions. Use, for example,
`--levels off full --case clarity` for a smaller check. `/caveman audit` now also
reports provider output/total/reasoning counts and the number of usage observations,
so a missing usage report can be distinguished from observed zero usage.

To check language preservation with Wenyan using English and Portuguese prompts:

```powershell
.venv/Scripts/python.exe -m scripts.check_caveman_style --live --levels wenyan-lite wenyan-full wenyan-ultra --case mutable_default --case portuguese
```

This makes six real calls without changing saved preferences. Inspect the saved
responses; prompt regression tests alone cannot establish model compliance.
The language regression check with saved `commandcode / Qwen/Qwen3.7-Flash`
preserved English and Portuguese in all six replies across the three Wenyan
levels. This checks reply language, not overall correctness or token savings.

The audit's saved `commandcode / Qwen/Qwen3.7-Flash` model produced variable
compliance. One final mutable-default pair using the replacement path consumed
6,751 total tokens with mode off and 5,526 with Full (18.1% fewer). Provider output
tokens fell from 1,887 to 495, including reasoning falling from 1,557 to 229;
visible output fell from 330 to 266 tokens. Both produced a corrected `add_item`
function with a `None` default. The model still used more conventional prose than
the skill's article-dropping Full style. Earlier probes sometimes increased total
usage despite shorter visible answers. These are synthetic individual samples,
not a session benchmark, correctness certification, or cost guarantee; cache-hit
patterns also differed. Raw local evidence: `reports/caveman-style-replacement.json`.

### Nova's wording against the official Caveman skills

Nova's Say less prompt is its own text (`agents/caveman.py`, about 500 tokens), not the
official `skills/caveman/SKILL.md` (about 1,350 tokens) or `skills/ultracave/SKILL.md`
(about 810) from [JuliusBrussee/caveman](https://github.com/JuliusBrussee/caveman).
Reviewed 2026-11-30 against upstream revision `41d4d9af`. The two differ in wording; for
example the official ultra forbids arrows and invented abbreviations and Nova's ultra uses
both. A paired check through the same injection point (`prepare_instructions`), with Nova's
clarity and language boundaries added to each official variant, found no reason to switch:

| Variant (6 calls each) | Visible answer | Answer tokens | Total tokens |
| --- | --- | --- | --- |
| Nova full | -46% | -43% | -6% |
| Nova ultra | -38% | -34% | -4% |
| Official core | -32% | -28% | +9% |
| Official ultracave | -36% | -31% | 0% |

Changes are against the same prompt with the style off. Every one of the 30 calls ended
normally and kept the required strings (`rm -rf ./data`, `ECONNRESET`, the corrected
function), and Portuguese stayed Portuguese. The longer official prompt costs more input
than it saves in output on this model.

Limits: one saved model (`commandcode`, a reasoning model whose hidden reasoning is about
80% of its output tokens), three synthetic cases, two repeats each. Per-case results vary (in
one case Nova ultra answered longer than the unstyled prompt), so read the table as a
direction, not a guarantee. A first attempt with a 1,500-token cap was discarded: reasoning
used the whole budget and almost no call produced an answer. Raw local evidence, including
every response: `reports/caveman-upstream-comparison.json`.

## Research: the six features

Reviewed 2026-10-23 against the upstream Caveman project. Nova implements native
versions of these six capabilities; it does not install the upstream proxy.

| Feature | Nova implementation approach | Required checks |
| --- | --- | --- |
| Say less | Request-time system instruction controlled by the composer preference. Implemented in `agents/caveman.py`. | Live enable/disable, saved preference, unchanged input/history, system block metadata, mouse/keyboard accessibility. |
| Read less | Minifies JSON without changing numeric lexemes or duplicate keys; reduces repeated terminal lines and passing test rows; previews large CSV tables. Stores exact originals in thread checkpoints. | Failure lines, byte-for-byte text recovery, malformed/unknown/oversized input fallback, unchanged message IDs/status and image blocks. |
| Auto | Classifies each text request against configured `/router` routes, including per-route effort. Effort is passed through Nova's provider adapters and included in the model cache key. | Failed classification falls back to the session model; image requests keep the session's vision path; an explicitly enabled `/router` takes precedence. |
| Blocks | Indexes prior execution payloads by content hash and checkpoints their exact arguments. The model can list, recover and rerun them using the original execution tool. | Read-only retrieval; no new executable paths or permission bypass; retained across removal of old messages within the same checkpoint thread. |
| Waste fixes | Replaces duplicate large tool results with recovery references. `/caveman audit` reports per-tool estimated token use, duplicates and provider-reported cache reads. | No transcript upload or automatic file edits; estimates separated from usage observations; no speculative cache-warming requests. |
| Browse | Reduces HTML tool output to text, links and control descriptions; removes excessive blank lines from fetched Markdown, including content strings inside JSON result envelopes. | Exact recovery of the original tool result, preserved code fences, smaller output gate, existing fetching and permission policies remain in place. |

## Using the other features

Configure routes and criteria in `/router`, with an optional **Reasoning effort**
for each route. With Auto selected, Caveman chooses from those routes once per
text run. No routes means no routing requests or model change. If `/router` is
explicitly enabled, that independent setting takes precedence over Caveman Auto.
Image-bearing requests conservatively retain the original session model so its
existing direct-vision/VISION-tool behavior remains consistent. Unsupported
provider effort controls retain the provider adapter's existing behavior.

The model has one read-only utility: `caveman(action="recover"|"blocks"|"audit")`.
Recovery references identify exact original text, not filesystem paths. Recovery
supports `offset` and `limit` (up to 12,000 characters per call) and remains
available after the master switch is turned off. Source and block state belong
to the invoking checkpoint thread; references never grant access to another
thread. Changing/clearing the session starts a separate thread. Original data
does not enter the model request unless explicitly recovered.

Recovery retains up to 8,000,000 characters per thread. Inputs above 2,000,000
characters are not structurally compressed. At capacity, new results pass through;
Nova never emits a lossy view without its saved source. Compression must reduce
character count by at least 15%, including the recovery marker. These are size
gates, not a tokenizer-based savings guarantee. Scripts retain at most 100 blocks,
each up to 50,000 characters. These limits bound the extra checkpoint data.
Recovered scripts still run with current file contents, dependencies and approval
rules; previous results are never reused as fresh execution evidence.

`/caveman blocks` lists saved script references for the active thread. Ask Nova to
reuse one; it recovers the exact arguments and submits them through the original
tool. `/caveman audit` prints a local report. Waste fixes automatically removes
redundant model-view copies of large tool results. Active prompt-cache warming
is intentionally not implemented: this release issues no background paid calls.
Cache-read statistics describe observations, rather than claiming that a cache
was kept warm or that provider charges were reduced.

Native request/tool middleware fits Nova better than installing a second generic
provider proxy: it keeps provider adapters, routing, approvals, tracing and tool
protocol handling in their existing paths. This is an architectural assessment
based on the local code, not a measured performance result.

## What the upstream evidence establishes

The [Caveman overview](https://github.com/JuliusBrussee/caveman#six-rocks-one-install)
describes six independently switchable parts. Its advertised savings come from
specific workloads, rather than a universal reduction for every model or session.

The [compression engine](https://github.com/JuliusBrussee/caveman/blob/main/docs/technical/engine.md)
detects data formats, checks that transformations are smaller, and supports exact
source recovery. Nova's Read less feature uses the same recoverable-view principle;
plain truncation would lose important debugging evidence.

The [Auto benchmark](https://github.com/JuliusBrussee/caveman/blob/main/docs/AUTO-BENCHMARK.md)
is an interim 85-pair evaluation. Its Claude-only pool solved 43.7% against a
44.3% baseline at 0.46 times the cost per attempt. It does not establish identical
answers, or equivalent results across Nova's providers.

[Blocks](https://github.com/caveman-ai/blocks) provides reusable scripts within a
repository. Nova should reuse this pattern while keeping execution inside its
existing path and approval boundaries.

The [local tools documentation](https://github.com/JuliusBrussee/caveman/blob/main/docs/technical/local-tools.md)
distinguishes compact browser snapshots, recovery and actions. A small semantic
snapshot can replace verbose markup, but browser actions still require the host's
normal permissions.

The [local analysis documentation](https://github.com/JuliusBrussee/caveman/blob/main/docs/technical/learn.md)
labels inferred token costs separately from verified usage. The
[cache planner](https://github.com/JuliusBrussee/caveman/blob/main/docs/technical/cache-planner.md)
also notes that cache hints alone do not establish cache hits. Nova should measure
provider usage before claiming savings or scheduling cache refresh requests.

## Verification

Run the offline behavioral and composer checks with:

```powershell
.venv/Scripts/python.exe -m pytest tests/test_caveman.py tests/test_caveman_features.py tests/test_tui_help_coverage.py -q
```

These checks verify all six switches, request preservation, source recovery after
history removal, cross-thread isolation, script retrieval, routing effort and UI interaction.
They do not call a paid model or establish a token-reduction percentage. Benchmark
the same tasks with the same model, recording input/output/cache tokens and task
correctness before publishing savings.

### Live checks, 2026-10-24

Tested with the saved `commandcode / Qwen/Qwen3.7-Flash` configuration, real
provider inference, the packaged core prompt, Caveman middleware and
prompt-injection middleware. Feature comparisons used process-local switches;
saved settings and credentials were not changed. Inputs were synthetic tool
results, not a full interactive terminal session or live browser fetch.

- Say less: one paired mutable-default explanation used 695 output tokens with
  Say less off and 389 on (provider totals include reasoning). This single pair
  does not establish a general savings rate or equivalent code quality.
- Read less: 11,453 log characters became 265; the answer retained the exact
  assertion error and exit code. A 6,390-character CSV became 297 characters;
  the model called recovery twice and found the requested omitted row.
- Browse: 12,087 HTML characters became 201; the exact release URL path survived.
- Blocks: the model listed a stored script and recovered its exact command
  through the tool. No script was executed or granted approval by this test.
- Waste: the model called the audit tool and reported no paid idle cache warming.
  Duplicate synthetic results shrank from 22,906 to 11,593 characters while
  preserving the assertion error in the answer.
- Auto: the saved classifier selected the `general` route without fallback.
  A separate run through Caveman's actual routing middleware used that route's
  `commandcode / GPT-5.4` model and correctly answered the arithmetic probe.

Character reductions describe tool views only, not total request tokens or cost.
The raw local results are in `reports/caveman-live-2026-10-24.json` (ignored by Git).

### DeepSeek V4 Flash paired check, 2026-10-29

The saved default `commandcode / deepseek/deepseek-v4-flash` was tested with
30 live calls: five synthetic cases, two repetitions, and off/full/ultra for each.
The final run used temperature 0, a 4,096-token completion ceiling, no SDK retries,
and alternating mode order. The saved effort was `off`, which this gateway maps
to low effort; provider-reported reasoning tokens are included in output totals.
All 30 final replies finished normally and passed the benchmark's required-fact
checks. Corrected Python functions were executed against independent-default and
caller-supplied-list checks using a restricted AST.

| Comparison | Off total | Full total | Full reduction | Ultra total | Ultra reduction |
| --- | ---: | ---: | ---: | ---: | ---: |
| Prose style, six paired observations | 37,836 | 35,209 | 6.94% | 35,020 | 7.44% |
| Repeated JSON/log observations, four pairs | 41,561 | 24,788 | 40.36% | 25,392 | 38.90% |

These are provider-reported input plus output tokens, including reasoning and
cached input. The style instruction overhead is counted: input rose by about
4.4–4.6% in the prose cases, while output fell by about 46–49%. In the workflow
cases, the actual middleware compacted/deduplicated synthetic tool observations,
reducing input by about 40%. Ultra's workflow output increased in this run;
the total still fell because input savings were larger.

The workflow comparison used the saved feature choices with Auto routing disabled
in a process-local copy, keeping every call on the requested DeepSeek model.
Saved preferences and credentials were not changed. This does not measure router
classification, recovery calls, a live browser, or an entire repository-editing
session. Cache hits and reasoning varied, so these are token observations rather
than invoice savings, a statistical guarantee, or proof of complete semantic
equivalence. Representative explanations were reviewed in addition to exact-fact
checks; the benchmark cannot establish general response correctness.

The initial 1,200-token probe truncated several replies and was not used for the
final comparison. The next run exposed a unit-preservation issue: Ultra converted
`30 segundos` into `30000 ms`. Caveman's clarity instruction now explicitly forbids
unit conversions, and the final run preserved the requested units in all six
Portuguese replies. The quality checker also accepts Markdown/case changes in
the exit-code label while still requiring the exact assertion and exit status;
negative tests reject incorrect statuses and altered units.

Reproduce the bounded live run, or review its saved synthetic responses offline:

```powershell
.venv/Scripts/python.exe -m scripts.benchmark_caveman --live --output reports/caveman-deepseek-v4-flash-final.json
.venv/Scripts/python.exe -m scripts.benchmark_caveman --review reports/caveman-deepseek-v4-flash-final.json
```

The live command makes 30 provider calls by default; `--repeats 1` makes 15.
It refuses to fall back if the saved model is not DeepSeek V4 Flash. Local raw
responses and usage are in the ignored `reports/caveman-deepseek-v4-flash-final.json`.

Authentication was also corrected during this check. Saving a model-provider key
now updates both the process environment and the startup Settings object; leaving
`/auth` rebuilds the affected live model client and its delegate graph using the
existing session/backend. OAuth/auth-mode changes use the same refresh path.
No application restart is required for subsequent model-provider auth saves once
this update is loaded. Refresh failures retain the existing graph and show a
temporary notification without exposing credential-bearing SDK errors.

Validation: 172 focused offline tests passed across Caveman, token accounting,
credential storage, auth screens/refresh, provider routing and backend-preserving
rebuilds. The credential module passed targeted strict mypy; the new benchmark,
regression modules and modified credential/Caveman modules passed ruff. No new
dependencies were added. The unrelated full-suite baseline failure documented in
`core-runtime-fixes-evidence.md` was not changed by this work.
