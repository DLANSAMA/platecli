"""Filesystem/path helpers shared by the CLI and domain modules.

These were extracted from ``bambu_cli.cli`` so domain code no longer has to
reach back into the CLI entrypoint for path expansion and display compaction
(roadmap B.4). They contain no argument parsing and never terminate the
process; domain callers that need to fail do so via ``BambuError`` / ``abort``.
"""

import os

__all__ = [
    "expand_path",
    "display_path",
    "json_path",
    "path_for_message",
    "exception_for_message",
]


def expand_path(path):
    """Expand user and environment variables in local filesystem paths.

    A path that names a file or directory that really exists, written exactly as
    given, is used as it is. A file called ``$x.stl`` is therefore usable even when
    a variable ``x`` happens to be set; ``$HOME/models`` still expands because no
    entry is literally called ``$HOME``.
    """
    if path is None:
        return None
    expanded_user = os.path.expanduser(str(path))
    if ("$" in expanded_user or "%" in expanded_user) and os.path.lexists(expanded_user):
        return expanded_user
    return os.path.expandvars(expanded_user)


_HOME_DIR = os.path.expanduser("~")
_INITIAL_HOME_DIR = _HOME_DIR
_NORM_HOME_DIR = None
_NORM_HOME_DIR_SOURCE = None


def _current_home_dir():
    if _HOME_DIR != _INITIAL_HOME_DIR:
        return _HOME_DIR
    return os.path.expanduser("~")


def _get_norm_home_dir():
    global _NORM_HOME_DIR, _NORM_HOME_DIR_SOURCE
    home_dir = _current_home_dir()
    if _NORM_HOME_DIR is None or home_dir != _NORM_HOME_DIR_SOURCE:
        try:
            _NORM_HOME_DIR = os.path.normcase(os.path.abspath(home_dir))
        except (TypeError, ValueError, OSError):
            _NORM_HOME_DIR = home_dir
        _NORM_HOME_DIR_SOURCE = home_dir
    return _NORM_HOME_DIR


def display_path(path):
    """Return a user-facing path with the current home directory compacted."""
    if path is None:
        return None
    text = str(path)

    # Only expand ~, never env vars, so untrusted filenames with $VAR stay literal.
    expanded = os.path.expanduser(text)
    if not os.path.isabs(expanded):
        return text

    home_dir = _current_home_dir()
    norm_home = _get_norm_home_dir()
    try:
        norm_expanded = os.path.normcase(os.path.abspath(expanded))
    except (TypeError, ValueError, OSError):
        return text

    if norm_expanded == norm_home:
        return "~"
    prefix = norm_home + os.sep
    if norm_expanded.startswith(prefix):
        try:
            return "~" + os.sep + os.path.relpath(expanded, home_dir)
        except ValueError:
            return text
    return text


def json_path(path):
    """Return a local path with separators normalized to ``/`` for JSON output.

    Agent-facing JSON path fields are emitted with forward slashes on every
    platform, matching the convention ``path_for_message`` already uses for
    human-facing text. Without this, a single Windows envelope mixes ``\\`` in
    the typed path fields with the ``/`` that messages, remote printer paths,
    and archive entries use — so a consumer cannot compare or join the two
    without knowing which field came from where.

    Home-directory compaction is NOT applied here; callers pass a value that
    has already been through the JSON ``~`` compaction, which is a documented
    privacy guarantee (see AGENTS.md). ``expand_path`` reverses it.
    """
    if path is None or os.sep == "/":
        return path
    return str(path).replace(os.sep, "/")


def path_for_message(path):
    """Return a local path suitable for human and agent-facing messages."""
    display = display_path(path)
    if display is None or os.sep == "/":
        return display
    return display.replace(os.sep, "/")


def exception_for_message(exc):
    """Return exception text with local filesystem paths compacted for output."""
    message = str(exc)
    for attr in ("filename", "filename2"):
        path = getattr(exc, attr, None)
        if path is not None:
            shown = path_for_message(path)
            # OSError prints the path as a repr, which doubles Windows backslashes.
            for spelled in (repr(str(path))[1:-1], str(path)):
                message = message.replace(spelled, shown)
    return message
