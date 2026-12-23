"""Textual pilot tests for the TUI FilePickerModal in PrepareScreen."""

from __future__ import annotations

import zipfile

import pytest

pytest.importorskip("textual")

from bambu_cli.catalog import CatalogEntry, FileCatalog  # noqa: E402
from bambu_cli.interactive.core import GoSteps  # noqa: E402
from bambu_cli.tui.app import PlateApp  # noqa: E402
from bambu_cli.tui.screens.file_picker import FilePickerModal  # noqa: E402
from bambu_cli.tui.screens.prepare import PrepareScreen  # noqa: E402
from tests.test_tui_prepare import (  # noqa: E402
    Recorder,
    _args,
    _deps,
    _install_ready_settings,
    _make_stl,
    _open_prepare,
    _settle,
    _sliced_3mf,
    _submit_source,
)


def _multi_zip(tmp_path, name="parts.zip") -> str:
    p = tmp_path / name
    with zipfile.ZipFile(p, "w") as zf:
        zf.writestr("body.stl", b"solid body\n" + b"x" * 200 + b"\nendsolid body\n")
        zf.writestr("lid.stl", b"solid lid\nendsolid lid\n")
    return str(p)


def _single_zip(tmp_path, name="one.zip") -> str:
    p = tmp_path / name
    with zipfile.ZipFile(p, "w") as zf:
        zf.writestr("only.stl", b"solid only\nendsolid only\n")
    return str(p)


@pytest.mark.asyncio
async def test_tui_opens_file_picker_for_multi_file_zip_and_slices_selected_part(tmp_path):
    _install_ready_settings(tmp_path)
    zpath = _multi_zip(tmp_path)
    sliced = _sliced_3mf(tmp_path, "lid.gcode.3mf")

    slicer = Recorder(return_value=sliced)
    steps = GoSteps(slice=slicer)
    app = PlateApp(_args(), deps=_deps(steps=steps))

    async with app.run_test(size=(120, 40)) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        await _submit_source(pilot, screen, zpath)

        # Multi-file ZIP should open FilePickerModal before slicing.
        assert isinstance(app.screen, FilePickerModal)
        assert len(slicer.calls) == 0

        # Select the second entry ("lid.stl") and confirm.
        await pilot.click("#file-choice-2")
        await pilot.click("#file-picker-select")
        await _settle(pilot)

        assert len(slicer.calls) == 1
        assert slicer.calls[0].file.endswith("lid.stl")


@pytest.mark.asyncio
async def test_tui_skips_file_picker_for_single_file_zip(tmp_path):
    _install_ready_settings(tmp_path)
    zpath = _single_zip(tmp_path)
    sliced = _sliced_3mf(tmp_path, "only.gcode.3mf")

    slicer = Recorder(return_value=sliced)
    steps = GoSteps(slice=slicer)
    app = PlateApp(_args(), deps=_deps(steps=steps))

    async with app.run_test(size=(120, 40)) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        await _submit_source(pilot, screen, zpath)

        assert not isinstance(app.screen, FilePickerModal)
        assert len(slicer.calls) == 1
        assert slicer.calls[0].file.endswith("only.stl")


@pytest.mark.asyncio
async def test_tui_file_picker_cancel_aborts_slice(tmp_path):
    _install_ready_settings(tmp_path)
    zpath = _multi_zip(tmp_path)
    slicer = Recorder()

    steps = GoSteps(slice=slicer)
    app = PlateApp(_args(), deps=_deps(steps=steps))

    async with app.run_test(size=(120, 40)) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        await _submit_source(pilot, screen, zpath)

        assert isinstance(app.screen, FilePickerModal)
        await pilot.click("#file-picker-cancel")
        await _settle(pilot)

        assert isinstance(app.screen, PrepareScreen)
        assert len(slicer.calls) == 0


@pytest.mark.asyncio
async def test_tui_opens_file_picker_for_multi_file_printables_url(tmp_path):
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path, "lid.stl")
    sliced = _sliced_3mf(tmp_path, "lid.gcode.3mf")

    catalog = FileCatalog(
        source="https://www.printables.com/model/123-demo",
        source_kind="printables",
        title="Demo",
        entries=(
            CatalogEntry(index=1, name="body.stl", format="stl", size_bytes=2048, is_default=True, file_id="1"),
            CatalogEntry(index=2, name="lid.stl", format="stl", size_bytes=512, is_default=False, file_id="2"),
        ),
    )

    downloader = Recorder(return_value=stl)
    slicer = Recorder(return_value=sliced)
    steps = GoSteps(
        download=downloader,
        slice=slicer,
        list_files=lambda _src: catalog,
    )
    app = PlateApp(_args(), deps=_deps(steps=steps))

    async with app.run_test(size=(120, 40)) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        await _submit_source(pilot, screen, "https://www.printables.com/model/123-demo")

        assert isinstance(app.screen, FilePickerModal)
        await pilot.click("#file-choice-2")
        await pilot.click("#file-picker-select")
        await _settle(pilot)

        assert len(downloader.calls) == 1
        assert downloader.calls[0].file == "lid.stl"


@pytest.mark.asyncio
async def test_file_picker_uses_form_scroll_and_opens_help_with_f1_and_ctrl_g(tmp_path):
    from bambu_cli.tui.form_focus import FormScroll
    from bambu_cli.tui.screens.help import HelpScreen

    _install_ready_settings(tmp_path)
    zpath = _multi_zip(tmp_path)
    app = PlateApp(_args(), _deps(steps=GoSteps(slice=Recorder())))

    async with app.run_test(size=(120, 40)) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        await _submit_source(pilot, screen, zpath)

        assert isinstance(app.screen, FilePickerModal)
        body = app.screen.query_one("#file-picker-body")
        assert isinstance(body, FormScroll)
        assert body.can_focus is False
        assert body not in app.screen.focus_chain

        for key in ("f1", "ctrl+g"):
            await pilot.press(key)
            await _settle(pilot)
            assert isinstance(app.screen, HelpScreen)
            await pilot.press("escape")
            await _settle(pilot)
            assert isinstance(app.screen, FilePickerModal)
