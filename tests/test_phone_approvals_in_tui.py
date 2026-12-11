"""NovaCode's terminal asks the paired phone for approval too: for turns started from the
phone, and for turns typed in the terminal that the phone is following."""

import asyncio
from types import SimpleNamespace

from novacode_cli.tui.app import NovaApp


def _chat(platform: str):
    return SimpleNamespace(platform=SimpleNamespace(value=platform))


def _app(*, origin=None, mirrors=(), streams=()):
    pane = SimpleNamespace(kind="root", remote_mirrors={("bridge", i): (m, None, None) for i, m in enumerate(mirrors)})
    app = SimpleNamespace(_remote_msg=origin, _active_pane=pane, _local_remote_streams=[(s, None, None) for s in streams])
    return app, pane


def test_a_turn_started_from_the_phone_is_answered_on_the_phone() -> None:
    phone = _chat("mobile")
    app, pane = _app(origin=phone)
    assert NovaApp._remote_approval_origin(app, pane) is phone


def test_a_terminal_turn_offers_only_the_phone_that_follows_it() -> None:
    phone, telegram = _chat("mobile"), _chat("telegram")
    app, pane = _app(mirrors=[phone])
    assert NovaApp._remote_approval_origin(app, pane) is None, "unless asked, a terminal turn stays in the terminal"
    assert NovaApp._remote_approval_origin(app, pane, include_mirrors=True) is phone
    app, pane = _app(streams=[phone])
    assert NovaApp._remote_approval_origin(app, pane, include_mirrors=True) is phone
    app, pane = _app(mirrors=[telegram])
    assert NovaApp._remote_approval_origin(app, pane, include_mirrors=True) is None, "other chats never gain it"


class _Modal:
    is_mounted = True

    def __init__(self) -> None:
        self.dismissed = None

    async def dismiss(self, value) -> None:
        self.dismissed = value


def _decide(monkeypatch, *, phone_answers: bool):
    """Runs one shared decision; the answering side is the phone or the terminal."""
    log = {"remote_cancelled": False}
    modal = _Modal()
    terminal = asyncio.Event()

    async def ask(self, kind, payload, origin, pane=None):
        try:
            if phone_answers:
                return {"decisions": [{"type": "approve"}], "any_rejected": False}
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            log["remote_cancelled"] = True
            raise

    async def push_screen_wait(screen):
        if not phone_answers:
            return "approve"
        await terminal.wait()

    monkeypatch.setattr(NovaApp, "_ask_remote_approval", ask)
    app = SimpleNamespace(push_screen_wait=push_screen_wait)
    result = asyncio.run(NovaApp._tool_decision(app, modal, {"action_requests": []}, _chat("mobile"), None))
    return result, modal, log


def test_the_phone_answering_closes_the_terminal_prompt(monkeypatch) -> None:
    (answered, choice), modal, _ = _decide(monkeypatch, phone_answers=True)
    assert answered == {"decisions": [{"type": "approve"}], "any_rejected": False} and choice is None
    assert modal.dismissed == "reject", "the terminal prompt is withdrawn, not left waiting"


def test_the_terminal_answering_withdraws_the_phone_card(monkeypatch) -> None:
    (answered, choice), _, log = _decide(monkeypatch, phone_answers=False)
    assert answered is None and choice == "approve"
    assert log["remote_cancelled"], "the phone's request is cancelled, so its card goes away"
