"""Modal screens for the Nova TUI.

Extracted verbatim from :mod:`novacode_cli.tui.app` (which re-exports these
names for backward compatibility). May import from widgets.py; must not
import from app.py — screens reach the running app via ``self.app``.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

from rich.console import RenderableType
from rich.text import Text
from textual import work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.css.query import NoMatches
from textual.screen import ModalScreen, Screen
from textual.widgets import (
    Button,
    Input,
    OptionList,
    RadioButton,
    RadioSet,
    Select,
    SelectionList,
    Static,
    Switch,
    Tab,
    Tabs,
    TextArea,
)
from textual.widgets.option_list import Option

from novacode_cli.commands.planner_usage import USAGE_NOTE as _USAGE_NOTE
from novacode_cli.config.config import agent_md as _agent_md
from novacode_cli.tui.animations import animate_modal_screen
from novacode_cli.tui.auth_display import format_auth_indicator
from novacode_cli.tui.decision_settings import DecisionSettings
from novacode_cli.tui.palette import cached_palette
from novacode_cli.tui.widgets import DEFAULT_THEME, NOVA_TOKYO_NIGHT
from novacode_cli.tui.palette import themed

if TYPE_CHECKING:
    from textual.widget import Widget

#: Prefix for the non-selectable rows in `ModelScreen` (provider headers and
#: section labels). Provider ids in `MODEL_PRESETS` are bare words, so no
#: selectable row's `provider:model` id can collide with one of these.
_HEADER_PREFIX = "#hdr:"


@dataclass(frozen=True)
class _Pick:
    """What a selectable row in the model picker means.

    Three different selections share one list, so the row has to say which kind it
    is: ``"model"`` switches the chat model and hot-swaps the agent, ``"voice"``
    reconfigures speech I/O and rebuilds the (cached) voice pipeline, and ``"role"``
    retargets which agent the next model pick is for. Treating a voice row as a
    model row would send a voice provider id into ``MODEL_PRESETS``, which does not
    contain it.

    Attributes:
        kind: ``"model"``, ``"voice"`` or ``"role"``.
        provider: Provider id, or voice-provider id (``deepgram``, ``elevenlabs``).
        name: Model id, or the voice/model name for a voice provider.
        space: ``"stt"`` or ``"tts"`` for voice rows; empty for model rows.
        field: Config key a voice row writes (``model``, ``voice``, ``voice_id``).
        label: Display name, when it differs from `name`.
    """

    kind: str
    provider: str
    name: str
    space: str = ""
    field: str = ""
    label: str = ""

    @property
    def spec(self) -> str:
        """The ``provider:name`` string used for filtering and recents."""
        return f"{self.provider}:{self.name}"

    @property
    def display(self) -> str:
        """What to paint on the row."""
        return self.label or self.name


def _fuzzy_match(spec: str, needle: str) -> bool:
    """Whether *needle* appears in *spec* as an ordered subsequence.

    Order-preserving rather than contiguous, so ``sonnet5`` finds
    ``anthropic:claude-sonnet-5`` without the user typing the punctuation in
    between, and case-insensitive so the shell's capitalization never matters.

    Args:
        spec: The ``provider:model`` string to search.
        needle: The filter text. Empty matches everything.

    Returns:
        True when every character of *needle* occurs in *spec*, in order.
    """
    if not needle:
        return True
    remaining = iter(spec.casefold())
    return all(character in remaining for character in needle.casefold())


class ExportOptionsModal(ModalScreen[dict | None]):
    """Format and content choices for ``/export``.

    Returns ``{"format": "markdown" | "json", "thinking": bool, "tools": bool}``,
    or ``None`` when the user cancels.
    """

    BINDINGS = [("escape", "cancel", "Cancel")]

    _FORMAT_VALUES = ("markdown", "json")
    _INCLUDE_VALUES = ("all", "thinking", "tools", "none")

    def compose(self) -> ComposeResult:
        with Vertical(id="modal-box"):
            yield Static(Text("Export session", style="bold"), id="modal-title")
            yield Static("Format", classes="modal-label")
            with RadioSet(id="export-format"):
                yield RadioButton("Markdown", value=True, id="fmt-md")
                yield RadioButton("JSON", id="fmt-json")
            yield Static("Include", classes="modal-label")
            with RadioSet(id="export-include"):
                yield RadioButton("Thinking and tools", value=True, id="inc-all")
                yield RadioButton("Thinking only", id="inc-thinking")
                yield RadioButton("Tools only", id="inc-tools")
                yield RadioButton("Conversation only", id="inc-none")
            with Horizontal(id="modal-buttons"):
                yield Button("Export (enter)", id="export", variant="primary")
                yield Button("Cancel (esc)", id="cancel")

    def on_mount(self) -> None:
        animate_modal_screen(self)

    def _pressed_value(self, set_id: str, values: tuple[str, ...]) -> str:
        buttons = self.query_one(f"#{set_id}", RadioSet)
        options = list(buttons.query(RadioButton))
        pressed = buttons.pressed_button
        return values[options.index(pressed)] if pressed in options else values[0]

    def result(self) -> dict:
        include = self._pressed_value("export-include", self._INCLUDE_VALUES)
        return {
            "format": self._pressed_value("export-format", self._FORMAT_VALUES),
            "thinking": include in {"all", "thinking"},
            "tools": include in {"all", "tools"},
        }

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(self.result() if event.button.id == "export" else None)

    def action_cancel(self) -> None:
        self.dismiss(None)


class ConfirmModal(ModalScreen[bool]):
    """Simple yes/no confirmation (e.g. delete actions)."""

    BINDINGS = [
        ("y", "yes", "Yes"),
        ("n", "no", "No"),
        ("escape", "no", "No"),
    ]

    def __init__(self, title: str, body: Any) -> None:
        super().__init__()
        self._title = title
        self._body = body

    def compose(self) -> ComposeResult:
        with Vertical(id="modal-box"):
            yield Static(Text(self._title, style="bold"), id="modal-title")
            yield Static(self._body, id="modal-body")
            with Horizontal(id="modal-buttons"):
                yield Button("Yes (y)", id="yes", variant="error")
                yield Button("No (n)", id="no")

    def on_mount(self) -> None:
        animate_modal_screen(self)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "yes")

    def action_yes(self) -> None:
        self.dismiss(True)

    def action_no(self) -> None:
        self.dismiss(False)


class ApprovalModal(ModalScreen[str]):
    """Rich approval dialog. Returns 'approve', 'auto', or 'reject'.

    Shows the action details and a keyboard-navigable choice list (arrows +
    Enter, or y/a/n quick keys, Esc to reject)."""

    BINDINGS = [
        ("y", "approve", "Approve"),
        ("s", "session", "Session"),
        ("l", "always", "Always"),
        ("a", "auto", "Auto-approve"),
        ("n", "reject", "Reject"),
        ("escape", "reject", "Reject"),
    ]

    def __init__(self, title: str, body: Any, *, allow_auto: bool = True) -> None:
        super().__init__()
        self._title = title
        self._body = body
        self._allow_auto = allow_auto

    def compose(self) -> ComposeResult:
        with Vertical(id="modal-box"):
            yield Static(Text(f">>> {self._title} <<<", style=themed("bold warning")), id="modal-title")
            # Bound + scroll the body so a long plan can't push the choices
            # off-screen — the options must always stay visible.
            with VerticalScroll(id="modal-body-scroll"):
                yield Static(self._body, id="modal-body")
            with Vertical(id="modal-choices"):
                yield OptionList(id="choices")
                yield Static(
                    Text(
                        "↑/↓ navigate · Enter select · y/a/n quick keys · Esc reject",
                        style="dim",
                    ),
                    id="modal-hint",
                )

    def on_mount(self) -> None:
        animate_modal_screen(self)
        ol = self.query_one("#choices", OptionList)
        ol.add_option(Option("Approve (y)"))
        ol.add_option(Option("Allow for session (s)"))
        ol.add_option(Option("Always allow… (l)"))
        if self._allow_auto:
            ol.add_option(Option("Auto-approve for this thread (a)"))
        ol.add_option(Option("Reject (n)"))
        ol.highlighted = 0
        ol.focus()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        label = str(event.option.prompt)
        if label.startswith("Approve"):
            self.dismiss("approve")
        elif label.startswith("Allow for session"):
            self.dismiss("session")
        elif label.startswith("Always"):
            self.dismiss("always")
        elif label.startswith("Auto"):
            self.dismiss("auto")
        else:
            self.dismiss("reject")

    def action_approve(self) -> None:
        self.dismiss("approve")

    def action_session(self) -> None:
        self.dismiss("session")

    def action_always(self) -> None:
        self.dismiss("always")

    def action_auto(self) -> None:
        self.dismiss("auto" if self._allow_auto else "approve")

    def action_reject(self) -> None:
        self.dismiss("reject")


class PlanApprovalModal(ModalScreen[str]):
    """Plan-mode approval dialog. Returns 'auto', 'manual', or 'refine'.

    Distinct from the tool ``ApprovalModal``: a plan has no session/always-allow
    rules. The three choices mirror the rich-console flow — auto-approve edits,
    approve each edit, or keep refining the plan. Esc maps to 'refine' so the
    safe default never throws the plan away."""

    BINDINGS = [
        ("a", "auto", "Auto-approve edits"),
        ("m", "manual", "Manual edits"),
        ("r", "refine", "Refine"),
        ("escape", "refine", "Refine"),
    ]

    def __init__(self, title: str, body: Any) -> None:
        super().__init__()
        self._title = title
        self._body = body

    def compose(self) -> ComposeResult:
        with Vertical(id="modal-box"):
            yield Static(Text(f">>> {self._title} <<<", style=themed("bold warning")), id="modal-title")
            # Bound + scroll the body so a long plan can't push the choices
            # off-screen — the options must always stay visible.
            with VerticalScroll(id="modal-body-scroll"):
                yield Static(self._body, id="modal-body")
            with Vertical(id="modal-choices"):
                yield OptionList(id="choices")
                yield Static(
                    Text(
                        "↑/↓ navigate · Enter select · a/m/r quick keys · Esc refine",
                        style="dim",
                    ),
                    id="modal-hint",
                )

    def on_mount(self) -> None:
        animate_modal_screen(self)
        ol = self.query_one("#choices", OptionList)
        ol.add_option(Option("Auto-approve edits — run the plan, auto-approve each edit (a)"))
        ol.add_option(Option("Manual edits — run the plan, approve each edit (m)"))
        ol.add_option(Option("Refine — keep planning, describe the changes (r)"))
        ol.highlighted = 0
        ol.focus()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        label = str(event.option.prompt)
        if label.startswith("Auto-approve"):
            self.dismiss("auto")
        elif label.startswith("Manual"):
            self.dismiss("manual")
        else:
            self.dismiss("refine")

    def action_auto(self) -> None:
        self.dismiss("auto")

    def action_manual(self) -> None:
        self.dismiss("manual")

    def action_refine(self) -> None:
        self.dismiss("refine")


class RememberRuleModal(ModalScreen[dict | None]):
    """Confirm an 'always allow' rule: editable value + project/global target.

    Dismisses with ``{"value": <str>, "target": "project"|"global"}`` or ``None``
    if cancelled.
    """

    BINDINGS = [("escape", "cancel", "Cancel")]

    def __init__(self, rule: Any) -> None:
        super().__init__()
        self._rule = rule

    def compose(self) -> ComposeResult:
        with Vertical(id="modal-box"):
            yield Static(Text(">>> Always allow <<<", style=themed("bold warning")), id="modal-title")
            yield Static(
                Text(f"{self._rule.human}\n({self._rule.category} rule)", style="dim"),
                id="modal-body",
            )
            yield Input(value=self._rule.value, id="rule-value")
            with Horizontal(id="remember-buttons"):
                yield Button("Project", id="btn-project", variant="primary")
                yield Button("Global", id="btn-global")
                yield Button("Cancel", id="btn-cancel", variant="error")

    def on_mount(self) -> None:
        animate_modal_screen(self)
        self.query_one("#rule-value", Input).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        value = self.query_one("#rule-value", Input).value.strip() or self._rule.value
        if event.button.id == "btn-project":
            self.dismiss({"value": value, "target": "project"})
        elif event.button.id == "btn-global":
            self.dismiss({"value": value, "target": "global"})
        else:
            self.dismiss(None)

    def action_cancel(self) -> None:
        self.dismiss(None)


class QuestionModal(ModalScreen[dict]):
    """Answer an ``ask_question`` interrupt (open-ended or option select)."""

    def __init__(self, question_request: dict) -> None:
        super().__init__()
        self._q = question_request or {}

    def compose(self) -> ComposeResult:
        prompt = self._q.get("question") or self._q.get("prompt") or "The agent has a question:"
        opts = self._q.get("options") or []
        with Vertical(id="modal-box"):
            yield Static(Text(str(prompt), style="bold"), id="modal-title")
            if opts:
                # Use Text (not a raw markup string) so an option containing
                # '[' can't be parsed as markup and crash the render.
                lines = "\n".join(f"  {i + 1}. {o}" for i, o in enumerate(opts))
                yield Static(Text(lines), id="modal-body")
            yield Input(placeholder="Type your answer (or option number)…", id="answer")

    def on_input_submitted(self, event: Input.Submitted) -> None:
        from novacode_cli.ui.question_prompt import QuestionResponse

        text = event.value.strip()
        opts = self._q.get("options") or []
        selected = None
        answer = text
        if text.isdigit() and opts:
            idx = int(text) - 1
            if 0 <= idx < len(opts):
                selected = idx
                answer = opts[idx]
        self.dismiss({"response": QuestionResponse(answer=answer, selected_index=selected)})


class ModelScreen(ModalScreen[dict | None]):
    """Native ``/model`` picker: filter, browse by provider, choose a model.

    Rows come from :mod:`novacode_cli.config.model_catalog`, grouped under a
    header per provider that also carries that provider's credential indicator.
    Picking a model whose provider has no usable credential does not fail at
    construction time — it dismisses with ``{"provider": …, "needs_auth": True}``
    so the app can route the user into ``/auth`` for that provider.

    Two of the providers are speech rather than chat: Deepgram (STT) and
    ElevenLabs (TTS). Their entries come from
    :mod:`novacode_cli.audio.providers` and live on their own **Voice** tab.
    Speech is a different axis from chat, so the two never share a list — one list
    put ~20 speech rows below ~260 chat models, which read as "the voice options
    are not there". They carry the same credential indicator, so a voice provider
    with no key routes into ``/auth`` exactly like a chat provider. ``Ctrl+R``
    (curated chat lists only) applies to the Models tab, the only one with a
    curated subset to narrow.

    Loading reads the credential store, the filesystem, ``ollama list`` and (for
    OpenCode Go) the network, so it runs in a worker thread and the list is
    painted when it lands rather than blocking the first frame.
    """

    BINDINGS = [
        ("escape", "cancel", "Cancel"),
        ("ctrl+r", "toggle_curated", "Curated only"),
    ]

    #: Section label for the recently used models pinned at the top.
    _RECENT_LABEL = "Recent"

    #: Section labels for the speech rows, which are a different axis from the
    #: chat models above them.
    _STT_LABEL = "Speech to text"
    _TTS_LABEL = "Text to speech"
    _VISION_LABEL = "Vision side-call"

    #: What the free-text field will do, per axis: a model id for chat, a voice id
    #: or voice name for speech. Kept here so the field's first paint and every
    #: tab switch read from one place.
    _MODEL_PLACEHOLDER = "…then type any model id, or provider:model"
    _VOICE_PLACEHOLDER = "…or type any voice id (uses the highlighted provider)"

    def __init__(
        self,
        current_provider: str | None = None,
        current_model: str | None = None,
        *,
        initial_tab: str = "model",
    ) -> None:
        super().__init__()
        self._current_provider = current_provider
        self._current_model = current_model
        self._curated_only = False
        self._statuses: dict[str, Any] = {}
        self._models: dict[str, list[str]] = {}
        self._recent: list[str] = []
        self._voice_cfg: dict[str, Any] = {}
        self._vision_cfg: dict[str, str] = {}
        #: Which axis the list is showing: ``"model"`` or ``"voice"``. The tabs
        #: drive it; the two never share a list.
        self._tab = "model"
        self._initial_tab = (
            initial_tab if initial_tab in {"model", "voice", "vision", "decision"} else "model"
        )
        #: Option index -> what that row selects. `OptionList.highlighted`
        #: reports an index, so this is the mapping back to a choice.
        self._targets: dict[int, _Pick] = {}
        self._filter = ""
        #: Which role a model pick applies to. ``"main"`` keeps /model's original
        #: meaning, so nothing changes until a role row is used.
        self._role_target = "main"

    def compose(self) -> ComposeResult:
        with Vertical(id="modal-box"):
            yield Static(Text("Switch model", style="bold"), id="modal-title")
            # Chat models and speech models are a different axis each, and the two
            # have nothing to do with one another, so they get a tab each rather
            # than sharing one list: a shared list put ~20 speech rows below 260
            # chat models, which read as "the voice options are not there".
            yield Tabs(
                Tab("Models", id="tab-models"),
                Tab("Voice", id="tab-voice"),
                Tab("Vision", id="tab-vision"),
                Tab("Decisions", id="tab-decisions"),
                id="model-tabs",
            )
            yield DecisionSettings(id="model-decisions")
            yield Input(placeholder="Filter models…", id="model-filter")
            yield Static("", id="modelinfo")
            yield OptionList(id="model-options")
            # Free-type escape hatch: the curated lists cannot name a model the
            # provider has not published yet, and OpenRouter's list is a short
            # hand-picked subset of what it actually serves.
            #
            # The provider is chosen here, explicitly. It used to be whichever
            # provider the highlighted list row belonged to, which meant scrolling
            # ~260 rows to "select" a provider, and a provider with no listed
            # models (nothing to highlight) could not be chosen at all.
            with Horizontal(id="model-custom-row"):
                yield Select([], id="model-provider", prompt="Provider", allow_blank=True)
                yield Input(placeholder=self._MODEL_PLACEHOLDER, id="model")
            yield Static(
                Text(
                    "↑/↓ move · Enter switch · Ctrl+R curated only · Esc cancel",
                    style="dim",
                ),
                id="model-hint",
            )
            with Horizontal(id="modal-buttons"):
                yield Button("Switch", id="switch", variant="success")
                yield Button("Cancel", id="cancel")

    def on_mount(self) -> None:
        animate_modal_screen(self)
        self.query_one("#model-filter", Input).focus()
        if self._initial_tab != "model":
            tab_id = {"model": "tab-models", "voice": "tab-voice"}.get(
                self._initial_tab, f"tab-{self._initial_tab}"
            )
            self.query_one("#model-tabs", Tabs).active = tab_id
        self._load()

    def on_tabs_tab_activated(self, event: Tabs.TabActivated) -> None:
        """Show the axis the selected tab names.

        Also fires once as the tab bar mounts, so the new axis is compared rather
        than assumed: a repaint there would be wasted work (and would repaint the
        list before the loader has anything to put in it).
        """
        tab_id = getattr(getattr(event, "tab", None), "id", "") or ""
        kind = {
            "tab-voice": "voice",
            "tab-vision": "vision",
            "tab-decisions": "decision",
        }.get(tab_id, "model")
        if kind == self._tab:
            return
        self._tab = kind
        decisions = kind == "decision"
        self.query_one("#modal-title", Static).update(
            "Configure vision model" if kind == "vision" else "Switch model"
        )
        self.query_one("#model-decisions", DecisionSettings).display = decisions
        for selector in ("#model-filter", "#modelinfo", "#model-options", "#model-custom-row"):
            self.query_one(selector).display = not decisions
        self.query_one("#switch", Button).label = (
            "Save" if decisions else "Set vision model" if kind == "vision" else "Switch"
        )
        if decisions:
            self.query_one("#model-decisions", DecisionSettings).load()
            self._show_hint("Save to apply · Esc cancel")
            return
        self._show_hint("↑/↓ move · Enter switch · Ctrl+R curated only · Esc cancel")
        self._sync_free_text_placeholder()
        self._repaint()

    def on_decision_settings_saved(self, event: DecisionSettings.Saved) -> None:
        """A decision pick changes its own config, independently of chat roles."""
        event.stop()
        self.dismiss({"kind": "decision", "enabled": event.enabled, "model": event.model})

    def _sync_free_text_placeholder(self) -> None:
        """Point the free-text field at whatever this tab's rows select."""
        field = self.query_one("#model", Input)
        field.placeholder = {
            "voice": self._VOICE_PLACEHOLDER,
            "vision": "…or type a vision model id, or provider:model",
        }.get(self._tab, self._MODEL_PLACEHOLDER)
        # A voice id belongs to the highlighted voice row, so the chat-provider
        # dropdown has nothing to say on that tab.
        try:
            select = self.query_one("#model-provider", Select)
            select.display = self._tab != "voice"
            if self._tab == "vision" and self._vision_cfg.get("provider"):
                select.value = self._vision_cfg["provider"]
            elif self._tab == "model" and self._current_provider:
                select.value = self._current_provider
        except Exception:  # noqa: BLE001 — cosmetic
            pass

    @work(thread=True, exclusive=True)
    def _load(self) -> None:
        """Resolve statuses and model lists off the UI thread, then paint."""
        from novacode_cli.config.model_catalog import get_all_models
        from novacode_cli.config.provider_auth import get_all_auth_statuses

        try:
            statuses = get_all_auth_statuses(include_providers_without_keys=True)
        except Exception:  # noqa: BLE001 — a failed pass must still render a list
            statuses = {}
        try:
            models = get_all_models()
        except Exception:  # noqa: BLE001 — presets still render without discovery
            models = {}
        recent: list[str] = []
        voice_cfg: dict[str, Any] = {}
        vision_cfg: dict[str, str] = {}
        try:
            from novacode_cli.config.nova_config import NovaConfig

            config = NovaConfig()
        except Exception:  # noqa: BLE001 — recents and voice are conveniences
            config = None
        if config is not None:
            # Read separately: one unavailable getter must not discard the
            # other's data, which is how the "Recent" section disappeared.
            with contextlib.suppress(Exception):
                recent = config.get_recent_models()
            with contextlib.suppress(Exception):
                voice_cfg = config.get_voice_config()
            with contextlib.suppress(Exception):
                vision_cfg = config.get_vision_model_config()
        with contextlib.suppress(Exception):
            self.app.call_from_thread(self._apply, statuses, models, recent, voice_cfg, vision_cfg)

    def _apply(
        self,
        statuses: dict[str, Any],
        models: dict[str, list[str]],
        recent: list[str],
        voice_cfg: dict[str, Any] | None = None,
        vision_cfg: dict[str, str] | None = None,
    ) -> None:
        """Record the loaded data and paint the list.

        Args:
            statuses: Credential readiness per provider id.
            models: Model ids per provider id.
            recent: Recently used ``provider:model`` specs, newest first.
            voice_cfg: The saved voice config, used to mark the active voice.
        """
        self._statuses = statuses
        self._models = models
        self._recent = recent
        self._voice_cfg = voice_cfg or {}
        self._vision_cfg = vision_cfg or {}
        self._fill_provider_select()
        self._repaint()

    def _fill_provider_select(self) -> None:
        """Offer every chat provider, whether or not it lists any models."""
        from novacode_cli.config.model_manager import MODEL_PRESETS

        try:
            select = self.query_one("#model-provider", Select)
        except Exception:  # noqa: BLE001 — not mounted (unit tests drive the logic bare)
            return
        options = [(str(preset.get("name") or pid), pid) for pid, preset in MODEL_PRESETS.items()]
        select.set_options(options)
        preferred = (
            self._vision_cfg.get("provider") if self._tab == "vision" else self._current_provider
        )
        if preferred in MODEL_PRESETS:
            select.value = preferred

    def _custom_provider(self) -> str | None:
        """The provider chosen in the dropdown, or None when there is none."""
        try:
            value = self.query_one("#model-provider", Select).value
        except Exception:  # noqa: BLE001
            return None
        return value if isinstance(value, str) and value else None

    @staticmethod
    def _split_spec(typed: str) -> tuple[str | None, str]:
        """``(provider, model)`` for a typed ``provider:model``, else ``(None, typed)``.

        Only a *known* provider counts as a prefix: model ids contain colons of
        their own (``gemma4:31b-cloud``), and those must stay whole.
        """
        from novacode_cli.config.model_manager import MODEL_PRESETS

        head, sep, rest = typed.partition(":")
        if sep and rest.strip() and head.strip().lower() in MODEL_PRESETS:
            return head.strip().lower(), rest.strip()
        return None, typed

    def on_option_list_option_highlighted(self, event: "OptionList.OptionHighlighted") -> None:
        """Keep the provider dropdown on the provider being browsed."""
        if event.option_list.id != "model-options":
            return
        target = self._targets.get(event.option_index)
        if target is None or target.kind not in {"model", "vision"}:
            return
        try:
            select = self.query_one("#model-provider", Select)
            if select.value != target.provider:
                select.value = target.provider
        except Exception:  # noqa: BLE001 — cosmetic
            pass

    def _provider_models(self, provider: str) -> list[str]:
        """Model ids to offer for *provider* under the active subset."""
        from novacode_cli.config.model_manager import MODEL_PRESETS

        if self._curated_only:
            preset = MODEL_PRESETS.get(provider) or {}
            return [str(name) for name in (preset.get("models") or [])]
        return list(self._models.get(provider) or [])

    def _repaint(self) -> None:
        """Rebuild the option list from the loaded data and the current filter.

        Only the active tab's axis is painted: chat models and speech models are
        separate lists, so neither can bury the other.
        """
        from novacode_cli.config.model_manager import MODEL_PRESETS

        if self._tab == "decision":
            return

        option_list = self.query_one("#model-options", OptionList)
        option_list.clear_options()
        self._targets = {}
        needle = self._filter.strip()

        if self._tab == "voice":
            shown = self._add_voice_sections(option_list, needle)
        else:
            shown = self._add_model_sections(option_list, needle, MODEL_PRESETS)

        if not shown:
            option_list.add_option(self._disabled_row(self._empty_message()))
        self._highlight_current(option_list)
        self._update_info()

    def _empty_message(self) -> str:
        """What to say when the active tab has no rows to show."""
        if self._tab == "voice":
            return "No voice options match your filter."
        if self._tab == "vision":
            return "No vision models match your filter."
        return "No models match your filter."

    def _add_role_section(self, option_list: OptionList) -> int:
        """The rows that say, and change, which agent a model pick applies to.

        Rendered as a compact aligned table rather than sentences: the target leads so
        it is findable at a glance, the role names form a column, and provenance is a
        two-word suffix ("via main", "via subagents") instead of repeating a full model
        id or a documentation note on every row. Returns rows added, header included.

        The marker lives in the label rather than in `_pick_row`'s trailing marker,
        because a trailing marker lands at a different column on every row.
        """
        from novacode_cli.config.role_models import describe_roles, role_provenance

        rows = describe_roles(self._current_provider or "", self._current_model or "")
        width = max(len(label) for _role, label, _effective in rows)
        option_list.add_option(
            self._disabled_row("Roles — the next pick applies to the marked row")
        )
        for role, label, effective in rows:
            marker = "▸" if role == self._role_target else " "
            provenance = role_provenance(role)
            # `name` stays the role id (the pick payload and `_is_current` rely on it);
            # only the display carries the marker and the padding.
            shown = f"{marker} {label:<{width}}  {effective}"
            if provenance:
                shown += f"  {provenance}"
            self._add_pick(option_list, _Pick("role", "", role, label=shown))
        return len(rows) + 1

    def _add_model_sections(
        self,
        option_list: OptionList,
        needle: str,
        presets: dict[str, Any],
    ) -> int:
        """Append the recent picks and the chat providers; return the row count.

        Args:
            option_list: List being built.
            needle: Active filter text.
            presets: ``MODEL_PRESETS``, passed in so this stays import-light.
        """
        shown = 0
        seen: set[str] = set()

        # Roles first, because they decide what a model pick *means*. Only on an
        # unfiltered list: while someone is typing a model name, four role rows
        # between them and the matches are just noise.
        if not needle and self._tab == "model":
            shown += self._add_role_section(option_list)

        # Recent picks are a personal signal, so they stay pinned above the
        # providers and are de-duplicated from the sections below. Suppressed
        # while the curated-only subset is active, where recents can name models
        # the subset deliberately excludes.
        if not self._curated_only and self._tab == "model":
            recent = [
                spec
                for spec in self._recent
                if spec.split(":", 1)[0] in presets and _fuzzy_match(spec, needle)
            ]
            if recent:
                option_list.add_option(self._disabled_row(self._RECENT_LABEL))
                for spec in recent:
                    provider, _, model = spec.partition(":")
                    if model and spec not in seen:
                        seen.add(spec)
                        self._add_pick(option_list, _Pick("model", provider, model))
                        shown += 1

        for provider in presets:
            models = [
                model
                for model in self._provider_models(provider)
                if f"{provider}:{model}" not in seen and _fuzzy_match(f"{provider}:{model}", needle)
            ]
            if not models:
                continue
            option_list.add_option(self._header_row(provider))
            for model in models:
                pick_kind = "vision" if self._tab == "vision" else "model"
                self._add_pick(option_list, _Pick(pick_kind, provider, model))
                shown += 1
        return shown

    def _add_voice_sections(self, option_list: OptionList, needle: str) -> int:
        """Append the STT and TTS sections; return how many rows were added.

        Each provider gets its own header carrying the credential indicator, so
        a keyless provider is visible *before* its rows are selected. The section
        label above is what says which axis the block belongs to.
        """
        from novacode_cli.audio.providers import STT_PROVIDERS, TTS_PROVIDERS

        added = 0
        for label, space, registry in (
            (self._STT_LABEL, "stt", STT_PROVIDERS),
            (self._TTS_LABEL, "tts", TTS_PROVIDERS),
        ):
            grouped = [
                (provider, self._voice_picks(space, provider, meta, needle))
                for provider, meta in registry.items()
                if provider != "none"
            ]
            grouped = [(provider, picks) for provider, picks in grouped if picks]
            if not grouped:
                continue
            option_list.add_option(self._disabled_row(label))
            for provider, picks in grouped:
                option_list.add_option(self._header_row(provider))
                for pick in picks:
                    self._add_pick(option_list, pick)
                    added += 1
        return added

    def _voice_picks(
        self,
        space: str,
        provider: str,
        meta: dict[str, Any],
        needle: str,
    ) -> list[_Pick]:
        """Build the selectable rows for one voice provider.

        Args:
            space: ``"stt"`` or ``"tts"``.
            provider: Voice provider id.
            meta: That provider's entry in the audio registry.
            needle: Active filter text.

        Returns:
            The rows to show, in registry order.
        """
        field = str(meta.get("option_field") or "model")
        labels = meta.get("option_labels") or {}
        picks: list[_Pick] = []
        for name in meta.get("options") or []:
            pick = _Pick(
                "voice",
                provider,
                str(name),
                space=space,
                field=field,
                label=str(labels.get(name, "")),
            )
            picks.append(pick)
        if needle:
            # Match the provider name too, so "eleven" finds the section without
            # the user knowing a voice id. The axis words are here because these
            # sections are painted after every chat model (263 of them on a full
            # list), so "voice"/"speech"/"stt"/"tts" is how the rows are reached
            # without scrolling a few hundred lines to the bottom.
            registry_name = str(meta.get("name") or "")
            keywords = f"{space} voice speech"
            picks = [
                pick
                for pick in picks
                if _fuzzy_match(f"{pick.spec} {pick.display} {registry_name} {keywords}", needle)
            ]
        return picks

    def _add_pick(self, option_list: OptionList, pick: _Pick) -> None:
        """Append a selectable row and record what it selects."""
        option_list.add_option(self._pick_row(pick))
        # Index is what `OptionList.highlighted` reports, so the mapping back to
        # a choice has to be keyed on the option's position.
        self._targets[option_list.option_count - 1] = pick

    def _header_row(self, provider: str) -> Option:
        """Build a provider header row, carrying its credential indicator."""
        from novacode_cli.audio.providers import STT_PROVIDERS, TTS_PROVIDERS
        from novacode_cli.config.model_manager import MODEL_PRESETS

        preset = MODEL_PRESETS.get(provider)
        if preset is None:
            # A voice provider has no chat preset, so its display name comes from
            # the audio registry instead of the raw id.
            meta = STT_PROVIDERS.get(provider) or TTS_PROVIDERS.get(provider) or {}
            name = str(meta.get("name") or provider)
        else:
            name = str(preset.get("name") or provider)
        text = Text(name, style="bold")
        status = self._statuses.get(provider)
        indicator = format_auth_indicator(status) if status is not None else ""
        if indicator:
            text.append(f"  {indicator}", style=themed("warning"))
        return Option(text, id=f"{_HEADER_PREFIX}{provider}", disabled=True)

    @staticmethod
    def _disabled_row(label: str) -> Option:
        """Build a non-selectable row (section label, empty state)."""
        return Option(Text(label, style="dim"), id=f"{_HEADER_PREFIX}{label}", disabled=True)

    def _pick_row(self, pick: _Pick) -> Option:
        """Build a selectable row, marking the model or voice in use.

        When a label differs from the stored value (an ElevenLabs voice id, a
        Piper voice), the label leads and the value is shown dimmed beside it —
        the value is what gets saved, so it has to stay visible.
        """
        current = self._is_current(pick)
        text = Text(pick.display, style="italic" if current else "")
        if pick.kind != "role" and pick.label and pick.name not in pick.label:
            # Show the stored value when the label does not already contain it
            # (an ElevenLabs voice id would otherwise be invisible).
            text.append(f"  {pick.name}", style="dim")
        if current and pick.kind != "role":
            # A role row already carries a leading marker, so it needs no trailing one;
            # its italic styling is what marks it as the target.
            text.append("  (current)", style="dim")
        return Option(text, id=pick.spec)

    def _is_current(self, pick: _Pick) -> bool:
        """Whether this row is the model, the voice, or the targeted role."""
        if pick.kind == "model":
            return self._is_current_model(pick)
        if pick.kind == "vision":
            return pick.provider == self._vision_cfg.get(
                "provider"
            ) and pick.name == self._vision_cfg.get("model")
        if pick.kind == "role":
            return pick.name == self._role_target
        return self._is_current_voice(pick)

    def _is_current_model(self, pick: _Pick) -> bool:
        """Whether this row is the chat model the session is running on."""
        return pick.provider == self._current_provider and pick.name == self._current_model

    def _is_current_voice(self, pick: _Pick) -> bool:
        """Whether this row is the configured voice for its axis."""
        if not self._voice_cfg:
            return False
        space = pick.space
        if pick.provider != self._voice_cfg.get(f"{space}_provider"):
            return False
        written = self._voice_field_value(pick.provider, pick.field)
        if written is None:
            # The legacy flat keys are the default for whisper and piper.
            written = self._voice_cfg.get("stt_model" if space == "stt" else "tts_voice")
        return pick.name == written

    def _voice_field_value(self, provider: str, field: str) -> str | None:
        """The configured value of *field* for *provider*, or ``None``."""
        providers = self._voice_cfg.get("providers")
        if not isinstance(providers, dict):
            return None
        entry = providers.get(provider)
        if not isinstance(entry, dict):
            return None
        value = entry.get(field)
        return value if isinstance(value, str) and value else None

    def _highlight_current(self, option_list: OptionList) -> None:
        """Put the cursor on the item in use, else the active provider's rows.

        Which "in use" is meant is the active tab's business: the model on the
        Models tab, the configured voice on the Voice tab, and only one of the two
        is ever in the list, so the steps below simply fall through to the other.
        The remaining step exists because the reason the picker reopened is not
        always a current model — after `/auth` it holds a *provider* to act on,
        and landing on an unrelated provider's first row would look like the
        dialog ignored the choice that brought the user here.
        """
        current = next(
            (
                position
                for position, pick in self._targets.items()
                if pick.kind in {"model", "vision"} and self._is_current(pick)
            ),
            None,
        )
        if current is None:
            current = next(
                (
                    position
                    for position, pick in self._targets.items()
                    if pick.provider
                    == (
                        self._vision_cfg.get("provider")
                        if self._tab == "vision"
                        else self._current_provider
                    )
                ),
                None,
            )
        if current is None:
            current = next(
                (
                    position
                    for position, pick in self._targets.items()
                    if pick.kind == "voice" and self._is_current_voice(pick)
                ),
                None,
            )
        if current is None:
            current = next(iter(self._targets), None)
        if current is not None:
            option_list.highlighted = current
            option_list.scroll_to_highlight()

    def _info_text(self) -> Text:
        """Compose the line above the list: active counts, subset, filter.

        Separate from the widget update so what it says is assertable without
        reaching into Textual's rendering internals.
        """
        picks = list(self._targets.values())
        info = Text()
        if self._tab == "voice":
            voices = [pick for pick in picks if pick.kind == "voice"]
            info.append(
                f"{len(voices)} voice option(s) from "
                f"{len({pick.provider for pick in voices})} provider(s)",
                style="dim",
            )
        elif self._tab == "vision":
            models = [pick for pick in picks if pick.kind == "vision"]
            info.append(
                f"{len(models)} vision model(s) from "
                f"{len({pick.provider for pick in models})} provider(s)",
                style="dim",
            )
            info.append(
                "  ·  called only when the main model requests image inspection",
                style="dim",
            )
        else:
            models = [pick for pick in picks if pick.kind == "model"]
            info.append(
                f"{len(models)} model(s) from "
                f"{len({pick.provider for pick in models})} provider(s)",
                style="dim",
            )
            # Curated/named lists are a chat-only concern: the voice registry has
            # one list per provider, so the toggle has nothing to narrow there.
            if self._curated_only:
                info.append("  ·  curated lists only (Ctrl+R for all)", style=themed("warning"))
        if self._filter.strip():
            info.append(f"  ·  filtered by “{self._filter.strip()}”", style="dim")
        return info

    def _update_info(self) -> None:
        """Refresh the line above the list with the active count/subset."""
        self.query_one("#modelinfo", Static).update(self._info_text())

    def _highlighted_target(self) -> _Pick | None:
        """Return the highlighted row's selection, if selectable."""
        option_list = self.query_one("#model-options", OptionList)
        index = option_list.highlighted
        if index is None:
            return None
        return self._targets.get(index)

    def _show_hint(self, message: str, *, error: bool = False) -> None:
        """Write a message into the footer, replacing the key hints."""
        self.query_one("#model-hint", Static).update(Text(message, style=themed("error") if error else "dim"))

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "model-filter":
            self._filter = event.value
            self._repaint()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        # Enter in either the filter or the free-text field applies the choice,
        # so a user is never blocked when the buttons are scrolled off a short
        # terminal.
        event.stop()
        self._submit()

    def on_option_list_option_selected(self, event: "OptionList.OptionSelected") -> None:
        if event.option_list.id != "model-options":
            return
        target = self._targets.get(event.option_index)
        if target is not None:
            self._choose(target)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "cancel":
            self.dismiss(None)
            return
        self._submit()

    def action_toggle_curated(self) -> None:
        """Switch between the curated lists and everything discovered."""
        self._curated_only = not self._curated_only
        self._repaint()

    def action_cancel(self) -> None:
        self.dismiss(None)

    def _submit(self) -> None:
        """Resolve the highlighted row or the typed value and apply it."""
        if self._tab == "decision":
            self.query_one("#model-decisions", DecisionSettings).save()
            return
        typed = self.query_one("#model", Input).value.strip()
        target = self._highlighted_target()

        if typed:
            if target is not None and target.kind in {"voice", "vision"}:
                # The free-text field follows whichever non-main axis is active.
                self._choose(replace(target, name=typed, label=""))
                return
            # In order: a provider typed with the model, the dropdown, then the
            # highlighted row and the current model as before.
            spec_provider, model_id = self._split_spec(typed)
            provider = (
                spec_provider
                or self._custom_provider()
                or (target.provider if target else None)
                or self._current_provider
            )
            if provider is None:
                self._show_hint("Choose a provider in the dropdown, then retry.", error=True)
                return
            kind = "vision" if self._tab == "vision" else "model"
            self._choose(_Pick(kind, provider, model_id))
            return

        if target is None:
            self._show_hint("Nothing selected — pick a model or type one.", error=True)
            return
        self._choose(target)

    def _choose(self, pick: _Pick) -> None:
        """Dismiss with the choice, or with a request to authenticate it.

        A provider whose credential is missing is not an error to swallow: the
        switch would fail at model construction with an SDK-level message. The
        app turns ``needs_auth`` into a trip through ``/auth`` for this provider.
        """
        if pick.kind == "role":
            # Retarget rather than close: the user's next action is picking the
            # model for this role, and closing would lose that intent. The title
            # carries the confirmation, because a marker moving down a list is too
            # quiet to be sure the pick was understood.
            from novacode_cli.config.role_models import ROLE_LABELS

            self._role_target = pick.name
            label = ROLE_LABELS.get(pick.name, pick.name)
            try:
                self.query_one("#modal-title", Static).update(
                    f"Switch model  \u2014  aiming at {label}"
                )
            except Exception:  # noqa: BLE001 — title is cosmetic, never block the retarget
                pass
            self._repaint()
            return
        status = self._statuses.get(pick.provider)
        if status is not None and not status.is_usable:
            self.dismiss({"provider": pick.provider, "needs_auth": True, "kind": pick.kind})
            return
        payload: dict[str, str] = {
            "kind": pick.kind,
            "provider": pick.provider,
            "model": pick.name,
        }
        if pick.kind == "voice":
            payload["space"] = pick.space
            payload["field"] = pick.field
        # Always present, so the app never guesses. "main" means hot-swap the live
        # agent, exactly as /model has always done.
        payload["role"] = self._role_target
        self.dismiss(payload)


