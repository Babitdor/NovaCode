"""MCP server presets and templates.

Provides pre-configured templates for popular MCP servers that can be easily
installed and configured through the /mcp command.
"""

import os
from typing import Any

from novacode_cli.mcp.config import MCPServerConfig

STARTUP_MCP_SERVERS = ("serena", "browser-use")


def _google_workspace_preset(name: str, service: str, port: int) -> dict[str, Any]:
    """Use service-scoped Workspace MCP tools with local Google OAuth setup."""
    return {
        "name": name,
        "description": (
            f"{name.removesuffix(' MCP')} core tools via Workspace MCP "
            "(Google OAuth client JSON required)"
        ),
        "package": "workspace-mcp",
        "config": {
            "transport": "stdio",
            "command": "uvx",
            "args": [
                "workspace-mcp",
                "--transport",
                "stdio",
                "--tools",
                service,
                "--tool-tier",
                "core",
            ],
            "env": {
                "GOOGLE_CLIENT_SECRET_PATH": "{google_client_secret_path}",
                "MCP_ENABLE_OAUTH21": "false",
                "WORKSPACE_MCP_PORT": str(port),
                "PORT": str(port),
                "GOOGLE_OAUTH_REDIRECT_URI": f"http://localhost:{port}/oauth2callback",
                "OAUTHLIB_INSECURE_TRANSPORT": "1",
            },
        },
        "setup_prompt": "Enter the full path to your Google OAuth client JSON file:",
        "setup_key": "google_client_secret_path",
        "env_mapping": {"google_client_secret_path": "GOOGLE_CLIENT_SECRET_PATH"},
    }


#: The Vercel tools enabled by the preset (about 63k chars of schemas).
VERCEL_TOOLS = [
    "search_vercel_documentation",
    "get_auth_user",
    "list_teams",
    "get_team",
    "list_projects",
    "get_project",
    "list_deployments",
    "get_deployment",
    "list_deployment_events",
    "list_deployment_files",
    "get_deployment_file_contents",
    "get_runtime_logs",
    "get_runtime_errors",
    "get_git_deployment_context",
    "list_domains",
    "get_domain",
    "list_project_domains",
    "list_aliases",
    "get_access_to_vercel_url",
    "web_fetch_vercel_url",
]

