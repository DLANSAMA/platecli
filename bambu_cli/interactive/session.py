"""The ``plate go`` interactive guided-print wizard.

A new front-end over existing machinery, not new machinery. The wizard collects
answers through the injectable ``prompts`` layer, builds the same
``argparse.Namespace`` the ``job`` command uses, and drives the existing
download/slice/print pipeline via ``cmd_download`` / ``cmd_slice`` / ``cmd_job``.

Design:

* Linear state machine, steps 0-7, each a small function over a plain
  ``WizardState`` dataclass so steps are unit-testable without a TTY.
* Prompts are injected (``GoDeps.prompts``) so tests script answers.
* Pipeline collaborators are injected (``GoDeps.steps``) mirroring ``JobSteps``.
* Domain code never terminates the process — terminal conditions raise
  ``BambuError`` via ``abort`` (or the cancellation path, which ``cli.main``
  turns into exit 5).

Everything a second front-end also needs (source validation, AMS detection, the
prepare pipeline, the job-namespace builder, workdir hygiene) lives in
``bambu_cli.interactive.core`` and is re-exported here under the module-private
names this module has always used, so both front-ends share one implementation
(plan §4.2). This module keeps only the wizard's own prompt choreography.
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass, field
from typing import Any

from bambu_cli.catalog import format_catalog_entry as _format_catalog_entry
from bambu_cli.constants import (
    DEFAULT_ORIENT_MODE,
    EXIT_COMMAND_ERROR,
    EXIT_CONFIG_ERROR,
    EXIT_FILE_ERROR,
    EXIT_PRINTER_ERROR,
)
from bambu_cli.errors import BambuError, CommandUnconfirmed, abort
from bambu_cli.interactive.core import MATERIAL_CHOICES as _MATERIAL_CHOICES
from bambu_cli.interactive.core import MATERIAL_GUIDANCE as _MATERIAL_GUIDANCE
from bambu_cli.interactive.core import QUALITY_CHOICES as _QUALITY_CHOICES
from bambu_cli.interactive.core import QUALITY_GUIDANCE as _QUALITY_GUIDANCE
from bambu_cli.interactive.core import SUPPORTED_SOURCE_EXTS as _SUPPORTED_SOURCE_EXTS  # noqa: F401
from bambu_cli.interactive.core import GoSteps as GoSteps
from bambu_cli.interactive.core import WizardState as WizardState
from bambu_cli.interactive.core import active_printer_capabilities as _active_printer_capabilities
from bambu_cli.interactive.core import ams_change_problem as _ams_change_problem
from bambu_cli.interactive.core import build_job_namespace as _build_job_namespace
from bambu_cli.interactive.core import cleanup_workdir as _cleanup_workdir
from bambu_cli.interactive.core import decline_message as _decline_message
from bambu_cli.interactive.core import detect_ams_inventory as _detect_ams_inventory
from bambu_cli.interactive.core import detect_ams_material as _detect_ams_material  # noqa: F401
from bambu_cli.interactive.core import inspect_source_files as _inspect_source_files
from bambu_cli.interactive.core import make_workdir as _make_workdir
from bambu_cli.interactive.core import match_material_preset as _match_material_preset
from bambu_cli.interactive.core import model_site_for_source as _model_site_for_source
from bambu_cli.interactive.core import open_page_in_browser as _open_page_in_browser
from bambu_cli.interactive.core import preserve_printable as _preserve_printable  # noqa: F401
from bambu_cli.interactive.core import preview_rows as _preview_rows
from bambu_cli.interactive.core import read_loaded_ams_material as _read_loaded_ams_material  # noqa: F401
from bambu_cli.interactive.core import run_prepare_pipeline as _run_prepare_pipeline
from bambu_cli.interactive.core import slicer_preflight_problem as _slicer_preflight_problem
from bambu_cli.interactive.core import source_requires_slicing as _source_requires_slicing
from bambu_cli.interactive.core import under_workdir as _under_workdir
from bambu_cli.interactive.core import validate_source as _validate_source
from bambu_cli.interactive.prompts import Prompts, is_cancelled
from bambu_cli.mesh import MAX_FACES, OrientRequest
from bambu_cli.model_sites import manual_download_prompt
from bambu_cli.textsafe import display_safe

__all__ = [
    "GoDeps",
    "GoSteps",
    "WizardState",
    "cmd_go",
]

_NON_TTY_MESSAGE = (
    "plate go is interactive and needs a terminal. Scripts and agents: use 'plate job <url> --json'"
    " (it downloads, slices, and uploads; add --confirm only to start the print),"
    " or 'plate --sim status' to try things with a fake printer."
)
_MAX_URL_ATTEMPTS = 3


class _WizardCancelled(Exception):
    """Raised internally when the user aborts a prompt; converted to exit 5."""


class _GoDone(Exception):
    """Raised to end the wizard cleanly (exit 0) — e.g. the user declined."""

    def __init__(self, code: int = 0) -> None:
        super().__init__()
        self.code = code


@dataclass
class GoDeps:
    """Everything the wizard needs, injectable for tests."""

    prompts: Any = None
    steps: GoSteps = field(default_factory=GoSteps)

    def get_prompts(self) -> Any:
        if self.prompts is not None:
            return self.prompts
        return Prompts()

    def get_steps(self) -> GoSteps:
        return self.steps


def _check(value: Any) -> Any:
    """Return the answer, or raise _WizardCancelled if the prompt was aborted."""
    if is_cancelled(value):
        raise _WizardCancelled()
    return value


# ---------------------------------------------------------------------------
# Step 0 — preflight
# ---------------------------------------------------------------------------


def _step_preflight(args: argparse.Namespace, deps: GoDeps) -> None:
    """Verify printer config before collecting answers (slicer is checked only when slicing)."""
    from bambu_cli.config import has_unresolved_multi_printer, load_config
    from bambu_cli.context import current_raw_config, current_settings

    prompts = deps.get_prompts()
    simulation = bool(getattr(args, "sim", False))

    settings = current_settings()
    if settings.printer_ip == "0.0.0.0" and not simulation:
        if has_unresolved_multi_printer(current_raw_config()):
            return
        prompts.print("No printer configured yet — let's set one up.")
        answer = _check(prompts.confirm("Run setup now?", default=True))
        if answer:
            deps.get_steps().get_setup()(args)
            load_config(exit_on_fail=False)
            settings = current_settings()
            # Re-check rather than trusting cmd_setup to have aborted on failure:
            # if setup returned without configuring an IP, stop here with a clear
            # message instead of proceeding into the pipeline with the sentinel.
            if settings.printer_ip == "0.0.0.0":
                abort(
                    "Setup did not configure a printer. Run 'plate setup', then 'plate go'.",
                    exit_code=EXIT_CONFIG_ERROR,
                    failed_step="config",
                )
        else:
            abort(
                "Run 'plate setup' when ready, then 'plate go'.",
                exit_code=EXIT_CONFIG_ERROR,
                failed_step="config",
            )


def _check_local_source_slicer(state: WizardState) -> None:
    """Fail fast after source selection when a local sliceable file lacks OrcaSlicer.

    URLs and .zip archives may hold pre-sliced files, so they are checked in
    ``slice_fetched_model`` once downloaded/extracted.
    """
    from bambu_cli.config import has_unresolved_multi_printer
    from bambu_cli.constants import ARCHIVE_DOWNLOAD_EXTENSIONS
    from bambu_cli.context import current_printer_name, current_raw_config, current_settings
    from bambu_cli.download import _is_http_url
    from bambu_cli.download.naming import _file_extension
    from bambu_cli.job.predict import _path_would_slice
    from bambu_cli.paths import expand_path

    if current_printer_name() is None and has_unresolved_multi_printer(current_raw_config()):
        return

    source = state.source
    if not source or _is_http_url(source):
        return
    local_path = expand_path(source)
    ext = _file_extension(local_path)
    if ext in ARCHIVE_DOWNLOAD_EXTENSIONS:
        return
    if _path_would_slice(local_path, ext):
        problem = _slicer_preflight_problem(current_settings())
        if problem:
            abort(problem, exit_code=EXIT_CONFIG_ERROR, failed_step="config")


# ---------------------------------------------------------------------------
# Step 1 — source
# ---------------------------------------------------------------------------


def _hand_off_to_browser(deps: GoDeps, site: Any, raw: str) -> str:
    """A model-site link is never downloaded: offer the page, then ask for the downloaded file's path."""
    from bambu_cli.download import _normalize_url_input

    prompts = deps.get_prompts()
    prompts.print(display_safe(manual_download_prompt(site)))
    opened = _check(prompts.confirm(f"Open the {site.name} page in your browser?", default=True))
    if opened and not _open_page_in_browser(deps.get_steps(), _normalize_url_input(raw.strip())):
        prompts.print("Could not open a browser. Open the page yourself.")
    return str(_check(prompts.text("Path of the downloaded file")))


