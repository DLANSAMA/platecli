"""Model-site links are never fetched: they are handed back to the user. All offline."""

from __future__ import annotations

import socket

import pytest

from bambu_cli.interactive import core as interactive_core
from bambu_cli.interactive.session import GoDeps, GoSteps, cmd_go
from bambu_cli.model_sites import (
    MODEL_SITES,
    manual_download_error,
    model_site_for_host,
    model_site_for_url,
    refuse_model_site_url,
)
from tests.json_contract_base import read_json, run_main
from tests.test_interactive_session import ScriptedPrompts, _make_stl
from tests.test_interactive_file_picker import _args as _go_args
from tests.test_interactive_file_picker import _install_ready_settings
from tests.test_interactive_file_picker import _reset_context, _tty  # noqa: F401  (autouse fixtures)


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    """Even with a fix reverted, none of these tests may reach a real site."""

    def _blocked(*_a, **_k):
        raise AssertionError("network access attempted")

    monkeypatch.setattr(socket, "getaddrinfo", _blocked)
    monkeypatch.setattr(socket, "create_connection", _blocked)


PAGES = [
    ("https://www.printables.com/model/123-cube", "Printables"),
    ("https://makerworld.com/en/models/1", "MakerWorld"),
    ("https://www.thingiverse.com/thing:763622", "Thingiverse"),
    ("https://thangs.com/m/1", "Thangs"),
    ("https://cults3d.com/en/3d-model/x/y", "Cults"),
    ("https://www.myminifactory.com/object/3d-print-x", "MyMiniFactory"),
    ("https://www.crealitycloud.com/model-detail/1", "Creality Cloud"),
    ("https://makerworld.com.cn/zh/models/1", "MakerWorld"),
    ("https://www.prusaprinters.org/prints/1-x", "Printables"),
]


# --- host matching ------------------------------------------------------------


def test_every_listed_site_and_its_subdomains_match():
    assert len(MODEL_SITES) == 9
    for site in MODEL_SITES:
        assert model_site_for_host(site.domain) is site
        assert model_site_for_host("files." + site.domain) is site
        assert model_site_for_host(site.domain.upper() + ".") is site


@pytest.mark.parametrize(
    "host",
    ["printables.com.evil.example", "notprintables.com", "printables.company", "example.com", "", None],
)
def test_lookalike_hosts_do_not_match(host):
    assert model_site_for_host(host) is None


@pytest.mark.parametrize(("url", "name"), PAGES)
def test_urls_on_each_site_match(url, name):
    assert model_site_for_url(url).name == name
    assert model_site_for_url(url.replace("https://", "http://")).name == name


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/printables.com/a.stl",
        "ftp://printables.com/a.stl",
        "/tmp/printables.com.stl",
        None,
        5,
        "http://[::1",
    ],
)
def test_other_values_never_match_and_never_raise(url):
    assert model_site_for_url(url) is None


def test_hand_off_error_has_a_stable_shape():
    err = manual_download_error("https://user:pw" + "@" + "www.printables.com/model/1", "job")
    assert err.exit_code == 5
    assert err.failed_step == "validate"
    assert err.detail["cause"] == "manual_download_required"
    assert err.detail["site"] == "Printables"
    assert "pw" not in err.detail["page_url"]
    assert err.detail["next_step"] == "plate job <path of the downloaded file>"
    assert "browser" in str(err) and "plate job" in str(err)
    refuse_model_site_url("https://example.com/a.stl")  # no error for other hosts


# --- commands refuse before any network access ----------------------------------


@pytest.mark.parametrize(("url", "name"), PAGES)
@pytest.mark.parametrize(
    "command_args",
    [
        ["download"],
        ["download", "--list-files"],
        ["job", "--dry-run"],
        ["job", "--list-files"],
        ["send", "--dry-run"],
        ["send", "--list-files"],
        ["job"],
        ["send"],
    ],
)
def test_commands_hand_off_with_a_command_error(monkeypatch, tmp_path, capsys, url, name, command_args):
    argv = [command_args[0], url, *command_args[1:], "--json"]
    exc = run_main(monkeypatch, tmp_path, argv)
    assert exc is not None and exc.code == 5
    payload = read_json(capsys)
    assert payload["status"] == "error"
    assert payload["detail"]["cause"] == "manual_download_required"
    assert payload["detail"]["site"] == name
    assert payload["detail"]["page_url"] == url


def test_scheme_less_model_site_input_is_handed_off_too(monkeypatch, tmp_path, capsys):
    exc = run_main(monkeypatch, tmp_path, ["job", "printables.com/model/12345-contract", "--dry-run", "--json"])
    assert exc is not None and exc.code == 5
    assert read_json(capsys)["detail"]["site"] == "Printables"


