"""Pure naming + validation behavior (no network)."""

from __future__ import annotations

from argparse import Namespace

import pytest

from bambu_cli.download import naming as N  # noqa: E402
from bambu_cli.download import validation as V  # noqa: E402
from bambu_cli.errors import BambuError  # noqa: E402


def test_has_command_injection_chars():
    assert N._has_command_injection_chars("G28") is False
    assert N._has_command_injection_chars("G28\nM104") is True
    assert N._has_command_injection_chars("a\rb") is True
    assert N._has_command_injection_chars("a\x00b") is True
    assert N._has_command_injection_chars("") is False
    assert N._has_command_injection_chars(None) is False


def test_safe_remote_name_rejects_controls_and_paths():
    assert N._safe_remote_name("model.3mf") == "model.3mf"
    assert N._safe_remote_name("a/b.3mf") is None
    assert N._safe_remote_name("evil\n.3mf") is None
    assert N._safe_remote_name("") is None
    assert N._safe_remote_name("..") is None
    assert N._safe_remote_name(".") is None
    assert N._safe_remote_name(" model.3mf") is None  # leading space
    assert N._safe_remote_name("model.3mf ") is None
    assert N._safe_remote_name("CON.3mf") is None
    assert N._safe_remote_name("a" * 200 + ".3mf") is None
    assert N._safe_remote_name("test\x7f.3mf") is None
    assert N._safe_remote_name("$PLATE_ENV_CANARY.gcode") is None
    assert N._safe_remote_name("${PLATE_ENV_CANARY}.3mf") is None
    assert N._safe_remote_name("price$10.3mf") is None


def test_sanitize_download_filename_reserved_and_controls():
    assert "\n" not in N._sanitize_download_filename("x\ny.stl")
    assert "\x7f" not in N._sanitize_download_filename("x\x7fy.stl")
    assert N._sanitize_download_filename("x\x7fy.stl") == "x_y.stl"
    assert N._sanitize_download_filename("$PLATE_ENV_CANARY.gcode") == "_PLATE_ENV_CANARY.gcode"
    assert "$" not in N._sanitize_download_filename("${PLATE_ENV_CANARY}.stl")
    assert N._filename_from_content_disposition('attachment; filename="$SECRET.stl"') == "_SECRET.stl"
    name = N._sanitize_download_filename("CON.stl")
    assert name.upper().startswith("_") or name != "CON.stl"


# Names that broke one of the two functions, or plausibly could. Kept as one corpus
# so the round-trip property below covers every case the individual tests assert.
_HOSTILE_NAMES = [
    # Windows device names before the FIRST dot. splitext() only strips the last
    # extension, so every <device>.gcode.3mf -- the project's print-ready format --
    # slipped through both functions.
    "aux.gcode.3mf",
    "CON.gcode.3mf",
    "com1.gcode.3mf",
    "lpt9.3mf",
    "nul.tar.gz",
    "aux",
    "AUX.",
    "aux.GCODE.3MF",
    "prn.stl",
    "test\x7fmodel.stl",
    # A pathological "extension" consumed the whole budget, leaving the result over
    # the cap entirely untruncated.
    "x." + "a" * 200,
    # Truncation used to run last and could leave a trailing space, or shorten a
    # stem back into a reserved device name.
    "a" * 159 + " " + "b" * 50,
    "a" * 158 + "." + "b" * 50,
    "AUX" + "Z" * 10 + "." + "c" * 156,
    # Length was capped in characters; 160 CJK chars is 480 UTF-8 bytes and exceeds
    # ext4's 255-byte limit (ENAMETOOLONG on write). The bare form is the one that
    # discriminates: at exactly 160 characters a char-based cap sees nothing wrong.
    "日" * 160,
    "日" * 160 + ".3mf",
    "🖨" * 100 + ".stl",
    # Traversal, separators, control characters, CRLF command smuggling.
    "../../etc/passwd",
    "..%2f..%2fx.stl",
    "%2e%2e%2fetc%2fpasswd.stl",
    "%252e%252e%252f.stl",
    "%00.stl",
    "evil%0d%0aSTOR x.stl",
    "model\r\n.stl",
    "model\x00.stl",
    "$PLATE_ENV_CANARY.gcode",
    "${PLATE_ENV_CANARY}.stl",
    "price$10.3mf",
    "C:\\Windows\\model.stl",
    "/abs/path/model.stl",
    # Degenerate.
    ".",
    "..",
    "",
    "   ",
    "...",
    # Legal names that must survive intact.
    "USB-C Cover.stl",
    "part #3.stl",
    "50%off.stl",
    "Ünïcodé Mödel.stl",
]


