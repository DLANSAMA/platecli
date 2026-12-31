"""Modal picker for switching the active named printer profile inside ``plate tui``.

Profiles are read from ``current_raw_config()`` (rank 20); profile creation and
editing remain in ``plate setup``. Every user-configured string passes through
``display_safe`` and is rendered as ``Rich.Text`` (never markup) so brackets or
control characters in a profile name or model cannot break rendering.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal
from textual.screen import ModalScreen
from textual.widgets import Button, Footer, OptionList, Static
from textual.widgets.option_list import Option

from bambu_cli.config import is_multi_printer_config, resolve_printer_model
from bambu_cli.context import current_printer_name, current_raw_config
from bambu_cli.textsafe import display_safe
from bambu_cli.tui.form_focus import FormScroll
from bambu_cli.tui.keymap import BACK_KEY, HELP_ALT_KEY, HELP_KEY


@dataclass(frozen=True)
class ProfileChoice:
    """One selectable printer profile row for ``ProfileSwitchModal``."""

    name: str
    model: str
    ip: str
    nozzle: str
    active: bool
    raw_name: str = ""

    def label(self) -> str:
        """Format as a compact single-line label that fits 80x24."""
        marker = "●" if self.active else " "
        ip_text = self.ip if self.ip and self.ip != "0.0.0.0" else "not set up"
        suffix = "  (active)" if self.active else ""
        return f"{marker} {self.name} · {self.model} · {ip_text} · {self.nozzle}mm{suffix}"


def profile_choices(raw_cfg: dict[str, Any], active_name: str | None) -> list[ProfileChoice]:
    """Build the ordered list of configured printer profiles from ``raw_cfg``."""
    if not is_multi_printer_config(raw_cfg):
        return []
    printers = raw_cfg.get("printers")
    if not isinstance(printers, dict):
        return []
    choices: list[ProfileChoice] = []
    for raw_name, entry in printers.items():
        if not isinstance(entry, dict):
            continue
        raw_key = str(raw_name)
        if not raw_key.strip():
            continue
        name = display_safe(raw_key).strip()
        if not name:
            continue
        raw_model = entry.get("model", entry.get("printer_model"))
        resolved = resolve_printer_model(raw_model)
        model = display_safe(resolved or str(raw_model or "").strip() or "model not set").strip() or "model not set"
        ip = display_safe(str(entry.get("printer_ip") or "0.0.0.0")).strip()
        nozzle = display_safe(str(entry.get("nozzle", entry.get("nozzle_size", "0.4")))).strip() or "0.4"
        choices.append(
            ProfileChoice(
                name=name,
                model=model,
                ip=ip,
                nozzle=nozzle,
                active=(raw_key == active_name),
                raw_name=raw_key,
            )
        )
    return choices


class ProfileSwitchModal(ModalScreen[str | None]):
    """Pick an active printer profile from ``config.json``."""

    BINDINGS = [
        (BACK_KEY, "cancel", "Cancel"),
        (HELP_KEY, "app.help", "Help"),
        Binding(HELP_ALT_KEY, "app.help", "Help", show=False),
    ]

    def __init__(self, *, required: bool = False) -> None:
        super().__init__()
        self._required = required
        self._choices = profile_choices(current_raw_config(), current_printer_name())

    def compose(self) -> ComposeResult:
        heading = "Choose a printer profile" if self._required else "Switch printer profile"
        if self._choices:
            options = [Option(Text(choice.label()), id=choice.raw_name or choice.name) for choice in self._choices]
            body_children: list[Any] = [
                Static(heading, id="profile-switch-title", markup=False),
                OptionList(*options, id="profile-switch-list"),
                Horizontal(
                    Button("Cancel", id="profile-switch-cancel", compact=True),
                    id="profile-switch-buttons",
                ),
            ]
        else:
            body_children = [
                Static(heading, id="profile-switch-title", markup=False),
                Static(
                    "No named printer profiles are configured. Add one with `plate setup --printer <name>`.",
                    id="profile-switch-empty",
                    markup=False,
                ),
                Horizontal(
                    Button("Close", id="profile-switch-cancel", compact=True),
                    id="profile-switch-buttons",
                ),
            ]
        yield FormScroll(*body_children, id="profile-switch-body")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#profile-switch-body").border_title = "Printers"
        if self._choices:
            option_list = self.query_one("#profile-switch-list", OptionList)
            active_idx = next((idx for idx, choice in enumerate(self._choices) if choice.active), 0)
            option_list.highlighted = active_idx
            option_list.focus()
        else:
            self.query_one("#profile-switch-cancel", Button).focus()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        chosen = event.option.id
        if chosen:
            self.dismiss(chosen)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "profile-switch-cancel":
            self.action_cancel()

    def action_cancel(self) -> None:
        self.dismiss(None)
