"""Release-aware notices in the transcript and a scrollable changelog page."""

from rich.markdown import Markdown
from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Link, ProgressBar, Static

from novacode_cli.tui.voice_downloads import QuietProgressBar
from novacode_cli.updates import UpdateStatus
from novacode_cli.tui.palette import themed


class ChangelogScreen(ModalScreen[None]):
    """Show fetched release notes and an official link to the full changelog."""

    DEFAULT_CSS = """
    ChangelogScreen #modal-box { width: 90%; max-width: 100; height: 90%; }
    ChangelogScreen #changelog-content { height: 1fr; min-height: 3; }
    ChangelogScreen #changelog-body { height: auto; }
    ChangelogScreen #changelog-link { height: auto; margin: 1 0; }
    """
    BINDINGS = [("escape", "close", "Close")]

    def __init__(self, status: UpdateStatus) -> None:
        super().__init__()
        self._status = status

    def compose(self) -> ComposeResult:
        with Vertical(id="modal-box"):
            yield Static(
                Text(self._status.release_title or "NovaCode changelog", style="bold"),
                id="modal-title",
            )
            with VerticalScroll(id="changelog-content"):
                notes = (
                    self._status.release_notes
                    or "Release notes could not be loaded. Open the changelog below."
                )
                yield Static(Markdown(notes), id="changelog-body")
                yield Link(
                    "Open full changelog on GitHub ↗",
                    url=self._status.changelog_url,
                    id="changelog-link",
                )
            with Horizontal(id="modal-buttons"):
                yield Button("Close", id="close")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "close":
            event.stop()
            self.dismiss(None)

    def action_close(self) -> None:
        self.dismiss(None)


class UpdateNotice(Vertical):
    """A persistent update notice with a preview and View more action."""

    DEFAULT_CSS = """
    UpdateNotice { height: auto; margin: 1 0; padding: 1 2; border-left: none; }
    UpdateNotice Static { height: auto; }
    UpdateNotice Button { margin-top: 1; }
    """

    def __init__(self, status: UpdateStatus) -> None:
        super().__init__()
        self._status = status

    def compose(self) -> ComposeResult:
        release = self._status.release_title or f"NovaCode update ({self._status.latest[:12]})"
        yield Static(Text(f"Update available · {release}", style=themed("bold warning")))
        changes = [
            line[:160] for line in self._status.release_notes.splitlines() if line.startswith("- ")
        ][:4]
        if changes:
            yield Static(Text("\n".join(changes)))
        yield Static(Text("Exit Nova, then run: nova update", style="dim"))
        yield Button("View more · changelog", classes="update-view-more")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.has_class("update-view-more"):
            event.stop()
            self.app.push_screen(ChangelogScreen(self._status))


class UpdateDownload(Vertical):
    """/update above the prompt: a progress bar while the release downloads,
    then a Restart button. Hidden the rest of the time."""

    DEFAULT_CSS = """
    UpdateDownload { display: none; height: auto; padding: 0 1; }
    UpdateDownload #update-download-label { height: 1; overflow: hidden hidden; }
    UpdateDownload ProgressBar { height: 1; width: 100%; }
    UpdateDownload Bar { width: 1fr; }
    UpdateDownload #update-download-buttons { display: none; height: auto; }
    UpdateDownload Button { margin-right: 1; }
    """

    def __init__(self, *, id: str | None = None) -> None:  # noqa: A002 -- Textual widget API.
        super().__init__(id=id)
        self._status: UpdateStatus | None = None

    def compose(self) -> ComposeResult:
        yield Static("", id="update-download-label")
        yield QuietProgressBar(total=100, show_eta=False, id="update-download-bar")
        with Horizontal(id="update-download-buttons"):
            yield Button("Restart and install", variant="primary", id="update-restart", compact=True)
            yield Button("What's new", id="update-whats-new", compact=True)
            yield Button("Later", id="update-later", compact=True)

    def downloading(self, version: str, fraction: float, label: str) -> None:
        """Show the bar at ``fraction`` (0..1) with uv's stage beside the version."""
        self.query_one("#update-download-label", Static).update(
            Text(f"NovaCode {version} · {label}", style=themed("primary"))
        )
        bar = self.query_one(ProgressBar)
        bar.display = True
        bar.update(progress=round(fraction * 100))
        self.query_one("#update-download-buttons").display = False
        self.display = True

    def ready(self, status: UpdateStatus, version: str) -> None:
        """The download finished: offer the restart that installs it."""
        self._status = status
        self.query_one("#update-download-label", Static).update(
            Text(f"NovaCode {version} is ready to install", style=themed("bold success"))
        )
        self.query_one(ProgressBar).display = False
        self.query_one("#update-download-buttons").display = True
        # No focus move: the user may be typing, and Enter would restart Nova.
        self.display = True

    def hide(self) -> None:
        self.display = False

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.id == "update-whats-new" and self._status is not None:
            self.app.push_screen(ChangelogScreen(self._status))
        elif event.button.id == "update-later":
            self.hide()
            self.app.notify("Run /update when you want to restart into it.", title="Nova update")
        elif event.button.id == "update-restart":
            self.hide()
            self.app.run_worker(self.app._update_and_restart(), group="update-restart")  # type: ignore[attr-defined]
