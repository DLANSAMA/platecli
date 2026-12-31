"""Pre-sliced G-code is held to the heater limits before it reaches the printer.

``plate gcode`` refused ``M104 S400`` while a downloaded 3MF carrying the same
line went straight to the SD card through ``upload``/``job``/``send``: platecli
never generated that G-code, so nothing had checked it.
"""

from __future__ import annotations

import argparse
import io
import zipfile

import pytest

from bambu_cli.commands.files import cmd_upload
from bambu_cli.constants import EXIT_FILE_ERROR
from bambu_cli.errors import BambuError
from bambu_cli.gcode_limits import file_heater_problem

_STAMP = (2026, 1, 1, 0, 0, 0)


class _Printer:
    simulation_mode = False

    def __init__(self):
        self.uploads = []
        self.model_dir = "/model/"

    def status(self, timeout=None, retries=2, *, require_complete=True, fresh=False):
        return {"gcode_state": "IDLE"}

    def storage_layout(self, timeout=None, ftp=None):
        return self.model_dir

    def remote_file_path(self, filename, timeout=None):
        return f"{self.model_dir}{filename}"

    def upload_file(self, local, remote, **kwargs):
        self.uploads.append(remote)
        return True


def _three_mf(path, members):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(zipfile.ZipInfo("[Content_Types].xml", date_time=_STAMP), "<Types/>")
        for name, text in members.items():
            zf.writestr(zipfile.ZipInfo(name, date_time=_STAMP), text)
    path.write_bytes(buf.getvalue())
    return path


def _upload(path, printer, dry_run=False):
    args = argparse.Namespace(file=str(path), dry_run=dry_run, json=False, progress=False)
    return cmd_upload(args, ctx=argparse.Namespace(printer=lambda: printer))


BAMBU_LIKE = (
    "; HEADER_BLOCK_START\n; nozzle_temperature = 220\n; HEADER_BLOCK_END\n"
    "M140 S55 ; set bed temperature\n"
    "M104 S220 ; Set nozzle\n"
    "M109 S25 H140\n"
    "M190 S55\n"
    "G28\n"
    "M104 T1 S230\n"
    "M106 P1 S255\n"
    "M104 S0\n"
)


@pytest.mark.parametrize(
    "line",
    [
        "M104 S400",
        "M109 S2200 ; typo",
        "M140 S200",
        "M190 T0 S900",
        "  m104 s351",
        "N12 M104 S999",
        "M104 S2e3",
        "M191 S90",
        "M141 S70 ; chamber",
        "m191 r70",
        "M104 B400",
        "M109 T0 B999",
    ],
)
def test_a_hot_plate_in_a_3mf_is_refused_before_upload(tmp_path, line):
    path = _three_mf(tmp_path / "model.gcode.3mf", {"Metadata/plate_1.gcode": BAMBU_LIKE + line + "\n"})
    printer = _Printer()
    with pytest.raises(BambuError) as excinfo:
        _upload(path, printer)
    assert excinfo.value.exit_code == EXIT_FILE_ERROR
    assert "Metadata/plate_1.gcode line 12" in str(excinfo.value)
    assert printer.uploads == []


def test_a_plain_gcode_file_with_a_hot_chamber_is_refused(tmp_path):
    path = tmp_path / "hot.gcode"
    path.write_text("G28\nM141 S40\nM191 S90\n")
    assert file_heater_problem(path) == "hot.gcode line 3: Chamber temperature 90 °C is above the 65 °C limit."


def test_chamber_and_autotemp_lines_within_limits_pass(tmp_path):
    path = tmp_path / "ok.gcode"
    path.write_text("M141 S65 ; chamber\nM191 S60\nM104 S220 B250\nM109 S220 B350 ; autotemp\n")
    assert file_heater_problem(path) is None


def test_file_scan_ignores_comment_text_as_before(tmp_path):
    """The file path strips ';' comments: prose or numbers there never refuse a print."""
    path = tmp_path / "comments.gcode"
    path.write_text("M104 S220 ; S999\nM141 S40 ; M191 S99\nM104 S200 ; Set nozzle B9999\n")
    assert file_heater_problem(path) is None


def test_peak_targets_show_nozzle_and_bed_only(tmp_path):
    from bambu_cli.gcode_limits import peak_heater_targets

    path = tmp_path / "peaks.gcode"
    path.write_text("M141 S60\nM191 S60\nM140 S55\nM104 S210\nM104 S230 B250\n")
    assert peak_heater_targets(path) == {"bed": 55.0, "nozzle": 250.0}
    chamber_only = tmp_path / "chamber.gcode"
    chamber_only.write_text("M141 S60\n")
    assert peak_heater_targets(chamber_only) == {}


