"""Uploads go to a temporary name and are renamed onto the final name.

An in-memory FTP server stands in for the printer. It shares one file table
across connections, so these tests check what is left on the "printer" after
failures, not just which calls were made.
"""

from __future__ import annotations

import ftplib

import pytest

from bambu_cli.printer import UPLOAD_TEMP_PREFIX, BambuPrinter, is_upload_temp_name

FINAL = "/model/job.gcode"


class MemServer:
    def __init__(self, files=None):
        self.files: dict[str, bytes] = dict(files or {})
        self.stor_paths: list[str] = []
        self.renames: list[tuple[str, str]] = []
        self.size_supported = True
        self.nlst_supported = True
        self.mlsd_supported = False
        self.list_supported = False
        self.refuse_temp_stor: str | None = None  # error text for STOR to a temp name
        self.refuse_rename_to_existing = False
        self.refuse_rename: str | None = None
        self.stor_error: BaseException | None = None  # raised after a partial write
        self.stor_error_always = False
        self.rename_reply_lost = False
        self.stor_truncate_to: int | None = None

        self.stor_cut: int | None = None  # bytes that land before the line drops; -1 = STOR never arrived
        self.delete_error: BaseException | None = None  # for the moved-aside file
        self.refuse_stor: str | None = None  # error text for STOR to any name
        self.rename_onto_final_error: BaseException | None = None  # once the name is free
        self.connect_errors: list[BaseException] = []

    def connect(self, printer, timeout=60):
        if self.connect_errors:
            raise self.connect_errors.pop()
        return MemFtp(self)


