"""Tests for the interactive `plate go` file picker step."""

from __future__ import annotations

import argparse
import os
import sys
import zipfile
from dataclasses import replace

import pytest

from bambu_cli import context as _context
from bambu_cli import utils
from bambu_cli.catalog import CatalogEntry, FileCatalog
from bambu_cli.context import RuntimeContext, Settings
from bambu_cli.interactive import prompts as prompts_mod
from bambu_cli.interactive.session import GoDeps, GoSteps, cmd_go
from tests.test_interactive_session import Recorder, ScriptedPrompts, _make_stl, _sliced_3mf


@pytest.fixture(autouse=True)
def _tty(monkeypatch):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    yield


@pytest.fixture(autouse=True)
def _reset_context():
    saved = _context.get_current()
    yield
    _context.set_current(saved)
    utils._JSON_EMITTED = False
    utils._LAST_ERROR_PAYLOAD = None
    utils._LAST_DOWNLOAD_PAYLOAD = None


def _install_ready_settings(tmp_path, **overrides):
    orca = tmp_path / "orca"
    orca.write_text("#!/bin/sh\n", encoding="utf-8")
    os.chmod(orca, 0o755)
    profiles = tmp_path / "profiles"
    (profiles / "process").mkdir(parents=True)
    settings = Settings(
        printer_ip="192.168.1.23",
        printer_model="P1S",
        nozzle_size="0.4",
        orca_slicer=str(orca),
        profiles_dir=str(profiles),
    )
    settings = replace(settings, **overrides)
    _context.set_current(RuntimeContext(settings=settings))
    return settings


def _args(**overrides):
    ns = argparse.Namespace(cmd="go", source=None, json=False, sim=False)
    for k, v in overrides.items():
        setattr(ns, k, v)
    return ns


def _multi_zip(tmp_path, name="box.zip") -> str:
    p = tmp_path / name
    with zipfile.ZipFile(p, "w") as zf:
        zf.writestr("body.stl", b"solid body\n" + b"x" * 200 + b"\nendsolid body\n")
        zf.writestr("lid.stl", b"solid lid\nendsolid lid\n")
    return str(p)


def _single_zip(tmp_path, name="single.zip") -> str:
    p = tmp_path / name
    with zipfile.ZipFile(p, "w") as zf:
        zf.writestr("only.stl", b"solid only\nendsolid only\n")
    return str(p)


def test_go_prompts_for_file_on_multi_file_zip_and_extracts_selected_part(tmp_path):
    _install_ready_settings(tmp_path)
    zpath = _multi_zip(tmp_path)
    sliced = _sliced_3mf(tmp_path, "lid.gcode.3mf")

    slicer = Recorder(return_value=sliced)
    job = Recorder(return_value=sliced)
    prompts = ScriptedPrompts(
        [
            zpath,  # source
            "lid.stl",  # file picker choice
            True,  # print on this printer?
            "PLA",  # material
            "standard",  # quality
            False,  # supports
            "print",  # preview action
        ]
    )

    steps = GoSteps(slice=slicer, job=job, ams_material=lambda _args: None)
    cmd_go(_args(), deps=GoDeps(prompts=prompts, steps=steps))

    assert any("file" in q.lower() for q in prompts.asked if q.startswith("choice:")), prompts.asked
    assert len(slicer.calls) == 1
    assert slicer.calls[0].file.endswith("lid.stl")
    assert len(job.calls) == 1


def test_go_skips_file_picker_on_single_file_zip(tmp_path):
    _install_ready_settings(tmp_path)
    zpath = _single_zip(tmp_path)
    sliced = _sliced_3mf(tmp_path, "only.gcode.3mf")

    slicer = Recorder(return_value=sliced)
    job = Recorder(return_value=sliced)
    prompts = ScriptedPrompts(
        [
            zpath,  # source (single-file zip -> no file picker prompt)
            True,  # print on this printer?
            "PLA",  # material
            "standard",  # quality
            False,  # supports
            "print",  # preview action
        ]
    )

    steps = GoSteps(slice=slicer, job=job, ams_material=lambda _args: None)
    cmd_go(_args(), deps=GoDeps(prompts=prompts, steps=steps))

    assert not any("file" in q.lower() for q in prompts.asked if q.startswith("choice:")), prompts.asked
    assert slicer.calls[0].file.endswith("only.stl")


def test_go_prompts_for_file_on_multi_file_printables_url_and_passes_file_to_download(tmp_path):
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
    job = Recorder(return_value=sliced)

    prompts = ScriptedPrompts(
        [
            "https://www.printables.com/model/123-demo",  # source
            "lid.stl",  # file picker
            True,  # print on this printer?
            "PLA",  # material
            "standard",  # quality
            False,  # supports
            "print",  # preview action
        ]
    )

    steps = GoSteps(
        download=downloader,
        slice=slicer,
        job=job,
        ams_material=lambda _args: None,
        list_files=lambda _src: catalog,
    )
    cmd_go(_args(), deps=GoDeps(prompts=prompts, steps=steps))

    assert any("file" in q.lower() for q in prompts.asked if q.startswith("choice:")), prompts.asked
    assert len(downloader.calls) == 1
    assert downloader.calls[0].file == "lid.stl"


def test_go_file_picker_cancel_exits_cleanly(tmp_path, capsys):
    from bambu_cli.errors import BambuError

    _install_ready_settings(tmp_path)
    zpath = _multi_zip(tmp_path)

    prompts = ScriptedPrompts([zpath, prompts_mod.CANCELLED])
    steps = GoSteps(ams_material=lambda _args: None)
    with pytest.raises(BambuError) as exc_info:
        cmd_go(_args(), deps=GoDeps(prompts=prompts, steps=steps))
    assert exc_info.value.failed_step == "cancelled"
    assert "cancelled" in capsys.readouterr().err.lower()
