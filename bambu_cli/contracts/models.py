"""The published ``--json`` contracts, one dataclass per schema.

These generate ``docs/schemas/*.json``. Edit a model, run
``python scripts/gen_schemas.py``, commit both — CI fails if they disagree.

Field order here is the key order in the emitted payload, so keep ``status``
and ``command`` first: agents pattern-match on those.

``Literal`` pins a value the command always emits (it becomes ``const`` in the
schema, which is what lets a consumer dispatch on ``status``). A field typed
``X | None`` with a ``None`` default is optional and omitted when unset unless
it is named in ``keep_none``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, ClassVar, Literal

from bambu_cli.contracts.base import Contract, spec

# ---------------------------------------------------------------------------
# Nested structures. These are not published on their own; they are inlined
# into the parent schema so each file stays self-contained.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RemoteFile:
    """One entry in the `files` listing."""

    name: str
    path: str


@dataclass(frozen=True)
class CatalogFile:
    """One entry in a `--list-files` catalog (Printables model or ZIP archive)."""

    index: int = spec(required=True, minimum=1)
    name: str = spec(required=True, min_length=1)
    format: str = spec(required=True, min_length=1)
    size_bytes: int = spec(required=True, minimum=0)
    default: bool = spec(required=True, default=False)
    archive_path: str | None = None


@dataclass(frozen=True)
class PreflightCheck:
    """One `preflight` result row."""

    status: str
    name: str
    message: str
    detail: dict[str, Any] | None = None


@dataclass(frozen=True)
class PrinterProfileSummary:
    """One configured printer profile in `plate config list --json`."""

    name: str
    default: bool
    printer_ip: str | None = None
    model: str | None = None
    nozzle: str | None = None
    access_code_storage: Literal["file", "inline", "none"] | None = None


@dataclass(frozen=True)
class ProcessSettings:
    """The `slice --list-settings` process group: key count and an example of each."""

    count: int
    settings: dict[str, Any] = spec(
        required=True,
        default_factory=dict,
        description="Map of process setting key to a representative/example value.",
    )


@dataclass(frozen=True)
class FilamentSettings:
    """The `slice --list-settings` filament group: key count and an example of each."""

    count: int
    settings: dict[str, Any] = spec(
        required=True,
        default_factory=dict,
        description="Map of filament setting key to a representative/example value.",
    )


@dataclass(frozen=True)
class Orientation:
    """How the model was stood on the bed before slicing (``slice``, ``job``, ``orient``, ``preview``)."""

    mode: str = spec(
        required=True,
        default="keep",
        description="auto (best-ranked face), keep (the file's own pose) or face (--face N). "
        "keep with a warning: auto could not read the file, so it was sliced as exported.",
    )
    changed: bool = spec(required=True, default=False, description="True when platecli rotated the model.")
    turned: str | None = spec(
        default=None,
        description="The turn from the file's pose in words, e.g. '90° about X'; null when it lies as exported.",
    )
    rotation: list[list[float]] | None = spec(
        default=None, description="3x3 rotation applied to the file's coordinates (v' = R·v), row by row."
    )
    face: int | None = spec(
        default=None, description="Ranked face (1-based, as 'plate orient' lists them) the model lies on, if any."
    )
    rotations: list[str] = spec(
        default_factory=list, description="--rotate steps applied after the face, in order, e.g. ['x=90']."
    )
    presliced: bool | None = spec(default=None, description="True for a pre-sliced 3MF: its pose is never changed.")
    height_mm: float | None = None
    size_mm: list[float] | None = None
    bed_contact_mm2: float | None = spec(default=None, description="Area of the model resting on the bed.")
    overhang_mm2: float | None = spec(default=None, description="Down-facing area steeper than 45° past vertical.")
    stable: bool | None = spec(default=None, description="Whether its centre of mass sits over what touches the bed.")
    warning: str | None = spec(
        default=None,
        description="Say this to the person: the kept pose rests on a point or an edge, or auto could not run.",
    )

    @classmethod
    def from_summary(cls, summary: dict[str, Any] | None) -> Orientation | None:
        return None if summary is None else cls(**summary)


@dataclass(frozen=True)
class OrientFace:
    """One pose in ``plate orient``'s ranking."""

    face: int | None = spec(default=None, description="1-based rank; absent for the as-exported pose.")
    down: list[float] = spec(
        default_factory=list, description="Direction in the model file's frame that ends up facing the bed."
    )
    height_mm: float = 0.0
    size_mm: list[float] = spec(default_factory=list)
    bed_contact_mm2: float = 0.0
    overhang_mm2: float = 0.0
    stable: bool = False
    rotation: list[list[float]] = spec(
        default_factory=list, description="3x3 row-major rotation applied to the model as exported."
    )


