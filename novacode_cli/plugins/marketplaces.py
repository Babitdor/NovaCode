"""Claude-compatible plugin marketplaces.

A marketplace is a git repo with ``.claude-plugin/marketplace.json`` listing
plugins::

    {"name": "ponytail",
     "plugins": [{"name": "ponytail", "source": "./plugins/ponytail", "description": "..."}]}

    /plugin marketplace add DietrichGebert/ponytail
    /plugin search
    /plugin install ponytail@ponytail

This is a thin registry + source resolver on top of ``claude_plugins``: it
clones marketplaces and resolves a plugin's ``source`` to something
``claude_plugins.install`` already accepts (a local dir or a git ref).
"""

# ruff: noqa: TRY004 -- external catalog schema failures use ValueError.

from __future__ import annotations

import re
from pathlib import Path

from novacode_cli.plugins import claude_plugins as cp
from novacode_cli.plugins.components import contained, object_file
from novacode_cli.plugins.storage import locked, write_json

MARKETPLACES_DIR = Path.home() / ".nova" / "marketplaces"
MANIFEST = MARKETPLACES_DIR / "marketplaces.json"

#: Names Claude Code reserves for Anthropic's own catalogs; only a source under
#: github.com/anthropics/ may use them (or the claude-/anthropic- prefixes).
RESERVED_NAMES = frozenset(
    {
        "claude-plugins-official",
        "claude-code-plugins",
        "claude-code-marketplace",
        "anthropic-marketplace",
        "anthropic-plugins",
        "agent-skills",
        "anthropic-agent-skills",
        "life-sciences",
        "knowledge-work-plugins",
        "claude-for-legal",
        "claude-for-financial-services",
        "financial-services-plugins",
        "first-party-plugins",
        "claude-tag-plugins",
        "claude-community",
        "claude-plugins-community",
        "healthcare",
    }
)
_SHORTHAND = re.compile(r"([\w.-]+/[\w.-]+)(?:[#@](.+))?")


# ── manifest ────────────────────────────────────────────────────────────────
def _load() -> dict[str, dict]:
    return object_file(MANIFEST, optional=True)


def _save(data: dict[str, dict]) -> None:
    write_json(MANIFEST, data)


def _marketplace_json(directory: Path) -> dict:
    data = object_file(directory / ".claude-plugin/marketplace.json")
    cp._safe_name(data.get("name", ""))
    entries = data.get("plugins")
    if not isinstance(entries, list):
        msg = "Marketplace plugins must be a list"
        raise ValueError(msg)
    names = set()
    for entry in entries:
        if not isinstance(entry, dict):
            msg = "Marketplace plugin must be an object"
            raise ValueError(msg)
        name = cp._safe_name(entry.get("name", ""))
        if name in names:
            msg = "Duplicate marketplace plugin name"
            raise ValueError(msg)
        names.add(name)
    return data


def _fetch_catalog(source: str, stage: Path) -> None:
    """Fetch a catalog in any form ``claude plugin marketplace add`` accepts.

    ``owner/repo``, ``owner/repo#ref`` or ``@ref``, a Git URL (``#ref`` allowed),
    a local folder, a local ``marketplace.json`` or an https link to one.
    """
    import shutil
    import urllib.request

    local = Path(source).expanduser()
    if local.is_file():
        if local.parent.name == ".claude-plugin":  # the folder's own catalog
            cp.fetch(str(local.parent.parent), stage)
            return
        (stage / ".claude-plugin").mkdir(parents=True)
        shutil.copyfile(local, stage / ".claude-plugin/marketplace.json")
        return
    if local.is_dir():
        cp.fetch(source, stage)
        return
    if source.startswith("https://") and source.split("?", 1)[0].endswith(".json"):
        (stage / ".claude-plugin").mkdir(parents=True)
        with urllib.request.urlopen(source, timeout=60) as response:  # noqa: S310 -- https only.
            (stage / ".claude-plugin/marketplace.json").write_bytes(response.read(10_000_000))
        return
    shorthand = _SHORTHAND.fullmatch(source)
    if shorthand:
        cp.fetch(shorthand[1], stage, ref=shorthand[2])
        return
    url, _, ref = source.partition("#")
    cp.fetch(url, stage, ref=ref or None)


def add(source: str) -> str:
    """Fetch and atomically publish a validated marketplace snapshot."""
    import tempfile

    MARKETPLACES_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".stage-", dir=MARKETPLACES_DIR) as temporary:
        stage = Path(temporary) / "catalog"
        _fetch_catalog(source, stage)
        data = _marketplace_json(stage)
        name = data["name"]
        # A catalog's label cannot grant it an official trust tier.
        official = name in RESERVED_NAMES or name.startswith(("claude-", "anthropic-"))
        if official and not source.startswith(
            (
                "anthropics/",
                "https://github.com/anthropics/",
                "git@github.com:anthropics/",
            )
        ):
            msg = "Official marketplace names require an Anthropic GitHub source"
            raise ValueError(msg)
        with locked(MARKETPLACES_DIR):
            manifest = _load()
            if name in manifest and manifest[name]["source"] != source:
                msg = "Marketplace name already belongs to another source"
                raise ValueError(msg)
            # Version the catalog too; failed publication leaves the prior catalog intact.
            import uuid

            snapshot = MARKETPLACES_DIR / (name + "-" + uuid.uuid4().hex)
            stage.rename(snapshot)
            manifest[name] = {"source": source, "path": str(snapshot)}
            _save(manifest)
    return name


