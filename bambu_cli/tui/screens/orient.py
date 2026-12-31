"""Orientation: see the model on the plate and choose how it lies before it is sliced.

The keys build the same request as ``--face`` / ``--orient`` / ``--rotate``
(see ``tui/orient_model.py``), and the side panel prints those flags, so a pose
picked here is one ``plate slice`` can repeat. The screen opens on the pose
Prepare would slice (auto, unless one was chosen before). Enter hands the
request back to the prepare screen, which slices with it; Escape leaves the
pose as it was.

Loading (and, for STEP, converting) the model, planning poses, and drawing run
in thread workers: a big mesh takes a moment, and the UI must keep answering
keys. A plan or draw that finishes after a newer key press is thrown away, so
the picture always matches the panel.
"""

from __future__ import annotations

from functools import partial
from typing import Any

from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import Screen
from textual.widgets import Button, Footer, Static

from bambu_cli.mesh import Mesh, OrientPlan, OrientRequest, plan_orientation
from bambu_cli.mesh.render import RGB
from bambu_cli.tui.form_focus import FormScroll
from bambu_cli.tui.keymap import BACK_KEY, HELP_KEY, SUBMIT_KEY
from bambu_cli.tui.orient_model import (
    FACE_HEADER,
    QUARTER_TURN,
    SPIN_STEP,
    VIEW_NAMES,
    PoseEditor,
)
from bambu_cli.tui.widgets.model_view import InteractiveModelView, ModelView, draw_model
from bambu_cli.tui.widgets.summary import summary_grid
from bambu_cli.tui.widgets.topbar import TopBar

_NARROW_MIN_WIDTH = 80

# Each line fits the 38-cell side panel; Enter and Esc are in the footer.
KEYS_HELP = (
    "When model view is focused:\n"
    "f F face · x y z turn 90°\n"
    "X Y Z turn back · [ ] spin 15°\n"
    "a auto · 0 as exported · v view"
)


