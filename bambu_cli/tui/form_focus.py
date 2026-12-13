"""Shared initial-focus and form-validation helpers for TUI screens and modals.

Centralises keyboard focus placement on mount (WCAG 2.2 SC 2.4.3 / G59) and
submit-time error handling (WCAG 2.2 SC 3.3.1 / G83, G85, G139) so every screen
and modal marks invalid controls, surfaces error text in view, and moves focus
predictably.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any

from textual.containers import VerticalScroll
from textual.css.query import NoMatches
from textual.screen import Screen
from textual.widget import Widget
from textual.widgets import Static

INVALID_CLASS = "-invalid"
HAS_ERRORS_CLASS = "shown"


class FormScroll(VerticalScroll):
    """Scrollable container for interactive forms and modals.

    Prevents the scroll container itself from becoming an invisible keyboard
    tab stop (WCAG 2.2 SC 2.4.7 / SC 2.4.3) while allowing child controls to
    receive focus and scroll into view automatically.

    When ``focus_when_overflowing=True``, the container becomes focusable only
    while it overflows vertically and contains no displayed, focusable
    descendant — preserving keyboard scroll access to overflowing read-only
    content without adding an empty Tab stop.
    """

    can_focus = False
    can_focus_children = True

    def __init__(
        self,
        *children: Widget,
        focus_when_overflowing: bool = False,
        name: str | None = None,
        id: str | None = None,
        classes: str | None = None,
        disabled: bool = False,
        can_focus: bool | None = None,
        can_focus_children: bool | None = None,
        can_maximize: bool | None = None,
    ) -> None:
        super().__init__(
            *children,
            name=name,
            id=id,
            classes=classes,
            disabled=disabled,
            can_focus=can_focus,
            can_focus_children=can_focus_children,
            can_maximize=can_maximize,
        )
        self._focus_when_overflowing = focus_when_overflowing

    def allow_focus(self) -> bool:
        if not self._focus_when_overflowing:
            return super().allow_focus()
        if self.max_scroll_y <= 0:
            return False
        return not any(child.display and child.focusable for child in self.walk_children(Widget, with_self=False))

    def watch_show_vertical_scrollbar(self, show: bool) -> None:
        if not self._focus_when_overflowing or show or not self.has_focus or not self.is_mounted:
            return
        self.screen.focus_next()


def _selector(widget_id: str) -> str:
    return widget_id if widget_id.startswith("#") else f"#{widget_id}"


def restore_focus_to_enabled(screen: Screen[Any], *selectors: str) -> bool:
    """Move focus to the first mounted, enabled, visible control matching ``selectors``.

    Returns ``True`` when focus was moved to a matching widget, ``False`` otherwise.
    """
    if not screen.is_mounted:
        return False

    for selector in selectors:
        try:
            widget = screen.query_one(_selector(selector))
        except NoMatches:
            continue
        if widget.disabled or not widget.display or not widget.visible or not widget.focusable:
            continue
        widget.focus()
        return True

    return False


def focus_initial_control(screen: Screen[Any], selector: str) -> None:
    """Move focus to an actionable control after the screen refreshes.

    Running ``focus()`` after refresh ensures terminal screen readers announce
    the focused control reliably and avoids losing focus to an outer scroll
    container during mount. Guards against unmounted screens.
    """
    if not screen.is_attached:
        return

    def _apply() -> None:
        if not screen.is_mounted:
            return
        try:
            widget = screen.query_one(_selector(selector))
        except NoMatches:
            return
        widget.focus()

    screen.call_after_refresh(_apply)


def clear_field_error(widget: Widget) -> None:
    """Remove the ``-invalid`` class from a control once the user edits it."""
    widget.remove_class(INVALID_CLASS)


def apply_form_errors(
    screen: Screen[Any],
    errors: Sequence[tuple[str | None, str]],
    error_box_id: str,
    tracked_ids: Iterable[str],
) -> bool:
    """Apply or clear structured form validation errors on ``screen``.

    Clears stale ``-invalid`` classes across ``tracked_ids``, updates the error
    summary ``Static`` identified by ``error_box_id``, scrolls the error summary
    into view, marks every failing widget with ``-invalid``, and scrolls and
    focuses the first invalid widget.

    Returns ``True`` when at least one error was applied, ``False`` when cleared.
    """
    for tracked_id in tracked_ids:
        for widget in screen.query(_selector(tracked_id)):
            widget.remove_class(INVALID_CLASS)

    try:
        error_box: Static | None = screen.query_one(_selector(error_box_id), Static)
    except NoMatches:
        error_box = None

    if not errors:
        if error_box is not None:
            error_box.update("")
            error_box.remove_class(HAS_ERRORS_CLASS)
        return False

    messages = [message for _widget_id, message in errors if message]
    if error_box is not None:
        error_box.update("\n".join(messages))
        error_box.set_class(bool(messages), HAS_ERRORS_CLASS)
        error_box.scroll_visible(animate=False, immediate=True)

    first_widget: Widget | None = None
    for widget_id, _message in errors:
        if not widget_id:
            continue
        try:
            widget = screen.query_one(_selector(widget_id))
        except NoMatches:
            continue
        widget.add_class(INVALID_CLASS)
        if first_widget is None:
            first_widget = widget

    if first_widget is not None:
        first_widget.scroll_visible(animate=False, immediate=True)
        first_widget.focus()

    return True
