"""Hold G-code heater commands to the same limits slice overrides obey.

``plate gcode`` sends one line straight to the printer, and a pre-sliced 3MF
(downloaded, or exported by another slicer) carries G-code that platecli never
generated. Both must stay under the 350 °C nozzle / 150 °C bed ceilings that
``slice --set`` already enforces, and under the 65 °C chamber ceiling: a typo
such as ``M104 S2200`` must not reach the heater because it came in by another
path.

Rank 10: stdlib, ``constants``, and ``ziputil`` only.
"""

from __future__ import annotations

import io
import os
import re
import zipfile
from dataclasses import dataclass

from bambu_cli.constants import (
    MAX_BED_TEMP_C,
    MAX_CHAMBER_TEMP_C,
    MAX_GCODE_ARCHIVE_BYTES,
    MAX_GCODE_MEMBER_BYTES,
    MAX_NOZZLE_TEMP_C,
)
from bambu_cli.ziputil import (
    ZIP_READ_ERRORS,
    ZipBudget,
    ZipSizeLimitError,
    format_byte_limit,
    open_bounded_member,
    read_bounded_member,
)

__all__ = [
    "FileFingerprint",
    "HeaterSummary",
    "MAX_GCODE_ARCHIVE_BYTES",
    "MAX_GCODE_MEMBER_BYTES",
    "MAX_LINE_BYTES",
    "archive_heater_problem",
    "file_heater_problem",
    "heater_problem",
    "inspect_archive_heaters",
    "inspect_gcode_stream",
    "peak_heater_targets",
    "zip_member_heater_problem",
]


@dataclass(frozen=True)
class FileFingerprint:
    """Immutable on-disk identity of a file used to detect TOCTOU changes."""

    realpath: str
    st_dev: int
    st_ino: int
    st_size: int
    st_mtime_ns: int

    @classmethod
    def from_path(cls, path: str | os.PathLike[str]) -> FileFingerprint | None:
        """Capture a live ``os.stat`` fingerprint for *path*, or None if unreadable."""
        try:
            realpath = os.path.realpath(path)
            st = os.stat(realpath)
        except (OSError, TypeError, ValueError):
            return None
        return cls(
            realpath=realpath,
            st_dev=st.st_dev,
            st_ino=st.st_ino,
            st_size=st.st_size,
            st_mtime_ns=st.st_mtime_ns,
        )

    def matches(self, path: str | os.PathLike[str]) -> bool:
        """Return True iff *path* still resolves to the exact same file state on disk."""
        current = FileFingerprint.from_path(path)
        return current is not None and current == self


@dataclass(frozen=True)
class HeaterSummary:
    """Immutable result of a single-pass G-code heater safety and peak-target scan."""

    problem: str | None = None
    peak_nozzle_c: float | None = None
    peak_bed_c: float | None = None
    peaks_readable: bool = True

    def peaks_dict(self) -> dict[str, float] | None:
        """Return peak nozzle/bed targets matching ``peak_heater_targets`` semantics."""
        if not self.peaks_readable:
            return None
        peaks: dict[str, float] = {}
        if self.peak_nozzle_c is not None:
            peaks["nozzle"] = self.peak_nozzle_c
        if self.peak_bed_c is not None:
            peaks["bed"] = self.peak_bed_c
        return peaks