@dataclass(frozen=True)
class AmsTray:
    slot: int | None = None
    type: str | None = None
    color: str | None = None
    remain: int | None = None
    empty: bool | None = None
    active: bool | None = None


@dataclass(frozen=True)
class AmsUnit:
    id: int | None = None
    humidity: int | None = None
    temp: float | None = None
    trays: list[AmsTray] | None = None


@dataclass(frozen=True)
class AmsState:
    keep_none: ClassVar[frozenset[str]] = frozenset({"external_tray"})

    active_tray: int | None = None
    units: list[AmsUnit] | None = None
    external_tray: AmsTray | None = None


@dataclass(frozen=True)
class PrinterState:
    """Normalised printer state under `status.printer`."""

    gcode_state: str | None = None
    mc_percent: float | None = None
    bed_temper: float | None = None
    bed_target_temper: float | None = None
    nozzle_temper: float | None = None
    nozzle_target_temper: float | None = None
    cooling_fan_speed: float | None = None
    wifi_signal: str | None = None
    sw_ver: str | None = None
    hw_ver: str | None = None


# ---------------------------------------------------------------------------
# Shared envelopes
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OkEnvelope(Contract):
    """Minimum shape every successful command shares."""

    schema_name: ClassVar[str] = "ok_envelope"
    schema_title: ClassVar[str] = "platecli JSON ok envelope"

    status: str
    command: str = spec(required=True, min_length=1)


@dataclass(frozen=True)
class ErrorEnvelope(Contract):
    """Minimum shape every failed command shares.

    ``next_command`` is the recovery hint agents follow; ``detail`` carries the
    failing sub-command's own error payload when a pipeline stage failed.
    """

    schema_name: ClassVar[str] = "error_envelope"
    schema_title: ClassVar[str] = "platecli JSON error envelope"
    keep_none: ClassVar[frozenset[str]] = frozenset({"next_command"})

    status: Literal["error"]
    command: str = spec(required=True, min_length=1)
    exit_code: int = spec(required=True)
    error: str = spec(required=True)
    failed_step: str | None = None
    printer_error_code: int | None = None
    printer_error_code_hex: str | None = None
    next_command: list[str] | None = None
    detail: dict[str, Any] | None = None


# ---------------------------------------------------------------------------
# Printer commands
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Status(Contract):
    schema_name: ClassVar[str] = "status"
    schema_title: ClassVar[str] = "platecli status success envelope"
    schema_description: ClassVar[str] = (
        "JSON output of `plate status --json`. Guaranteed printer fields live under `printer` "
        "(never flattened onto the envelope). Firmware extras stay on `printer` as additional "
        "properties. `ams` is the normalised tray view for --ams-mapping."
    )
    keep_none: ClassVar[frozenset[str]] = frozenset({"ams", "developer_mode"})

    status: Literal["ok"]
    command: Literal["status"]
    printer: PrinterState | None = spec(
        default=None,
        required=True,
        description=(
            "Complete printer state. Merged from the MQTT report topic and guaranteed to be a full "
            "snapshot, never a partial delta; the command fails with exit code 6 rather than emitting "
            "an incomplete object. Extra firmware keys stay here, not on the envelope."
        ),
        requires_keys=("gcode_state", "mc_percent", "bed_temper", "nozzle_temper"),
    )
    ams: AmsState | None = spec(
        default=None,
        description="Normalised AMS trays and external spool for --ams-mapping; null when the printer has no AMS.",
    )
    developer_mode: bool | None = spec(
        default=None,
        description=(
            "Whether the printer's report asks for signed LAN commands. false: Developer Mode is off, so "
            "status works but print starts and controls are refused or dropped. true: the report shows no "
            "authorization requirement (Developer Mode is on, or the firmware does not ask for it). null: the printer's "
            "report does not say (the firmware did not report it)."
        ),
    )