@pytest.mark.parametrize("raw", _HOSTILE_NAMES)
def test_sanitized_names_are_always_accepted_by_the_remote_check(raw):
    """The repairer must never emit a name the printer-side check refuses.

    This is the load-bearing invariant: `_sanitize_download_filename` runs on the
    download path and `_safe_remote_name` guards upload, so any disagreement means
    a file that downloads cannot then be uploaded -- `job` would fail after a
    successful download. Three such disagreements existed (oversized extension,
    trailing space after truncation, truncation re-creating a reserved stem).
    """
    fixed = N._sanitize_download_filename(raw)
    assert N._safe_remote_name(fixed) is not None, f"{raw!r} repaired to {fixed!r}, which _safe_remote_name rejects"


@pytest.mark.parametrize("raw", _HOSTILE_NAMES)
def test_sanitize_is_idempotent(raw):
    """Re-sanitizing must be a no-op, or the same model downloaded twice could land
    under two different names."""
    once = N._sanitize_download_filename(raw)
    assert N._sanitize_download_filename(once) == once


@pytest.mark.parametrize("raw", _HOSTILE_NAMES)
def test_sanitized_names_carry_no_dangerous_characters(raw):
    """Separators and the FTP command delimiters must never survive repair."""
    fixed = N._sanitize_download_filename(raw)
    for char in ("/", "\\", "\r", "\n", "\0", "$"):
        assert char not in fixed, f"{raw!r} repaired to {fixed!r}, which still contains {char!r}"
    assert fixed == fixed.strip(" ."), f"{fixed!r} has a leading/trailing space or dot"
    assert fixed not in (".", "..", "")


def test_reserved_device_names_are_caught_before_the_first_dot():
    """Regression: `aux.gcode.3mf` passed both functions because splitext() left the
    stem as `aux.gcode`. Windows reserves the segment before the first dot."""
    assert N._reserved_device_stem("aux.gcode.3mf") is True
    assert N._reserved_device_stem("AUX.stl") is True
    assert N._reserved_device_stem("com1.gcode.3mf") is True
    assert N._reserved_device_stem("auxiliary.stl") is False
    assert N._reserved_device_stem("my-aux.stl") is False
    # Both functions must agree, or the round-trip breaks.
    assert N._sanitize_download_filename("aux.gcode.3mf") == "_aux.gcode.3mf"
    assert N._safe_remote_name("aux.gcode.3mf") is None


# Inputs that correctly yield "model.stl": the degenerate ones, plus two whose real
# basename simply *is* model.stl. Anything else must keep something of the original.
_EXPECTED_FALLBACKS = {".", "..", "", "   ", "...", "C:\\Windows\\model.stl", "/abs/path/model.stl"}


@pytest.mark.parametrize("raw", [n for n in _HOSTILE_NAMES if n not in _EXPECTED_FALLBACKS])
def test_repair_never_degrades_a_usable_name(raw):
    """`_sanitize_download_filename` ends with a validate-or-fall-back-to-model.stl
    guard. That guarantees safety but would silently discard the user's filename if
    the repair steps above it regressed, and the round-trip test alone cannot see
    that (model.stl is perfectly safe). So assert the fallback is never reached for
    an input that can be repaired.
    """
    assert N._sanitize_download_filename(raw) != "model.stl"