# One G-code word: a letter and the numeric text right after it.
_WORD = re.compile(r"([A-Za-z])[ \t]*([-+]?[0-9.]*)", re.ASCII)
# In a comment a word is a letter with a number glued to it ("S999"): "180 s" or "400 ms" is prose.
_COMMENT_WORD = re.compile(r"([A-Za-z])([-+]?[0-9.]*)", re.ASCII)
_PLAIN_TEMPERATURE = re.compile(r"\+?[0-9]+(?:\.[0-9]+)?", re.ASCII)
_PLAIN_NUMBER = re.compile(r"[-+]?[0-9]+(?:\.[0-9]+)?", re.ASCII)
_PLAIN_INTEGER = re.compile(r"[0-9]+", re.ASCII)
# Heater commands: (label, limit, temperature letters). S is the target and R
# Marlin's wait-for-target; B is Marlin's autotemp maximum on M104/M109.
_HEATERS = {
    104: ("nozzle", MAX_NOZZLE_TEMP_C, "SRB"),
    109: ("nozzle", MAX_NOZZLE_TEMP_C, "SRB"),
    140: ("bed", MAX_BED_TEMP_C, "SR"),
    190: ("bed", MAX_BED_TEMP_C, "SR"),
    141: ("chamber", MAX_CHAMBER_TEMP_C, "SR"),
    191: ("chamber", MAX_CHAMBER_TEMP_C, "SR"),
}
_PLAIN_HEATER_CODES = frozenset(str(code) for code in _HEATERS)
# Parameter letters a heater line may carry (the BBL/Orca profiles use S T R C W A B H P).
# G, M and N are words of their own, not parameters.
_PARAM_LETTERS = frozenset("ABCDEFHIJKLPQRSTUVWXYZ")  # not G, M or N
# M117/M118 take the rest of the line as a message; text in it is not a command.
_MESSAGE_CODES = frozenset({"117", "118"})

# A line "could be" a heater command when an M, then any mix of spaces, dots, signs
# and zeros, then the digits of 104/109/140/141/190/191 (themselves possibly split
# by spaces or dots) appear and no further digit follows: "M1 04", "M104.", "M+0104".
# Detection is deliberately looser than what the firmware is known to read; a line
# that matches must then pass the strict grammar in ``_strict_heater_line``.
# One source for the string check and the byte prefilter that scans whole files.
_SEP = r"[ \t\x0b\x0c.+\-]*"
_LOOSE_HEATER_SOURCE = (
    r"[Mm][ \t\x0b\x0c.+\-0]*1" + _SEP + r"(?:0" + _SEP + r"[49]|4" + _SEP + r"[01]|9" + _SEP + r"[01])(?![0-9])"
)
_LOOSE_HEATER = re.compile(_LOOSE_HEATER_SOURCE, re.ASCII)
_HEATER_CODE = re.compile(_LOOSE_HEATER_SOURCE.encode("ascii"))
# Used when a chunk contains '(' so lines with parenthesized comments between M and
# digits (M(c)104) or semicolons inside parentheses ((;) M140) are never skipped.
_HEATER_OR_PAREN = re.compile(_LOOSE_HEATER_SOURCE.encode("ascii") + rb"|\(")
# The number a comment word starts with ("S999", "S999x"); signs and exponents do not count.
_LEADING_NUMBER = re.compile(r"[0-9]+(?:\.[0-9]+)?", re.ASCII)
# One word at a time for the strict grammar: letter, optional blanks, the number text.
_STRICT_WORD = re.compile(r"[ \t]*([A-Za-z])[ \t]*([-+]?[0-9.]*)", re.ASCII)
_PAREN_OR_SEMI = re.compile(rb"[;()]")
_PAREN = re.compile(r"[()]")


def _heater_for(value):
    """The heater table row for the M-code number text ``value``, or None."""
    if _PLAIN_TEMPERATURE.fullmatch(value):
        try:
            return _HEATERS.get(int(float(value)))
        except OverflowError:  # a few hundred digits: float() gives inf
            return None
    return None


def _comment_problem(comment, heater):
    """Over-limit temperatures in a ``;`` comment, which the firmware never runs.

    Comments are prose ("Set nozzle"), so unreadable words are not refused; only
    a temperature letter immediately followed by a number above the limit is.
    An M or G word with a number glued to it switches the heater context, as it
    would in code.
    """
    for match in _COMMENT_WORD.finditer(comment):
        letter, value = match.group(1).upper(), match.group(2)
        if letter in ("G", "M"):
            if value:
                heater = _heater_for(value) if letter == "M" else None
            continue
        if heater is None or letter not in heater[2]:
            continue
        number = _LEADING_NUMBER.match(value)
        if number and float(number.group()) > heater[1]:
            return f"{heater[0].capitalize()} temperature {number.group()} °C is above the {heater[1]} °C limit."
    return None


