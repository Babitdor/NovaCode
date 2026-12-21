"""NovaConnect phone app commands.

``/remote start mobile [--relay URL | --local] [--port N] [--new-code]``
pairs a phone. Over a relay (the default once one is set) the phone works from
any network and nothing listens here; ``--local`` serves the LAN instead.
``/remote devices`` lists paired phones and ``/remote revoke <name|id|all>``
removes them.
"""

from __future__ import annotations

import asyncio
import os
import re
import secrets

DEFAULT_PORT = 47801
USAGE = "Usage: /remote start mobile [--relay URL | --local] [--port N] [--new-code]"


def pairing_qr(link: str) -> str | None:
    """The pairing link as a QR code of block characters (no colours), or None.

    Light modules are drawn, so the code reads correctly on a dark terminal;
    the NovaConnect app scans it with the phone camera.
    """
    try:
        import io

        import segno
    except ImportError:
        return None
    out = io.StringIO()
    segno.make(link, error="m").terminal(out=out, compact=True)
    return out.getvalue().rstrip("\n")


def _confirmer():
    """Asks on this computer before a phone is paired: a Yes/No dialog in the TUI.

    None outside the TUI, where pairing over the relay is then refused.
    """
    try:
        from textual._context import active_app

        app = active_app.get()
    except (ImportError, LookupError):
        return None

    async def confirm(name: str, platform: str, code: str) -> bool:
        from rich.text import Text

        from novacode_cli.tui.screens import ConfirmModal

        answer: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        body = Text(
            f"{name} ({platform or 'phone'}) wants to control this Nova session from anywhere.\n\n"
            f"Allow it only if the phone shows the code  {code}"
        )
        modal = ConfirmModal("Pair a phone with NovaConnect?", body)
        app.push_screen(modal, callback=lambda ok: answer.done() or answer.set_result(bool(ok)))
        try:
            return await asyncio.wait_for(asyncio.shield(answer), 115)
        except TimeoutError:
            try:
                modal.dismiss(False)
            except Exception:  # noqa: BLE001 - already closed
                pass
            return False

    return confirm


def _mobile_bridge(manager):
    for entry in getattr(manager, "_bridges", {}).values():
        bridge = entry.get("bridge")
        if getattr(getattr(entry.get("config"), "platform", None), "value", None) == "mobile":
            return bridge
    return None


async def _devices(manager, console) -> None:
    from novacode_cli.remote.relay_host import load_state

    bridge = _mobile_bridge(manager)
    relay = getattr(bridge, "relay", None)
    devices = (
        relay.devices()
        if relay is not None
        else [
            {"id": key, **value, "online": False}
            for key, value in (await asyncio.to_thread(load_state))["devices"].items()
        ]
    )
    if not devices:
        console.print(
            "No phones are paired over the relay. /remote start mobile pairs one.", markup=False
        )
        return
    console.print("Phones paired with NovaConnect:", markup=False)
    for device in devices:
        where = "online" if device["online"] else "offline"
        console.print(
            f"  {device['name']} ({device.get('platform') or 'phone'}) · {where} · {device['id'][:8]}",
            markup=False,
        )
    console.print("/remote revoke <name|id|all> removes one.", markup=False)


async def _revoke(who: str, manager, console) -> None:
    from novacode_cli.remote.relay_host import load_state, save_state

    bridge = _mobile_bridge(manager)
    relay = getattr(bridge, "relay", None)
    state = await asyncio.to_thread(load_state)
    paired = (
        relay.devices()
        if relay is not None
        else [{"id": k, **v} for k, v in state["devices"].items()]
    )
    who_low = who.lower()
    chosen = [
        d
        for d in paired
        if who_low == "all" or d["id"].startswith(who) or d.get("name", "").lower() == who_low
    ]
    if not chosen:
        console.print(f"No paired phone matches {who!r}. /remote devices lists them.", markup=False)
        return
    for device in chosen:
        if relay is not None:
            await relay.revoke(device["id"])
        else:
            state["devices"].pop(device["id"], None)  # the relay drops it at the next connect
    if relay is None:
        await asyncio.to_thread(save_state, state)
    names = ", ".join(d.get("name", d["id"][:8]) for d in chosen)
    console.print(f"Revoked {names}. It can no longer reach this computer.", markup=False)


