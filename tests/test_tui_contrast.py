"""WCAG 2.2 AA contrast enforcement for TUI controls, badges, and footer keys.

Headless Textual pilot tests that verify:
- Every ``TopBar`` status badge tone (``active``, ``paused``, ``done``, ``error``,
  ``busy``, ``idle``) achieves at least 4.5:1 contrast in both ``platecli`` and
  ``platecli-light``.
- ``SettingsScreen`` ``.settings-input`` placeholders achieve at least 4.5:1
  contrast in both unfocused and focused states across both themes.
- All ``SettingsScreen`` ``Select`` controls (``SelectCurrent > #label``)
  achieve at least 4.5:1 contrast across unfocused/focused, blank/selected, and
  valid/invalid states in both themes.
- ``FooterKey`` ``.footer-key--key`` and ``.footer-key--description`` achieve at
  least 4.5:1 contrast in both themes.
- ``TempCard.-heating .temp-caption`` retains at least 4.5:1 contrast in both
  themes.
"""

from __future__ import annotations

import argparse
import time

import pytest

pytest.importorskip("textual")

from textual.widgets import Input, Select, Static  # noqa: E402
from textual.widgets._footer import FooterKey  # noqa: E402
from textual.widgets._select import SelectCurrent  # noqa: E402

from bambu_cli import context as _context  # noqa: E402
from bambu_cli.tui.app import PlateApp  # noqa: E402
from bambu_cli.tui.deps import TuiDeps  # noqa: E402
from bambu_cli.tui.screens.settings import SettingsScreen  # noqa: E402
from bambu_cli.tui.services import StateBadge, StatusSnapshot  # noqa: E402
from bambu_cli.tui.theme import THEMES  # noqa: E402
from bambu_cli.tui.widgets.temps import TempCard  # noqa: E402
from bambu_cli.tui.widgets.topbar import TONES, TopBar  # noqa: E402

_WCAG_AA_MIN_RATIO = 4.5
_THEME_NAMES = tuple(theme.name for theme in THEMES)


class _IdleStatus:
    def fetch(self, args: argparse.Namespace) -> StatusSnapshot:
        return StatusSnapshot(ok=True, raw={"gcode_state": "IDLE", "mc_percent": 0}, ams={"units": []})


@pytest.fixture(autouse=True)
def _reset_context():
    saved = _context.get_current()
    yield
    _context.set_current(saved)


def _linearize_channel(channel: int) -> float:
    srgb = channel / 255.0
    if srgb <= 0.04045:
        return srgb / 12.92
    return ((srgb + 0.055) / 1.055) ** 2.4


def _relative_luminance(rgb: tuple[int, int, int]) -> float:
    r, g, b = rgb
    return 0.2126 * _linearize_channel(r) + 0.7152 * _linearize_channel(g) + 0.0722 * _linearize_channel(b)


def _contrast_ratio(fg: tuple[int, int, int], bg: tuple[int, int, int]) -> float:
    l1 = _relative_luminance(fg)
    l2 = _relative_luminance(bg)
    lighter, darker = max(l1, l2), min(l1, l2)
    return (lighter + 0.05) / (darker + 0.05)


def _app(theme_name: str) -> PlateApp:
    args = argparse.Namespace(cmd="tui", sim=False, json=False, verbose=False)
    app = PlateApp(args, TuiDeps(status_provider=_IdleStatus()))
    app.theme = theme_name
    return app


@pytest.mark.parametrize("theme_name", _THEME_NAMES)
async def test_topbar_badge_tones_meet_wcag_aa_contrast(theme_name: str) -> None:
    app = _app(theme_name)
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        topbar = app.screen.query_one(TopBar)
        badge = topbar.query_one("#topbar-badge", Static)

        for tone in TONES:
            topbar.show_status(StateBadge(label=tone.title(), tone=tone))
            await pilot.pause()
            style = badge.rich_style
            assert style.color is not None and style.bgcolor is not None
            ratio = _contrast_ratio(style.color.triplet, style.bgcolor.triplet)
            assert ratio >= _WCAG_AA_MIN_RATIO, (
                f"TopBar tone {tone!r} in {theme_name!r} failed WCAG AA: "
                f"{style.color.name} on {style.bgcolor.name} = {ratio:.2f}:1"
            )