def _strip_paren_comments(code: str, *, sep: str = " ") -> tuple[str, list[tuple[int, str]], str | None]:
    """Remove balanced ``(...)`` comments from pre-semicolon ``code``.

    Each balanced comment is replaced with ``sep`` (default a single space so
    adjacent tokens do not merge, e.g. ``M104(g)S400`` -> ``M104 S400``).
    Returns ``(stripped_code, paren_comments, error)`` where each comment entry
    is ``(offset_in_stripped, body)``. Unmatched or nested parentheses return an
    error string. One pass over the parentheses, so the work grows with the
    length of ``code`` and not with the number of comments.
    """
    if "(" not in code and ")" not in code:
        return code, [], None
    parts: list[str] = []
    comments: list[tuple[int, str]] = []
    stripped_len = 0
    pos = 0
    open_at = -1
    for match in _PAREN.finditer(code):
        index = match.start()
        if open_at < 0:
            if match.group() == ")":
                return "", [], "Unbalanced parentheses in G-code."
            chunk = code[pos:index]
            parts.append(chunk)
            stripped_len += len(chunk)
            open_at = index
        else:
            if match.group() == "(":
                return "", [], "Nested parentheses in G-code."
            comments.append((stripped_len, code[open_at + 1 : index]))
            if sep:
                parts.append(sep)
                stripped_len += len(sep)
            pos = index + 1
            open_at = -1
    if open_at >= 0:
        return "", [], "Unbalanced parentheses in G-code."
    parts.append(code[pos:])
    return "".join(parts), comments, None


def _lenient_code_problem(stripped: str, paren_comments: list[tuple[int, str]], comment: str) -> str | None:
    """The first over-limit or unreadable temperature in a line, read the way a forgiving firmware would.

    Only used to word a refusal: when a heater line fails the strict grammar,
    this says "above the 350 degC limit" when that is also true, which is more
    useful than "not a plain heater command".
    """
    heater = None
    paren_idx = 0
    for match in _WORD.finditer(stripped):
        while paren_idx < len(paren_comments) and paren_comments[paren_idx][0] <= match.start():
            problem = _comment_problem(paren_comments[paren_idx][1], heater)
            if problem:
                return problem
            paren_idx += 1
        letter, value = match.group(1).upper(), match.group(2)
        # T is a parameter here, not a new command: "M104 T0 S3000" heats tool 0.
        if letter in ("G", "M"):
            if _PLAIN_TEMPERATURE.fullmatch(value):
                heater = _heater_for(value) if letter == "M" else None
            continue
        if heater is None or letter not in heater[2]:
            continue
        label, limit, _letters = heater
        end = match.end()
        if not _PLAIN_TEMPERATURE.fullmatch(value) or (end < len(stripped) and stripped[end].isalpha()):
            token = stripped[match.start() :].split(None, 1)[0]
            return f"Unreadable {label} temperature '{token}'; write it as a plain number such as {letter}220."
        if float(value) > limit:
            return f"{label.capitalize()} temperature {value} °C is above the {limit} °C limit."
    while paren_idx < len(paren_comments):
        problem = _comment_problem(paren_comments[paren_idx][1], heater)
        if problem:
            return problem
        paren_idx += 1
    return _comment_problem(comment, heater) if comment else None


def _refuse_word(label: str, letter: str, text: str, start: int) -> str:
    token = text[start:].split(None, 1)[0]
    return f"Unreadable {label} temperature '{token}'; write it as a plain number such as {letter}220."


