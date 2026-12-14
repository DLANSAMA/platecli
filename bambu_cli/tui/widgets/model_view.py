"""The model on the plate, drawn in the terminal with half-block characters.

Each cell is one ``▀``: its foreground is the upper pixel and its background
the lower one, so a cell holds two square-ish pixels in 24-bit colour and the
picture needs no image support from the terminal. The pixels come from
``bambu_cli.mesh.render``, the same rasterizer as ``plate preview``'s PNG, so
the terminal and the PNG show the same pose with the same overhang tint.
"""

from __future__ import annotations

from functools import lru_cache

from rich.style import Style
from rich.text import Text
from textual.binding import Binding
from textual.widgets import Static

from bambu_cli.mesh import Matrix, Mesh
from bambu_cli.mesh.render import BACKGROUND, RGB, Image, render
from bambu_cli.tui.keymap import (
    ORIENT_AUTO_KEY,
    ORIENT_NEXT_FACE_KEY,
    ORIENT_PREV_FACE_KEY,
    ORIENT_RESET_KEY,
    ORIENT_SPIN_LEFT_KEY,
    ORIENT_SPIN_RIGHT_KEY,
    ORIENT_TURN_X_BACK_KEY,
    ORIENT_TURN_X_KEY,
    ORIENT_TURN_Y_BACK_KEY,
    ORIENT_TURN_Y_KEY,
    ORIENT_TURN_Z_BACK_KEY,
    ORIENT_TURN_Z_KEY,
    ORIENT_VIEW_KEY,
)

_HALF = "▀"


@lru_cache(maxsize=4096)
def _half_block_style(tr: int, tg: int, tb: int, br: int, bg: int, bb: int) -> Style:
    return Style(
        color=f"#{tr:02x}{tg:02x}{tb:02x}",
        bgcolor=f"#{br:02x}{bg:02x}{bb:02x}",
    )


def half_blocks(image: Image) -> Text:
    """``image`` as rows of ``▀`` cells; an odd last row is paired with itself."""
    text = Text(no_wrap=True, overflow="crop")
    pixels = image.pixels
    width, height = image.width, image.height
    stride = width * 3
    style_for = _half_block_style
    for y in range(0, height, 2):
        top_off = y * stride
        bot_off = (y + 1) * stride if y + 1 < height else top_off
        run_tr = run_tg = run_tb = run_br = run_bg = run_bb = -1
        run = 0
        for o in range(0, stride, 3):
            ti = top_off + o
            bi = bot_off + o
            tr = pixels[ti]
            tg = pixels[ti + 1]
            tb = pixels[ti + 2]
            br = pixels[bi]
            bg = pixels[bi + 1]
            bb = pixels[bi + 2]
            if tr == run_tr and tg == run_tg and tb == run_tb and br == run_br and bg == run_bg and bb == run_bb:
                run += 1
                continue
            if run:
                text.append(_HALF * run, style_for(run_tr, run_tg, run_tb, run_br, run_bg, run_bb))
            run_tr, run_tg, run_tb = tr, tg, tb
            run_br, run_bg, run_bb = br, bg, bb
            run = 1
        if run:
            text.append(_HALF * run, style_for(run_tr, run_tg, run_tb, run_br, run_bg, run_bb))
        if y + 2 < height:
            text.append("\n")
    return text


def draw_model(
    mesh: Mesh, rotation: Matrix, columns: int, rows: int, *, view: str = "iso", background: RGB = BACKGROUND
) -> Text:
    """Render ``mesh`` in ``rotation`` to fit ``columns`` × ``rows`` cells."""
    columns, rows = max(columns, 2), max(rows, 1)
    return half_blocks(render(mesh, rotation, columns, rows * 2, view=view, background=background, grid=False))


def draw_views(
    mesh: Mesh,
    rotation: Matrix,
    columns: int,
    rows: int,
    views: tuple[tuple[str, str], ...] = (("iso", "from above"), ("front", "from the front")),
    gap: int = 2,
    *,
    background: RGB = BACKGROUND,
) -> Text:
    """Several views of ``mesh`` side by side in ``columns`` × ``rows`` cells, captioned on the last row."""
    picture_rows = max(rows - 1, 1)
    width = max(2, (columns - gap * (len(views) - 1)) // len(views))
    pictures = [
        draw_model(mesh, rotation, width, picture_rows, view=view, background=background).split("\n")
        for view, _label in views
    ]
    text = Text(no_wrap=True, overflow="crop")
    for row in range(min(len(lines) for lines in pictures)):
        for n, lines in enumerate(pictures):
            if n:
                text.append(" " * gap)
            text.append_text(lines[row])
        text.append("\n")
    caption = (" " * gap).join(label[:width].ljust(width) for _view, label in views)
    text.append(caption.rstrip(), style="dim")
    return text


class ModelView(Static):
    """Shows a pre-rendered picture of the model; the screen decides what and when to draw."""

    DEFAULT_CSS = """
    ModelView {
        width: 1fr;
        height: 1fr;
        content-align: center middle;
    }
    """

    def cell_size(self) -> tuple[int, int]:
        """The cells available for the picture."""
        size = self.content_size
        return size.width, size.height

    def backdrop(self) -> RGB:
        """The colour behind the model: the renderer's own dark one, or this widget's in a light theme.

        The dark theme keeps the renderer's backdrop (the same picture as
        ``plate preview``); in a light theme that would be a black box on a
        pale screen, so the picture takes the colour it is drawn on.
        """
        if self.app.current_theme.dark:
            return BACKGROUND
        red, green, blue = self.background_colors[1].rgb
        return (red, green, blue)


class InteractiveModelView(ModelView):
    """Focusable model view whose character-key shortcuts fire only while focused."""

    can_focus = True

    BINDINGS = [
        Binding(ORIENT_NEXT_FACE_KEY, "screen.face(1)", "Next face", show=False),
        Binding(ORIENT_PREV_FACE_KEY, "screen.face(-1)", "Prev face", show=False),
        Binding(ORIENT_TURN_X_KEY, "screen.turn('x', 1)", "Turn X +90°", show=False),
        Binding(ORIENT_TURN_X_BACK_KEY, "screen.turn('x', -1)", "Turn X -90°", show=False),
        Binding(ORIENT_TURN_Y_KEY, "screen.turn('y', 1)", "Turn Y +90°", show=False),
        Binding(ORIENT_TURN_Y_BACK_KEY, "screen.turn('y', -1)", "Turn Y -90°", show=False),
        Binding(ORIENT_TURN_Z_KEY, "screen.turn('z', 1)", "Turn Z +90°", show=False),
        Binding(ORIENT_TURN_Z_BACK_KEY, "screen.turn('z', -1)", "Turn Z -90°", show=False),
        Binding(ORIENT_SPIN_LEFT_KEY, "screen.spin(-1)", "Spin -15°", show=False),
        Binding(ORIENT_SPIN_RIGHT_KEY, "screen.spin(1)", "Spin +15°", show=False),
        Binding(ORIENT_AUTO_KEY, "screen.auto", "Auto", show=False),
        Binding(ORIENT_RESET_KEY, "screen.reset", "As exported", show=False),
        Binding(ORIENT_VIEW_KEY, "screen.view", "View", show=False),
    ]

    def on_focus(self) -> None:
        self.border_subtitle = "▸ Pose keys active"

    def on_blur(self) -> None:
        self.border_subtitle = ""
