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