def _strict_heater_line(code: str) -> tuple[tuple[str, int, str] | None, str | None]:
    """Parse one code part that could be a heater command; refuse anything but the plain form.

    The accepted shape is: an optional ``N`` line number, an optional ``T``
    word, exactly one plain heater ``M`` word (``M104`` ... ``M191``, no signs,
    zeros, dots or split digits), then single-letter parameter words with plain
    decimal numbers, each separated by a blank. Returns ``(heater, problem)``:
    the heater table row when the line is a heater command, and a refusal
    message when it is not the plain form.
    """
    pos = 0
    length = len(code)
    seen_n = False
    seen_t = False
    heater: tuple[str, int, str] | None = None
    while True:
        match = _STRICT_WORD.match(code, pos)
        if match is None:
            if code[pos:].strip():
                bad = code[pos:].strip().split(None, 1)[0][:40]
                return heater, f"G-code '{bad}' is not a plain heater command; write it as M104 S220."
            break
        letter, value = match.group(1).upper(), match.group(2)
        end = match.end()
        after = code[end] if end < length else ""
        if heater is None:
            if letter in ("G", "M"):
                if letter == "M" and value in _MESSAGE_CODES:
                    return None, None
                if letter != "M" or value not in _PLAIN_HEATER_CODES:
                    return heater, "A heater command must be one plain M code such as M104 S220."
                heater = _HEATERS[int(value)]
            elif letter == "N" and not seen_n and not seen_t and pos == 0 and _PLAIN_INTEGER.fullmatch(value):
                seen_n = True
            elif letter == "T" and not seen_t and _PLAIN_INTEGER.fullmatch(value):
                seen_t = True
            else:
                return None, "A heater command must be one plain M code such as M104 S220."
            if letter != "M" and after and not after.isspace():
                return None, "A heater command must be one plain M code such as M104 S220."
        else:
            if letter == "N" and value == "0" and (not after or after.isspace()):
                # OrcaSlicer's two-nozzle files: "M104 T1 S124 N0 ;Multi extruder pre cooling".
                pos = end
                continue
            if letter not in _PARAM_LETTERS:
                return heater, "A heater command must be one plain M code such as M104 S220."
            if letter in heater[2]:
                if not _PLAIN_TEMPERATURE.fullmatch(value) or (after and not after.isspace()):
                    return heater, _refuse_word(heater[0], letter, code, match.start())
                if float(value) > heater[1]:
                    return heater, f"{heater[0].capitalize()} temperature {value} °C is above the {heater[1]} °C limit."

            elif (value and not _PLAIN_NUMBER.fullmatch(value)) or (after and not after.isspace()):
                return heater, "A heater command may only carry plain numbers such as S220 T0."
        pos = end
    return heater, None


def _has_disallowed_control_chars(gcode: str) -> bool:
    """True when *gcode* contains any ASCII control char other than tab, CR, or LF."""
    return any((ord(ch) < 0x20 and ch not in "\t\r\n") or ord(ch) == 0x7F for ch in gcode)


def _lenient_problem(code: str, comment: str) -> str | None:
    """``_lenient_code_problem`` over both ways of dropping ``(...)`` comments."""
    stripped, paren_comments, paren_error = _strip_paren_comments(code)
    if paren_error:
        return None
    problem = _lenient_code_problem(stripped, paren_comments, comment)
    if problem or not paren_comments:
        return problem
    collapsed, collapsed_comments, _ = _strip_paren_comments(code, sep="")
    return _lenient_code_problem(collapsed, collapsed_comments, comment) if collapsed != stripped else None