def test_name_budget_is_bytes_not_characters():
    """160 CJK characters is 480 UTF-8 bytes, which ext4 refuses (ENAMETOOLONG).

    Uses the bare 160-character form deliberately: with a trailing ``.3mf`` the name
    is 164 characters and a character-based cap would truncate it too, so that input
    cannot tell the two rules apart.
    """
    from bambu_cli.constants import MAX_DOWNLOAD_FILENAME_LENGTH as MAX

    raw = "日" * 160
    assert len(raw) <= MAX, "input must be within the CHARACTER cap for this test to discriminate"
    assert len(raw.encode("utf-8")) > MAX, "input must exceed the BYTE cap"

    fixed = N._sanitize_download_filename(raw)
    assert len(fixed.encode("utf-8")) <= MAX
    # Truncation must not split a codepoint into mojibake.
    assert fixed == fixed.encode("utf-8").decode("utf-8")
    # The rejecter has to use the same rule, or the round-trip breaks.
    assert N._safe_remote_name(raw) is None


def test_ordinary_names_are_left_alone():
    """Repair must not churn names that were already fine -- users would see files
    renamed for no reason."""
    for name in ("USB-C Cover.stl", "part #3.stl", "50%off.stl", "benchy.gcode.3mf"):
        assert N._sanitize_download_filename(name) == name


def test_content_disposition_percent_is_not_double_decoded():
    """A literal `%20` in a plain `filename=` param is not an escape sequence, so it
    must survive. Adding unquote() to the shared sanitizer would have decoded it."""
    got = N._filename_from_content_disposition('attachment; filename="save%20file.stl"')
    assert got == "save%20file.stl"


def test_content_disposition_rfc5987_still_decodes():
    """The RFC 5987 `filename*` path does its own decoding and must keep working."""
    got = N._filename_from_content_disposition("attachment; filename*=UTF-8''%E6%97%A5%E6%9C%AC.3mf")
    assert got == "日本.3mf"


def test_is_print_ready_name():
    assert N._is_print_ready_name("a.3mf") is True
    assert N._is_print_ready_name("a.gcode") is True
    assert N._is_print_ready_name("a.stl") is False


def test_looks_like_and_normalize_url():
    assert V._looks_like_url("https://example.com/x.stl") is True
    assert V._looks_like_url("/local/path.stl") is False
    assert V._normalize_url_input("example.com/x.stl").startswith("http")


def test_validate_http_url_rejects_file_scheme():
    with pytest.raises((BambuError, SystemExit)):
        V._validate_http_url_or_exit("file:///etc/passwd")


def test_max_download_mb_error_and_validate():
    args = Namespace(max_download_mb=0)
    assert V._max_download_mb_error(args)
    with pytest.raises((BambuError, SystemExit)):
        V._validate_max_download_mb_or_exit(args)


def test_ams_helpers():
    from bambu_cli import ams

    assert ams._to_int("3") == 3
    assert ams._to_int("x", 7) == 7
    assert ams._to_float("1.5") == 1.5
    assert ams._normalize_color("#AABBCCDD") == "AABBCC"
    assert ams._normalize_color(None) is None
    assert ams.parse_ams({}) is None


def test_print_ready_error_message_and_reject():
    from bambu_cli.constants import EXIT_FILE_ERROR
    from bambu_cli.logging_utils import reset_logger, set_logger

    msg = N._print_ready_error_message("model.stl", "print")
    assert "model.stl" in msg
    assert "print" in msg
    assert ".3mf, .gcode" in msg

    errors = []

    class _Recorder:
        def error(self, text):
            errors.append(str(text))

    set_logger(_Recorder())
    try:
        with pytest.raises(BambuError) as exc_info:
            N._reject_non_print_ready("model.stl", "print")
    finally:
        reset_logger()

    assert exc_info.value.exit_code == EXIT_FILE_ERROR
    assert str(exc_info.value) == f"Command failed (exit {EXIT_FILE_ERROR})"
    assert len(errors) == 1
    assert "model.stl" in errors[0]
    assert "print" in errors[0]
    assert ".3mf, .gcode" in errors[0]

    errors.clear()
    set_logger(_Recorder())
    try:
        with pytest.raises(BambuError):
            N._reject_non_print_ready("model.stl", "upload")
    finally:
        reset_logger()

    assert len(errors) == 1
    assert "upload" in errors[0]
    assert "None" not in errors[0]