@dataclass(frozen=True)
class StatusEvent(Contract):
    """One NDJSON line from ``status --monitor --json``."""

    schema_name: ClassVar[str] = "status_event"
    schema_title: ClassVar[str] = "platecli status --monitor NDJSON event"

    event: Literal["update", "terminal"]
    command: Literal["status"]
    gcode_state: str
    mc_percent: int


@dataclass(frozen=True)
class Light(Contract):
    schema_name: ClassVar[str] = "light"
    schema_title: ClassVar[str] = "platecli light success envelope"

    status: Literal["light_changed"]
    command: Literal["light"]
    action: Literal["on", "off"]
    changed: bool


@dataclass(frozen=True)
class Pause(Contract):
    schema_name: ClassVar[str] = "pause"
    schema_title: ClassVar[str] = "platecli pause success or confirmation envelope"

    status: Literal["paused", "confirmation_required"]
    command: Literal["pause"]
    paused: bool
    next_command: list[str] | None = None


@dataclass(frozen=True)
class Resume(Contract):
    schema_name: ClassVar[str] = "resume"
    schema_title: ClassVar[str] = "platecli resume success or confirmation envelope"

    status: Literal["resumed", "confirmation_required"]
    command: Literal["resume"]
    resumed: bool
    next_command: list[str] | None = None


@dataclass(frozen=True)
class Stop(Contract):
    schema_name: ClassVar[str] = "stop"
    schema_title: ClassVar[str] = "platecli stop success or confirmation envelope"

    status: Literal["stopped", "confirmation_required"]
    command: Literal["stop"]
    stopped: bool
    next_command: list[str] | None = None


@dataclass(frozen=True)
class Gcode(Contract):
    schema_name: ClassVar[str] = "gcode"
    schema_title: ClassVar[str] = "platecli gcode success or confirmation envelope"

    status: str
    command: Literal["gcode"]
    gcode: str
    sent: bool
    next_command: list[str] | None = None


@dataclass(frozen=True)
class AmsStatus(Contract):
    schema_name: ClassVar[str] = "ams_status"
    schema_title: ClassVar[str] = "platecli ams status success envelope"

    keep_none: ClassVar[frozenset[str]] = frozenset({"ams"})

    status: Literal["ok"]
    command: Literal["ams"]
    ams: AmsState | None = None


@dataclass(frozen=True)
class AmsSet(Contract):
    schema_name: ClassVar[str] = "ams_set"
    schema_title: ClassVar[str] = "platecli ams set success envelope"

    status: Literal["ams_filament_set"]
    command: Literal["ams"]
    unit: int
    slot: int
    tray_type: str
    set: bool
    applied: bool = False


@dataclass(frozen=True)
class AmsChange(Contract):
    schema_name: ClassVar[str] = "ams_change"
    schema_title: ClassVar[str] = "platecli ams change success or confirmation envelope"

    status: Literal["ams_tray_changed", "confirmation_required"]
    command: Literal["ams"]
    changed: bool
    #: True when the printer's report confirmed the effect; AMS commands carry
    #: no MQTT ack, so read-back is the verification. False means sent but not
    #: yet observed (feeding can take a while).
    applied: bool = False
    next_command: list[str] | None = None


@dataclass(frozen=True)
class AmsRetryLoad(Contract):
    """Runout recovery: `ams_control` `resume` — the printer auto-matches a backup spool."""

    schema_name: ClassVar[str] = "ams_retry_load"
    schema_title: ClassVar[str] = "platecli ams retry-load success or confirmation envelope"

    status: Literal["ams_retry_load", "confirmation_required"]
    command: Literal["ams"]
    #: True when the printer went back to printing (the auto-match fed a
    #: backup spool). Read-back verified, as AMS commands carry no MQTT ack.
    resumed: bool
    applied: bool = False
    next_command: list[str] | None = None