def heater_problem(gcode):
    """Why ``gcode`` would set a heater past the limits, or None.

    ``gcode`` is one line. A line that could be a heater command (``M104``,
    ``M109``, ``M140``, ``M141``, ``M190``, ``M191``, found loosely: split
    digits, signs, zeros, dots, parentheses between the letters) is accepted
    only when it is exactly the plain form ``[N<n>] [T<n>] M104 S220 [T0] [N0]``
    with plain decimal numbers; anything else on such a line is refused,
    because firmware parsers read the odd forms differently. A temperature
    that is not a plain decimal (``S2e3``, ``S0x3E8``, ``S250T0``) is refused
    for the same reason. Text after the first ``;`` is a comment: it is only
    checked for over-limit numbers (``M104 S200 ; S999`` is refused), never for
    readability. Balanced ``(...)`` comments elsewhere are skipped; unmatched
    or nested parentheses are refused. Line breaks are refused: one command
    per call.
    """
    if not gcode.isascii():
        return "G-code must be plain ASCII."
    if _has_disallowed_control_chars(gcode):
        return "G-code must not contain control characters."
    if "\r" in gcode or "\n" in gcode:
        return "G-code must be a single line."
    code, _, comment = gcode.partition(";")
    stripped, paren_comments, paren_error = _strip_paren_comments(code)
    if paren_error:
        return paren_error
    heater: tuple[str, int, str] | None = None
    if _LOOSE_HEATER.search(code) is not None or (
        paren_comments
        and (
            _LOOSE_HEATER.search(stripped) is not None
            or _LOOSE_HEATER.search(_strip_paren_comments(code, sep="")[0]) is not None
        )
    ):
        problem: str | None
        if paren_comments:
            heater, problem = None, "A heater command must not contain parentheses; write it as M104 S220."
        else:
            heater, problem = _strict_heater_line(stripped)
        if problem:
            return _lenient_problem(code, comment) or problem
        if heater is None:
            # A message command (M117/M118) that mentions a heater code: the text is
            # not a command, but an over-limit temperature in it is still refused.
            return _lenient_problem(code, comment)
    return _comment_problem(comment, heater) if comment else None


# Firmware ends a line at LF, CR or CRLF. Files are read in bounded chunks so a
# member with no line breaks cannot pull gigabytes into memory.
_CHUNK = 1 << 20
MAX_LINE_BYTES = 1 << 20
_READ_ERRORS = ZIP_READ_ERRORS


class _LineTooLong(ValueError):
    pass


def _extract_paren_line_code(line_bytes: bytes) -> bytes | None:
    """Return the pre-semicolon code slice for a line containing ``(``, or None if non-heater.

    One pass over the ``;``, ``(`` and ``)`` bytes of the line. A ``;`` inside
    parentheses does not end the code (the firmware may read ``(;) M140 S999``
    as a comment followed by a command); unbalanced or nested parentheses hand
    the whole code part to ``heater_problem``, which refuses them.
    """
    if b"M" not in line_bytes and b"m" not in line_bytes:
        return None
    first_semi = line_bytes.find(b";")
    first_paren = line_bytes.find(b"(")
    if first_semi != -1 and first_semi < first_paren:
        if _HEATER_CODE.search(line_bytes, 0, first_semi) is None:
            return None
        return line_bytes[:first_semi]

    space_parts: list[bytes] = []
    empty_parts: list[bytes] = []
    pos = 0
    length = len(line_bytes)
    code_end = length
    open_at = -1
    for match in _PAREN_OR_SEMI.finditer(line_bytes):
        index = match.start()
        mark = match.group()
        if open_at < 0:
            if mark == b";":
                chunk = line_bytes[pos:index]
                space_parts.append(chunk)
                empty_parts.append(chunk)
                code_end = index
                pos = length
                break
            if mark == b")":
                semi = line_bytes.find(b";", pos)
                return line_bytes[: semi if semi != -1 else length]
            chunk = line_bytes[pos:index]
            space_parts.append(chunk)
            empty_parts.append(chunk)
            open_at = index
        elif mark == b"(":
            return line_bytes
        elif mark == b")":
            space_parts.append(b" ")
            pos = index + 1
            open_at = -1
    else:
        if open_at >= 0:
            return line_bytes
        chunk = line_bytes[pos:]
        space_parts.append(chunk)
        empty_parts.append(chunk)

    code_bytes = line_bytes[:code_end]
    if (
        _HEATER_CODE.search(code_bytes) is not None
        or _HEATER_CODE.search(b"".join(space_parts)) is not None
        or _HEATER_CODE.search(b"".join(empty_parts)) is not None
    ):
        return code_bytes
    return None