def test_looks_like_url_requires_scheme_or_domain_shape():
    assert V._looks_like_url("not a url") is False
    assert V._is_http_url("https://example.com/a.stl") is True
    assert V._is_http_url("ftp://example.com/a.stl") is False


def test_reject_oversized_download_when_content_length_set():
    args = Namespace(max_download_mb=1, json=False)
    with pytest.raises((BambuError, SystemExit)):
        V._reject_oversized_download(
            args,
            "https://example.com/big.stl",
            None,
            "https://example.com/big.stl",
            "./big.stl",
            0,
            1024 * 1024,
            content_length=5 * 1024 * 1024,
        )


def test_validate_http_url_rejects_control_characters_and_whitespace():
    for hostile in [
        "https://example.com/test\r\nInjected: True",
        "https://example.com/test\n",
        "https://example.com/test\0",
        "https://example.com/test\t.stl",
        "https://example.com/test file.stl",
    ]:
        assert V._is_http_url(hostile) is False
        with pytest.raises(BambuError) as exc_info:
            V._validate_http_url_or_exit(hostile)
        assert "control characters" in str(exc_info.value) or "whitespace" in str(exc_info.value)


# --- _download_source_extension & _download_filename_with_extension ---------


@pytest.mark.parametrize(
    ("url", "fallback_name", "expected"),
    [
        ("https://example.com/files/part.3mf", None, ".3mf"),
        ("https://example.com/files/PART.STEP", None, ".step"),
        ("https://example.com/files/part%2Estp", None, ".stp"),
        ("https://example.com/files/archive.ZIP", None, ".zip"),
        ("https://example.com/download?id=1", "gear.gcode", ".gcode"),
        ("https://example.com/files/part.stl", "gear.3mf", ".3mf"),  # fallback_name wins
        ("https://example.com/files/part.obj", "readme.txt", ".obj"),  # unsupported fallback ignored
        ("https://example.com/download?id=1", None, ".stl"),  # default fallback
    ],
)
def test_download_source_extension_resolution(url, fallback_name, expected):
    assert N._download_source_extension(url, fallback_name=fallback_name) == expected


@pytest.mark.parametrize(
    ("filename", "url", "fallback_name", "expected"),
    [
        ("my_part.stl", "https://example.com/a.stl", None, "my_part.stl"),
        ("my_part.STL", "https://example.com/a.stl", None, "my_part.STL"),  # preserves case when matching
        ("my_part.obj", "https://example.com/a.3mf", None, "my_part.3mf"),  # aligns mismatched supported ext
        ("my_part", "https://example.com/a.step", None, "my_part.step"),
        ("my.part.v2", "https://example.com/a.3mf", None, "my.part.v2.3mf"),
        ("custom", "https://example.com/dl?id=42", "plate.gcode", "custom.gcode"),
        ("custom", "https://example.com/dl?id=42", None, "custom.stl"),
    ],
)
def test_download_filename_with_extension_cases(filename, url, fallback_name, expected):
    assert N._download_filename_with_extension(filename, url, fallback_name=fallback_name) == expected


def test_download_filename_with_extension_enforces_byte_budget_and_strips_trailing():
    from bambu_cli.constants import MAX_DOWNLOAD_FILENAME_LENGTH as MAX

    # ASCII overflow preserves extension and stem prefix, and stays within MAX bytes.
    long_stem = "a" * (MAX + 20)
    out = N._download_filename_with_extension(long_stem, "https://example.com/x.3mf")
    assert out.startswith("a" * (MAX - len(".3mf")))
    assert out.endswith(".3mf")
    assert len(out.encode("utf-8")) <= MAX

    # Multi-byte UTF-8 stem is truncated cleanly without mojibake.
    utf8_stem = "日" * 60
    out_utf8 = N._download_filename_with_extension(utf8_stem, "https://example.com/x.3mf")
    assert out_utf8.startswith("日")
    assert out_utf8.endswith(".3mf")
    assert len(out_utf8.encode("utf-8")) <= MAX
    assert out_utf8 == out_utf8.encode("utf-8").decode("utf-8")

    # Truncation landing on spaces/dots at the cut boundary strips trailing ones.
    padded = ("a" * (MAX - 8)) + "  .   " + "b"
    out_padded = N._download_filename_with_extension(padded, "https://example.com/x.stl")
    assert out_padded == ("a" * (MAX - 8)) + ".stl"
    assert len(out_padded.encode("utf-8")) <= MAX

    # All spaces/dots stem exceeding budget falls back to model<ext>.
    only_dots = " ." * MAX
    assert N._download_filename_with_extension(only_dots, "https://example.com/x.3mf") == "model.3mf"