@dataclass(frozen=True)
class Files(Contract):
    schema_name: ClassVar[str] = "files"
    schema_title: ClassVar[str] = "platecli files listing envelope"

    status: Literal["ok"]
    command: Literal["files"]
    count: int = spec(required=True, minimum=0)
    files: list[RemoteFile] = spec(required=True, default_factory=list)


@dataclass(frozen=True)
class Delete(Contract):
    schema_name: ClassVar[str] = "delete"
    schema_title: ClassVar[str] = "platecli delete success or confirmation envelope"

    status: str
    command: Literal["delete"]
    file: str
    deleted: bool
    next_command: list[str] | None = None


@dataclass(frozen=True)
class Upload(Contract):
    schema_name: ClassVar[str] = "upload"
    schema_title: ClassVar[str] = "platecli upload success or dry-run envelope"

    status: Literal["uploaded", "dry_run_ok"]
    command: Literal["upload"]
    file: str
    remote_name: str
    bytes: int = spec(required=True, minimum=0)
    uploaded: bool = spec(required=True)
    size_verified: bool | None = spec(
        default=None,
        description="False when the printer did not report SIZE after STOR; True when SIZE matched.",
    )


@dataclass(frozen=True)
class Print(Contract):
    schema_name: ClassVar[str] = "print"
    schema_title: ClassVar[str] = "platecli print success or confirmation envelope"

    status: str
    command: Literal["print"]
    file: str
    printed: bool | None = None
    dry_run: bool | None = None
    next_command: list[str] | None = None
    plate: int | None = spec(default=None, description="Plate of the 3MF sent to print (Metadata/plate_<n>.gcode).")


@dataclass(frozen=True)
class Snapshot(Contract):
    schema_name: ClassVar[str] = "snapshot"
    schema_title: ClassVar[str] = "platecli snapshot success envelope"

    status: Literal["saved"]
    command: Literal["snapshot"]
    output: str = spec(required=True, min_length=1)
    size_bytes: int = spec(required=True)
    captured_at: str = spec(
        required=True,
        description="ISO-8601 UTC timestamp of capture (e.g. 2026-07-24T19:15:30Z)",
    )
    sha256: str = spec(
        required=True,
        description="Hex SHA-256 digest of the captured JPEG bytes; use to verify a capture is new",
    )
    method: str | None = None
    camera_image: str | None = None
    docker_container: str | None = None


# ---------------------------------------------------------------------------
# Local commands
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Download(Contract):
    schema_name: ClassVar[str] = "download"
    schema_title: ClassVar[str] = "platecli download success envelope"
    keep_none: ClassVar[frozenset[str]] = frozenset({"normalized_source"})

    status: Literal["downloaded"]
    command: Literal["download"]
    source: str
    normalized_source: str | None = None
    download_url: str = spec(required=True, default="")
    path: str = spec(required=True, min_length=1, default="")
    filename: str = spec(required=True, min_length=1, default="")
    bytes: int = spec(required=True, default=0)
    archive_entry: str | None = None
    size_verified: bool | None = spec(
        default=None,
        description="Set on FTPS printer downloads when SIZE was checked; omitted for HTTP downloads.",
    )


@dataclass(frozen=True)
class FileList(Contract):
    """``download --list-files`` / ``job --list-files`` / ``send --list-files``."""

    schema_name: ClassVar[str] = "file_list"
    schema_title: ClassVar[str] = "platecli --list-files catalog envelope"
    schema_description: ClassVar[str] = (
        "Lists all supported model/print files inside a Printables model page or ZIP archive. "
        "Pass any entry's name, archive_path, or 1-based index to --file."
    )

    status: Literal["ok"]
    command: Literal["download", "job", "send"]
    action: Literal["list_files"]
    source: str = spec(required=True, min_length=1)
    source_kind: Literal["printables", "zip", "file"] = spec(required=True)
    count: int = spec(required=True, minimum=0)
    files: list[CatalogFile] = spec(required=True, default_factory=list)
    title: str | None = None