def _step_source(args: argparse.Namespace, deps: GoDeps, state: WizardState) -> None:
    prompts = deps.get_prompts()
    positional = getattr(args, "source", None)

    for attempt in range(_MAX_URL_ATTEMPTS):
        if positional is not None:
            raw: Any = positional
            positional = None  # only use the positional once; re-prompt on failure
        else:
            raw = _check(prompts.text("Paste a direct STL/3MF/ZIP link or a local file path"))
        site = _model_site_for_source(str(raw))
        if site is not None:
            raw = _hand_off_to_browser(deps, site, str(raw))
        source, error = _validate_source(str(raw))
        if source is not None:
            state.source = source
            return
        prompts.print(display_safe(error) or "Invalid source.")
        if attempt < _MAX_URL_ATTEMPTS - 1:
            prompts.print(f"Try again ({_MAX_URL_ATTEMPTS - attempt - 1} attempts left).")

    abort(
        f"Could not get a usable model source after {_MAX_URL_ATTEMPTS} attempts.",
        exit_code=EXIT_FILE_ERROR,
        failed_step="validate",
    )


def _step_select_file(args: argparse.Namespace, deps: GoDeps, state: WizardState) -> None:
    """Prompt the user to pick one file when the source contains multiple supported files."""
    assert state.source is not None  # set by _step_source  # noqa: S101
    catalog = _inspect_source_files(deps.get_steps(), state.source)
    if catalog is None or len(catalog.entries) <= 1:
        return

    prompts = deps.get_prompts()
    prompts.print(f"Found {len(catalog.entries)} supported files:")
    for entry in catalog.entries:
        prompts.print(f"  {entry.index}. {display_safe(_format_catalog_entry(entry))}")
    default_entry = catalog.default_entry or catalog.entries[0]
    choices = [str(entry.index) for entry in catalog.entries]
    answer = _check(prompts.choice("Select a file", choices, default=str(default_entry.index)))
    chosen = catalog.select(str(answer))
    state.selected_file = chosen.selector_value()


