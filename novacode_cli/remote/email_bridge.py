"""Email: Nova reads an inbox over IMAP and answers over SMTP.

Only mail from ``allowed_user_ids`` (your addresses) is read, and only when
the receiving server vouches for it: the ``Authentication-Results`` header
must show ``dmarc=pass``, or ``dkim=pass`` for the sender's own domain. A
``From:`` line alone is trivially forged, and an email owner may approve
actions. Other mail is left untouched (unread) and never answered: replying
to strangers would only feed spam, so email has no pairing.

Each email thread is a conversation of its own; answers go back as replies
in that thread. Approvals arrive as an email; reply ``approve <code>``.
"""

from __future__ import annotations

import asyncio
import contextlib
import email
import email.policy
import html
import imaplib
import logging
import re
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import make_msgid, parseaddr
from typing import Any

from novacode_cli.remote.bridge import BridgeConfig, RemoteMessage, RemotePlatform

logger = logging.getLogger(__name__)

POLL_SECONDS = 30
_QUOTE_START = re.compile(r"^(On .+ wrote:|-----Original Message-----|From: .+)$", re.MULTILINE)


def authenticated(message: email.message.Message, address: str) -> bool:
    """Whether the receiving server verified that ``address``'s domain sent this mail."""
    domain = address.rpartition("@")[2].lower()
    for header in message.get_all("Authentication-Results") or []:
        text = str(header).lower()
        if re.search(r"\bdmarc=pass\b", text):
            return True
        if re.search(
            rf"\bdkim=pass\b[^;]*header\.(?:i|d)=@?(?:[\w.-]*\.)?{re.escape(domain)}\b", text
        ):
            return True
    return False


def body_text(message: email.message.Message) -> str:
    """The new text of a reply: plain-text part without the quoted history."""
    part = (
        message.get_body(preferencelist=("plain", "html")) if hasattr(message, "get_body") else None
    )
    text = part.get_content() if part is not None else ""
    if part is not None and part.get_content_subtype() == "html":
        text = re.sub(r"<br\s*/?>|</p>", "\n", text, flags=re.IGNORECASE)
        text = html.unescape(re.sub(r"<[^>]+>", "", text))
    match = _QUOTE_START.search(text)
    if match:
        text = text[: match.start()]
    lines = [line for line in text.splitlines() if not line.startswith(">")]
    return "\n".join(lines).strip()


def thread_root(message: email.message.Message) -> str:
    """The Message-ID that started this thread."""
    references = (message.get("References") or "").split()
    return (
        references[0]
        if references
        else message.get("In-Reply-To") or message.get("Message-ID") or ""
    ).strip()