def list_marketplaces() -> list[dict]:
    """List the registered catalogs without fetching or executing code."""
    return [{"name": name, **meta} for name, meta in _load().items()]


def _directory(name: str) -> Path:
    meta = _load()[name]
    return contained(
        MARKETPLACES_DIR,
        str(Path(meta.get("path", MARKETPLACES_DIR / name)).relative_to(MARKETPLACES_DIR)),
    )


def update_marketplace(name: str = "") -> list[str]:
    """Refresh one catalog, or every catalog when no name is given."""
    names = [name] if name else list(_load())
    return [add(_load()[each]["source"]) for each in names]


def remove_marketplace(name: str) -> bool:
    """Remove a catalog and uninstall its plugins, as Claude Code does."""
    if name not in _load():
        return False
    for plugin in cp.list_plugins():
        if plugin.get("marketplace") == name:
            cp.remove(plugin["id"], scope=plugin["scope"])
    with locked(MARKETPLACES_DIR):
        data = _load()
        if name not in data:
            return False
        del data[name]
        _save(data)
    return True


# ── plugin listing + install ──────────────────────────────────────────────────
def list_marketplace_plugins() -> list[dict]:
    """``[{marketplace, name, description}]`` across all registered marketplaces."""
    out: list[dict] = []
    for mname in _load():
        out.extend(
            {
                "marketplace": mname,
                "name": entry["name"],
                "description": entry.get("description", ""),
            }
            for entry in _marketplace_json(_directory(mname))["plugins"]
        )
    return out


def _git_url(value: object) -> str:
    if not isinstance(value, str) or not value or value.startswith("-"):
        msg = "Marketplace source needs a Git URL or owner/repo"
        raise ValueError(msg)
    return "https://github.com/" + value if re.fullmatch(r"[\w.-]+/[\w.-]+", value) else value


def _resolve_entry_source(entry: dict, mkt_dir: Path, catalog: dict | None = None) -> dict:
    """Where to fetch a plugin: ``{source, ref, sha, subdirectory}``.

    The source forms Claude Code documents: a relative path (or a bare name under
    ``metadata.pluginRoot``), ``github``, ``url`` and ``git-subdir``. ``git`` is
    kept for catalogs written for earlier Nova versions.
    """
    source = entry.get("source")
    if isinstance(source, dict):
        kind = source.get("source")
        if kind == "github":
            url = _git_url(source.get("repo"))
        elif kind in {"url", "git", "git-subdir"}:
            url = _git_url(source.get("url"))
        else:
            msg = f"Plugin source type {kind!r} is not supported in Nova yet"
            raise ValueError(msg)
        if kind == "git-subdir" and not source.get("path"):
            msg = "A git-subdir source needs a path"
            raise ValueError(msg)
        return {
            "source": url,
            "ref": source.get("ref"),
            "sha": source.get("sha"),
            "subdirectory": source.get("path"),
        }
    root = ((catalog or {}).get("metadata") or {}).get("pluginRoot")
    if isinstance(source, str) and isinstance(root, str) and not source.startswith("./"):
        source = "./" + "/".join(part.strip("/") for part in (root.removeprefix("./"), source))
    if not isinstance(source, str) or (not source.startswith("./") and source != "."):
        msg = "Relative marketplace source must start with ./"
        raise ValueError(msg)
    return {"source": str(contained(mkt_dir, source))}


def install_plugin(spec: str, *, scope: str = "user") -> str:
    """Install ``plugin@marketplace`` (or just ``plugin`` if unambiguous)."""
    if "@" in spec:
        plugin, marketplace = spec.split("@", 1)
    else:
        plugin, marketplace = spec, ""
    plugin, marketplace = plugin.strip(), marketplace.strip()

    matches = [
        p
        for p in list_marketplace_plugins()
        if p["name"] == plugin and (not marketplace or p["marketplace"] == marketplace)
    ]
    if not matches:
        where = f" in marketplace '{marketplace}'" if marketplace else ""
        msg = f"Plugin '{plugin}' not found{where}. Try /plugin search."
        raise ValueError(msg)
    if len(matches) > 1:
        opts = ", ".join(f"{m['name']}@{m['marketplace']}" for m in matches)
        msg = f"'{plugin}' is in multiple marketplaces — pick one: {opts}"
        raise ValueError(msg)

    hit = matches[0]
    mkt_dir = _directory(hit["marketplace"])
    catalog = _marketplace_json(mkt_dir)
    entry = next(e for e in catalog.get("plugins", []) if e.get("name") == plugin)
    where = _resolve_entry_source(entry, mkt_dir, catalog)
    return cp.install(
        where["source"],
        scope=scope,
        marketplace=hit["marketplace"],
        expected_name=plugin,
        ref=where.get("ref"),
        sha=where.get("sha"),
        subdirectory=where.get("subdirectory"),
        entry=entry,
    )