class OrientScreen(Screen[Any]):
    """Dismisses with the chosen request (None: the default, when the model could not be read), or ``CANCELLED``."""

    BINDINGS = [
        Binding(SUBMIT_KEY, "use", "Use this pose"),
        Binding(BACK_KEY, "cancel", "Cancel"),
        Binding(HELP_KEY, "app.help", "Help"),
    ]

    def __init__(self, deps: Any, model_path: str, request: OrientRequest | None = None) -> None:
        super().__init__()
        self._deps = deps
        self._model_path = model_path
        self._start = request
        self.editor: PoseEditor | None = None
        self._load_failed = False
        self._draws = 0  # bumped per draw request; a stale draw is dropped
        self._left = False

    def compose(self) -> ComposeResult:
        yield TopBar("Orientation", id="topbar")
        with Horizontal(id="orient-body"):
            yield InteractiveModelView("Loading the model…", id="orient-view")
            with FormScroll(id="orient-side"):
                yield Static("", id="orient-facts")
                yield Static("", id="orient-faces", markup=False)
                with Vertical(id="orient-controls"):
                    with Horizontal(classes="orient-btn-row"):
                        yield Button("Next face", id="orient-next-face", compact=True)
                        yield Button("Prev face", id="orient-prev-face", compact=True)
                    with Horizontal(classes="orient-btn-row"):
                        yield Button("Turn X", id="orient-turn-x", compact=True)
                        yield Button("Turn Y", id="orient-turn-y", compact=True)
                        yield Button("Turn Z", id="orient-turn-z", compact=True)
                    with Horizontal(classes="orient-btn-row"):
                        yield Button("Spin -15°", id="orient-spin-left", compact=True)
                        yield Button("Spin +15°", id="orient-spin-right", compact=True)
                    with Horizontal(classes="orient-btn-row"):
                        yield Button("Auto", id="orient-auto", compact=True)
                        yield Button("Reset", id="orient-reset", compact=True)
                        yield Button("View", id="orient-view-btn", compact=True)
                    with Horizontal(classes="orient-btn-row"):
                        yield Button("Use pose", id="orient-use", variant="primary", compact=True)
                        yield Button("Cancel", id="orient-cancel", compact=True)
                yield Static(KEYS_HELP, id="orient-keys", markup=False)
        yield Footer()

    def _apply_layout(self, width: int) -> None:
        """Side-by-side at 80+ cols; stacked vertically below so the view never collapses."""
        for body in self.query("#orient-body"):
            body.set_class(width < _NARROW_MIN_WIDTH, "narrow")

    def on_mount(self) -> None:
        self._apply_layout(self.app.size.width)
        self.query_one("#orient-view").border_title = "Model"
        self.run_worker(self._load_worker, thread=True, exclusive=True, group="orient-load", exit_on_error=False)

    def on_unmount(self) -> None:
        self._left = True

    # --- loading ------------------------------------------------------------

    def _load_worker(self) -> None:
        loaded, error = self._deps.get_pipeline().load_pose_model(self._model_path)
        editor = PoseEditor(loaded, self._start) if loaded is not None else None
        try:
            self.app.call_from_thread(self._loaded, editor, error)
        except RuntimeError:
            pass

    def _loaded(self, editor: PoseEditor | None, error: str | None) -> None:
        if self._left:
            return
        view = self.query_one("#orient-view", ModelView)
        if editor is None:
            self._load_failed = True
            view.update(Text(error or "This model cannot be turned.", style="bold"))
            self.query_one("#orient-facts", Static).update("Press Esc to go back; the file is sliced as it is.")
            for button in self.query("#orient-controls Button"):
                if button.id != "orient-cancel":
                    button.disabled = True
            self.query_one("#orient-cancel", Button).focus()
            return
        self._load_failed = False
        self.editor = editor
        self._refresh_panel()
        self._draw()

    # --- keys ---------------------------------------------------------------

    def _edit(self, change: Any) -> None:
        if self.editor is None:
            return
        change(self.editor)
        self._refresh_panel()
        self._draw()

    def action_face(self, step: int) -> None:
        self._edit(lambda editor: editor.queue_next_face(step))

    def action_turn(self, axis: str, sign: int) -> None:
        self._edit(lambda editor: editor.queue_turn(axis, sign * QUARTER_TURN))

    def action_spin(self, sign: int) -> None:
        self._edit(lambda editor: editor.queue_turn("z", sign * SPIN_STEP))

    def action_auto(self) -> None:
        self._edit(PoseEditor.queue_auto)

    def action_reset(self) -> None:
        self._edit(PoseEditor.queue_reset)

    def action_view(self) -> None:
        self._edit(PoseEditor.cycle_view)

    def action_use(self) -> None:
        if self._load_failed:
            self.dismiss(None)
            return
        if self.editor is None:
            self.dismiss(CANCELLED)
            return
        self.dismiss(self.editor.result())

    def action_cancel(self) -> None:
        self.dismiss(CANCELLED)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        button_id = event.button.id
        if button_id == "orient-next-face":
            self.action_face(1)
        elif button_id == "orient-prev-face":
            self.action_face(-1)
        elif button_id == "orient-turn-x":
            self.action_turn("x", 1)
        elif button_id == "orient-turn-y":
            self.action_turn("y", 1)
        elif button_id == "orient-turn-z":
            self.action_turn("z", 1)
        elif button_id == "orient-spin-left":
            self.action_spin(-1)
        elif button_id == "orient-spin-right":
            self.action_spin(1)
        elif button_id == "orient-auto":
            self.action_auto()
        elif button_id == "orient-reset":
            self.action_reset()
        elif button_id == "orient-view-btn":
            self.action_view()
        elif button_id == "orient-use":
            self.action_use()
        elif button_id == "orient-cancel":
            self.action_cancel()

    def on_resize(self, event: events.Resize) -> None:
        if self._left:
            return
        self._apply_layout(event.size.width)
        if self.editor is not None:
            self.call_after_refresh(self._draw)

    # --- drawing ------------------------------------------------------------

    def _refresh_panel(self) -> None:
        editor = self.editor
        assert editor is not None  # noqa: S101 -- callers check
        self.query_one("#orient-facts", Static).update(summary_grid(editor.facts()))
        lines = Text(no_wrap=True, overflow="ellipsis")
        lines.append(FACE_HEADER + "\n", style="dim")
        for current, line in editor.face_rows():
            lines.append(("▶" if current else " ") + line[1:] + "\n", style="bold" if current else "")
        self.query_one("#orient-faces", Static).update(lines)
        self.query_one("#orient-view").border_title = f"{editor.loaded.name} · {VIEW_NAMES[editor.view]}"

    def _draw(self) -> None:
        editor = self.editor
        if self._left or editor is None:
            return
        self._draws += 1
        model_view = self.query_one("#orient-view", ModelView)
        columns, rows = model_view.cell_size()
        backdrop = model_view.backdrop()
        request = editor.request
        plan = editor.plan if editor.planned_request == request else None
        self.run_worker(
            partial(
                self._draw_worker,
                self._draws,
                request,
                plan,
                editor.view,
                columns,
                rows,
                backdrop,
            ),
            name="orient-draw",
            description="orient-draw",
            thread=True,
            exclusive=True,
            group="orient-draw",
            exit_on_error=False,
        )

    def _draw_worker(
        self,
        ticket: int,
        request: OrientRequest,
        plan: OrientPlan | None,
        view: str,
        columns: int,
        rows: int,
        backdrop: RGB,
    ) -> None:
        editor = self.editor
        if editor is None or self._left or ticket != self._draws:
            return
        loaded = editor.loaded
        if plan is None:
            plan = plan_orientation(loaded.mesh, request, loaded.analyzer)
        if self._left or ticket != self._draws:
            return
        picture = draw_model(loaded.mesh, plan.rotation, columns, rows, view=view, background=backdrop)
        if self._left or ticket != self._draws:
            return
        try:
            self.app.call_from_thread(
                self._show,
                ticket,
                request,
                plan,
                loaded.mesh,
                view,
                (columns, rows),
                backdrop,
                picture,
            )
        except RuntimeError:
            pass

    def _show(
        self,
        ticket: int,
        request: OrientRequest,
        plan: OrientPlan,
        mesh: Mesh,
        view: str,
        rendered_size: tuple[int, int],
        backdrop: RGB,
        picture: Text,
    ) -> None:
        if self._left or ticket != self._draws or self.editor is None:
            return
        if self.editor.planned_request != request:
            self.editor.apply_plan(request, plan)
            self._refresh_panel()
        self.query_one("#orient-view", ModelView).show_model(
            mesh,
            plan.rotation,
            view=view,
            picture=picture,
            size=rendered_size,
            backdrop=backdrop,
        )


class _Cancelled:
    """Escape: distinct from None, which means "slice the default pose"."""

    def __repr__(self) -> str:
        return "CANCELLED"


CANCELLED: Any = _Cancelled()
