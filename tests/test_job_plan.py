"""Plan fingerprint: ``job``/``send --dry-run`` reports it, ``--expect-plan`` enforces it.

Ground rules as in tests/test_job.py: no printer, no network, injected steps.
"""

import json
from dataclasses import replace

import pytest

from bambu_cli.cli import build_parser
from bambu_cli.constants import EXIT_COMMAND_ERROR, EXIT_FILE_ERROR
from bambu_cli.context import RuntimeContext, Settings
from tests.bambu_test_base import model_context
from bambu_cli.errors import BambuError
from bambu_cli.job import JobSteps, _run_job
from bambu_cli.job.plan import PLAN_VERSION, plan_fingerprint
from tests.json_contract_base import sliced_3mf_bytes


def _args(argv):
    return build_parser().parse_args(argv)


def _fingerprint(argv):
    args = _args(argv)
    return plan_fingerprint(model_context(), args, args.source)


@pytest.fixture
def ready(tmp_path):
    path = tmp_path / "part.3mf"
    path.write_bytes(sliced_3mf_bytes())
    return path


def _dry_run(capsys, argv):
    _run_job(model_context(), _args(["job", *argv, "--dry-run", "--json"]), JobSteps())
    return json.loads(capsys.readouterr().out)


def test_dry_run_reports_a_stable_64_hex_fingerprint(ready, capsys):
    first = _dry_run(capsys, [str(ready)])
    second = _dry_run(capsys, [str(ready)])
    assert len(first["plan_fingerprint"]) == 64
    int(first["plan_fingerprint"], 16)
    assert first["plan_fingerprint"] == second["plan_fingerprint"]


def test_send_and_job_share_one_plan(ready):
    assert _fingerprint(["job", str(ready)]) == _fingerprint(["send", str(ready)])


@pytest.mark.parametrize(
    "extra",
    [
        ["--use-ams", "--ams-mapping", "1"],
        ["--timelapse"],
        ["--skip-bed-leveling"],
        ["--skip-flow-cali"],
        ["--plate", "2"],
        ["--upload-only"],
        ["--filament", "PETG"],
        ["--nozzle-temp", "230"],
        ["--bed-temp", "70"],
        ["--infill", "30"],
        ["--copies", "2"],
        ["--quality", "high"],
    ],
)
def test_every_option_that_changes_the_result_changes_the_plan(ready, extra):
    assert _fingerprint(["job", str(ready)]) != _fingerprint(["job", str(ready), *extra])


@pytest.mark.parametrize("extra", [["--confirm"], ["--dry-run"], ["--json"], ["--threads", "2"]])
def test_flags_that_do_not_change_the_result_leave_the_plan_alone(ready, extra):
    assert _fingerprint(["job", str(ready)]) == _fingerprint(["job", str(ready), *extra])


def test_editing_the_local_file_changes_the_plan(ready):
    before = _fingerprint(["job", str(ready)])
    ready.write_bytes(sliced_3mf_bytes() + b"\0")
    assert _fingerprint(["job", str(ready)]) != before


def test_the_printer_is_part_of_the_plan(ready):
    args = _args(["job", str(ready)])
    other = model_context()
    other = RuntimeContext(settings=other.settings.__class__(**{**other.settings.__dict__, "serial": "OTHER"}))
    assert plan_fingerprint(model_context(), args, args.source) != plan_fingerprint(other, args, args.source)


def test_url_plan_is_bound_to_the_url_not_the_bytes():
    url = "https://example.com/a.stl"
    assert _fingerprint(["job", url]) != _fingerprint(["job", "https://example.com/b.stl"])


def test_plan_version_is_named():
    assert PLAN_VERSION == "plate-plan/2"


def test_matching_expect_plan_runs(ready, capsys):
    fp = _dry_run(capsys, [str(ready)])["plan_fingerprint"]
    payload = _dry_run(capsys, [str(ready), "--expect-plan", fp.upper()])
    assert payload["status"] == "dry_run_local_skipped"
    assert payload["plan_fingerprint"] == fp


def test_a_changed_plan_is_refused_before_any_step_runs(ready, capsys):
    fp = _dry_run(capsys, [str(ready)])["plan_fingerprint"]
    calls = []

    def boom(*a, **k):
        calls.append(a)
        raise AssertionError("a step ran after the plan was refused")

    steps = JobSteps(download=boom, slice=boom, upload=boom, print_=boom)
    args = _args(["job", str(ready), "--use-ams", "--ams-mapping", "0", "--confirm", "--json", "--expect-plan", fp])
    with pytest.raises(BambuError) as caught:
        _run_job(model_context(), args, steps)
    assert caught.value.exit_code == EXIT_COMMAND_ERROR
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "error"
    assert payload["failed_step"] == "validate"
    assert payload["exit_code"] == EXIT_COMMAND_ERROR
    assert payload["plan_fingerprint"] != fp
    assert "plan changed" in payload["error"]
    assert calls == []