def test_a_hot_chamber_in_a_3mf_is_refused_before_upload(tmp_path):
    path = _three_mf(tmp_path / "model.gcode.3mf", {"Metadata/plate_1.gcode": BAMBU_LIKE + "M191 S90\n"})
    printer = _Printer()
    with pytest.raises(BambuError) as excinfo:
        _upload(path, printer)
    assert "Metadata/plate_1.gcode line 12" in str(excinfo.value)
    assert "Chamber temperature 90" in str(excinfo.value)
    assert printer.uploads == []


def test_every_plate_is_checked_not_only_the_first(tmp_path):
    path = _three_mf(
        tmp_path / "two.3mf",
        {"Metadata/plate_1.gcode": BAMBU_LIKE, "Metadata/plate_2.gcode": "G28\nM140 S300\n"},
    )
    assert "Metadata/plate_2.gcode line 2" in file_heater_problem(path)


def test_a_plain_gcode_file_is_checked(tmp_path):
    path = tmp_path / "hot.gcode"
    path.write_text("G28\nM104 S500\n")
    printer = _Printer()
    with pytest.raises(BambuError) as excinfo:
        _upload(path, printer, dry_run=True)
    assert "hot.gcode line 2" in str(excinfo.value)
    assert printer.uploads == []


def test_ordinary_sliced_output_uploads(tmp_path):
    path = _three_mf(tmp_path / "model.gcode.3mf", {"Metadata/plate_1.gcode": BAMBU_LIKE})
    printer = _Printer()
    assert _upload(path, printer) == "model.gcode.3mf"
    assert printer.uploads == ["/model/model.gcode.3mf"]


def test_a_member_that_cannot_be_read_fails_closed(tmp_path):
    path = _three_mf(tmp_path / "broken.3mf", {"Metadata/plate_1.gcode": "M104 S220\n" * 2000})
    data = bytearray(path.read_bytes())
    start = data.index(b"Metadata/plate_1.gcode") + len(b"Metadata/plate_1.gcode")
    data[start : start + 40] = b"\xff" * 40  # corrupt the deflate stream right after the local header
    path.write_bytes(bytes(data))
    problem = file_heater_problem(path)
    assert problem and "could not read Metadata/plate_1.gcode" in problem


def test_job_dry_run_reports_the_refusal_too(tmp_path, capsys):
    import json

    from bambu_cli.cli import build_parser
    from tests.bambu_test_base import model_context
    from bambu_cli.job import JobSteps, _run_job

    path = _three_mf(tmp_path / "model.3mf", {"Metadata/plate_1.gcode": "G28\nM104 S400\n"})
    args = build_parser().parse_args(["job", str(path), "--dry-run", "--json"])
    with pytest.raises(BambuError):
        _run_job(model_context(), args, JobSteps())
    payload = json.loads(capsys.readouterr().out)
    assert payload["failed_step"] == "validate"
    assert "above the 350 °C limit" in payload["error"]


# --- found by the independent review of the S-1 fix --------------------------


def test_a_duplicate_member_name_cannot_hide_a_hot_plate(tmp_path):
    """ZipFile.open(name) returns the LAST entry of a name; an unzip that takes the first would run it."""
    path = tmp_path / "dup.3mf"
    with zipfile.ZipFile(path, "w") as zf, pytest.warns(UserWarning, match="Duplicate name"):
        zf.writestr(zipfile.ZipInfo("Metadata/plate_1.gcode", date_time=_STAMP), "M104 S400\n")
        zf.writestr(zipfile.ZipInfo("Metadata/plate_1.gcode", date_time=_STAMP), "M104 S220\n")
    assert "above the 350 °C limit" in file_heater_problem(path)
    from bambu_cli.gcode_limits import peak_heater_targets

    assert peak_heater_targets(path) == {"nozzle": 400.0}


@pytest.mark.parametrize("eol", ["\r", "\r\n", "\n"])
def test_every_line_ending_is_a_line_break(tmp_path, eol):
    path = tmp_path / "part.gcode"
    path.write_bytes(eol.join(["G28", "M104 S220", "M104 S400", ""]).encode())
    assert file_heater_problem(path) == "part.gcode line 3: Nozzle temperature 400 °C is above the 350 °C limit."


def test_a_crlf_split_across_read_chunks_is_one_line_break(tmp_path, monkeypatch):
    from bambu_cli import gcode_limits

    monkeypatch.setattr(gcode_limits, "_CHUNK", 4)  # "G28\r" | "\nM10" ...
    path = tmp_path / "part.gcode"
    path.write_bytes(b"G28\r\nM104 S220\r\nM104 S400\r\n")
    assert file_heater_problem(path).startswith("part.gcode line 3:")