async def handle_mobile_remote(args: str, state, manager, console, *, confirm=None) -> bool:
    """*confirm* asks before a phone is paired; by default the terminal interface does."""
    if re.fullmatch(r"devices\s*", args, re.I):
        await _devices(manager, console)
        return True
    revoke = re.fullmatch(r"revoke(?:\s+(.+?))?\s*", args, re.I)
    if revoke:
        if not revoke.group(1):
            console.print("Usage: /remote revoke <name|id|all>", markup=False)
        else:
            await _revoke(revoke.group(1).strip(), manager, console)
        return True
    match = re.fullmatch(
        r"start\s+mobile((?:\s+--port\s+\d{1,5}|\s+--new-code|\s+--local|\s+--relay\s+\S+)*)\s*",
        args,
        re.I,
    )
    if not match:
        if re.match(r"start\s+mobile\b", args, re.I):
            console.print(USAGE, markup=False)
            return True
        return False
    from novacode_cli.remote.config import async_load_remote_config, async_save_remote_config
    from novacode_cli.remote.relay_host import RelayHost, http_url

    flags = match.group(1)
    saved = (await async_load_remote_config()).get("mobile", {})
    saved = saved if isinstance(saved, dict) else {}
    port_match = re.search(r"--port\s+(\d+)", flags)
    port = int(port_match.group(1)) if port_match else int(saved.get("port", DEFAULT_PORT))
    if not 1024 <= port <= 65535:
        console.print("Pick a port between 1024 and 65535.")
        return True
    relay_match = re.search(r"--relay\s+(\S+)", flags)
    relay_url = (
        relay_match.group(1)
        if relay_match
        else saved.get("relay") or os.environ.get("NOVACONNECT_RELAY_URL")
    )
    if relay_url:
        try:
            relay_url = http_url(relay_url)
        except ValueError as exc:
            console.print(f"NovaConnect error: {exc}", markup=False)
            return True
    local = "--local" in flags or not relay_url
    token = saved.get("token")
    # A saved code keeps the phone paired across sessions; --new-code unpairs every phone.
    new_code = "--new-code" in flags
    if new_code or not isinstance(token, str) or len(token) < 32:
        token = secrets.token_urlsafe(32)
    await async_save_remote_config(
        {"mobile": {"token": token, "port": port, **({"relay": relay_url} if relay_url else {})}}
    )

    relay = None
    if not local:
        # A running connection to the same relay is kept: it owns the paired phones in memory.
        running = getattr(_mobile_bridge(manager), "relay", None)
        relay = running if running is not None and running.relay == relay_url else None
        relay = relay or RelayHost(relay_url, confirm=confirm or _confirmer())
        if new_code:
            for device in relay.devices():
                await relay.revoke(device["id"])  # offline: sent at the next hello
    elif not relay_url and "--local" not in flags:
        console.print(
            "No NovaConnect relay is set up, so this works on your local network only. "
            "To reach this session from anywhere, deploy the relay (NovaConnect docs/relay.md) "
            "and run /remote start mobile --relay https://<your-relay>.",
            markup=False,
        )
    ok, detail = await manager.start_mobile(token, port, relay=relay)
    if not ok:
        console.print("NovaConnect error: " + detail, markup=False)
        return True
    if getattr(_mobile_bridge(manager), "role", "") == "follower":
        console.print(
            "Another NovaCode session on this computer holds the phone connection, so this one "
            "is listed with it in the NovaConnect app's sessions. There is nothing to scan: pair "
            "and revoke phones from that session.",
            markup=False,
        )
        return True
    code = pairing_qr(detail)
    if relay is not None:
        console.print(
            f"NovaConnect is connected through {relay_url}. Nothing on this computer is open to the internet.",
            markup=False,
        )
        lead = "Scan this with the NovaConnect app, on any network:"
    else:
        console.print("NovaConnect is listening on your local network.", markup=False)
        lead = "Scan this with the NovaConnect app (phone on the same Wi-Fi):"
    if code:
        console.print(lead, markup=False)
        console.print(code, markup=False, highlight=False)
        console.print("Or paste this pairing link into the app:", markup=False)
    else:
        console.print("Paste this pairing link into the NovaConnect app:", markup=False)
    # soft_wrap: no folding at the console width, or the /remote dialog, which reads the link back
    # out of this text to draw its QR code, gets a fragment that does not pair.
    console.print("  " + detail, markup=False, soft_wrap=True)
    if relay is not None:
        console.print(
            "The code works once and expires in 5 minutes; you will be asked here before a phone is paired. "
            "Tool approvals for the phone's turns appear on the phone. /remote devices lists paired phones.",
            markup=False,
        )
    else:
        console.print(
            "Anyone with this link can drive this session. Starting again with --new-code revokes it.",
            markup=False,
        )
    return True
