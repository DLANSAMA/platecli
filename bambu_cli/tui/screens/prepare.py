"""Prepare flow: source → material/quality/supports presets → slice → preview.

The view layer here holds no domain logic (plan §4.1): the source string is
validated by ``interactive.core.validate_source``, the AMS default comes from
``interactive.core.detect_ams_material``, the download/extract/slice sequence is
the wizard's own ``run_prepare_pipeline`` driven through ``PipelineService``,
and the preview rows come from ``interactive.core.preview_rows`` — so the TUI
and ``plate go`` cannot drift apart (in particular the pre-sliced caveat, which
must never imply the chosen material was applied to a file we did not slice).

Blocking calls (slicer preflight check, AMS status read, prepare pipeline) run in
Textual *thread* workers and post their result back through
``App.call_from_thread``; none can raise into the UI (``PipelineService.prepare``
returns failures as values), so a download or slicer failure renders inline
instead of crashing the app.

A prepare slices the model in the default pose (auto: its best face) and the
results column draws that pose, with a line saying when auto turned the model
and how to keep the file's orientation, before anything can be confirmed.
Before or after a prepare the user can open the orientation screen (``o`` or
"Orient…") to choose how the model lies on the plate; the next prepare slices
it in that pose. A downloaded model is fetched once: posing it, and slicing it
again in a new pose, reuse the same file instead of downloading it again.

From the preview the user can open the confirmation modal, which is the only
code path that may start a print. Opening it *transfers* ownership of the temp
workdir (see ``screens/confirm.py``'s docstring for the full ownership rules):
this screen deletes the workdir only while it still holds it.
"""

from __future__ import annotations

import argparse
import os
from functools import partial
from typing import Any

from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal
from textual.screen import Screen
from textual.widgets import Button, Checkbox, Footer, Input, Label, RadioButton, RadioSet, Static

from bambu_cli.interactive.core import (
    DETECTED_AMS_TAG,
    MATERIAL_CHOICES,
    MATERIAL_GUIDANCE,
    QUALITY_CHOICES,
    QUALITY_GUIDANCE,
    AmsInventory,
    AmsTrayOption,
    SliceOverrides,
    active_printer_capabilities,
    ams_feed_slot,
    detect_ams_inventory,
    feed_line,
    make_workdir,
    match_ams_tray_for_material,
    model_site_for_source,
    needs_catalog_inspection,
    normalize_source_text,
    open_page_in_browser,
    slicer_preflight_problem,
    source_requires_slicing,
    state_matches_prepare_inputs,
    under_workdir,
    validate_source,
)
from bambu_cli.mesh.render import RGB
from bambu_cli.operation import OperationControl, call_with_control
from bambu_cli.paths import expand_path
from bambu_cli.printer_models import PrinterCapabilities
from bambu_cli.textsafe import display_safe
from bambu_cli.tui.form_focus import (
    FormScroll,
    ReadOnlyScroll,
    apply_form_errors,
    clear_field_error,
    focus_initial_control,
    restore_focus_to_enabled,
)
from bambu_cli.tui.keymap import BACK_KEY, HELP_KEY, ORIENT_KEY, QUIT_KEY, REFRESH_KEY, SETTINGS_KEY
from bambu_cli.tui.orient_model import DEFAULT_REQUEST, pose_line
from bambu_cli.tui.services import PrepareResult, carry_fetched_model, needs_fetch
from bambu_cli.tui.widgets.busy import BusyStatus
from bambu_cli.tui.widgets.model_view import ModelView, draw_views
from bambu_cli.tui.widgets.summary import summary_grid
from bambu_cli.tui.widgets.topbar import TopBar

_SETUP_HINT = "Run 'plate setup' in a terminal, then start the TUI again."
# What the results column says before there is a result. An empty bordered box
# beside a filled-in form reads as a half-rendered widget, so the box says what
# will land in it — and is replaced by the first real status, never mixed with
# one.
_RESULTS_TITLE = "Result"
_RESULTS_PLACEHOLDER = (
    'Nothing prepared yet.\n\nPress "Prepare" and the print time and filament estimate for this model will appear here.'
)
# Narrower than this and the two columns are too cramped for the radio labels,
# so the prepare screen stacks them instead (see PrepareScreen._apply_layout).
TWO_COLUMN_MIN_WIDTH = 100
_PRESLICED_SETTINGS_CAVEAT = "Settings unavailable — pre-sliced file, material and slice settings are not applied."
_PRESLICED_ORIENT_CAVEAT = "Pre-sliced file: its orientation is fixed in the G-code."
_DUAL_NOZZLE_SETTINGS_CAVEAT = "Settings unavailable — dual-nozzle printer (upload-only mode)."
_DUAL_NOZZLE_ORIENT_CAVEAT = "Orientation unavailable — dual-nozzle printer (upload-only mode)."
_SLICE_ONLY_SELECTORS: tuple[str, ...] = (
    "#material-set",
    "#quality-set",
    "#supports-check",
    "#orient-button",
    "#settings-button",
)
_TRACKED_ERROR_IDS: tuple[str, ...] = ("source-input",)
_SLICER_MISSING_NOTICE = (
    "OrcaSlicer not found — pre-sliced .gcode and .gcode.3mf files still print; "
    "slicing unsliced models requires OrcaSlicer."
)


class PreflightErrorScreen(Screen):
    """Shown instead of the form when the configuration cannot slice or print.

    The TUI deliberately does not embed the setup wizard (plan §10 Q2): it names
    the problem and points at ``plate setup``.
    """

    BINDINGS = [
        (BACK_KEY, "back", "Back"),
        (HELP_KEY, "app.help", "Help"),
        Binding(QUIT_KEY, "quit", "Quit", priority=True),
    ]

    def __init__(self, problem: str) -> None:
        super().__init__()
        self._problem = problem

    def compose(self) -> ComposeResult:
        yield TopBar("New print", id="topbar")
        with ReadOnlyScroll(id="preflight-body"):
            yield Static("Not ready to prepare a print", id="preflight-title")
            yield Static(self._problem, id="preflight-problem", markup=False)
            yield Static(_SETUP_HINT, id="preflight-hint")
        yield Footer()

    def action_back(self) -> None:
        self.app.pop_screen()

    async def action_quit(self) -> None:
        # Route through the app so the in-flight-job guard applies here too
        # (unreachable with a job running today, but there is exactly one quit
        # policy and every path goes through it).
        await self.app.action_quit()


