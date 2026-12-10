"""The platecli colour themes (view layer only).

``platecli`` is the default: a dark theme in the project's teal, from the
social card. ``platecli-light`` is its light twin, for anyone who switches theme
from the command palette (ctrl+p) or starts with ``TEXTUAL_THEME=platecli-light``
(Textual's own variable; see ``resolve_theme``). Every colour the TUI draws comes from these
theme variables, except an AMS swatch, which is the filament's own colour.
"""

from __future__ import annotations

import os
from collections.abc import Mapping

from textual.theme import Theme

PLATE_DARK = Theme(
    name="platecli",
    primary="#2DD4BF",
    secondary="#38BDF8",
    accent="#F59E0B",
    foreground="#E6EDF3",
    background="#0D1117",
    surface="#151B23",
    panel="#1C2430",
    success="#4ADE80",
    warning="#FBBF24",
    error="#F87171",
    dark=True,
    variables={
        "footer-key-foreground": "#F59E0B",
        "field-prompt-fg": "#9E9FA2",
        "field-focus-prompt-fg": "#C5D7D5",
        "field-invalid-focus-prompt-fg": "#E8E1E1",
    },
)

PLATE_LIGHT = Theme(
    name="platecli-light",
    primary="#0C665F",
    secondary="#0369A1",
    accent="#B45309",
    foreground="#1F2328",
    background="#F6F8FA",
    surface="#FFFFFF",
    panel="#E3E8EE",
    success="#136832",
    warning="#854D0E",
    error="#B91C1C",
    dark=False,
    variables={
        "footer-key-foreground": "#92400E",
        "field-prompt-fg": "#626364",
        "field-focus-prompt-fg": "#262F2F",
        "field-invalid-focus-prompt-fg": "#221C1D",
    },
)

THEMES = (PLATE_DARK, PLATE_LIGHT)
DEFAULT_THEME = PLATE_DARK.name
THEME_ENV = "TEXTUAL_THEME"


def resolve_theme(environ: Mapping[str, str] | None = None) -> str:
    """The theme ``plate tui`` starts in: ``TEXTUAL_THEME`` if it names one of ours.

    Only the two platecli themes are accepted. The stylesheet is drawn for
    them, so a ``TEXTUAL_THEME`` set for some other Textual app (or misspelt)
    falls back to the default instead of restyling or failing the UI.
    """
    env = os.environ if environ is None else environ
    wanted = env.get(THEME_ENV, "").strip()
    return wanted if wanted in {theme.name for theme in THEMES} else DEFAULT_THEME