# ---------------------------------------------------------------------------
# Step 2 — printer
# ---------------------------------------------------------------------------


def _step_printer(args: argparse.Namespace, deps: GoDeps, state: WizardState) -> None:
    from bambu_cli.config import MODEL_MAPPING, apply_config, is_multi_printer_config
    from bambu_cli.context import current_printer_name, current_raw_config, current_settings

    prompts = deps.get_prompts()
    raw_cfg = current_raw_config()
    printers = raw_cfg.get("printers") if is_multi_printer_config(raw_cfg) else None

    if isinstance(printers, dict) and len(printers) > 1:
        profile_names = [name for name, entry in printers.items() if isinstance(entry, dict)]
        if len(profile_names) > 1:
            current_active = current_printer_name()
            default_choice = current_active if current_active in profile_names else None
            if default_choice is None:
                raw_default = raw_cfg.get("default_printer")
                default_choice = (
                    raw_default if isinstance(raw_default, str) and raw_default in profile_names else profile_names[0]
                )
            prompts.print("Configured printers:")
            for name in profile_names:
                entry = printers[name]
                raw_model = str(entry.get("model", entry.get("printer_model")) or "").strip()
                model_info = MODEL_MAPPING.get(raw_model.upper(), {})
                full_name = model_info.get("full_name", raw_model or "model not set")
                ip = entry.get("printer_ip", "0.0.0.0")
                nozzle = entry.get("nozzle", entry.get("nozzle_size", "0.4"))
                tag = "  (active)" if name == current_active else ""
                prompts.print(f"  {name} — {full_name} at {ip} ({nozzle}mm nozzle){tag}")
            chosen = str(_check(prompts.choice("Printer", profile_names, default=default_choice)))
            if chosen != current_active:
                apply_config(raw_cfg, printer_name=chosen)
                _check_local_source_slicer(state)
            args.printer = chosen
            return

    settings = current_settings()
    model_info = MODEL_MAPPING.get(settings.printer_model, {})
    full_name = model_info.get("full_name", settings.printer_model or "model not set")
    prompts.print(f"Printer: {full_name} at {settings.printer_ip} ({settings.nozzle_size}mm nozzle)")
    answer = _check(prompts.confirm("Print on this printer?", default=True))
    if not answer:
        prompts.print("No problem — run 'plate setup' to configure a different printer.")
        raise _GoDone(0)


