"""Email: only verified mail from the owner is read, and answers stay in the thread."""

from __future__ import annotations

import asyncio
import email
import email.policy
import imaplib

import pytest

from novacode_cli.remote.bridge import BridgeConfig, RemotePlatform
from novacode_cli.remote.email_bridge import EmailBridge, authenticated, body_text

OWNER = "me@example.com"
PASS = (
    "mx.google.com; dkim=pass header.i=@example.com; spf=pass; dmarc=pass header.from=example.com"
)


def raw(
    *,
    sender: str = OWNER,
    auth: str | None = PASS,
    body: str = "Summarise the inbox\n\nOn Mon, Nova wrote:\n> old answer",
    references: str = "",
) -> bytes:
    lines = [
        f"From: Me <{sender}>",
        "To: nova@example.org",
        "Subject: Weekly report",
        "Message-ID: <m2@example.com>",
    ]
    if auth is not None:
        lines.append(f"Authentication-Results: {auth}")
    if references:
        lines += [f"References: {references}", "In-Reply-To: <m1@example.org>"]
    return ("\r\n".join(lines) + "\r\n\r\n" + body).encode()


def bridge(sent: list) -> EmailBridge:
    config = BridgeConfig(RemotePlatform.EMAIL, "pw", "nova@example.org", allowed_user_ids={OWNER})
    mailbox = EmailBridge(
        config, asyncio.Queue(), settings={"imap_host": "imap.x", "smtp_host": "smtp.x"}
    )
    mailbox._send = sent.append
    return mailbox


@pytest.mark.parametrize(
    ("auth", "ok"),
    [
        (PASS, True),
        ("mx; dkim=pass header.i=@mail.example.com; dmarc=none", True),  # subdomain signer
        ("mx; dkim=pass header.d=evil.com; dmarc=fail", False),  # someone else's signature
        ("mx; spf=pass; dmarc=fail", False),
        (None, False),  # a bare From: line proves nothing
    ],
)
def test_only_mail_the_server_verified_counts(auth: str | None, *, ok: bool) -> None:
    message = email.message_from_bytes(raw(auth=auth), policy=email.policy.default)
    assert authenticated(message, OWNER) is ok


def test_quoted_history_is_not_read_again() -> None:
    message = email.message_from_bytes(raw(), policy=email.policy.default)
    assert body_text(message) == "Summarise the inbox"


async def test_the_owner_is_answered_in_the_same_thread() -> None:
    sent: list = []
    mailbox = bridge(sent)
    await mailbox._incoming(raw(references="<m0@example.com> <m1@example.org>"))

    incoming = mailbox._queue.get_nowait()
    assert incoming.text == "Summarise the inbox"
    assert incoming.thread_id == "<m0@example.com>"  # one conversation per email thread
    assert incoming.approval_check("ME@example.com")

    await incoming.reply_fn("Done.")
    reply = sent[0]
    assert reply["To"] == OWNER
    assert reply["Subject"] == "Re: Weekly report"
    assert reply["In-Reply-To"] == "<m2@example.com>"
    assert reply["References"] == "<m0@example.com> <m1@example.org> <m2@example.com>"
    assert reply.get_content().strip() == "Done."


@pytest.mark.parametrize(
    "mail",
    [raw(auth=None), raw(sender="eve@evil.com"), raw(body="> only a quote")],
    ids=["forged", "stranger", "empty"],
)
async def test_other_mail_is_never_queued_or_answered(mail: bytes) -> None:
    sent: list = []
    mailbox = bridge(sent)
    await mailbox._incoming(mail)
    assert mailbox._queue.empty()
    assert sent == []


async def test_a_bad_login_fails_start_and_a_good_one_polls() -> None:
    failing = bridge([])

    def refuse() -> list[bytes]:
        raise imaplib.IMAP4.error("AUTHENTICATIONFAILED")

    failing._fetch_new = refuse
    await failing.run()
    assert not await failing.wait_for_ready(1)
    assert "AUTHENTICATIONFAILED" in failing.last_error

    working = bridge([])
    working._fetch_new = lambda: [raw()]
    task = asyncio.create_task(working.run())
    try:
        assert await working.wait_for_ready(2)
        assert (await asyncio.wait_for(working._queue.get(), 2)).text == "Summarise the inbox"
        assert (await working.stream_target()).chat_id == OWNER
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