@dataclass(frozen=True)
class Slice(Contract):
    schema_name: ClassVar[str] = "slice"
    schema_title: ClassVar[str] = "platecli slice success envelope"

    status: Literal["sliced"]
    command: Literal["slice"]
    file: str = spec(required=True, min_length=1)
    path: str = spec(required=True, min_length=1)
    filename: str = spec(required=True, min_length=1)
    bytes: int = spec(required=True)
    step_converted: bool = spec(required=True)
    orientation: Orientation | None = None
    quality: str | None = spec(
        default=None,
        description="Normalized quality preset or layer height requested for slicing.",
    )
    layer_height: str | None = spec(
        default=None,
        description="Resolved layer height from the selected process profile (e.g. '0.20mm').",
    )
    process_profile: str | None = spec(
        default=None,
        description="Resolved OrcaSlicer process profile name used for slicing.",
    )
    filament_profile: str | None = spec(
        default=None,
        description="Resolved OrcaSlicer filament profile name used for slicing.",
    )


@dataclass(frozen=True)
class Orient(Contract):
    """``orient``: the faces a model can lie on, ranked, and the pose the flags pick."""

    schema_name: ClassVar[str] = "orient"
    schema_title: ClassVar[str] = "platecli orient envelope"
    schema_description: ClassVar[str] = (
        "Ranked poses for laying a model on the bed. Face 1 is what --orient auto uses; pass --face N to "
        "slice/job to use another. Nothing is sliced or written."
    )

    status: Literal["ok"]
    command: Literal["orient"]
    file: str = spec(required=True, min_length=1)
    format: str = spec(required=True, default="stl", description="stl, obj or 3mf.")
    triangles: int = spec(required=True, default=0)
    objects: int = spec(required=True, default=1)
    as_exported: OrientFace | None = spec(required=True, default=None)
    faces: list[OrientFace] = spec(required=True, default_factory=list)
    selected: Orientation | None = spec(required=True, default=None)
    rotation: list[list[float]] = spec(
        required=True, default_factory=list, description="The selected pose's 3x3 row-major rotation."
    )


@dataclass(frozen=True)
class Preview(Contract):
    """``preview``: a PNG sheet of the selected pose and the ranked faces."""

    schema_name: ClassVar[str] = "preview"
    schema_title: ClassVar[str] = "platecli preview envelope"

    status: Literal["ok"]
    command: Literal["preview"]
    file: str = spec(required=True, min_length=1)
    output: str = spec(required=True, min_length=1, default="")
    width: int = spec(required=True, default=0)
    height: int = spec(required=True, default=0)
    faces_shown: int = spec(required=True, default=0)
    selected: Orientation | None = spec(required=True, default=None)


@dataclass(frozen=True)
class SliceListSettings(Contract):
    """``slice --list-settings``: the full OrcaSlicer key surface."""

    schema_name: ClassVar[str] = "slice_list_settings"
    schema_title: ClassVar[str] = "platecli slice --list-settings result envelope"
    schema_description: ClassVar[str] = (
        "Discovery output listing every settable OrcaSlicer process/filament setting. Agents read this to learn the override vocabulary, then drive it via --set / --set-filament / --settings-json."
    )

    status: Literal["ok"]
    command: Literal["slice"]
    action: Literal["list_settings"]
    profiles_dir: str | None = None
    process: ProcessSettings | None = spec(required=True, default=None)
    filament: FilamentSettings | None = spec(required=True, default=None)


@dataclass(frozen=True)
class Version(Contract):
    """``--version``. The one strict schema: nothing else may appear."""

    schema_name: ClassVar[str] = "version"
    schema_title: ClassVar[str] = "platecli --version envelope"
    additional_properties: ClassVar[bool] = False

    status: Literal["ok"]
    command: Literal["version"]
    version: str = spec(required=True, min_length=1)