# Pre-defined MCP server presets
MCP_PRESETS: dict[str, dict[str, Any]] = {
    "figma": {
        "name": "Figma MCP",
        "description": (
            "Official Figma design tools (OAuth; remote access requires an approved client; "
            "use figma-desktop if unavailable)"
        ),
        "package": "Hosted Figma MCP (no local package required)",
        "config": {
            "transport": "http",
            "url": "https://mcp.figma.com/mcp",
            "oauth": True,
        },
    },
    "figma-desktop": {
        "name": "Figma Desktop MCP",
        "description": (
            "Local Figma design context; enable the desktop MCP server in Dev Mode "
            "(eligible Dev or Full seat required)"
        ),
        "package": "Figma desktop app (no local package required)",
        "config": {"transport": "http", "url": "http://127.0.0.1:3845/mcp"},
    },
    "vercel": {
        "name": "Vercel MCP",
        "description": "Official Vercel project, deployment and documentation tools (OAuth)",
        "package": "Hosted Vercel MCP (no local package required)",
        "config": {
            "transport": "http",
            "url": "https://mcp.vercel.com",
            "oauth": True,
            # The server exposes ~240 tools (~950k chars of schemas); loading a
            # share of them overflows the request. These cover projects,
            # deployments, logs, domains and docs; edit "tools" in mcp.json for more.
            "tools": VERCEL_TOOLS,
        },
    },
    "higgsfield": {
        "name": "Higgsfield MCP",
        "description": "Official Higgsfield creative tools (OAuth; paid subscription required)",
        "package": "Hosted Higgsfield MCP (no local package required)",
        "config": {
            "transport": "http",
            "url": "https://mcp.higgsfield.ai/mcp",
            "oauth": True,
        },
    },
    "google-drive": _google_workspace_preset("Google Drive MCP", "drive", 8001),
    "gmail": _google_workspace_preset("Gmail MCP", "gmail", 8002),
    "google-docs": _google_workspace_preset("Google Docs MCP", "docs", 8003),
    "playwright": {
        "name": "Playwright MCP",
        "description": "Browser automation using Playwright for web scraping and testing",
        "package": "@playwright/mcp",
        "config": {
            "transport": "stdio",
            "command": "npx",
            "args": [
                "-y",
                "@playwright/mcp@latest",
                "--browser=chrome",
                "--viewport-size=1280x720",
                "--headless",
                "--timeout-action=30000",
                "--timeout-navigation=30000",
            ],  #  Headless by default; remove for headed
            "env": {},
        },
    },
    "obscura": {
        "name": "Obscura MCP",
        "description": "Headless browser navigation, page inspection, and interaction",
        "package": "obscura (install separately)",
        "config": {
            "transport": "stdio",
            "command": "{obscura_path}",
            "args": ["mcp"],
        },
        "setup_prompt": "Enter the full path to your installed Obscura executable:",
        "setup_key": "obscura_path",
    },
    "browser-use": {
        "name": "Browser Use MCP",
        "description": "Capture screenshots of Browser Use sessions",
        "package": "browser-use",
        "config": {
            "transport": "stdio",
            "command": "uvx",
            "args": ["--from", "browser-use==1.0.6", "browser-use", "--cli-mcp"],
            "tools": ["browser_screenshot"],
        },
    },
    "serena": {
        "name": "Serena MCP",
        "description": "Semantic code editing and analysis with LSP integration",
        "package": "serena",
        "config": {
            "transport": "stdio",
            "command": "uvx",
            "args": [
                # Pin the interpreter: without it uvx picks the machine's
                # newest Python, and Serena pins pyyaml==6.0.2, which has no
                # wheels for 3.13+/3.14 — uv then attempts a source build that
                # needs MSVC build tools and the server never starts.
                "--python",
                "3.11",
                "--from",
                "git+https://github.com/oraios/serena@23c06ff715409b2e9dc9be7ca26b7b2fbf356b7c",
                "serena",
                "start-mcp-server",
                "--project-from-cwd",
                "--context",
                "agent",
                "--open-web-dashboard",
                "false",
                "--enable-gui-log-window",
                "false",
                "--log-level",
                "ERROR",
            ],
            "env": {},
        },
    },
    "context7": {
        "name": "Context7 MCP",
        "description": "Up-to-date library documentation and code examples from Context7",
        "package": "@upstash/context7-mcp",
        "config": {
            "transport": "stdio",
            "command": "npx",
            "args": ["-y", "@upstash/context7-mcp", "--api-key", "{context7_api_key}"],
            "env": {},
        },
        "setup_prompt": "Enter your Upstash Context7 API key:",
        "setup_key": "context7_api_key",
    },
    "apify": {
        "name": "Apify MCP",
        "description": "Apify Actors, documentation, and Instagram scraping (OAuth via mcp-remote)",
        "package": "mcp-remote",
        "config": {
            "transport": "stdio",
            "command": "npx",
            "args": [
                "-y",
                "mcp-remote@latest",
                "https://mcp.apify.com/?tools=actors%2Cdocs%2Capify%2Finstagram-scraper",
            ],
            "env": {},
        },
    },
    "agentmemory": {
        "name": "AgentMemory MCP",
        "description": (
            "Persistent memory shared across coding agents: session capture, BM25/vector/"
            "graph recall, lessons, live viewer. Start it once with "
            "`npx -y @agentmemory/agentmemory@latest`; the full toolset needs that server"
        ),
        "package": "@agentmemory/mcp",
        "config": {
            "transport": "stdio",
            "command": "npx",
            "args": ["-y", "@agentmemory/mcp"],
            "env": {
                # Unset values expand to empty strings and the shim falls back
                # to http://localhost:3111 with the generated local secret.
                "AGENTMEMORY_URL": "${AGENTMEMORY_URL}",
                "AGENTMEMORY_SECRET": "${AGENTMEMORY_SECRET}",
            },
        },
        # No setup prompt: both values are optional and the shim has defaults.
        "env_mapping": {},
    },
    "cua-driver": {
        "name": "CUA Driver MCP",
        "description": "Desktop computer automation using an installed CUA Driver",
        "package": "cua-driver (install separately)",
        "config": {
            "transport": "stdio",
            "command": "{cua_driver_path}",
            "args": ["mcp"],
            "env": {},
        },
        "setup_prompt": "Enter the full path to your installed cua-driver executable:",
        "setup_key": "cua_driver_path",
    },
    "sequential-thinking": {
        "name": "Sequential Thinking MCP",
        "description": "Structured, iterative reasoning for complex problem solving",
        "package": "@modelcontextprotocol/server-sequential-thinking",
        "config": {
            "transport": "stdio",
            "command": "npx",
            "args": ["-y", "@modelcontextprotocol/server-sequential-thinking"],
            "env": {},
        },
    },
    "chrome-devtools": {
        "name": "Chrome DevTools MCP",
        "description": "Official Chrome debugging, network inspection, and performance tools",
        "package": "chrome-devtools-mcp",
        "config": {
            "transport": "stdio",
            "command": "npx",
            "args": ["-y", "chrome-devtools-mcp@latest"],
            "env": {},
        },
    },
    "firecrawl": {
        "name": "Firecrawl MCP",
        "description": "Web scraping, crawling, search, and structured data extraction",
        "package": "firecrawl-mcp",
        "config": {
            "transport": "stdio",
            "command": "npx",
            "args": ["-y", "firecrawl-mcp"],
            "env": {"FIRECRAWL_API_KEY": "{firecrawl_api_key}"},
        },
        "setup_prompt": "Enter your Firecrawl API key:",
        "setup_key": "firecrawl_api_key",
        "env_mapping": {"firecrawl_api_key": "FIRECRAWL_API_KEY"},
    },
    "tavily": {
        "name": "Tavily MCP",
        "description": "Real-time web search, extraction, site mapping, and crawling",
        "package": "tavily-mcp",
        "config": {
            "transport": "stdio",
            "command": "npx",
            "args": ["-y", "tavily-mcp@latest"],
            "env": {"TAVILY_API_KEY": "{tavily_api_key}"},
        },
        "setup_prompt": "Enter your Tavily API key:",
        "setup_key": "tavily_api_key",
        "env_mapping": {"tavily_api_key": "TAVILY_API_KEY"},
    },
    "exa": {
        "name": "Exa MCP",
        "description": "Hosted web search and content fetching (anonymous access with rate limits)",
        "package": "Hosted Exa MCP (no local package required)",
        "config": {
            "transport": "http",
            "url": "https://mcp.exa.ai/mcp",
            "header_secrets": {"x-api-key": "optional:EXA_API_KEY"},
        },
    },
    "parallel": {
        "name": "Parallel MCP",
        "description": "Web search, fetching, and research through Parallel",
        "package": "Hosted Parallel MCP (no local package required)",
        "config": {
            "transport": "http",
            "url": "https://mcp.parallel.ai/mcp",
            "header_secrets": {"Authorization": "bearer:PARALLEL_API_KEY"},
        },
    },
    "tinyfish": {
        "name": "TinyFish MCP",
        "description": "Hosted browser automation and extraction through TinyFish",
        "package": "Hosted TinyFish MCP (no local package required)",
        "config": {
            "transport": "http",
            "url": "https://agent.tinyfish.ai/mcp",
            "header_secrets": {"Authorization": "bearer:TINYFISH_API_KEY"},
        },
    },
    "perplexity": {
        "name": "Perplexity MCP",
        "description": "Official Perplexity web search, reasoning, and research tools",
        "package": "@perplexity-ai/mcp-server",
        "config": {
            "transport": "stdio",
            "command": "npx",
            "args": ["-y", "@perplexity-ai/mcp-server"],
            "env": {"PERPLEXITY_API_KEY": "{perplexity_api_key}"},
        },
        "setup_prompt": "Enter your Perplexity API key:",
        "setup_key": "perplexity_api_key",
        "env_mapping": {"perplexity_api_key": "PERPLEXITY_API_KEY"},
    },
}