def test_a_line_too_long_to_check_is_refused_without_reading_it_whole(tmp_path, monkeypatch):
    from bambu_cli import gcode_limits

    monkeypatch.setattr(gcode_limits, "MAX_LINE_BYTES", 64)
    monkeypatch.setattr(gcode_limits, "_CHUNK", 16)
    path = _three_mf(tmp_path / "bomb.3mf", {"Metadata/plate_1.gcode": "G28\n" + "M" * 10_000})
    reads = []
    real_open = zipfile.ZipFile.open

    def counting_open(self, *a, **kw):
        fh = real_open(self, *a, **kw)
        real_read = fh.read
        fh.read = lambda n=-1: reads.append(n) or real_read(n)
        return fh

    monkeypatch.setattr(zipfile.ZipFile, "open", counting_open)
    assert "Metadata/plate_1.gcode line 2 is over" in file_heater_problem(path)
    assert all(n == 16 for n in reads), "a read was not bounded"
    assert gcode_limits.peak_heater_targets(path) is None


def test_a_3mf_that_cannot_be_opened_is_refused(tmp_path):
    path = tmp_path / "model.3mf"
    path.write_bytes(b"not a zip at all")
    printer = _Printer()
    with pytest.raises(BambuError) as excinfo:
        _upload(path, printer)
    assert "could not open it as a 3MF" in str(excinfo.value)
    assert printer.uploads == []


@pytest.mark.parametrize("member", ["hot.gcode", "hot.gcode.3mf"])
def test_job_dry_run_of_a_zip_checks_the_member_too(tmp_path, capsys, member):
    import json

    from bambu_cli.cli import build_parser
    from tests.bambu_test_base import model_context
    from bambu_cli.job import JobSteps, _run_job

    hot = "G28\nM140 S200\n"
    inner = _three_mf(tmp_path / "inner.3mf", {"Metadata/plate_1.gcode": hot}).read_bytes()
    archive = tmp_path / "bundle.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr(member, inner if member.endswith(".3mf") else hot)
    args = build_parser().parse_args(["job", str(archive), "--dry-run", "--json"])
    with pytest.raises(BambuError):
        _run_job(model_context(), args, JobSteps())
    payload = json.loads(capsys.readouterr().out)
    assert payload["failed_step"] == "validate"
    assert "above the 150 °C limit" in payload["error"]


@pytest.mark.security
def test_oversized_gcode_member_in_3mf_is_refused_before_end(tmp_path, monkeypatch):
    from bambu_cli import gcode_limits

    monkeypatch.setattr(gcode_limits, "MAX_GCODE_MEMBER_BYTES", 1024)
    monkeypatch.setattr(gcode_limits, "_CHUNK", 256)
    body = (";" + " " * 126 + "\n") * 20 + "M104 S999\n"
    path = _three_mf(tmp_path / "big.3mf", {"Metadata/plate_1.gcode": body})
    problem = file_heater_problem(path)
    assert problem is not None
    assert "size limit" in problem
    assert "350" not in problem
    assert gcode_limits.peak_heater_targets(path) is None


@pytest.mark.security
def test_streaming_gcode_member_with_spoofed_small_header_stops_at_limit(tmp_path, monkeypatch):
    from bambu_cli import gcode_limits

    monkeypatch.setattr(gcode_limits, "MAX_GCODE_MEMBER_BYTES", 512)
    monkeypatch.setattr(gcode_limits, "_CHUNK", 128)
    body = ((";" + " " * 62 + "\n") * 20 + "M104 S999\n").encode()
    path = _three_mf(tmp_path / "spoof.3mf", {"Metadata/plate_1.gcode": "G28\n"})

    # Simulate a spoofed small ZipInfo.file_size whose stream yields more bytes than declared
    # (as happens on Python <3.12 or with streaming data descriptors).
    monkeypatch.setattr(zipfile.ZipFile, "open", lambda self, info, *a, **kw: io.BytesIO(body))
    problem = file_heater_problem(path)
    assert problem is not None
    assert "exceeded the 512 bytes decompressed size limit" in problem
    assert "350" not in problem
    assert gcode_limits.peak_heater_targets(path) is None


@pytest.mark.security
def test_multiple_gcode_members_exceeding_cumulative_cap_are_refused(tmp_path, monkeypatch):
    from bambu_cli import gcode_limits

    monkeypatch.setattr(gcode_limits, "MAX_GCODE_MEMBER_BYTES", 2000)
    monkeypatch.setattr(gcode_limits, "MAX_GCODE_ARCHIVE_BYTES", 3000)
    plate = (";" + " " * 98 + "\n") * 18  # 1800 bytes (< 2000 per-member, 2 plates = 3600 > 3000)
    path = _three_mf(
        tmp_path / "multi.3mf",
        {"Metadata/plate_1.gcode": plate, "Metadata/plate_2.gcode": plate},
    )
    problem = file_heater_problem(path)
    assert problem is not None
    assert "total decompressed size limit" in problem
    assert gcode_limits.peak_heater_targets(path) is None


