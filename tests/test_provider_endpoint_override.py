"""Provider endpoints honor explicit overrides so a local proxy is reachable.

billion-context (github.com/ranxianglei/billion-context) sits between the agent
and the model API as a compression proxy. Its documented "URL change" lane is
to prefix the provider baseURL, e.g.
``http://localhost:8787/bili/https://api.anthropic.com``.

Two gaps made that silently bypass the proxy:
* the Anthropic provider ignored ``ANTHROPIC_BASE_URL`` entirely, and
* the OpenAI ChatGPT-plan path discarded an explicit ``OPENAI_BASE_URL``.
"""

from __future__ import annotations

import pytest


@pytest.fixture
def fake_anthropic(monkeypatch):
    """Capture the kwargs ChatAnthropic is constructed with."""
    import langchain_anthropic

    captured: dict = {}

    class _Stub:
        metadata: dict = {}

        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(langchain_anthropic, "ChatAnthropic", _Stub)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    return captured


def test_anthropic_honors_the_base_url_environment_override(monkeypatch, fake_anthropic):
    from novacode_cli.config.model_create import create_model_from_config

    upstream = "http://localhost:8787/bili/https://api.anthropic.com"
    monkeypatch.setenv("ANTHROPIC_BASE_URL", upstream)
    assert create_model_from_config("anthropic", "claude-sonnet-4-5") is not None
    assert fake_anthropic["base_url"] == upstream


def test_anthropic_defaults_to_the_public_endpoint(monkeypatch, fake_anthropic):
    from novacode_cli.config.model_create import create_model_from_config

    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    assert create_model_from_config("anthropic", "claude-sonnet-4-5") is not None
    assert "base_url" not in fake_anthropic or not fake_anthropic["base_url"]


# ── the OpenAI-wire lanes ────────────────────────────────────────────────────


def test_openrouter_honors_its_base_url_override(monkeypatch):
    import langchain_openai

    captured: dict = {}

    class _Stub:
        metadata: dict = {}

        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(langchain_openai, "ChatOpenAI", _Stub)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")
    upstream = "http://localhost:8787/bili/https://openrouter.ai/api/v1"
    monkeypatch.setenv("OPENROUTER_BASE_URL", upstream)
    from novacode_cli.config.model_create import create_model_from_config

    create_model_from_config("openrouter", "deepseek/deepseek-chat")
    assert captured["base_url"] == upstream


def test_opencode_honors_its_base_url_override(monkeypatch):
    import langchain_openai

    captured: dict = {}

    class _Stub:
        metadata: dict = {}

        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(langchain_openai, "ChatOpenAI", _Stub)
    monkeypatch.setenv("OPENCODE_API_KEY", "test-key")
    upstream = "http://localhost:8787/bili/https://opencode.ai/zen/go/v1"
    monkeypatch.setenv("OPENCODE_BASE_URL", upstream)
    from novacode_cli.config.model_create import create_model_from_config

    create_model_from_config("opencode", "grok-code")
    assert captured["base_url"] == upstream


def test_every_openai_compatible_provider_resolves_its_override():
    """The resolver every OpenAI-compatible path uses must honor each env var.

    A provider whose ``base_url_env`` is declared but ignored would silently
    bypass a compression proxy or gateway.
    """
    import novacode_cli.config.model_manager as mm

    probe = "http://localhost:8787/bili/https://upstream.invalid/v1"
    checked = 0
    for provider, preset in mm.MODEL_PRESETS.items():
        env_var = preset.get("base_url_env")
        if not env_var:
            continue
        with pytest.MonkeyPatch.context() as patch_env:
            patch_env.setenv(env_var, probe)
            assert mm.provider_base_url(provider) == probe, f"{provider} ignores {env_var}"
        checked += 1
    assert checked > 100, "the catalog should expose many overridable providers"