# ---------------------------------------------------------------------------
# Step 3 — material
# ---------------------------------------------------------------------------


def _prompt_material_preset(prompts: Any, *, default: str = "PLA", detected: str | None = None) -> str:
    for name in _MATERIAL_CHOICES:
        note = "  (detected in AMS)" if name == detected else ""
        prompts.print(f"  {name} — {_MATERIAL_GUIDANCE[name]}{note}")
    return str(_check(prompts.choice("Material", _MATERIAL_CHOICES, default=default)))


def _step_material(args: argparse.Namespace, deps: GoDeps, state: WizardState) -> None:
    prompts = deps.get_prompts()
    detector = deps.get_steps().get_ams_material()

    inventory = _detect_ams_inventory(detector, args)
    state.detected_ams_material = inventory.detected_material
    state.detected_ams_slot = inventory.detected_slot

    if inventory.trays:
        for tray in inventory.trays:
            details = [display_safe(tray.material_type)]
            if tray.color:
                details.append(f"#{display_safe(tray.color)}")
            if tray.remain is not None:
                details.append(f"{tray.remain}%")
            tag = "  (active)" if tray.active else ""
            prompts.print(f"  {tray.label} — {', '.join(details)}{tag}")
        prompts.print("  external — External spool")

        choices = [tray.label for tray in inventory.trays] + ["external"]
        active_tray = next((tray for tray in inventory.trays if tray.active), None)
        default_feed = active_tray.label if active_tray is not None else "external"
        feed = str(_check(prompts.choice("Filament source", choices, default=default_feed)))

        by_label = {tray.label: tray for tray in inventory.trays}
        if feed in by_label:
            chosen = by_label[feed]
            state.selected_ams_slot = chosen.slot
            state.selected_ams_material = chosen.material_type
            state.selected_external_spool = False
            if chosen.preset is not None:
                state.material = chosen.preset
                return
            state.material = _prompt_material_preset(prompts, default="PLA")
            return
        if feed == "external":
            state.selected_ams_slot = None
            state.selected_ams_material = None
            state.selected_external_spool = True
            state.material = _prompt_material_preset(prompts, default="PLA")
            return
        if feed in _MATERIAL_CHOICES:
            state.material = feed
            return

    detected = inventory.detected_material
    default = detected if detected is not None else "PLA"
    state.material = _prompt_material_preset(prompts, default=default, detected=detected)


# ---------------------------------------------------------------------------
# Step 4 — quality
# ---------------------------------------------------------------------------


def _prompt_quality(prompts: Any, *, default: str) -> str:
    for name in _QUALITY_CHOICES:
        prompts.print(f"  {name} — {_QUALITY_GUIDANCE[name]}")
    return str(_check(prompts.choice("Quality", _QUALITY_CHOICES, default=default)))


def _step_quality(args: argparse.Namespace, deps: GoDeps, state: WizardState) -> None:
    prompts = deps.get_prompts()
    state.quality = _prompt_quality(prompts, default="standard")


# ---------------------------------------------------------------------------
# Step 5 — supports
# ---------------------------------------------------------------------------


def _prompt_supports(prompts: Any, *, default: bool) -> bool:
    return bool(_check(prompts.confirm("Does the model have big overhangs that need supports?", default=default)))


def _step_supports(args: argparse.Namespace, deps: GoDeps, state: WizardState) -> None:
    prompts = deps.get_prompts()
    state.supports = _prompt_supports(prompts, default=False)


# ---------------------------------------------------------------------------
# Step 6 — prepare (download + slice) + preview
# ---------------------------------------------------------------------------


def _step_prepare(args: argparse.Namespace, deps: GoDeps, state: WizardState) -> None:
    prompts = deps.get_prompts()
    steps = deps.get_steps()

    if state.workdir is None:
        state.workdir = _make_workdir()

    if state.model_path is None:
        if _active_printer_capabilities().can_slice:
            prompts.print("Downloading and slicing — this can take a minute or two...")
        else:
            prompts.print("Preparing pre-sliced file...")
    else:
        prompts.print("Re-slicing — this can take a minute or two...")

    model_path = _run_prepare_pipeline(steps, state, state.workdir, model_path=state.model_path)
    state.model_path = model_path

    _render_preview(prompts, state, model_path)


