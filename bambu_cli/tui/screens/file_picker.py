"""File picker modal for multi-file Printables pages and ZIP archives."""

from __future__ import annotations

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal
from textual.screen import ModalScreen
from textual.widgets import Button, Footer, RadioButton, RadioSet, Static

from bambu_cli.catalog import CatalogEntry, FileCatalog, format_catalog_entry
from bambu_cli.textsafe import display_safe
from bambu_cli.tui.form_focus import FormScroll
from bambu_cli.tui.keymap import BACK_KEY, HELP_ALT_KEY, HELP_KEY


class FilePickerModal(ModalScreen[CatalogEntry | None]):
    """Let the user pick one supported model/print file from a :class:`FileCatalog`."""

    BINDINGS = [
        (BACK_KEY, "cancel", "Cancel"),
        (HELP_KEY, "app.help", "Help"),
        Binding(HELP_ALT_KEY, "app.help", "Help", show=False),
    ]

    def __init__(self, catalog: FileCatalog) -> None:
        super().__init__()
        self._catalog = catalog

    def on_mount(self) -> None:
        self.query_one("#file-picker-body").border_title = "Select file"
        self.query_one("#file-picker-set", RadioSet).focus()

    def compose(self) -> ComposeResult:
        title = (
            f"Choose a file from {display_safe(self._catalog.title)}"
            if self._catalog.title
            else f"Choose a file ({len(self._catalog.entries)} found)"
        )
        default_entry = self._catalog.default_entry
        yield FormScroll(
            Static(title, id="file-picker-title", markup=False),
            RadioSet(
                *[
                    RadioButton(
                        display_safe(format_catalog_entry(entry)),
                        value=(entry is default_entry),
                        id=f"file-choice-{entry.index}",
                    )
                    for entry in self._catalog.entries
                ],
                id="file-picker-set",
                compact=True,
            ),
            Horizontal(
                Button("Select", id="file-picker-select", variant="primary", compact=True),
                Button("Cancel", id="file-picker-cancel", compact=True),
                id="file-picker-buttons",
            ),
            id="file-picker-body",
        )
        yield Footer()

    def _selected_entry(self) -> CatalogEntry | None:
        radio_set = self.query_one("#file-picker-set", RadioSet)
        idx = radio_set.pressed_index
        if idx is None or idx < 0 or idx >= len(self._catalog.entries):
            return self._catalog.default_entry
        return self._catalog.entries[idx]

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "file-picker-select":
            self.dismiss(self._selected_entry())
        elif event.button.id == "file-picker-cancel":
            self.action_cancel()

    def action_cancel(self) -> None:
        self.dismiss(None)