def _scan_lines(data, line_base):
    """Yield ``(line_number, code)`` for heater lines in LF-normalized ``data``; return new line_base."""
    if b"M" not in data and b"m" not in data:
        return line_base + data.count(b"\n")
    has_paren = b"(" in data
    scanner = _HEATER_OR_PAREN if has_paren else _HEATER_CODE
    line = line_base + 1
    prev = 0
    pos = 0
    length = len(data)
    while pos < length:
        match = scanner.search(data, pos)
        if match is None:
            break
        start = match.start()
        line_start = data.rfind(b"\n", 0, start) + 1
        line_end = data.find(b"\n", match.end())
        if line_end == -1:
            line_end = length
        pos = line_end + 1
        if has_paren and data.find(b"(", line_start, line_end) != -1:
            code_bytes = _extract_paren_line_code(data[line_start:line_end])
            if code_bytes is None:
                continue
        else:
            if data.find(b";", line_start, start) != -1:
                continue
            semi = data.find(b";", match.end(), line_end)
            code_bytes = data[line_start : semi if semi != -1 else line_end]
        line += data.count(b"\n", prev, line_start)
        prev = line_start
        if line == 1 and code_bytes.startswith(b"\xef\xbb\xbf"):
            code_bytes = code_bytes[3:]
        yield line, code_bytes.decode("utf-8", errors="replace").strip()
    return (line - 1) + data.count(b"\n", prev)


def _heater_codes(fh, *, max_bytes=None, member=""):
    """``(line number, code)`` for every line containing a heater M-code before ``;``.

    Comments in a sliced file are prose ("; set nozzle temperature"), not
    parameters; only the code before ";" reaches the firmware.
    """
    pending = b""
    line_base = 0
    total = 0
    while True:
        chunk = fh.read(_CHUNK)
        if not chunk:
            break
        if max_bytes is not None:
            total += len(chunk)
            if total > max_bytes:
                raise ZipSizeLimitError(
                    f"{member or 'G-code stream'} exceeded the {format_byte_limit(max_bytes)} size limit.",
                    member=member,
                    limit=max_bytes,
                )
        data = pending + chunk
        # Hold back a trailing CR: the LF that would make it CRLF may start the next chunk.
        held = b"\r" if data.endswith(b"\r") else b""
        body = data[:-1] if held else data
        if b"\r" in body:
            body = body.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
        last_nl = body.rfind(b"\n")
        if last_nl != -1:
            if last_nl == len(body) - 1:
                complete = body
                pending = held
            else:
                complete = body[: last_nl + 1]
                pending = body[last_nl + 1 :] + held
            line_base = yield from _scan_lines(complete, line_base)
        else:
            pending = body + held
        if len(pending) > MAX_LINE_BYTES:
            raise _LineTooLong(line_base + 1)
    if pending:
        if b"\r" in pending:
            pending = pending.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
        yield from _scan_lines(pending, line_base)


def _lines_problem(fh, member, *, max_bytes=None):
    try:
        for number, code in _heater_codes(fh, max_bytes=max_bytes, member=member):
            problem = heater_problem(code)
            if problem:
                return f"{member} line {number}: {problem}"
    except _LineTooLong as exc:
        return f"{member} line {exc.args[0]} is over {MAX_LINE_BYTES >> 20} MiB, too long to check"
    except ZipSizeLimitError as exc:
        return str(exc)
    return None


def _gcode_members(archive):
    # infolist, not namelist: a name can appear twice, and open(name) returns
    # only the last entry with it, so the first would never be read.
    return [info for info in archive.infolist() if info.filename.lower().endswith(".gcode")]