def _render_preview(prompts: Any, state: WizardState, model_path: str) -> None:
    prompts.print("")
    rows = _preview_rows(state, model_path)
    width = max(len(label) for label, _ in rows) + 2
    for label, value in rows:
        prompts.print(f"{label:<{width}}{value}")
    prompts.print("")


# ---------------------------------------------------------------------------
# Step 7 — confirm and print
# ---------------------------------------------------------------------------


def _kept_note(state: WizardState) -> str:
    return _decline_message(state).replace("Nothing sent. ", "", 1).replace("Nothing sent.", "")


def _run_print(args: argparse.Namespace, deps: GoDeps, state: WizardState, *, confirm: bool) -> None:
    """Drive cmd_job on the sliced/printer-ready file (upload, optionally print)."""
    if confirm:
        try:
            problem = _ams_change_problem(deps.get_steps().get_ams_material(), args, state)
        except BambuError:
            # Developer Mode is off (already logged): nothing was sent, so keep the slice just
            # as a declined or failed job does (cleanup would delete it).
            note = _kept_note(state).strip()
            if note:
                deps.get_prompts().print(note)
            raise
        if problem is not None:
            deps.get_prompts().print(f"{problem} {_kept_note(state)}".strip())
            abort(problem, exit_code=EXIT_PRINTER_ERROR, failed_step="ams", logged=True)
    job_ns = _build_job_namespace(state, args, confirm=confirm)
    try:
        deps.get_steps().get_job()(job_ns)
    except CommandUnconfirmed:
        # The start went out and was not answered: "failed" would invite a second start.
        deps.get_prompts().print(
            "The print start was sent but the printer did not confirm it. It may be printing: "
            f"check the printer before starting again. {_kept_note(state)}".strip()
        )
        raise
    except BambuError:
        # The slice succeeded; losing it to a flaky upload would waste the
        # minutes it took, so keep it exactly as a decline does.
        deps.get_prompts().print(f"Upload or print failed. {_kept_note(state)}".strip())
        raise


_EDIT_SETTING_CHOICES = ["material", "quality", "supports", "orientation", "done"]
_ORIENTATION_CHOICES = ["auto", "keep", "face"]


def _preview_menu_choices(state: WizardState, *, can_start_print: bool = True) -> list[str]:
    choices = ["print", "upload"] if can_start_print else ["upload"]
    if state.sliced:
        choices.append("edit")
    if state.printable_path and _under_workdir(state.printable_path, state.workdir):
        choices.append("save")
    choices.append("cancel")
    return choices


def _orientation_key(req: Any) -> tuple[Any, ...]:
    if req is None:
        return (DEFAULT_ORIENT_MODE, None, ())
    return (req.mode, req.face, tuple(req.rotations))


def _edit_settings_key(state: WizardState) -> tuple[Any, ...]:
    return (state.material, state.quality, bool(state.supports), _orientation_key(state.orientation))


def _current_orientation_choice(req: Any) -> str:
    if req is None:
        return DEFAULT_ORIENT_MODE
    if req.face is not None:
        return "face"
    if req.mode == "keep":
        return "keep"
    return "auto"


def _prompt_face_number(prompts: Any, current: int | None) -> int:
    default = str(current) if current is not None else "1"
    while True:
        raw = str(_check(prompts.text(f"Face number (1-{MAX_FACES})", default=default))).strip()
        try:
            face = int(raw)
        except ValueError:
            face = 0
        if 1 <= face <= MAX_FACES:
            return face
        prompts.print(f"Enter a whole number between 1 and {MAX_FACES}.")


def _prompt_orientation(prompts: Any, state: WizardState) -> OrientRequest:
    current = _current_orientation_choice(state.orientation)
    chosen = str(_check(prompts.choice("Orientation", _ORIENTATION_CHOICES, default=current)))
    if chosen == "face":
        current_face = state.orientation.face if state.orientation is not None else None
        face = _prompt_face_number(prompts, current_face)
        return OrientRequest(mode=DEFAULT_ORIENT_MODE, face=face)
    return OrientRequest(mode=chosen)