class PrepareScreen(Screen):
    """Collect a source + presets, then download/slice and show the preview."""

    # F1 rather than "?" for help here: the source box has focus most of the
    # time and a text input rightly swallows a printable "?".
    BINDINGS = [
        (BACK_KEY, "back", "Back"),
        (REFRESH_KEY, "refresh", "Refresh AMS"),
        (SETTINGS_KEY, "settings", "Settings"),
        (ORIENT_KEY, "orient", "Orient"),
        (HELP_KEY, "app.help", "Help"),
    ]

    def __init__(self, args: argparse.Namespace, deps: Any) -> None:
        super().__init__()
        self._args = args
        self._deps = deps
        self._preparing = False
        self._detected_material: str | None = None
        self._detected_slot: int | None = None
        self.result: PrepareResult | None = None
        # The temp workdir is created HERE, before the worker starts, so this
        # screen can delete it even when the pipeline finishes after the user
        # has already left (the result never comes back in that case).
        self._workdir: str | None = None
        # NOTE: not ``_closed``/``_running`` — those are MessagePump internals;
        # shadowing them silently breaks Textual's own message dispatch.
        self._left_screen = False
        # True once the user has touched the material or feed control: a slow
        # AMS read that lands afterwards must never re-pick for them.
        self._material_touched = False
        self._feed_touched = False
        self._detection_button: RadioButton | None = None
        self._feed_detection_button: RadioButton | None = None
        self._feed_options: list[AmsTrayOption | None] = []
        self._has_feed_inventory = False
        self._external_spool_pinned = False
        # Set while the confirm modal owns the run, so a "back" outcome can put
        # the preview (and the workdir handle) back exactly as it was.
        self._handed_result: PrepareResult | None = None
        # Advanced slice overrides collected on the settings screen. Empty until
        # the user opens it, so an untouched flow slices exactly as before.
        self.overrides = SliceOverrides()
        # How the model should lie on the plate (an ``OrientRequest``); None
        # is the default pose, as ``plate slice`` without flags.
        self.orientation: Any = None
        self._pose_draws = 0  # bumped per picture of the sliced pose; a stale one is dropped
        # (source, selected_file, model path, workdir) of the model the last
        # fetch or prepare produced, so posing it or slicing it again needs no
        # second download.
        self._fetched: tuple[str, str | None, str, str | None] | None = None
        self._fetching = False
        self._inspecting = False
        self._selected_file: str | None = None
        self._selected_file_source: str | None = None
        # The source ``orientation`` was chosen for: a pose picked for one model
        # means nothing for another, so a new source starts on the default.
        self._orientation_source: str | None = None
        self._posing_source: str | None = None
        # Monotonic run token and active cancellation token so any late callback
        # from a cancelled worker is ignored and its workdir cleaned up safely.
        self._run_token = 0
        self._active_control: OperationControl | None = None
        self._pre_inspect_status: str | None = None
        self._capabilities: PrinterCapabilities = active_printer_capabilities()

    # --- composition --------------------------------------------------------

    def compose(self) -> ComposeResult:
        yield TopBar("New print", id="topbar")
        with FormScroll(id="prepare-body"), Horizontal(id="prepare-columns"):
            # Left: everything the user fills in. Right: everything the run
            # produces — so the estimate and "Start print…" land beside the form
            # instead of a screen below it.
            with FormScroll(id="prepare-inputs"):
                yield Static("", id="slicer-notice", markup=False)
                # Label beside the control (the settings-screen idiom): a stacked
                # label over a bordered Input costs four rows for one field.
                with Horizontal(classes="settings-row"):
                    yield Label("Model source", classes="settings-label")
                    yield Input(
                        placeholder="https://… or ~/models/cube.stl",
                        id="source-input",
                        classes="settings-input",
                    )
                # markup=False: these render domain strings (paths, slicer errors)
                # verbatim — a "[" in a filename must not be parsed as Rich markup.
                yield Static("", id="source-error", markup=False)
                yield Label("Filament source", id="feed-label", classes="prepare-group")
                yield RadioSet(id="feed-set", compact=True)
                yield Label("Material", classes="prepare-group")
                yield RadioSet(
                    *[
                        RadioButton(
                            _material_label(name),
                            value=(name == MATERIAL_CHOICES[0]),
                            id=f"material-{name.lower()}",
                        )
                        for name in MATERIAL_CHOICES
                    ],
                    id="material-set",
                    compact=True,
                )
                yield Label("Quality", classes="prepare-group")
                yield RadioSet(
                    *[
                        RadioButton(
                            f"{name} — {QUALITY_GUIDANCE[name]}",
                            value=(name == "standard"),
                            id=f"quality-{name}",
                        )
                        for name in QUALITY_CHOICES
                    ],
                    id="quality-set",
                    compact=True,
                )
                yield Checkbox("Supports (big overhangs)", id="supports-check", compact=True)
                # compact: a bordered button is three rows, and the form has to
                # fit an 80x24 terminal with the result below it.
                with Horizontal(id="prepare-actions"):
                    yield Button("Prepare", id="prepare-button", variant="primary", compact=True)
                    yield Button("Orient…", id="orient-button", compact=True)
                    yield Button("Settings…", id="settings-button", compact=True)
                # Beside the button it annotates ("Overrides: …", or why the
                # settings door is shut) rather than in the results column,
                # where it read as part of the preview.
                yield Static("", id="settings-summary", markup=False)
                yield Static("", id="orient-summary", markup=False)
                yield Static("", id="file-summary", markup=False)
            with FormScroll(id="prepare-output", focus_when_overflowing=True):
                yield BusyStatus(id="prepare-busy")
                yield Static(_RESULTS_PLACEHOLDER, id="prepare-status", markup=False)
                yield Button("Cancel", id="cancel-button", variant="error", compact=True, disabled=True)
                # The pose that was sliced, drawn before anything can be confirmed.
                yield ModelView("", id="pose-view")
                yield Static("", id="pose-line", markup=False)
                yield Static("", id="preview", markup=False)
                yield Button("Start print…", id="print-button", disabled=True, variant="primary", compact=True)
        yield Footer()

    # --- responsive layout --------------------------------------------------

    def _apply_layout(self, width: int) -> None:
        """Two columns when there is room; stacked below ``TWO_COLUMN_MIN_WIDTH``.

        Two halves of an 80-column terminal are ~38 columns each, which wraps
        every material radio label ("ABS — strong, needs an enclosure  (detected
        in AMS)"). Below the threshold the columns stack and ``#prepare-body``
        scrolls, which is exactly the pre-restructure layout.
        """
        for columns in self.query("#prepare-columns"):
            columns.set_class(width < TWO_COLUMN_MIN_WIDTH, "narrow")

    def on_resize(self, event: events.Resize) -> None:
        self._apply_layout(event.size.width)

    def on_mount(self) -> None:
        # Resize normally arrives on mount, but the class must be right even for
        # the first paint (and for a screen driven headlessly without one).
        self._apply_layout(self.app.size.width)
        # A framed box with no title is a box the reader has to identify (the
        # same rule StatusPanel follows). round, not thick: a thick border
        # renders as solid slabs top and bottom and reads as a broken widget.
        self.query_one("#prepare-output").border_title = _RESULTS_TITLE
        from bambu_cli.context import current_settings

        settings = current_settings()
        self._capabilities = active_printer_capabilities(settings)
        focus_initial_control(self, "#source-input")
        if not self._capabilities.can_start_print:
            self.query_one("#print-button", Button).label = "Upload…"
        if not self._capabilities.can_slice:
            self._apply_upload_only_mode()
            return
        # Slicer preflight probes the filesystem and can unpack OrcaSlicer's
        # packed .opc profile cache on first run; keep it off the UI thread so
        # the screen mounts and accepts input immediately.
        self.run_worker(
            partial(self._slicer_preflight_worker, settings),
            thread=True,
            exclusive=True,
            group="slicer-preflight",
            exit_on_error=False,
        )
        # The AMS read blocks on MQTT; do it off the UI thread and apply the
        # pre-selection when (and only when) it comes back with a known material.
        self.refresh_status()

    def _apply_upload_only_mode(self) -> None:
        """Show dual-nozzle upload-only notice and lock slice-only controls."""
        notice = self.query_one("#slicer-notice", Static)
        notice_text = self._capabilities.slice_refusal or (
            "Upload-only mode: this dual-nozzle printer accepts pre-sliced .gcode and .gcode.3mf files only."
        )
        notice.update(f"Upload-only mode — {notice_text}")
        notice.set_class(True, "shown")
        self._lock_slice_controls_for_capability()

    def _lock_slice_controls_for_capability(self) -> None:
        for selector in _SLICE_ONLY_SELECTORS:
            self.query_one(selector).disabled = True
        self.query_one("#settings-summary", Static).update(_DUAL_NOZZLE_SETTINGS_CAVEAT)
        self.query_one("#orient-summary", Static).update(_DUAL_NOZZLE_ORIENT_CAVEAT)

    def on_unmount(self) -> None:
        # The prepare run owns a temp workdir; leaving the screen must not leak
        # it — including when a pipeline worker is still running, in which case
        # its late result is discarded (see _apply_result) and this deletes the
        # directory the worker was filling. cleanup_workdir tolerates a
        # directory that has already been removed, so the double path is safe.
        self._left_screen = True
        self._run_token += 1
        if self._active_control is not None:
            self._active_control.cancel()
            self._active_control = None
        self._discard_workdir()

    def _set_busy_controls(self, busy: bool) -> None:
        """Disable form inputs while a prepare or fetch worker runs; toggle Cancel."""
        for selector in (
            "#source-input",
            "#feed-set",
            "#material-set",
            "#quality-set",
            "#supports-check",
            "#prepare-button",
            "#orient-button",
            "#settings-button",
        ):
            disabled = busy or (not self._capabilities.can_slice and selector in _SLICE_ONLY_SELECTORS)
            self.query_one(selector).disabled = disabled
        cancel_btn = self.query_one("#cancel-button", Button)
        cancel_btn.set_class(busy, "shown")
        cancel_btn.disabled = not busy
        if busy:
            restore_focus_to_enabled(self, "#cancel-button", scroll_visible=False)

    def _on_worker_progress(self, token: int, stage: str, percent: int | None, detail: str | None) -> None:
        try:
            self.app.call_from_thread(self._apply_progress, token, stage, percent, detail)
        except RuntimeError:
            pass

    def _apply_progress(self, token: int, stage: str, percent: int | None, detail: str | None) -> None:
        if self._left_screen or token != self._run_token or not (self._preparing or self._fetching):
            return
        busy = self.query_one("#prepare-busy", BusyStatus)
        was_showing_bar = busy.query_one(".busy-bar").display
        busy.update_progress(stage, percent, detail)
        if not was_showing_bar and percent is not None and self.query_one("#prepare-columns").has_class("narrow"):
            self.call_after_refresh(partial(self._scroll_result_into_view, "#cancel-button"))

    def action_cancel_run(self) -> None:
        """Cooperatively cancel an in-flight prepare or fetch in place, keeping form state."""
        if not (self._preparing or self._fetching):
            return
        control = self._active_control
        self._active_control = None
        self._run_token += 1
        if control is not None:
            control.cancel()
        self._preparing = False
        self._fetching = False
        self.query_one("#prepare-busy", BusyStatus).stop()
        self._set_busy_controls(False)
        self._discard_workdir()
        self.query_one("#print-button", Button).disabled = True
        self.query_one("#preview", Static).update("")
        self._clear_pose()
        self.query_one("#prepare-status", Static).update("Cancelled.")
        restore_focus_to_enabled(self, "#prepare-button", "#source-input")

    def _discard_workdir(self) -> None:
        """Delete the temp workdir this screen created, if it still owns one."""
        workdir = self._workdir
        self._workdir = None
        self.result = None
        if self._fetched is not None and self._fetched[3] is not None:
            self._fetched = None  # it lived in the workdir going away
        if workdir:
            self._deps.get_pipeline().cleanup_workdir(workdir)

    def _invalidate_result(
        self,
        message: str,
        *,
        discard_workdir: bool = False,
        unlock_slice_controls: bool = False,
    ) -> None:
        """Clear a stale prepared preview and prompt the user to prepare again."""
        if discard_workdir:
            self._discard_workdir()
        else:
            self.result = None
        print_button = self.query_one("#print-button", Button)
        had_focus = self.focused is print_button
        print_button.disabled = True
        self.query_one("#preview", Static).update("")
        self._clear_pose()
        if unlock_slice_controls:
            self._unlock_slice_controls()
        status = self.query_one("#prepare-status", Static)
        status.update(message)
        self.call_after_refresh(partial(self._scroll_result_into_view, "#prepare-status"))
        if had_focus:
            restore_focus_to_enabled(self, "#prepare-button", "#source-input", scroll_visible=False)

    # --- slicer preflight ---------------------------------------------------

    def _slicer_preflight_worker(self, settings: Any) -> None:
        problem = slicer_preflight_problem(settings)
        try:
            self.app.call_from_thread(self._apply_slicer_preflight, problem)
        except RuntimeError:
            pass

    def _apply_slicer_preflight(self, problem: str | None) -> None:
        if self._left_screen or not problem or not self._capabilities.can_slice:
            return
        notice = self.query_one("#slicer-notice", Static)
        notice.update(_SLICER_MISSING_NOTICE)
        notice.set_class(True, "shown")

    # --- AMS detection ------------------------------------------------------

    def action_refresh(self) -> None:
        """Re-read AMS trays on demand (``ctrl+r``)."""
        self.refresh_status()

    def refresh_status(self) -> None:
        """Re-read AMS trays/material off the UI thread."""
        if self._left_screen or self._preparing or self._fetching:
            return
        self.run_worker(
            self._detect_worker,
            thread=True,
            exclusive=True,
            group="ams-detect",
            exit_on_error=False,
        )

    def _detect_worker(self) -> None:
        detector = self._deps.get_ams_detector()
        inventory = detect_ams_inventory(detector, self._args, retries=0)
        try:
            self.app.call_from_thread(self._apply_detection, inventory)
        except RuntimeError:
            pass

    def _result_ams_is_stale(self, inventory: AmsInventory) -> bool:
        """True when a prepared AMS-fed result references a tray that disappeared or changed."""
        if self.result is None:
            return False
        if _is_inconclusive_detection(inventory):
            return False
        state = self.result.state
        slot = ams_feed_slot(state)
        if slot is None:
            return False
        expected = (state.selected_ams_material or state.detected_ams_material or state.material or "").strip().upper()
        if inventory.from_inventory:
            tray = next((item for item in inventory.trays if item.slot == slot), None)
            if tray is None:
                return True
            return tray.material_type.strip().upper() != expected
        return inventory.detected_slot != slot or (inventory.detected_material or "").strip().upper() != expected

    def _user_busy_for_detection(self) -> bool:
        return (
            self._material_touched
            or self._feed_touched
            or self._preparing
            or self.result is not None
            or self._handed_result is not None
        )

    async def _apply_detection(self, inventory: AmsInventory) -> None:
        if self._left_screen or _is_inconclusive_detection(inventory):
            return
        had_feed_inventory = self._has_feed_inventory
        previous_tray = self.selected_tray() if had_feed_inventory else None
        previous_external = had_feed_inventory and previous_tray is None

        self._detected_material = inventory.detected_material
        self._detected_slot = inventory.detected_slot

        for name in MATERIAL_CHOICES:
            self.query_one(f"#material-{name.lower()}", RadioButton).label = _material_label(name, detected=False)

        if self._result_ams_is_stale(inventory):
            self._invalidate_result("AMS changed — prepare again for the loaded filament.")

        user_busy = self._user_busy_for_detection()

        selected_default_tray: AmsTrayOption | None = None
        if inventory.trays:
            new_feed_options: list[AmsTrayOption | None] = [*inventory.trays, None]
            active_tray = next((tray for tray in inventory.trays if tray.active), None)
            default_slot: int | None = None
            if had_feed_inventory:
                if previous_external:
                    default_slot = None
                elif previous_tray is not None:
                    matching_prev = next(
                        (
                            tray
                            for tray in inventory.trays
                            if tray.slot == previous_tray.slot
                            and tray.material_type.strip().upper() == previous_tray.material_type.strip().upper()
                        ),
                        None,
                    )
                    if matching_prev is not None:
                        default_slot = matching_prev.slot
                    else:
                        reconciled = match_ams_tray_for_material(
                            inventory.trays,
                            self.selected_material(),
                            preferred_slot=previous_tray.slot,
                        )
                        if reconciled is not None:
                            default_slot = reconciled.slot
                        elif not user_busy:
                            selected_default_tray = (
                                active_tray
                                or match_ams_tray_for_material(inventory.trays, inventory.detected_material)
                                or inventory.trays[0]
                            )
                            default_slot = selected_default_tray.slot
            elif not user_busy:
                selected_default_tray = (
                    active_tray
                    or match_ams_tray_for_material(inventory.trays, inventory.detected_material)
                    or inventory.trays[0]
                )
                default_slot = selected_default_tray.slot

            buttons: list[RadioButton] = [
                RadioButton(
                    _tray_radio_label(tray),
                    value=False,
                    id=f"feed-slot-{tray.slot}",
                )
                for tray in inventory.trays
            ]
            external_btn = RadioButton("External spool", value=False, id="feed-external")
            buttons.append(external_btn)
            default_btn = next(
                (btn for tray, btn in zip(inventory.trays, buttons, strict=False) if default_slot == tray.slot),
                external_btn,
            )
            # Clear feed-inventory flags before awaiting removal/mount so no
            # RadioSet.Changed handler can query unmounted #feed-slot-* children.
            self._has_feed_inventory = False
            self._feed_options = []
            self._feed_detection_button = None
            feed_set = self.query_one("#feed-set", RadioSet)
            await feed_set.remove_children()
            if self._left_screen:
                return
            await feed_set.mount(*buttons)
            if self._left_screen:
                return
            self._feed_options = new_feed_options
            self._has_feed_inventory = True
            self._feed_detection_button = default_btn
            default_btn.value = True
            self.query_one("#feed-label", Label).set_class(True, "shown")
            feed_set.set_class(True, "shown")
        elif inventory.from_inventory and had_feed_inventory:
            self._has_feed_inventory = False
            self._feed_options = []
            self._external_spool_pinned = False
            self._feed_detection_button = None
            feed_set = self.query_one("#feed-set", RadioSet)
            await feed_set.remove_children()
            if self._left_screen:
                return
            self.query_one("#feed-label", Label).set_class(False, "shown")
            feed_set.set_class(False, "shown")

        user_busy = self._user_busy_for_detection()
        material = inventory.detected_material
        if material is not None:
            button = self.query_one(f"#material-{material.lower()}", RadioButton)
            # Always tag what the AMS reports, even when we leave the choice alone.
            button.label = _material_label(material, detected=True)
            if user_busy:
                # The user already chose, or a prepare has already started/finished,
                # while the (blocking) AMS read was in flight — silently flipping
                # their material would mismatch or slice the wrong filament profile.
                return
            # Remember the button we are about to press so the Changed message this
            # produces is not mistaken for a user interaction (Textual delivers it
            # asynchronously, so a transient flag around the assignment would be
            # cleared long before the handler runs).
            self._detection_button = button
            button.value = True
        elif (
            not user_busy
            and selected_default_tray is not None
            and selected_default_tray.preset is not None
            and self.selected_material() != selected_default_tray.preset
        ):
            button = self.query_one(f"#material-{selected_default_tray.preset.lower()}", RadioButton)
            self._detection_button = button
            button.value = True

    def _sync_feed_to_prepared_result(self, chosen: AmsTrayOption | None) -> None:
        """Update the prepared preview's Feed row in place when only the tray changed."""
        if self.result is None:
            return
        state = self.result.state
        if chosen is not None:
            state.selected_ams_slot = chosen.slot
            state.selected_ams_material = chosen.material_type
            state.selected_external_spool = False
        else:
            state.selected_ams_slot = None
            state.selected_ams_material = None
            state.selected_external_spool = True
        updated_feed = feed_line(state)
        self.result.rows = [(label, updated_feed if label == "Feed" else value) for label, value in self.result.rows]
        self.query_one("#preview", Static).update(summary_grid(self.result.rows))

    def _select_synced_button(self, button: RadioButton, *, is_feed: bool) -> None:
        if self._left_screen:
            return
        if is_feed:
            self._feed_detection_button = button
        else:
            self._detection_button = button
        button.value = True

    def on_radio_set_changed(self, event: RadioSet.Changed) -> None:
        if event.radio_set.id == "feed-set":
            if event.pressed is self._feed_detection_button:
                self._feed_detection_button = None
                return
            self._feed_detection_button = None
            self._feed_touched = True
            chosen = self.selected_tray()
            self._external_spool_pinned = chosen is None
            if chosen is not None and chosen.preset is not None and self.selected_material() != chosen.preset:
                button = self.query_one(f"#material-{chosen.preset.lower()}", RadioButton)
                # Textual's RadioSet posts Changed from inside ``prevent(RadioButton.Changed)``,
                # so toggling a button in another RadioSet synchronously here is silently dropped.
                self.call_after_refresh(partial(self._select_synced_button, button, is_feed=False))
            if not self._preparing and not self._fetching and self.result is not None:
                live_material = (
                    chosen.preset if (chosen is not None and chosen.preset is not None) else self.selected_material()
                )
                if getattr(self.result.state, "sliced", False) and live_material != self.result.state.material:
                    self._invalidate_result("Material changed — prepare again to slice with it.")
                else:
                    self._sync_feed_to_prepared_result(chosen)
        elif event.radio_set.id == "material-set":
            if event.pressed is self._detection_button:
                self._detection_button = None
                return
            self._detection_button = None
            self._material_touched = True
            if self._has_feed_inventory and not self._external_spool_pinned:
                trays = [tray for tray in self._feed_options if tray is not None]
                chosen = self.selected_tray()
                preferred_slot = chosen.slot if chosen is not None else None
                matched = match_ams_tray_for_material(
                    trays,
                    self.selected_material(),
                    preferred_slot=preferred_slot,
                )
                target_id = f"#feed-slot-{matched.slot}" if matched is not None else "#feed-external"
                current_id = f"#feed-slot-{chosen.slot}" if chosen is not None else "#feed-external"
                if target_id != current_id:
                    target_btn = next(iter(self.query(target_id).results(RadioButton)), None)
                    if target_btn is not None:
                        self.call_after_refresh(partial(self._select_synced_button, target_btn, is_feed=True))
                        if (
                            not self._preparing
                            and not self._fetching
                            and self.result is not None
                            and not getattr(self.result.state, "sliced", False)
                        ):
                            self._sync_feed_to_prepared_result(matched)
            if (
                not self._preparing
                and not self._fetching
                and self.result is not None
                and getattr(self.result.state, "sliced", False)
                and self.selected_material() != self.result.state.material
            ):
                self._invalidate_result("Material changed — prepare again to slice with it.")
        elif (
            event.radio_set.id == "quality-set"
            and not self._preparing
            and not self._fetching
            and self.result is not None
            and getattr(self.result.state, "sliced", False)
            and self.selected_quality() != self.result.state.quality
        ):
            self._invalidate_result("Quality changed — prepare again to slice with it.")

    def on_checkbox_changed(self, event: Checkbox.Changed) -> None:
        if event.checkbox.id != "supports-check":
            return
        if (
            not self._preparing
            and not self._fetching
            and self.result is not None
            and getattr(self.result.state, "sliced", False)
            and bool(event.value) != bool(self.result.state.supports)
        ):
            self._invalidate_result("Supports changed — prepare again to apply.")

    # --- selection readers (view state → plain values) ----------------------

    def selected_tray(self) -> AmsTrayOption | None:
        if not self._has_feed_inventory or not self._feed_options:
            return None
        feed_set = self.query_one("#feed-set", RadioSet)
        index = feed_set.pressed_index
        if index is None or index < 0 or index >= len(self._feed_options):
            return None
        return self._feed_options[index]

    def selected_ams_slot(self) -> int | None:
        tray = self.selected_tray()
        return tray.slot if tray is not None else None

    def selected_material(self) -> str:
        return _pressed(self.query_one("#material-set", RadioSet), MATERIAL_CHOICES)

    def selected_quality(self) -> str:
        return _pressed(self.query_one("#quality-set", RadioSet), QUALITY_CHOICES, default="standard")

    def selected_supports(self) -> bool:
        return bool(self.query_one("#supports-check", Checkbox).value)

    # --- events -------------------------------------------------------------

    def action_back(self) -> None:
        if self._preparing or self._fetching:
            self.action_cancel_run()
            return
        self.app.pop_screen()

    def on_input_changed(self, event: Input.Changed) -> None:
        clear_field_error(event.input)
        if event.input.id == "source-input":
            self.query_one("#source-error", Static).update("")
            if event.value.strip() != (self._selected_file_source or ""):
                self._selected_file = None
                self._selected_file_source = None
                self.query_one("#file-summary", Static).update("")
            if (
                not self._preparing
                and not self._fetching
                and not self._inspecting
                and self.result is not None
                and event.value.strip() != (getattr(self.result.state, "source", None) or "")
            ):
                presliced = not getattr(self.result.state, "sliced", False)
                self._invalidate_result(
                    "Source changed — prepare again for the new model.",
                    discard_workdir=True,
                    unlock_slice_controls=presliced,
                )

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "source-input":
            self.start_prepare()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "prepare-button":
            self.start_prepare()
        elif event.button.id == "cancel-button":
            self.action_cancel_run()
        elif event.button.id == "settings-button":
            self.action_settings()
        elif event.button.id == "orient-button":
            self.action_orient()
        elif event.button.id == "print-button":
            self.open_confirm()

    # --- advanced settings ---------------------------------------------------

    def settings_lock_reason(self) -> str | None:
        """Why the settings screen is unavailable right now, or None.

        The single source of truth for both doors into the screen — the button's
        ``disabled`` state and the ``s`` key — so a keyboard user can never reach
        a screen the button refuses.
        """
        if self._preparing or self._fetching:
            return "Preparing — settings can be changed once it finishes."
        if not self._capabilities.can_slice:
            return _DUAL_NOZZLE_SETTINGS_CAVEAT
        if self.result is not None and not getattr(self.result.state, "sliced", False):
            return _PRESLICED_SETTINGS_CAVEAT
        return None

    def action_settings(self) -> None:
        """Open the advanced slice settings, unless something says otherwise."""
        from bambu_cli.tui.screens.settings import SettingsScreen

        reason = self.settings_lock_reason()
        if reason:
            # Say why rather than swallowing the key press.
            self.query_one("#settings-summary", Static).update(reason)
            self.app.notify(reason, severity="warning")
            return
        self.app.push_screen(SettingsScreen(self.overrides), self._settings_closed)

    def _settings_closed(self, overrides: SliceOverrides | None) -> None:
        if overrides is None:  # cancelled: keep what we had
            return
        self.overrides = overrides
        self.query_one("#settings-summary", Static).update(
            f"Overrides: {overrides.summary()}" if not overrides.is_empty() else ""
        )
        # Settings changed after a preview: that preview describes the old
        # slice, so drop it (keeping the fetched model) and let the user
        # prepare again.
        if self.result is not None and overrides != self.result.state.overrides:
            self._invalidate_result("Settings changed — prepare again to apply them.")

    # --- orientation ----------------------------------------------------------

    def _fetched_for(self, source: str) -> str | None:
        """The model already fetched for ``(source, self._selected_file)`` and still on disk, or None."""
        fetched = self._fetched
        if fetched is None or fetched[0] != source or fetched[1] != self._selected_file:
            return None
        _source, _selected, model_path, workdir = fetched
        if workdir is not None and workdir != self._workdir:
            return None  # handed to the confirm modal, or deleted
        return model_path if os.path.isfile(model_path) else None

    def _needs_file_pick(self, source: str) -> bool:
        """True when *source* should be inspected for multiple selectable files before running."""
        if self._selected_file_source == source:
            return False
        if not needs_catalog_inspection(source):
            return False
        return hasattr(self._deps.get_pipeline(), "inspect_files")

    def _ready_status_text(self) -> str:
        ready_action = "Start print…" if self._capabilities.can_start_print else "Upload…"
        return f'Ready. Press "{ready_action}" to confirm.'

    def _start_catalog_inspect(self, source: str, next_action: str) -> None:
        self._inspecting = True
        self._pre_inspect_status = self._ready_status_text() if self.result is not None else None
        self.query_one("#source-input", Input).disabled = True
        self.query_one("#prepare-button", Button).disabled = True
        self.query_one("#prepare-status", Static).update("Checking files in source…")
        self.run_worker(
            partial(self._inspect_worker, source, next_action),
            thread=True,
            exclusive=True,
            group="prepare",
            exit_on_error=False,
        )

    def _inspect_worker(self, source: str, next_action: str) -> None:
        catalog: Any = None
        failed = False
        error_message: str | None = None
        try:
            catalog = self._deps.get_pipeline().inspect_files(source)
        except Exception as exc:  # noqa: BLE001 -- runs in a thread worker: never leave UI locked
            failed = True
            error_message = str(exc) or "Checking files in source failed."
        finally:
            try:
                self.app.call_from_thread(
                    self._catalog_inspected,
                    source,
                    next_action,
                    catalog,
                    failed=failed,
                    error_message=error_message,
                )
            except RuntimeError:
                pass

    def _catalog_inspected(
        self,
        source: str,
        next_action: str,
        catalog: Any,
        *,
        failed: bool = False,
        error_message: str | None = None,
    ) -> None:
        if self._left_screen:
            return
        self._inspecting = False
        self.query_one("#source-input", Input).disabled = False
        self.query_one("#prepare-button", Button).disabled = False
        if failed:
            self._pre_inspect_status = None
            self.query_one("#prepare-status", Static).update(error_message or "Checking files in source failed.")
            restore_focus_to_enabled(self, "#prepare-button", "#source-input", scroll_visible=False)
            return
        if catalog is not None and len(getattr(catalog, "entries", ())) > 1:
            from bambu_cli.tui.screens.file_picker import FilePickerModal

            self.query_one("#prepare-status", Static).update("Select a file to continue.")
            self.app.push_screen(
                FilePickerModal(catalog),
                partial(self._file_picker_closed, source, next_action),
            )
            return
        self._pre_inspect_status = None
        self._selected_file = None
        self._selected_file_source = source
        if next_action == "orient":
            self._begin_orient(source)
        else:
            self._begin_prepare(source)

    def _file_picker_closed(self, source: str, next_action: str, entry: Any) -> None:
        if self._left_screen:
            return
        pre_status, self._pre_inspect_status = self._pre_inspect_status, None
        if entry is None:
            if self.result is None:
                self.query_one("#prepare-status", Static).update(_RESULTS_PLACEHOLDER)
            elif pre_status is not None:
                self.query_one("#prepare-status", Static).update(pre_status)
            restore_focus_to_enabled(self, "#prepare-button", "#source-input", scroll_visible=False)
            return
        self._selected_file = entry.selector_value()
        self._selected_file_source = source
        self.query_one("#file-summary", Static).update(f"File: {entry.display_name()}")
        if next_action == "orient":
            self._begin_orient(source)
        else:
            self._begin_prepare(source)

    def action_orient(self) -> None:
        """Open the orientation screen for the source in the box (fetching it first if needed)."""
        if self._preparing or self._fetching or self._inspecting:
            self.app.notify("Preparing — orientation can be changed once it finishes.", severity="warning")
            return
        if not self._capabilities.can_slice:
            self.query_one("#orient-summary", Static).update(_DUAL_NOZZLE_ORIENT_CAVEAT)
            self.app.notify(_DUAL_NOZZLE_ORIENT_CAVEAT, severity="warning")
            return
        if self.result is not None and not getattr(self.result.state, "sliced", False):
            self.query_one("#orient-summary", Static).update(_PRESLICED_ORIENT_CAVEAT)
            self.app.notify(_PRESLICED_ORIENT_CAVEAT, severity="warning")
            return
        raw = self.query_one("#source-input", Input).value
        site = model_site_for_source(raw)
        if site is not None:
            self._offer_model_site(site.name, raw)
            return
        source, error = validate_source(raw)
        if source is None:
            apply_form_errors(
                self,
                [("source-input", error or "Invalid source.")],
                "#source-error",
                _TRACKED_ERROR_IDS,
            )
            return
        apply_form_errors(self, [], "#source-error", _TRACKED_ERROR_IDS)
        if not needs_fetch(source) and _is_presliced_model(expand_path(source)):
            self.query_one("#orient-summary", Static).update(_PRESLICED_ORIENT_CAVEAT)
            self.app.notify(_PRESLICED_ORIENT_CAVEAT, severity="warning")
            return
        if self._needs_file_pick(source):
            self._start_catalog_inspect(source, next_action="orient")
            return
        self._begin_orient(source)

    def _begin_orient(self, source: str) -> None:
        self._forget_other_pose(source)
        model_path = self._fetched_for(source)
        if model_path is None and not needs_fetch(source):
            model_path = expand_path(source)
            self._fetched = (source, self._selected_file, model_path, None)
        if model_path is not None:
            if _is_presliced_model(model_path):
                self.query_one("#orient-summary", Static).update(_PRESLICED_ORIENT_CAVEAT)
                self.app.notify(_PRESLICED_ORIENT_CAVEAT, severity="warning")
                return
            self._open_orient(source, model_path)
            return
        # A link or a zip: fetch the model into a fresh workdir first.
        self._discard_workdir()
        self.query_one("#print-button", Button).disabled = True
        self.query_one("#preview", Static).update("")
        self._clear_pose()
        self._workdir = make_workdir(prefix="bambu-tui-")
        self._fetching = True
        self._run_token += 1
        token = self._run_token
        control = OperationControl(on_progress=partial(self._on_worker_progress, token))
        self._active_control = control
        self._set_busy_controls(True)
        self.query_one("#prepare-busy", BusyStatus).start("Downloading")
        self.query_one("#prepare-status", Static).update("")
        self.call_after_refresh(partial(self._scroll_result_into_view, "#prepare-status"))
        self.run_worker(
            partial(self._fetch_worker, token, self._workdir, source, self._selected_file, control),
            thread=True,
            exclusive=True,
            group="prepare",
            exit_on_error=False,
        )

    def _fetch_worker(
        self,
        token: int,
        workdir: str,
        source: str,
        selected_file: str | None = None,
        control: OperationControl | None = None,
    ) -> None:
        pipeline = self._deps.get_pipeline()
        fetch_kwargs: dict[str, Any] = {"source": source, "workdir": workdir}
        if selected_file is not None:
            fetch_kwargs["selected_file"] = selected_file
        result = call_with_control(
            pipeline.fetch,
            self._args,
            control=control,
            **fetch_kwargs,
        )
        try:
            self.app.call_from_thread(self._fetched_result, token, workdir, source, selected_file, result)
        except RuntimeError:
            self._deps.get_pipeline().cleanup_workdir(workdir)

    def _fetched_result(
        self,
        token: int,
        workdir: str,
        source: str,
        selected_file: str | None,
        result: Any,
    ) -> None:
        if self._left_screen or token != self._run_token:
            if workdir == self._workdir:
                self._discard_workdir()
            else:
                self._deps.get_pipeline().cleanup_workdir(workdir)
            return
        self._fetching = False
        self._active_control = None
        self.query_one("#prepare-busy", BusyStatus).stop()
        self._set_busy_controls(False)
        if not result.ok or workdir != self._workdir:
            if workdir == self._workdir:
                self._discard_workdir()
            else:
                self._deps.get_pipeline().cleanup_workdir(workdir)
            self.query_one("#prepare-status", Static).update(result.error or "Fetching the model failed.")
            restore_focus_to_enabled(self, "#orient-button", "#source-input")
            return
        self._fetched = (source, selected_file, result.model_path, workdir)
        self.query_one("#prepare-status", Static).update(_RESULTS_PLACEHOLDER)
        restore_focus_to_enabled(self, "#orient-button", "#source-input")
        if result.model_path and _is_presliced_model(result.model_path):
            self.query_one("#orient-summary", Static).update(_PRESLICED_ORIENT_CAVEAT)
            self.app.notify(_PRESLICED_ORIENT_CAVEAT, severity="warning")
            return
        self._open_orient(source, result.model_path)

    def _forget_other_pose(self, source: str) -> None:
        """Drop a pose chosen for a different source."""
        if self.orientation is not None and self._orientation_source != source:
            self.orientation = None
            self._orientation_source = None
            self._show_orientation()

    def _open_orient(self, source: str, model_path: str) -> None:
        from bambu_cli.tui.screens.orient import OrientScreen

        self._posing_source = source
        self.app.push_screen(OrientScreen(self._deps, model_path, self.orientation), self._orient_closed)

    def _orient_closed(self, request: Any) -> None:
        from bambu_cli.tui.screens.orient import CANCELLED

        if request is CANCELLED:
            return
        changed = _pose_key(request) != _pose_key(self.orientation)
        self.orientation = request
        self._orientation_source = self._posing_source if request is not None else None
        self._show_orientation()
        if changed and self.result is not None:
            # The preview describes the old pose: drop it (the fetched model
            # stays) and let the user prepare again.
            self._invalidate_result("Orientation changed — prepare again to slice it that way.")

    def _show_orientation(self) -> None:
        """The line under the buttons: the pose the next prepare slices, once one was chosen."""
        label = self.query_one("#orient-summary", Static)
        label.set_class(False, "warning")
        label.update(f"Orientation: {self.orientation.describe()}" if self.orientation is not None else "")

    def _unlock_slice_controls(self) -> None:
        """Re-enable slice-only controls (Settings and Orient) and restore their summaries."""
        if not self._capabilities.can_slice:
            self._lock_slice_controls_for_capability()
            return
        self.query_one("#settings-button", Button).disabled = False
        self.query_one("#orient-button", Button).disabled = False
        self.query_one("#settings-summary", Static).update(
            f"Overrides: {self.overrides.summary()}" if not self.overrides.is_empty() else ""
        )
        self._show_orientation()

    # --- the sliced pose, drawn in the results column -------------------------

    def _clear_pose(self) -> None:
        self._pose_draws += 1  # any picture still being drawn is for the old run
        view = self.query_one("#pose-view", ModelView)
        view.update("")
        view.set_class(False, "shown")
        line = self.query_one("#pose-line", Static)
        line.update("")
        line.set_class(False, "warning")

    def _show_pose(self, summary: dict | None, model_path: str | None) -> None:
        """Say how the sliced model lies and draw it (when the slice reported its rotation)."""
        self._clear_pose()
        said = pose_line(summary)
        if said is None:
            return
        text, warn = said
        line = self.query_one("#pose-line", Static)
        line.update(text)
        line.set_class(warn, "warning")
        rotation = (summary or {}).get("rotation")
        if not model_path or not rotation:
            return
        self.query_one("#pose-view", ModelView).set_class(True, "shown")
        ticket = self._pose_draws
        self.call_after_refresh(partial(self._start_pose_draw, ticket, model_path, rotation))

    def _start_pose_draw(self, ticket: int, model_path: str, rotation: Any) -> None:
        if self._left_screen or ticket != self._pose_draws:
            return
        pose_view = self.query_one("#pose-view", ModelView)
        columns, rows = pose_view.cell_size()
        self.run_worker(
            partial(self._pose_worker, ticket, model_path, rotation, columns, rows, pose_view.backdrop()),
            thread=True,
            exclusive=True,
            group="pose-draw",
            exit_on_error=False,
        )

    def _pose_worker(self, ticket: int, model_path: str, rotation: Any, columns: int, rows: int, backdrop: RGB) -> None:
        mesh, _error = self._deps.get_pipeline().load_preview_mesh(model_path)
        if mesh is None:
            return  # the line still says how it lies
        (a, b, c), (d, e, f), (g, h, i) = ([float(v) for v in row] for row in rotation)
        matrix = ((a, b, c), (d, e, f), (g, h, i))
        picture = draw_views(mesh, matrix, columns, rows, background=backdrop)
        try:
            self.app.call_from_thread(self._pose_drawn, ticket, mesh, matrix, (columns, rows), backdrop, picture)
        except RuntimeError:
            pass

    def _pose_drawn(
        self,
        ticket: int,
        mesh: Any,
        rotation: Any,
        rendered_size: tuple[int, int],
        backdrop: RGB,
        picture: Any,
    ) -> None:
        if self._left_screen or ticket != self._pose_draws:
            return
        pose_view = self.query_one("#pose-view", ModelView)
        pose_view.show_views(mesh, rotation, picture=picture, size=rendered_size, backdrop=backdrop)
        if pose_view.cell_size() != rendered_size:
            pose_view.redraw()

    # --- ownership handoff --------------------------------------------------

    def take_result(self) -> PrepareResult | None:
        """Hand the prepared run (and its workdir) to the confirm modal.

        After this the screen no longer deletes the workdir on unmount — the
        modal owns it, and either consumes it (printed/uploaded/declined) or
        hands it back through ``adopt_result``.
        """
        result = self.result
        self._handed_result = result
        self.result = None
        self._workdir = None
        return result

    def adopt_result(self, result: PrepareResult) -> None:
        """Take ownership back (the user backed out of the modal)."""
        self.result = result
        self._workdir = result.state.workdir

    def open_confirm(self) -> None:
        """Preview → confirmation modal (the only path that can start a print)."""
        from bambu_cli.tui.screens.confirm import ConfirmModal

        if self.result is None or not self.result.ok or self._preparing or self._fetching:
            return
        raw_source = self.query_one("#source-input", Input).value
        match_kwargs: dict[str, Any] = {
            "source": raw_source,
            "material": self.selected_material(),
            "quality": self.selected_quality(),
            "supports": self.selected_supports(),
            "overrides": self.overrides,
            "orientation": self.orientation,
        }
        if self._has_feed_inventory:
            match_kwargs["selected_ams_slot"] = self.selected_ams_slot()
        if not state_matches_prepare_inputs(self.result.state, **match_kwargs):
            presliced = not getattr(self.result.state, "sliced", False)
            source_changed = (
                normalize_source_text(raw_source) != (getattr(self.result.state, "source", None) or "").strip()
            )
            self._invalidate_result(
                "Inputs changed — prepare again before printing.",
                discard_workdir=source_changed,
                unlock_slice_controls=presliced and source_changed,
            )
            return
        result = self.take_result()
        assert result is not None  # guarded above  # noqa: S101
        # The rows the preview already computed: the confirmation for a
        # physical action should say what is about to happen, not just where
        # the file is.
        self.app.push_screen(
            ConfirmModal(self._args, self._deps, result.state, rows=result.rows),
            self._confirm_closed,
        )

    def _confirm_closed(self, outcome: Any) -> None:
        from bambu_cli.tui.screens.confirm import BACK, PRINTED

        handed, self._handed_result = self._handed_result, None
        if outcome is None:
            # Dismissed without a decision (never happens through our own code
            # paths): treat it as backing out so nothing is destroyed.
            if handed is not None:
                self.adopt_result(handed)
            return
        if outcome.kind == BACK:
            if handed is not None:
                self.adopt_result(handed)
            self.query_one("#prepare-status", Static).update("Back at the preview — nothing has been sent.")
            if getattr(outcome, "ams_mismatch", False):
                self.refresh_status()
            return
        # The modal consumed the run: the preview no longer describes a file we
        # own, so the print action goes back to disabled.
        self.query_one("#print-button", Button).disabled = True
        self._unlock_slice_controls()
        self.query_one("#prepare-status", Static).update(outcome.message)
        if outcome.kind == PRINTED:
            self.app.open_monitor(expect_start=True)
        else:
            restore_focus_to_enabled(self, "#prepare-button", "#source-input", scroll_visible=False)
            self.call_after_refresh(partial(self._scroll_result_into_view, "#prepare-status"))
            if getattr(outcome, "ams_mismatch", False):
                self.refresh_status()

    # --- prepare ------------------------------------------------------------

    def _offer_model_site(self, site_name: str, raw: str) -> None:
        """A model-site link is never downloaded: offer the page, then ask for the downloaded file."""
        from bambu_cli.tui.screens.open_page import OpenPageModal

        apply_form_errors(self, [], "#source-error", _TRACKED_ERROR_IDS)
        self.app.push_screen(OpenPageModal(site_name), partial(self._model_site_answered, raw))

    def _model_site_answered(self, raw: str, open_it: bool | None) -> None:
        if self._left_screen:
            return
        if open_it:
            from bambu_cli.download import _normalize_url_input

            if not open_page_in_browser(self._deps.get_steps(), _normalize_url_input(raw.strip())):
                # The address stays in the box so it can be copied.
                self.app.notify("Could not open a browser. Open the page yourself.", severity="warning")
                self.query_one("#prepare-status", Static).update(
                    'Open the address in "Model source" in a browser yourself, download the file there, '
                    "then put its path in the box instead."
                )
                return
        source_input = self.query_one("#source-input", Input)
        source_input.value = ""
        self.query_one("#prepare-status", Static).update(
            'Download the file in your browser, then paste its path in "Model source" and press "Prepare".'
        )
        source_input.focus()

    def start_prepare(self) -> None:
        """Validate the source, check for multiple files if needed, then run the pipeline."""
        if self._preparing or self._fetching or self._inspecting:
            return
        raw = self.query_one("#source-input", Input).value
        site = model_site_for_source(raw)
        if site is not None:
            self._offer_model_site(site.name, raw)
            return
        source, error = validate_source(raw)
        if source is None:
            apply_form_errors(
                self,
                [("source-input", error or "Invalid source.")],
                "#source-error",
                _TRACKED_ERROR_IDS,
            )
            return
        apply_form_errors(self, [], "#source-error", _TRACKED_ERROR_IDS)
        if not self._capabilities.can_slice and source_requires_slicing(source):
            refusal = self._capabilities.slice_refusal or "Slicing is not supported for this printer model."
            apply_form_errors(
                self,
                [("source-input", refusal)],
                "#source-error",
                _TRACKED_ERROR_IDS,
            )
            self._invalidate_result(refusal, discard_workdir=True)
            return
        if self._needs_file_pick(source):
            self._start_catalog_inspect(source, next_action="prepare")
            return
        self._begin_prepare(source)

    def _begin_prepare(self, source: str) -> None:
        self._forget_other_pose(source)

        # A model fetched for this source (to pose it, or by the last prepare)
        # is sliced again instead of downloaded again.
        fetched = self._fetched_for(source)
        old_workdir = self._workdir
        if fetched is not None and self.result is None and old_workdir is not None:
            # Fetched to be posed, not sliced yet: slice it where it is.
            workdir = old_workdir
        else:
            # A previous run's temp workdir is dead the moment we start another
            # one. Create the new one on this side of the worker: the screen must
            # be able to delete it on unmount without waiting for a result that
            # may never arrive (Escape mid-prepare).
            workdir = make_workdir(prefix="bambu-tui-")
            if fetched is not None and old_workdir is not None:
                fetched = carry_fetched_model(fetched, old_workdir, workdir) or (
                    fetched if not under_workdir(fetched, old_workdir) else None
                )
            self._discard_workdir()
            self._workdir = workdir
            if fetched is not None:
                fetched_workdir = workdir if under_workdir(fetched, workdir) else None
                self._fetched = (source, self._selected_file, fetched, fetched_workdir)
        self.query_one("#print-button", Button).disabled = True
        self.query_one("#preview", Static).update("")
        self._clear_pose()

        self._preparing = True
        self._run_token += 1
        token = self._run_token
        control = OperationControl(on_progress=partial(self._on_worker_progress, token))
        self._active_control = control
        self._set_busy_controls(True)
        initial_stage = "Slicing" if (fetched is not None or not needs_fetch(source)) else "Downloading"
        self.query_one("#prepare-busy", BusyStatus).start(initial_stage)
        self.query_one("#prepare-status", Static).update("")
        self.call_after_refresh(partial(self._scroll_result_into_view, "#prepare-status"))
        chosen_tray = self.selected_tray() if self._has_feed_inventory else None
        selected_slot = chosen_tray.slot if chosen_tray is not None else None
        selected_ams_material = chosen_tray.material_type if chosen_tray is not None else None
        selected_external = self._has_feed_inventory and chosen_tray is None
        self.run_worker(
            partial(
                self._prepare_worker,
                token,
                workdir,
                source,
                self.selected_material(),
                self.selected_quality(),
                self.selected_supports(),
                self.overrides,
                self.orientation,
                fetched,
                self._selected_file,
                selected_slot,
                selected_ams_material,
                selected_external,
                control,
            ),
            thread=True,
            exclusive=True,
            group="prepare",
            exit_on_error=False,
        )

    def _prepare_worker(
        self,
        token: int,
        workdir: str,
        source: str,
        material: str,
        quality: str,
        supports: bool,
        overrides: SliceOverrides,
        orientation: Any = None,
        model_path: str | None = None,
        selected_file: str | None = None,
        selected_ams_slot: int | None = None,
        selected_ams_material: str | None = None,
        selected_external_spool: bool = False,
        control: OperationControl | None = None,
    ) -> None:
        pipeline = self._deps.get_pipeline()
        kwargs: dict[str, Any] = {
            "workdir": workdir,
            "source": source,
            "material": material,
            "quality": quality,
            "supports": supports,
            "overrides": overrides,
            "detected_material": self._detected_material,
            "detected_slot": self._detected_slot,
            "selected_ams_slot": selected_ams_slot,
            "selected_ams_material": selected_ams_material,
            "selected_external_spool": selected_external_spool,
            "orientation": orientation,
            "model_path": model_path,
        }
        if selected_file is not None:
            kwargs["selected_file"] = selected_file
        result = call_with_control(
            pipeline.prepare,
            self._args,
            control=control,
            **kwargs,
        )
        try:
            self.app.call_from_thread(self._apply_result, token, workdir, result)
        except RuntimeError:
            self._deps.get_pipeline().cleanup(result.state)
            self._deps.get_pipeline().cleanup_workdir(workdir)

    def _apply_result(self, token: int, workdir: str, result: PrepareResult) -> None:
        if self._left_screen or token != self._run_token:
            # The user left or cancelled while the pipeline ran: drop the
            # products of the stale run without touching a newer run.
            self._deps.get_pipeline().cleanup(result.state)
            self._deps.get_pipeline().cleanup_workdir(workdir)
            return
        self._preparing = False
        self._active_control = None
        self.query_one("#prepare-busy", BusyStatus).stop()
        self._set_busy_controls(False)
        status = self.query_one("#prepare-status", Static)
        preview = self.query_one("#preview", Static)
        if not result.ok:
            self.result = None
            if self._fetched is not None and not os.path.isfile(self._fetched[2]):
                self._fetched = None
            self.query_one("#print-button", Button).disabled = True
            status.update(result.error or "Preparing the model failed.")
            preview.update("")
            self._clear_pose()
            self._unlock_slice_controls()
            restore_focus_to_enabled(self, "#prepare-button", "#source-input", scroll_visible=False)
            # Stacked layout: the failure message lands below the fold exactly
            # like a success does, and a run that silently appears to do nothing
            # is the worse of the two.
            self.call_after_refresh(partial(self._scroll_result_into_view, "#prepare-status"))
            return
        self.result = result
        state = result.state
        if result.model_path and getattr(state, "source", None):
            fetched_workdir = state.workdir if under_workdir(result.model_path, state.workdir) else None
            self._fetched = (state.source, getattr(state, "selected_file", None), result.model_path, fetched_workdir)
        self.query_one("#print-button", Button).disabled = False
        # A pre-sliced .3mf/.gcode is printed as-is: no slicer runs, so slice
        # overrides cannot apply and the pose is fixed. Disable the doors
        # rather than pretend.
        presliced = not getattr(state, "sliced", False)
        self.query_one("#settings-button", Button).disabled = presliced
        self.query_one("#orient-button", Button).disabled = presliced
        if presliced:
            if self._capabilities.can_slice:
                self.query_one("#settings-summary", Static).update(_PRESLICED_SETTINGS_CAVEAT)
                self.query_one("#orient-summary", Static).update(_PRESLICED_ORIENT_CAVEAT)
            else:
                self._lock_slice_controls_for_capability()
            self._clear_pose()
        else:
            self._show_orientation()
            self._show_pose(getattr(state, "orientation_summary", None), result.model_path)
        status.update(self._ready_status_text())
        # A grid, not f"{label:<11}{value}": a wrapped value used to continue in
        # column 0 — inside the label column — so "Bambu Lab P1S, 0.4mm nozzle"
        # read as a "Printer" row plus a field called "nozzle".
        preview.update(summary_grid(result.rows))
        restore_focus_to_enabled(self, "#print-button", "#prepare-button", "#source-input", scroll_visible=False)
        # Stacked (narrow) layout: the results sit below the form, so scroll to
        # the action button at the bottom. In two-column mode when a pose picture
        # is shown, keep the status and pose picture anchored in view so 24-row
        # terminals never scroll the pose drawing above the fold.
        narrow = self.query_one("#prepare-columns").has_class("narrow")
        pose_shown = self.query_one("#pose-view").has_class("shown")
        scroll_target = "#prepare-status" if (not narrow and pose_shown) else "#print-button"
        self.call_after_refresh(partial(self._scroll_result_into_view, scroll_target))

    def _scroll_result_into_view(self, selector: str) -> None:
        """Bring the finished run on-screen (a no-op when nothing scrolls).

        On success the button is the last thing in the results column, so
        scrolling *it* into view brings the whole preview with it; on failure
        the message itself is the anchor, because it can be many lines long and
        scrolling to the button below it would leave its first line above the
        top of the screen.
        """
        if self._left_screen:
            return
        self.query_one(selector).scroll_visible(animate=False, immediate=True)


