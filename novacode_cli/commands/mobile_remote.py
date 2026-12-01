"""``/remote start mobile [--port N] [--new-code]``: pair the NovaConnect phone app."""

from __future__ import annotations

import re
import secrets

DEFAULT_PORT = 47801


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


async def handle_mobile_remote(args: str, state, manager, console) -> bool:
    match = re.fullmatch(r"start\s+mobile((?:\s+--port\s+\d{1,5}|\s+--new-code)*)\s*", args, re.I)
    if not match:
        if re.match(r"start\s+mobile\b", args, re.I):
            console.print("Usage: /remote start mobile [--port N] [--new-code]", markup=False)
            return True
        return False
    from novacode_cli.remote.config import async_load_remote_config, async_save_remote_config

    saved = (await async_load_remote_config()).get("mobile", {})
    saved = saved if isinstance(saved, dict) else {}
    port_match = re.search(r"--port\s+(\d+)", match.group(1))
    port = int(port_match.group(1)) if port_match else int(saved.get("port", DEFAULT_PORT))
    if not 1024 <= port <= 65535:
        console.print("Pick a port between 1024 and 65535.")
        return True
    token = saved.get("token")
    # A saved code keeps the phone paired across sessions; --new-code unpairs every phone.
    if "--new-code" in match.group(1) or not isinstance(token, str) or len(token) < 32:
        token = secrets.token_urlsafe(32)
    await async_save_remote_config({"mobile": {"token": token, "port": port}})
    ok, detail = await manager.start_mobile(token, port)
    if not ok:
        console.print("NovaConnect error: " + detail, markup=False)
        return True
    if not state.auto_approve:  # same policy as the other bridges; /remote stop restores it
        state._pre_remote_auto_approve = False
        state.auto_approve = True
    console.print("NovaConnect is listening on your local network.", markup=False)
    code = pairing_qr(detail)
    if code:
        console.print("Scan this with the NovaConnect app (phone on the same Wi-Fi):", markup=False)
        console.print(code, markup=False, highlight=False)
        console.print("Or paste this pairing link into the app:", markup=False)
    else:
        console.print("Paste this pairing link into the NovaConnect app (same Wi-Fi):", markup=False)
    console.print("  " + detail, markup=False)
    console.print("Anyone with this link can drive this session. /remote start mobile --new-code revokes it.", markup=False)
    return True
