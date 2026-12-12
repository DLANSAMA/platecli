"""Shared busy-status widget: animated spinner, stage label, progress bar, elapsed timer.

Used by both ``PrepareScreen`` (download / extract / slice) and ``ConfirmModal``
(FTPS upload / MQTT print-start) so slow operations always show live feedback
with a consistent layout on wide and narrow terminals.
"""

from __future__ import annotations

import time
from typing import Any

from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.timer import Timer
from textual.widgets import LoadingIndicator, Static

from bambu_cli.tui.widgets.job_hero import WideBar


def format_stage_label(stage: str, percent: int | None = None) -> str:
    """Format a stage name with an ellipsis and optional percentage."""
    text = (stage or "Working").strip()
    if not text.endswith("…") and not text.endswith("..."):
        text = f"{text}…"
    if percent is not None:
        clamped = max(0, min(100, int(percent)))
        return f"{text} {clamped}%"
    return text


def format_elapsed(seconds: float) -> str:
    """Compact elapsed duration: ``4s`` under a minute, ``1m 05s`` at or above."""
    total = max(0, int(seconds))
    if total < 60:
        return f"{total}s"
    mins, secs = divmod(total, 60)
    return f"{mins}m {secs:02d}s"


class BusyStatus(Vertical):
    """Animated indicator + stage label + elapsed timer + optional percentage bar."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._stage: str = ""
        self._percent: int | None = None
        self._detail: str | None = None
        self._started_at: float | None = None
        self._timer: Timer | None = None

    def compose(self) -> ComposeResult:
        with Horizontal(classes="busy-header"):
            yield LoadingIndicator(classes="busy-spinner")
            yield Static("", classes="busy-label", markup=False)
            yield Static("", classes="busy-elapsed", markup=False)
        yield WideBar(classes="busy-bar")

    def on_mount(self) -> None:
        self.query_one(".busy-bar", WideBar).display = False

    def on_unmount(self) -> None:
        self._stop_timer()

    def _stop_timer(self) -> None:
        if self._timer is not None:
            self._timer.stop()
            self._timer = None

    def _tick_elapsed(self) -> None:
        if self._started_at is None or not self.is_mounted:
            return
        self.query_one(".busy-elapsed", Static).update(format_elapsed(time.monotonic() - self._started_at))

    def _refresh_view(self) -> None:
        if not self.is_mounted:
            return
        self.query_one(".busy-label", Static).update(format_stage_label(self._stage, self._percent))
        elapsed = format_elapsed(time.monotonic() - self._started_at) if self._started_at is not None else "0s"
        self.query_one(".busy-elapsed", Static).update(elapsed)
        bar = self.query_one(".busy-bar", WideBar)
        has_percent = self._percent is not None
        bar.display = has_percent
        if self._percent is not None:
            bar.set_percent(self._percent)

    def start(self, stage: str, *, percent: int | None = None, detail: str | None = None) -> None:
        """Show the busy indicator, reset the elapsed clock, and start ticking."""
        self._stage = stage
        self._percent = max(0, min(100, int(percent))) if percent is not None else None
        self._detail = detail
        self._started_at = time.monotonic()
        self.set_class(True, "shown")
        self._stop_timer()
        if self.is_mounted:
            self._timer = self.set_interval(1.0, self._tick_elapsed)
        self._refresh_view()

    def update_progress(self, stage: str, percent: int | None = None, detail: str | None = None) -> None:
        """Update stage, percentage, and bar without resetting the elapsed clock."""
        self._stage = stage
        self._percent = max(0, min(100, int(percent))) if percent is not None else None
        self._detail = detail
        if not self.has_class("shown"):
            self.set_class(True, "shown")
        self._refresh_view()

    def stop(self) -> None:
        """Hide the busy indicator and stop the elapsed timer."""
        self._stop_timer()
        self._started_at = None
        self._stage = ""
        self._percent = None
        self._detail = None
        self.set_class(False, "shown")
        if self.is_mounted:
            self.query_one(".busy-label", Static).update("")
            self.query_one(".busy-elapsed", Static).update("")
            bar = self.query_one(".busy-bar", WideBar)
            bar.display = False
            bar.set_percent(0)