def test_a_wrong_fingerprint_text_is_refused_too(ready):
    args = _args(["job", str(ready), "--json", "--expect-plan", "nope"])
    with pytest.raises(BambuError):
        _run_job(model_context(), args, JobSteps())


@pytest.mark.parametrize("extra", [["--upload-only"], ["--dry-run"]])
def test_job_skips_file_hashing_without_expect_plan_or_json(ready, extra, monkeypatch):
    from bambu_cli.job import plan as job_plan

    calls = []
    real_hash = job_plan._local_file_sha256

    def counting_hash(path):
        calls.append(path)
        return real_hash(path)

    monkeypatch.setattr(job_plan, "_local_file_sha256", counting_hash)
    args = _args(["job", str(ready), *extra])
    _run_job(model_context(), args, JobSteps(upload=lambda _ns: "part.3mf"))
    assert calls == []


def test_job_hashes_when_expect_plan_set_without_json(ready, monkeypatch):
    from bambu_cli.job import plan as job_plan

    fp = _fingerprint(["job", str(ready)])
    calls = []
    real_hash = job_plan._local_file_sha256

    def counting_hash(path):
        calls.append(path)
        return real_hash(path)

    monkeypatch.setattr(job_plan, "_local_file_sha256", counting_hash)
    args = _args(["job", str(ready), "--dry-run", "--expect-plan", fp])
    _run_job(model_context(), args, JobSteps())
    assert len(calls) == 1


def test_prepare_job_output_dir_dry_run_existing_writable_and_unwritable(tmp_path, monkeypatch):
    from bambu_cli.constants import EXIT_FILE_ERROR
    from bambu_cli.job import support

    writable = tmp_path / "writable"
    writable.mkdir()
    summary = {}
    args = _args(["job", "part.3mf", "--dry-run", "--output", str(writable)])
    assert support._prepare_job_output_dir(args, summary) == str(writable)
    assert "would_create_output_dir" not in summary

    readonly = tmp_path / "readonly"
    readonly.mkdir()
    monkeypatch.setattr(support, "_dir_is_writable", lambda path: False)
    ro_args = _args(["job", "part.3mf", "--dry-run", "--output", str(readonly)])
    with pytest.raises(BambuError) as caught:
        support._prepare_job_output_dir(ro_args, {})
    assert caught.value.exit_code == EXIT_FILE_ERROR


def test_prepare_job_output_dir_dry_run_real_readonly_dir_when_non_root(tmp_path):
    import os

    from bambu_cli.constants import EXIT_FILE_ERROR
    from bambu_cli.job import support

    if os.name != "posix" or os.geteuid() == 0:
        pytest.skip("requires non-root POSIX permissions")
    readonly = tmp_path / "ro_real"
    readonly.mkdir()
    readonly.chmod(0o555)
    try:
        args = _args(["job", "part.3mf", "--dry-run", "--output", str(readonly)])
        with pytest.raises(BambuError) as caught:
            support._prepare_job_output_dir(args, {})
        assert caught.value.exit_code == EXIT_FILE_ERROR
    finally:
        readonly.chmod(0o755)


def test_prepare_job_output_dir_dry_run_existing_file_dangling_symlink_and_nul(tmp_path):
    from bambu_cli.constants import EXIT_FILE_ERROR
    from bambu_cli.job import support

    existing_file = tmp_path / "not_a_dir"
    existing_file.write_text("x", encoding="utf-8")
    with pytest.raises(BambuError) as file_caught:
        support._prepare_job_output_dir(_args(["job", "part.3mf", "--dry-run", "--output", str(existing_file)]), {})
    assert file_caught.value.exit_code == EXIT_FILE_ERROR

    dangling = tmp_path / "dangling"
    dangling.symlink_to(tmp_path / "missing_target")
    with pytest.raises(BambuError) as link_caught:
        support._prepare_job_output_dir(_args(["job", "part.3mf", "--dry-run", "--output", str(dangling)]), {})
    assert link_caught.value.exit_code == EXIT_FILE_ERROR

    for dry_flag in (["--dry-run"], []):
        nul_args = _args(["job", "part.3mf", *dry_flag, "--output", str(tmp_path / "bad\x00dir")])
        with pytest.raises(BambuError) as nul_caught:
            support._prepare_job_output_dir(nul_args, {})
        assert nul_caught.value.exit_code == EXIT_FILE_ERROR