class SessionsScreen(ModalScreen[None]):
    """List and delete saved sessions (resume is via ``nova --continue <id>``).

    Space ticks sessions; Delete removes every ticked one at once, or the
    highlighted one when nothing is ticked."""

    BINDINGS = [("escape", "close", "Close")]

    def __init__(self, session_manager, current_id: str | None) -> None:
        super().__init__()
        self._sm = session_manager
        self._current = current_id
        self._sessions: list = []

    def compose(self) -> ComposeResult:
        with Vertical(id="modal-box"):
            yield Static(Text("Saved sessions", style="bold"), id="modal-title")
            yield SelectionList[str](id="sessions")
            yield Static("", id="sessions-hint")
            with Horizontal(id="modal-buttons"):
                yield Button("Select all", id="select-all")
                yield Button("Delete", id="delete", variant="error")
                yield Button("Close", id="close")

    def on_mount(self) -> None:
        self._reload()

    def _reload(self) -> None:
        from pathlib import Path

        from novacode_cli.session.session_restore import format_session_age

        self._sessions = self._sm.list_sessions(limit=20)
        ol = self.query_one("#sessions", SelectionList)
        ol.clear_options()
        hint = self.query_one("#sessions-hint", Static)
        if not self._sessions:
            hint.update(Text("No saved sessions.", style="dim"))
            return
        for meta in self._sessions:
            age = format_session_age(meta.last_active)
            project = Path(meta.project_root).name if meta.project_root else "no project"
            model = meta.model_name or "unknown"
            # Legacy sessions (no recorded provider) cannot have their model
            # rebuilt on resume — mark them so the label never promises a restore.
            if meta.model_name and not getattr(meta, "model_provider", None):
                model = f"{model} (not restored)"
            marker = " ← current" if meta.session_id == self._current else ""
            ol.add_option(
                (
                    f"{meta.session_id[:8]}{marker}  ·  {project} ({model})  ·  "
                    f"{meta.message_count} msgs  ·  {age}",
                    meta.session_id,
                )
            )
        hint.update(
            Text(
                "Space ticks sessions to delete together · Resume:  nova --continue <id>",
                style="dim",
            )
        )

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "close":
            self.dismiss(None)
        elif event.button.id == "select-all":
            ol = self.query_one("#sessions", SelectionList)
            # Toggle: a second press clears, so one button covers both directions.
            if len(ol.selected) == ol.option_count:
                ol.deselect_all()
            else:
                ol.select_all()
        elif event.button.id == "delete":
            self._delete_selected()

    @work
    async def _delete_selected(self) -> None:
        ol = self.query_one("#sessions", SelectionList)
        ids = list(ol.selected)
        if not ids:
            idx = ol.highlighted
            if idx is None or not (0 <= idx < len(self._sessions)):
                return
            ids = [self._sessions[idx].session_id]
        label = f"session {ids[0][:8]}" if len(ids) == 1 else f"{len(ids)} sessions"
        ok = await self.app.push_screen_wait(
            ConfirmModal(f"Delete {label}?", Text("This cannot be undone."))
        )
        if not ok:
            return
        failed = 0
        for sid in ids:
            try:
                # Removes the session's Docker container: a blocking daemon call.
                if not await asyncio.to_thread(self._sm.delete_session, sid):
                    failed += 1
            except Exception:  # noqa: BLE001
                failed += 1
        if failed:
            self.notify(
                f"{failed} of {len(ids)} sessions could not be deleted.", severity="warning"
            )
        self._reload()

    def action_close(self) -> None:
        self.dismiss(None)


class McpScreen(ModalScreen[None]):
    """Browse configured MCP servers and install presets.

    Shows configured servers with active/inactive status, the full catalog of
    available presets, and lets users install presets (collecting API keys
    when needed) or remove configured servers — all in the TUI."""

    BINDINGS = [("escape", "close", "Close")]
    DEFAULT_CSS = """
    McpScreen #modal-box { width: 90%; max-width: 110; height: 90%; }
    McpScreen #mcp-content { height: 1fr; min-height: 3; }
    /* Seven buttons need ~125 columns in one row, so Close fell off the box
       on most terminals. Two rows of four always fit; narrow terminals keep
       the shared two-column grid (.narrow wins on specificity). */
    McpScreen #modal-buttons {
        layout: grid; grid-size: 4; grid-columns: 1fr 1fr 1fr 1fr; grid-gutter: 0 1;
    }
    McpScreen #modal-buttons Button { width: 1fr; margin: 0; }
    """

    def __init__(self) -> None:
        super().__init__()
        self._config_names: list[str] = []
        self._preset_ids: list[str] = []
        self._presets: dict[str, dict] = {}

    def compose(self) -> ComposeResult:
        with Vertical(id="modal-box"):
            yield Static(Text("MCP Management", style="bold"), id="modal-title")
            with VerticalScroll(id="mcp-content"):
                yield Static(Text("Configured Servers:", style=themed("bold primary")), id="mcp-section")
                yield OptionList(id="mcp-configured")
                yield Static(Text("Available Presets:", style=themed("bold warning")), id="preset-section")
                yield OptionList(id="mcp-presets")
                yield Static("", id="mcp-hint")
            with Horizontal(id="modal-buttons"):
                yield Button("Install", id="install", variant="primary")
                yield Button("Add Custom", id="add-custom")
                yield Button(
                    "Sign in", id="authenticate", tooltip="Sign in to a remote server (browser)"
                )
                yield Button("Tools", id="select-tools")
                yield Button("Retry", id="retry")
                yield Button("Toggle", id="toggle-enable")
                yield Button("Remove", id="remove", variant="error")
                yield Button("Close", id="close")

    def on_mount(self) -> None:
        self._reload()
        # Discover live MCP servers OFF the UI thread (it can connect to stdio
        # servers and block/hang). Repaint active status when it finishes.
        try:
            from novacode_cli.mcp import get_shared_mcp_middleware

            if not get_shared_mcp_middleware()._tools_discovered:
                self._discover_then_refresh()
        except Exception:  # noqa: BLE001
            pass

    @work
    async def _discover_then_refresh(self) -> None:
        """Join the startup discovery without starting duplicate connections."""
        import asyncio

        from novacode_cli.mcp import get_shared_mcp_middleware

        try:
            await asyncio.shield(get_shared_mcp_middleware().start_background_discovery())
        except Exception as exc:
            self.notify(f"MCP setup failed ({type(exc).__name__}).", severity="warning")
        if self.is_mounted:
            self._reload()

    @work
    async def _retry_highlighted(self) -> None:
        index = self.query_one("#mcp-configured", OptionList).highlighted
        if index is None or not 0 <= index < len(self._config_names):
            return
        name = self._config_names[index]
        from novacode_cli.mcp import get_shared_mcp_middleware
        from novacode_cli.mcp.config import MCPConfig

        config = MCPConfig().get_server(name)
        if config is None or config.disabled:
            self.notify("Activate the server before retrying.", severity="warning")
            return
        button = self.query_one("#retry", Button)
        if button.disabled:
            return
        button.disabled = True
        app = self.app
        app.notify(f"Connecting to MCP {name}…")
        try:
            success = await get_shared_mcp_middleware().retry_server(name)
            app.notify(
                f"MCP {name}: connected."
                if success
                else f"MCP {name}: connection failed. You can retry again.",
                severity="information" if success else "warning",
            )
        except Exception as exc:
            app.notify(f"MCP {name}: retry failed ({type(exc).__name__}).", severity="warning")
        finally:
            if self.is_mounted and self.is_attached:
                button.disabled = False
                self._reload()

    def _reload(self) -> None:
        """Refresh both configured servers and presets lists (non-blocking)."""
        try:
            configured = self.query_one("#mcp-configured", OptionList)
            presets_list = self.query_one("#mcp-presets", OptionList)
        except NoMatches:
            # The screen was dismissed while an async worker awaited —
            # `is_mounted` can still read True during teardown, but the DOM is
            # already gone. There is nothing left to refresh.
            return
        configured.clear_options()
        self._config_names = []
        try:
            from novacode_cli.mcp.config import MCPConfig

            servers = MCPConfig().list_servers()
        except Exception:  # noqa: BLE001
            servers = {}

        # Active servers from whatever has ALREADY been discovered (no blocking
        # discovery here — _discover_then_refresh fills this in asynchronously).
        active_servers: set[str] = set()
        connection_status = {}
        try:
            from novacode_cli.mcp import get_shared_mcp_middleware

            middleware = get_shared_mcp_middleware()
            connection_status = getattr(middleware, "server_status", {})
            active_servers.update(
                name for name, status in connection_status.items() if status == "ready"
            )
            for tool_meta in middleware._tools_cache:
                sn = tool_meta.get("server")
                if sn and connection_status.get(sn) not in {"failed", "connecting"}:
                    active_servers.add(sn)
        except Exception:  # noqa: BLE001
            pass

        if servers:
            for name, sc in servers.items():
                self._config_names.append(name)
                is_disabled = getattr(sc, "disabled", False)
                is_active = name in active_servers and not is_disabled
                transport = getattr(sc, "transport", "?")
                loc = getattr(sc, "url", None) or getattr(sc, "command", None) or ""
                if is_disabled:
                    status_mark = "\u25cb"
                    status_style = themed("error")
                    label = Text.assemble(
                        (f"{status_mark}  {name} (disabled)  \u00b7  ", status_style),
                        (f"{transport}  \u00b7  {loc}", "dim strike"),
                    )
                else:
                    status_mark = "\u25cf" if is_active else "\u25cb"
                    status_style = themed("success") if is_active else themed("muted")
                    label = Text.assemble(
                        (f"{status_mark}  {name}  \u00b7  ", status_style),
                        (f"{transport}  \u00b7  {loc}", "dim"),
                    )
                if not is_disabled and name in connection_status:
                    label.append(f"  · {connection_status[name]}", style=themed("warning"))
                if sc.oauth:
                    label.append("  · OAuth", style=themed("primary"))
                if sc.tools is not None:
                    label.append(f"  · {len(sc.tools)} tools", style=themed("warning"))
                configured.add_option(Option(label))

            # Show active tool count
            active_section = self.query_one("#mcp-section", Static)
            active_count = sum(
                1
                for n in active_servers
                if n in self._config_names and not getattr(servers[n], "disabled", False)
            )
            disabled_count = sum(
                1 for n in self._config_names if getattr(servers[n], "disabled", False)
            )
            inactive_count = len(self._config_names) - active_count - disabled_count

            counts_str = []
            if active_count:
                counts_str.append(f"{active_count} active")
            if inactive_count:
                counts_str.append(f"{inactive_count} inactive")
            if disabled_count:
                counts_str.append(f"{disabled_count} disabled")

            counts_text = f" ({', '.join(counts_str)})" if counts_str else ""
            active_section.update(
                Text(
                    f"Configured Servers: {len(self._config_names)} total" + counts_text,
                    style=themed("bold primary"),
                )
            )
        else:
            configured.add_option(Option("(no MCP servers configured)"))
            self.query_one("#mcp-section", Static).update(
                Text("Configured Servers: (none)", style=themed("bold primary"))
            )

        # Update toggle button dynamically based on reload
        self._update_toggle_button(configured.highlighted)

        # Available presets
        presets_list.clear_options()
        self._preset_ids = []
        self._presets = {}
        try:
            from novacode_cli.mcp.presets import list_presets

            self._presets = list_presets()
        except Exception:  # noqa: BLE001
            pass

        for pid, preset in self._presets.items():
            self._preset_ids.append(pid)
            already_configured = pid in self._config_names
            marker = "[\u2713]" if already_configured else "[ ]"
            needs_key = "◇" if preset.get("setup_key") else ""
            label = Text.assemble(
                (f"{marker}  {pid}  ", themed("bold warning")),
                (f"{preset['name']}", ""),
                (f"  {needs_key}", "dim") if needs_key else ("", ""),
                (f"\n     {preset['description']}", "dim"),
            )
            presets_list.add_option(Option(label))

        hint = self.query_one("#mcp-hint", Static)
        hint.update(
            Text(
                f"{len(self._presets)} presets \u00b7 "
                "◇ = needs API key \u00b7 [\u2713] = already configured \u00b7 "
                "Tools picks which of a server's tools Nova may use",
                style="dim",
            )
        )

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "close":
            self.dismiss(None)
        elif event.button.id == "remove":
            self._remove_highlighted()
        elif event.button.id == "install":
            self._install_highlighted()
        elif event.button.id == "add-custom":
            self._add_custom()
        elif event.button.id == "authenticate":
            self._authenticate_highlighted()
        elif event.button.id == "select-tools":
            self._select_tools_highlighted()
        elif event.button.id == "retry":
            self._retry_highlighted()
        elif event.button.id == "toggle-enable":
            self._toggle_highlighted()

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        if event.option_list.id == "mcp-configured":
            self._update_toggle_button(event.option_index)

    def _update_toggle_button(self, idx: int | None) -> None:
        try:
            btn = self.query_one("#toggle-enable", Button)
            if idx is None or not (0 <= idx < len(self._config_names)):
                btn.label = "Toggle"
                btn.disabled = True
                self.query_one("#authenticate", Button).disabled = True
                self.query_one("#select-tools", Button).disabled = True
                return

            btn.disabled = False
            self.query_one("#select-tools", Button).disabled = False
            name = self._config_names[idx]
            from novacode_cli.mcp.config import MCPConfig

            sc = MCPConfig().get_server(name)
            self.query_one("#authenticate", Button).disabled = sc is None or sc.transport != "http"
            if sc and getattr(sc, "disabled", False):
                btn.label = "Activate"
            else:
                btn.label = "Deactivate"
        except Exception:
            pass

    @work
    async def _authenticate_highlighted(self) -> None:
        """Complete remote MCP OAuth in the browser, then reload its tools."""
        index = self.query_one("#mcp-configured", OptionList).highlighted
        if index is None or not 0 <= index < len(self._config_names):
            return
        name = self._config_names[index]
        from novacode_cli.mcp.auth import registration_refused_hint
        from novacode_cli.mcp.client import check_server_connection
        from novacode_cli.mcp.config import MCPConfig

        manager = MCPConfig()
        config = manager.get_server(name)
        if config is None or config.transport != "http":
            return
        button = self.query_one("#authenticate", Button)
        button.disabled = True
        self.query_one("#mcp-hint", Static).update(
            Text("Opening browser. Follow the sign-in prompt, then return to Nova…", style=themed("primary"))
        )
        status = Text(
            "Authentication failed. Check the server URL and browser sign-in.", style=themed("error")
        )
        try:
            candidate = config.model_copy(update={"oauth": True})
            connected, detail = await check_server_connection(name, candidate)
            if not connected:
                # Only this known case is spelled out; raw OAuth errors can hold
                # callback codes, so anything else keeps the generic message.
                if "Registration failed: 403" in detail:
                    status = Text(registration_refused_hint(name, config.url or ""), style=themed("error"))
                raise RuntimeError("MCP OAuth sign-in or connection failed")
            await manager.add_server_async(name, candidate)
            status = Text(f"{name} authenticated. Tokens refresh automatically.", style=themed("success"))
            if hasattr(self.app, "session_state") and hasattr(
                self.app.session_state, "reload_mcp_servers"
            ):
                try:
                    (
                        self.app.agent,
                        self.app.backend,
                    ) = await self.app.session_state.reload_mcp_servers()
                except Exception:  # noqa: BLE001 - sign-in succeeded; reload can retry next session
                    status = Text(
                        f"{name} authenticated. Restart the session to load its tools.",
                        style=themed("warning"),
                    )
        except Exception:  # noqa: BLE001 - OAuth errors may contain secrets or callback codes
            pass
        finally:
            if not (self.is_mounted and self.is_attached):
                return
            self._reload()
            self.query_one("#mcp-hint", Static).update(status)
            button.disabled = False

    @work
    async def _select_tools_highlighted(self) -> None:
        """Pick which of the highlighted server's tools Nova may use."""
        index = self.query_one("#mcp-configured", OptionList).highlighted
        if index is None or not 0 <= index < len(self._config_names):
            return
        name = self._config_names[index]
        from novacode_cli.mcp.config import MCPConfig
        from novacode_cli.mcp.middleware import list_server_tools
        from novacode_cli.tui.mcp_tools_screen import McpToolsScreen

        manager = MCPConfig()
        config = manager.get_server(name)
        if config is None:
            return
        hint = self.query_one("#mcp-hint", Static)
        hint.update(Text(f"Loading {name}'s tools…", style=themed("primary")))
        try:
            tools = await list_server_tools(name, config)
        except Exception:  # noqa: BLE001 - a server that cannot be reached is reported, not raised
            if self.is_mounted and self.is_attached:
                hint.update(
                    Text(f"Could not list {name}'s tools. Is the server reachable?", style=themed("error"))
                )
            return
        if not tools:
            if self.is_mounted and self.is_attached:
                hint.update(Text(f"{name} offers no tools.", style=themed("warning")))
            return
        chosen = await self.app.push_screen_wait(McpToolsScreen(name, tools, config.tools))
        if chosen is None:
            self._reload()
            return
        # Everything selected means no allowlist, so tools the server adds later appear too.
        allowed = None if len(chosen) == len(tools) else chosen
        await manager.add_server_async(name, config.model_copy(update={"tools": allowed}))
        status = Text(
            f"{name}: {'all' if allowed is None else len(allowed)} of {len(tools)} tools enabled.",
            style=themed("success"),
        )
        if hasattr(self.app, "session_state") and hasattr(
            self.app.session_state, "reload_mcp_servers"
        ):
            try:
                self.app.agent, self.app.backend = await self.app.session_state.reload_mcp_servers()
            except Exception:  # noqa: BLE001 - saved; the next session picks it up
                status = Text(f"{name}: saved. Restart the session to apply it.", style=themed("warning"))
        self._reload()
        if self.is_mounted and self.is_attached:
            hint.update(status)

    @work
    async def _toggle_highlighted(self) -> None:
        if not self._config_names:
            return
        ol = self.query_one("#mcp-configured", OptionList)
        idx = ol.highlighted
        if idx is None or not (0 <= idx < len(self._config_names)):
            return
        name = self._config_names[idx]
        try:
            from novacode_cli.mcp.config import MCPConfig

            config_mgr = MCPConfig()
            sc = config_mgr.get_server(name)
            if sc:
                sc.disabled = not getattr(sc, "disabled", False)
                await config_mgr.add_server_async(name, sc)

                # Show status message
                state_str = "deactivated" if sc.disabled else "activated"
                self.app._log(
                    Text(
                        f"\u2713 MCP '{name}' {state_str}!",
                        style=themed("success"),
                    )
                )
                if hasattr(self.app, "session_state") and hasattr(
                    self.app.session_state, "reload_mcp_servers"
                ):
                    new_agent, new_backend = await self.app.session_state.reload_mcp_servers()
                    self.app.agent = new_agent
                    self.app.backend = new_backend
        except Exception as ex:  # noqa: BLE001
            self.app._log(Text(f"Toggle failed: {ex}", style=themed("error")))
        self._reload()

    @work
    async def _remove_highlighted(self) -> None:
        if not self._config_names:
            return
        ol = self.query_one("#mcp-configured", OptionList)
        idx = ol.highlighted
        if idx is None or not (0 <= idx < len(self._config_names)):
            return
        name = self._config_names[idx]
        ok = await self.app.push_screen_wait(
            ConfirmModal(
                f"Remove MCP server '{name}'?",
                Text("This edits ~/.nova/mcp.json."),
            )
        )
        if ok:
            try:
                from novacode_cli.mcp.config import MCPConfig

                MCPConfig().remove_server(name)
                self.app._log(
                    Text(
                        f"\u2713 MCP '{name}' removed!",
                        style=themed("success"),
                    )
                )
                if hasattr(self.app, "session_state") and hasattr(
                    self.app.session_state, "reload_mcp_servers"
                ):
                    new_agent, new_backend = await self.app.session_state.reload_mcp_servers()
                    self.app.agent = new_agent
                    self.app.backend = new_backend
            except Exception as ex:  # noqa: BLE001
                self.app._log(Text(f"Remove failed: {ex}", style=themed("error")))
            self._reload()

    @work
    async def _install_highlighted(self) -> None:
        """Install the highlighted preset, collecting API keys when needed."""
        ol = self.query_one("#mcp-presets", OptionList)
        idx = ol.highlighted
        if idx is None or not (0 <= idx < len(self._preset_ids)):
            return
        preset_id = self._preset_ids[idx]
        preset = self._presets.get(preset_id)
        if preset is None:
            return

        # Already configured?
        if preset_id in self._config_names:
            ok = await self.app.push_screen_wait(
                ConfirmModal(
                    f"'{preset['name']}' is already configured.",
                    Text("Re-install with new configuration?"),
                )
            )
            if not ok:
                return

        # Collect API keys / user inputs
        user_inputs: dict[str, str] = {}
        if preset.get("setup_key"):
            result = await self.app.push_screen_wait(McpInstallModal(preset, preset_id))
            if result is None:  # cancelled
                return
            user_inputs = result

        # Create and save config
        try:
            from novacode_cli.mcp.config import MCPConfig
            from novacode_cli.mcp.presets import create_config_from_preset

            config = create_config_from_preset(preset_id, user_inputs)
            if config:
                MCPConfig().add_server(preset_id, config)
                self.app._log(
                    Text(
                        f"\u2713 MCP preset '{preset['name']}' installed!",
                        style=themed("success"),
                    )
                )
                if hasattr(self.app, "session_state") and hasattr(
                    self.app.session_state, "reload_mcp_servers"
                ):
                    new_agent, new_backend = await self.app.session_state.reload_mcp_servers()
                    self.app.agent = new_agent
                    self.app.backend = new_backend
        except Exception as ex:  # noqa: BLE001
            self.app._log(Text(f"Install failed: {ex}", style=themed("error")))
        self._reload()

    @work
    async def _add_custom(self) -> None:
        """Show a two-step modal for adding a custom MCP server."""
        result = await self.app.push_screen_wait(McpCustomModal())
        if result is not None:
            try:
                from novacode_cli.mcp.config import MCPConfig, MCPServerConfig

                name = result["name"]
                if result["transport"] == "http":
                    from novacode_cli.mcp.auth import store_header

                    secret_headers = {}
                    if result.get("header_name"):
                        secret_headers[result["header_name"]] = store_header(result["header_value"])
                    config = MCPServerConfig(
                        transport="http",
                        url=result["url"],
                        header_secrets=secret_headers,
                        description=result.get("description") or None,
                    )
                else:
                    config = MCPServerConfig(
                        transport="stdio",
                        command=result["command"],
                        args=result.get("args") or [],
                        env=result.get("env") or {},
                        description=result.get("description") or None,
                    )
                MCPConfig().add_server(name, config)
                self.app._log(
                    Text(
                        f"\u2713 Custom MCP '{name}' added!",
                        style=themed("success"),
                    )
                )
                if hasattr(self.app, "session_state") and hasattr(
                    self.app.session_state, "reload_mcp_servers"
                ):
                    new_agent, new_backend = await self.app.session_state.reload_mcp_servers()
                    self.app.agent = new_agent
                    self.app.backend = new_backend
            except Exception as ex:  # noqa: BLE001
                self.app._log(Text(f"Add custom MCP failed: {ex}", style=themed("error")))
            self._reload()

    def action_close(self) -> None:
        self.dismiss(None)


class McpInstallModal(ModalScreen[dict | None]):
    """Collect API keys / configuration values for an MCP preset before installing."""

    BINDINGS = [
        ("escape", "cancel", "Cancel"),
    ]

    def __init__(self, preset: dict, preset_id: str) -> None:
        super().__init__()
        self._preset = preset
        self._preset_id = preset_id

    def compose(self) -> ComposeResult:
        preset = self._preset
        with Vertical(id="modal-box"):
            yield Static(
                Text(f"Install: {preset['name']}", style=themed("bold warning")),
                id="modal-title",
            )
            yield Static(
                Text(
                    f"{preset.get('description', '')}\nPackage: {preset.get('package', 'N/A')}",
                    style="dim",
                ),
                id="modal-body",
            )
            if preset.get("setup_prompt"):
                yield Static(Text(preset["setup_prompt"], style="bold"), id="mcp-key-label")
                yield Input(placeholder="Enter value\u2026", id="mcp-key-value", password=True)
            yield Static("", id="mcp-hint")
            with Horizontal(id="modal-buttons"):
                yield Button("Install", id="do-install", variant="primary")
                yield Button("Cancel", id="cancel")

    def on_mount(self) -> None:
        if self._preset.get("setup_prompt"):
            self.query_one("#mcp-key-value", Input).focus()
        else:
            self.query_one("#do-install", Button).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "cancel":
            self.dismiss(None)
        elif event.button.id == "do-install":
            self._do_install()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "mcp-key-value":
            self._do_install()

    def _do_install(self) -> None:
        result: dict[str, str] = {}
        key = self._preset.get("setup_key")
        if key:
            try:
                val = self.query_one("#mcp-key-value", Input).value.strip()
            except Exception:  # noqa: BLE001
                val = ""
            if not val:
                return  # don't install without required key
            result[key] = val
        self.dismiss(result)

    def action_cancel(self) -> None:
        self.dismiss(None)