def test_plain_message_without_json_names_the_next_step(monkeypatch, tmp_path, capsys, caplog):
    exc = run_main(monkeypatch, tmp_path, ["download", "https://www.printables.com/model/1"])
    assert exc is not None and exc.code == 5
    text = " ".join(caplog.text.split())
    assert "does not download from Printables" in text
    assert "browser" in text
    assert "plate job <path of the downloaded file>" in text


# --- plate go ------------------------------------------------------------------


def _go(tmp_path, prompts, opened):
    _install_ready_settings(tmp_path)
    steps = GoSteps(open_url=opened.append, ams_material=lambda _a: None)
    return cmd_go(_go_args(), deps=GoDeps(prompts=prompts, steps=steps))


def test_go_opens_the_browser_only_when_asked_then_asks_for_the_file(tmp_path):
    stl = _make_stl(tmp_path)
    opened: list[str] = []
    prompts = ScriptedPrompts(["https://www.printables.com/model/1-x", True, stl])
    with pytest.raises(AssertionError, match="ran out of answers"):  # stops after the source step
        _go(tmp_path, prompts, opened)
    assert opened == ["https://www.printables.com/model/1-x"]
    assert any("Open the Printables page" in q for q in prompts.asked)
    assert prompts.asked[2] == "text:Path of the downloaded file"
    assert any("does not download from Printables" in line for line in prompts.printed)


def test_go_does_not_open_the_browser_when_the_answer_is_no(tmp_path):
    stl = _make_stl(tmp_path)
    opened: list[str] = []
    prompts = ScriptedPrompts(["https://makerworld.com/en/models/1", False, stl])
    with pytest.raises(AssertionError, match="ran out of answers"):
        _go(tmp_path, prompts, opened)
    assert opened == []
    assert prompts.asked[2] == "text:Path of the downloaded file"


def test_go_never_opens_a_browser_for_a_direct_link_or_file(tmp_path):
    stl = _make_stl(tmp_path)
    opened: list[str] = []
    prompts = ScriptedPrompts([stl])
    with pytest.raises(AssertionError, match="ran out of answers"):
        _go(tmp_path, prompts, opened)
    assert opened == []


def test_default_open_url_is_the_standard_browser_opener(monkeypatch):
    import webbrowser

    seen: list[str] = []
    monkeypatch.setattr(webbrowser, "open", lambda url, *a, **k: seen.append(url) or True)
    monkeypatch.setenv("DISPLAY", ":0")
    assert GoSteps().get_open_url()("https://example.com/page") is True
    assert seen == ["https://example.com/page"]


def test_without_a_desktop_no_browser_is_started(monkeypatch):
    # webbrowser would run a text browser inside this terminal.
    import webbrowser

    monkeypatch.setattr(interactive_core.sys, "platform", "linux")
    monkeypatch.setattr(webbrowser, "open", lambda *_a, **_k: pytest.fail("a browser was started"))
    for name in ("DISPLAY", "WAYLAND_DISPLAY", "BROWSER"):
        monkeypatch.delenv(name, raising=False)
    assert interactive_core.open_page_in_browser(GoSteps(), "https://example.com") is False


def test_open_page_in_browser_reports_failure_instead_of_raising():
    def boom(_url):
        raise OSError("no browser")

    assert interactive_core.open_page_in_browser(GoSteps(open_url=boom), "https://example.com") is False
    seen: list[str] = []
    assert (
        interactive_core.open_page_in_browser(GoSteps(open_url=lambda u: seen.append(u) or True), "https://x") is True
    )
    assert seen == ["https://x"]


def test_validate_source_returns_the_hand_off_wording_for_a_model_page():
    source, error = interactive_core.validate_source("https://www.printables.com/model/1")
    assert source is None
    assert "does not download from Printables" in error


def test_noninteractive_commands_never_open_a_browser(monkeypatch, tmp_path, capsys):
    import webbrowser

    monkeypatch.setattr(webbrowser, "open", lambda *_a, **_k: pytest.fail("browser opened"))
    exc = run_main(monkeypatch, tmp_path, ["job", PAGES[0][0], "--json"])
    assert exc is not None and exc.code == 5
    capsys.readouterr()


# --- payloads match the published schemas -----------------------------------------


@pytest.mark.parametrize(("command", "schema_name"), [("download", "error_envelope.json"), ("job", "job_error.json")])
def test_hand_off_payload_matches_the_published_error_schema(monkeypatch, tmp_path, capsys, command, schema_name):
    from tests.contracts.test_schema_validation import _load_schema, _validate

    exc = run_main(monkeypatch, tmp_path, [command, PAGES[0][0], "--json"])
    assert exc is not None and exc.code == 5
    payload = read_json(capsys)
    _validate(payload, _load_schema(schema_name))
    assert payload["detail"]["cause"] == "manual_download_required"
    assert payload["failed_step"] == "validate"
