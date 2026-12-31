"""Setup and config safety: backups, printer-bound settings, certificate pin,
symlinks, secret files and relative paths.

No test here opens a connection: the certificate probe is always a fake, and
addresses are in the documentation range (192.0.2.x).
"""

from __future__ import annotations

import argparse
import json
import os
import stat

import pytest

from bambu_cli import config as config_mod
from bambu_cli.cliparse import build_parser
from bambu_cli.errors import BambuError
from bambu_cli.paths import expand_path
from bambu_cli.setup_cmd import common as common_mod
from bambu_cli.setup_cmd import config_cmd as config_cmd_mod
from bambu_cli.setup_cmd import wizard as wizard_mod

PIN = "ab" * 32
OTHER_PIN = "cd" * 32
PRINTER_A = "01S00A000000000"
PRINTER_B = "01S00B111111111"


@pytest.fixture
def env(tmp_path, monkeypatch, capsys):
    cfg = tmp_path / "config.json"
    monkeypatch.setattr(common_mod, "_config_path", lambda: str(cfg))
    monkeypatch.setattr(wizard_mod, "_config_path", lambda: str(cfg))
    monkeypatch.setattr(config_cmd_mod, "_config_path", lambda: str(cfg))
    monkeypatch.setattr(config_mod, "CONFIG_PATH", str(cfg))
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    probe_calls = []
    state = {"result": PIN}

    def probe(host, port, timeout):
        probe_calls.append((host, port, timeout))
        result = state["result"]
        if isinstance(result, Exception):
            raise result
        return result

    common_mod.set_fingerprint_probe(probe)

    def write(data, mode=0o600):
        cfg.write_text(json.dumps(data), encoding="utf-8")
        os.chmod(cfg, mode)

    def run(*argv, json_out=False):
        args = build_parser().parse_args(["setup", *argv, *(["--json"] if json_out else [])])
        wizard_mod._cmd_setup(args)
        out = capsys.readouterr().out
        return json.loads(out) if json_out and out.strip() else None

    def load():
        return json.loads(cfg.read_text(encoding="utf-8"))

    ns = argparse.Namespace(
        cfg=cfg,
        dir=tmp_path,
        write=write,
        run=run,
        load=load,
        calls=probe_calls,
        state=state,
    )
    return ns


def _base(**over):
    data = {
        "printer_ip": "192.0.2.10",
        "serial": PRINTER_A,
        "username": "bblp",
        "model": "P1S",
        "nozzle": "0.4",
        "orca_slicer": "/opt/orca",
        "profiles_dir": "/opt/profiles",
        "access_code": "12345678",
        "network_timeout": 30,
    }
    data.update(over)
    return data


NEW = ["--printer-ip", "192.0.2.20", "--serial", PRINTER_B, "--access-code", "87654321", "--model", "P1S"]


# --- a backup before replacing a config ---------------------------------------------


def test_an_unparseable_config_is_backed_up_before_it_is_replaced(env):
    env.cfg.write_text("{ this is not json, access_code: 12345678", encoding="utf-8")
    original = env.cfg.read_text(encoding="utf-8")

    payload = env.run(*NEW, json_out=True)

    backups = [p for p in env.dir.iterdir() if p.name.startswith("config.json.bak-")]
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == original
    if os.name != "nt":  # Windows has no POSIX modes
        assert stat.S_IMODE(backups[0].stat().st_mode) == 0o600
    assert payload["config_backup"].endswith(backups[0].name)
    assert env.load()["serial"] == PRINTER_B


def test_a_readable_config_is_backed_up_without_its_inline_code(env):
    env.write(_base())

    env.run(*NEW)

    backups = [p for p in env.dir.iterdir() if p.name.startswith("config.json.bak-")]
    assert len(backups) == 1
    saved = json.loads(backups[0].read_text(encoding="utf-8"))
    assert saved["serial"] == PRINTER_A
    assert "access_code" not in saved
    assert "12345678" not in backups[0].read_text(encoding="utf-8")


@pytest.mark.parametrize("extra", [[], ["--printer", "garage"]], ids=["flat", "profile"])
def test_a_config_that_cannot_be_opened_stops_setup_and_is_left_alone(env, monkeypatch, extra):
    import builtins

    from bambu_cli.errors import BambuError

    env.write(_base())
    before = env.cfg.read_bytes()
    real_open = builtins.open

    def locked(path, *a, **k):
        if str(path) == str(env.cfg):
            raise PermissionError(13, "Permission denied", str(path))
        return real_open(path, *a, **k)

    with monkeypatch.context() as m:
        m.setattr(builtins, "open", locked)
        with pytest.raises(BambuError) as ei:
            env.run(*NEW, *extra)
        with pytest.raises(BambuError):  # the last writer checks for itself too
            common_mod._write_setup_config(_base(), printer_name=extra[-1] if extra else None)
    assert ei.value.exit_code == 1
    assert "could not be read" in str(ei.value)
    assert env.cfg.read_bytes() == before
    assert sorted(p.name for p in env.dir.iterdir()) == ["config.json"]