# --- _download_target_filename ----------------------------------------------


def test_download_target_filename_precedence_and_sanitization():
    # args.name wins over resolved_name and URL path, while resolved_name still informs source_ext.
    got_with_resolved = N._download_target_filename(
        Namespace(name="../../evil$name.obj"),
        "https://example.com/other.3mf",
        resolved_name="resolved.stl",
    )
    assert got_with_resolved == "evil_name.stl"

    got_no_resolved = N._download_target_filename(
        Namespace(name="../../evil$name.obj"),
        "https://example.com/other.3mf",
    )
    assert got_no_resolved == "evil_name.3mf"

    # Reserved device name in args.name is repaired and gets source extension.
    got_reserved = N._download_target_filename(
        Namespace(name="CON"),
        "https://example.com/part.step",
    )
    assert got_reserved == "_CON.step"

    # resolved_name is used when args.name is empty/None.
    got_resolved = N._download_target_filename(
        Namespace(name=None),
        "https://example.com/download?id=99",
        resolved_name="dir/CON.3mf",
    )
    assert got_resolved == "_CON.3mf"

    # URL path basename fallback (percent-decoded, sanitized, extension added if missing).
    got_url = N._download_target_filename(
        Namespace(name=""),
        "https://example.com/files/my%20cube.3mf?token=1",
    )
    assert got_url == "my cube.3mf"

    got_root = N._download_target_filename(Namespace(), "https://example.com/")
    assert got_root == "model.stl"

    got_extless = N._download_target_filename(Namespace(), "https://example.com/download")
    assert got_extless == "download.stl"


# --- _sanitize_download_filename, _safe_remote_name, Content-Disposition ----


@pytest.mark.parametrize(
    ("raw", "expected_sub"),
    [
        ('a<b:c>d|e?f*g"h$i.stl', "a_b_c_d_e_f_g_h_i.stl"),
        ("bidi\u202eevil.stl", "bidi_evil.stl"),
        ("c1\x9bevil.stl", "c1_evil.stl"),
        ("  .leading.and.trailing.  ", "leading.and.trailing"),
        ("NUL.gcode.3mf", "_NUL.gcode.3mf"),
        ("lpt1.stl", "_lpt1.stl"),
        ("PRN", "_PRN"),
    ],
)
def test_sanitize_download_filename_edge_cases(raw, expected_sub):
    fixed = N._sanitize_download_filename(raw)
    assert fixed == expected_sub
    assert N._safe_remote_name(fixed) == fixed


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (".CON.stl", "_CON.stl"),
        ("XfooX.stl", "XfooX.stl"),
        ("a" * 100 + "." + "b" * 70, "a" * 89 + "." + "b" * 70),
        ("a" * 80 + "." + " " * 80 + "z", "a" * 80),
        ("X" + "a" * 165, "X" + "a" * 159),
        ("AUX" + " " * 80 + "." + " " * 80 + "z", "model.stl"),
    ],
)
def test_sanitize_download_filename_truncation_and_dot_strip_edge_cases(raw, expected):
    from bambu_cli.constants import MAX_DOWNLOAD_FILENAME_LENGTH as MAX

    fixed = N._sanitize_download_filename(raw)
    assert fixed == expected
    assert len(fixed.encode("utf-8")) <= MAX
    assert N._safe_remote_name(fixed) == fixed