@pytest.mark.security
def test_cumulative_streaming_cap_with_spoofed_headers_stops_on_second_plate(tmp_path, monkeypatch):
    from bambu_cli import gcode_limits

    monkeypatch.setattr(gcode_limits, "MAX_GCODE_MEMBER_BYTES", 2000)
    monkeypatch.setattr(gcode_limits, "MAX_GCODE_ARCHIVE_BYTES", 2500)
    monkeypatch.setattr(gcode_limits, "_CHUNK", 256)
    plate = ((";" + " " * 98 + "\n") * 18).encode()  # 1800 bytes each
    path = _three_mf(
        tmp_path / "multi_spoof.3mf",
        {"Metadata/plate_1.gcode": "G28\n", "Metadata/plate_2.gcode": "G28\n"},
    )
    monkeypatch.setattr(zipfile.ZipFile, "open", lambda self, info, *a, **kw: io.BytesIO(plate))
    problem = file_heater_problem(path)
    assert problem is not None
    assert "total decompressed size limit" in problem
    assert "Metadata/plate_2.gcode" in problem


@pytest.mark.security
def test_plain_gcode_file_exceeding_size_limit_is_refused(tmp_path, monkeypatch):
    from bambu_cli import gcode_limits

    monkeypatch.setattr(gcode_limits, "MAX_GCODE_MEMBER_BYTES", 256)
    monkeypatch.setattr(gcode_limits, "_CHUNK", 64)
    path = tmp_path / "big.gcode"
    path.write_text((";" + " " * 30 + "\n") * 20 + "M104 S999\n")
    problem = file_heater_problem(path)
    assert problem is not None
    assert "size limit" in problem
    assert gcode_limits.peak_heater_targets(path) is None


@pytest.mark.security
@pytest.mark.parametrize("member", ["big.gcode", "big.3mf"])
def test_zip_member_heater_problem_enforces_size_limit(tmp_path, monkeypatch, member):
    from bambu_cli import gcode_limits

    monkeypatch.setattr(gcode_limits, "MAX_GCODE_MEMBER_BYTES", 512)
    monkeypatch.setattr(gcode_limits, "MAX_GCODE_ARCHIVE_BYTES", 1024)
    body = (";" + " " * 62 + "\n") * 30
    inner = _three_mf(tmp_path / "inner.3mf", {"Metadata/plate_1.gcode": body}).read_bytes()
    archive = tmp_path / "bundle.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(member, inner if member.endswith(".3mf") else body)
    with zipfile.ZipFile(archive) as zf:
        info = zf.getinfo(member)
    problem = gcode_limits.zip_member_heater_problem(str(archive), info)
    assert problem is not None
    assert "size limit" in problem


@pytest.mark.security
def test_job_dry_run_rejects_oversized_3mf_gcode_stream(tmp_path, capsys, monkeypatch):
    import json

    from bambu_cli import gcode_limits
    from bambu_cli.cli import build_parser
    from tests.bambu_test_base import model_context
    from bambu_cli.job import JobSteps, _run_job

    monkeypatch.setattr(gcode_limits, "MAX_GCODE_MEMBER_BYTES", 64 * 1024)
    monkeypatch.setattr(gcode_limits, "_CHUNK", 8 * 1024)
    line = ";" + (" " * 4094) + "\n"
    path = _three_mf(tmp_path / "bomb.3mf", {"Metadata/plate_1.gcode": line * 30 + "M104 S999\n"})
    args = build_parser().parse_args(["job", str(path), "--dry-run", "--json"])
    with pytest.raises(BambuError):
        _run_job(model_context(), args, JobSteps())
    payload = json.loads(capsys.readouterr().out)
    assert payload["failed_step"] == "validate"
    assert "size limit" in payload["error"]
    assert "350" not in payload["error"]


# --- chunk scanner edge cases and regression tests ----------------------------


def test_consecutive_heater_lines_preserve_exact_line_numbers_and_peaks(tmp_path):
    from bambu_cli.gcode_limits import peak_heater_targets

    path = tmp_path / "consecutive.gcode"
    path.write_bytes(b"M140 S55 ; bed\nM104 S220\nM190 S60 ; wait\nM109 S230\nM141 S40\nM104 S400\n")
    assert file_heater_problem(path) == "consecutive.gcode line 6: Nozzle temperature 400 °C is above the 350 °C limit."
    assert peak_heater_targets(path) == {"bed": 60.0, "nozzle": 400.0}