def test_setup_keeps_a_model_and_nozzle_written_with_their_other_names(env):
    data = _base(printer_model="P1S", nozzle_size="0.6", access_code_file="access_code")
    del data["model"], data["nozzle"], data["access_code"]
    (env.dir / "access_code").write_text("12345678\n", encoding="utf-8")
    env.write(data)
    env.run("--printer-ip", "192.0.2.20")
    assert (env.load()["model"], env.load()["nozzle"]) == ("P1S", "0.6")


def test_an_identical_config_makes_no_backup(env):
    env.run(*NEW)
    env.run("--printer-ip", "192.0.2.20")  # changes nothing
    assert not [p for p in env.dir.iterdir() if p.name.startswith("config.json.bak-")]


# --- another printer resets what belonged to the old one ---------------------------


def _printer_bound(**over):
    data = _base(
        access_code_file="access_code",
        cert_fingerprint=PIN,
        mqtt_port=1883,
        camera_stream_url="http://localhost:1985/api/frame.jpeg?src=old",
        camera_port="127.0.0.1:1986:1984",
        camera_container_name="old_camera",
        camera_direct_only=True,
    )
    data.pop("access_code")
    data.update(over)
    return data


def test_a_different_printer_resets_printer_bound_settings(env):
    (env.dir / "access_code").write_text("12345678\n", encoding="utf-8")
    env.write(_printer_bound())

    payload = env.run(*NEW, "--access-code-file", "new_code", json_out=True)

    cfg = env.load()
    for key in ("mqtt_port", "camera_stream_url", "camera_port", "camera_container_name"):
        assert key not in cfg
    assert cfg["serial"] == PRINTER_B
    assert cfg["cert_fingerprint"] == PIN  # captured from the (fake) new printer, not carried over
    assert cfg["orca_slicer"] == "/opt/orca"
    assert cfg["network_timeout"] == 30
    assert cfg["camera_direct_only"] is True  # a restriction, safe for any printer
    assert set(payload["reset_keys"]) >= {"mqtt_port", "camera_stream_url", "camera_port", "camera_container_name"}


def test_a_different_printer_does_not_inherit_the_old_pin(env):
    env.write(_printer_bound())
    env.state["result"] = OTHER_PIN

    env.run(*NEW)

    assert env.load()["cert_fingerprint"] == OTHER_PIN


def test_the_same_printer_at_a_new_address_keeps_its_settings_and_pin(env):
    (env.dir / "access_code").write_text("12345678\n", encoding="utf-8")
    env.write(_printer_bound())

    env.run("--printer-ip", "192.0.2.99")

    cfg = env.load()
    assert cfg["printer_ip"] == "192.0.2.99"
    assert cfg["cert_fingerprint"] == PIN
    assert cfg["mqtt_port"] == 1883
    assert cfg["camera_stream_url"].endswith("src=old")
    assert env.calls == []  # an existing pin is never re-read


def test_a_named_profile_for_another_printer_resets_printer_bound_settings(env):
    env.write(
        {
            "orca_slicer": "/opt/orca",
            "default_printer": "left",
            "printers": {"left": _printer_bound(access_code_file=str(env.dir / "c"))},
        }
    )
    (env.dir / "c").write_text("12345678\n", encoding="utf-8")

    env.run("--printer", "left", *NEW, "--access-code-file", str(env.dir / "c2"))

    left = env.load()["printers"]["left"]
    assert left["serial"] == PRINTER_B
    assert "camera_stream_url" not in left and "mqtt_port" not in left


# --- the certificate pin on first use ----------------------------------------------


def test_noninteractive_setup_pins_the_certificate_and_shows_it(env, caplog):
    with caplog.at_level("INFO", logger="bambu"):
        payload = env.run(*NEW, json_out=True)

    assert env.load()["cert_fingerprint"] == PIN
    assert payload["cert_fingerprint"] == PIN
    assert payload["cert_fingerprint_source"] == "captured"
    assert payload["cert_fingerprint_configured"] is True
    assert PIN in caplog.text and PIN[:8] in caplog.text
    host, port, timeout = env.calls[0]
    assert (host, port) == ("192.0.2.20", 8883)
    assert timeout <= 3