class McpCustomModal(ModalScreen[dict | None]):
    """Two-step modal to add a custom MCP server (name + transport + connection details)."""

    BINDINGS = [
        ("escape", "cancel", "Cancel"),
    ]

    def compose(self) -> ComposeResult:
        with Vertical(id="modal-box"):
            yield Static(Text("Add Custom MCP Server", style="bold"), id="modal-title")
            yield Static(Text("Server name:", style="bold"), id="mcp-name-label")
            yield Input(placeholder="e.g., my-custom-mcp", id="mcp-name")
            yield Static(Text("Transport:", style="bold"), id="mcp-transport-label")
            yield Select(
                [("stdio (local command)", "stdio"), ("HTTP (remote server)", "http")],
                id="mcp-transport",
                value="stdio",
            )
            yield Static(Text("Connection:", style="bold"), id="mcp-conn-label")
            yield Input(
                placeholder="npx -y @scope/package  OR  https://example.com/mcp",
                id="mcp-conn",
            )
            yield Input(placeholder="Description (optional)", id="mcp-desc")
            yield Input(
                placeholder="HTTP header name (optional, e.g. X-API-Key)", id="mcp-header-name"
            )
            yield Input(
                placeholder="HTTP header value (stored securely)",
                id="mcp-header-value",
                password=True,
            )
            yield Static("", id="mcp-custom-hint")
            with Horizontal(id="modal-buttons"):
                yield Button("Add", id="do-add", variant="primary")
                yield Button("Cancel", id="cancel")

    def on_mount(self) -> None:
        animate_modal_screen(self)
        self.query_one("#mcp-name", Input).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "cancel":
            self.dismiss(None)
        elif event.button.id == "do-add":
            self._do_add()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "mcp-name":
            self.query_one("#mcp-conn", Input).focus()
        elif event.input.id == "mcp-conn":
            self._do_add()

    def _do_add(self) -> None:
        hint = self.query_one("#mcp-custom-hint", Static)
        try:
            name = self.query_one("#mcp-name", Input).value.strip()
        except Exception:  # noqa: BLE001
            name = ""
        if not name:
            hint.update(Text("Server name is required", style=themed("error")))
            return
        try:
            transport = self.query_one("#mcp-transport", Select).value
        except Exception:  # noqa: BLE001
            transport = "stdio"
        try:
            conn = self.query_one("#mcp-conn", Input).value.strip()
        except Exception:  # noqa: BLE001
            conn = ""
        if not conn:
            hint.update(Text("Connection string/URL is required", style=themed("error")))
            return
        try:
            desc = self.query_one("#mcp-desc", Input).value.strip()
        except Exception:  # noqa: BLE001
            desc = ""

        if str(transport) == "http":
            result: dict = {"name": name, "transport": "http", "url": conn}
            header_name = self.query_one("#mcp-header-name", Input).value.strip()
            header_value = self.query_one("#mcp-header-value", Input).value.strip()
            if bool(header_name) != bool(header_value):
                hint.update(Text("Enter both a header name and value", style=themed("error")))
                return
            if header_name:
                result["header_name"] = header_name
                result["header_value"] = header_value
        else:
            # stdio: split command into executable + args
            parts = conn.split()
            cmd = parts[0] if parts else conn
            # Validate command locally first to show immediate feedback in modal!
            try:
                from novacode_cli.mcp.config import MCPServerConfig

                MCPServerConfig.check_command(cmd)
            except ValueError as ex:
                hint.update(Text(f"Validation failed: {ex}", style=themed("error")))
                return

            result = {
                "name": name,
                "transport": "stdio",
                "command": cmd,
                "args": parts[1:] if len(parts) > 1 else [],
            }
        if desc:
            result["description"] = desc
        self.dismiss(result)

    def action_cancel(self) -> None:
        self.dismiss(None)


class LangSmithSetupModal(ModalScreen[dict[str, str] | None]):
    """Modal to enter the LangSmith environment and activate tracing."""

    BINDINGS = [
        ("escape", "cancel", "Cancel"),
    ]

    DEFAULT_CSS = """
    LangSmithSetupModal {
        align: center middle;
    }
    LangSmithSetupModal #modal-box {
        max-height: 90%;
    }
    LangSmithSetupModal #modal-buttons {
        height: 3;
    }
    LangSmithSetupModal #langsmith-hint {
        height: auto;
        color: $text-muted;
        margin-bottom: 1;
    }
    LangSmithSetupModal .langsmith-field-label {
        height: auto;
        margin-top: 1;
    }
    """

    def __init__(self, current: dict[str, str] | None = None) -> None:
        """Pre-fill the form with the LangSmith environment already in use."""
        super().__init__()
        self._current = dict(current or {})

    def compose(self) -> ComposeResult:
        """Build the form: tracing flag, endpoint, API key and project."""
        current = self._current
        tracing = (current.get("LANGSMITH_TRACING") or "true").strip().lower()
        if tracing not in ("true", "false"):
            tracing = "true"
        with VerticalScroll(id="modal-box"):
            yield Static(Text("LangSmith tracing", style="bold"), id="modal-title")
            yield Static(
                Text(
                    "Applies to new turns in this session. Project is the trace destination; "
                    "agent ID and environment are optional metadata labels. Leave Workspace ID "
                    "blank unless your LangSmith workspace requires it.",
                    style="dim",
                ),
                id="langsmith-hint",
            )
            yield Static(Text("LANGSMITH_TRACING:", style="bold"), classes="langsmith-field-label")
            yield Select(
                [("true", "true"), ("false", "false")],
                id="langsmith-tracing",
                value=tracing,
            )
            yield Static(Text("LANGSMITH_ENDPOINT:", style="bold"), classes="langsmith-field-label")
            yield Input(
                value=current.get("LANGSMITH_ENDPOINT") or "",
                placeholder="https://api.smith.langchain.com",
                id="langsmith-endpoint",
            )
            yield Static(Text("LANGSMITH_API_KEY:", style="bold"), classes="langsmith-field-label")
            yield Input(
                value=current.get("LANGSMITH_API_KEY") or "",
                placeholder="lsv2_...",
                password=True,
                id="langsmith-api-key",
            )
            yield Static(Text("LANGSMITH_PROJECT:", style="bold"), classes="langsmith-field-label")
            yield Input(
                value=current.get("LANGSMITH_PROJECT") or "",
                placeholder="Nova-Code",
                id="langsmith-project",
            )
            for name, field_id in (
                ("LANGSMITH_WORKSPACE_ID", "langsmith-workspace"),
                ("LANGSMITH_AGENT_ID", "langsmith-agent-id"),
                ("LANGSMITH_AGENT_ENVIRONMENT", "langsmith-agent-environment"),
            ):
                label = f"NOVA_{name}" if name.startswith("LANGSMITH_AGENT_") else name
                yield Static(
                    Text(f"{label} (optional):", style="bold"), classes="langsmith-field-label"
                )
                yield Input(value=current.get(name) or "", id=field_id)
            with Horizontal(id="modal-buttons"):
                yield Button("Save", id="do-save", variant="primary")
                yield Button("Cancel", id="cancel")

    def on_mount(self) -> None:
        """Animate the modal in and put the cursor on the API key."""
        animate_modal_screen(self)
        self.query_one("#langsmith-api-key", Input).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Save on *Save*, dismiss without changes on *Cancel*."""
        if event.button.id == "cancel":
            self.dismiss(None)
        elif event.button.id == "do-save":
            self._save()

    def on_input_submitted(self, _event: Input.Submitted) -> None:
        """Pressing enter in a field saves, like the Save button."""
        self._save()

    def _save(self) -> None:
        """Hand the entered environment back to the caller."""
        hint = self.query_one("#langsmith-hint", Static)
        # A blank selection is falsy, so it falls back to "true".
        tracing = str(self.query_one("#langsmith-tracing", Select).value or "true")
        endpoint = self.query_one("#langsmith-endpoint", Input).value.strip()
        api_key = self.query_one("#langsmith-api-key", Input).value.strip()
        project = self.query_one("#langsmith-project", Input).value.strip()

        if tracing == "true" and not api_key:
            hint.update(
                Text(
                    "An API key is required to enable tracing (LANGSMITH_API_KEY).",
                    style=themed("error"),
                )
            )
            return

        self.dismiss(
            {
                "LANGSMITH_TRACING": tracing,
                "LANGSMITH_ENDPOINT": endpoint,
                "LANGSMITH_API_KEY": api_key,
                "LANGSMITH_PROJECT": project,
                "LANGSMITH_WORKSPACE_ID": self.query_one(
                    "#langsmith-workspace", Input
                ).value.strip(),
                "LANGSMITH_AGENT_ID": self.query_one("#langsmith-agent-id", Input).value.strip(),
                "LANGSMITH_AGENT_ENVIRONMENT": self.query_one(
                    "#langsmith-agent-environment", Input
                ).value.strip(),
            }
        )

    def action_cancel(self) -> None:
        """Escape closes the form without applying anything."""
        self.dismiss(None)


class InfoListScreen(ModalScreen[None]):
    """A simple read-only list modal (used by /skills and /agents)."""

    BINDINGS = [("escape", "close", "Close")]

    def __init__(self, title: str, lines: list[str], hint: str | None = None) -> None:
        super().__init__()
        self._title = title
        self._lines = lines
        self._hint = hint

    def compose(self) -> ComposeResult:
        with Vertical(id="modal-box"):
            yield Static(Text(self._title, style="bold"), id="modal-title")
            yield OptionList(id="infolist")
            if self._hint:
                yield Static(Text(self._hint, style="dim"), id="info-hint")
            with Horizontal(id="modal-buttons"):
                yield Button("Close", id="close")

    def on_mount(self) -> None:
        ol = self.query_one("#infolist", OptionList)
        for line in self._lines:
            ol.add_option(Option(line))

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "close":
            self.dismiss(None)

    def action_close(self) -> None:
        self.dismiss(None)


class PickScreen(ModalScreen[int]):
    """A reusable selection modal: choose one item, returns its index (-1 = cancel)."""

    BINDINGS = [("escape", "cancel", "Cancel")]

    def __init__(self, title: str, options: Sequence[str | Text], hint: str | None = None) -> None:
        super().__init__()
        self._title = title
        self._options = options
        self._hint = hint

    def compose(self) -> ComposeResult:
        with Vertical(id="modal-box"):
            yield Static(Text(self._title, style="bold"), id="modal-title")
            yield OptionList(id="pick-list")
            if self._hint:
                yield Static(Text(self._hint, style="dim"), id="pick-hint")
            with Horizontal(id="modal-buttons"):
                yield Button("Select", id="select", variant="success")
                yield Button("Cancel", id="cancel")

    def on_mount(self) -> None:
        ol = self.query_one("#pick-list", OptionList)
        for line in self._options:
            ol.add_option(Option(line))
        if self._options:
            ol.highlighted = 0
        ol.focus()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(event.option_index)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "cancel":
            self.dismiss(-1)
        elif event.button.id == "select":
            ol = self.query_one("#pick-list", OptionList)
            self.dismiss(ol.highlighted if ol.highlighted is not None else -1)

    def action_cancel(self) -> None:
        self.dismiss(-1)


class ProjectSessionPicker(ModalScreen[dict[str, str] | None]):
    """Pick an approved project folder and enter an optional initial task."""

    BINDINGS = [("escape", "cancel", "Cancel")]

    def __init__(
        self,
        projects: list[tuple[str, str]],
        *,
        task: str = "",
        preferred_folder: str | None = None,
    ) -> None:
        super().__init__()
        self._projects = projects
        self._initial_task = task
        self._preferred_folder = preferred_folder

    def compose(self) -> ComposeResult:
        with Vertical(id="modal-box"):
            yield Static(Text("New session tab", style="bold"), id="modal-title")
            yield Static(
                "Choose an approved project folder and optional first task.", id="modal-hint"
            )
            yield Select(
                [(label, folder) for label, folder in self._projects],
                prompt="Choose a project",
                id="project-folder",
            )
            yield Input(
                value=self._initial_task, placeholder="Initial task (optional)", id="project-task"
            )
            with Horizontal(id="modal-buttons"):
                yield Button("Continue", id="continue", variant="success")
                yield Button("Cancel", id="cancel")

    def on_mount(self) -> None:
        select = self.query_one("#project-folder", Select)
        folders = [folder for _, folder in self._projects]
        if self._preferred_folder in folders:
            select.value = self._preferred_folder
        elif folders:
            select.value = folders[0]
        select.focus()
        animate_modal_screen(self)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "cancel":
            self.dismiss(None)
            return
        if event.button.id != "continue":
            return
        folder = self.query_one("#project-folder", Select).value
        if folder is Select.BLANK:
            return
        task = self.query_one("#project-task", Input).value.strip()
        self.dismiss({"folder": str(folder), "task": task})

    def action_cancel(self) -> None:
        self.dismiss(None)


class PluginsScreen(ModalScreen[None]):
    """Native ``/plugins`` manager: list installed plugins and toggle them.

    Enable/disable writes ``~/.nova/plugins/manifest.json``; the agent reads it
    at build time, so a session restart is needed for changes to take effect.
    """

    BINDINGS = [("escape", "close", "Close")]

    def __init__(self) -> None:
        super().__init__()
        self._plugins: list = []  # list of (name, spec)

    def compose(self) -> ComposeResult:
        with Vertical(id="modal-box"):
            yield Static(Text("Middleware", style="bold"), id="modal-title")
            yield OptionList(id="plugins")
            yield Static("", id="plugins-hint")
            with Horizontal(id="modal-buttons"):
                yield Button("Enable / Disable", id="toggle", variant="success")
                yield Button("Close", id="close")

    def on_mount(self) -> None:
        animate_modal_screen(self)
        self._reload()

    @staticmethod
    def _counts(spec: Any) -> str:
        if not isinstance(spec, dict):
            return ""
        parts = []
        for key, label in (
            ("middleware", "mw"),
            ("tools", "t"),
            ("subagents", "sa"),
            ("commands", "cmd"),
        ):
            n = len(spec.get(key, []) or [])
            if n:
                parts.append(f"{n}{label}")
        return " · ".join(parts)

    def _reload(self) -> None:
        from novacode_cli.plugins.loader import (
            discover_plugins,
            list_enabled_plugins,
        )

        try:
            self._plugins = discover_plugins()
        except Exception:  # noqa: BLE001
            self._plugins = []
        enabled = set(list_enabled_plugins())

        ol = self.query_one("#plugins", OptionList)
        keep = ol.highlighted
        ol.clear_options()
        hint = self.query_one("#plugins-hint", Static)

        if not self._plugins:
            hint.update(
                Text(
                    "No plugins installed.  pip install one (it registers a "
                    "'nova.plugins' entry point), then reopen /plugins.",
                    style="dim",
                )
            )
            return

        for name, spec in self._plugins:
            on = name in enabled
            opt = Text()
            opt.append("● enabled  " if on else "○ disabled ", style=themed("success") if on else "dim")
            opt.append(str(name), style="bold")
            desc = spec.get("description", "") if isinstance(spec, dict) else ""
            if desc:
                opt.append(f"  — {desc}")
            counts = self._counts(spec)
            if counts:
                opt.append(f"   [{counts}]", style="dim")
            ol.add_option(Option(opt))

        if keep is not None and 0 <= keep < len(self._plugins):
            ol.highlighted = keep
        else:
            ol.highlighted = 0
        ol.focus()
        hint.update(
            Text(
                "Enter or Enable/Disable to toggle · restart the session to apply",
                style="dim",
            )
        )

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self._toggle(event.option_index)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "close":
            self.dismiss(None)
        elif event.button.id == "toggle":
            ol = self.query_one("#plugins", OptionList)
            if ol.highlighted is not None:
                self._toggle(ol.highlighted)

    def _toggle(self, idx: int) -> None:
        if not 0 <= idx < len(self._plugins):
            return
        from novacode_cli.plugins.loader import (
            disable_plugin,
            enable_plugin,
            list_enabled_plugins,
        )

        name = self._plugins[idx][0]
        if name in set(list_enabled_plugins()):
            disable_plugin(name)
        else:
            enable_plugin(name)
        self._reload()

    def action_close(self) -> None:
        self.dismiss(None)


class ClaudePluginsScreen(ModalScreen[None]):
    """Installed bundles, marketplace discovery and lifecycle management."""

    BINDINGS: ClassVar = [("escape", "close", "Close")]
    DEFAULT_CSS = """
    ClaudePluginsScreen #modal-box { width: 90; max-width: 96%; height: 90%; }
    ClaudePluginsScreen #cplugins-list { height: 8; min-height: 3; }
    ClaudePluginsScreen #cplugin-detail { height: auto; max-height: 8; overflow-y: auto; }
    ClaudePluginsScreen Horizontal { height: 3; }
    ClaudePluginsScreen Button { min-width: 6; width: 1fr; }
    ClaudePluginsScreen #plugin-source { width: 1fr; }
    """

    def __init__(self) -> None:
        super().__init__()
        self._plugins: list[dict] = []
        self._view = "installed"

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="modal-box"):
            yield Static("Plugins", id="modal-title")
            yield Tabs(
                Tab("Installed", id="installed"),
                Tab("Discover", id="discover"),
                Tab("Marketplaces", id="marketplaces"),
                id="plugin-tabs",
            )
            yield OptionList(id="cplugins-list")
            yield Static("", id="cplugin-detail", classes="preview-box")
            yield Select(
                [
                    ("Install: User", "user"),
                    ("Install: Project", "project"),
                    ("Install: Local", "local"),
                ],
                value="user",
                allow_blank=False,
                id="plugin-scope",
            )
            with Horizontal():
                yield Input(placeholder="Local folder or Git source", id="plugin-source")
                yield Button("Add", id="plugin-add")
            with Horizontal(id="modal-buttons"):
                yield Button("Install", id="plugin-install")
                yield Button("Toggle", id="plugin-toggle")
                yield Button("Update", id="plugin-update")
                yield Button("Remove", id="remove", variant="error")
                yield Button("Close", id="close")
            yield Static(
                "Install trusted sources. /reload-plugins applies changes to this session.",
                id="cplugins-hint",
            )

    def on_mount(self) -> None:
        animate_modal_screen(self)
        self._reload()

    @work(exclusive=True, group="plugin-list")
    async def _reload(self) -> None:
        from novacode_cli.plugins import claude_plugins as cp
        from novacode_cli.plugins import marketplaces as mp

        view = self._view

        def read() -> list[dict]:
            if view == "discover":
                return mp.list_marketplace_plugins()
            if view == "marketplaces":
                return mp.list_marketplaces()
            items = cp.list_plugins()
            for item in items:
                try:
                    item["components"] = cp.plugin_components(item["id"])
                except (OSError, ValueError) as exc:
                    item["components"] = {"diagnostics": [str(exc)]}
            return items

        try:
            items = await asyncio.to_thread(read)
        except (OSError, ValueError, KeyError) as exc:
            self.notify(f"Could not load plugins: {exc}", severity="error")
            return
        if not self.is_mounted or view != self._view:
            return
        self._plugins = items
        listing = self.query_one("#cplugins-list", OptionList)
        listing.clear_options()
        for item in items:
            identity = item.get("id", item["name"])
            if view == "discover":
                identity += "@" + item["marketplace"]
            status = (
                f" · {item['scope']} · {'enabled' if item['enabled'] else 'disabled'}"
                if "enabled" in item
                else ""
            )
            listing.add_option(Option(Text(identity + status)))
        if items:
            listing.highlighted = 0
        self._update_detail(listing.highlighted)

    def _update_detail(self, index: int | None) -> None:
        detail = self.query_one("#cplugin-detail", Static)
        if index is None or not 0 <= index < len(self._plugins):
            detail.update(Text("No plugins in this view.", style="dim"))
            return
        item = self._plugins[index]
        text = Text(str(item.get("id", item["name"])), style="bold")
        text.append("\n" + str(item.get("description", item.get("source", ""))), style="dim")
        for kind, values in item.get("components", {}).items():
            if values:
                text.append(f"\n{kind}: " + ", ".join(values))
        detail.update(text)

    def on_tabs_tab_activated(self, event: Tabs.TabActivated) -> None:
        """Load the selected management view without blocking the UI."""
        if event.tabs.id == "plugin-tabs":
            self._view = event.tab.id or "installed"
            self._reload()

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        if event.option_list.id == "cplugins-list":
            self._update_detail(event.option_index)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.id == "close":
            self.dismiss(None)
            return
        self._operate(event.button.id or "")

    @work(exclusive=True, group="plugin-operation")
    async def _operate(self, action: str) -> None:
        from novacode_cli.plugins.cli import execute

        scope = str(self.query_one("#plugin-scope", Select).value)
        index = self.query_one("#cplugins-list", OptionList).highlighted
        item = self._plugins[index] if index is not None and index < len(self._plugins) else None
        if action == "plugin-add":
            source = self.query_one("#plugin-source", Input).value.strip()
            if not source:
                self.notify("Enter a local folder or Git source first.")
                return
            arguments = (
                ["marketplace", "add", source]
                if self._view == "marketplaces"
                else ["install", source, "--scope", scope]
            )
        elif item is None:
            return
        elif self._view == "marketplaces":
            operation = "remove" if action == "remove" else "update"
            if action not in {"remove", "plugin-update"}:
                return
            arguments = ["marketplace", operation, item["name"]]
        elif self._view == "discover":
            if action != "plugin-install":
                return
            arguments = ["install", item["name"] + "@" + item["marketplace"], "--scope", scope]
        else:
            operation = {
                "remove": "uninstall",
                "plugin-update": "update",
                "plugin-toggle": "disable" if item["enabled"] else "enable",
            }.get(action)
            if operation is None:
                return
            arguments = [operation, item["id"]]
            if operation in {"uninstall", "update"}:
                arguments += ["--scope", item["scope"]]
        try:
            result = await asyncio.to_thread(execute, arguments)
            self.notify("\n".join(result.lines), timeout=8)
            self._reload()
        except (OSError, ValueError, RuntimeError, KeyError) as exc:
            self.notify(f"Plugin operation failed: {exc}", severity="error")

    def action_close(self) -> None:
        self.dismiss(None)


def _matrix_rain_enabled(config: Any) -> bool:  # noqa: ANN401
    """The saved Matrix Rain choice; unset follows NOVA_ANIMATIONS."""
    import os

    default = os.environ.get("NOVA_ANIMATIONS", "").strip().lower() in {"1", "true", "yes"}
    value = config.get("matrix_rain_enabled", default)
    return value if isinstance(value, bool) else default


class ThemeScreen(ModalScreen[None]):
    """Browse and apply Textual themes with live preview."""

    BINDINGS = [("escape", "close", "Close")]

    def __init__(self) -> None:
        super().__init__()
        self._theme_names: list[str] = []

    DEFAULT_CSS = """
    ThemeScreen #theme-appearance { height: auto; margin-bottom: 1; }
    ThemeScreen #theme-appearance Horizontal { height: auto; align-vertical: middle; }
    ThemeScreen #theme-appearance Static { height: auto; }
    ThemeScreen .theme-description { color: $text-muted; }
    """

    def compose(self) -> ComposeResult:
        from novacode_cli.config.nova_config import NovaConfig
        from novacode_cli.tui.diff_preview import DIFF_PREVIEW_STYLES, diff_preview_style
        from novacode_cli.tui.home import HOME_STYLES, home_style

        config = NovaConfig()
        with Vertical(id="modal-box"):
            yield Static(Text("Theme & appearance", style="bold"), id="modal-title")
            with Vertical(id="theme-appearance"):
                yield Static("Interface style")
                yield Select(
                    HOME_STYLES,
                    value=home_style(
                        config.get("home_style"),
                        legacy_dashboard=config.get("home_dashboard_enabled", True),
                    ),
                    allow_blank=False,
                    id="home-style-select",
                )
                yield Static(
                    "Styles change layout, borders, and spacing. Color themes apply independently.",
                    classes="theme-description",
                )
                yield Static("Diff preview")
                yield Select(
                    DIFF_PREVIEW_STYLES,
                    value=diff_preview_style(config.get("diff_preview_style")),
                    allow_blank=False,
                    id="diff-preview-select",
                )
                yield Static(
                    "Side by side shows Before / After with line numbers. "
                    "Narrow previews use Classic automatically.",
                    classes="theme-description",
                )
                with Horizontal():
                    yield Switch(
                        value=config.get("home_animations_enabled", True) is True,
                        id="home-animations-toggle",
                    )
                    yield Static(" Animated home scenes (quiet in low-resource mode)")
                with Horizontal():
                    yield Switch(value=_matrix_rain_enabled(config), id="matrix-rain-toggle")
                    yield Static(" Matrix Rain animation on the Dashboard and Classic banners")
            yield Static("Color theme")
            yield OptionList(id="theme-list")
            yield Static("", id="theme-hint")
            with Horizontal(id="modal-buttons"):
                yield Button("Apply", id="apply", variant="primary")
                yield Button("Close", id="close")

    def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id == "diff-preview-select" and event.value is not Select.BLANK:
            from novacode_cli.config.nova_config import NovaConfig
            from novacode_cli.tui.diff_preview import diff_preview_style

            style = diff_preview_style(event.value)
            config = NovaConfig()
            if config.get("diff_preview_style", "classic") != style:
                config.set("diff_preview_style", style)
            self.app._set_diff_preview_style(style)
            return
        if event.select.id != "home-style-select" or event.value is Select.BLANK:
            return
        from novacode_cli.config.nova_config import NovaConfig
        from novacode_cli.tui.home import home_style

        style = home_style(event.value)
        config = NovaConfig()
        if config.get("home_style") != style:
            config.set("home_style", style)
        self.app._set_home_style(style)

    def on_switch_changed(self, event: Switch.Changed) -> None:
        if event.switch.id == "home-animations-toggle":
            from novacode_cli.config.nova_config import NovaConfig

            NovaConfig().set("home_animations_enabled", event.value)
            self.app._set_home_animations_enabled(enabled=event.value)
            return
        if event.switch.id != "matrix-rain-toggle":
            return
        from novacode_cli.config.nova_config import NovaConfig

        NovaConfig().set("matrix_rain_enabled", event.value)
        self.app._set_matrix_rain_enabled(event.value)

    def on_mount(self) -> None:
        animate_modal_screen(self)
        self._reload()

    def _reload(self) -> None:
        """List themes as Nova's own, then other dark, then other light, with swatches.

        Separators (not header rows) split the groups, so a row's position is
        still its index in ``_theme_names``.
        """
        from novacode_cli.tui.palette import _hex

        themes = self.app.available_themes
        self._original = getattr(self, "_original", None) or self.app.theme

        def group(name: str) -> int:
            if name.startswith("nova-") or name in {DEFAULT_THEME, "matrix"}:
                return 0
            return 1 if themes[name].dark else 2

        self._theme_names = sorted(themes, key=lambda name: (group(name), name))
        ol = self.query_one("#theme-list", OptionList)
        ol.clear_options()
        previous = None
        for name in self._theme_names:
            if previous is not None and group(name) != previous:
                ol.add_option(None)
            previous = group(name)
            theme = themes[name]
            dark = getattr(theme, "dark", True)
            background = _hex(theme.background or "", "#000000" if dark else "#ffffff")
            label = Text()
            current = name == self._original
            label.append("\u25cf  " if current else "\u25cb  ", style="bold" if current else "dim")
            label.append(" ", style=f"on {background}")
            for key in ("primary", "accent", "success", "warning", "error"):
                color = _hex(getattr(theme, key, "") or "", "#808080", background)
                label.append("\u25cf ", style=f"{color} on {background}")
            label.append("  ")
            label.append(name, style="bold" if current else "")
            if name == DEFAULT_THEME:
                label.append("  default", style="dim italic")
            ol.add_option(Option(label))

        if self._original in self._theme_names:
            ol.highlighted = self._theme_names.index(self._original)
        hint = self.query_one("#theme-hint", Static)
        hint.update(
            Text(
                f"{len(self._theme_names)} themes \u00b7 Nova's own, then dark, then light \u00b7 "
                "arrows preview \u00b7 Enter keeps it \u00b7 Esc puts yours back",
                style="dim",
            )
        )

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        """Preview the highlighted theme, after a short pause so holding an arrow stays smooth."""
        if event.option_list.id != "theme-list":
            return
        timer = getattr(self, "_preview_timer", None)
        if timer is not None:
            timer.stop()
        self._preview_timer = self.set_timer(0.12, self._preview)

    def _preview(self) -> None:
        idx = self.query_one("#theme-list", OptionList).highlighted
        if idx is not None and 0 <= idx < len(self._theme_names):
            name = self._theme_names[idx]
            if self.app.theme != name:
                self.app.theme = name

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if event.option_list.id == "theme-list":
            self._do_apply()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "close":
            self.action_close()
        elif event.button.id == "apply":
            self._do_apply()

    def _do_apply(self) -> None:
        ol = self.query_one("#theme-list", OptionList)
        idx = ol.highlighted
        if idx is None or not (0 <= idx < len(self._theme_names)):
            return
        name = self._theme_names[idx]
        # Apply instantly — setting App.theme re-renders all themed CSS.
        self.app.theme = name
        self._original = name
        # Persist to the same config the app reads on startup (Nova.config.json).
        try:
            from novacode_cli.config.nova_config import NovaConfig

            NovaConfig().set("theme", name)
        except Exception:  # noqa: BLE001
            pass
        self._reload()

    def action_close(self) -> None:
        """Close, putting back the theme in use if a preview changed it."""
        timer = getattr(self, "_preview_timer", None)
        if timer is not None:
            timer.stop()
        original = getattr(self, "_original", None)
        if original and self.app.theme != original:
            self.app.theme = original
        self.dismiss(None)


class SettingsScreen(ModalScreen[None]):
    """Quick app preferences that apply immediately and persist."""

    BINDINGS = [("escape", "close", "Close")]
    DEFAULT_CSS = """
    SettingsScreen #modal-box { width: 90%; max-width: 90; height: 90%; }
    SettingsScreen #settings-content { height: 1fr; min-height: 3; }
    SettingsScreen .settings-section {
        height: auto; margin-top: 1; margin-bottom: 1;
        color: $primary; text-style: bold;
    }
    SettingsScreen .settings-row {
        height: auto; align-vertical: middle; margin-bottom: 1;
    }
    SettingsScreen .settings-description { color: $text-muted; margin-left: 2; }
    """

    _PREFERENCES = {
        "submit_on_enter": True,
        "autocomplete_enabled": True,
        "low_resource_mode": False,
        "auto_approve_decisions_enabled": False,
    }

    def __init__(self, section: str | None = None) -> None:
        """``section="voice"`` opens scrolled to the Voice settings."""
        super().__init__()
        from novacode_cli.config.nova_config import NovaConfig

        self._config = NovaConfig()
        self._section = section

    def _preference(self, key: str) -> bool:
        default = self._PREFERENCES[key]
        value = self._config.get(key, default)
        return value if isinstance(value, bool) else default

    def compose(self) -> ComposeResult:
        with Vertical(id="modal-box"):
            yield Static(Text("Settings", style="bold"), id="modal-title")
            with VerticalScroll(id="settings-content"):
                yield Static("AGENT", classes="settings-section")
                yield Static("Reasoning effort", classes="settings-label")
                yield Select(
                    [
                        ("Default · provider", "default"),
                        ("Off · minimum", "off"),
                        ("Low", "low"),
                        ("Medium", "medium"),
                        ("High", "high"),
                        ("Xhigh", "xhigh"),
                        ("Max", "max"),
                    ],
                    value=self._effort(),
                    allow_blank=False,
                    id="effort-select",
                )
                yield Static(
                    "How hard the model thinks before answering. Higher is slower and costs "
                    "more; xhigh/max only exist on newer OpenAI, Claude and Grok models and "
                    "clamp to each provider's ceiling elsewhere. Default restores the "
                    "provider's own behaviour; Off is minimum thinking. Same as /effort.",
                    classes="settings-description",
                )
                yield Static("Context budget", classes="settings-label")
                yield Select(
                    self._budget_options(),
                    value=self._budget(),
                    allow_blank=False,
                    id="context-budget-select",
                )
                yield Static(
                    "How much of the model's window Nova works within before it moves old tool "
                    "output out and summarizes. Larger keeps more, but every call costs more.",
                    classes="settings-description",
                )

                yield Static("TOOL OUTPUT", classes="settings-section")
                with Horizontal(classes="settings-row"):
                    yield Switch(
                        value=self._config.get_tool_verdicts_enabled(), id="decision-pruning-toggle"
                    )
                    yield Static("Decision-based tool pruning", classes="settings-label")
                yield Static(
                    "A decision model picks which old tool outputs to offload, instead of oldest "
                    "first. Choose the model in /model → Decisions.",
                    classes="settings-description",
                )

                yield Static("LEARNING", classes="settings-section")
                with Horizontal(classes="settings-row"):
                    yield Switch(value=self._config.get_learning_enabled(), id="learning-toggle")
                    yield Static("Learn from sessions", classes="settings-label")
                yield Static(
                    "Nova proposes lessons and skills from what worked. Same as /learning on|off.",
                    classes="settings-description",
                )
                with Horizontal(classes="settings-row"):
                    yield Switch(
                        value=self._config.get_learning_auto_approve(), id="learning-auto-toggle"
                    )
                    yield Static("Approve new lessons automatically", classes="settings-label")
                yield Static(
                    "On: a lesson or skill is approved once it passes evaluation. "
                    "Off: they wait for /learning review. Prompt changes always wait.",
                    classes="settings-description",
                )

                yield from self._compose_voice()

                yield Static("INPUT", classes="settings-section")
                with Horizontal(classes="settings-row"):
                    yield Switch(
                        value=self._preference("submit_on_enter"), id="submit-enter-toggle"
                    )
                    yield Static("Enter sends the prompt", classes="settings-label")
                yield Static(
                    "Turn off to make Enter insert a line; Ctrl+Enter sends.",
                    classes="settings-description",
                )
                with Horizontal(classes="settings-row"):
                    yield Switch(
                        value=self._preference("autocomplete_enabled"), id="autocomplete-toggle"
                    )
                    yield Static("Show slash and @ suggestions", classes="settings-label")

                yield Static("PERFORMANCE", classes="settings-section")
                from novacode_cli.tui.animation_rate import animation_fps

                yield Static("Live animation frame rate", classes="settings-label")
                yield Select(
                    [
                        ("15 FPS · reduced CPU use", 15),
                        ("30 FPS · balanced", 30),
                        ("60 FPS · smooth", 60),
                    ],
                    value=animation_fps(self._config.get("animation_fps")),
                    allow_blank=False,
                    id="animation-fps",
                )
                yield Static(
                    "Applies immediately to spinners, shimmer and enabled Matrix Rain.",
                    classes="settings-description",
                )
                with Horizontal(classes="settings-row"):
                    yield Switch(
                        value=self._preference("low_resource_mode"), id="low-resource-toggle"
                    )
                    yield Static("Lower active refresh rate", classes="settings-label")
                yield Static(
                    "Override animation rate: 5 FPS status updates and at most 15 FPS rain.",
                    classes="settings-description",
                )

                yield Static("AUTOMATION", classes="settings-section")
                with Horizontal(classes="settings-row"):
                    yield Switch(
                        value=self._preference("auto_approve_decisions_enabled"),
                        id="auto-approve-decisions-toggle",
                    )
                    yield Static(
                        "Ask a decision model in auto-approve mode", classes="settings-label"
                    )
                yield Static(
                    "The configured Decisions model approves or rejects actions that need review. "
                    "Policy denials stay blocked; configure the model in /model → Decisions.",
                    classes="settings-description",
                )

                yield Static("EXPERIMENTAL", classes="settings-section")
                teams = self._config.get_agent_team_settings()
                with Horizontal(classes="settings-row"):
                    yield Switch(value=teams["enabled"], id="agent-teams-toggle")
                    yield Static("Agent teams", classes="settings-label")
                yield Static(
                    "Persistent teammates, a shared task board and agent messages. "
                    "Ask Nova to create a team and delegate tasks.",
                    classes="settings-description",
                )
                with Horizontal(classes="settings-row"):
                    yield Switch(
                        value=teams["swarm"], disabled=not teams["enabled"], id="swarm-toggle"
                    )
                    yield Static("Autonomous swarm", classes="settings-label")
                yield Static(
                    "Requires agent teams. Automatically assigns ready tasks to isolated "
                    "worktree or configured container workers. Worktrees require a Git commit.",
                    classes="settings-description",
                )
                yield Static(
                    "Changes apply on the next prompt. Enabling starts no agents; "
                    "disabling does not cancel existing workers. "
                    "Ask Nova to delete a team before disabling to stop its workers.",
                    classes="settings-description",
                )

                yield Static("APPEARANCE", classes="settings-section")
                with Horizontal(classes="settings-row"):
                    yield Button("Theme & appearance…", id="settings-theme")
                    yield Static(
                        "Color theme, interface style and Matrix Rain live in /theme.",
                        classes="settings-description",
                    )
            with Horizontal(id="modal-buttons"):
                yield Button("Close", id="close")

    def _compose_voice(self) -> ComposeResult:
        """The /voice settings: on/off, mode, spoken replies, providers, tools."""
        from novacode_cli.audio.providers import STT_PROVIDERS, TTS_PROVIDERS

        voice = self._config.get_voice_config()
        yield Static("VOICE", classes="settings-section", id="settings-voice")
        with Horizontal(classes="settings-row"):
            yield Switch(value=bool(voice["enabled"]), id="voice-enabled-toggle")
            yield Static("Voice input", classes="settings-label")
        yield Static("Talk to Nova through your microphone.", classes="settings-description")
        yield Static("Listening", classes="settings-label")
        yield Select(
            [("Push to talk · Ctrl+G", "push_to_talk"), ("Always listening · Ctrl+L", "listen")],
            value=voice["mode"] if voice["mode"] in ("push_to_talk", "listen") else "push_to_talk",
            allow_blank=False,
            id="voice-mode-select",
        )
        with Horizontal(classes="settings-row"):
            yield Switch(value=bool(voice["speak_responses"]), id="voice-speak-toggle")
            yield Static("Speak replies aloud", classes="settings-label")
        for kind, providers, current in (
            ("stt", STT_PROVIDERS, voice["stt_provider"]),
            ("tts", TTS_PROVIDERS, voice["tts_provider"]),
        ):
            label = "Speech to text" if kind == "stt" else "Text to speech"
            yield Static(label, classes="settings-label")
            options = [
                (f"{meta.get('name', name)} · {meta.get('description', '')}", name)
                for name, meta in providers.items()
            ]
            yield Select(
                options,
                value=current if current in providers else options[0][1],
                allow_blank=False,
                id=f"voice-{kind}-select",
            )
        yield Static(
            "Deepgram and ElevenLabs keys are managed in /auth.", classes="settings-description"
        )
        with Horizontal(classes="settings-row"):
            yield Button("Test voice", id="voice-test")
            yield Button("Download models", id="voice-download")
            yield Button("Diagnostics", id="voice-doctor")

    def _voice_changed(self, **updates: object) -> None:
        """Save a voice setting and drop the cached pipeline, which reads it at build."""
        try:
            self._config.set_voice_config(**updates)
        except Exception as exc:  # noqa: BLE001
            self.app.notify(f"Could not save voice settings: {exc}", severity="error")
            return
        self.app._voice_pipeline = None
        state = getattr(self.app, "session_state", None)
        if hasattr(state, "_voice_pipeline"):
            state._voice_pipeline = None

    @work(group="settings-voice-key")
    async def _warn_missing_voice_key(self, provider: str) -> None:
        from novacode_cli.audio.providers import STT_PROVIDERS, TTS_PROVIDERS
        from novacode_cli.commands.voice_handler import _voice_provider_has_key

        meta = STT_PROVIDERS.get(provider) or TTS_PROVIDERS.get(provider) or {}
        if meta.get("requires_key") and not await asyncio.to_thread(
            _voice_provider_has_key, provider, self._config
        ):
            name = meta.get("name", provider)
            self.app.notify(f"{name} needs an API key: add it in /auth.", severity="warning")

    def _scroll_to_voice(self) -> None:
        """Scroll to the Voice section (``/voice`` opens Settings here)."""
        self.query_one("#settings-content", VerticalScroll).scroll_to_widget(
            self.query_one("#settings-voice"), top=True, animate=False
        )

    def _effort(self) -> str:
        """The configured effort; an unset value is the provider default."""
        value = str(self._config.get("reasoning_effort") or "default").lower()
        allowed = {"default", "off", "low", "medium", "high", "xhigh", "max"}
        return value if value in allowed else "default"

    #: Context budgets offered, in tokens; 0 means the model's whole window.
    _BUDGETS = (
        ("64K", 64_000),
        ("128K · default", 128_000),
        ("200K", 200_000),
        ("400K", 400_000),
        ("1M", 1_000_000),
        ("The model's whole window", 0),
    )

    def _budget(self) -> int:
        from novacode_cli.context._analysis import DEFAULT_CONTEXT_BUDGET_TOKENS

        value = self._config.get("context_budget_tokens")
        try:
            return DEFAULT_CONTEXT_BUDGET_TOKENS if value is None else int(value)
        except (TypeError, ValueError):
            return DEFAULT_CONTEXT_BUDGET_TOKENS

    def _budget_options(self) -> list[tuple[str, int]]:
        options = list(self._BUDGETS)
        current = self._budget()
        if current not in {tokens for _, tokens in options}:  # a hand-set value stays selectable
            options.append((f"{current:,} tokens (custom)", current))
        return options

    def _save_preference(self, key: str, *, value: bool | int | str) -> None:
        try:
            self._config.set(key, value)
        except Exception as exc:  # noqa: BLE001
            self.app._log(Text(f"Could not save settings: {exc}", style=themed("error")))

    def on_mount(self) -> None:
        animate_modal_screen(self)
        if self._section == "voice":
            self.call_after_refresh(self._scroll_to_voice)

    def on_switch_changed(self, event: Switch.Changed) -> None:
        if event.switch.id in ("agent-teams-toggle", "swarm-toggle"):
            from novacode_cli.config.nova_config import NovaConfig

            teams = self.query_one("#agent-teams-toggle", Switch)
            swarm = self.query_one("#swarm-toggle", Switch)
            try:
                self._config.set_agent_team_settings(enabled=teams.value, swarm=swarm.value)
            except Exception as exc:  # noqa: BLE001
                self.app.notify(f"Could not save agent team settings: {exc}", severity="error")
                self._config = NovaConfig()
                saved = self._config.get_agent_team_settings()
                with self.prevent(Switch.Changed):
                    teams.value = saved["enabled"]
                    swarm.value = saved["swarm"]
                swarm.disabled = not teams.value
                return
            with self.prevent(Switch.Changed):
                swarm.value = teams.value and swarm.value
            swarm.disabled = not teams.value
            self.app.notify("Agent team settings saved. Applies on the next prompt.")
            return
        if event.switch.id in ("voice-enabled-toggle", "voice-speak-toggle"):
            key = "enabled" if event.switch.id == "voice-enabled-toggle" else "speak_responses"
            self._voice_changed(**{key: event.value})
            if key == "enabled" and event.value:
                from novacode_cli import audio

                if not audio.is_voice_available():
                    self.app.notify(audio.install_hint(), severity="warning")
            return
        if event.switch.id == "decision-pruning-toggle":
            self._set_decision_pruning(event.value)
            return
        if event.switch.id in ("learning-toggle", "learning-auto-toggle"):
            # /learning saves it and rebuilds the agent (its middleware reads it at build).
            auto = "auto " if event.switch.id == "learning-auto-toggle" else ""
            command = f"/learning {auto}{'on' if event.value else 'off'}"
            self.app.run_worker(self.app._run_learning(command), group="settings-learning")
            return
        key_by_id = {
            "submit-enter-toggle": "submit_on_enter",
            "autocomplete-toggle": "autocomplete_enabled",
            "low-resource-toggle": "low_resource_mode",
            "auto-approve-decisions-toggle": "auto_approve_decisions_enabled",
        }
        key = key_by_id.get(event.switch.id)
        if key is None:
            return
        self._save_preference(key, value=event.value)
        if key == "submit_on_enter":
            self.app._submit_on_enter = event.value
        elif key == "autocomplete_enabled":
            self.app._autocomplete_enabled = event.value
            if not event.value:
                self.app._hide_palette()
        elif key == "low_resource_mode":
            self.app._low_resource_mode = event.value
            self.app._set_animation_fps(self.app._animation_fps)

    @work(exclusive=True, group="settings-decision-pruning")
    async def _set_decision_pruning(self, enabled: bool) -> None:  # noqa: FBT001
        """Turn decision pruning on only when its model's key is there, then rebuild."""
        from novacode_cli.tui.decision_settings import missing_key_hint

        if enabled == self._config.get_tool_verdicts_enabled():
            return
        endpoint = self._config.get_tool_verdict_endpoint()
        missing = enabled and await asyncio.to_thread(missing_key_hint, endpoint)
        if missing:
            switch = self.query_one("#decision-pruning-toggle", Switch)
            with switch.prevent(Switch.Changed):
                switch.value = False
            self.app.notify(missing, severity="warning")
            return
        self._config.set_tool_verdicts_enabled(enabled)
        model = self._config.get_tool_verdict_model()
        await self.app._rebuild_agent(
            f"Decision-based tool pruning {'on' if enabled else 'off'} ({model})."
        )

    def on_select_changed(self, event: Select.Changed) -> None:
        if event.value is Select.BLANK:
            return
        if event.select.id in ("voice-mode-select", "voice-stt-select", "voice-tts-select"):
            key = {
                "voice-mode-select": "mode",
                "voice-stt-select": "stt_provider",
                "voice-tts-select": "tts_provider",
            }[event.select.id]
            if self._config.get_voice_config().get(key) != event.value:
                self._voice_changed(**{key: event.value})
                if key != "mode":
                    self._warn_missing_voice_key(str(event.value))
            return
        if event.select.id == "effort-select":
            if event.value != self._effort():
                # /effort saves it and rebuilds the model with the new effort.
                effort = self.app._run_effort(f"/effort {event.value}")
                self.app.run_worker(effort, group="settings-effort")
            return
        if event.select.id == "context-budget-select":
            if event.value != self._budget():
                self._save_preference("context_budget_tokens", value=int(event.value))
                label = {tokens: name for name, tokens in self._budget_options()}[event.value]
                self.app.run_worker(
                    self.app._rebuild_agent(f"Context budget: {label}."), group="settings-budget"
                )
            return
        if event.select.id != "animation-fps" or event.value is Select.BLANK:
            return
        from novacode_cli.tui.animation_rate import animation_fps

        fps = animation_fps(event.value)
        if self._config.get("animation_fps") != fps:
            self._save_preference("animation_fps", value=fps)
        self.app._set_animation_fps(fps)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "close":
            self.dismiss(None)
        elif event.button.id == "settings-theme":
            self.app.push_screen(ThemeScreen())
        elif event.button.id in ("voice-test", "voice-download", "voice-doctor"):
            sub = event.button.id.removeprefix("voice-")
            self.app.notify(f"Running /voice {sub}; its result appears in the conversation.")
            self.app._run_voice(f"/voice {sub}")  # a worker already

    def action_close(self) -> None:
        self.dismiss(None)