def _is_inconclusive_detection(inventory: AmsInventory) -> bool:
    """True when an AMS read failed or returned no inventory/material information."""
    return (
        not inventory.from_inventory
        and not inventory.trays
        and inventory.detected_material is None
        and inventory.detected_slot is None
    )


def _is_presliced_model(path: str) -> bool:
    """True for a local G-code or pre-sliced 3MF file whose orientation is fixed."""
    from bambu_cli.mesh.threemf import is_3mf_sliced

    lower = path.lower()
    if lower.endswith(".gcode.3mf"):
        return True
    ext = os.path.splitext(lower)[1]
    if ext in {".gcode", ".gco", ".g"}:
        return True
    return ext == ".3mf" and is_3mf_sliced(path)


def _pose_key(request: Any) -> tuple:
    """What makes two orientation requests slice the same pose (None is the default one)."""
    request = request or DEFAULT_REQUEST
    return (request.mode, request.face, tuple(request.rotations))


def _tray_radio_label(tray: AmsTrayOption) -> str:
    """Compact RadioButton label for one loaded classic AMS tray."""
    parts = [tray.label, display_safe(tray.material_type)]
    if tray.color:
        parts.append(f"#{tray.color}")
    if tray.remain is not None:
        parts.append(f"{tray.remain}%")
    label = " · ".join(parts)
    if tray.active:
        label += "  (active)"
    return label


def _material_label(name: str, *, detected: bool = False) -> str:
    """Radio-button label for a material, tagged when the AMS has it loaded."""
    tag = f"  {DETECTED_AMS_TAG}" if detected else ""
    return f"{name} — {MATERIAL_GUIDANCE[name]}{tag}"


def _pressed(radio_set: RadioSet, choices: list[str], default: str | None = None) -> str:
    """Return the chosen value of a radio set, falling back to a safe default."""
    index = radio_set.pressed_index
    if index is None or index < 0 or index >= len(choices):
        return default if default is not None else choices[0]
    return choices[index]