def test_trailing_heater_line_without_final_newline_is_checked(tmp_path):
    from bambu_cli.gcode_limits import peak_heater_targets

    hot = tmp_path / "no_eol_hot.gcode"
    hot.write_bytes(b"G28\nM140 S55\nM104 S400")
    assert file_heater_problem(hot) == "no_eol_hot.gcode line 3: Nozzle temperature 400 °C is above the 350 °C limit."
    assert peak_heater_targets(hot) == {"bed": 55.0, "nozzle": 400.0}

    ok = tmp_path / "no_eol_cr.gcode"
    ok.write_bytes(b"G28\rM104 S225")
    assert file_heater_problem(ok) is None
    assert peak_heater_targets(ok) == {"nozzle": 225.0}


def test_mixed_lf_cr_and_crlf_line_endings_keep_line_numbers_exact(tmp_path):
    from bambu_cli.gcode_limits import peak_heater_targets

    path = tmp_path / "mixed.gcode"
    path.write_bytes(b"G28\r\nM140 S55\r\rM104 S220\nM104 S400\r")
    assert file_heater_problem(path) == "mixed.gcode line 5: Nozzle temperature 400 °C is above the 350 °C limit."
    assert peak_heater_targets(path) == {"bed": 55.0, "nozzle": 400.0}


@pytest.mark.parametrize("chunk_size", [3, 4, 5, 7, 13])
def test_split_crlf_and_heater_commands_across_small_chunks(tmp_path, monkeypatch, chunk_size):
    from bambu_cli import gcode_limits

    monkeypatch.setattr(gcode_limits, "_CHUNK", chunk_size)
    path = tmp_path / "chunked.gcode"
    path.write_bytes(b"G28\r\nM140 S55 ; bed\r\nM104 S220\rM190 S60\nM104 S400")
    assert file_heater_problem(path) == "chunked.gcode line 5: Nozzle temperature 400 °C is above the 350 °C limit."
    assert gcode_limits.peak_heater_targets(path) == {"bed": 60.0, "nozzle": 400.0}


def test_max_line_bytes_refusal_reports_exact_line_number_after_earlier_lines(tmp_path, monkeypatch):
    from bambu_cli import gcode_limits

    monkeypatch.setattr(gcode_limits, "MAX_LINE_BYTES", 32)
    monkeypatch.setattr(gcode_limits, "_CHUNK", 8)
    path = tmp_path / "long.gcode"
    path.write_bytes(b"G28\nM140 S55\nM104 S220\nG1 " + b"X" * 500)
    problem = file_heater_problem(path)
    assert problem is not None
    assert problem.startswith("long.gcode line 4 is over ")
    assert gcode_limits.peak_heater_targets(path) is None


def test_non_ascii_bytes_in_code_are_refused_but_allowed_in_comment(tmp_path):
    ok = tmp_path / "comment_utf8.gcode"
    ok.write_bytes(b"M104 S220 ; caf\xc3\xa9\n")
    assert file_heater_problem(ok) is None

    bad = tmp_path / "code_utf8.gcode"
    bad.write_bytes(b"G28\nM104 S220 \xc3\xa9\n")
    assert file_heater_problem(bad) == "code_utf8.gcode line 2: G-code must be plain ASCII."


def test_large_gcode_scan_avoids_per_line_eol_splitting_and_stays_fast(tmp_path):
    import time

    from bambu_cli import gcode_limits

    assert not hasattr(gcode_limits, "_EOL")
    assert not hasattr(gcode_limits, "_lines")
    assert hasattr(gcode_limits, "_HEATER_CODE")

    header = b"; HEADER\nM140 S60 ; bed\nM104 S220 ; nozzle\n"
    body = b"G1 X123.456 Y78.901 E0.12345 F3000\n" * 250_000
    footer = b"M104 S0\nM140 S0\n"
    path = tmp_path / "large.gcode"
    path.write_bytes(header + body + footer)

    t0 = time.perf_counter()
    problem = file_heater_problem(path)
    scan_s = time.perf_counter() - t0
    assert problem is None
    assert scan_s < 1.0

    t1 = time.perf_counter()
    peaks = gcode_limits.peak_heater_targets(path)
    peak_s = time.perf_counter() - t1
    assert peaks == {"bed": 60.0, "nozzle": 220.0}
    assert peak_s < 1.0


# --- broadened pre-filter regression tests ------------------------------------