def _step_edit_settings(deps: GoDeps, state: WizardState) -> bool:
    """Edit slice settings in place; return True if any setting changed."""
    prompts = deps.get_prompts()
    before = _edit_settings_key(state)

    while True:
        setting = str(_check(prompts.choice("Edit setting", _EDIT_SETTING_CHOICES, default="done")))
        if setting == "done":
            return _edit_settings_key(state) != before
        if setting == "material":
            chosen = _prompt_material_preset(prompts, default=state.material, detected=state.detected_ams_material)
            if chosen != state.material:
                state.material = chosen
                if (
                    state.selected_ams_slot is not None
                    and state.selected_ams_material is not None
                    and _match_material_preset(state.selected_ams_material) not in (None, chosen)
                ):
                    state.selected_ams_slot = None
                    state.selected_ams_material = None
        elif setting == "quality":
            state.quality = _prompt_quality(prompts, default=state.quality)
        elif setting == "supports":
            state.supports = _prompt_supports(prompts, default=state.supports)
        else:
            state.orientation = _prompt_orientation(prompts, state)


def _step_confirm_print(args: argparse.Namespace, deps: GoDeps, state: WizardState) -> None:
    prompts = deps.get_prompts()
    capabilities = _active_printer_capabilities()
    if not capabilities.can_start_print and capabilities.print_start_refusal:
        prompts.print(capabilities.print_start_refusal)

    while True:
        choices = _preview_menu_choices(state, can_start_print=capabilities.can_start_print)
        action = str(_check(prompts.choice("Next action", choices, default="cancel")))
        if action == "print" and capabilities.can_start_print:
            _run_print(args, deps, state, confirm=True)
            prompts.print("Printing. Watch it live: plate status --monitor")
            raise _GoDone(0)

        if action == "upload":
            _run_print(args, deps, state, confirm=False)
            if not capabilities.can_start_print:
                prompts.print("Uploaded, not started. Start the print on the printer's screen.")
            raise _GoDone(0)

        if action == "edit":
            if _step_edit_settings(deps, state):
                _step_prepare(args, deps, state)
            continue

        if action == "save":
            # Preserve the printable file outside the temp workdir so the
            # path we print survives cleanup.
            prompts.print(_decline_message(state))
            raise _GoDone(0)

        prompts.print("Nothing sent.")
        raise _GoDone(0)


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def _run_go(args: argparse.Namespace, deps: GoDeps) -> None:
    from bambu_cli.slicer.orientation import explicit_request

    state = WizardState()
    try:
        # --orient/--face/--rotate, as for slice; None slices the default pose.
        # A contradiction (--face with --orient) fails before the first prompt.
        state.orientation = explicit_request(args)
        _step_preflight(args, deps)
        _step_source(args, deps, state)
        _check_local_source_slicer(state)
        _step_select_file(args, deps, state)
        _step_printer(args, deps, state)
        capabilities = _active_printer_capabilities()
        if not capabilities.can_slice:
            if _source_requires_slicing(state.source):
                abort(
                    capabilities.slice_refusal or "Slicing is not supported for this printer model.",
                    exit_code=EXIT_CONFIG_ERROR,
                    failed_step="config",
                )
            deps.get_prompts().print(
                f"Upload-only mode: {capabilities.slice_refusal} Skipping material, quality, and support prompts."
            )
        else:
            _step_material(args, deps, state)
            _step_quality(args, deps, state)
            _step_supports(args, deps, state)
        _step_prepare(args, deps, state)
        _step_confirm_print(args, deps, state)
    except _GoDone:
        # Clean, intentional early exit (decline / done). Exit 0.
        return
    finally:
        _cleanup_workdir(state)


def cmd_go(args: argparse.Namespace, deps: GoDeps | None = None) -> None:
    """Guided print: URL or file in, plastic out — OrcaSlicer runs underneath, no flags to learn.

    ``deps`` is injectable for tests; production callers pass nothing and get the
    real prompt layer + pipeline collaborators.
    """
    if deps is None:
        deps = GoDeps()

    json_mode = bool(getattr(args, "json", False))
    if json_mode:
        # Interactive mode has no machine contract; agents already have `job`.
        abort(_NON_TTY_MESSAGE, exit_code=EXIT_COMMAND_ERROR, failed_step="parse", command="go")

    if not sys.stdin.isatty():
        abort(_NON_TTY_MESSAGE, exit_code=EXIT_COMMAND_ERROR, failed_step="parse")

    try:
        _run_go(args, deps)
    except _WizardCancelled:
        # Matches cli.main's Ctrl-C behavior: message + EXIT_COMMAND_ERROR.
        print("\nOperation cancelled by user.", file=sys.stderr)
        abort("", exit_code=EXIT_COMMAND_ERROR, failed_step="cancelled")