def inspect_gcode_stream(
    fh,
    member: str,
    peaks: dict[str, float],
    *,
    max_bytes: int | None = None,
    drain_on_line_too_long: bool = False,
) -> tuple[str | None, bool]:
    """Scan one G-code stream once for the first heater problem and peak targets.

    Returns ``(problem, peaks_readable)``. Updates ``peaks`` in place with any
    nozzle/bed targets seen. Raises ``ZipSizeLimitError`` or ``_READ_ERRORS``
    to callers that need to distinguish archive budget or CRC failures.
    """
    problem: str | None = None
    peaks_readable = True
    try:
        for number, code in _heater_codes(fh, max_bytes=max_bytes, member=member):
            if problem is None:
                found = heater_problem(code)
                if found:
                    problem = f"{member} line {number}: {found}"
            if peaks_readable:
                try:
                    for label, value in _targets(code):
                        if label == "chamber":  # confirmation screens show nozzle and bed only
                            continue
                        peaks[label] = max(value, peaks.get(label, value))
                except ValueError:
                    peaks_readable = False
    except _LineTooLong as exc:
        if problem is None:
            problem = f"{member} line {exc.args[0]} is over {MAX_LINE_BYTES >> 20} MiB, too long to check"
        peaks_readable = False
        if drain_on_line_too_long:
            while fh.read(_CHUNK):
                pass
    return problem, peaks_readable


def inspect_archive_heaters(archive: zipfile.ZipFile) -> HeaterSummary:
    """Inspect every ``.gcode`` entry in an open 3MF once for safety and peak targets."""
    budget = ZipBudget(MAX_GCODE_ARCHIVE_BYTES)
    problem: str | None = None
    peaks: dict[str, float] = {}
    peaks_readable = True
    for info in _gcode_members(archive):
        try:
            with open_bounded_member(archive, info, MAX_GCODE_MEMBER_BYTES, budget=budget) as fh:
                member_problem, member_readable = inspect_gcode_stream(fh, info.filename, peaks)
        except ZipSizeLimitError as exc:
            if problem is None:
                problem = str(exc)
            peaks_readable = False
            break
        except _READ_ERRORS as exc:
            if problem is None:
                problem = f"could not read {info.filename} to check its temperatures ({type(exc).__name__})"
            peaks_readable = False
            continue
        if problem is None and member_problem is not None:
            problem = member_problem
        if not member_readable:
            peaks_readable = False
    return HeaterSummary(
        problem=problem,
        peak_nozzle_c=peaks.get("nozzle") if peaks_readable else None,
        peak_bed_c=peaks.get("bed") if peaks_readable else None,
        peaks_readable=peaks_readable,
    )


def archive_heater_problem(archive: zipfile.ZipFile, *, budget: ZipBudget | None = None) -> str | None:
    """Why any ``.gcode`` entry in an already-open 3MF ``ZipFile`` breaks the limits, or None.

    ``budget`` is the decompressed-byte budget to draw from; a fresh one when
    omitted. A 3MF read out of another archive passes the outer archive's.
    """
    budget = budget if budget is not None else ZipBudget(MAX_GCODE_ARCHIVE_BYTES)
    for info in _gcode_members(archive):
        try:
            with open_bounded_member(archive, info, MAX_GCODE_MEMBER_BYTES, budget=budget) as fh:
                problem = _lines_problem(fh, info.filename)
        except ZipSizeLimitError as exc:
            return str(exc)
        except _READ_ERRORS as exc:
            return f"could not read {info.filename} to check its temperatures ({type(exc).__name__})"
        if problem:
            return problem
    return None


def _archive_problem(source, *, budget=None):
    try:
        archive = zipfile.ZipFile(source)
    except _READ_ERRORS as exc:
        return f"could not open it as a 3MF to check its temperatures ({type(exc).__name__})"
    with archive:
        return archive_heater_problem(archive, budget=budget)


