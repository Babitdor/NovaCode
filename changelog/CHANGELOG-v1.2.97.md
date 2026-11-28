# v1.2.97 — Provider endpoint overrides route through proxies and gateways

**Released 2026-11-28** · PyPI `novacode-cli==1.2.97` · tag `v1.2.97`

Nova routes a provider's traffic through a local compression proxy or gateway
(billion-context, LiteLLM, a self-hosted relay) when an endpoint override is
set. The proxy lane is documented in
[`billion-context-integration.md`](../billion-context-integration.md).

## Fixes

- **OpenAI now honors `OPENAI_BASE_URL`.** `langchain_openai` reads
  `OPENAI_API_BASE`, not this name, so the documented variable for OpenAI-style
  clients was silently ignored and requests went direct.
- **OpenAI ChatGPT-plan auth keeps an explicit override.** The plan-token guard
  still applies (ChatGPT tokens are only valid for OpenAI's public Responses
  endpoint), but an override the user set explicitly is no longer discarded — a
  local proxy forwarding to that same endpoint is a deliberate routing choice.
- **Anthropic honors a saved `/model` endpoint.** The `ANTHROPIC_BASE_URL`
  environment variable already worked (the SDK reads it itself); the endpoint
  saved through `/model` did not, and is now passed explicitly.
- **OpenRouter, OpenCode and OpenCode Zen honor their overrides** —
  `OPENROUTER_BASE_URL`, `OPENCODE_BASE_URL`, `OPENCODE_ZEN_BASE_URL`. All three
  previously hardcoded their endpoint.
- **216 catalog providers** already resolved their `<PROVIDER>_BASE_URL`
  override; a new sweep test now fails CI if any of them stops.

## Verified live

Against a running billion-context 0.1.217 proxy, a Nova-built client for each
fixed path was invoked with a deliberately invalid key. Every case produced
**+1 request in the proxy's `/__bili/stats` counter** and a `processTurn` log
line, with the upstream's own 401 returned:

| Provider | Override | Routed |
|---|---|---|
| DeepSeek | `DEEPSEEK_BASE_URL` | ✅ +1 |
| OpenRouter | `OPENROUTER_BASE_URL` | ✅ +1 |
| Anthropic | `ANTHROPIC_BASE_URL` | ✅ +1 |
| OpenAI | `OPENAI_BASE_URL` | ✅ +1 |

**Scope:** this verifies routing, not compression. Folding a long conversation
into summaries was not exercised.

## Not routed

Command Code (endpoint fixed by its provider routing split), Google (SDK-level
only) and Bedrock (SigV4 signing) do not take an endpoint override.

Tests: `tests/test_provider_endpoint_override.py`.
