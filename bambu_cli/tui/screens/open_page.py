"""Hand-off modal for a link to a model site.

platecli never downloads from model sites. This modal says so, and offers to
open the page in the browser (only when the user presses the button). The
prepare screen then asks for the path of the downloaded file.
"""

from __future__ import annotations

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal
from textual.screen import ModalScreen
from textual.widgets import Button, Footer, Static

from bambu_cli.textsafe import display_safe
from bambu_cli.tui.form_focus import FormScroll
from bambu_cli.tui.keymap import BACK_KEY, HELP_ALT_KEY, HELP_KEY


class OpenPageModal(ModalScreen[bool]):
    """Ask whether to open a model-site page in the browser. Dismisses ``True`` to open it."""

    BINDINGS = [
        (BACK_KEY, "cancel", "Cancel"),
        (HELP_KEY, "app.help", "Help"),
        Binding(HELP_ALT_KEY, "app.help", "Help", show=False),
    ]

    def __init__(self, site_name: str) -> None:
        super().__init__()
        self._site_name = display_safe(site_name)

    def compose(self) -> ComposeResult:
        yield FormScroll(
            Static(f"platecli does not download from {self._site_name}.", id="open-page-title", markup=False),
            Static(
                "Open the page in your browser, download the file there, "
                "then paste the path of the downloaded file into the source box.",
                id="open-page-text",
                markup=False,
            ),
            Horizontal(
                Button("Open in browser", id="open-page-open", variant="primary", compact=True),
                Button("Not now", id="open-page-cancel", compact=True),
                id="open-page-buttons",
            ),
            id="open-page-body",
        )
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#open-page-body").border_title = "Model page"
        self.query_one("#open-page-open", Button).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "open-page-open":
            self.dismiss(True)
        elif event.button.id == "open-page-cancel":
            self.action_cancel()

    def action_cancel(self) -> None:
        self.dismiss(False)
