# billion-context with NovaCode

*Investigation · 2026-11-28*

## What it is

[billion-context](https://github.com/ranxianglei/billion-context) is a
**context-compression proxy** that sits between an agent and its model API.
It rewrites Anthropic/OpenAI streams, injecting four tools the model calls
itself as context grows — `compress`, `decompress`, `search_context`,
`acp_status` — so a single session can run for days. It is model-driven
(not a hard truncation), incremental, reversible, and prefix-cache friendly
(healthy sessions hold a 96–99% cache hit rate; compression costs ≤2%).

It is **not** an MCP server or a plugin seam. It routes HTTP.

## How Nova connects — no new integration surface needed

Nova builds every provider client with an explicit `base_url`, and every
provider preset has a `<PROVIDER>_BASE_URL` override. A local proxy that
forwards to the real endpoint is exactly what those overrides are for, so
billion-context's documented `/bili/` lane works through configuration:

```
# 1. start the proxy
bili                       # listens on 127.0.0.1:8787 (web UI at the same port)

# 2. point Nova's provider at it — the absolute upstream is embedded in the path
export ANTHROPIC_BASE_URL='http://localhost:8787/bili/https://api.anthropic.com'
export OPENAI_BASE_URL='http://localhost:8787/bili/https://api.openai.com/v1'

# 3. run Nova as usual
nova
```

The same values can be saved per-provider through `/model` (Nova's endpoint
field), so no shell export is required.

### What had to change in Nova

Two gaps silently bypassed a proxy. Both are fixed:

1. **The Anthropic provider ignored `ANTHROPIC_BASE_URL` entirely.** It always
   built `ChatAnthropic` against the public endpoint, so a compression proxy
   was never reached. It now honors a saved `/model` endpoint and the
   `ANTHROPIC_BASE_URL` environment override, like the OpenAI-compatible path.
2. **The OpenAI ChatGPT-plan path discarded an explicit `OPENAI_BASE_URL`.** The
   plan-token guard (ChatGPT tokens are only valid for OpenAI's public
   Responses endpoint) blanked any override; it now keeps one the user set
   explicitly, since a local proxy forwarding to that same endpoint is a
   deliberate routing choice. A merely *saved* override still falls back to the
   public endpoint for plan auth.

Regression tests: `tests/test_provider_endpoint_override.py`.

## Verify it is actually compressing

```
curl -s http://localhost:8787/__bili/health     # {"ok":true,"upstream":"https://api.anthropic.com"}
# send one Nova message, then:
curl -s http://localhost:8787/__bili/stats      # per-request rounds
```

Watch `~/.local/state/billion-context/bili.log` for a `processTurn` line per
request and, once the conversation grows, `[acp-usage] round N input=X
cached=Y (cache hit Z%)` plus a `compress` event. In-session, `/acp` and
`/acp-cache` are billion-context tool calls the model can make — Nova sees
them as ordinary tool calls.

## Does it work for other providers? — yes, with exceptions

The `/bili/` lane works by overriding a provider's base URL, so *any provider
whose endpoint Nova lets you override* routes through the proxy. Measured
against the catalog:

| Provider family | Override | Routs through bili? |
|---|---|---|
| 216 catalog providers (Mistral, Groq, Cerebras, xAI, DeepSeek, Kimi, MiniMax, Alibaba, …) | `<PROVIDER>_BASE_URL` | **Yes** — resolved on every call |
| OpenAI | `OPENAI_BASE_URL` (or `/model`) | **Yes** (API-key auth always; plan auth keeps an explicit override) |
| Anthropic | `ANTHROPIC_BASE_URL` (or `/model`) | **Yes** — as of v1.2.97 |
| OpenRouter | `OPENROUTER_BASE_URL` | **Yes** — as of v1.2.97 |
| OpenCode / OpenCode Zen | `OPENCODE_BASE_URL` / `OPENCODE_ZEN_BASE_URL` | **Yes** — as of v1.2.97 |
| Ollama | `OLLAMA_HOST` (its own) | Partly — loopback is usually excluded from the proxy anyway |
| Command Code | none | No — endpoint is fixed by the provider's routing split |
| Google / Vertex | `GOOGLE_GEMINI_BASE_URL` (SDK) | Only via the SDK, not Nova's override |
| Bedrock | AWS endpoint config | No — SigV4 signing; bili documents AWS as unsupported |

Run this to confirm on your machine:

```python
from novacode_cli.config.model_manager import MODEL_PRESETS, provider_base_url
import os
os.environ["DEEPSEEK_BASE_URL"] = "http://localhost:8787/bili/https://api.deepseek.com"
provider_base_url("deepseek")   # -> the proxy URL
```

A regression test (`test_every_openai_compatible_provider_resolves_its_override`)
sweeps the whole catalog, so a provider that stops honoring its override fails
CI rather than silently bypassing the proxy.

## Caveats to know before relying on it

- **Only HTTP clients are routed.** Nova's MCP servers, subagents running
  through the same model client, and anything else in-process share the
  provider client, so they are covered. Codex/Claude subprocesses spawned by
  Nova's own bridges are not — they would need their own bili lane.
- **Nova's own compaction still runs.** billion-context compresses *what is
  sent*; Nova's summarization middleware compresses its *stored* history. They
  are complementary, but a user wanting the full bili posture can lower Nova's
  compaction aggressiveness so the proxy does the folding.
- **Proxy traffic is plaintext on loopback.** bili binds `127.0.0.1` and has no
  authentication; do not expose `--host 0.0.0.0` on an untrusted network.
- **Model names must be resolvable for window lookup.** Opaque routed ids (a
  gateway in front) need `models.<name>.context` in bili's config, or they run
  on the fallback window.
- **Not verified end to end here.** The proxy is not installed on this machine;
  the routing fix is validated by unit tests. The runtime check above is the
  acceptance gate once `bili` is installed.