def test_prepare_job_output_dir_parent_walk_to_root_and_non_dry_run_error(tmp_path, monkeypatch, capsys):
    import os

    from bambu_cli.constants import EXIT_FILE_ERROR
    from bambu_cli.job import support

    # Walk parent up to filesystem root without finding any existing path (line 218).
    monkeypatch.setattr(os.path, "exists", lambda _p: False)
    monkeypatch.setattr(support, "_dir_is_writable", lambda _p: False)  # a drive root is writable on Windows runners
    with pytest.raises(BambuError) as root_caught:
        support._prepare_job_output_dir(_args(["job", "part.3mf", "--dry-run", "--output", "/a/b/c"]), {})
    assert root_caught.value.exit_code == EXIT_FILE_ERROR
    monkeypatch.undo()

    # Non-dry-run _ensure_output_dir failure emits JSON error and re-raises (lines 232-240).
    existing_file = tmp_path / "file_target"
    existing_file.write_text("x", encoding="utf-8")
    args = _args(["job", "part.3mf", "--json", "--output", str(existing_file)])
    with pytest.raises(BambuError) as real_caught:
        support._prepare_job_output_dir(args, {"command": "job", "source": "part.3mf"})
    assert real_caught.value.exit_code == EXIT_FILE_ERROR
    payload = json.loads(capsys.readouterr().out)
    assert payload["failed_step"] == "validate"
    assert payload["exit_code"] == EXIT_FILE_ERROR

    # Guarded ValueError from os.path.exists/abspath (e.g., older Python or OS path errors).
    val_args = _args(["job", "part.3mf", "--dry-run", "--output", str(tmp_path / "x")])
    monkeypatch.setattr(os.path, "exists", lambda _p: (_ for _ in ()).throw(ValueError("bad path")))
    with pytest.raises(BambuError) as val_caught:
        support._prepare_job_output_dir(val_args, {})
    assert val_caught.value.exit_code == EXIT_FILE_ERROR


def test_dir_is_writable_suppresses_close_and_unlink_oserror(tmp_path, monkeypatch):
    import os

    from bambu_cli.job import support

    real_close = os.close
    unlinked = []

    def fail_close(fd):
        real_close(fd)
        raise OSError("close failed")

    def fail_unlink(path):
        unlinked.append(path)
        raise OSError("unlink failed")

    monkeypatch.setattr(os, "close", fail_close)
    monkeypatch.setattr(os, "unlink", fail_unlink)
    assert support._dir_is_writable(str(tmp_path)) is True
    assert len(unlinked) == 1
    # Clean up the temp file since unlink was mocked to fail.
    monkeypatch.undo()
    os.unlink(unlinked[0])


def test_support_emit_job_failure_recovery_hint_and_choose_plate(ready, caplog):
    from bambu_cli.job import support

    args = _args(["job", str(ready)])
    with caplog.at_level("WARNING"):
        support._emit_job_failure(
            args,
            {"recovery_hint": "Try fixing the file.", "next_command": ["--json"]},
            "validate",
            EXIT_COMMAND_ERROR,
            "bad file",
        )
    assert "Try fixing the file." in caplog.text
    assert support._choose_plate(args, {}, str(ready)) == 1


# --- what the plan has to cover -------------------------------------------------------------------


@pytest.mark.parametrize("field", ["nozzle_size", "profiles_dir", "orca_slicer"])
def test_plan_covers_the_nozzle_and_the_slicer(ready, field):
    args = _args(["job", str(ready)])
    base = Settings(nozzle_size="0.4", profiles_dir="/a", orca_slicer="/bin/a")
    other = replace(base, **{field: "0.6" if field == "nozzle_size" else "/b"})
    plans = {plan_fingerprint(RuntimeContext(settings=s), args, args.source) for s in (base, other)}
    assert len(plans) == 2


def test_an_unreadable_source_has_no_plan_and_expect_plan_refuses(tmp_path):
    missing = str(tmp_path / "gone.3mf")
    assert _fingerprint(["job", missing]) is None
    with pytest.raises(BambuError) as caught:
        _run_job(model_context(), _args(["job", missing, "--expect-plan", "0" * 64]), JobSteps())
    assert caught.value.exit_code == EXIT_FILE_ERROR


@pytest.mark.parametrize("when", ["before_upload", "before_print"])
def test_a_source_changed_mid_run_is_not_printed(ready, capsys, when):
    plan = _dry_run(capsys, [str(ready)])["plan_fingerprint"]
    calls = []

    def change():
        ready.write_bytes(ready.read_bytes() + b"x")

    def check_ready(*_a):
        if when == "before_upload":
            change()

    def upload(_args):
        calls.append("upload")
        change()
        return "part.3mf"

    steps = JobSteps(upload=upload, print_=lambda _a: calls.append("print"), check_ready=check_ready)
    args = _args(["job", str(ready), "--confirm", "--json", "--expect-plan", plan])
    with pytest.raises(BambuError) as caught:
        _run_job(replace(model_context(), simulation=True), args, steps)
    assert caught.value.exit_code == EXIT_COMMAND_ERROR
    assert "changed while the job was running" in json.loads(capsys.readouterr().out)["error"]
    assert calls == ([] if when == "before_upload" else ["upload"])