_BYPASS_HEATER_LINES = [
    pytest.param(b"(preheat) M104 S400\n", {"nozzle": 400.0}, "above the 350 °C limit", id="inline_comment"),
    pytest.param(b"M+104 S400\n", {"nozzle": 400.0}, "above the 350 °C limit", id="plus_mcode"),
    pytest.param(b"N 10 M104 S400\n", {"nozzle": 400.0}, "above the 350 °C limit", id="spaced_lineno"),
    pytest.param(b"T0 M104 S400\n", {"nozzle": 400.0}, "above the 350 °C limit", id="tool_prefix"),
    pytest.param(b"G28 M140 S200\n", {"bed": 200.0}, "above the 150 °C limit", id="preceding_g28"),
    pytest.param(b"\x0bM104 S400\n", {"nozzle": 400.0}, "above the 350 °C limit", id="vertical_tab"),
    pytest.param(b"\xef\xbb\xbfM104 S400\n", {"nozzle": 400.0}, "above the 350 °C limit", id="utf8_bom"),
]


@pytest.mark.parametrize(("raw_line", "expected_peaks", "expected_error"), _BYPASS_HEATER_LINES)
def test_broadened_prefilter_catches_heater_lines_in_gcode_and_3mf(tmp_path, raw_line, expected_peaks, expected_error):
    from bambu_cli.gcode_limits import peak_heater_targets

    gcode_path = tmp_path / "bypass.gcode"
    gcode_path.write_bytes(raw_line)
    problem = file_heater_problem(gcode_path)
    assert problem is not None and expected_error in problem
    assert peak_heater_targets(gcode_path) == expected_peaks

    three_mf = _three_mf(tmp_path / "bypass.gcode.3mf", {"Metadata/plate_1.gcode": raw_line})
    problem_3mf = file_heater_problem(three_mf)
    assert problem_3mf is not None and expected_error in problem_3mf
    assert peak_heater_targets(three_mf) == expected_peaks


@pytest.mark.parametrize(("raw_line", "_expected_peaks", "expected_error"), _BYPASS_HEATER_LINES)
@pytest.mark.parametrize("member", ["bypass.gcode", "bypass.gcode.3mf"])
def test_broadened_prefilter_catches_heater_lines_in_zip_member(
    tmp_path, raw_line, _expected_peaks, expected_error, member
):
    from bambu_cli.gcode_limits import zip_member_heater_problem

    inner = _three_mf(tmp_path / "inner.3mf", {"Metadata/plate_1.gcode": raw_line}).read_bytes()
    archive = tmp_path / "bundle.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr(member, inner if member.endswith(".3mf") else raw_line)
    with zipfile.ZipFile(archive) as zf:
        info = zf.getinfo(member)
    problem = zip_member_heater_problem(archive, info)
    assert problem is not None and expected_error in problem


@pytest.mark.parametrize(("raw_line", "_expected_peaks", "expected_error"), _BYPASS_HEATER_LINES)
def test_broadened_prefilter_job_dry_run_refuses_bypass_lines(
    tmp_path, capsys, raw_line, _expected_peaks, expected_error
):
    import json

    from bambu_cli.cli import build_parser
    from tests.bambu_test_base import model_context
    from bambu_cli.job import JobSteps, _run_job

    gcode_path = tmp_path / "bypass.gcode"
    gcode_path.write_bytes(raw_line)
    args = build_parser().parse_args(["job", str(gcode_path), "--dry-run", "--json"])
    with pytest.raises(BambuError):
        _run_job(model_context(), args, JobSteps())
    payload = json.loads(capsys.readouterr().out)
    assert payload["failed_step"] == "validate"
    assert expected_error in payload["error"]


def test_inline_comment_and_bom_valid_and_unreadable_edge_cases(tmp_path):
    from bambu_cli.gcode_limits import peak_heater_targets

    valid_comment = tmp_path / "valid_comment.gcode"
    valid_comment.write_bytes(b"(init) M104 S220\n")
    # A heater line must be the plain form; a paren comment on it is refused.
    assert "parentheses" in (file_heater_problem(valid_comment) or "")
    assert peak_heater_targets(valid_comment) == {"nozzle": 220.0}

    unreadable_comment = tmp_path / "unreadable_comment.gcode"
    unreadable_comment.write_bytes(b"(init) M104 S2e3\n")
    problem = file_heater_problem(unreadable_comment)
    assert problem is not None and "Unreadable nozzle temperature" in problem

    valid_bom = tmp_path / "valid_bom.gcode"
    valid_bom.write_bytes(b"\xef\xbb\xbfM104 S220\n")
    assert file_heater_problem(valid_bom) is None
    assert peak_heater_targets(valid_bom) == {"nozzle": 220.0}

    semicolon_comment = tmp_path / "semicolon_comment.gcode"
    semicolon_comment.write_bytes(b"; M104 S999\nG28 ; M140 S999\nM104 S220 ; Set nozzle B9999\n")
    assert file_heater_problem(semicolon_comment) is None
    assert peak_heater_targets(semicolon_comment) == {"nozzle": 220.0}