@pytest.mark.parametrize(
    "unsafe",
    [
        "a\\b.3mf",
        "a:b.3mf",
        "a*b.3mf",
        "a?b.3mf",
        'a"b.3mf',
        "a<b.3mf",
        "a>b.3mf",
        "a|b.3mf",
        ".hidden.3mf",
        "hidden.3mf.",
        "bidi\u202ename.3mf",
        "c1\x9bname.3mf",
        "PRN.gcode.3mf",
        "LPT9.stl",
    ],
)
def test_safe_remote_name_rejects_hostile_names(unsafe):
    assert N._safe_remote_name(unsafe) is None


@pytest.mark.parametrize("degenerate", ["", "   ", ".", "..", "...", "/", "\\\\"])
def test_sanitize_download_filename_degenerate_inputs_fall_back_to_model_stl(degenerate):
    assert N._sanitize_download_filename(degenerate) == "model.stl"


def test_content_disposition_parsing_variants():
    assert N._filename_from_content_disposition(None) is None
    assert N._filename_from_content_disposition("") is None
    assert N._filename_from_content_disposition("attachment; filename=unquoted.stl") == "unquoted.stl"
    # filename* takes precedence regardless of parameter order.
    assert (
        N._filename_from_content_disposition(
            "attachment; filename=\"fallback.stl\"; filename*=UTF-8''%E6%A8%A1%E5%9E%8B.3mf"
        )
        == "模型.3mf"
    )
    assert (
        N._filename_from_content_disposition("attachment; filename*=UTF-8''preferred.3mf; filename=\"fallback.stl\"")
        == "preferred.3mf"
    )
    # Directory traversal and Windows reserved names in Content-Disposition are sanitized.
    assert N._filename_from_content_disposition('attachment; filename="../../etc/CON.stl"') == "_CON.stl"
    # Non-filename RFC 2231 params are ignored; empty/missing filenames return None.
    assert (
        N._filename_from_content_disposition("attachment; foo*=UTF-8''wrong.stl; filename=\"real.stl\"") == "real.stl"
    )
    assert N._filename_from_content_disposition('attachment; filename=""') is None
    assert N._filename_from_content_disposition("attachment") is None


def test_name_for_message_redacts_credentials():
    assert N._name_for_message("cube.stl") == "cube.stl"
    cred_url = "https://" + "user:s3cr3t" + "@127.0.0.1/cube.stl"
    redacted = N._name_for_message(cred_url)
    assert "s3cr3t" not in redacted
    assert redacted == "https://127.0.0.1/cube.stl"


def test_remove_partial_file_unlinks_file_and_ignores_oserror(tmp_path):
    from bambu_cli import fsutil

    partial = tmp_path / "model.stl.part"
    partial.write_text("partial", encoding="utf-8")
    fsutil._remove_partial_file(str(partial))
    assert not partial.exists()

    fsutil._remove_partial_file(str(tmp_path / "missing.part"))
    fsutil._remove_partial_file(None)

    # Unlinking a directory raises OSError (IsADirectoryError/PermissionError), which is swallowed.
    directory = tmp_path / "cannot_unlink_dir"
    directory.mkdir()
    fsutil._remove_partial_file(str(directory))
    assert directory.is_dir()


def test_noncolliding_path_skips_existing_numbered_siblings_and_raises_when_exhausted(tmp_path):
    from bambu_cli import fsutil

    base = tmp_path / "part.stl"
    base.touch()
    (tmp_path / "part-1.stl").touch()
    chosen = fsutil._noncolliding_path(str(base))
    assert chosen == str(tmp_path / "part-2.stl")
    assert (tmp_path / "part-2.stl").exists()

    exhausted = tmp_path / "exhausted.stl"
    exhausted.touch()
    for idx in range(1, 1000):
        (tmp_path / f"exhausted-{idx}.stl").touch()
    with pytest.raises(FileExistsError, match="Could not find an unused filename near"):
        fsutil._noncolliding_path(str(exhausted))