def test_an_unreachable_printer_completes_setup_with_a_warning(env, caplog):
    env.state["result"] = TimeoutError("timed out")
    with caplog.at_level("WARNING", logger="bambu"):
        payload = env.run(*NEW, json_out=True)

    assert payload["status"] == "configured"
    assert "cert_fingerprint" not in env.load()
    assert payload["cert_fingerprint_configured"] is False
    assert any("No certificate pin was stored" in w for w in payload["warnings"])
    assert "No certificate pin was stored" in caplog.text


def test_an_explicit_pin_is_never_overwritten_or_probed(env):
    payload = env.run(*NEW, "--cert-fingerprint", OTHER_PIN, json_out=True)

    assert env.load()["cert_fingerprint"] == OTHER_PIN
    assert payload["cert_fingerprint_source"] == "given"
    assert env.calls == []


def test_an_explicit_insecure_choice_is_not_probed(env):
    env.run(*NEW, "--insecure-tls")
    assert env.calls == []
    assert "cert_fingerprint" not in env.load()


def test_no_test_reaches_the_real_probe(env):
    # The conftest guard replaces the real probe, so this setup (no fake needed)
    # completes with a warning instead of dialling an address.
    common_mod.set_fingerprint_probe(None)
    payload = env.run(*NEW, json_out=True)
    assert payload["warnings"]


# --- symlinked config and secret files ---------------------------------------------


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_a_symlinked_config_is_written_through(env, tmp_path):
    real_dir = tmp_path / "dotfiles"
    real_dir.mkdir()
    real = real_dir / "config.json"
    real.write_text(json.dumps(_base()), encoding="utf-8")
    env.cfg.symlink_to(real)

    env.run(*NEW)

    assert env.cfg.is_symlink()
    assert json.loads(real.read_text(encoding="utf-8"))["serial"] == PRINTER_B
    assert stat.S_IMODE(real.stat().st_mode) == 0o600


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_a_symlinked_secret_file_stays_a_link(env, tmp_path):
    real = tmp_path / "vault" / "code"
    real.parent.mkdir()
    real.write_text("11111111\n", encoding="utf-8")
    link = tmp_path / "code"
    link.symlink_to(real)

    common_mod._secure_write_text(str(link), "22222222\n")

    assert link.is_symlink()
    assert real.read_text(encoding="utf-8") == "22222222\n"
    assert stat.S_IMODE(real.stat().st_mode) == 0o600


# --- config remove -----------------------------------------------------------------


def _remove(env, name, capsys):
    from bambu_cli.setup_cmd.config_cmd import _cmd_config

    args = build_parser().parse_args(["config", "remove", name, "--confirm", "--json"])
    _cmd_config(args)
    return json.loads(capsys.readouterr().out)


def test_removing_the_last_profile_leaves_a_valid_empty_config_and_deletes_its_secret(env, capsys):
    secret = env.dir / "access_code_left"
    secret.write_text("12345678\n", encoding="utf-8")
    env.write(
        {
            "orca_slicer": "/opt/orca",
            "default_printer": "left",
            "printers": {"left": _base(access_code_file="access_code_left")},
        }
    )

    payload = _remove(env, "left", capsys)

    assert payload["removed_secret_file"].endswith("access_code_left")
    assert not secret.exists()
    assert env.load() == {"orca_slicer": "/opt/orca"}


def test_a_secret_file_the_user_chose_is_kept(env, capsys):
    elsewhere = env.dir / "mine" / "code"
    elsewhere.parent.mkdir()
    elsewhere.write_text("12345678\n", encoding="utf-8")
    env.write({"printers": {"left": _base(access_code_file=str(elsewhere))}})

    payload = _remove(env, "left", capsys)

    assert payload.get("removed_secret_file") is None
    assert elsewhere.exists()


def test_a_secret_file_named_for_something_else_is_kept(env, capsys):
    mine = env.dir / "access_code_shared"
    mine.write_text("12345678\n", encoding="utf-8")
    env.write({"printers": {"left": _base(access_code_file="access_code_shared")}})

    assert _remove(env, "left", capsys).get("removed_secret_file") is None
    assert mine.exists()


