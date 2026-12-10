"""``/remote start email``: let Nova read a mailbox and answer by email."""

from __future__ import annotations

import os
import re
import shlex

USAGE = (
    "Usage: /remote start email --address NOVA@EXAMPLE.COM --password APP_PASSWORD "
    "--imap HOST[:PORT] --smtp HOST[:PORT] [--username LOGIN] --user-id YOU@EXAMPLE.COM"
)
_ADDRESS = re.compile(r"[^@\s\"]+@[^@\s\"]+\.[^@\s\"]+")
_HOST = re.compile(r"([A-Za-z0-9.-]+)(?::(\d{2,5}))?")


async def handle_email_remote(args: str, state, manager, console) -> bool:  # noqa: ANN001, ARG001
    """Handle ``start email``; False when ``args`` is something else."""
    from novacode_cli.remote.config import async_load_remote_config, async_save_remote_config

    if not re.match(r"start\s+email(?:\s|$)", args, re.IGNORECASE):
        return False
    try:
        tokens = shlex.split(args)[2:]
    except ValueError:
        console.print("Invalid email options; check quoted values.")
        return True
    flags = {"--address", "--password", "--imap", "--smtp", "--username", "--user-id"}
    options = {}
    while tokens:
        key = tokens.pop(0)
        if key not in flags or not tokens:
            console.print(USAGE, markup=False)
            return True
        options[key] = tokens.pop(0)
    saved = (await async_load_remote_config()).get("email", {})
    settings = dict(saved) if isinstance(saved, dict) else {}
    settings["address"] = (options.get("--address") or settings.get("address", "")).lower()
    settings["password"] = (
        options.get("--password")
        or settings.get("password")
        or os.environ.get("NOVA_EMAIL_PASSWORD", "")
    )
    if "--username" in options:
        settings["username"] = options["--username"]
    for flag, kind, default_port in (("--imap", "imap", 993), ("--smtp", "smtp", 587)):
        if flag in options:
            match = _HOST.fullmatch(options[flag])
            if not match:
                console.print(f"Invalid {kind.upper()} host: {options[flag]}", markup=False)
                return True
            settings[f"{kind}_host"] = match[1]
            settings[f"{kind}_port"] = int(match[2] or default_port)
    owners = {str(u).lower() for u in settings.get("allowed_user_ids", []) or []}
    if "--user-id" in options:
        if not _ADDRESS.fullmatch(options["--user-id"]):
            console.print("--user-id is the address you will write from.")
            return True
        owners.add(options["--user-id"].lower())
    settings["allowed_user_ids"] = sorted(owners)
    if (
        not _ADDRESS.fullmatch(settings["address"])
        or not settings["password"]
        or not settings.get("imap_host")
        or not settings.get("smtp_host")
        or not owners
    ):
        console.print(USAGE, markup=False)
        console.print(
            "Use a dedicated mailbox and an app password. Nova reads only mail from your "
            "--user-id addresses that your provider verified (DMARC/DKIM).",
            markup=False,
        )
        return True
    await async_save_remote_config({"email": settings})
    console.print("Logging in to the mailbox…")
    ok, error = await manager.start_email(settings)
    if not ok:
        console.print("Email error: " + error, markup=False)
        return True
    console.print(
        f"Email connected. Write to {settings['address']} from {', '.join(sorted(owners))}; "
        "Nova checks every 30 seconds and replies in the thread.",
        markup=False,
    )
    return True
