"""While a profile switch is in flight the top bar names the switch.

It used to read the active printer straight from the context, so a status that
arrived mid-switch showed one printer's label next to another printer's state.
"""

from __future__ import annotations

import asyncio
import threading

import pytest

pytest.importorskip("textual")

from textual.widgets import Static  # noqa: E402

from bambu_cli import config as _config  # noqa: E402
from bambu_cli import context as _context  # noqa: E402
from bambu_cli.tui.app import PlateApp  # noqa: E402
from bambu_cli.tui.deps import TuiDeps  # noqa: E402
from tests.test_tui_profile_switch import _args, _multi_raw_config, _settle, _snap  # noqa: E402
from tests.tui_text import widget_text  # noqa: E402


class _SlowSwitch:
    def __init__(self) -> None:
        self.started = threading.Event()
        self.release = threading.Event()

    def fetch(self, _args):
        return _snap(state="RUNNING")

    def switch_profile(self, printer_name: str) -> None:
        self.started.set()
        self.release.wait(timeout=5)
        _config.apply_config(_context.current_raw_config(), printer_name=printer_name)

    def close(self) -> None:
        pass


async def test_the_label_names_the_switch_until_it_finishes(tmp_path):
    _config.apply_config(_multi_raw_config(tmp_path, default_printer="left-p1s"), printer_name="left-p1s")
    provider = _SlowSwitch()
    app = PlateApp(_args(printer="left-p1s"), TuiDeps(status_provider=provider, poll_interval=0.01))

    async with app.run_test(size=(80, 24)) as pilot:
        await _settle(pilot)
        app._on_profile_selected("right-p1s")
        assert await asyncio.to_thread(provider.started.wait, 5)
        await pilot.pause()
        label = widget_text(app.screen.query_one("#topbar-printer", Static))
        assert "Switching to right-p1s" in label
        assert "192.168.1.2" not in label  # neither printer's address while it is in flight

        provider.release.set()
        await _settle(pilot)
        await _settle(pilot)
        label = widget_text(app.screen.query_one("#topbar-printer", Static))
        assert "right-p1s · P1S · 192.168.1.22" in label
        assert app.profile_switch_target is None