def file_heater_problem(path):
    """Why the G-code in ``path`` (a .gcode file or a sliced 3MF) breaks the limits, or None.

    Every ``.gcode`` entry of a 3MF is checked, not only the plate about to be
    printed: the plate can be chosen later, and a file on the printer can be
    started from its own screen. Anything that cannot be read is refused, since
    it cannot be checked.
    """
    name = str(path).lower()
    if name.endswith(".gcode"):
        try:
            with open(path, "rb") as fh:
                return _lines_problem(fh, _basename(path), max_bytes=MAX_GCODE_MEMBER_BYTES)
        except OSError as exc:
            return f"could not read it to check its temperatures ({type(exc).__name__})"
    if name.endswith(".3mf"):
        return _archive_problem(path)
    return None


def zip_member_heater_problem(archive_path, info):
    """``file_heater_problem`` for the ZIP entry ``info`` without extracting it (job --dry-run)."""
    name = info.filename.lower()
    if not name.endswith((".gcode", ".3mf")):
        return None
    try:
        with zipfile.ZipFile(archive_path) as outer:
            if name.endswith(".gcode"):
                with open_bounded_member(outer, info, MAX_GCODE_MEMBER_BYTES) as fh:
                    return _lines_problem(fh, _basename(info.filename))
            # One budget for the nested package and the G-code inside it, so a
            # 3MF inside a ZIP cannot make the check hold more than the archive limit.
            budget = ZipBudget(MAX_GCODE_ARCHIVE_BYTES)
            data = read_bounded_member(outer, info, MAX_GCODE_MEMBER_BYTES, budget=budget)
        return _archive_problem(io.BytesIO(data), budget=budget)
    except ZipSizeLimitError as exc:
        return str(exc)
    except _READ_ERRORS as exc:
        return f"could not read {info.filename} to check its temperatures ({type(exc).__name__})"


def _targets_in(stripped):
    heater = None
    for match in _WORD.finditer(stripped):
        letter, value = match.group(1).upper(), match.group(2)
        if letter in ("G", "M"):
            if _PLAIN_TEMPERATURE.fullmatch(value):
                heater = _heater_for(value) if letter == "M" else None
        elif heater is not None and letter in heater[2] and _PLAIN_TEMPERATURE.fullmatch(value):
            yield heater[0], float(value)


def _targets(code):
    stripped, paren_comments, paren_error = _strip_paren_comments(code)
    if paren_error:
        raise ValueError(paren_error)
    yield from _targets_in(stripped)
    if paren_comments:
        collapsed, _, _ = _strip_paren_comments(code, sep="")
        if collapsed != stripped:
            yield from _targets_in(collapsed)


def _peaks_in(fh, peaks, *, max_bytes=None, member=""):
    for _number, code in _heater_codes(fh, max_bytes=max_bytes, member=member):
        for label, value in _targets(code):
            if label == "chamber":  # confirmation screens show nozzle and bed only
                continue
            peaks[label] = max(value, peaks.get(label, value))


def peak_heater_targets(path):
    """The highest nozzle and bed targets ``path``'s G-code sets: ``{"nozzle": 220.0, ...}``.

    For a confirmation screen, so the person approving a print sees what the
    file will actually heat to. ``{}`` when nothing is set; None when the
    G-code cannot be read.
    """
    peaks: dict[str, float] = {}
    name = str(path).lower()
    try:
        if name.endswith(".gcode"):
            with open(path, "rb") as fh:
                _peaks_in(fh, peaks, max_bytes=MAX_GCODE_MEMBER_BYTES, member=_basename(path))
        elif name.endswith(".3mf"):
            budget = ZipBudget(MAX_GCODE_ARCHIVE_BYTES)
            with zipfile.ZipFile(path) as archive:
                for info in _gcode_members(archive):
                    with open_bounded_member(archive, info, MAX_GCODE_MEMBER_BYTES, budget=budget) as fh:
                        _peaks_in(fh, peaks)
    except _READ_ERRORS:
        return None
    except ValueError:
        return None
    return peaks


def _basename(path):
    return str(path).replace("\\", "/").rsplit("/", 1)[-1]