# ---------------------------------------------------------------------------
# Setup / diagnostics
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Setup(Contract):
    """``setup`` reports *whether* things are configured, never their values."""

    schema_name: ClassVar[str] = "setup"
    schema_title: ClassVar[str] = "platecli setup summary envelope"
    schema_description: ClassVar[str] = (
        "Reports whether each setting is configured rather than its value, so the summary stays safe to paste into a bug report. The access code itself is never included; access_code_storage says only where it lives."
    )
    keep_none: ClassVar[frozenset[str]] = frozenset({"model", "nozzle"})

    status: Literal["configured"]
    command: Literal["setup"]
    config_path: str
    printer_ip_configured: bool
    serial_configured: bool
    access_code_storage: Literal["file", "inline"]
    model: str | None = None
    nozzle: str | None = None
    orca_slicer_configured: bool = spec(required=True, default=False)
    profiles_dir_configured: bool = spec(required=True, default=False)
    cert_fingerprint_configured: bool = spec(required=True, default=False)
    insecure_tls: bool = spec(required=True, default=False)
    access_code_file: str | None = None
    printer: str | None = None


@dataclass(frozen=True)
class ConfigCmd(Contract):
    schema_name: ClassVar[str] = "config_cmd"
    schema_title: ClassVar[str] = "platecli config show/validate/list/use/remove envelope"

    status: str
    command: Literal["config"]
    action: Literal["show", "validate", "list", "use", "remove"]
    config_path: str | None = None
    config: dict[str, Any] | None = None
    exit_code: int | None = None
    ok: bool | None = None
    errors: int | None = None
    warnings: int | None = None
    strict: bool | None = None
    checks: list[Any] | None = None
    printer: str | None = None
    default_printer: str | None = None
    printers: list[PrinterProfileSummary] | None = None
    removed: str | None = None
    remaining_printers: list[str] | None = None


@dataclass(frozen=True)
class Preflight(Contract):
    schema_name: ClassVar[str] = "preflight"
    schema_title: ClassVar[str] = "platecli preflight result envelope"

    status: str
    command: Literal["preflight"]
    checks: list[PreflightCheck] = spec(required=True, default_factory=list)


@dataclass(frozen=True)
class MigrateAccessCode(Contract):
    schema_name: ClassVar[str] = "migrate_access_code"
    schema_title: ClassVar[str] = "platecli setup --migrate-access-code envelope"
    schema_description: ClassVar[str] = (
        "Result of moving an inline access_code out of config.json into a separate secret file. "
        "Never includes the access code value itself."
    )

    status: Literal["migrated", "noop", "error"]
    command: Literal["migrate-access-code"]
    config_path: str | None = None
    access_code_file: str | None = None
    reason: str | None = None
    printer: str | None = None


@dataclass(frozen=True)
class Doctor(Contract):
    schema_name: ClassVar[str] = "doctor"
    schema_title: ClassVar[str] = "platecli doctor result envelope"
    keep_none: ClassVar[frozenset[str]] = frozenset({"certificate_fingerprint", "developer_mode", "reported_model"})

    status: str
    command: Literal["doctor"]
    checks: list[Any] | None = None
    certificate_fingerprint: str | None = None
    printer_reachable: bool | None = None
    developer_mode: bool | None = spec(
        default=None,
        description=(
            "Whether the printer's MQTT report asks for signed LAN commands. false: Developer Mode is off "
            "(print starts and controls are refused or dropped; doctor still exits 0). true: the report shows "
            "no authorization requirement. "
            "null: the report does not say (the firmware did not report it)."
        ),
    )
    reported_model: str | None = spec(
        default=None,
        description=(
            "The model key (for example H2DPRO) the printer's get_version reply names, or null when the "
            "firmware reports no recognisable product name."
        ),
    )
    slicer_ready: bool | None = spec(
        default=None,
        description=(
            "Whether OrcaSlicer and its BBL profiles are ready for slicing. false does not fail doctor "
            "because pre-sliced .gcode and .gcode.3mf files still print without OrcaSlicer."
        ),
    )
    slicer_warning: str | None = spec(
        default=None,
        description="Diagnostic message (including install steps) when OrcaSlicer or its profiles are missing.",
    )


