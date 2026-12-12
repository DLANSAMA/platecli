"""Cooperative cancellation and throttled progress reporting for long operations.

Rank 10 primitive: stdlib + ``BambuError`` only (never imports Textual or Rich),
so download, slicer, job, interactive, and TUI layers can all share one
progress/cancel contract without violating layer boundaries or CLI startup cost.
"""

from __future__ import annotations

import inspect
import threading
from collections.abc import Callable
from typing import Any

from bambu_cli.errors import BambuError

__all__ = [
    "OperationCancelled",
    "OperationControl",
    "ProgressCallback",
    "call_with_control",
]

ProgressCallback = Callable[[str, int | None, str | None], None]


class OperationCancelled(BambuError):
    """Raised when a cooperative cancellation token is triggered."""

    failed_step = "cancelled"


class OperationControl:
    """Thread-safe progress callback and cooperative cancel flag for a single run.

    Progress updates are throttled so high-speed transfers never flood a UI
    event loop: an update is forwarded only when ``stage`` or ``detail``
    changes, when ``percent`` transitions between ``None`` and an integer, or
    when ``percent`` changes by at least 1 percentage point.
    """

    def __init__(
        self,
        *,
        cancel_event: threading.Event | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> None:
        self.cancel_event: threading.Event = cancel_event if cancel_event is not None else threading.Event()
        self._on_progress = on_progress
        self._lock = threading.Lock()
        self._last_stage: str | None = None
        self._last_percent: int | None = None
        self._last_detail: str | None = None

    def cancel(self) -> None:
        """Signal cooperative cancellation."""
        self.cancel_event.set()

    @property
    def is_cancelled(self) -> bool:
        """True once cancellation has been requested."""
        return self.cancel_event.is_set()

    def check_cancelled(self, message: str = "Operation cancelled.") -> None:
        """Raise ``OperationCancelled`` if cancellation has been requested."""
        if self.cancel_event.is_set():
            raise OperationCancelled(message)

    def report(self, stage: str, percent: int | None = None, detail: str | None = None) -> None:
        """Forward a throttled ``(stage, percent, detail)`` update to ``on_progress``."""
        cb = self._on_progress
        if cb is None or self.cancel_event.is_set():
            return
        clamped = max(0, min(100, int(percent))) if percent is not None else None
        with self._lock:
            if stage == self._last_stage and detail == self._last_detail:
                if clamped == self._last_percent:
                    return
                if clamped is not None and self._last_percent is not None and abs(clamped - self._last_percent) < 1:
                    return
            self._last_stage = stage
            self._last_percent = clamped
            self._last_detail = detail
        cb(stage, clamped, detail)


def call_with_control(
    func: Callable[..., Any],
    *args: Any,
    control: OperationControl | None = None,
    **kwargs: Any,
) -> Any:
    """Invoke ``func(*args, **kwargs)``, passing ``control=...`` only when accepted.

    Keeps injected ``GoSteps``, ``JobSteps``, and ``PipelineService`` test fakes
    backward-compatible: when ``control`` is ``None``, ``func`` is called with no
    extra keyword argument at all; when ``control`` is provided, it is forwarded
    only if ``func`` declares a ``control`` parameter or ``**kwargs``.
    """
    if control is None:
        return func(*args, **kwargs)
    try:
        sig = inspect.signature(func)
    except (TypeError, ValueError):
        return func(*args, **kwargs)
    params = sig.parameters
    accepts_control = "control" in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    if accepts_control:
        return func(*args, control=control, **kwargs)
    return func(*args, **kwargs)