# --- parenthesized inline comment bypass regression tests ---------------------


_PAREN_BYPASS_LINES = [
    pytest.param(b"M104 (g) S400\n", {"nozzle": 400.0}, "above the 350 °C limit", id="nozzle_paren_g"),
    pytest.param(b"M140 (m) S200\n", {"bed": 200.0}, "above the 150 °C limit", id="bed_paren_m"),
    pytest.param(b"M141 (g) S100\n", {}, "above the 65 °C limit", id="chamber_paren_g"),
    pytest.param(b"M104 (M106) S400\n", {"nozzle": 400.0}, "above the 350 °C limit", id="nozzle_paren_m106"),
    pytest.param(b"M104(g)S400\n", {"nozzle": 400.0}, "above the 350 °C limit", id="nozzle_adjacent_paren"),
    pytest.param(b"M104 G S400\n", {"nozzle": 400.0}, "above the 350 °C limit", id="nozzle_bare_g"),
    pytest.param(b"M104 (g S400\n", None, "Unbalanced parentheses", id="unclosed_paren"),
    pytest.param(b"M104 ) S400\n", None, "Unbalanced parentheses", id="stray_close_paren"),
    pytest.param(b"M104 ((g)) S400\n", None, "Nested parentheses", id="nested_paren"),
]


@pytest.mark.security
@pytest.mark.parametrize(("raw_line", "expected_peaks", "expected_error"), _PAREN_BYPASS_LINES)
def test_paren_comment_bypass_rejected_in_gcode_3mf_and_job_dry_run(
    tmp_path, capsys, raw_line, expected_peaks, expected_error
):
    import json

    from bambu_cli.cli import build_parser
    from tests.bambu_test_base import model_context
    from bambu_cli.gcode_limits import peak_heater_targets
    from bambu_cli.job import JobSteps, _run_job

    gcode_path = tmp_path / "bypass.gcode"
    gcode_path.write_bytes(raw_line)
    problem = file_heater_problem(gcode_path)
    assert problem is not None and expected_error in problem
    assert peak_heater_targets(gcode_path) == expected_peaks

    three_mf = _three_mf(tmp_path / "bypass.gcode.3mf", {"Metadata/plate_1.gcode": raw_line})
    problem_3mf = file_heater_problem(three_mf)
    assert problem_3mf is not None and expected_error in problem_3mf
    assert peak_heater_targets(three_mf) == expected_peaks

    for target in (gcode_path, three_mf):
        args = build_parser().parse_args(["job", str(target), "--dry-run", "--json"])
        with pytest.raises(BambuError):
            _run_job(model_context(), args, JobSteps())
        payload = json.loads(capsys.readouterr().out)
        assert payload["failed_step"] == "validate"
        assert expected_error in payload["error"]


@pytest.mark.security
def test_peak_heater_targets_and_preview_with_inline_paren_comments(tmp_path):
    from bambu_cli.gcode_limits import peak_heater_targets
    from bambu_cli.interactive.core import _temperatures_line

    bypass = tmp_path / "bypass.gcode"
    bypass.write_bytes(b"M104 (g) S400\nM140 (m) S200\n")
    assert peak_heater_targets(bypass) == {"nozzle": 400.0, "bed": 200.0}

    valid = tmp_path / "valid.gcode"
    valid.write_bytes(b"(init) M104 S220\nM104 (set nozzle) S220\nM140 (set bed) S60\n")
    assert "parentheses" in (file_heater_problem(valid) or "")
    assert peak_heater_targets(valid) == {"nozzle": 220.0, "bed": 60.0}
    assert _temperatures_line(str(valid)) == "nozzle up to 220 °C  ·  bed up to 60 °C"


# --- pre-filter parenthesized comment bypass regression tests -----------------


_PREFILTER_PAREN_BYPASS_LINES = [
    pytest.param(b"M(c)104 S500\n", {"nozzle": 500.0}, "above the 350 °C limit", id="paren_between_m_and_digits"),
    pytest.param(b"M+(c)104 S500\n", {"nozzle": 500.0}, "above the 350 °C limit", id="paren_after_m_plus"),
    pytest.param(b"M1(c)04 S500\n", {"nozzle": 500.0}, "above the 350 °C limit", id="paren_inside_digits"),
    pytest.param(b"M104 S5(c)00\n", {"nozzle": 500.0}, "above the 350 °C limit", id="paren_inside_temp"),
    pytest.param(b"(;) M140 S200\n", {"bed": 200.0}, "Unbalanced parentheses", id="semicolon_in_leading_paren"),
    pytest.param(b"(a;b) M104 S500\n", {"nozzle": 500.0}, "Unbalanced parentheses", id="semicolon_in_text_paren"),
    pytest.param(b"(;) M(c)104 S500\n", {"nozzle": 500.0}, "Unbalanced parentheses", id="semicolon_and_split_m"),
    pytest.param(b"M104 (;) S500\n", {"nozzle": 500.0}, "Unbalanced parentheses", id="semicolon_in_mid_paren"),
    pytest.param(b"(unclosed M104 S500\n", None, "Unbalanced parentheses", id="unclosed_leading_paren"),
    pytest.param(b"M104 (a) ) S400\n", None, "Unbalanced parentheses", id="stray_close_after_paren"),
    pytest.param(b"\xef\xbb\xbfM(c)104 S500\n", {"nozzle": 500.0}, "above the 350 °C limit", id="bom_paren_split_m"),
    pytest.param(b"\xef\xbb\xbf(;) M140 S200\n", {"bed": 200.0}, "Unbalanced parentheses", id="bom_semicolon_in_paren"),
]


