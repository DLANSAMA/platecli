"""Single source of truth for TUI keybindings and display labels.

Pure stdlib module (no Textual imports) so ``orient_model.py`` and unit tests
can import shortcut labels without pulling in Textual widgets or violating
``scripts/check_layers.py`` (rank-50 ``tui`` layer).

Every app- and screen-level binding here is terminal-safe:
- Avoids ``ctrl+m`` (CR / ``enter``), ``ctrl+i`` (``tab``), ``ctrl+h`` (``backspace``).
- Avoids ``ctrl+s`` (XOFF flow control) and ``ctrl+o`` (VDISCARD on macOS/BSD).
- Avoids bare single printable characters at screen/app scope (WCAG 2.2 SC 2.1.4).
- Avoids Textual ``Input.BINDINGS`` keys on screens with text inputs
  (``PrepareScreen`` / ``SettingsScreen``).
"""

from __future__ import annotations

# --- App-wide & navigation keys ---------------------------------------------

QUIT_KEY = "ctrl+q"
HELP_KEY = "f1"
HELP_ALT_KEY = "ctrl+g"
BACK_KEY = "escape"
SUBMIT_KEY = "enter"

# --- Dashboard keys ---------------------------------------------------------

REFRESH_KEY = "ctrl+r"
SWITCH_PROFILE_KEY = "ctrl+p"
NEW_PRINT_KEY = "ctrl+n"
MONITOR_KEY = "ctrl+w"
PAUSE_RESUME_KEY = "alt+p"
STOP_PRINT_KEY = "alt+x"
TOGGLE_LIGHT_KEY = "alt+l"

# --- Prepare keys (disjoint from Textual Input.BINDINGS) --------------------

SETTINGS_KEY = "ctrl+t"
ORIENT_KEY = "ctrl+b"

# --- Focus-scoped orientation keys (InteractiveModelView only) --------------

ORIENT_NEXT_FACE_KEY = "f"
ORIENT_PREV_FACE_KEY = "F"
ORIENT_TURN_X_KEY = "x"
ORIENT_TURN_X_BACK_KEY = "X"
ORIENT_TURN_Y_KEY = "y"
ORIENT_TURN_Y_BACK_KEY = "Y"
ORIENT_TURN_Z_KEY = "z"
ORIENT_TURN_Z_BACK_KEY = "Z"
ORIENT_SPIN_LEFT_KEY = "left_square_bracket"
ORIENT_SPIN_RIGHT_KEY = "right_square_bracket"
ORIENT_AUTO_KEY = "a"
ORIENT_RESET_KEY = "0"
ORIENT_VIEW_KEY = "v"

# Display labels matching Textual's Footer / human-readable hints.
KEY_LABELS: dict[str, str] = {
    BACK_KEY: "esc",
    ORIENT_SPIN_LEFT_KEY: "[",
    ORIENT_SPIN_RIGHT_KEY: "]",
}

# Raw terminal byte sequences for every app- and screen-level shortcut.
# Used by XTermParser tests to verify every shortcut decodes distinctly and
# never collides with enter/tab/backspace/XOFF/VDISCARD.
SCREEN_SHORTCUT_BYTES: dict[str, str] = {
    QUIT_KEY: "\x11",
    HELP_KEY: "\x1bOP",
    HELP_ALT_KEY: "\x07",
    BACK_KEY: "\x1b",
    REFRESH_KEY: "\x12",
    SWITCH_PROFILE_KEY: "\x10",
    NEW_PRINT_KEY: "\x0e",
    MONITOR_KEY: "\x17",
    PAUSE_RESUME_KEY: "\x1bp",
    STOP_PRINT_KEY: "\x1bx",
    TOGGLE_LIGHT_KEY: "\x1bl",
    SETTINGS_KEY: "\x14",
    ORIENT_KEY: "\x02",
}


def key_label(key: str) -> str:
    """Return the human-readable display label for a Textual key identifier."""
    return KEY_LABELS.get(key, key)