@pytest.mark.parametrize("theme_name", _THEME_NAMES)
async def test_settings_input_placeholders_meet_wcag_aa_contrast(theme_name: str) -> None:
    app = _app(theme_name)
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        app.push_screen(SettingsScreen())
        await pilot.pause()

        inputs = [w for w in app.screen.query("Input.settings-input") if isinstance(w, Input) and w.placeholder]
        assert len(inputs) >= 2

        target = inputs[0]
        other = inputs[1]

        # Unfocused state: move focus to a sibling input so target is unfocused.
        other.focus()
        await pilot.pause()
        assert not target.has_focus
        unfocused_style = target.get_component_rich_style("input--placeholder")
        assert unfocused_style.color is not None and unfocused_style.bgcolor is not None
        unfocused_ratio = _contrast_ratio(unfocused_style.color.triplet, unfocused_style.bgcolor.triplet)
        assert unfocused_ratio >= _WCAG_AA_MIN_RATIO, (
            f"Unfocused .settings-input placeholder in {theme_name!r} failed WCAG AA: "
            f"{unfocused_style.color.name} on {unfocused_style.bgcolor.name} = {unfocused_ratio:.2f}:1"
        )

        # Focused state: focus target and verify placeholder over focus fill.
        target.focus()
        await pilot.pause()
        assert target.has_focus
        focused_style = target.get_component_rich_style("input--placeholder")
        assert focused_style.color is not None and focused_style.bgcolor is not None
        focused_ratio = _contrast_ratio(focused_style.color.triplet, focused_style.bgcolor.triplet)
        assert focused_ratio >= _WCAG_AA_MIN_RATIO, (
            f"Focused .settings-input placeholder in {theme_name!r} failed WCAG AA: "
            f"{focused_style.color.name} on {focused_style.bgcolor.name} = {focused_ratio:.2f}:1"
        )


@pytest.mark.parametrize("theme_name", _THEME_NAMES)
async def test_settings_select_labels_meet_wcag_aa_contrast(theme_name: str) -> None:
    app = _app(theme_name)
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        app.push_screen(SettingsScreen())
        await pilot.pause()

        selects = [w for w in app.screen.query("Select.settings-input") if isinstance(w, Select)]
        assert len(selects) == 5
        other = app.screen.query_one("#set-layer-height", Input)

        for select in selects:
            current = select.query_one(SelectCurrent)
            label = current.query_one("#label", Static)
            first_option = select._options[1][1] if select._allow_blank else select._options[0][1]
            value_states = (
                (("blank", Select.NULL), ("selected", first_option))
                if select._allow_blank
                else (("selected", first_option),)
            )

            for value_name, value in value_states:
                select.value = value
                for invalid in (False, True):
                    select.set_class(invalid, "-invalid")
                    for focused in (False, True):
                        if focused:
                            select.focus()
                        else:
                            other.focus()
                        await pilot.pause()

                        assert select.has_focus_within is focused
                        assert current.has_class("-has-value") is (value_name == "selected")
                        style = label.rich_style
                        assert style.color is not None and style.bgcolor is not None
                        ratio = _contrast_ratio(style.color.triplet, style.bgcolor.triplet)
                        state = (
                            f"{'focused' if focused else 'unfocused'}/{value_name}/{'invalid' if invalid else 'valid'}"
                        )
                        assert ratio >= _WCAG_AA_MIN_RATIO, (
                            f"Select #{select.id} ({state}) in {theme_name!r} failed WCAG AA: "
                            f"{style.color.name} on {style.bgcolor.name} = {ratio:.2f}:1"
                        )
            select.remove_class("-invalid")


@pytest.mark.parametrize("theme_name", _THEME_NAMES)
async def test_footer_keys_meet_wcag_aa_contrast(theme_name: str) -> None:
    app = _app(theme_name)
    async with app.run_test(size=(100, 30)) as pilot:
        deadline = time.monotonic() + 5.0
        await pilot.pause()
        keys = [w for w in app.screen.query(FooterKey) if isinstance(w, FooterKey)]
        while not keys and time.monotonic() < deadline:
            await pilot.pause(0.02)
            keys = [w for w in app.screen.query(FooterKey) if isinstance(w, FooterKey)]
        assert keys, f"Expected rendered FooterKey widgets in {theme_name!r}"

        for footer_key in keys:
            for component in ("footer-key--key", "footer-key--description"):
                style = footer_key.get_component_rich_style(component)
                assert style.color is not None and style.bgcolor is not None
                ratio = _contrast_ratio(style.color.triplet, style.bgcolor.triplet)
                assert ratio >= _WCAG_AA_MIN_RATIO, (
                    f"FooterKey .{component} ({footer_key.key!r}) in {theme_name!r} failed WCAG AA: "
                    f"{style.color.name} on {style.bgcolor.name} = {ratio:.2f}:1"
                )


@pytest.mark.parametrize("theme_name", _THEME_NAMES)
async def test_temp_card_heating_caption_meets_wcag_aa_contrast(theme_name: str) -> None:
    app = _app(theme_name)
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        card = app.screen.query_one("#temp-nozzle", TempCard)
        card.add_class("-heating")
        await pilot.pause()

        caption = card.query_one(".temp-caption", Static)
        style = caption.rich_style
        assert style.color is not None and style.bgcolor is not None
        ratio = _contrast_ratio(style.color.triplet, style.bgcolor.triplet)
        assert ratio >= _WCAG_AA_MIN_RATIO, (
            f"TempCard.-heating .temp-caption in {theme_name!r} failed WCAG AA: "
            f"{style.color.name} on {style.bgcolor.name} = {ratio:.2f}:1"
        )