@pytest.mark.security
@pytest.mark.parametrize(("raw_line", "expected_peaks", "expected_error"), _PREFILTER_PAREN_BYPASS_LINES)
def test_prefilter_paren_bypass_rejected_across_gcode_3mf_upload_and_job(
    tmp_path, capsys, raw_line, expected_peaks, expected_error
):
    import json

    from bambu_cli.cli import build_parser
    from tests.bambu_test_base import model_context
    from bambu_cli.gcode_limits import archive_heater_problem, peak_heater_targets
    from bambu_cli.job import JobSteps, _run_job

    gcode_path = tmp_path / "bypass.gcode"
    gcode_path.write_bytes(raw_line)
    problem = file_heater_problem(gcode_path)
    assert problem is not None and expected_error in problem
    peaks = peak_heater_targets(gcode_path)
    assert peaks == expected_peaks
    assert peaks != {}

    three_mf = _three_mf(tmp_path / "bypass.gcode.3mf", {"Metadata/plate_1.gcode": raw_line})
    problem_3mf = file_heater_problem(three_mf)
    assert problem_3mf is not None and expected_error in problem_3mf
    with zipfile.ZipFile(three_mf) as zf:
        archive_problem = archive_heater_problem(zf)
    assert archive_problem is not None and expected_error in archive_problem
    peaks_3mf = peak_heater_targets(three_mf)
    assert peaks_3mf == expected_peaks
    assert peaks_3mf != {}

    printer = _Printer()
    for target in (gcode_path, three_mf):
        with pytest.raises(BambuError) as excinfo:
            _upload(target, printer, dry_run=True)
        assert excinfo.value.exit_code == EXIT_FILE_ERROR
        assert expected_error in str(excinfo.value)
        assert printer.uploads == []

        args = build_parser().parse_args(["job", str(target), "--dry-run", "--json"])
        with pytest.raises(BambuError):
            _run_job(model_context(), args, JobSteps())
        payload = json.loads(capsys.readouterr().out)
        assert payload["failed_step"] == "validate"
        assert expected_error in payload["error"]


@pytest.mark.security
@pytest.mark.parametrize(("raw_line", "_expected_peaks", "expected_error"), _PREFILTER_PAREN_BYPASS_LINES)
@pytest.mark.parametrize("member", ["bypass.gcode", "bypass.gcode.3mf"])
def test_prefilter_paren_bypass_rejected_in_zip_member(tmp_path, raw_line, _expected_peaks, expected_error, member):
    from bambu_cli.gcode_limits import zip_member_heater_problem

    inner = _three_mf(tmp_path / "inner.3mf", {"Metadata/plate_1.gcode": raw_line}).read_bytes()
    archive = tmp_path / "bundle.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr(member, inner if member.endswith(".3mf") else raw_line)
    with zipfile.ZipFile(archive) as zf:
        info = zf.getinfo(member)
    problem = zip_member_heater_problem(archive, info)
    assert problem is not None and expected_error in problem


@pytest.mark.security
def test_semicolon_comments_outside_parens_still_pass(tmp_path):
    from bambu_cli.gcode_limits import peak_heater_targets

    path = tmp_path / "valid_comments.gcode"
    path.write_bytes(
        b"; M104 S999\n"
        b"G28 ; M140 S999\n"
        b"; (comment) M104 S999\n"
        b"G28 ; (comment) M140 S999\n"
        b"G1 X10 Y10 (move to corner)\n"
        b"(layer 1)\n"
        b"G1 (move) ; M104 S999\n"
        b"M104 S220 ; S999\n"
        b"M140 S60 ; (unbalanced in semicolon comment\n"
        b"M104 S210 ; (unbalanced in semicolon comment\n"
    )
    assert file_heater_problem(path) is None
    assert peak_heater_targets(path) == {"nozzle": 220.0, "bed": 60.0}