class EmailBridge:
    """One mailbox: ``config.chat_id`` is Nova's address, ``config.token`` its password."""

    def __init__(
        self,
        config: BridgeConfig,
        message_queue: asyncio.Queue,
        *,
        settings: dict[str, Any],
        on_status=None,  # noqa: ANN001
    ) -> None:
        self._config, self._queue, self._on_status = config, message_queue, on_status
        self._settings = settings
        self._address = str(config.chat_id)
        self._connected = False
        self._ready = asyncio.Event()
        self._last_error: str | None = None

    @property
    def is_connected(self) -> bool:
        return self._connected

    @property
    def last_error(self) -> str | None:
        return self._last_error

    @property
    def bot_user(self) -> str:
        return self._address

    async def wait_for_ready(self, timeout: float = 30) -> bool:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._ready.wait(), timeout)
        return self._connected

    async def stream_target(self, *, sid: str = "root") -> RemoteMessage | None:  # noqa: ARG002
        owners = sorted(str(u) for u in self._config.allowed_user_ids)
        if not self._connected or not owners:
            return None
        return self._target(owners[0], "Nova", None, "", None)

    # -- mail servers (blocking; run in a thread) ------------------------------------

    def _user(self) -> str:
        return str(self._settings.get("username") or self._address)

    def _fetch_new(self) -> list[bytes]:
        """Unread mail from the owner addresses; marks it read."""
        host = self._settings["imap_host"]
        port = int(self._settings.get("imap_port", 993))
        with imaplib.IMAP4_SSL(host, port, ssl_context=ssl.create_default_context()) as imap:
            imap.login(self._user(), self._config.token)
            imap.select("INBOX")
            found: list[bytes] = []
            for owner in sorted(str(u) for u in self._config.allowed_user_ids):
                _, data = imap.search(None, "UNSEEN", "FROM", f'"{owner}"')
                for number in (data[0] or b"").split():
                    _, parts = imap.fetch(number, "(RFC822)")  # marks it \\Seen
                    found += [p[1] for p in parts if isinstance(p, tuple)]
            return found

    def _send(self, message: EmailMessage) -> None:
        host = self._settings["smtp_host"]
        port = int(self._settings.get("smtp_port", 587))
        context = ssl.create_default_context()
        if port == 465:  # noqa: PLR2004
            with smtplib.SMTP_SSL(host, port, context=context, timeout=30) as smtp:
                smtp.login(self._user(), self._config.token)
                smtp.send_message(message)
            return
        with smtplib.SMTP(host, port, timeout=30) as smtp:
            smtp.starttls(context=context)
            smtp.login(self._user(), self._config.token)
            smtp.send_message(message)

    # -- messages ---------------------------------------------------------------------

    def _target(
        self, to: str, subject: str, reply_to: str | None, references: str, root: str | None
    ) -> RemoteMessage:
        async def reply(text: str) -> None:
            message = EmailMessage()
            message["From"] = self._address
            message["To"] = to
            message["Subject"] = subject if subject.lower().startswith("re:") else f"Re: {subject}"
            message["Message-ID"] = make_msgid(domain=self._address.rpartition("@")[2] or None)
            if reply_to:
                message["In-Reply-To"] = reply_to
                message["References"] = f"{references} {reply_to}".strip()
            message.set_content(text)
            await asyncio.to_thread(self._send, message)

        return RemoteMessage(
            RemotePlatform.EMAIL, to, "Nova", "", reply, thread_id=root or None, route={}
        )

    async def _incoming(self, raw: bytes) -> None:
        message = email.message_from_bytes(raw, policy=email.policy.default)
        sender = parseaddr(str(message.get("From", "")))[1].lower()
        owners = {str(u).lower() for u in self._config.allowed_user_ids}
        if sender not in owners:
            return
        if not authenticated(message, sender):
            logger.warning("Email from %s failed DMARC/DKIM; ignored", sender)
            if self._on_status:
                await self._on_status(
                    f"Email from {sender} was not authenticated (DMARC/DKIM); ignored."
                )
            return
        text = body_text(message)
        if not text:
            return
        root = thread_root(message)
        target = self._target(
            sender,
            str(message.get("Subject") or "Nova"),
            message.get("Message-ID"),
            str(message.get("References") or ""),
            root,
        )
        target.user_name = sender
        target.sender_id = sender
        target.text = text
        target.approval_check = lambda who: str(who).lower() in owners
        await self._queue.put(target)

    async def run(self) -> None:
        try:
            while True:
                try:
                    batch = await asyncio.to_thread(self._fetch_new)
                    self._connected = True
                    self._ready.set()
                except (OSError, imaplib.IMAP4.error) as exc:
                    self._last_error = f"IMAP: {exc}"
                    if not self._ready.is_set():
                        return
                    logger.warning("Email poll failed: %s", exc)
                    batch = []
                for raw in batch:
                    try:
                        await self._incoming(raw)
                    except Exception:  # one odd email must not stop the inbox
                        logger.exception("Email message failed")
                await asyncio.sleep(POLL_SECONDS)
        finally:
            self._connected = False
            self._ready.set()

    async def stop(self) -> None:
        self._connected = False