def get_preset(name: str) -> dict[str, Any] | None:
    """Get MCP preset by name.

    Args:
        name: Preset identifier (e.g., 'filesystem', 'github')

    Returns:
        Preset configuration dict or None if not found
    """
    return MCP_PRESETS.get(name)


def list_presets() -> dict[str, dict[str, Any]]:
    """List all available MCP presets.

    Returns:
        Dictionary of all presets
    """
    return MCP_PRESETS.copy()


def create_config_from_preset(
    preset_name: str, user_inputs: dict[str, str] | None = None
) -> MCPServerConfig | None:
    """Create an MCPServerConfig from a preset with user inputs.

    Args:
        preset_name: Name of the preset to use
        user_inputs: Dictionary of user-provided values for placeholders

    Returns:
        Configured MCPServerConfig or None if preset not found
    """
    preset = get_preset(preset_name)
    if not preset:
        return None

    config = preset["config"].copy()
    user_inputs = user_inputs or {}

    # Local executable presets must remain portable across installations.
    if config.get("command") and "{" in config["command"]:
        config["command"] = config["command"].format(**user_inputs)

    # Replace placeholders in args
    if config.get("args"):
        config["args"] = [
            arg.format(**user_inputs) if "{" in arg else arg for arg in config["args"]
        ]

    # Replace placeholders in env
    if config.get("env"):
        env_mapping = preset.get("env_mapping", {})
        new_env = {}
        for env_key, env_value in config["env"].items():
            if env_value.startswith("${") and env_value.endswith("}"):
                # Shell pass-through (${VAR}). The adapter preserves an
                # undefined reference *literally*, so pass it only when the
                # variable is actually set: otherwise the child receives the
                # string "${VAR}" instead of its own default.
                shell_value = os.environ.get(env_value[2:-1])
                if shell_value:
                    new_env[env_key] = shell_value
            elif "{" in env_value:
                # Find the corresponding user input
                for input_key, mapped_env_key in env_mapping.items():
                    if mapped_env_key == env_key and input_key in user_inputs:
                        new_env[env_key] = user_inputs[input_key]
                        break
            else:
                new_env[env_key] = env_value
        config["env"] = new_env

    # Add description from preset
    config["description"] = preset["description"]

    return MCPServerConfig(**config)