class UpdateScreen(ModalScreen[None]):
    """Check updates off the UI loop and show a clear, retryable result."""

    DEFAULT_CSS = """
    UpdateScreen #modal-box { width: 90%; max-width: 76; height: auto; max-height: 90%; }
    UpdateScreen #update-content { height: auto; max-height: 24; }
    UpdateScreen #update-status { height: auto; padding: 1 2; border: round $accent; }
    UpdateScreen #update-detail { height: auto; padding: 1 2; }
    UpdateScreen #update-command { height: auto; padding: 1 2; background: $boost; }
    """
    BINDINGS = [("escape", "close", "Close")]

    def compose(self) -> ComposeResult:
        with Vertical(id="modal-box"):
            yield Static("NovaCode updates", id="modal-title")
            with VerticalScroll(id="update-content"):
                yield Static("Checking for updates…", id="update-status")
                yield Static("Contacting the update source", id="update-detail")
                yield Static("", id="update-command")
            with Horizontal(id="modal-buttons"):
                yield Button("Update now", id="update-install", variant="success", disabled=True)
                yield Button("Check again", id="update-retry", disabled=True)
                yield Button("View more", id="update-changelog", disabled=True)
                yield Button("Close", id="close", variant="primary")

    def on_mount(self) -> None:
        animate_modal_screen(self)
        self.check_update()

    @work(exclusive=True, group="update-check")
    async def check_update(self) -> None:
        from novacode_cli.updates import check_for_update, release_details

        retry = self.query_one("#update-retry", Button)
        retry.disabled = True
        self.query_one("#update-install", Button).disabled = True
        self._update_status = None
        self.query_one("#update-changelog", Button).disabled = True
        self.query_one("#update-status", Static).update("Checking for updates…")
        self.query_one("#update-detail", Static).update("Contacting the update source")
        self.query_one("#update-command", Static).update("")
        try:
            status = await asyncio.to_thread(check_for_update, force=True)
            status = await asyncio.to_thread(release_details, status)
            self._update_status = status
            if status.error:
                title, color = "Could not check for updates", themed("warning")
                detail = Text(status.error)
                command = "Check your connection, then try again."
            elif status.available:
                title, color = (
                    f"Update available · {status.release_title or status.latest[:12]}",
                    themed("success"),
                )
                detail = Text(
                    f"Installed  {status.current[:12] or 'Unknown'}\nLatest     {status.latest[:12]}"
                )
                if status.release_version:
                    detail.append(f"\nRelease    {status.release_version}")
                command = (
                    "Update now installs it in this terminal, restarts Nova and "
                    "reopens this session.\n\nOr exit Nova and run: nova update"
                )
                self.app._notified_nova_update = status.latest
                self.query_one("#update-changelog", Button).disabled = False
                self.query_one("#update-install", Button).disabled = False
            else:
                title, color = "NovaCode is up to date.", themed("success")
                detail = Text(f"Installed  {status.current[:12] or 'Current release'}")
                command = "You are running the latest available version."
            self.query_one("#update-status", Static).update(Text(title, style=f"bold {color}"))
            self.query_one("#update-detail", Static).update(detail)
            self.query_one("#update-command", Static).update(Text(command))
        except Exception as exc:  # noqa: BLE001 — leave a retryable screen
            self.query_one("#update-status", Static).update(
                Text("Could not check for updates", style=themed("bold warning"))
            )
            self.query_one("#update-detail", Static).update(Text(str(exc)))
        finally:
            retry.disabled = False

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "update-install":
            event.stop()
            status = getattr(self, "_update_status", None)
            if event.button.disabled or status is None or status.error or not status.available:
                return
            event.button.disabled = True
            app = self.app
            self.dismiss(None)
            app.call_after_refresh(
                lambda: app.run_worker(app._update_and_restart(), group="update-restart")
            )
        elif event.button.id == "update-retry":
            self.check_update()
        elif event.button.id == "update-changelog":
            from novacode_cli.tui.update_notice import ChangelogScreen

            self.app.push_screen(ChangelogScreen(self._update_status))
        elif event.button.id == "close":
            self.dismiss(None)

    def action_close(self) -> None:
        self.dismiss(None)


class UsageScreen(ModalScreen[None]):
    """Show provider quotas alongside this session's observed model usage."""

    DEFAULT_CSS = """
    UsageScreen #modal-box { width: 90%; max-width: 84; height: auto; max-height: 90%; }
    UsageScreen #usage-content { height: auto; max-height: 36; }
    UsageScreen #usage-body { height: auto; padding: 1 2; }
    UsageScreen #usage-note { height: auto; padding: 0 2 1 2; color: $text-muted; }
    """
    BINDINGS = [("escape", "close", "Close"), ("r", "refresh", "Refresh")]

    def __init__(self, thread_id: str = "") -> None:
        """Bind the request report to the session that opened this screen."""
        super().__init__()
        self._usage_thread_id = thread_id

    def compose(self) -> ComposeResult:
        with Vertical(id="modal-box"):
            yield Static("Usage", id="modal-title")
            with VerticalScroll(id="usage-content"):
                yield Static("Reading usage…", id="usage-body")
                yield Static(USAGE_NOTE, id="usage-note")
            with Horizontal(id="modal-buttons"):
                yield Button("Check Claude now", id="usage-check-claude")
                yield Button("Refresh", id="usage-refresh")
                yield Button("Close", id="close", variant="primary")

    def on_mount(self) -> None:
        animate_modal_screen(self)
        self.load()

    @work(exclusive=True, group="usage")
    async def load(self, check_claude: bool = False) -> None:  # noqa: FBT001, FBT002
        """Read every provider off the UI loop; Claude Code only on request."""
        from novacode_cli.commands import planner_usage as pu
        from novacode_cli.commands.provider_usage import all_usage
        from novacode_cli.tracking.usage_tree import format_usage_report, load_usage_trees

        body = self.query_one("#usage-body", Static)
        buttons = [self.query_one(f"#usage-{name}", Button) for name in ("check-claude", "refresh")]
        for button in buttons:
            button.disabled = True
        body.update("Asking Claude Code…" if check_claude else "Reading usage…")
        try:
            if check_claude:
                await pu.check_claude_now()  # records a fresh reading for all_usage
            found, trees = await asyncio.gather(
                asyncio.to_thread(all_usage), load_usage_trees(self._usage_thread_id)
            )
            quotas = (
                Text("\n\n").join([pu.usage_text(usage) for usage in found])
                if found
                else Text("Nothing to show: no Claude Code, Codex or keyed provider has usage.")
            )
            body.update(Text("\n\n").join([quotas, Text(format_usage_report(trees))]))
        except Exception as exc:  # noqa: BLE001 - leave a retryable screen
            body.update(Text(f"Could not read usage: {exc}", style=themed("error")))
        finally:
            for button in buttons:
                button.disabled = False

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "usage-check-claude":
            self.load(check_claude=True)
        elif event.button.id == "usage-refresh":
            self.load()
        elif event.button.id == "close":
            self.dismiss(None)

    def action_refresh(self) -> None:
        self.load()

    def action_close(self) -> None:
        self.dismiss(None)


#: Shown under the bars in /usage (modal and remote text alike). The text lives
#: in the neutral usage module so the socket server can say the same thing
#: without importing this package.
USAGE_NOTE = _USAGE_NOTE


class ContextScreen(ModalScreen[None]):
    """Show current context-window use, its sources, and session metrics."""

    DEFAULT_CSS = """
    ContextScreen #modal-box { width: 90%; max-width: 104; height: 90%; }
    ContextScreen #context-content { height: 1fr; min-height: 3; }
    ContextScreen #context-hero {
        height: auto; padding: 1 2; margin-bottom: 1;
        border: round $accent; background: $boost;
    }
    ContextScreen .context-section-title {
        height: auto; margin-bottom: 1; color: $text; text-style: bold;
    }
    ContextScreen #context-breakdown, ContextScreen #context-metrics,
    ContextScreen #context-explainer { height: auto; margin-bottom: 1; }
    ContextScreen #context-explainer {
        padding: 1 2; border-left: none; color: $text-muted;
    }
    """

    BINDINGS = [("escape", "close", "Close")]

    def __init__(self, tracker: Any, model_name: str | None = None) -> None:
        super().__init__()
        self._tracker = tracker
        self._model_name = model_name

    def compose(self) -> ComposeResult:
        with Vertical(id="modal-box"):
            yield Static(Text("Context Window", style=themed("bold primary")), id="modal-title")
            with VerticalScroll(id="context-content"):
                yield Static("", id="context-hero")
                yield Static("Where the context goes", classes="context-section-title")
                yield Static("", id="context-breakdown")
                yield Static("", id="context-metrics")
                yield Static(
                    "System prompt (including injected memory) and tool schemas are sent on model calls; "
                    "conversation and tool results carry forward. Token allocation "
                    "by category is estimated; provider input usage is exact when available.",
                    id="context-explainer",
                )
            with Horizontal(id="modal-buttons"):
                yield Button("Close", id="close", variant="primary")

    def on_mount(self) -> None:
        animate_modal_screen(self)
        self.refresh_data()
        self.set_interval(1.0, self.refresh_data)

    def refresh_data(self) -> None:
        """Render a fresh tracker snapshot without querying the active agent."""
        # _paint: most ticks change nothing, and a number changing needs no layout.
        from novacode_cli.tui.app import _paint

        try:
            breakdown = self._tracker.get_breakdown()
        except Exception:  # noqa: BLE001
            breakdown = None
        if breakdown is None:
            _paint(self.query_one("#context-hero", Static), "No token usage captured yet.")
            _paint(self.query_one("#context-breakdown", Static), "")
            _paint(self.query_one("#context-metrics", Static), "")
            return

        tracker = self._tracker
        window = max(0, int(getattr(breakdown, "context_window_size", 0)))
        used = max(0, int(getattr(breakdown, "total_tokens", 0)))
        pct = (used / window * 100) if window else 0.0
        remaining = max(0, window - used)
        filled = min(40, round(min(100.0, pct) / 100 * 40))
        bar = Text("█" * filled, style=themed("bold primary"))
        bar.append("░" * (40 - filled), style=themed("faint"))
        hero = Text()
        model = getattr(tracker, "model_name", None) or self._model_name or "Model unknown"
        hero.append(f"{model}\n", style="bold")
        hero.append_text(bar)
        hero.append(f"  {pct:.1f}%\n", style=themed("bold primary"))
        hero.append(f"{used:,}", style="bold")
        hero.append(f" / {window:,} tokens  ·  {remaining:,} remaining\n", style="dim")
        exact = bool(getattr(tracker, "has_api_data", False))
        usage_source = (
            "Provider-reported current request"
            if exact
            else "Estimated; no provider usage received yet"
        )
        hero.append(
            usage_source,
            style=themed("dim success") if exact else themed("dim warning"),
        )
        snapshot = getattr(tracker, "context_snapshot", None)
        if snapshot:
            hero.append(
                f"\nLast assembled request: ~{snapshot['estimated_input_tokens']:,} input tokens; "
                f"{snapshot['protected_tokens']:,} protected; "
                f"{snapshot['output_reservation']:,} reserved output.",
                style="dim",
            )
            observed = snapshot.get("provider_input_tokens")
            if observed is not None:
                hero.append(f"\nProvider-reported input: {observed:,}.", style="dim")
            hero.append(f"\nCheckpoint: {snapshot['generation'][:16]}", style="dim")
            changes = snapshot.get("prefix_changes", [])
            if snapshot.get("prefix_fingerprints"):
                hero.append(
                    "\nObserved request changes: "
                    + (", ".join(changes) or "none / first request")
                    + ". Provider cache-miss cause: unknown.",
                    style="dim",
                )
            for reference in snapshot.get("recovery", []):
                hero.append(f"\nRecovery: {reference}", style="dim")
        _paint(self.query_one("#context-hero", Static), hero)

        categories = (
            ("System + memory", "system_prompt_tokens", themed("primary")),
            ("Tool definitions", "tool_definitions_tokens", themed("muted")),
            ("User messages", "user_message_tokens", themed("success")),
            ("Assistant messages", "assistant_message_tokens", themed("accent")),
            ("Tool results", "tool_result_tokens", themed("warning")),
        )
        details = Text("Estimated category shares\n", style="dim")
        for label, attribute, color in categories:
            count = max(0, int(getattr(breakdown, attribute, 0)))
            if attribute == "system_prompt_tokens":
                count += max(0, int(getattr(breakdown, "user_memory_tokens", 0)))
                count += max(0, int(getattr(breakdown, "project_memory_tokens", 0)))
            share = count / used * 100 if used else 0.0
            row = Text(f"{label:<20} {count:>9,}  {share:>5.1f}%  ", style="dim")
            row.append("▰" * min(16, round(share / 100 * 16)), style=color)
            details.append_text(row)
            details.append("\n")
        mcp_tools = int(getattr(breakdown, "mcp_tool_tokens", 0))
        mcp_prompt = int(getattr(breakdown, "mcp_prompt_tokens", 0))
        if mcp_tools or mcp_prompt:
            count = int(getattr(breakdown, "mcp_tool_count", 0))
            details.append(
                f"  of which MCP       {mcp_tools + mcp_prompt:>9,}  "
                f"{count} tool schema{'s' if count != 1 else ''} ~{mcp_tools:,}"
                f" · server list in the prompt ~{mcp_prompt:,}\n",
                style=themed("dim primary"),
            )
        _paint(self.query_one("#context-breakdown", Static), details)

        try:
            from novacode_cli.context._analysis import compact_threshold_pct

            compact_pct = compact_threshold_pct(window) if window else 0.0
        except Exception:  # noqa: BLE001
            compact_pct = 0.0
        status = (
            f"Compaction threshold ~{compact_pct:.0f}%"
            if compact_pct
            else "Compaction threshold unavailable"
        )
        if compact_pct and pct >= compact_pct:
            status += " · threshold reached"
        output = int(getattr(tracker, "last_output", 0))
        session_total = int(getattr(tracker, "session_total_tokens", 0))
        metrics = Text()
        metrics.append("Session total  ", style="dim")
        metrics.append(f"{session_total:,} tokens", style="bold")
        metrics.append("    Last output  ", style="dim")
        metrics.append(f"{output:,} tokens\n", style="bold")
        metrics.append(
            f"{getattr(breakdown, 'user_message_count', 0)} user · "
            f"{getattr(breakdown, 'assistant_message_count', 0)} assistant · "
            f"{getattr(breakdown, 'tool_call_count', 0)} tool calls\n",
            style="dim",
        )
        metrics.append(status, style=themed("warning") if compact_pct and pct >= compact_pct else "dim")
        metrics.append_text(self._strategies_text(breakdown, window, compact_pct))
        cache_summary = tracker.cache_summary() if hasattr(tracker, "cache_summary") else None
        if cache_summary:
            metrics.append(f"\n{cache_summary}", style="dim")
        _paint(self.query_one("#context-metrics", Static), metrics)

    @staticmethod
    def _strategies_text(breakdown: object, window: int, compact_pct: float) -> Text:
        """The three context strategies, cheapest first, and what each saved."""
        from novacode_cli.config.nova_config import NovaConfig
        from novacode_cli.context.strategies import COLLAPSE_AT

        config = NovaConfig()
        snip_on = config.get("context_snip", True) is not False
        collapse_on = config.get("context_collapse", True) is not False
        snipped = int(getattr(breakdown, "snipped_tokens", 0))
        collapsed = int(getattr(breakdown, "collapsed_tokens", 0))
        turns = int(getattr(breakdown, "collapsed_turns", 0))
        out = Text("\n\nContext strategies (cheapest first)\n", style="dim")
        if not snip_on:
            out.append("  Snip        off\n", style="dim")
        else:
            out.append(
                f"  Snip        ~{snipped:,} tokens of stale reads and zombie messages left out\n"
                if snipped
                else "  Snip        nothing stale to leave out yet\n",
                style="dim",
            )
        if not collapse_on:
            out.append("  Collapse    off\n", style="dim")
        elif turns:
            out.append(
                f"  Collapse    {turns} earlier turn{'s' if turns != 1 else ''} folded "
                f"into digests (~{collapsed:,} tokens)\n",
                style="dim",
            )
        else:
            at = int(window * COLLAPSE_AT)
            out.append(f"  Collapse    starts at ~{COLLAPSE_AT:.0%} ({at:,} tokens)\n", style="dim")
        out.append(
            f"  Auto-compact summarizes at ~{compact_pct:.0f}%" if compact_pct else "",
            style="dim",
        )
        return out

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "close":
            self.dismiss(None)

    def action_close(self) -> None:
        self.dismiss(None)


def _tools_summary(tools: list[str] | None) -> str:
    if tools is None:
        return "all tools"
    if not tools:
        return "file + shell tools only"
    shown = ", ".join(tools[:6])
    return f"{len(tools)}: {shown}" + (f", +{len(tools) - 6} more" if len(tools) > 6 else "")