class MemFtp:
    def __init__(self, server):
        self.s = server

    def size(self, path):
        if not self.s.size_supported:
            raise ftplib.error_perm("550 SIZE not allowed in ASCII mode")
        if path not in self.s.files:
            raise ftplib.error_perm("550 No such file or directory")
        return len(self.s.files[path])

    def nlst(self, path=None):
        if not self.s.nlst_supported:
            raise ftplib.error_perm("500 NLST unknown")
        base = (path or "/").rstrip("/") + "/"
        return [p for p in self.s.files if p.startswith(base)]

    def mlsd(self, path=None, facts=()):
        if not self.s.mlsd_supported:
            raise ftplib.error_perm("500 MLSD unknown")
        base = (path or "/").rstrip("/") + "/"
        return [
            (p[len(base) :], {"size": str(len(b)), "type": "file"})
            for p, b in self.s.files.items()
            if p.startswith(base)
        ]

    def retrlines(self, cmd, callback=None):
        if not self.s.list_supported:
            raise ftplib.error_perm("500 LIST unknown")
        base = cmd.partition(" ")[2].rstrip("/") + "/"
        for p, b in self.s.files.items():
            if p.startswith(base):
                callback(f"-rw-r--r--    1 0  0  {len(b)} Jan 01 00:00 {p[len(base) :]}")

    def storbinary(self, command, fp, blocksize=8192, rest=None, callback=None):
        path = command.partition(" ")[2]
        self.s.stor_paths.append(path)
        if self.s.refuse_stor:
            raise ftplib.error_perm(self.s.refuse_stor)
        if self.s.refuse_temp_stor and is_upload_temp_name(path):
            raise ftplib.error_perm(self.s.refuse_temp_stor)
        if self.s.stor_cut is not None:  # lost inside the first block: ftplib has not called back yet
            if self.s.stor_cut >= 0:
                self.s.files[path] = fp.read(self.s.stor_cut)
            raise TimeoutError("timed out")
        data = fp.read()
        if rest:
            data = self.s.files.get(path, b"")[:rest] + data
        if self.s.stor_error is not None:
            self.s.files[path] = data[: max(1, len(data) // 2)]
            if callback:
                callback(data[:1])
            err = self.s.stor_error
            if not self.s.stor_error_always:
                self.s.stor_error = None
            raise err
        if self.s.stor_truncate_to is not None:
            data = data[: self.s.stor_truncate_to]
        self.s.files[path] = data
        if callback:
            callback(data)

    def rename(self, src, dst):
        if self.s.refuse_rename:
            raise ftplib.error_perm(self.s.refuse_rename)
        if self.s.refuse_rename_to_existing and dst in self.s.files:
            raise ftplib.error_perm("553 File exists")
        if src not in self.s.files:
            raise ftplib.error_perm("550 No such file or directory")
        if self.s.rename_onto_final_error and dst == FINAL and is_upload_temp_name(src):
            raise self.s.rename_onto_final_error
        self.s.renames.append((src, dst))
        self.s.files[dst] = self.s.files.pop(src)
        if self.s.rename_reply_lost:
            self.s.rename_reply_lost = False
            raise OSError("connection reset after RNTO")

    def delete(self, path):
        if path not in self.s.files:
            raise ftplib.error_perm("550 No such file")
        if self.s.delete_error and "plate-replaced-" in path:
            raise self.s.delete_error
        del self.s.files[path]

    def close(self):
        pass


@pytest.fixture
def local(tmp_path):
    path = tmp_path / "job.gcode"
    path.write_bytes(b"N" * 2048)
    return str(path)


def _upload(monkeypatch, server, local, printer=None, **kwargs):
    monkeypatch.setattr("bambu_cli.protocols.ftps._create_raw_ftp", server.connect)
    printer = printer or BambuPrinter(ip="127.0.0.1", serial="SN", access_code="12345678")
    kwargs.setdefault("sleep", lambda _s: None)
    return printer, printer.upload_file(local, FINAL, **kwargs)


def _temp_files(server):
    return [p for p in server.files if is_upload_temp_name(p)]


def test_new_file_is_renamed_from_a_temp_name(monkeypatch, local):
    server = MemServer({"/model/other.3mf": b"x"})
    printer, ok = _upload(monkeypatch, server, local)
    assert ok is True
    assert server.files == {FINAL: b"N" * 2048, "/model/other.3mf": b"x"}
    assert server.stor_paths[0].startswith("/model/" + UPLOAD_TEMP_PREFIX)
    assert printer.last_size_verified is True
    assert printer.last_upload_replaced is False


def test_replacing_a_file_reports_replaced_and_keeps_old_until_rename(monkeypatch, local):
    server = MemServer({FINAL: b"old"})
    printer, ok = _upload(monkeypatch, server, local)
    assert ok is True
    assert server.files[FINAL] == b"N" * 2048
    assert printer.last_upload_replaced is True


def test_a_refused_size_alone_does_not_prove_the_file_is_absent(monkeypatch, local):
    # SIZE says 550 and nothing can list the directory: "not there" is a guess.
    server = MemServer({FINAL: b"old"})
    server.nlst_supported = False
    printer, ok = _upload(monkeypatch, server, local)
    assert ok is True
    assert printer.last_upload_replaced is True  # SIZE answered for the existing file
    server = MemServer()
    server.nlst_supported = False
    printer, ok = _upload(monkeypatch, server, local)
    assert printer.last_upload_replaced is None


def test_replaced_is_unknown_when_the_printer_cannot_say(monkeypatch, local):
    server = MemServer()
    server.size_supported = False
    printer, ok = _upload(monkeypatch, server, local)
    assert ok is True
    assert printer.last_upload_replaced is None


def test_failed_transfer_leaves_the_old_file_and_no_temp(monkeypatch, local):
    server = MemServer({FINAL: b"old"})
    server.stor_error = OSError("reset")
    server.stor_error_always = True
    printer, ok = _upload(monkeypatch, server, local)
    assert ok is False
    assert server.files == {FINAL: b"old"}


def test_ctrl_c_removes_the_temp_file_and_keeps_the_old_one(monkeypatch, local):
    server = MemServer({FINAL: b"old"})
    server.stor_error = KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        _upload(monkeypatch, server, local)
    assert server.files == {FINAL: b"old"}


def test_size_mismatch_is_a_failure_and_removes_the_temp(monkeypatch, local):
    server = MemServer({FINAL: b"old"})
    server.stor_truncate_to = 100
    printer, ok = _upload(monkeypatch, server, local)
    assert ok is False
    assert "size mismatch" in printer.last_upload_error
    assert server.files == {FINAL: b"old"}


def test_rename_onto_existing_refused_swaps_the_old_file_out(monkeypatch, local):
    server = MemServer({FINAL: b"old"})
    server.refuse_rename_to_existing = True
    printer, ok = _upload(monkeypatch, server, local)
    assert ok is True
    assert server.files == {FINAL: b"N" * 2048}
    assert printer._temp_upload_unsupported is False


def test_lost_rename_reply_is_recognised_on_the_next_connection(monkeypatch, local):
    server = MemServer()
    server.rename_reply_lost = True
    printer, ok = _upload(monkeypatch, server, local)
    assert ok is True
    assert server.files == {FINAL: b"N" * 2048}
    assert len(server.stor_paths) == 1


@pytest.mark.parametrize("reply", ["553 Name not allowed", "550 Permission denied", "502 Not implemented"])
def test_refused_temp_name_falls_back_to_direct_and_is_remembered(monkeypatch, local, reply):
    server = MemServer({FINAL: b"old"})
    server.refuse_temp_stor = reply
    printer, ok = _upload(monkeypatch, server, local)
    assert ok is True
    assert server.files == {FINAL: b"N" * 2048}
    assert printer._temp_upload_unsupported is True
    assert printer.last_upload_replaced is True
    first = len(server.stor_paths)
    assert first == 2  # temp refused, then the final name
    # A later upload on the same printer does not try the temp name again.
    printer.upload_file(local, FINAL, sleep=lambda _s: None)
    assert server.stor_paths[first:] == [FINAL]


def test_refused_rename_falls_back_to_direct(monkeypatch, local):
    server = MemServer({FINAL: b"old"})
    server.refuse_rename = "502 RNFR not implemented"
    printer, ok = _upload(monkeypatch, server, local)
    assert ok is True
    assert server.files == {FINAL: b"N" * 2048}
    assert printer._temp_upload_unsupported is True
    assert _temp_files(server) == []


def test_nothing_is_lost_when_the_printer_refuses_every_new_file(monkeypatch, local):
    from bambu_cli.errors import UploadError

    server = MemServer({FINAL: b"old"})
    server.refuse_stor = "553 Storage is read-only"
    with pytest.raises(UploadError):
        _upload(monkeypatch, server, local)
    assert server.files == {FINAL: b"old"}


@pytest.mark.parametrize("error", [OSError("reset"), KeyboardInterrupt()])
def test_the_old_file_comes_back_when_the_swap_is_cut_short(monkeypatch, local, error):
    # The old file is out of the way and the new one never gets the name.
    server = MemServer({FINAL: b"old"})
    server.refuse_rename_to_existing = True
    server.rename_onto_final_error = error
    if isinstance(error, KeyboardInterrupt):
        with pytest.raises(KeyboardInterrupt):
            _upload(monkeypatch, server, local)
    else:
        _, ok = _upload(monkeypatch, server, local)
        assert ok is False
    assert server.files == {FINAL: b"old"}


def test_a_direct_upload_never_resumes_onto_the_old_file(monkeypatch, local):
    server = MemServer({FINAL: b"old"})
    printer = BambuPrinter(ip="127.0.0.1", serial="SN", access_code="12345678")
    printer._temp_upload_unsupported = True
    server.connect_errors = [OSError("busy")]
    _, ok = _upload(monkeypatch, server, local, printer=printer)
    assert ok is True
    assert server.files == {FINAL: b"N" * 2048}


def test_failed_direct_fallback_deletes_the_partial(monkeypatch, local):
    server = MemServer({FINAL: b"old"})
    server.refuse_temp_stor = "553 Name not allowed"
    server.stor_error = OSError("reset")
    server.stor_error_always = True
    printer, ok = _upload(monkeypatch, server, local)
    assert ok is False
    assert FINAL not in server.files
    assert _temp_files(server) == []


def test_disk_full_on_the_temp_name_does_not_touch_the_target(monkeypatch, local):
    from bambu_cli.errors import UploadError

    server = MemServer({FINAL: b"old"})
    server.refuse_temp_stor = "552 Disk full"
    with pytest.raises(UploadError):
        _upload(monkeypatch, server, local)
    assert server.files == {FINAL: b"old"}
    assert server.stor_paths == [server.stor_paths[0]]


def test_auth_error_does_not_fall_back(monkeypatch, local):
    from bambu_cli.errors import AuthError

    server = MemServer()
    server.refuse_temp_stor = "530 Login incorrect"
    with pytest.raises(AuthError):
        _upload(monkeypatch, server, local)
    assert len(server.stor_paths) == 1


def test_size_via_mlsd_when_size_is_refused(monkeypatch, local):
    server = MemServer({"/model/other.3mf": b"x"})
    server.size_supported = False
    server.mlsd_supported = True
    printer, ok = _upload(monkeypatch, server, local)
    assert ok is True
    assert printer.last_size_verified is True
    assert printer.last_upload_replaced is False


def test_size_via_list_when_size_and_mlsd_are_refused(monkeypatch, local):
    server = MemServer({FINAL: b"old"})
    server.size_supported = False
    server.list_supported = True
    printer, ok = _upload(monkeypatch, server, local)
    assert ok is True
    assert printer.last_size_verified is True
    assert printer.last_upload_replaced is True


def test_mismatch_seen_only_in_a_listing_fails_the_upload(monkeypatch, local):
    server = MemServer()
    server.size_supported = False
    server.mlsd_supported = True
    server.stor_truncate_to = 10
    printer, ok = _upload(monkeypatch, server, local)
    assert ok is False
    assert server.files == {}


def test_no_way_to_check_the_size_is_reported_unverified(monkeypatch, local, caplog):
    server = MemServer()
    server.size_supported = False
    with caplog.at_level("WARNING", logger="bambu.printer"):
        printer, ok = _upload(monkeypatch, server, local)
    assert ok is True
    assert printer.last_size_verified is False
    assert any("not proven complete" in r.message for r in caplog.records)


def test_state_is_reset_between_uploads(monkeypatch, local):
    server = MemServer()
    printer, _ = _upload(monkeypatch, server, local)
    assert printer.last_size_verified is True
    server.size_supported = False
    printer.upload_file(local, FINAL, sleep=lambda _s: None)
    assert printer.last_size_verified is False


def test_temp_names_are_recognised():
    assert is_upload_temp_name("/model/" + UPLOAD_TEMP_PREFIX + "abc.part")
    assert is_upload_temp_name(UPLOAD_TEMP_PREFIX + "abc.part")
    assert not is_upload_temp_name("/model/job.gcode.3mf")


def test_simulator_upload_round_trips():
    import tempfile

    from bambu_cli.protocols import ftps

    with tempfile.NamedTemporaryFile(suffix=".3mf") as f:
        f.write(b"abc")
        f.flush()
        printer = BambuPrinter(ip="127.0.0.1", serial="SN", access_code="", simulation_mode=True)
        assert printer.upload_file(f.name, "/model/sim_upload_test.3mf") is True
        assert printer.last_size_verified is True
        assert ftps._SIM_FTP_FILES["sim_upload_test.3mf"] == 3
        assert not [n for n in ftps._SIM_FTP_FILES if n.startswith(UPLOAD_TEMP_PREFIX)]
        ftps._SIM_FTP_FILES.pop("sim_upload_test.3mf", None)


def test_cmd_upload_reports_replaced_in_json_and_warns(monkeypatch, tmp_path, capsys, caplog):
    import argparse
    import json

    from bambu_cli.commands.files import cmd_upload
    from tests.fake_3mf import minimal_3mf

    class _Printer:
        simulation_mode = False
        last_size_verified = True
        last_upload_replaced = True

        def status(self, **kwargs):
            return {"gcode_state": "IDLE"}

        def remote_file_path(self, filename, timeout=None):
            return f"/model/{filename}"

        def upload_file(self, *args, **kwargs):
            return True

    path = tmp_path / "model.3mf"
    path.write_bytes(minimal_3mf())
    args = argparse.Namespace(file=str(path), dry_run=False, json=True, progress=False)
    with caplog.at_level("WARNING"):
        cmd_upload(args, ctx=argparse.Namespace(printer=lambda: _Printer()))
    payload = json.loads(capsys.readouterr().out)
    assert payload["replaced"] is True
    assert any("Replaced the existing model.3mf" in r.message for r in caplog.records)


def _direct_printer():
    printer = BambuPrinter(ip="127.0.0.1", serial="SN", access_code="12345678")
    printer._temp_upload_unsupported = True
    return printer


@pytest.mark.parametrize("before", [{}, {FINAL: b"old"}])
@pytest.mark.parametrize("landed", [0, 700])
def test_a_direct_upload_cut_in_its_first_block_leaves_no_partial_file(monkeypatch, local, before, landed):
    other = {"/model/other.3mf": b"x"}  # an empty listing would not prove the name was free
    server = MemServer({**before, **other})
    server.stor_cut = landed
    _, ok = _upload(monkeypatch, server, local, printer=_direct_printer())
    assert ok is False
    assert server.files == other


def test_a_direct_upload_that_never_arrived_keeps_the_old_file(monkeypatch, local):
    server = MemServer({FINAL: b"old"})
    server.stor_cut = -1
    _, ok = _upload(monkeypatch, server, local, printer=_direct_printer())
    assert ok is False
    assert server.files == {FINAL: b"old"}


def test_the_old_size_is_read_even_when_the_first_connection_fails(monkeypatch, local):
    server = MemServer({FINAL: b"old"})
    server.stor_cut = -1
    server.connect_errors = [OSError("busy")]
    _, ok = _upload(monkeypatch, server, local, printer=_direct_printer())
    assert ok is False
    assert server.files == {FINAL: b"old"}


def test_an_unknown_leftover_is_kept_with_a_warning(monkeypatch, local, caplog):
    # No way to read sizes: deleting could cost a good file, so say it instead.
    server = MemServer({FINAL: b"old"})
    server.size_supported = False
    server.stor_cut = -1
    _, ok = _upload(monkeypatch, server, local, printer=_direct_printer())
    assert ok is False
    assert server.files == {FINAL: b"old"}
    assert "may be incomplete" in caplog.text


def test_a_second_ctrl_c_names_the_moved_file_and_still_cleans_up(monkeypatch, local, caplog):
    server = MemServer({FINAL: b"old"})
    server.refuse_rename_to_existing = True
    server.rename_onto_final_error = KeyboardInterrupt()
    printer = BambuPrinter(ip="127.0.0.1", serial="SN", access_code="12345678")
    put_back = printer._put_back

    def interrupted(*args):
        with monkeypatch.context() as m:
            m.setattr(printer, "get_ftp_client", lambda **_k: (_ for _ in ()).throw(KeyboardInterrupt()))
            put_back(*args)

    monkeypatch.setattr(printer, "_put_back", interrupted)
    with pytest.raises(KeyboardInterrupt):
        _upload(monkeypatch, server, local, printer=printer)
    (aside,) = server.files  # the new file's temporary copy is gone
    assert server.files[aside] == b"old"
    assert aside in caplog.text


def test_a_replaced_file_that_cannot_be_deleted_is_named(monkeypatch, local, caplog):
    server = MemServer({FINAL: b"old"})
    server.refuse_rename_to_existing = True
    server.delete_error = OSError("dropped")
    _, ok = _upload(monkeypatch, server, local)
    assert ok is True
    (aside,) = set(server.files) - {FINAL}
    assert f"still on the printer as {aside}" in caplog.text
