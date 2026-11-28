"""The agentmemory preset wires the published MCP shim with env pass-through.

agentmemory (github.com/rohitg00/agentmemory) is a persistent-memory server
shared across coding agents. The published ``@agentmemory/mcp`` package is a
thin shim: it exposes the full 54-tool surface only while a running
agentmemory server is reachable, and otherwise falls back to 7 local tools.
The preset therefore passes ``AGENTMEMORY_URL``/``AGENTMEMORY_SECRET`` through
from the environment, and the shim's own default (localhost:3111 plus the
generated local secret) covers the common case.
"""

from __future__ import annotations

from novacode_cli.mcp.presets import create_config_from_preset, get_preset, list_presets


def test_agentmemory_preset_exists_and_is_listed():
    preset = get_preset("agentmemory")
    assert preset is not None
    assert "AgentMemory" in preset["name"]
    assert "agentmemory" in list_presets()


def test_agentmemory_preset_omits_unset_shell_variables(monkeypatch):
    """The MCP adapter preserves an undefined ``${VAR}`` *literally*, so an
    unset variable must be omitted — not forwarded as the string "${VAR}" —
    or the shim would try to reach a URL called "${AGENTMEMORY_URL}"."""
    monkeypatch.delenv("AGENTMEMORY_URL", raising=False)
    monkeypatch.delenv("AGENTMEMORY_SECRET", raising=False)
    config = create_config_from_preset("agentmemory")
    assert config is not None
    assert "AGENTMEMORY_URL" not in config.env
    assert "AGENTMEMORY_SECRET" not in config.env


def test_agentmemory_preset_forwards_set_shell_variables(monkeypatch):
    monkeypatch.setenv("AGENTMEMORY_URL", "http://memory.internal:3111")
    monkeypatch.setenv("AGENTMEMORY_SECRET", "s3cret")
    config = create_config_from_preset("agentmemory")
    assert config is not None
    assert config.env["AGENTMEMORY_URL"] == "http://memory.internal:3111"
    assert config.env["AGENTMEMORY_SECRET"] == "s3cret"


def test_agentmemory_preset_keeps_the_shim_command():
    config = create_config_from_preset("agentmemory")
    assert config is not None
    assert config.transport == "stdio"
    assert config.command == "npx"
    assert config.args == ["-y", "@agentmemory/mcp"]


def test_every_preset_builds_a_valid_config():
    """A preset that cannot produce a config is unusable from /mcp."""
    for preset_id in list_presets():
        preset = get_preset(preset_id)
        if preset.get("setup_key"):
            continue  # needs user input first
        config = create_config_from_preset(preset_id)
        assert config is not None, f"{preset_id} did not build a config"