def test_a_secret_file_another_profile_reaches_through_a_link_is_kept(env, capsys, tmp_path_factory):
    secret = env.dir / "access_code_left"
    secret.write_text("12345678\n", encoding="utf-8")
    link = tmp_path_factory.mktemp("elsewhere") / "link"
    try:
        link.symlink_to(env.dir, target_is_directory=True)
    except OSError:
        pytest.skip("no symlinks here")
    env.write(
        {
            "printers": {
                "left": _base(access_code_file="access_code_left"),
                "right": _base(serial=PRINTER_B, access_code_file=str(link / "access_code_left")),
            }
        }
    )

    assert _remove(env, "left", capsys).get("removed_secret_file") is None
    assert secret.exists()


def test_a_secret_file_another_profile_uses_is_kept(env, capsys):
    shared = env.dir / "access_code"
    shared.write_text("12345678\n", encoding="utf-8")
    env.write(
        {
            "printers": {
                "left": _base(access_code_file="access_code"),
                "right": _base(serial=PRINTER_B, access_code_file=str(shared)),
            }
        }
    )

    payload = _remove(env, "left", capsys)

    assert payload.get("removed_secret_file") is None
    assert shared.exists()


# --- relative access_code_file -----------------------------------------------------


def test_a_relative_access_code_file_is_read_next_to_config(env, monkeypatch, tmp_path):
    (env.dir / "code").write_text("12345678\n", encoding="utf-8")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    from tests.bambu_test_base import config_ctx

    with config_ctx({"access_code_file": "code", "printer_ip": "192.0.2.10", "serial": PRINTER_A}):
        assert config_mod.load_access_code() == "12345678"


def test_a_file_only_in_the_current_directory_is_an_error_with_a_hint(env, monkeypatch, tmp_path, caplog):
    here = tmp_path / "here"
    here.mkdir()
    (here / "code").write_text("12345678\n", encoding="utf-8")
    monkeypatch.chdir(here)
    from tests.bambu_test_base import config_ctx

    with config_ctx({"access_code_file": "code", "printer_ip": "192.0.2.10", "serial": PRINTER_A}):
        with pytest.raises(BambuError):
            config_mod.load_access_code()
    assert "current directory" in caplog.text


def test_setup_writes_a_relative_secret_file_next_to_config(env, monkeypatch, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    env.run(*NEW, "--access-code-file", "secrets/code")

    assert (env.dir / "secrets" / "code").read_text(encoding="utf-8").strip() == "87654321"
    assert not (elsewhere / "secrets").exists()
    assert env.load()["access_code_file"] == "secrets/code"


# --- an inline access code goes to a secret file ----------------------------------


def test_noninteractive_setup_stores_an_inline_code_in_a_0600_file(env):
    env.run(*NEW)

    cfg = env.load()
    assert "access_code" not in cfg
    secret = env.dir / "access_code"
    assert cfg["access_code_file"] == str(secret)
    assert secret.read_text(encoding="utf-8").strip() == "87654321"
    if os.name != "nt":  # Windows has no POSIX modes
        assert stat.S_IMODE(secret.stat().st_mode) == 0o600


# --- paths with a literal $ ------------------------------------------------------


def test_a_file_really_named_with_a_dollar_is_used_as_it_is(tmp_path, monkeypatch):
    monkeypatch.setenv("x", "other")
    literal = tmp_path / "$x.stl"
    literal.write_text("solid", encoding="utf-8")
    assert expand_path(str(literal)) == str(literal)


def test_an_environment_variable_still_expands_when_no_such_file_exists(tmp_path, monkeypatch):
    monkeypatch.setenv("PLATE_TEST_DIR", str(tmp_path))
    assert expand_path("$PLATE_TEST_DIR/a.stl") == f"{tmp_path}/a.stl"


# --- a model-less config can be fixed with the command the refusal names ---------


def test_setup_model_alone_fixes_a_flat_config_without_a_model(env):
    data = _base(access_code_file=str(env.dir / "code"))
    data.pop("model")
    data.pop("access_code")
    (env.dir / "code").write_text("12345678\n", encoding="utf-8")
    env.write(data)

    env.run("--model", "P1S")

    cfg = env.load()
    assert cfg["model"] == "P1S"
    assert cfg["serial"] == PRINTER_A


def test_setup_model_alone_fixes_a_named_profile_without_a_model(env):
    profile = _base(access_code_file=str(env.dir / "code"))
    profile.pop("model")
    profile.pop("access_code")
    (env.dir / "code").write_text("12345678\n", encoding="utf-8")
    env.write({"default_printer": "left", "printers": {"left": profile}})

    env.run("--printer", "left", "--model", "P1S")

    assert env.load()["printers"]["left"]["model"] == "P1S"
