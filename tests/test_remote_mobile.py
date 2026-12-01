"""NovaConnect bridge: pairing guard and the send → answer round trip."""

import asyncio
import json
import socket

import aiohttp

from novacode_cli.remote.bridge import BridgeConfig, RemotePlatform
from novacode_cli.remote.mobile_bridge import MobileBridge


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


async def _scenario() -> None:
    port, token = _free_port(), "t" * 43
    queue: asyncio.Queue = asyncio.Queue()
    bridge = MobileBridge(BridgeConfig(RemotePlatform.MOBILE, token, str(port)), queue, port=port)
    task = asyncio.create_task(bridge.run())
    assert await bridge.wait_for_ready()
    url = f"http://127.0.0.1:{port}"

    async def tool(session, name, args, auth=token):
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}
        async with session.post(url + "/mcp", json=body, headers={"Authorization": "Bearer " + auth}) as r:
            if r.status != 200:
                return r.status
            result = (await r.json())["result"]
            return json.loads(result["content"][0]["text"]), result["isError"]

    try:
        async with aiohttp.ClientSession() as session:
            assert await tool(session, "list_tasks", {}, auth="wrong") == 401
            async with session.get(url + "/") as page:
                assert page.status == 200 and "NovaConnect" in await page.text()

            sent, error = await tool(session, "send_message", {"taskId": "cli", "text": "hi"})
            assert not error and sent["started"]
            message = queue.get_nowait()
            assert message.text == "hi" and message.platform is RemotePlatform.MOBILE

            read, _ = await tool(session, "read_task", {"taskId": "cli"})
            assert read["state"] == "running" and read["messages"] == [{"role": "user", "text": "hi"}]

            await message.answer_edit_fn("draft")
            await message.answer_edit_fn("done", True)
            read, _ = await tool(session, "read_task", {"taskId": "cli"})
            assert read["state"] == "idle"
            assert read["messages"][-1] == {"role": "assistant", "text": "done"}

            _, error = await tool(session, "create_task", {})
            assert error
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def test_mobile_bridge_round_trip() -> None:
    asyncio.run(_scenario())


def test_pairing_qr_is_plain_block_characters() -> None:
    """The QR code prints in any terminal and in the TUI transcript: blocks, no colours."""
    from novacode_cli.commands.mobile_remote import pairing_qr

    code = pairing_qr("http://192.168.1.20:47801/#token=" + "x" * 43)
    assert code is not None
    assert "\x1b" not in code
    assert set(code) <= set("█▀▄ \n")
    rows = code.splitlines()
    assert len({len(row) for row in rows}) == 1, "a rectangle"