# ---------------------------------------------------------------------------
# Orchestrated / interactive
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class JobOk(Contract):
    schema_name: ClassVar[str] = "job_ok"
    schema_title: ClassVar[str] = "platecli job/send success or dry-run envelope"

    status: str
    command: str = spec(required=True, min_length=1)
    steps: dict[str, Any] | None = None
    source: str | None = None
    local_path: str | None = None
    remote_path: str | None = None
    size_verified: bool | None = spec(
        default=None,
        description="False when the printer omitted FTPS SIZE after upload.",
    )
    print_started: bool | None = None
    dry_run: bool | None = None
    copies_ignored: bool | None = None
    plate: int | None = spec(default=None, description="Plate of a pre-sliced 3MF chosen for printing.")
    plan_fingerprint: str | None = spec(
        default=None,
        description=(
            "SHA-256 of the canonical plan (printer, source, local file content, slice and print options). "
            "Pass it to --expect-plan on the real run to refuse if anything changed since review."
        ),
    )
    orientation: Orientation | None = spec(default=None, description="How a sliced model was stood on the bed.")


@dataclass(frozen=True)
class JobError(Contract):
    """``job``/``send`` failure: the error envelope plus pipeline progress.

    The extra fields say how far the pipeline got before failing, so an agent
    can resume rather than restart.
    """

    schema_name: ClassVar[str] = "job_error"
    schema_title: ClassVar[str] = "platecli job/send error envelope (summary + error fields)"
    keep_none: ClassVar[frozenset[str]] = frozenset(
        {
            "source",
            "normalized_source",
            "downloaded_path",
            "extracted_path",
            "archive_entry",
            "printable_path",
            "remote_name",
            "workdir",
            "next_command",
            # null when the print command was sent but never acknowledged:
            # the printer may be printing, so neither true nor false is known.
            "printed",
        }
    )

    status: Literal["error"]
    command: str = spec(required=True, min_length=1)
    exit_code: int = spec(required=True)
    error: str = spec(required=True)
    failed_step: str = spec(required=True, min_length=1)
    printer_error_code: int | None = None
    printer_error_code_hex: str | None = None
    source: str | None = None
    normalized_source: str | None = None
    downloaded_path: str | None = None
    extracted_path: str | None = None
    archive_entry: str | None = None
    printable_path: str | None = None
    remote_name: str | None = None
    printed: bool | None = None
    uploaded: bool | None = None
    dry_run: bool | None = None
    upload_only: bool | None = None
    workdir: str | None = None
    next_command: list[str] | None = None
    would_download: bool | None = None
    would_extract: bool | None = None
    would_slice: bool | None = None
    would_upload: bool | None = None
    would_print: bool | None = None
    copies_ignored: bool | None = None
    plan_fingerprint: str | None = None


@dataclass(frozen=True)
class Tui(Contract):
    """``tui`` is a full-screen Textual UI: ``--json`` only ever reports refusal.

    Same shape as :class:`Go` — both are human-only front-ends with no machine
    contract (AGENTS.md), so the only payload either can emit is the refusal.
    """

    schema_name: ClassVar[str] = "tui"
    schema_title: ClassVar[str] = "platecli tui error envelope (interactive command; --json always errors)"

    status: Literal["error"]
    command: Literal["tui"]
    exit_code: Literal[5]
    error: str = spec(required=True, min_length=1)
    failed_step: Literal["parse"] = spec(required=True, default="parse")


@dataclass(frozen=True)
class Go(Contract):
    """``go`` is an interactive wizard: ``--json`` only ever reports refusal."""

    schema_name: ClassVar[str] = "go"
    schema_title: ClassVar[str] = "platecli go error envelope (interactive command; --json always errors)"

    status: Literal["error"]
    command: Literal["go"]
    exit_code: Literal[5]
    error: str = spec(required=True, min_length=1)
    failed_step: Literal["parse"] = spec(required=True, default="parse")