class ToolPickerModal(ModalScreen[dict | None]):
    """Pick the tools a subagent gets. Dismisses ``{"tools": list | None}``
    (None = no restriction, every tool) or ``None`` on cancel."""

    BINDINGS = [("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    ToolPickerModal #modal-box { height: 90%; }
    ToolPickerModal #tool-list { height: 1fr; border: round $accent 50%; }
    ToolPickerModal #modal-buttons { dock: bottom; }
    """

    def __init__(
        self, title: str, arsenal: list[tuple[str, str]], selected: list[str] | None
    ) -> None:
        super().__init__()
        self._title = title
        self._arsenal = arsenal
        names = {n for n, _ in arsenal}
        self._selected: set[str] = set(names) if selected is None else set(selected) & names

    def compose(self) -> ComposeResult:
        from novacode_cli.agents.agent_file import ALWAYS_INCLUDED

        with Vertical(id="modal-box"):
            yield Static(Text(self._title, style="bold"), id="modal-title")
            yield Static(
                Text(
                    f"Always included: {', '.join(ALWAYS_INCLUDED)}. "
                    "Space toggles, type to filter.",
                    style="dim",
                )
            )
            yield Input(placeholder="Filter tools...", id="tool-filter")
            yield SelectionList[str](id="tool-list")
            yield Static("", id="tool-count")
            with Horizontal(id="modal-buttons"):
                yield Button("Save", id="save", variant="primary")
                yield Button("Select shown", id="all-shown")
                yield Button("Clear shown", id="none-shown")
                yield Button("Cancel", id="cancel")

    def on_mount(self) -> None:
        animate_modal_screen(self)
        self._fill("")
        self.query_one("#tool-filter", Input).focus()

    def _fill(self, needle: str) -> None:
        sl = self.query_one("#tool-list", SelectionList)
        sl.clear_options()
        needle = needle.lower().strip()
        for name, desc in self._arsenal:
            if needle and needle not in name.lower() and needle not in desc.lower():
                continue
            label = Text.assemble((name, "bold"), ("  " + desc[:70], "dim"))
            sl.add_option((label, name, name in self._selected))
        self._count()

    def _count(self) -> None:
        total = len(self._arsenal)
        n = len(self._selected)
        note = " (every tool)" if n == total else ""
        self.query_one("#tool-count", Static).update(
            Text(f"{n} of {total} selected{note}", style=themed("primary"))
        )

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "tool-filter":
            self._fill(event.value)

    def on_selection_list_selected_changed(self, event: SelectionList.SelectedChanged) -> None:
        sl = event.selection_list
        shown = {sl.get_option_at_index(i).value for i in range(sl.option_count)}
        self._selected = (self._selected - shown) | set(sl.selected)
        self._count()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        sl = self.query_one("#tool-list", SelectionList)
        if event.button.id == "cancel":
            self.dismiss(None)
        elif event.button.id == "all-shown":
            sl.select_all()
        elif event.button.id == "none-shown":
            sl.deselect_all()
        elif event.button.id == "save":
            # Everything ticked means "no restriction", so tools added later
            # (a new MCP server) reach this agent too.
            everything = self._selected >= {n for n, _ in self._arsenal}
            self.dismiss({"tools": None if everything else sorted(self._selected)})

    def action_cancel(self) -> None:
        self.dismiss(None)


def _session_arsenal(app: Any) -> list[tuple[str, str]]:
    from novacode_cli.agents.agent_file import tool_arsenal

    return tool_arsenal(getattr(getattr(app, "session_state", None), "_tools", None))


class AgentCreateModal(ModalScreen[dict | None]):
    """Modal dialog to collect inputs for creating a new custom subagent."""

    BINDINGS = [("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    AgentCreateModal #modal-box { height: 90%; }
    AgentCreateModal #agent-form { height: 1fr; }
    AgentCreateModal #modal-buttons { dock: bottom; }
    AgentCreateModal #agent-tools-row { height: auto; margin-top: 1; }
    AgentCreateModal #agent-tools-summary { width: 1fr; padding: 1 1 0 0; }
    AgentCreateModal #agent-prompt { height: 10; margin-bottom: 1; }
    AgentCreateModal #agent-async-note { height: auto; color: $warning; }
    """

    def __init__(self) -> None:
        super().__init__()
        self._tools: list[str] | None = None  # None = every tool

    def compose(self) -> ComposeResult:
        from novacode_cli.config.config import settings

        scope_options = [("Global (all projects)", "global")]
        if settings.project_root is not None:
            scope_options.append(("Project (current project only)", "project"))

        with Vertical(id="modal-box"):
            yield Static(Text("Create Custom Subagent", style="bold"), id="modal-title")
            with VerticalScroll(id="agent-form"):
                yield Static(
                    Text("Agent Name (e.g. code-reviewer):", style="bold"), id="agent-name-label"
                )
                yield Input(
                    placeholder="Name (letters, numbers, hyphens, underscores)", id="agent-name"
                )
                yield Static(
                    Text("Specialization / Description:", style="bold"), id="agent-desc-label"
                )
                yield Input(
                    placeholder="e.g. Reviews python code for security vulnerabilities",
                    id="agent-desc",
                )
                # Sync is the default and the older behaviour; async is opt-in
                # because a background agent needs the LangGraph server and gets
                # a smaller tool set (see the note below).
                yield Static(Text("Runs:", style="bold"), id="agent-kind-label")
                yield Select(
                    [
                        ("In-process (same turn)", "sync"),
                        ("Async (background agent server)", "async"),
                    ],
                    id="agent-kind",
                    value="sync",
                )
                yield Static("", id="agent-async-note")
                yield Static(Text("Storage Scope:", style="bold"), id="agent-scope-label")
                yield Select(scope_options, id="agent-scope", value="global")
                yield Static(Text("Color Theme:", style="bold"), id="agent-color-label")
                yield Select(
                    [
                        ("Sky Blue", "#0ea5e9"),
                        ("Teal", "#14b8a6"),
                        (themed("success"), "#22c55e"),
                        (themed("primary"), "#3b82f6"),
                        ("Orange", "#f97316"),
                        (themed("error"), "#ef4444"),
                        ("Purple", "#a855f7"),
                        ("Pink", "#ec4899"),
                        ("Gray", "#6b7280"),
                    ],
                    id="agent-color",
                    value="#0ea5e9",
                )
                yield Static(Text("Tools:", style="bold"), id="agent-tools-label")
                with Horizontal(id="agent-tools-row"):
                    yield Static(_tools_summary(None), id="agent-tools-summary")
                    yield Button("Choose tools...", id="choose-tools")
                yield Static(
                    Text.assemble(
                        ("System Prompt ", "bold"),
                        (
                            "(optional) — paste your own, or leave empty to have one generated:",
                            "dim",
                        ),
                    ),
                    id="agent-prompt-label",
                )
                # A TextArea, not an Input: a system prompt is many lines, and
                # pasting into a single-line Input would flatten it.
                yield TextArea("", id="agent-prompt", soft_wrap=True)
            yield Static("", id="agent-create-hint")
            with Horizontal(id="modal-buttons"):
                yield Button("Create", id="do-create", variant="primary")
                yield Button("Cancel", id="cancel")

    def on_mount(self) -> None:
        animate_modal_screen(self)
        self.query_one("#agent-name", Input).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "cancel":
            self.dismiss(None)
        elif event.button.id == "do-create":
            self._submit()
        elif event.button.id == "choose-tools":
            self.app.push_screen(
                ToolPickerModal(
                    "Tools for the new subagent", _session_arsenal(self.app), self._tools
                ),
                callback=self._tools_chosen,
            )

    def _tools_chosen(self, result: dict | None) -> None:
        if result is None:
            return
        self._tools = result["tools"]
        self.query_one("#agent-tools-summary", Static).update(_tools_summary(self._tools))

    def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id != "agent-kind":
            return
        # The async form resolves the same tool names the in-process one does:
        # Nova's own tools from novacode_cli.tools, and MCP tools from the user's
        # MCP config (see async_agents/_mcp_tools). What it cannot do is ask a
        # question, so that is what the note warns about.
        note = self.query_one("#agent-async-note", Static)
        if event.value == "async":
            note.update(
                Text(
                    "Async: runs on the local agent server, so it keeps working after "
                    "you dispatch it. It gets the same tools as the in-process form, "
                    "but nobody can answer a question mid-run, and it needs the "
                    "agents-server extra (uv sync --extra agents-server).",
                    style="dim",
                )
            )
        else:
            note.update(Text(""))

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "agent-name":
            self.query_one("#agent-desc", Input).focus()
        elif event.input.id == "agent-desc":
            self._submit()

    def _submit(self) -> None:
        hint = self.query_one("#agent-create-hint", Static)
        try:
            name = self.query_one("#agent-name", Input).value.strip()
        except Exception:
            name = ""
        if not name:
            hint.update(Text("Agent name is required", style=themed("error")))
            return

        from novacode_cli.config.config import settings

        if not settings._is_valid_agent_name(name):
            hint.update(
                Text("Invalid name (use letters, numbers, hyphens, underscores)", style=themed("error"))
            )
            return

        try:
            desc = self.query_one("#agent-desc", Input).value.strip()
        except Exception:
            desc = ""
        if not desc:
            hint.update(Text("Description is required", style=themed("error")))
            return

        try:
            scope = self.query_one("#agent-scope", Select).value
        except Exception:
            scope = "global"

        try:
            color = self.query_one("#agent-color", Select).value
        except Exception:
            color = "#0ea5e9"

        try:
            system_prompt = self.query_one("#agent-prompt", TextArea).text.strip()
        except Exception:
            system_prompt = ""

        try:
            kind = self.query_one("#agent-kind", Select).value
        except Exception:
            kind = "sync"

        self.dismiss(
            {
                "name": name,
                "description": desc,
                "scope": scope,
                "color": color,
                "tools": self._tools,
                # "" means "generate one from the description".
                "system_prompt": system_prompt,
                # An async agent is served in the background by the agent server,
                # and is also still usable in-process, so this adds a capability
                # rather than choosing between two. Written as a bool so the
                # frontmatter reads `async: true` for a human editing it.
                "async": kind == "async",
            }
        )

    def action_cancel(self) -> None:
        self.dismiss(None)


class AgentsScreen(ModalScreen[None]):
    """Native subagents manager: list configured agents, view details, create or delete them.

    Reached by both ``/agents`` and ``/subagents``: an agent is one file either
    way, and ``async: true`` in its frontmatter is what makes it also run in the
    background on the agent server.
    """

    BINDINGS = [("escape", "close", "Close")]
    # Fixed height with the buttons docked: the details pane holds a whole
    # system prompt, and with height:auto it pushed Create/Delete off the modal.
    DEFAULT_CSS = """
    AgentsScreen #modal-box { height: 90%; }
    AgentsScreen #agents-list { height: 1fr; max-height: 100%; min-height: 3; }
    AgentsScreen #agent-detail-scroll {
        height: 2fr; background: $boost; border: round $accent 50%; padding: 0 1;
    }
    AgentsScreen #modal-buttons { dock: bottom; }
    """

    def __init__(self) -> None:
        super().__init__()
        self._agents: list[tuple[str, Path, str]] = []  # list of (name, path, scope)
        self._generating = False

    def compose(self) -> ComposeResult:
        with Vertical(id="modal-box"):
            yield Static(Text("Subagents Manager", style="bold"), id="modal-title")
            yield Static(Text("Configured Subagents:", style=themed("bold primary")), id="agents-section")
            yield OptionList(id="agents-list")
            yield Static(Text("Subagent Details:", style=themed("bold warning")), id="agent-detail-header")
            with VerticalScroll(id="agent-detail-scroll"):
                yield Static("", id="agent-detail-preview")
            yield Static("", id="agents-hint")
            with Horizontal(id="modal-buttons"):
                yield Button("Create", id="create", variant="primary")
                yield Button("Tools", id="edit-tools")
                yield Button("Delete", id="delete", variant="error")
                yield Button("Close", id="close")

    def on_mount(self) -> None:
        animate_modal_screen(self)
        self._reload()

    def _reload(self) -> None:
        from novacode_cli.config.config import settings

        try:
            self._agents = sorted(settings.get_all_agents(), key=lambda x: x[0].lower())
        except Exception:
            self._agents = []

        # Creating an agent generates its prompt with a model call, which takes a
        # while. Closing the screen meanwhile removes these widgets but leaves
        # `is_mounted` true for a moment, and the worker's final reload crashed
        # the whole app with NoMatches. Nothing to refresh if the list is gone.
        try:
            ol = self.query_one("#agents-list", OptionList)
            hint = self.query_one("#agents-hint", Static)
        except NoMatches:
            return
        keep = ol.highlighted
        ol.clear_options()

        if not self._agents:
            ol.add_option(Option("(no custom subagents found)"))
            self.query_one("#agent-detail-preview", Static).update(
                Text("No subagents are currently configured.", style="dim")
            )
            self.query_one("#delete", Button).disabled = True
            self.query_one("#edit-tools", Button).disabled = True
            hint.update(Text("Create one with the Create button", style="dim"))
            return

        self.query_one("#delete", Button).disabled = False
        self.query_one("#edit-tools", Button).disabled = False
        from novacode_cli.commands.agents_commands import agent_summary

        for name, path, scope in self._agents:
            desc, is_async = agent_summary(_agent_md(path))
            label = Text.assemble(
                (f"@{name} ", themed("bold success")),
                (" async ", themed("bold warning")) if is_async else (" sync ", "dim"),
                (f"· {scope} · ", "dim"),
                (desc, "dim"),
            )
            ol.add_option(Option(label))

        if keep is not None and 0 <= keep < len(self._agents):
            ol.highlighted = keep
        else:
            ol.highlighted = 0
        ol.focus()

        self._update_preview(ol.highlighted)
        hint.update(
            Text("Select an agent to see details · Create/Delete custom agents", style="dim")
        )

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        if event.option_list.id == "agents-list":
            self._update_preview(event.option_index)

    def _update_preview(self, idx: int | None) -> None:
        """Preview the highlighted agent.

        Scheduled as a worker rather than run inline: building the preview reads
        `agent.md` three times over (description, front matter, tools), and all of
        that is blocking filesystem work that must not run on the event loop.
        """
        self.run_worker(self._render_agent_preview(idx), group="agent-preview", exclusive=True)

    async def _render_agent_preview(self, idx: int | None) -> None:
        """Read the agent's files off the loop, then paint the preview."""
        import asyncio

        preview = self.query_one("#agent-detail-preview", Static)
        if idx is None or not self._agents or not (0 <= idx < len(self._agents)):
            preview.update("")
            return

        name, path, scope = self._agents[idx]
        agent_md = _agent_md(path)

        def _read() -> tuple[str, str, str, Any, bool]:
            """Every filesystem touch for this preview, on a worker thread."""
            from novacode_cli.agents.agent_file import agent_tools, read_agent
            from novacode_cli.agents.user_async_agents import is_async
            from novacode_cli.commands.agents_commands import agent_summary

            desc = ""
            system_prompt = ""
            color = ""
            runs_async = False
            try:
                desc, runs_async = agent_summary(agent_md)
                front, system_prompt = read_agent(agent_md)
                system_prompt = system_prompt.strip()
                color = str(front.get("color") or "")
                runs_async = is_async(front)
            except Exception as e:  # noqa: BLE001
                system_prompt = f"(error reading system prompt: {e})"
            try:
                chosen = agent_tools(agent_md.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                chosen = None
            return desc, system_prompt, color, chosen, runs_async

        desc, system_prompt, color, chosen, runs_async = await asyncio.to_thread(_read)

        preview_text = Text()
        preview_text.append("Name: ", style="bold")
        preview_text.append(f"@{name}\n", style=themed("bold success"))
        preview_text.append("Scope: ", style="bold")
        preview_text.append(
            f"{scope}\n", style=themed("bold warning") if scope == "project" else themed("bold primary")
        )
        if color:
            preview_text.append("Color: ", style="bold")
            preview_text.append(f"{color}\n", style=f"bold {color}")
        preview_text.append("Runs: ", style="bold")
        preview_text.append(
            "async - agent server, in the background\n"
            if runs_async
            else "in-process, same turn\n",
            style=themed("bold warning") if runs_async else "dim",
        )
        if desc:
            preview_text.append("Description: ", style="bold")
            preview_text.append(f"{desc}\n", style="dim")
        preview_text.append("Tools: ", style="bold")
        preview_text.append(f"{_tools_summary(chosen)}\n\n", style=themed("primary"))
        preview_text.append("System Prompt:\n", style="bold")
        preview_text.append(system_prompt, style="italic dim")

        preview.update(preview_text)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "close":
            self.dismiss(None)
        elif event.button.id == "create":
            if not self._generating:
                self.app.run_worker(self._create_agent(), group="create_agent", exclusive=True)
        elif event.button.id == "delete":
            if not self._generating:
                self._delete_agent()
        elif event.button.id == "edit-tools":
            if not self._generating:
                self._edit_tools()

    def _edit_tools(self) -> None:
        """Change the highlighted agent's tools (writes its agent.md).

        Runs as a worker because it reads `agent.md` first, and that read is
        blocking filesystem work; the picker is pushed once it is off the loop.
        """
        self.run_worker(self._edit_tools_worker(), group="agent-tools", exclusive=True)

    async def _edit_tools_worker(self) -> None:
        """Read the agent's current tools off the loop, then open the picker."""
        import asyncio

        idx = self.query_one("#agents-list", OptionList).highlighted
        if idx is None or not (0 <= idx < len(self._agents)):
            return
        name, path, _scope = self._agents[idx]
        agent_md = _agent_md(path)

        # Sentinel, not None: `agent_tools` may legitimately return a falsy value,
        # and the original aborted only when reading agent.md raised OSError.
        missing = object()

        def _read() -> Any:
            from novacode_cli.agents.agent_file import agent_tools

            try:
                return agent_tools(agent_md.read_text(encoding="utf-8"))
            except OSError:
                return missing

        current = await asyncio.to_thread(_read)
        if current is missing:
            return

        def _save(result: dict | None) -> None:
            if result is None:
                return
            try:
                from novacode_cli.agents.agent_file import set_agent_tools

                set_agent_tools(agent_md, result["tools"])
            except Exception as e:  # noqa: BLE001
                self.query_one("#agents-hint", Static).update(
                    Text(f"Could not save tools: {e}", style=themed("error"))
                )
                return
            self.app._agent_names_cache = None
            self._update_preview(idx)
            self.query_one("#agents-hint", Static).update(
                Text(
                    f"Tools for @{name}: {_tools_summary(result['tools'])} "
                    "(applies on the next turn)",
                    style=themed("success"),
                )
            )

        self.app.push_screen(
            ToolPickerModal(f"Tools for @{name}", _session_arsenal(self.app), current),
            callback=_save,
        )

    async def _create_agent(self) -> None:
        result = await self.app.push_screen_wait(AgentCreateModal())
        if result is not None:
            name = result["name"]
            desc = result["description"]
            scope = result["scope"]
            color = result["color"]

            from novacode_cli.config.config import settings

            def _locate() -> tuple[Path, bool]:
                if scope == "project":
                    agents_dir = settings.ensure_project_agents_dir()
                else:
                    agents_dir = settings.get_agents_root_dir()
                # New agents are flat files (Claude Code's form); an older
                # <name>/agent.md folder is the same agent, so it blocks the name too.
                agent_md = agents_dir / f"{name}.md"
                return agent_md, agent_md.exists() or (agents_dir / name).exists()

            # Directory creation and the existence checks hit the disk: not on the loop.
            agent_md, taken = await asyncio.to_thread(_locate)
            if taken:
                if self.is_mounted:
                    try:
                        hint = self.query_one("#agents-hint", Static)
                        hint.update(
                            Text(f"Agent '{name}' already exists in that scope.", style=themed("warning"))
                        )
                    except Exception:
                        pass
                self.app._log(Text(f"Agent '{name}' already exists in that scope.", style=themed("warning")))
                return

            # The user's own prompt, used as written; only an empty one is generated.
            system_prompt = (result.get("system_prompt") or "").strip()
            generate = not system_prompt

            self._generating = True
            if self.is_mounted:
                try:
                    self.query_one("#create", Button).disabled = True
                    self.query_one("#delete", Button).disabled = True
                except Exception:
                    pass

                if generate:
                    try:
                        hint = self.query_one("#agents-hint", Static)
                        hint.update(
                            Text(
                                f"Generating system prompt for @{name} using AI... Please wait.",
                                style=themed("bold primary"),
                            )
                        )
                    except Exception:
                        pass
            if generate:
                self.app._log(
                    Text(f"Generating system prompt for @{name} using AI...", style=themed("primary"))
                )

            try:
                if generate:
                    from novacode_cli.commands.agents_commands import (
                        _generate_agent_system_prompt,
                    )

                    system_prompt = await _generate_agent_system_prompt(name, desc)
                    if not system_prompt:
                        raise RuntimeError(
                            "AI generation of system prompt returned empty response."
                        )

                from novacode_cli.agents.agent_file import write_agent

                wants_async = bool(result.get("async"))
                # The key is written only for an async agent: an in-process agent is
                # the default, and `async: false` in every agent.md would be noise.
                front: dict[str, Any] = {
                    "color": color,
                    "description": desc,
                    "tools": result.get("tools"),
                }
                if wants_async:
                    front["async"] = True
                write_agent(agent_md, front, system_prompt)

                if wants_async:
                    self._notify_async_agents_changed()
                    extra = " It will also run on the agent server, in the background."
                else:
                    extra = ""

                if self.is_mounted:
                    try:
                        hint = self.query_one("#agents-hint", Static)
                        hint.update(
                            Text(
                                f"● Custom subagent '@{name}' created successfully!{extra}",
                                style=themed("success"),
                            )
                        )
                    except Exception:
                        pass
                self.app._log(
                    Text(f"● Custom subagent '@{name}' created successfully!{extra}", style=themed("success"))
                )
                self.app._agent_names_cache = None
            except Exception as e:
                if self.is_mounted:
                    try:
                        hint = self.query_one("#agents-hint", Static)
                        hint.update(Text(f"Failed to create agent: {e}", style=themed("error")))
                    except Exception:
                        pass
                self.app._log(Text(f"Failed to create agent: {e}", style=themed("error")))

            self._generating = False
            if self.is_mounted:
                try:
                    self.query_one("#create", Button).disabled = False
                    self.query_one("#delete", Button).disabled = False
                except Exception:
                    pass
                self._reload()

    def _notify_async_agents_changed(self) -> None:
        """Tell the launcher the set of async agents changed.

        The server registers graphs at startup, so a newly created (or deleted)
        async agent is only served once the server is planned again. The launcher
        stops and re-plans, and the next dispatch starts it with the new set.
        Never fatal: the agent still works in-process without any of this.
        """
        try:
            from novacode_cli.agents.server_launcher import (
                notify_user_async_agents_changed,
            )

            notify_user_async_agents_changed()
        except Exception:  # noqa: BLE001 — the async form is optional
            pass

    @work
    async def _delete_agent(self) -> None:
        if self._generating:
            return
        ol = self.query_one("#agents-list", OptionList)
        idx = ol.highlighted
        if idx is None or not self._agents or not (0 <= idx < len(self._agents)):
            return

        name, path, scope = self._agents[idx]
        ok = await self.app.push_screen_wait(
            ConfirmModal(
                f"Delete custom subagent '@{name}'?",
                Text(
                    "This will delete the agent's folder and prompt config. This cannot be undone."
                ),
            )
        )
        if ok:
            import shutil

            try:
                from novacode_cli.agents.user_async_agents import is_async, read_agent_safe

                was_async = await asyncio.to_thread(
                    lambda: is_async(read_agent_safe(_agent_md(path))[0])
                )
            except Exception:  # noqa: BLE001 — deleting must still work
                was_async = False

            def _remove() -> None:
                path.unlink() if path.is_file() else shutil.rmtree(path)

            try:
                await asyncio.to_thread(_remove)
                if was_async:
                    self._notify_async_agents_changed()
                self.app._log(Text(f"● Deleted subagent '@{name}'!", style=themed("success")))
                self.app._agent_names_cache = None
            except Exception as e:
                self.app._log(Text(f"Failed to delete subagent: {e}", style=themed("error")))
            self._reload()

    def action_close(self) -> None:
        if self._generating:
            return
        self.dismiss(None)


class SkillCreateModal(ModalScreen[dict | None]):
    """Modal dialog to collect inputs for creating a new custom skill."""

    BINDINGS = [("escape", "cancel", "Cancel")]

    def compose(self) -> ComposeResult:
        from novacode_cli.config.config import settings

        scope_options = [("Global (all projects)", "global")]
        if settings.project_root is not None:
            scope_options.append(("Project (current project only)", "project"))

        with Vertical(id="modal-box"):
            yield Static(Text("Create Custom Skill", style="bold"), id="modal-title")
            yield Static(
                Text("Skill Name (e.g. docker-deploy):", style="bold"), id="skill-name-label"
            )
            yield Input(
                placeholder="Name (letters, numbers, hyphens, underscores)", id="skill-name"
            )

            yield Static(Text("Specialization / Description:", style="bold"), id="skill-desc-label")
            yield Input(placeholder="Description (optional)", id="skill-desc")

            yield Static(Text("Storage Scope:", style="bold"), id="skill-scope-label")
            yield Select(scope_options, id="skill-scope", value="global")

            yield Static("", id="skill-create-hint")
            with Horizontal(id="modal-buttons"):
                yield Button("Create", id="do-create", variant="primary")
                yield Button("Cancel", id="cancel")

    def on_mount(self) -> None:
        animate_modal_screen(self)
        self.query_one("#skill-name", Input).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "cancel":
            self.dismiss(None)
        elif event.button.id == "do-create":
            self._submit()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "skill-name":
            self.query_one("#skill-desc", Input).focus()
        elif event.input.id == "skill-desc":
            self._submit()

    def _submit(self) -> None:
        hint = self.query_one("#skill-create-hint", Static)
        try:
            name = self.query_one("#skill-name", Input).value.strip()
        except Exception:
            name = ""
        if not name:
            hint.update(Text("Skill name is required", style=themed("error")))
            return

        from novacode_cli.skills.skill_creation import _validate_name

        is_valid, err = _validate_name(name)
        if not is_valid:
            hint.update(Text(f"Invalid name: {err}", style=themed("error")))
            return

        try:
            desc = self.query_one("#skill-desc", Input).value.strip()
        except Exception:
            desc = ""

        try:
            scope = self.query_one("#skill-scope", Select).value
        except Exception:
            scope = "global"

        self.dismiss(
            {
                "name": name,
                "description": desc,
                "scope": scope,
            }
        )

    def action_cancel(self) -> None:
        self.dismiss(None)


class _ArchivePickerModal(ModalScreen["Path | None"]):
    """Pick an archived skill to restore. Returns the archive dir, or None."""

    BINDINGS = [("escape", "cancel", "Cancel")]

    def __init__(self, archived: list[dict]) -> None:
        super().__init__()
        self._archived = archived

    def compose(self) -> ComposeResult:
        with Vertical(id="modal-box"):
            yield Static(Text("Restore Archived Skill", style="bold"), id="modal-title")
            yield Static(
                Text(
                    f"{len(self._archived)} archived skill(s). Select one to move "
                    "back into the skills folder.",
                    style="dim",
                )
            )
            yield OptionList(id="archive-list")
            with Horizontal(id="modal-buttons"):
                yield Button("Restore", id="do-restore", variant="primary")
                yield Button("Cancel", id="cancel")

    def on_mount(self) -> None:
        animate_modal_screen(self)
        ol = self.query_one("#archive-list", OptionList)
        for entry in self._archived:
            ol.add_option(Option(f"{entry['name']}  ({entry['path'].name})"))
        ol.focus()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self._choose(event.option_index)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "do-restore":
            ol = self.query_one("#archive-list", OptionList)
            self._choose(ol.highlighted)
        elif event.button.id == "cancel":
            self.dismiss(None)

    def _choose(self, index: int | None) -> None:
        if index is None or not (0 <= index < len(self._archived)):
            self.dismiss(None)
            return
        self.dismiss(self._archived[index]["path"])

    def action_cancel(self) -> None:
        self.dismiss(None)


class LearningScreen(ModalScreen[None]):
    """Browse exact learning revisions and decide on pending candidates."""

    DEFAULT_CSS = """
    LearningScreen #modal-box { width: 92%; max-width: 112; height: 90%; }
    LearningScreen #learning-list { height: 1fr; min-height: 5; }
    LearningScreen #learning-detail-scroll { height: 2fr; min-height: 8; }
    LearningScreen #learning-detail { height: auto; }
    LearningScreen #learning-message { height: auto; min-height: 1; }
    LearningScreen #modal-buttons { height: auto; }
    LearningScreen #modal-buttons Button { min-width: 10; }
    """

    BINDINGS = [
        ("escape", "close", "Close"),
        ("a", "approve", "Approve"),
        ("r", "reject", "Reject"),
        ("b", "rollback", "Rollback"),
        ("e", "evaluate", "Evaluate"),
    ]

    def __init__(self, agent_dir: Path, project: str) -> None:
        super().__init__()
        self._agent_dir = agent_dir
        self._project = project
        self._records: list[Any] = []
        self._evaluations: dict[str, dict | None] = {}
        self._busy = False

    def compose(self) -> ComposeResult:
        with Vertical(id="modal-box"):
            yield Static(Text("Learning proposals", style="bold"), id="modal-title")
            yield Static(
                "Select a revision to inspect it. Approval activates it on the next turn.",
                id="learning-intro",
            )
            yield OptionList(id="learning-list")
            with VerticalScroll(id="learning-detail-scroll"):
                yield Static("", id="learning-detail")
            yield Static("", id="learning-message")
            with Horizontal(id="modal-buttons"):
                yield Button("Approve (a)", id="learning-approve", variant="success")
                yield Button("Reject (r)", id="learning-reject", variant="error")
                yield Button("Rollback (b)", id="learning-rollback")
                yield Button("Evaluate (e)", id="learning-evaluate")
                yield Button("Refresh", id="learning-refresh")
                yield Button("Close", id="learning-close")

    async def on_mount(self) -> None:
        animate_modal_screen(self)
        await self._reload()

    async def _reload(self, *, keep_reference: str = "") -> None:
        from novacode_cli.commands.learning_handler import handle_learning_review
        from novacode_cli.hermes.ledger import LearningLedger

        try:
            # Import generated legacy artifacts through the same path as the
            # console command, then read structured revisions for this screen.
            await asyncio.to_thread(
                handle_learning_review,
                "review",
                agent_dir=self._agent_dir,
                project=self._project,
            )
            ledger = LearningLedger(self._agent_dir / "learning.sqlite3")
            self._records = await asyncio.to_thread(ledger.list, project=self._project)
            self._evaluations = await asyncio.to_thread(
                lambda: {r.reference: ledger.evaluation(r.reference) for r in self._records}
            )
        except (OSError, ValueError) as error:
            self._records = []
            self.query_one("#learning-message", Static).update(Text(str(error), style=themed("error")))
        options = self.query_one("#learning-list", OptionList)
        options.clear_options()
        selected = 0
        for index, record in enumerate(self._records):
            subject = record.target or record.applicability or "lesson"
            label = (
                f"{record.status.upper():<16} {record.kind:<14} {subject}  ·  {record.reference}"
            )
            options.add_option(Option(label))
            if record.reference == keep_reference:
                selected = index
        if self._records:
            options.highlighted = selected
            options.focus()
        else:
            options.add_option(Option("No learning proposals yet"))
        self._show_selected()

    def _selected(self) -> Any | None:
        index = self.query_one("#learning-list", OptionList).highlighted
        if index is not None and 0 <= index < len(self._records):
            return self._records[index]
        return None

    def _show_selected(self) -> None:
        record = self._selected()
        detail = self.query_one("#learning-detail", Static)
        if record is None:
            detail.update(
                Text("Completed coding tasks can propose lessons and skills here.", style="dim")
            )
        else:
            body = Text()
            body.append(f"{record.reference}  ·  {record.status}\n", style=themed("bold primary"))
            body.append(f"{record.kind}  ·  {record.scope}  ·  {record.origin}\n")
            body.append(f"Target: {record.target or record.applicability or 'general'}\n")
            if record.source_hash:
                body.append(f"Source hash: {record.source_hash}\n", style="dim")
            body.append("\nEvidence\n", style="bold")
            body.append("\n".join(record.evidence) or "No evidence supplied", style="dim")
            from novacode_cli.commands.learning_handler import evaluation_line

            result = self._evaluations.get(record.reference)
            verdict = (result or {}).get("verdict") or ""
            body.append("\n\nEvaluation\n", style="bold")
            body.append(
                evaluation_line(result),
                style={"pass": themed("success"), "fail": themed("warning")}.get(verdict, "dim"),
            )
            body.append("\n\nProposed change\n", style="bold")
            body.append(record.content)
            detail.update(body)
        status = record.status if record is not None else ""
        self.query_one("#learning-approve", Button).disabled = status != "candidate" or self._busy
        self.query_one("#learning-reject", Button).disabled = status != "candidate" or self._busy
        self.query_one("#learning-rollback", Button).disabled = (
            status not in {"approved", "applied"} or self._busy
        )
        self.query_one("#learning-evaluate", Button).disabled = (
            record is None or not self._evaluable(record) or self._busy
        )

    @staticmethod
    def _evaluable(record: Any) -> bool:  # noqa: ANN401
        from novacode_cli.hermes.candidate_eval import EVALUATED_KINDS

        return record.status == "candidate" and record.kind in EVALUATED_KINDS

    def action_evaluate(self) -> None:
        """Judge the selected candidate against the failures it cites (a model call).

        Runs as a worker: the judge can take a minute, and the screen must keep
        scrolling, selecting and closing meanwhile.
        """
        record = self._selected()
        if record is None or self._busy or not self._evaluable(record):
            return
        self._busy = True
        self._show_selected()
        self.query_one("#learning-message", Static).update(
            Text(f"Evaluating {record.reference}…", style="dim")
        )
        self.run_worker(self._evaluate(record), group="learning-evaluate", exclusive=True)

    async def _evaluate(self, record: Any) -> None:  # noqa: ANN401
        from novacode_cli.hermes.candidate_eval import evaluate_now

        message = self.query_one("#learning-message", Static)
        try:
            result = await evaluate_now(
                record.reference,
                agent_dir=self._agent_dir,
                project=self._project,
                model=getattr(getattr(self.app, "session_state", None), "_model", None),
            )
            message.update(Text(result, style=themed("success")))
        except (OSError, ValueError) as error:
            message.update(Text(str(error), style=themed("error")))
        finally:
            self._busy = False
            await self._reload(keep_reference=record.reference)

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        if event.option_list.id == "learning-list":
            self._show_selected()

    async def _decide(self, action: str) -> None:
        from novacode_cli.commands.learning_handler import handle_learning_review

        record = self._selected()
        if record is None or self._busy:
            return
        self._busy = True
        self._show_selected()
        try:
            message = await asyncio.to_thread(
                handle_learning_review,
                f"{action} {record.reference}",
                agent_dir=self._agent_dir,
                project=self._project,
            )
            self.query_one("#learning-message", Static).update(Text(message, style=themed("success")))
        except (OSError, ValueError) as error:
            self.query_one("#learning-message", Static).update(Text(str(error), style=themed("error")))
        finally:
            self._busy = False
            await self._reload()

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        action = event.button.id
        if action == "learning-close":
            self.dismiss(None)
        elif action == "learning-refresh":
            await self._reload()
        elif action in {"learning-approve", "learning-reject", "learning-rollback"}:
            await self._decide(action.removeprefix("learning-"))
        elif action == "learning-evaluate":
            self.action_evaluate()

    async def action_approve(self) -> None:
        await self._decide("approve")

    async def action_reject(self) -> None:
        await self._decide("reject")

    async def action_rollback(self) -> None:
        await self._decide("rollback")

    def action_close(self) -> None:
        self.dismiss(None)


class SkillsScreen(ModalScreen[None]):
    """Native skills manager: list/toggle/view installed skills, create new skills."""

    DEFAULT_CSS = """
    SkillsScreen #modal-box { width: 90%; max-width: 104; height: 90%; }
    SkillsScreen #skills-content { height: 1fr; min-height: 3; }
    SkillsScreen #skills-list { height: 1fr; min-height: 3; max-height: 100%; }
    SkillsScreen #skill-detail-preview { max-height: 8; }
    SkillsScreen #modal-buttons { height: auto; layout: grid; grid-size: 4; grid-columns: 1fr; grid-rows: 3; }
    SkillsScreen #modal-buttons Button { width: 100%; min-width: 0; }
    SkillsScreen.narrow #modal-buttons { grid-size: 2; }
    SkillsScreen.short #skill-detail-preview { max-height: 3; }
    """

    BINDINGS = [
        ("escape", "close", "Close"),
        ("space", "toggle", "Toggle on/off"),
        ("m", "manual", "Manual only"),
        ("delete", "delete", "Archive marked"),
    ]

    def __init__(self) -> None:
        super().__init__()
        self._generating = False
        # Which prefs file toggles are written to ("global" or "project").
        self._scope = "global"
        # Prune mode: skills marked for archiving (empty = not in prune mode).
        self._marked: set[str] = set()
        self._pruning = False

    def compose(self) -> ComposeResult:
        from novacode_cli.config.config import settings

        in_project = settings.project_root is not None

        with Vertical(id="modal-box"):
            yield Static(Text("Skills Manager", style="bold"), id="modal-title")
            with VerticalScroll(id="skills-content"):
                yield Static(Text("Installed Skills:", style=themed("bold primary")), id="skills-section")
                if in_project:
                    yield Select(
                        [("Global (all projects)", "global"), ("Project (this repo)", "project")],
                        id="skill-scope-toggle",
                        value="global",
                        allow_blank=False,
                    )
                yield OptionList(id="skills-list")
                yield Static(Text("Skill Details:", style=themed("bold warning")), id="skill-detail-header")
                yield Static("", id="skill-detail-preview", classes="preview-box")
                yield Static("", id="skills-hint")
            with Horizontal(id="modal-buttons"):
                yield Button("Pin to prompt", id="pin")
                yield Button("Reload", id="reload")
                yield Button("Toggle", id="toggle", variant="primary")
                yield Button("Manual", id="manual")
                yield Button("Prune", id="prune")
                yield Button("Restore", id="restore")
                yield Button("Create", id="create")
                yield Button("Close", id="close")

    def on_mount(self) -> None:
        animate_modal_screen(self)
        self._reload()

    def _reload(self, *, refresh_names: bool = True) -> None:
        if refresh_names:
            self.app._skill_names_cache = None
        names = self.app._get_skill_names()

        ol = self.query_one("#skills-list", OptionList)
        keep = ol.highlighted
        ol.clear_options()
        hint = self.query_one("#skills-hint", Static)

        if not names:
            ol.add_option(Option("(no skills found)"))
            self.query_one("#skill-detail-preview", Static).update(
                Text("No skills are currently installed.", style="dim")
            )
            hint.update(Text("Create one with the Create button", style="dim"))
            return

        if self._pruning:
            self._render_prune_rows(ol, names, keep, hint)
            return

        # Mark each skill on/off for the selected scope. [x] = on (passed to the
        # agent), [ ] = off (hidden). Per-scope view, mirroring the REPL board.
        from novacode_cli.skills import skills_prefs

        disabled = skills_prefs.load_disabled(skills_prefs.scope_path(self._scope))
        manual = skills_prefs.load_manual(skills_prefs.scope_path(self._scope))
        for name in names:
            on = name not in disabled
            row = Text()
            row.append("[x] " if on else "[ ] ", style=themed("bold success") if on else themed("bold error"))
            row.append(name, style=themed("bold warning") if on else "dim")
            if name in manual:
                row.append("  manual", style="dim italic")
            ol.add_option(Option(row))

        if keep is not None and 0 <= keep < len(names):
            ol.highlighted = keep
        else:
            ol.highlighted = 0
        ol.focus()

        self._update_preview(ol.highlighted)
        enabled_count = sum(1 for n in names if n not in disabled)
        hint.update(
            Text(
                f"{enabled_count}/{len(names)} enabled in {self._scope} · "
                "Space toggles · M hides it from the model (you run it with /name) · "
                "Pin adds $skill to your prompt · reload takes effect next turn",
                style="dim",
            )
        )

    def _render_prune_rows(
        self, ol: "OptionList", names: list[str], keep: int | None, hint: "Static"
    ) -> None:
        """Render the prune view: mark removable skills, flag bundled ones."""
        from novacode_cli.skills import prune as prune_mod

        prunable = {c["name"] for c in prune_mod.candidates() if c["prunable"]}

        for name in names:
            row = Text()
            if name not in prunable:
                row.append("    ", style="dim")
                row.append(name, style="dim")
                row.append("  (bundled — protected)", style="dim italic")
            else:
                marked = name in self._marked
                row.append("[x] " if marked else "[ ] ", style=themed("bold error") if marked else "dim")
                row.append(name, style=themed("bold error") if marked else "bold")
            ol.add_option(Option(row))

        if keep is not None and 0 <= keep < len(names):
            ol.highlighted = keep
        else:
            ol.highlighted = 0
        ol.focus()

        hint.update(
            Text(
                f"PRUNE MODE · {len(self._marked)} marked · "
                "Space marks · Delete archives marked · Esc cancels",
                style=themed("bold error"),
            )
        )

    def _enter_prune(self) -> None:
        """Switch the screen into prune mode."""
        self._pruning = True
        self._marked.clear()
        self._reload()

    def _exit_prune(self) -> None:
        """Leave prune mode without archiving anything."""
        self._pruning = False
        self._marked.clear()
        self._reload()

    def _archive_marked(self) -> None:
        """Archive every marked skill (soft delete), then refresh the screen."""
        if not self._marked:
            self.query_one("#skills-hint", Static).update(
                Text("Nothing marked — Space marks a skill first.", style=themed("warning"))
            )
            return
        from novacode_cli.skills import prune as prune_mod

        marked = sorted(self._marked)
        results = prune_mod.archive_many(marked)
        for _name, ok, msg in results:
            self.app._log(Text(("● " if ok else "✖ ") + msg, style=themed("success") if ok else themed("error")))

        done = sum(1 for _, ok, _ in results if ok)
        self._marked.clear()
        self._pruning = False
        self._reload()
        # A prune changes the installed set, so refresh the status bar the same
        # way a toggle does (the tick loop does not run while idle).
        self.app._skill_count_cache = None
        self.app._status_tail = None
        self.app._refresh_status()
        if done:
            self.app._log(
                Text(
                    f"Archived {done} skill(s). Restore them with the Restore button.",
                    style="dim",
                )
            )

    def _restore_archived(self) -> None:
        """Offer the archived skills and restore the chosen one.

        The counterpart to Prune: archived skills live outside the skills root,
        so they need an explicit entry point to come back. Without this the
        TUI's prune would be a one-way door.
        """
        from novacode_cli.skills import prune as prune_mod

        archived = prune_mod.list_archived_skills()
        if not archived:
            self.app._log(Text("No archived skills to restore.", style="dim"))
            return

        self.app.run_worker(self._pick_and_restore(archived), group="restore", exclusive=True)

    async def _pick_and_restore(self, archived: list[dict]) -> None:
        """Show an archive picker, then restore the selection."""
        from novacode_cli.skills import prune as prune_mod

        chosen = await self.app.push_screen_wait(_ArchivePickerModal(archived))
        if chosen is None or not self.is_mounted:
            return

        ok, msg = prune_mod.restore_skill(chosen)
        self.app._log(Text(("● " if ok else "✖ ") + msg, style=themed("success") if ok else themed("error")))
        if ok:
            self.app._skill_names_cache = None
            self.app._skill_count_cache = None
            self.app._status_tail = None
            self._reload()
            self.app._refresh_status()

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        if event.option_list.id == "skills-list":
            self._update_preview(event.option_index)

    def on_select_changed(self, event: Select.Changed) -> None:
        """Switch the scope whose prefs the toggles write to, and re-mark the list."""
        if event.select.id == "skill-scope-toggle" and isinstance(event.value, str):
            self._scope = event.value
            self._reload()

    def action_toggle(self) -> None:
        """In prune mode, mark/unmark; otherwise flip the skill on/off."""
        if self._pruning:
            self.action_mark()
            return

        ol = self.query_one("#skills-list", OptionList)
        idx = ol.highlighted
        names = self.app._get_skill_names()
        if idx is None or not names or not (0 <= idx < len(names)):
            return
        name = names[idx]

        from novacode_cli.skills import skills_prefs

        disabled = skills_prefs.load_disabled(skills_prefs.scope_path(self._scope))
        currently_on = name not in disabled
        try:
            skills_prefs.set_skill_enabled(name, enabled=not currently_on, scope=self._scope)
        except ValueError as e:  # no project for project scope — shouldn't happen via UI
            self.query_one("#skills-hint", Static).update(Text(str(e), style=themed("error")))
            return
        self._reload()
        # Reflect the new enabled count in the main status bar at once — the tick
        # loop doesn't refresh while idle, so push it here.
        self.app._skill_count_cache = None
        self.app._status_tail = None
        self.app._refresh_status()

    def action_manual(self) -> None:
        """Flip whether the model may see and load the highlighted skill."""
        if self._pruning:
            return
        idx = self.query_one("#skills-list", OptionList).highlighted
        names = self.app._get_skill_names()
        if idx is None or not names or not (0 <= idx < len(names)):
            return
        from novacode_cli.skills import skills_prefs

        name = names[idx]
        manual = name in skills_prefs.load_manual(skills_prefs.scope_path(self._scope))
        try:
            skills_prefs.set_skill_manual(name, manual=not manual, scope=self._scope)
        except ValueError as e:
            self.query_one("#skills-hint", Static).update(Text(str(e), style=themed("error")))
            return
        self._reload(refresh_names=False)

    def action_mark(self) -> None:
        """Toggle the highlighted skill's mark (prune mode only)."""
        if not self._pruning:
            return
        ol = self.query_one("#skills-list", OptionList)
        idx = ol.highlighted
        names = self.app._get_skill_names()
        if idx is None or not names or not (0 <= idx < len(names)):
            return
        name = names[idx]

        from novacode_cli.skills import prune as prune_mod

        prunable = {c["name"] for c in prune_mod.candidates() if c["prunable"]}
        if name not in prunable:
            self.query_one("#skills-hint", Static).update(
                Text(f"'{name}' is bundled and read-only.", style=themed("warning"))
            )
            return

        if name in self._marked:
            self._marked.discard(name)
        else:
            self._marked.add(name)
        self._reload()

    def action_delete(self) -> None:
        """Archive the marked skills, after a confirmation (prune mode only)."""
        if not self._pruning:
            return
        if not self._marked:
            self.query_one("#skills-hint", Static).update(
                Text("Nothing marked — Space marks a skill first.", style=themed("warning"))
            )
            return
        marked = sorted(self._marked)
        body = Text()
        body.append("Archive these skills?\n\n", style="bold")
        for name in marked:
            body.append(f"  • {name}\n")
        body.append(
            "\nThey are moved to the archive, not deleted — recover them any "
            "time with /skills restore.",
            style="dim",
        )
        self.app.run_worker(self._confirm_and_archive(marked, body), group="prune", exclusive=True)

    async def _confirm_and_archive(self, marked: list[str], body: "Text") -> None:
        """Ask for confirmation, then archive (never delete on one keystroke)."""
        confirmed = await self.app.push_screen_wait(ConfirmModal("Prune skills", body))
        if not confirmed:
            return
        if not self.is_mounted:
            return
        self._marked = set(marked)
        self._archive_marked()

    def _update_preview(self, idx: int | None) -> None:
        """Preview the highlighted skill.

        Runs as a worker: finding the SKILL.md walks several skill directories
        and then reads the file, all blocking filesystem work.
        """
        self.run_worker(self._render_skill_preview(idx), group="skill-preview", exclusive=True)

    async def _render_skill_preview(self, idx: int | None) -> None:
        """Locate and read the skill off the loop, then paint the preview."""
        import asyncio

        preview = self.query_one("#skill-detail-preview", Static)
        names = self.app._get_skill_names()
        if idx is None or not names or not (0 <= idx < len(names)):
            preview.update("")
            return

        skill_name = names[idx]

        def _read() -> tuple[str, str, str]:
            """Walk the skill dirs and read SKILL.md. Runs on a worker thread."""
            from pathlib import Path

            from novacode_cli.config.config import Settings, settings

            skill_path = None
            scope = "unknown"

            search_dirs = []
            try:
                search_dirs.append((settings.ensure_user_skills_dir(), "global"))
                search_dirs.append((settings.get_shared_skills_dir(), "global"))
            except Exception:
                pass
            try:
                claude_dir = Settings.get_global_claude_skills_dir()
                if claude_dir.exists():
                    search_dirs.append((claude_dir, "global"))
            except Exception:
                pass
            try:
                for d in settings.get_project_skills_dirs():
                    search_dirs.append((Path(d), "project"))
            except Exception:
                pass
            try:
                from novacode_cli.plugins.claude_plugins import plugin_skill_dirs

                for _pname, pd in plugin_skill_dirs():
                    search_dirs.append((Path(pd), "plugin"))
            except Exception:
                pass

            # Global → Claude → plugins → project; later sources win.
            search_dirs.sort(key=lambda item: item[1] == "project")
            for d, sc in reversed(search_dirs):
                if d and (d / skill_name / "SKILL.md").exists():
                    skill_path = d / skill_name / "SKILL.md"
                    scope = sc
                    break

            desc = ""
            instructions = ""
            if skill_path:
                try:
                    content = skill_path.read_text(encoding="utf-8")
                    if content.startswith("---"):
                        parts = content.split("---", 2)
                        if len(parts) >= 3:
                            instructions = parts[2].strip()
                            import yaml

                            metadata = yaml.safe_load(parts[1]) or {}
                            desc = str(metadata.get("description", ""))
                            optional = (metadata.get("metadata") or {}).get("include_tools", "")
                            if isinstance(optional, str) and optional:
                                instructions = f"Optional tools: {optional}\n\n" + instructions
                            from novacode_cli.skills.skills_prefs import effective_manual

                            if (
                                metadata.get("disable-model-invocation") is True
                                or skill_name in effective_manual()
                            ):
                                instructions = (
                                    f"Manual only: hidden from the model, run with /{skill_name}\n\n"
                                    + instructions
                                )
                    else:
                        instructions = content.strip()
                except Exception as e:
                    instructions = f"(error reading skill: {e})"
            else:
                instructions = "(SKILL.md file not found)"

            return scope, desc, instructions

        scope, desc, instructions = await asyncio.to_thread(_read)

        preview_text = Text()
        preview_text.append("Name: ", style="bold")
        preview_text.append(f"{skill_name}\n", style=themed("bold warning"))
        preview_text.append("Scope: ", style="bold")
        preview_text.append(
            f"{scope}\n", style=themed("bold warning") if scope == "project" else themed("bold primary")
        )
        if desc:
            preview_text.append("Description: ", style="bold")
            preview_text.append(f"{desc}\n\n", style="dim")
        preview_text.append("Instructions / Content:\n", style="bold")
        preview_text.append(
            instructions[:1000] + "..." if len(instructions) > 1000 else instructions,
            style="italic dim",
        )

        preview.update(preview_text)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "close":
            self.dismiss(None)
        elif event.button.id == "pin":
            names = self.app._get_skill_names()
            index = self.query_one("#skills-list", OptionList).highlighted
            if index is not None and 0 <= index < len(names):
                from novacode_cli.skills.skills_prefs import effective_disabled

                if names[index] not in effective_disabled():
                    self.dismiss(names[index])
                else:
                    self.query_one("#skills-hint", Static).update(
                        "Enable this skill before pinning it."
                    )
        elif event.button.id == "reload":
            self.run_worker(self._reload_from_disk(), group="skills-reload", exclusive=True)
        elif event.button.id == "toggle":
            self.action_toggle()
        elif event.button.id == "manual":
            self.action_manual()
        elif event.button.id == "prune":
            if self._pruning:
                self.action_delete()
            else:
                self._enter_prune()
        elif event.button.id == "restore":
            self._restore_archived()
        elif event.button.id == "create":
            if not self._generating:
                self.app.run_worker(self._create_skill(), group="create_skill", exclusive=True)

    async def _reload_from_disk(self) -> None:
        import asyncio

        from novacode_cli.skills.runtime import request_reload

        request_reload()
        self.app._skill_names_cache = await asyncio.to_thread(self.app._collect_skill_names)
        if not self.is_mounted:
            return
        self.app._skill_count_cache = None
        self.app._status_tail = None
        self._reload(refresh_names=False)
        self.app._refresh_status()

    async def _create_skill(self) -> None:
        result = await self.app.push_screen_wait(SkillCreateModal())
        if result is not None:
            name = result["name"]
            desc = result["description"]
            scope = result["scope"]

            from novacode_cli.config.config import settings

            if scope == "project":
                base_dir = settings.ensure_project_skills_dir()
            else:
                base_dir = settings.ensure_user_skills_dir(self.app.assistant_id)

            skill_dir = base_dir / name
            if await asyncio.to_thread(skill_dir.exists):
                if self.is_mounted:
                    try:
                        hint = self.query_one("#skills-hint", Static)
                        hint.update(Text(f"Skill '{name}' already exists.", style=themed("warning")))
                    except Exception:
                        pass
                self.app._log(Text(f"Skill '{name}' already exists.", style=themed("warning")))
                return

            self._generating = True
            if self.is_mounted:
                try:
                    self.query_one("#create", Button).disabled = True
                except Exception:
                    pass

                try:
                    hint = self.query_one("#skills-hint", Static)
                    hint.update(
                        Text(
                            f"Generating skill '{name}' using AI... Please wait.", style=themed("bold primary")
                        )
                    )
                except Exception:
                    pass
            self.app._log(Text(f"Generating skill '{name}' using AI...", style=themed("primary")))

            try:
                await asyncio.to_thread(skill_dir.mkdir, parents=True, exist_ok=True)

                from novacode_cli.skills.skill_creation import _generate_skill

                content = await _generate_skill(
                    name,
                    base_dir=base_dir,
                    description=desc if desc else None,
                )

                if content is None:
                    raise RuntimeError("AI generation returned empty response.")

                if self.is_mounted:
                    try:
                        hint = self.query_one("#skills-hint", Static)
                        hint.update(Text(f"● Skill '{name}' created successfully!", style=themed("success")))
                    except Exception:
                        pass
                self.app._log(Text(f"● Skill '{name}' created successfully!", style=themed("success")))
            except Exception as e:
                if self.is_mounted:
                    try:
                        hint = self.query_one("#skills-hint", Static)
                        hint.update(Text(f"Failed to create skill: {e}", style=themed("error")))
                    except Exception:
                        pass
                self.app._log(Text(f"Failed to create skill: {e}", style=themed("error")))

            self._generating = False
            if self.is_mounted:
                try:
                    self.query_one("#create", Button).disabled = False
                except Exception:
                    pass
                self._reload()

    def action_close(self) -> None:
        # In prune mode Esc backs out of the mode rather than closing the whole
        # manager, so a half-made selection is not a reason to lose the screen.
        if self._pruning:
            self._exit_prune()
            return
        self.dismiss(None)


class WikiScreen(ModalScreen[None]):
    """Native wiki manager: browse synthesized wiki pages, view details, ingest raw sources."""

    BINDINGS = [("escape", "close", "Close")]
    DEFAULT_CSS = """
    WikiScreen #modal-box { width: 90%; max-width: 110; height: 90%; }
    WikiScreen #wiki-content { height: 1fr; min-height: 3; }
    WikiScreen #wiki-detail-preview { max-height: 8; }
    WikiScreen.short #wiki-detail-preview { max-height: 3; }
    """

    def __init__(self) -> None:
        super().__init__()
        self._pages: list[tuple[str, str, str]] = []  # list of (topic, path, summary)
        self._sources: list[str] = []  # list of raw source paths
        self._active_tab = "pages"  # "pages" or "inbox"

    def compose(self) -> ComposeResult:
        with Vertical(id="modal-box"):
            yield Static(Text("Obsidian LLM Wiki Browser", style="bold"), id="modal-title")

            with VerticalScroll(id="wiki-content"):
                with Horizontal(id="wiki-tab-buttons"):
                    yield Button("Synthesized Pages", id="tab-pages", variant="primary")
                    yield Button("Web Clipper Inbox", id="tab-inbox")

                with Vertical(id="pages-container"):
                    yield Static(Text("Synthesized Pages:", style=themed("bold primary")), id="pages-header")
                    yield OptionList(id="wiki-pages-list")

                with Vertical(id="inbox-container"):
                    yield Static(Text("Clipper Inbox / raw:", style=themed("bold primary")), id="inbox-header")
                    yield OptionList(id="wiki-inbox-list")

                yield Static(Text("Preview:", style=themed("bold warning")), id="wiki-detail-header")
                yield Static("", id="wiki-detail-preview", classes="preview-box")
                yield Static("", id="wiki-hint")

            with Horizontal(id="modal-buttons"):
                yield Button("Ask About Page", id="ask-btn", variant="primary")
                yield Button("Ingest Selected", id="ingest-btn", variant="primary")
                yield Button("Refresh", id="refresh-btn")
                yield Button("Close", id="close")

    def on_mount(self) -> None:
        animate_modal_screen(self)
        self._reload()
        self._switch_tab("pages")

    def _reload(self) -> None:
        from novacode_cli.wiki.ingest import IngestEngine
        from novacode_cli.wiki.manager import WikiManager

        # Synthesized Pages
        try:
            mgr = WikiManager()
            mgr.ensure_structure()
            entries = mgr.read_index()
            self._pages = sorted(
                [(topic, info["path"], info.get("summary", "")) for topic, info in entries.items()],
                key=lambda x: x[0].lower(),
            )
        except Exception:
            self._pages = []

        # Clipper Inbox / raw sources
        try:
            engine = IngestEngine()
            self._sources = engine.list_raw_sources()
        except Exception:
            self._sources = []

        # Update lists
        ol_pages = self.query_one("#wiki-pages-list", OptionList)
        ol_pages.clear_options()
        for topic, path, summary in self._pages:
            label = Text.assemble(
                (f"{topic} ", "bold #7bb6ec"),
                (f"({path}) ", "dim"),
                (f"— {summary}" if summary else "", "dim"),
            )
            ol_pages.add_option(Option(label))
        if self._pages:
            ol_pages.highlighted = 0

        ol_inbox = self.query_one("#wiki-inbox-list", OptionList)
        ol_inbox.clear_options()
        for s in self._sources:
            label = Text(s, style=themed("bold success"))
            ol_inbox.add_option(Option(label))
        if self._sources:
            ol_inbox.highlighted = 0

        # Reset preview
        self._update_preview()

    def _switch_tab(self, tab: str) -> None:
        self._active_tab = tab
        if tab == "pages":
            self.query_one("#tab-pages", Button).variant = "primary"
            self.query_one("#tab-inbox", Button).variant = "default"
            self.query_one("#pages-container").display = True
            self.query_one("#inbox-container").display = False
            self.query_one("#ask-btn", Button).display = True
            self.query_one("#ingest-btn", Button).display = False
            try:
                self.query_one("#wiki-pages-list", OptionList).focus()
            except Exception:
                pass
        else:
            self.query_one("#tab-pages", Button).variant = "default"
            self.query_one("#tab-inbox", Button).variant = "primary"
            self.query_one("#pages-container").display = False
            self.query_one("#inbox-container").display = True
            self.query_one("#ask-btn", Button).display = False
            self.query_one("#ingest-btn", Button).display = True
            try:
                self.query_one("#wiki-inbox-list", OptionList).focus()
            except Exception:
                pass

        self._update_preview()

    def _update_preview(self) -> None:
        """Preview the selected wiki page or inbox source.

        Runs as a worker: both branches read a file (a wiki page, or a source
        document), which is blocking filesystem work.
        """
        if self.is_mounted:
            self._render_wiki_preview()

    @work(group="wiki-preview", exclusive=True)
    async def _render_wiki_preview(self) -> None:
        """Read the selected page/source off the loop, then paint the preview."""
        import asyncio

        preview = self.query_one("#wiki-detail-preview", Static)
        hint = self.query_one("#wiki-hint", Static)

        if self._active_tab == "pages":
            ol = self.query_one("#wiki-pages-list", OptionList)
            idx = ol.highlighted
            if idx is None and self._pages:
                idx = 0
            if idx is not None and 0 <= idx < len(self._pages):
                topic, path, summary = self._pages[idx]

                def _read_page() -> tuple[str, str]:
                    """Read the wiki page. Returns (markdown, error). Off-loop."""
                    from novacode_cli.wiki.manager import WikiManager

                    try:
                        return WikiManager().read_page(path), ""
                    except Exception as ex:
                        return "", str(ex)

                content, err = await asyncio.to_thread(_read_page)
                if err:
                    preview.update(Text(f"Error loading page: {err}", style=themed("error")))
                elif content:
                    preview.update(Text(content))
                else:
                    preview.update(Text("Could not load page content.", style=themed("error")))
                hint.update(Text("Press Ask About Page to query this page.", style="dim"))
            else:
                preview.update(Text("Select a page from the list to preview.", style="dim"))
                hint.update(Text(""))
        else:
            ol = self.query_one("#wiki-inbox-list", OptionList)
            idx = ol.highlighted
            if idx is None and self._sources:
                idx = 0
            if idx is not None and 0 <= idx < len(self._sources):
                source_path = self._sources[idx]

                def _read_source() -> tuple[str, str]:
                    """Resolve and read the source document. Returns (text, error)."""
                    from novacode_cli.wiki.ingest import IngestEngine

                    try:
                        engine = IngestEngine()
                        resolved = engine.resolve_source(source_path)
                        return resolved.read_text(encoding="utf-8"), ""
                    except Exception as ex:
                        return "", str(ex)

                content, err = await asyncio.to_thread(_read_source)
                if err:
                    preview.update(Text(f"Error loading source: {err}", style=themed("error")))
                else:
                    preview.update(Text(content))
                hint.update(Text("Press Ingest Selected to parse this source.", style="dim"))
            else:
                preview.update(Text("Select a source file to preview.", style="dim"))
                hint.update(Text(""))

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        self._update_preview()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if self._active_tab == "pages":
            self._ask_about_selected()
        else:
            self._ingest_selected()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "close":
            self.dismiss(None)
        elif event.button.id == "tab-pages":
            self._switch_tab("pages")
        elif event.button.id == "tab-inbox":
            self._switch_tab("inbox")
        elif event.button.id == "refresh-btn":
            self._reload()
        elif event.button.id == "ingest-btn":
            self._ingest_selected()
        elif event.button.id == "ask-btn":
            self._ask_about_selected()

    def _ingest_selected(self) -> None:
        ol = self.query_one("#wiki-inbox-list", OptionList)
        if ol.highlighted is not None and 0 <= ol.highlighted < len(self._sources):
            source_path = self._sources[ol.highlighted]
            self.dismiss(None)
            self.app._dispatch(f"/ingest {source_path}")

    def _ask_about_selected(self) -> None:
        ol = self.query_one("#wiki-pages-list", OptionList)
        if ol.highlighted is not None and 0 <= ol.highlighted < len(self._pages):
            topic, path, summary = self._pages[ol.highlighted]
            self.dismiss(None)
            inp = self.app.query_one("#prompt", Input)
            inp.value = f"/ask regarding [[{topic}]]: "
            inp.cursor_position = len(inp.value)
            inp.focus()

    def action_close(self) -> None:
        self.dismiss(None)


class HookCreateModal(ModalScreen[dict | None]):
    """Modal dialog to collect inputs for creating a new hook."""

    BINDINGS = [("escape", "cancel", "Cancel")]

    def compose(self) -> ComposeResult:
        with Vertical(id="modal-box"):
            yield Static(Text("Add New Hook", style="bold"), id="modal-title")
            yield Static(
                Text("Command to execute (e.g. python script.py):", style="bold"),
                id="hook-command-label",
            )
            yield Input(placeholder="e.g. python /path/to/script.py", id="hook-command")

            yield Static(
                Text("Events to subscribe to (comma-separated, blank for all):", style="bold"),
                id="hook-events-label",
            )
            yield Input(placeholder="e.g. session.start, tool.call", id="hook-events")
            yield Static(
                "Valid events: session.start, session.end, session.save, session.continue, "
                "model.switch, tool.call, tool.result, agent.message, user.message, error, "
                "remote.message, context.warning, compact, init.complete, notification",
                classes="modal-hint",
                id="events-help-text",
            )
            yield Static("", id="hook-create-hint")
            with Horizontal(id="modal-buttons"):
                yield Button("Save", id="do-save", variant="primary")
                yield Button("Cancel", id="cancel")

    def on_mount(self) -> None:
        animate_modal_screen(self)
        self.query_one("#hook-command", Input).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "cancel":
            self.dismiss(None)
        elif event.button.id == "do-save":
            self._submit()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "hook-command":
            self.query_one("#hook-events", Input).focus()
        elif event.input.id == "hook-events":
            self._submit()

    def _submit(self) -> None:
        hint = self.query_one("#hook-create-hint", Static)
        try:
            cmd_str = self.query_one("#hook-command", Input).value.strip()
        except Exception:
            cmd_str = ""
        if not cmd_str:
            hint.update(Text("Command is required", style=themed("error")))
            return

        # Check shell metacharacters
        _SHELL_METACHARACTERS = set("`$|;&")
        for c in _SHELL_METACHARACTERS:
            if c in cmd_str:
                hint.update(Text(f"Shell metacharacter '{c}' not allowed in command", style=themed("error")))
                return

        try:
            events_str = self.query_one("#hook-events", Input).value.strip()
        except Exception:
            events_str = ""
        events = []
        if events_str:
            events = [e.strip() for e in events_str.split(",") if e.strip()]
            # Validate events
            from novacode_cli.hooks import HookEvent

            valid_events = {
                getattr(HookEvent, attr)
                for attr in dir(HookEvent)
                if not attr.startswith("_") and isinstance(getattr(HookEvent, attr), str)
            }
            valid_events.add("notification")
            invalid_events = [e for e in events if e not in valid_events]
            if invalid_events:
                hint.update(Text(f"Invalid events: {', '.join(invalid_events)}", style=themed("error")))
                return

        self.dismiss({"command": cmd_str.split(), "events": events, "enabled": True})

    def action_cancel(self) -> None:
        self.dismiss(None)


class HooksScreen(ModalScreen[None]):
    """Native hooks manager: list, toggle, remove, test, add and reload hooks."""

    BINDINGS = [("escape", "close", "Close")]
    DEFAULT_CSS = """
    HooksScreen #modal-box { width: 90%; max-width: 110; height: 90%; }
    HooksScreen #hooks-content { height: 1fr; min-height: 3; }
    HooksScreen #hook-detail-preview { max-height: 8; }
    HooksScreen.short #hook-detail-preview { max-height: 3; }
    """

    def __init__(self) -> None:
        super().__init__()
        self._hooks: list[dict] = []

    def compose(self) -> ComposeResult:
        with Vertical(id="modal-box"):
            yield Static(Text("Hook Management", style="bold"), id="modal-title")
            with VerticalScroll(id="hooks-content"):
                yield Static(Text("Configured Hooks:", style=themed("bold primary")), id="hooks-section")
                yield OptionList(id="hooks-list")
                yield Static(Text("Hook Details:", style=themed("bold warning")), id="hook-detail-header")
                yield Static("", id="hook-detail-preview", classes="preview-box")
                yield Static("", id="hooks-hint")
            with Horizontal(id="modal-buttons"):
                yield Button("Add Hook", id="add", variant="primary")
                yield Button("Toggle Enable", id="toggle", variant="default")
                yield Button("Test Hook", id="test", variant="default")
                yield Button("Remove", id="remove", variant="error")
                yield Button("Reload", id="reload", variant="default")
                yield Button("Close", id="close")

    def on_mount(self) -> None:
        animate_modal_screen(self)
        self._reload()

    def _reload(self) -> None:
        from novacode_cli.hooks import _load_hooks

        try:
            self._hooks = _load_hooks()
        except Exception:
            self._hooks = []

        ol = self.query_one("#hooks-list", OptionList)
        keep = ol.highlighted
        ol.clear_options()
        hint = self.query_one("#hooks-hint", Static)

        if not self._hooks:
            ol.add_option(Option("(no hooks configured)"))
            self.query_one("#hook-detail-preview", Static).update(
                Text("No hooks are currently configured.", style="dim")
            )
            self.query_one("#toggle", Button).disabled = True
            self.query_one("#test", Button).disabled = True
            self.query_one("#remove", Button).disabled = True
            hint.update(Text("Create a hook with the Add Hook button", style="dim"))
            return

        self.query_one("#toggle", Button).disabled = False
        self.query_one("#test", Button).disabled = False
        self.query_one("#remove", Button).disabled = False

        for h in self._hooks:
            command = " ".join(h.get("command", []))
            events = ", ".join(h.get("events", ["<all>"]))
            enabled = h.get("enabled", True)
            status = "●" if enabled else "✖"
            status_style = themed("bold success") if enabled else themed("bold error")
            label = Text.assemble(
                (f"{status} ", status_style),
                (f"{command} ", themed("bold success")),
                (f"· {events}", "dim"),
            )
            ol.add_option(Option(label))

        if keep is not None and 0 <= keep < len(self._hooks):
            ol.highlighted = keep
        else:
            ol.highlighted = 0
        ol.focus()

        self._update_preview(ol.highlighted)
        hint.update(
            Text("Select a hook to see details · Add/Toggle/Test/Remove hooks", style="dim")
        )

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        if event.option_list.id == "hooks-list":
            self._update_preview(event.option_index)

    def _update_preview(self, idx: int | None) -> None:
        preview = self.query_one("#hook-detail-preview", Static)
        if idx is None or not self._hooks or not (0 <= idx < len(self._hooks)):
            preview.update("")
            return

        h = self._hooks[idx]
        command = " ".join(h.get("command", []))
        events = ", ".join(h.get("events", ["<all>"]))
        enabled = h.get("enabled", True)

        preview_text = Text()
        preview_text.append("Command: ", style="bold")
        preview_text.append(f"{command}\n", style=themed("bold success"))
        preview_text.append("Events: ", style="bold")
        preview_text.append(f"{events}\n", style=themed("primary"))
        preview_text.append("Status: ", style="bold")
        preview_text.append(
            "Enabled\n" if enabled else "Disabled\n", style=themed("bold success") if enabled else themed("bold error")
        )

        preview.update(preview_text)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "close":
            self.dismiss(None)
        elif event.button.id == "add":
            self._add_hook()
        elif event.button.id == "toggle":
            self._toggle_hook()
        elif event.button.id == "test":
            self._test_hook()
        elif event.button.id == "remove":
            self._remove_hook()
        elif event.button.id == "reload":
            self._reload_hooks()

    @work
    async def _add_hook(self) -> None:
        result = await self.app.push_screen_wait(HookCreateModal())
        if result is not None:
            from novacode_cli.commands.hooks_handler import _save_hooks

            self._hooks.append(result)
            ok = _save_hooks(self._hooks)
            self.app._log(
                Text(
                    f"● Hook added: {' '.join(result['command'])}"
                    if ok
                    else "Failed to save hook configuration",
                    style=themed("success") if ok else themed("error"),
                )
            )
            self._reload()

    @work
    async def _toggle_hook(self) -> None:
        ol = self.query_one("#hooks-list", OptionList)
        idx = ol.highlighted
        if idx is not None and 0 <= idx < len(self._hooks):
            h = self._hooks[idx]
            from novacode_cli.commands.hooks_handler import _save_hooks

            h["enabled"] = not h.get("enabled", True)
            ok = _save_hooks(self._hooks)
            action = "enabled" if h["enabled"] else "disabled"
            self.app._log(
                Text(
                    f"● Hook {action}: {' '.join(h['command'])}"
                    if ok
                    else "Failed to save hook configuration",
                    style=themed("success") if ok else themed("error"),
                )
            )
            self._reload()

    @work
    async def _test_hook(self) -> None:
        ol = self.query_one("#hooks-list", OptionList)
        idx = ol.highlighted
        if idx is not None and 0 <= idx < len(self._hooks):
            h = self._hooks[idx]
            command = h.get("command", [])
            self.app._log(Text(f"Testing hook: {' '.join(command)}...", style=themed("primary")))
            import time

            from novacode_cli.hooks import dispatch_hook

            test_payload = {
                "test": True,
                "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "message": "This is a test event",
            }
            try:
                await dispatch_hook("test", test_payload)
                self.app._log(
                    Text("● Test event fired successfully! Check hook logs.", style=themed("success"))
                )
            except Exception as e:
                self.app._log(Text(f"✖ Test failed: {e}", style=themed("error")))

    @work
    async def _remove_hook(self) -> None:
        ol = self.query_one("#hooks-list", OptionList)
        idx = ol.highlighted
        if idx is not None and 0 <= idx < len(self._hooks):
            h = self._hooks[idx]
            ok = await self.app.push_screen_wait(
                ConfirmModal(
                    f"Remove hook: {' '.join(h.get('command', []))}?",
                    Text("This will remove the hook from configuration. This cannot be undone."),
                )
            )
            if ok:
                from novacode_cli.commands.hooks_handler import _save_hooks

                removed = self._hooks.pop(idx)
                saved = _save_hooks(self._hooks)
                self.app._log(
                    Text(
                        f"● Removed hook: {' '.join(removed.get('command', []))}"
                        if saved
                        else "Failed to save hook configuration",
                        style=themed("success") if saved else themed("error"),
                    )
                )
                self._reload()

    def _reload_hooks(self) -> None:
        from novacode_cli.hooks import reload_hooks

        reload_hooks()
        self.app._log(Text("● Hooks configuration reloaded from disk", style=themed("success")))
        self._reload()

    def action_close(self) -> None:
        self.dismiss(None)


class ServersScreen(ModalScreen[None]):
    """Native dev servers manager: list servers, open in browser, stop them."""

    BINDINGS = [("escape", "close", "Close")]

    def __init__(self) -> None:
        super().__init__()
        self._servers: list[Any] = []

    def compose(self) -> ComposeResult:
        with Vertical(id="modal-box"):
            yield Static(Text("Dev Server Management", style="bold"), id="modal-title")
            yield Static(Text("Running Dev Servers:", style=themed("bold primary")), id="servers-section")
            yield OptionList(id="servers-list")
            yield Static(Text("Server Details:", style=themed("bold warning")), id="server-detail-header")
            yield Static("", id="server-detail-preview", classes="preview-box")
            yield Static("", id="servers-hint")
            with Horizontal(id="modal-buttons"):
                yield Button("Open in Browser", id="open-browser", variant="primary")
                yield Button("Stop Server", id="stop-server", variant="error")
                yield Button("Stop All Managed", id="stop-all", variant="error")
                yield Button("Close", id="close")

    def on_mount(self) -> None:
        animate_modal_screen(self)
        self._reload()

    def _reload(self) -> None:
        from novacode_cli.server_runner.dev_server import list_servers

        try:
            self._servers = list_servers(include_external=True)
        except Exception:
            self._servers = []

        ol = self.query_one("#servers-list", OptionList)
        keep = ol.highlighted
        ol.clear_options()
        hint = self.query_one("#servers-hint", Static)

        if not self._servers:
            ol.add_option(Option("(no dev servers running)"))
            self.query_one("#server-detail-preview", Static).update(
                Text("No dev servers are currently running.", style="dim")
            )
            self.query_one("#open-browser", Button).disabled = True
            self.query_one("#stop-server", Button).disabled = True
            self.query_one("#stop-all", Button).disabled = True
            hint.update(Text("Start a dev server via start_dev_server tool", style="dim"))
            return

        self.query_one("#open-browser", Button).disabled = False
        self.query_one("#stop-all", Button).disabled = False
        self.query_one("#stop-server", Button).disabled = False

        for s in self._servers:
            ext = s.pid == 0 and "external" in s.name
            status_style = themed("bold success") if s.status.value == "healthy" else themed("bold warning")
            pid_label = "external" if ext else f"PID {s.pid}"
            label = Text.assemble(
                (f"{s.name} ", themed("bold success")),
                (f" · {pid_label} · ", "dim"),
                (s.url, themed("primary")),
                (f" · {s.status.value}", status_style),
            )
            ol.add_option(Option(label))

        if keep is not None and 0 <= keep < len(self._servers):
            ol.highlighted = keep
        else:
            ol.highlighted = 0
        ol.focus()

        self._update_preview(ol.highlighted)
        hint.update(Text("Select a server to view details or perform actions", style="dim"))

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        if event.option_list.id == "servers-list":
            self._update_preview(event.option_index)

    def _update_preview(self, idx: int | None) -> None:
        preview = self.query_one("#server-detail-preview", Static)
        if idx is None or not self._servers or not (0 <= idx < len(self._servers)):
            preview.update("")
            return

        s = self._servers[idx]
        ext = s.pid == 0 and "external" in s.name

        preview_text = Text()
        preview_text.append("Name: ", style="bold")
        preview_text.append(f"{s.name}\n", style=themed("bold success"))
        preview_text.append("URL: ", style="bold")
        preview_text.append(f"{s.url}\n", style=themed("primary"))
        preview_text.append("Status: ", style="bold")
        status_style = themed("bold success") if s.status.value == "healthy" else themed("bold warning")
        preview_text.append(f"{s.status.value}\n", style=status_style)
        preview_text.append("PID: ", style="bold")
        preview_text.append(f"{'external' if ext else s.pid}\n", style="dim")
        preview_text.append("Command:\n", style="bold")
        preview_text.append(
            s.command if s.command else "(external server, command unknown)", style="italic dim"
        )

        preview.update(preview_text)
        # Disable stop server button for external servers
        self.query_one("#stop-server", Button).disabled = ext

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "close":
            self.dismiss(None)
        elif event.button.id == "open-browser":
            self._open_in_browser()
        elif event.button.id == "stop-server":
            self._stop_server()
        elif event.button.id == "stop-all":
            self._stop_all()

    def _open_in_browser(self) -> None:
        ol = self.query_one("#servers-list", OptionList)
        idx = ol.highlighted
        if idx is not None and 0 <= idx < len(self._servers):
            import webbrowser

            webbrowser.open(self._servers[idx].url)
            self.app._log(Text(f"● Opened {self._servers[idx].url}", style=themed("success")))

    @work
    async def _stop_server(self) -> None:
        ol = self.query_one("#servers-list", OptionList)
        idx = ol.highlighted
        if idx is not None and 0 <= idx < len(self._servers):
            s = self._servers[idx]
            if s.pid == 0 and "external" in s.name:
                return
            from novacode_cli.server_runner.dev_server import stop_server

            ok = await stop_server(pid=s.pid)
            self.app._log(
                Text(
                    f"● Stopped '{s.name}' (PID {s.pid})"
                    if ok
                    else f"Failed to stop server '{s.name}'",
                    style=themed("success") if ok else themed("error"),
                )
            )
            self._reload()

    @work
    async def _stop_all(self) -> None:
        from novacode_cli.process_manager import ProcessManager

        count = await ProcessManager.get_instance().stop_all()
        self.app._log(
            Text(
                f"● Stopped {count} managed server(s)" if count else "No managed servers to stop",
                style=themed("success") if count else themed("warning"),
            )
        )
        self._reload()

    def action_close(self) -> None:
        self.dismiss(None)


class RemoteScreen(ModalScreen[None]):
    """Native /remote screen: bridge status + start/stop/test, rendered as TUI
    components (the underlying logic is reused, but its output stays in-modal)."""

    BINDINGS = [("escape", "close", "Close")]
    DEFAULT_CSS = """
    RemoteScreen #remote-access-buttons { height: auto; }
    RemoteScreen #remote-access-buttons Button { margin-right: 1; }
    RemoteScreen #remote-access-hint { margin-top: 1; color: $text-muted; }
    RemoteScreen #remote-authorized-users { height: auto; color: $text-muted; }
    RemoteScreen #remote-phone-hint { color: $text-muted; }
    RemoteScreen #remote-qr-box { height: auto; max-height: 40; display: none; }
    RemoteScreen #remote-qr-box.shown { display: block; }
    RemoteScreen #remote-qr { width: auto; }
    RemoteScreen #modal-buttons {
        layout: grid; grid-size: 3; grid-columns: 1fr 1fr 1fr;
        grid-gutter: 1; height: auto;
    }
    RemoteScreen #modal-buttons Button { width: 1fr; min-width: 0; margin: 0; }
    """

    def __init__(
        self,
        session_state,
        sandbox_id: str | None = None,
        sandbox_type: str | None = None,
    ) -> None:
        super().__init__()
        self._ss = session_state
        self._sandbox_id = sandbox_id
        self._sandbox_type = sandbox_type

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="modal-box"):
            yield Static(Text("↗ Remote Bridges Status & Config", style="bold"), id="modal-title")
            with VerticalScroll(id="remote-status-container"):
                yield Static("", id="remote-status")
            yield Static(Text("Start / Connect Bridge", style="bold"), id="remote-section-title")
            yield Input(
                placeholder="Bot token / Root Dev Token (blank = saved)",
                password=True,
                id="remote-token",
            )
            yield Input(placeholder="Channel/Chat ID (blank = saved/auto)", id="remote-chat")
            yield Static(
                "Discord: sessions get their own threads in the configured text/forum channel. Grant Create Public Threads, Send Messages in Threads and Read Message History; Manage Threads supports locked threads.",
                id="discord-threads-hint",
            )
            yield Input(placeholder="Rootapp Bot ID (blank = saved)", id="rootapp-bot-id")
            yield Static(
                "Rootapp: install the SDK once with Setup Rootapp (Node.js 22+), then enter Dev Token, Bot ID and channel. Send /nova <prompt> in Root.",
                id="rootapp-hint",
            )
            yield Static(
                "Telegram: each Nova window gets a session topic. Enable Topics for the bot's private chat, or use a Topics-enabled group with Manage Topics permission.",
                id="remote-topics-hint",
            )
            yield Input(
                placeholder="NovaConnect relay address for the phone (blank = saved; none = this Wi-Fi only)",
                id="remote-relay",
            )
            yield Static(
                "Phone: Start Phone shows a QR code for the NovaConnect app. With a relay it works from "
                "any network; you are asked here before a phone is paired.",
                id="remote-phone-hint",
            )
            with VerticalScroll(id="remote-qr-box"):
                yield Static("", id="remote-qr")
            yield Static(
                "Sender access · authorize your personal user ID for the selected platform",
                id="remote-access-hint",
            )
            yield Select(
                [("Telegram", "telegram"), ("Discord", "discord"), ("Rootapp", "rootapp")],
                value="telegram",
                allow_blank=False,
                id="remote-access-platform",
            )
            yield Input(
                placeholder="Personal user ID (Root GUID or numeric chat account ID)",
                id="remote-user-id",
            )
            yield Static("", id="remote-authorized-users")
            with Horizontal(id="remote-access-buttons"):
                yield Button("Authorize", id="remote-authorize", variant="success")
                yield Button("Revoke", id="remote-revoke", variant="error")
            with Horizontal(id="modal-buttons"):
                yield Button("Start Discord", id="start-discord", variant="success")
                yield Button("Start Telegram", id="start-telegram", variant="success")
                yield Button("Start Rootapp", id="start-rootapp", variant="success")
                yield Button("Start Phone", id="start-mobile", variant="success")
                yield Button("Setup Rootapp", id="setup-rootapp")
                yield Button("Test", id="test")
                yield Button("Stop All", id="stop", variant="error")
                yield Button("Close", id="close")
            yield Static("", id="remote-result")

    def on_mount(self) -> None:
        animate_modal_screen(self)
        self._refresh()
        self.set_interval(2.0, self._refresh)

    def _refresh(self) -> None:
        from novacode_cli.remote.config import load_remote_config
        from novacode_cli.tui.app import _paint

        palette = cached_palette(self.app.get_theme(self.app.theme) or NOVA_TOKYO_NIGHT)
        mgr = getattr(self._ss, "_remote_bridge_manager", None)
        bridges = mgr.active_bridges if mgr is not None else []
        t = Text()
        if bridges:
            t.append("↗ Active Bridges:\n", style=f"bold {palette.accent}")
            for b in bridges:
                status = b.get("status", "")
                icon = "●" if status == "running" else ("✕" if "error" in status.lower() else "◷")
                bot = f" (@{b['bot_user']})" if b.get("bot_user") else ""
                platform = str(b["platform"]).capitalize()

                t.append("  ")
                status_color = (
                    palette.success
                    if status == "running"
                    else palette.error
                    if "error" in status.lower()
                    else palette.warning
                )
                t.append(icon, style=status_color)
                t.append(f" {platform}{bot}", style=f"bold {palette.text}")
                t.append(" — Chat: ")
                t.append(str(b["chat_id"]), style=palette.muted)
                t.append(" — Status: ")
                t.append(status, style=f"bold {status_color}")
                t.append("\n")
                for topic in b.get("session_topics", []):
                    t.append(f"    {topic['session_id']} → Topic {topic['topic_id']}\n")
                for thread in b.get("session_threads", []):
                    t.append(f"    {thread['session_id']} → Thread {thread['thread_id']}\n")
        else:
            t.append("◇ No bridges active.\n", style="dim italic")
        try:
            saved = load_remote_config()
        except Exception:  # noqa: BLE001
            saved = {}
        access_platform = self._access_platform()
        users = saved.get(access_platform, {}).get("allowed_user_ids", [])
        _paint(
            self.query_one("#remote-authorized-users", Static),
            Text(
                f"Authorized {access_platform.title()} users: "
                + (", ".join(map(str, users)) if users else "none")
            ),
        )
        if saved:
            t.append("\n▣ Saved Configurations:\n", style=f"bold {palette.accent}")
            if "rootapp" in saved:
                root = saved["rootapp"]
                t.append("  Rootapp", style=themed("bold success"))
                t.append(
                    f" · Token: {'configured' if root.get('token') else 'missing'} · Channel: {root.get('channel_id', '—')} · Bot: {root.get('bot_id', '—')}\n"
                )
            if "discord" in saved:
                d = saved["discord"]
                tok = "● Configured" if d.get("token") else "✖ Missing Token"
                tok_style = themed("success") if d.get("token") else themed("error")
                t.append("  Discord", style="bold #5865F2")  # Discord brand color
                t.append(" · Token: ")
                t.append(tok, style=tok_style)
                t.append(" · Channel: ")
                t.append(str(d.get("channel_id", "—")), style=themed("warning"))
                t.append("\n")
            if "telegram" in saved:
                tg = saved["telegram"]
                tok = "● Configured" if tg.get("token") else "✖ Missing Token"
                tok_style = themed("success") if tg.get("token") else themed("error")
                t.append("  Telegram", style="bold #24A1DE")  # Telegram brand color
                t.append(" · Token: ")
                t.append(tok, style=tok_style)
                t.append(" · Chat: ")
                t.append(str(tg.get("chat_id", "—")), style=themed("warning"))
                t.append("\n")
        t.append(
            "\nLive streaming: local TUI tasks and remote replies.\nAnswers and tool activity appear separately.",
            style="dim",
        )
        _paint(self.query_one("#remote-status", Static), t)

    def _build_args(self, platform: str) -> str:
        token = self.query_one("#remote-token", Input).value.strip()
        chat = self.query_one("#remote-chat", Input).value.strip()
        args = f"start {platform}"
        if token:
            args += f" --token {token}"
        if chat:
            args += (
                f" --channel {chat}" if platform in {"discord", "rootapp"} else f" --chat {chat}"
            )
        if platform == "rootapp":
            bot_id = self.query_one("#rootapp-bot-id", Input).value.strip()
            if bot_id:
                args += f" --bot-id {bot_id}"
        return args

    def _access_platform(self) -> str:
        value = self.query_one("#remote-access-platform", Select).value
        return value if value in {"telegram", "discord", "rootapp"} else "telegram"

    def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id == "remote-access-platform" and self.is_mounted:
            self._refresh()

    @work
    async def _run_remote(self, args: str) -> None:
        from novacode_cli.commands.commands import handle_command
        from novacode_cli.config.config import console as _c

        self.query_one("#remote-result", Static).update(Text("Working…", style="dim"))
        app = self.app
        try:
            with _c.capture() as cap:
                await handle_command(
                    f"/remote {args}",
                    app.agent,  # type: ignore
                    app.token_tracker,  # type: ignore
                    self._ss,
                    app.assistant_id,  # type: ignore
                    model_name=app.model_name,  # type: ignore
                    image_tracker=app.image_tracker,  # type: ignore
                    sandbox_id=self._sandbox_id,
                    sandbox_type=self._sandbox_type,
                )
            out = cap.get().strip()
        except Exception as ex:  # noqa: BLE001
            out = f"Error: {ex}"
        # Native one-line result: take the last meaningful line, color by outcome.
        plain = Text.from_ansi(out).plain.strip()
        last = next(
            (ln.strip() for ln in reversed(plain.splitlines()) if ln.strip()),
            "Done",
        )
        errored = any(x in plain for x in ("❌", "✗", "Error", "error", "No "))
        self.query_one("#remote-result", Static).update(
            Text(last, style=themed("error") if errored else themed("success"))
        )
        if args.startswith("start mobile"):
            self._show_pairing(plain)
        ensure_consumer = getattr(self.app, "_ensure_remote_consumer", None)
        if ensure_consumer is not None:
            ensure_consumer()
        self._refresh()

    def _show_pairing(self, output: str) -> None:
        """The phone's pairing QR code and link, drawn in the dialog."""
        from novacode_cli.commands.mobile_remote import pairing_qr

        link = next(
            (
                line.strip()
                for line in output.splitlines()
                if line.strip().startswith(("novaconnect://pair?", "http://")) and (
                    "novaconnect://" in line or "#token=" in line
                )
            ),
            None,
        )
        box = self.query_one("#remote-qr-box", VerticalScroll)
        if link is None:
            box.set_class(False, "shown")
            return
        code = pairing_qr(link)
        relay = link.startswith("novaconnect://")
        body = Text()
        body.append(
            "Scan with the NovaConnect app"
            + (" (any network). The code works once, for 5 minutes.\n" if relay else " (same Wi-Fi).\n"),
            style="bold",
        )
        if code:
            body.append(code + "\n", style="")
        body.append(link, style="dim")
        self.query_one("#remote-qr", Static).update(body)
        box.set_class(True, "shown")

    def _phone_args(self) -> str:
        relay = self.query_one("#remote-relay", Input).value.strip()
        return f"start mobile --relay {relay}" if relay else "start mobile"

    def on_button_pressed(self, event: Button.Pressed) -> None:
        bid = event.button.id
        if bid == "close":
            self.dismiss(None)
        elif bid == "start-mobile":
            self._run_remote(self._phone_args())
        elif bid == "start-discord":
            self._run_remote(self._build_args("discord"))
        elif bid == "start-telegram":
            self._run_remote(self._build_args("telegram"))
        elif bid == "start-rootapp":
            self._run_remote(self._build_args("rootapp"))
        elif bid == "setup-rootapp":
            self._run_remote("setup rootapp")
        elif bid == "test":
            self._run_remote("test")
        elif bid == "stop":
            self._run_remote("stop")
        elif bid in {"remote-authorize", "remote-revoke"}:
            user_id = self.query_one("#remote-user-id", Input).value.strip()
            platform = self._access_platform()
            from novacode_cli.commands.rootapp_remote import valid_root_id

            valid = (
                valid_root_id(user_id)
                if platform == "rootapp"
                else bool(re.fullmatch(r"[1-9][0-9]*", user_id))
            )
            if not valid:
                self.query_one("#remote-result", Static).update(
                    Text(f"Enter a valid {platform.title()} user ID.", style=themed("error"))
                )
                return
            action = "allow-user" if bid == "remote-authorize" else "deny-user"
            self._run_remote(f"{action} {platform} {user_id}")

    def action_close(self) -> None:
        self.dismiss(None)


class BackgroundTasksScreen(ModalScreen[dict | None]):
    """The Background Tasks panel: live list + actions.

    Acts on the registry directly for terminate/restart/clear (keeps the panel
    open); dismisses with a result for copy/logs, which need the running app.
    """

    BINDINGS = [
        ("escape", "cancel", "Close"),
        ("t", "terminate", "Terminate"),
        ("r", "restart", "Restart"),
        ("l", "logs", "Logs"),
        ("c", "copy", "Copy cmd"),
        ("x", "clear", "Clear done"),
    ]
    DEFAULT_CSS = """
    BackgroundTasksScreen #modal-box { width: 90%; max-width: 110; height: 90%; }
    BackgroundTasksScreen #tasks-list { height: 1fr; min-height: 3; max-height: 100%; }
    """

    def __init__(self, *, extra_tasks=None, clear_extra=None, registry=None) -> None:
        super().__init__()
        self._tasks: list[Any] = []
        self._row_signatures: dict[int, str] = {}
        # Built rows by task id: a rebuild reuses unchanged ones, whose wrapped
        # text Textual has already cached.
        self._options: dict[str, tuple[str, Option]] = {}
        # Mirror of the OptionList's row order, by task id ("_" = placeholder).
        self._row_option_ids: list[str] = []
        self._extra_tasks = extra_tasks or (lambda: [])
        self._clear_extra = clear_extra or (lambda: None)
        self._task_registry = registry
        self._ticker = None
        self._registry_observer = None
        self._events_dirty = False
        self._event_flush_timer = None

    def compose(self) -> ComposeResult:
        with Vertical(id="modal-box"):
            yield Static(Text("Background Tasks", style="bold"), id="modal-title")
            yield OptionList(id="tasks-list")
            yield Static(
                Text(
                    "↑/↓ select · [t]erminate · [r]estart · [l]ogs · [c]opy cmd · [x] clear done · Esc close",
                    style="dim",
                ),
                id="tasks-hint",
            )

    def on_mount(self) -> None:
        self._fit_height()
        self._refresh()
        # Runtime strings tick at 1 Hz only while rows exist; new/finished
        # tasks arrive through the registry observer instead of the clock.
        self._ticker = self.set_interval(1.0, self._refresh, pause=not self._tasks)
        registry = self._registry()
        if hasattr(registry, "add_observer"):
            self._registry_observer = self._on_registry_event
            registry.add_observer(self._registry_observer)

    def on_unmount(self) -> None:
        """Detach the registry observer; the modal no longer refreshes."""
        if self._registry_observer is not None:
            self._registry().remove_observer(self._registry_observer)
            self._registry_observer = None

    def _on_registry_event(self, event: str, job: Any) -> None:
        """Registry events arrive on the background-loop thread.

        ``output`` fires per log chunk with no consumers here — dropping it
        keeps a chatty build from flooding the UI loop; every other event
        changes a row's text or the row set.
        """
        if event == "output":
            return
        self.app._post_to_ui(self._mark_events_dirty)

    def _mark_events_dirty(self) -> None:
        """Throttle event refreshes: leading-edge now, then at most 4/s.

        A storm posts dozens of events per second and each uncoalesced
        refresh re-rendered the whole modal (~7 ms of compositor work
        measured), burning a fifth of the frame budget while the panel sat
        open over a busy registry.
        """
        if self._event_flush_timer is None:
            self._refresh()
            self._event_flush_timer = self.set_timer(0.25, self._close_event_window)
            return
        self._events_dirty = True

    def _close_event_window(self) -> None:
        # A trailing refresh opens the next window, or a steady storm would run
        # leading + trailing edges in each one (twice the intended rate).
        dirty = self._events_dirty
        self._flush_event_refresh()
        if dirty:
            self._event_flush_timer = self.set_timer(0.25, self._close_event_window)

    def _flush_event_refresh(self) -> None:
        self._event_flush_timer = None
        if self._events_dirty:
            self._events_dirty = False
            self._refresh()

    def on_resize(self) -> None:
        self._fit_height()

    def _fit_height(self) -> None:
        compact = self.size.height < 22
        self.set_class(compact, "tasks-short")
        try:
            hint = self.query_one("#tasks-hint", Static)
        except NoMatches:
            return
        hint.update(
            Text(
                "↑/↓ · t stop · l logs · Esc"
                if compact
                else "↑/↓ select · [t]erminate · [r]estart · [l]ogs · [c]opy cmd · [x] clear done · Esc close",
                style="dim",
            )
        )

    def _registry(self):
        if self._task_registry is not None:
            return self._task_registry
        from novacode_cli.shell.jobs import get_registry

        return get_registry()

    def _refresh(self) -> None:
        from novacode_cli.shell.jobs import fmt_runtime

        registry = self._registry()
        if hasattr(registry, "refresh"):
            registry.refresh()
        ol = self.query_one("#tasks-list", OptionList)
        keep = ol.highlighted
        selected = self._selected() if ol.option_count else None
        selected_id = selected.task_id if selected is not None else None
        previous_ids = [task.task_id for task in self._tasks]
        self._tasks = sorted(
            [*self._registry().list_jobs(), *self._extra_tasks()],
            key=lambda task: task.status != "running",
        )
        new_ids = [task.task_id for task in self._tasks]
        same_rows = previous_ids == new_ids and bool(self._tasks)
        in_place = same_rows
        if not in_place:
            # Self._tasks is already the new list here; the incremental
            # helper decides from the widget mirror whether removals and
            # terminal appends can be expressed in place.
            in_place = self._update_rows_incrementally(new_ids)
        if in_place:
            self._row_option_ids = list(new_ids)
        else:
            ol.clear_options()
            self._row_signatures.clear()
            self._row_option_ids = []
        if self._ticker is not None:
            # Live runtimes need the clock only while rows exist; new and
            # finished tasks arrive through the registry observer.
            if self._tasks:
                self._ticker.resume()
            else:
                self._ticker.pause()
        running = sum(task.status == "running" for task in self._tasks)
        from novacode_cli.tui.app import _paint

        # One line whose width almost never changes: skip the full-screen
        # layout Static.update would schedule every tick.
        _paint(
            self.query_one("#modal-title", Static),
            Text(f"Background Tasks · {running} running", style="bold"),
        )
        if not self._tasks:
            ol.add_option(Option("No background tasks."))
            self._row_option_ids = ["_"]
        else:
            style = {"running": themed("primary"), "done": themed("success"), "failed": themed("error"), "terminated": themed("warning")}
            # A rebuild adds every row in one call: per-row add_option re-ran
            # the list's line cache and scroll-size update once per row.
            rebuilt: list[Option] = []
            for index, t in enumerate(self._tasks):
                line = Text()
                line.append(f"{t.status_glyph()} ", style=style.get(t.status, "white"))
                line.append(f"{t.task_id}  ", style="bold")
                line.append(f"{t.command[:44]}", style="white")
                state = t.status + (f" · exit {t.exit_code}" if t.exit_code is not None else "")
                line.append(f"\n   {state} · {fmt_runtime(t.runtime())}", style="dim")
                if in_place:
                    # Completed rows never change text: with many retained
                    # jobs, skipping unchanged prompts keeps the tick at
                    # near-zero OptionList churn. (Signatures are index-keyed
                    # and cleared on every membership change.)
                    if self._row_signatures.get(index) == line.plain:
                        continue
                    self._row_signatures[index] = line.plain
                    ol.replace_option_prompt_at_index(index, line)
                else:
                    self._row_signatures[index] = line.plain
                    cached = self._options.get(t.task_id)
                    # Running rows are replaced in place every tick, so never reuse.
                    if t.status == "running" or cached is None or cached[0] != line.plain:
                        cached = self._options[t.task_id] = (line.plain, Option(line))
                    rebuilt.append(cached[1])
            if rebuilt:
                ol.add_options(rebuilt)
            self._row_option_ids = list(new_ids)
        if self._tasks and keep is not None:
            ol.highlighted = next(
                (index for index, task in enumerate(self._tasks) if task.task_id == selected_id),
                min(keep, len(self._tasks) - 1),
            )

    def _update_rows_incrementally(self, new_ids: list[str]) -> bool:
        """Apply a membership change to the OptionList without rebuilding it.

        Handles removals (a job finished and was evicted, or Clear done) and
        terminal additions (a job finished: the stable sort moves it to the
        bottom, which the widget can express as one removal plus one append).
        Returns False — the caller then rebuilds — whenever the widget cannot
        express the change: a new *running* row sorts above existing rows and
        this OptionList has no insert-at-index, and any reorder of retained
        rows would need one too. Keeping the rows in place also keeps the
        keyboard selection, which a rebuild only approximates.
        """
        old = self._row_option_ids
        if not old or "_" in old:
            return False
        old_set, new_set = set(old), set(new_ids)
        if len(old_set) != len(old) or len(new_set) != len(new_ids):
            return False  # duplicate ids would break the index math
        retained_old = [task_id for task_id in old if task_id in new_set]
        retained_new = [task_id for task_id in new_ids if task_id in old_set]
        if retained_old != retained_new:
            return False
        added = [task_id for task_id in new_ids if task_id not in old_set]
        if added:
            tasks_by_id = {task.task_id: task for task in self._tasks}
            if any(tasks_by_id[task_id].status == "running" for task_id in added):
                return False
        ol = self.query_one("#tasks-list", OptionList)
        current = list(old)
        for task_id in [task_id for task_id in old if task_id not in new_set]:
            index = current.index(task_id)
            ol.remove_option_at_index(index)
            current.pop(index)
        for task_id in added:
            ol.add_option(Option(Text()))  # prompt filled in by the render pass
            current.append(task_id)
        self._row_option_ids = current
        self._row_signatures.clear()
        return True

    def _selected(self):
        ol = self.query_one("#tasks-list", OptionList)
        idx = ol.highlighted
        if idx is None or not (0 <= idx < len(self._tasks)):
            return None
        return self._tasks[idx]

    def action_terminate(self) -> None:
        t = self._selected()
        if t is not None:
            if hasattr(t, "id"):
                self._registry().terminate(t.id)
            elif t.worker is not None:
                t.worker.cancel()
            else:
                self.notify("Cancel remote subagents using cancel_async_task.")
            self._refresh()

    def action_restart(self) -> None:
        t = self._selected()
        if t is not None:
            if hasattr(t, "id"):
                self._registry().restart(t.id)
            else:
                self.notify("Submit the agent prompt again with Ctrl+B to restart it.")
            self._refresh()

    def action_clear(self) -> None:
        self._registry().clear_completed()
        self._clear_extra()
        self._refresh()

    def action_logs(self) -> None:
        t = self._selected()
        if t is not None:
            self.dismiss({"action": "logs", "task_id": t.task_id})

    def action_copy(self) -> None:
        t = self._selected()
        if t is not None:
            self.dismiss({"action": "copy", "command": t.command})

    def action_cancel(self) -> None:
        self.dismiss(None)


class SubagentPreviewScreen(ModalScreen[None]):
    """What one subagent is doing, drawn with the main page's own widgets.

    The agent's prose is a ``ChatMessage`` under its name and each tool call is the
    ``CodeModePanel`` row the main transcript shows, completed once its result
    arrives, so a call reads the same here as it does there. Polls a snapshot
    rather than being pushed to: the app keeps collecting a row's activity whether
    or not anyone is watching it.
    """

    BINDINGS = [("escape", "close", "Close"), ("ctrl+o", "expand", "Expand output")]
    # A page, not a dialog: it fills the screen. Its ids are its own so the app's
    # #modal-box rules, which outrank any DEFAULT_CSS, cannot shrink it into a box.
    DEFAULT_CSS = """
    SubagentPreviewScreen #preview-page { width: 100%; height: 100%; background: $background; }
    SubagentPreviewScreen #preview-head { height: auto; padding: 0 2; background: $surface; }
    SubagentPreviewScreen #preview-scroll { height: 1fr; padding: 0 2; }
    SubagentPreviewScreen #preview-body { height: auto; }
    SubagentPreviewScreen #preview-hint { height: auto; padding: 0 2; color: $text-muted; }
    """

    def __init__(self, snapshot: Any, *, label: Text | None = None, palette: Any = None) -> None:
        """``snapshot()`` returns ``(title, task, preview entries[, tool details])``.

        ``label`` heads each of the agent's messages, as its name does on the main
        page. ``palette`` colours the notes from the active theme.
        """
        super().__init__()
        self._snapshot = snapshot
        self._label = label
        self._palette = palette
        self._state: Any = None
        self._busy = False
        self._expanded = False
        # What is mounted: each block's key and signature, and its widget.
        self._keys: list = []
        self._sigs: list = []
        self._widgets: list = []

    def compose(self) -> ComposeResult:
        with Vertical(id="preview-page"):
            yield Static("", id="preview-head")
            with VerticalScroll(id="preview-scroll"):
                yield Vertical(id="preview-body")
            hint = "ctrl+o · expand or fold every tool's output     Esc · back to the session"
            yield Static(Text(hint, style="dim"), id="preview-hint")

    async def on_mount(self) -> None:
        await self._refresh()
        self.set_interval(0.5, self._refresh)

    async def _refresh(self) -> None:
        if self._busy:  # A slow mount must not be overtaken by the next tick.
            return
        self._busy = True
        try:
            await self._sync()
        finally:
            self._busy = False

    async def _sync(self) -> None:
        from novacode_cli.core.subagent_tasks import PreviewBlock, preview_blocks

        title, task, entries, *rest = self._snapshot()
        details = rest[0] if rest else {}
        self.query_one("#preview-head", Static).update(title)
        state = (task, list(entries), [(cid, d.done) for cid, d in details.items()])
        if state == self._state:
            return
        self._state = state
        blocks = preview_blocks(entries)
        if task:
            blocks.insert(0, PreviewBlock(("task", 0), "task", task))
        if not blocks:
            blocks = [PreviewBlock(("empty", 0), "empty", "No activity yet.")]
        keys = [block.key for block in blocks]
        sigs = [(block.text, block.outcome) for block in blocks]
        body = self.query_one("#preview-body", Vertical)
        scroll = self.query_one("#preview-scroll", VerticalScroll)
        # Follow the output unless the reader has scrolled back to read.
        follow = scroll.scroll_offset.y >= scroll.max_scroll_y - 1
        if keys[: len(self._keys)] != self._keys:  # Not an extension of what is shown.
            await body.remove_children()
            self._keys, self._sigs, self._widgets = [], [], []
        for index, widget in enumerate(self._widgets):
            if sigs[index] != self._sigs[index]:
                self._update(widget, blocks[index], details)
        fresh = [self._build(block, details) for block in blocks[len(self._widgets) :]]
        if fresh:
            await body.mount(*fresh)
        self._keys, self._sigs, self._widgets = keys, sigs, [*self._widgets, *fresh]
        if follow:
            scroll.scroll_end(animate=False)

    def _note(self, block: Any) -> Text:  # noqa: ANN401 - A PreviewBlock.
        dim = getattr(self._palette, "dim", "dim")
        fail = getattr(self._palette, "tool_fail", "red")
        if block.kind == "empty":
            return Text(f"  {block.text}", style=dim)
        style = fail if block.kind == "error" else dim
        return Text.assemble(("  ⎿ ", dim), (block.text.strip(), style))

    def _build(self, block: Any, details: dict) -> Widget:  # noqa: ANN401 - A PreviewBlock.
        from novacode_cli.tui.widgets import CachedMarkdown as Markdown
        from novacode_cli.tui.widgets import ChatMessage

        if block.kind == "task":
            message = ChatMessage(Text("Task", style="bold"), "user")
            message.update_body(Text(block.text))
            return message
        if block.kind == "text":
            message = ChatMessage(self._label or Text("agent", style="bold"), "nova")
            message.update_body(Markdown(block.text.strip()))
            return message
        if block.kind == "tool":
            return self._tool_row(block, details.get(block.call_id))
        return Static(self._note(block), markup=False)

    def _update(self, widget: Widget, block: Any, details: dict) -> None:  # noqa: ANN401
        from novacode_cli.tui.widgets import CachedMarkdown as Markdown

        if block.kind == "text":
            widget.update_body(Markdown(block.text.strip()))  # type: ignore[attr-defined]
        elif block.kind == "tool":
            self._finish_tool(widget, block, details.get(block.call_id))
        elif isinstance(widget, Static):
            widget.update(self._note(block))

    def _tool_row(self, block: Any, detail: Any) -> Widget:  # noqa: ANN401
        """The main page's own tool row for this call, once for each call."""
        from novacode_cli.tui.code_mode_panel import CodeModePanel, ToolTiming
        from novacode_cli.tui.diff_preview import DiffPreview

        # When a call ran is not recorded here, so no duration is shown for it.
        timing = ToolTiming(enabled=False)
        if detail is not None and detail.name:
            panel = CodeModePanel.for_call(
                detail.name, detail.args, None, live=False, timing=timing
            )
        else:
            panel = CodeModePanel.from_source(
                "tool", "(arguments unavailable)", block.text.strip(), live=False, timing=timing
            )
        if isinstance(panel.output, DiffPreview):
            # The edit's diff comes from a file record this preview never receives;
            # show the call's own arguments and output instead of an empty diff.
            panel.output = None
        self._finish_tool(panel, block, detail)
        panel.collapsed = not self._expanded
        return panel

    @staticmethod
    def _finish_tool(panel: Widget, block: Any, detail: Any) -> None:  # noqa: ANN401
        """Fill in a tool row once its result has arrived; until then it reads as running."""
        if block.outcome is None and not (detail is not None and detail.done):
            return
        kind, summary = block.outcome or ("result", "")
        summary = summary.strip().lstrip("✓✗ ")
        done = detail is not None and detail.done
        failed = kind == "error" or bool(done and detail.is_error)
        panel.restore_result(  # type: ignore[attr-defined]
            detail.output if done else summary, is_error=failed, preview=summary or None
        )

    def action_expand(self) -> None:
        """ctrl+o, as on the main page, but for this page's rows: all open, or all folded.

        The app's own ctrl+o acts on the transcript underneath, so it is taken here.
        """
        from novacode_cli.tui.code_mode_panel import CodeModePanel

        self._expanded = not self._expanded
        for panel in self.query(CodeModePanel):
            panel.collapsed = not self._expanded

    def action_close(self) -> None:
        self.dismiss(None)


class ImagePreviewScreen(Screen[None]):
    """An image the agent read, full screen: native graphics when the terminal
    supports them (Sixel/TGP via textual-image), half-block pixels otherwise.

    A real ``Screen``, not a modal: a modal keeps compositing the session
    underneath, and every background repaint (status ticks, animations)
    re-sent the whole sixel image, which showed as flicker and stutter.
    """

    BINDINGS = [("escape", "close", "Close"), ("q", "close", "Close")]
    DEFAULT_CSS = """
    ImagePreviewScreen { layout: vertical; background: $background; }
    ImagePreviewScreen #image-stage { width: 100%; height: 1fr; align: center middle; }
    ImagePreviewScreen #image-stage .preview-image { width: auto; height: auto; }
    ImagePreviewScreen #image-hint { height: 1; padding: 0 1; color: $text-muted; background: $surface; }
    """

    def __init__(self, path: str) -> None:
        super().__init__()
        self._path = path

    def refresh(self, *regions, repaint=True, layout=False, recompose=False):  # noqa: ANN001, ANN201
        """Ignore the repaints the session beneath forwards to this screen.

        Textual always lists the screen below as a background screen and passes
        its dirty regions up, even when the top screen is opaque. A running turn
        dirties the chat about 30 times a second, and each forwarded repaint
        re-sent the whole sixel image: the flicker. Nothing underneath can show
        through here, and this screen's own widgets repaint through their own
        dirty tracking, so only region-less refreshes (resize, theme) are kept.
        """
        if regions and not layout and not recompose:
            return self
        return super().refresh(*regions, repaint=repaint, layout=layout, recompose=recompose)

    def compose(self) -> ComposeResult:
        with Vertical(id="image-stage"):
            yield Static(Text("  Loading image…", style="dim"), id="image-body")
        yield Static(Text(f"{self._path} · Esc to close", style="dim", no_wrap=True), id="image-hint")

    def on_mount(self) -> None:
        # Decode + downscale off the UI loop: a full-resolution screenshot
        # froze input for hundreds of milliseconds right when the preview
        # opened.
        self.run_worker(self._load_and_show(), exclusive=True, group="image-preview")

    async def _load_and_show(self) -> None:
        try:
            pil = await asyncio.to_thread(self._load_pil)
        except Exception as exc:  # noqa: BLE001 — a broken image is a message, not a crash
            with contextlib.suppress(Exception):
                self.query_one("#image-body", Static).update(
                    Text(f"  Could not load image: {exc}", style=themed("error"))
                )
            return
        if self._closing or not self.is_running:
            return
        from novacode_cli.tui.avatar import native_image_type

        stage = self.query_one("#image-stage", Vertical)
        body = self.query_one("#image-body", Static)
        cols, rows = stage.size or self.app.size
        if native_image_type() is not None:
            try:
                from textual_image._geometry import ImageSize
                from textual_image._terminal import get_cell_size
                from textual_image.widget import Image as TextualImage

                # Encode the sixel once, at exactly the size it is shown: the
                # widget re-scales and re-encodes on the UI loop otherwise.
                cell = get_cell_size()
                width, height = ImageSize(*pil.size, "auto", "auto").get_cell_size(
                    cols, rows, cell
                )
                size = (max(1, width * cell.width), max(1, height * cell.height))
                if size != pil.size:
                    pil = await asyncio.to_thread(self._resize, pil, size)
                if self._closing or not self.is_running:
                    return
                body.display = False
                await stage.mount(TextualImage(pil, classes="preview-image"))
                return
            except Exception:  # noqa: BLE001 — fall through to half-blocks
                pass
        # The half-block Text carries thousands of styled spans; building it on
        # the UI loop stalled the frame budget right when the preview opened.
        body.update(await asyncio.to_thread(self._half_blocks, pil, cols, rows))

    @staticmethod
    def _resize(pil, size: tuple[int, int]):
        from PIL import Image as PILImage

        return pil.resize(size, PILImage.Resampling.LANCZOS)

    def _load_pil(self):
        """Decode the image off-loop and downscale it to preview size."""
        from PIL import Image as PILImage

        with PILImage.open(self._path) as source:
            source.load()
            pil = source.convert("RGB")
        # The preview area is a couple of dozen terminal rows (~100 cells
        # wide); anything beyond ~1200 px on the long side is wasted work for
        # the renderer and shows no extra detail.
        pil.thumbnail((1200, 1200))
        return pil

    def _half_blocks(self, pil, max_cols: int = 100, max_rows: int = 50) -> RenderableType:
        """Half-block fallback: two pixel rows per terminal row, top pixel as
        foreground colour, bottom as background. Fits the given cell area."""
        from rich.style import Style
        from rich.text import Text as RichText

        width, height = pil.size
        cols = max(1, min(max_cols, int(max_rows * 2 * width / height), width))
        rows = max(1, round(height / width * cols / 2))
        scaled = pil.resize((cols, rows * 2))
        pixels = scaled.load()
        text = RichText(no_wrap=True)
        for y in range(rows):
            for x in range(cols):
                top = pixels[x, y * 2]
                bottom = pixels[x, y * 2 + 1]
                text.append(
                    "▀",
                    style=Style(
                        color=f"rgb({top[0]},{top[1]},{top[2]})",
                        bgcolor=f"rgb({bottom[0]},{bottom[1]},{bottom[2]})",
                    ),
                )
            if y < rows - 1:
                text.append("\n")
        return text

    def action_close(self) -> None:
        self.dismiss(None)


class RouterScreen(ModalScreen[dict | None]):
    """Native ``/router``: configure per-turn model routing.

    The screen edits a working copy and dismisses a payload; the app writes it.
    That split is the ``ModelScreen`` contract, and it is what makes Cancel free
    of side effects -- nothing reaches the config until the payload is returned.

    A route is a ``provider:model`` pair plus the criteria that describe when it
    should be chosen. The criteria are the whole point: they are what the
    decision model reads to pick between routes, so a route without them is
    rejected rather than silently never chosen.
    """

    BINDINGS = [("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    RouterScreen #modal-box { width: 90%; max-width: 110; height: 90%; }
    RouterScreen #router-body { height: 1fr; min-height: 3; }
    RouterScreen #router-routes { height: auto; min-height: 3; max-height: 8; }
    RouterScreen #router-profile-name { width: 1fr; }
    RouterScreen #router-profile-add { width: auto; }
    RouterScreen #router-provider { width: 1fr; }
    RouterScreen #router-model, RouterScreen #router-decision-model,
    RouterScreen #router-endpoint, RouterScreen #router-criteria,
    RouterScreen #router-id { width: 1fr; }
    RouterScreen #modal-buttons {
        height: auto; layout: grid; grid-size: 3; grid-columns: 1fr; grid-rows: 3;
    }
    RouterScreen #modal-buttons Button { width: 1fr; min-width: 0; }
    RouterScreen.narrow #modal-buttons { grid-size: 2; }
    """

    #: Decision-model presets, mirroring the System One panel in ``/model``.
    _PRESETS: tuple[tuple[str, str], ...] = (
        ("OpenAI · Decisions API", "openai"),
        ("Google · Decisions API (gemini-decision-1)", "google"),
        ("Jev · TypeSafe API", "jev"),
        ("Jev · OpenCode Zen", "opencode_zen"),
        ("Jev Free · OpenCode Zen", "opencode_zen_free"),
        ("Jev · Command Code", "commandcode"),
        ("Tev1 · local Ollama", "tev1"),
        ("Custom System One", "custom"),
    )

    def __init__(self, config: Any) -> None:
        """Load the current routing config into a working copy."""
        super().__init__()
        self._config = config
        self._profiles = config.get_router_profiles()
        self._profile_id = config.get_active_router_profile()
        self._new_profiles: dict[str, str] = {}
        self._profile_settings: dict[str, dict[str, Any]] = {
            profile["id"]: config.get_router_profile_settings(profile["id"])
            for profile in self._profiles
        }
        self._routes: list[dict[str, Any]] = config.get_router_routes()
        self._enabled = config.get_router_enabled()
        self._default_route = config.get_router_default_route()
        self._endpoint = config.get_router_decision_endpoint()
        self._model = config.get_router_decision_model()
        self._editing: int | None = None

    def compose(self) -> ComposeResult:
        with Vertical(id="modal-box"):
            yield Static(Text("Model routing", style="bold"), id="modal-title")
            with VerticalScroll(id="router-body"):
                yield Static(
                    Text(
                        "Each turn is classified and sent to the route whose criteria fit it.",
                        style="dim",
                    )
                )
                yield Static("Router profile · separate route sets for different workflows")
                yield Select(
                    [(profile["name"], profile["id"]) for profile in self._profiles],
                    value=self._profile_id,
                    allow_blank=False,
                    id="router-profile",
                )
                with Horizontal(id="router-profile-row"):
                    yield Input(
                        placeholder="New profile name (e.g. Coding)", id="router-profile-name"
                    )
                    yield Button("Add profile", id="router-profile-add")
                yield Static("", id="router-status")
                yield OptionList(id="router-routes")
                yield Static("Route id", id="router-id-label")
                yield Input(placeholder="fast", id="router-id")
                yield Static("Provider", id="router-provider-label")
                yield Select([], id="router-provider", allow_blank=True)
                yield Static("Model", id="router-model-label")
                yield Input(placeholder="gpt-5-mini, qwen3-vl:235b-cloud, …", id="router-model")
                yield Static("Reasoning effort (provider capability permitting)")
                yield Select(
                    [
                        ("Use session effort", "inherit"),
                        ("Off", "off"),
                        ("Low", "low"),
                        ("Medium", "medium"),
                        ("High", "high"),
                        ("Xhigh", "xhigh"),
                        ("Max", "max"),
                    ],
                    value="inherit",
                    allow_blank=False,
                    id="router-effort",
                )
                yield Static(
                    "Criteria — when should this route be chosen?", id="router-criteria-label"
                )
                yield Input(placeholder="Direct lookups and small edits.", id="router-criteria")
                yield Static("Decision model", id="router-decision-label")
                yield Select(
                    list(self._PRESETS), value="tev1", allow_blank=False, id="router-preset"
                )
                yield Input(placeholder="tev1:4b, jev-latest, …", id="router-decision-model")
                yield Static("System One endpoint", id="router-endpoint-label")
                yield Input(placeholder="https://…/v1/systemone", id="router-endpoint")
            with Horizontal(id="modal-buttons"):
                yield Button("Add route", id="router-add")
                yield Button("Update selected", id="router-update")
                yield Button("Remove", id="router-remove")
                yield Button("Toggle on/off", id="router-toggle")
                yield Button("Save", id="router-save", variant="success")
                yield Button("Cancel", id="router-cancel")

    def on_mount(self) -> None:
        """Populate the provider list and the current values."""
        from novacode_cli.config.model_manager import MODEL_PRESETS

        self.query_one("#router-provider", Select).set_options(
            [(preset["name"], provider) for provider, preset in MODEL_PRESETS.items()]
        )
        self.query_one("#router-decision-model", Input).value = self._model
        self.query_one("#router-endpoint", Input).value = self._endpoint
        preset = "custom"
        if self._endpoint == self._config.TOOL_VERDICT_OPENAI_ENDPOINT:
            preset = "openai"
        elif self._endpoint == self._config.TOOL_VERDICT_GOOGLE_ENDPOINT:
            preset = "google"
        elif self._endpoint == self._config.TOOL_VERDICT_JEV_ENDPOINT:
            preset = "jev"
        elif self._endpoint == self._config.TOOL_VERDICT_OPENCODE_ENDPOINT:
            preset = (
                "opencode_zen_free"
                if self._model == self._config.TOOL_VERDICT_OPENCODE_FREE_MODEL
                else "opencode_zen"
            )
        elif self._endpoint == self._config.TOOL_VERDICT_COMMANDCODE_ENDPOINT:
            preset = "commandcode"
        elif self._endpoint == self._config.ROUTER_DEFAULT_ENDPOINT and self._model.startswith(
            "tev1"
        ):
            preset = "tev1"
        self.query_one("#router-preset", Select).value = preset
        self._update_profiles_select()
        self._refresh()
        animate_modal_screen(self)

    def _refresh(self) -> None:
        """Repaint the route list and the status line."""
        ol = self.query_one("#router-routes", OptionList)
        ol.clear_options()
        for index, route in enumerate(self._routes):
            marker = "●" if route["id"] == self._default_route else " "
            label = f"{marker} {route['id']}  {route['provider']}:{route['model']}"
            ol.add_option(Option(label, id=f"route:{index}"))
        if self._routes:
            ol.highlighted = 0

        state = "enabled" if self._enabled else "disabled"
        default = self._default_route or "none"
        self.query_one("#router-status", Static).update(
            Text(
                f"Routing {state} · {len(self._routes)} route(s) · fallback: {default}",
                style=themed("success") if self._enabled else "dim",
            )
        )

    def _selected_index(self) -> int | None:
        """Index of the highlighted route, or ``None`` when the list is empty."""
        ol = self.query_one("#router-routes", OptionList)
        if ol.highlighted is None or not self._routes:
            return None
        return ol.highlighted

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        """Load the highlighted route into the fields for editing."""
        if event.option_list.id != "router-routes":
            return
        index = event.option_index
        if index is None or index >= len(self._routes):
            return
        route = self._routes[index]
        self._editing = index
        self.query_one("#router-id", Input).value = str(route["id"])
        self.query_one("#router-provider", Select).value = str(route["provider"])
        self.query_one("#router-model", Input).value = str(route["model"])
        self.query_one("#router-criteria", Input).value = str(route["criteria"])
        self.query_one("#router-effort", Select).value = route.get("reasoning_effort", "inherit")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Add, remove, save or cancel."""
        button = event.button.id
        if button == "router-cancel":
            self.dismiss(None)
        elif button == "router-add":
            self._add_route()
        elif button == "router-update":
            self._update_route()
        elif button == "router-remove":
            self._remove_route()
        elif button == "router-toggle":
            self._enabled = not self._enabled
            self._refresh()
        elif button == "router-save":
            self._save()
        elif button == "router-profile-add":
            self._add_profile()

    def _update_profiles_select(self) -> None:
        """Refresh profile choices, including profiles staged in this dialog."""
        select = self.query_one("#router-profile", Select)
        choices = [(p["name"], p["id"]) for p in self._profiles]
        choices.extend((name, profile_id) for profile_id, name in self._new_profiles.items())
        select.set_options(choices)
        if self._profile_id in {value for _, value in choices}:
            select.value = self._profile_id

    def _add_profile(self) -> None:
        """Stage a new empty profile without persisting until Save."""

        name_input = self.query_one("#router-profile-name", Input)
        name = name_input.value.strip()
        profile_id = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
        existing = {p["id"] for p in self._profiles} | set(self._new_profiles)
        if not name or not profile_id:
            self._hint("Enter a name for the new profile.", error=True)
            return
        if profile_id in existing:
            self._hint(f"Profile {name!r} already exists.", error=True)
            return
        self._new_profiles[profile_id] = name
        self._profile_settings[profile_id] = {
            "name": name,
            "enabled": False,
            "routes": [],
            "decision_endpoint": self._config.ROUTER_DEFAULT_ENDPOINT,
            "decision_model": self._config.ROUTER_DEFAULT_MODEL,
        }
        self._profile_id = profile_id
        name_input.value = ""
        self._update_profiles_select()
        self._load_profile(profile_id)
        self._hint(f"Profile {name!r} staged. Save to create it.")

    def _stage_current_profile(self) -> None:
        """Keep the edited profile in the dialog's in-memory working set."""
        self._profile_settings[self._profile_id] = {
            "name": next(
                (p["name"] for p in self._profiles if p["id"] == self._profile_id),
                self._new_profiles.get(self._profile_id, self._profile_id),
            ),
            "enabled": self._enabled,
            "routes": self._routes,
            "default_route": self._default_route,
            "decision_endpoint": self.query_one("#router-endpoint", Input).value.strip(),
            "decision_model": self.query_one("#router-decision-model", Input).value.strip(),
        }

    def _load_profile(self, profile_id: str) -> None:
        """Load a selected profile into the route editor."""
        self._profile_id = profile_id
        settings = self._profile_settings.get(profile_id)
        if settings is None:
            settings = self._config.get_router_profile_settings(profile_id)
            self._profile_settings[profile_id] = settings
        self._routes = copy.deepcopy(settings.get("routes", []))
        self._enabled = bool(settings.get("enabled", False))
        self._default_route = settings.get("default_route")
        self._endpoint = str(
            settings.get("decision_endpoint") or self._config.ROUTER_DEFAULT_ENDPOINT
        )
        self._model = str(settings.get("decision_model") or self._config.ROUTER_DEFAULT_MODEL)
        self.query_one("#router-endpoint", Input).value = self._endpoint
        self.query_one("#router-decision-model", Input).value = self._model
        self._refresh()

    def on_select_changed(self, event: Select.Changed) -> None:
        """Handle profile selection and decision-model presets."""
        event.stop()
        if event.select.id == "router-profile" and event.value not in (Select.BLANK, Select.NULL):
            self._stage_current_profile()
            self._load_profile(str(event.value))
            self._hint(f"Editing {event.value} profile.")
            return
        if event.select.id != "router-preset":
            return
        if event.value == "openai":
            self.query_one(
                "#router-endpoint", Input
            ).value = self._config.TOOL_VERDICT_OPENAI_ENDPOINT
            self.query_one(
                "#router-decision-model", Input
            ).value = self._config.TOOL_VERDICT_OPENAI_MODEL
        elif event.value == "google":
            self.query_one(
                "#router-endpoint", Input
            ).value = self._config.TOOL_VERDICT_GOOGLE_ENDPOINT
            self.query_one(
                "#router-decision-model", Input
            ).value = self._config.TOOL_VERDICT_GOOGLE_MODEL
        elif event.value == "jev":
            self.query_one("#router-endpoint", Input).value = self._config.TOOL_VERDICT_JEV_ENDPOINT
            self.query_one(
                "#router-decision-model", Input
            ).value = self._config.TOOL_VERDICT_JEV_MODEL
        elif event.value in {"opencode_zen", "opencode_zen_free"}:
            self.query_one(
                "#router-endpoint", Input
            ).value = self._config.TOOL_VERDICT_OPENCODE_ENDPOINT
            self.query_one("#router-decision-model", Input).value = (
                self._config.TOOL_VERDICT_OPENCODE_FREE_MODEL
                if event.value == "opencode_zen_free"
                else self._config.TOOL_VERDICT_OPENCODE_MODEL
            )
            self._hint("Uses your OpenCode Zen API key, configured through /auth.")
        elif event.value == "commandcode":
            endpoint = self._config.TOOL_VERDICT_COMMANDCODE_ENDPOINT
            self.query_one("#router-endpoint", Input).value = endpoint
            model = self._config.TOOL_VERDICT_COMMANDCODE_MODEL
            self.query_one("#router-decision-model", Input).value = model
            self._hint("Uses your Command Code API key, configured through /auth.")
        elif event.value == "tev1":
            self.query_one(
                "#router-endpoint", Input
            ).value = self._config.TOOL_VERDICT_DEFAULT_ENDPOINT
            self.query_one(
                "#router-decision-model", Input
            ).value = self._config.TOOL_VERDICT_DEFAULT_MODEL

    def _read_fields(self) -> dict[str, str] | None:
        """The route currently described by the fields, or ``None`` if incomplete."""
        route_id = self.query_one("#router-id", Input).value.strip()
        provider = self.query_one("#router-provider", Select).value
        model = self.query_one("#router-model", Input).value.strip()
        criteria = self.query_one("#router-criteria", Input).value.strip()
        if not route_id or not model or not criteria or provider in (Select.BLANK, Select.NULL):
            self._hint("A route needs an id, a provider, a model and criteria.", error=True)
            return None
        route = {
            "id": route_id,
            "provider": str(provider),
            "model": model,
            "criteria": criteria,
        }
        effort = self.query_one("#router-effort", Select).value
        if effort != "inherit":
            route["reasoning_effort"] = str(effort)
        return route

    def _add_route(self) -> None:
        """Append a new route without accidentally replacing a selection."""
        route = self._read_fields()
        if route is None:
            return
        if any(r["id"] == route["id"] for r in self._routes):
            self._hint(
                f"Route {route['id']!r} already exists. Use Update selected to edit it.", error=True
            )
            return
        self._routes.append(route)
        self._editing = None
        self._clear_fields()
        self._refresh()
        self._hint(f"Route {route['id']!r} staged. Save to apply.")

    def _update_route(self) -> None:
        """Replace only the highlighted route with the values in the editor."""
        index = self._selected_index()
        if index is None:
            self._hint("Select a route to update.", error=True)
            return
        route = self._read_fields()
        if route is None:
            return
        if any(
            i != index and existing["id"] == route["id"] for i, existing in enumerate(self._routes)
        ):
            self._hint(f"Route {route['id']!r} already exists.", error=True)
            return
        self._routes[index] = route
        self._editing = None
        self._clear_fields()
        self._refresh()
        self._hint(f"Route {route['id']!r} updated. Save to apply.")

    def _remove_route(self) -> None:
        """Drop the highlighted route from the working copy."""
        index = self._selected_index()
        if index is None:
            self._hint("No route selected.", error=True)
            return
        removed = self._routes.pop(index)
        if self._default_route == removed["id"]:
            self._default_route = None
        self._editing = None
        self._clear_fields()
        self._refresh()
        self._hint(f"Route {removed['id']!r} staged for removal. Save to apply.")

    def _clear_fields(self) -> None:
        """Empty the route fields, so the next Add starts clean."""
        for field in ("#router-id", "#router-model", "#router-criteria"):
            self.query_one(field, Input).value = ""
        self.query_one("#router-effort", Select).value = "inherit"

    def _hint(self, message: str, *, error: bool = False) -> None:
        """Show a one-line message under the list."""
        self.query_one("#router-status", Static).update(
            Text(message, style=themed("error") if error else "dim")
        )

    def _save(self) -> None:
        """Validate the working copy and dismiss with it."""
        endpoint = self.query_one("#router-endpoint", Input).value.strip()
        model = self.query_one("#router-decision-model", Input).value.strip()
        if not endpoint or not model:
            self._hint("A decision endpoint and model are required.", error=True)
            return
        if self._enabled and not self._routes:
            self._hint("Enable routing only after adding at least one route.", error=True)
            return
        self._stage_current_profile()
        self.dismiss(
            {
                "profile_id": self._profile_id,
                "profiles": copy.deepcopy(self._profile_settings),
                "new_profiles": dict(self._new_profiles),
            }
        )

    def action_cancel(self) -> None:
        self.dismiss(None)
