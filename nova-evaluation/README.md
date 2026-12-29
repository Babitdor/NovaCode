# Nova Code Evaluation with Harbor

Runs the Nova Code CLI agent on Terminal-Bench and SWE-bench Verified using [Harbor](https://github.com/harbor-framework/harbor) as the evaluation harness, with optional [LangSmith](https://smith.langchain.com) tracing.

---

## Prerequisites

- **Python 3.12+** and **[uv](https://docs.astral.sh/uv/)**
- **Docker Desktop** running (required for `--env docker`)
- API keys for your chosen model and (optionally) LangSmith

---

## Setup

```bash
cd nova-evaluation
uv sync          # installs harbor plus the NovaCode checkout in .. (editable)
```

On Windows, use `uv sync --python 3.13` (or 3.12). With Python 3.14, `pywinpty` has no wheel and the build fails.

Model keys are read from `.env` here or in the repo root (`OPENCODE_API_KEY`,
`NVIDIA_API_KEY`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, ...).

Runs are isolated from your own Nova setup: the wrapper points the process home at
`nova-evaluation/.eval-home/`, so your `~/.nova` MCP servers, personal skills, prompt
overrides and memory store are not loaded, and each trial gets a fresh in-memory
store. What is measured is NovaCode as shipped. Set `NOVA_EVAL_HOME` to use a
different directory.
For Modal runs, the active profile in your real `~/.modal.toml` is passed to
Harbor through process environment variables; the credential file is not copied
into the isolated eval home.

---

## Running the Evaluation

```bash
uv run python scripts/run.py <benchmark> -m <provider/model> [harbor run flags]
```

| Benchmark | Harbor Hub dataset | Tasks |
|---|---|---|
| `nova` | local `nova-tasks/` sanity set | 6 |
| `tb2` | `terminal-bench/terminal-bench-2` (Terminal-Bench 2.0) | 89 |
| `tb2.1` | `terminal-bench/terminal-bench-2-1` | 89 |
| `tb3` | `terminal-bench/terminal-bench@1` (Terminal-Bench 3.0) | 74 |
| `tb-latest` | `terminal-bench/terminal-bench@latest` | changes |
| `swe-verified` | `swe-bench/swe-bench-verified@2` (SWE-bench Verified) | 500 |

```bash
# Sanity check: 6 small local tasks
uv run python scripts/run.py nova -m opencode/deepseek-v4.1-flash -n 2

# One Terminal-Bench 2.0 task (task names carry the org prefix)
uv run python scripts/run.py tb2 -m opencode/deepseek-v4.1-flash -i terminal-bench/fix-git

# Full Terminal-Bench 2.0, 3 trials at a time, local Docker
uv run python scripts/run.py tb2 -m opencode/deepseek-v4.1-flash -n 3

# Terminal-Bench 3.0 on Modal (tasks need up to 32 GB RAM, 4 need a GPU, 1-5 h timeouts)
uv run python scripts/run.py tb3 -m openai/gpt-5.5 -e modal -n 8

# SWE-bench Verified: check Harbor and Modal without running a task
uv run python scripts/run.py swe-verified -e modal -l 3 --dry-run

# Check one reference patch before a paid model run
uv run harbor run -d swe-bench/swe-bench-verified@2 -a oracle -e modal -l 1 -n 1 -y

# Trial three verified issues with NovaCode
uv run python scripts/run.py swe-verified -m ollama/deepseek-v4.1-flash:cloud -e modal -l 3 -n 2

# Select an exact issue (Harbor task filters include the swe-bench/ prefix)
uv run python scripts/run.py swe-verified -m ollama/deepseek-v4.1-flash:cloud -e modal -i swe-bench/astropy__astropy-12907
```

The model is `provider/model`, where provider is a NovaCode provider id (`opencode`,
`nvidia`, `openai`, `anthropic`, `google`, `openrouter`, `ollama`). Useful harbor
flags: `-i` one task, `-l` first N tasks, `-n` concurrency, `-k` attempts per task,
`-e docker|modal|daytona`, `--agent-timeout-multiplier` to cap the agent phase,
and `--dry-run`. Nova's prompt and time-budget checkpoints use the effective
agent timeout after this multiplier. Results land in `jobs/<benchmark>/<timestamp>/`.

Check the harness itself without spending tokens (runs each task's reference solution):

```bash
uv run harbor run -p nova-tasks -a oracle -e docker
```

The six `nova-tasks/` are standard Harbor task directories (`instruction.md`,
`task.toml`, `environment/`, `tests/`, `solution/`): multi-bug debugging, refactoring,
git bisect, shell debugging, a data off-by-one, and an SQL injection fix.

### DeepAgents baseline agent

```bash
make run-terminal-bench-docker     # 1 task, Docker
make run-terminal-bench-daytona    # 40 tasks, Daytona
make run-terminal-bench-modal      # 4 tasks, Modal
```

---

## Results

### Terminal-Bench 2.0, 2026-12-16

- **Score:** 72/89 tasks passed (80.9%), one attempt per task. 95% confidence interval roughly 73–89%.
- **Agent:** NovaCode with `opencode/deepseek-v4.1-flash`, Code Mode on, learning off, reasoning effort `high`.
- **Environment:** Modal, four concurrent trials, standard task time limits. Job: `jobs/tb2/2026-12-16__08-25-47`.
- **Usage:** about 114M input tokens (108M cached) and 2.5M output tokens.
- **Previous run:** 49/89 (55.1%) on 2026-10-13 with reasoning off. The two runs are not a controlled comparison: reasoning effort and the harness changed between them, so the gain cannot be assigned to one change.

Failures (17):

| Group | Trials | Tasks |
| --- | ---: | --- |
| Verifier task failure | 14 | `adaptive-rejection-sampler`, `caffe-cifar-10`, `configure-git-webserver`, `dna-insert`, `extract-moves-from-video`, `filter-js-from-html`, `large-scale-text-editing`, `log-summary-date-ranges`, `model-extraction-relu-logits`, `qemu-alpine-ssh`, `qemu-startup`, `raman-fitting`, `sam-cell-seg`, `video-processing` |
| Agent timeout | 2 | `gpt2-codegolf`, `make-doom-for-mips` |
| Verifier timeout | 1 | `query-optimize` (no score) |

There were no harness graph-cutoff stops (four in the 2026-10-13 run).

Caveats:

- Self-run, not an official leaderboard entry. Published scores come from other harnesses and several trials per task, and the aggregator sites checked (llm-stats.com, llmboard.ai, Vals.ai) disagree on figures and dates. Compare only after a matched run.
- The job was stopped and resumed twice (a memory kill and a manual pause). Trials cut off mid-run were re-run from scratch, so each task has one complete result.
- `OPENAI_API_KEY` was set in the environment, so NovaCode built a secondary `gpt-5-mini` model about once per trial. All recorded agent usage is `deepseek-v4.1-flash`, but small secondary calls are not ruled out. Unset the key for a strict single-model run.
- NovaCode could not look up the model's context size and assumed a 128,000-token window, which sets when context compaction triggers.
- Learning mode was not run.

---

## Analyzing Results

```bash
# Summarize a job run locally, without model calls
uv run python scripts/analyze.py jobs/tb2/<timestamp> --summary-only

# SWE-bench Verified trials use the same local analyzer
uv run python scripts/analyze.py jobs/swe-verified/<timestamp> --summary-only

# Example
uv run python scripts/analyze.py jobs/Novacode/2026-03-28__23-52-59 --summary-only
```

The local summary separates verifier task failures, execution errors, and graph step
limit cutoffs. It reports loop stops, truncated final responses, step counts, tool and wall time, and input,
cached, uncached, and output tokens.
It also counts task failures where a file-edit tool result was observed without
a later recognized check command. This is an observable trace signal, not a
failure diagnosis or proof that any check passed. Shell-based file writes and
custom check scripts are outside this detector.
The agent-side reminder is mandatory. NovaCode sends one internal verification
reminder after an observed file edit with no completed recognized later check,
or when the latest recognized check reports failure. It can add a model turn
when custom validation was already sufficient. A successful command does not
prove the check covered the requested behavior.
Missing result files remain pending. Omit `--summary-only` only when detailed model
analysis is wanted.

For a before/after comparison, run `python scripts/compare_jobs.py
jobs/tb2/<baseline> jobs/tb2/<candidate>` from `nova-evaluation/`. It compares
overlapping tasks and rejects mismatched model, agent options, environment,
task source, or task revision before reporting gains and regressions. Keep
multiple attempts in separate jobs; duplicate task IDs are rejected.

---

## LangSmith Integration

LangSmith provides per-call tracing across all trials. The workflow:

```
Run evaluation  →  Add reward scores  →  Analyze in LangSmith UI
```

### 1. Create a dataset (one-time)

```bash
uv run python scripts/harbor_langsmith.py create-dataset terminal-bench --version 2.0
```

### 2. Create an experiment session

```bash
uv run python scripts/harbor_langsmith.py create-experiment terminal-bench \
  --name Novacode-baseline-v1
```

This prints a session ID and a direct link to the LangSmith comparison view.

### 3. Run with tracing enabled

```bash
# Set the experiment name so traces are grouped
export LANGSMITH_EXPERIMENT="Novacode-baseline-v1"

uv run python scripts/run.py tb2 -m <provider/model> -n 3
```

### 4. Push reward scores to traces

After the run completes, attach Harbor's `harbor_reward` scores (0.0–1.0) to each trace:

```bash
uv run python scripts/harbor_langsmith.py add-feedback \
  jobs/Novacode/2026-03-28__23-52-59 \
  --project-name Novacode-baseline-v1

# Dry-run first to preview what would be updated
uv run python scripts/harbor_langsmith.py add-feedback \
  jobs/Novacode/2026-03-28__23-52-59 \
  --project-name Novacode-baseline-v1 \
  --dry-run
```

---

## Project Structure

```
nova-evaluation/
├── deepagents_harbor/
│   ├── backend.py             # HarborSandbox — wraps Docker/Daytona/Modal APIs
│   ├── deepagents_wrapper.py  # DeepAgents baseline wrapper
│   ├── novacode_wrapper.py    # Nova Code CLI wrapper (primary)
│   └── tracing.py             # LangSmith helpers
├── scripts/
│   ├── run.py                 # Launcher: benchmark name -> harbor run
│   ├── analyze.py             # Summarize job results locally
│   └── harbor_langsmith.py    # Dataset / experiment / feedback CLI
├── nova-tasks/                # Local 6-task sanity set
├── jobs/                      # Output from evaluation runs
├── Makefile                   # Shortcuts for scripts/run.py
└── pyproject.toml             # Dependencies (uv)
```

---

## Environment Variables

| Variable | Required | Description |
|---|---|---|
| `ANTHROPIC_API_KEY` | For Claude models | `sk-ant-...` |
| `OPENAI_API_KEY` | For GPT models | `sk-...` |
| `LANGSMITH_API_KEY` | For tracing | `lsv2_...` |
| `LANGSMITH_TRACING_V2` | For tracing | `true` |
| `LANGSMITH_EXPERIMENT` | Optional | Groups traces by experiment name |
| `LANGSMITH_PROJECT` | Optional | Simpler project-level grouping |
| `DAYTONA_API_KEY` | For `--env daytona` | Daytona cloud API key |

---

## Available Environments

| Flag | Description | Best for |
|---|---|---|
| `--env docker` | Local Docker containers | Quick single-task tests |
| `--env daytona` | Daytona cloud sandboxes | Scaled parallel runs |
| `--env modal` | Modal cloud compute | Medium-scale runs |
| `--env runloop` | Runloop sandboxes | Alternative cloud |

---

## Makefile Targets

```
make nova | tb2 | tb2.1 | tb3     NovaCode on a benchmark (MODEL=provider/model ARGS="-n 2")
make run-terminal-bench-docker    DeepAgents baseline, 1 task (Docker)
make test | lint | format
```
