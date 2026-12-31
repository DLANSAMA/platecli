from __future__ import annotations

"""Typed runtime context for command handlers.

``Settings.from_config`` is the canonical config parse: ``apply_config``
builds a ``RuntimeContext`` and installs it via ``set_current`` as the single
source of truth. Handlers read it through ``current_settings()`` /
``current_config()`` / ``current_simulation()``. There are no config-derived
module globals anymore — add fields to ``Settings`` here instead.
"""


from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


def _stream_host_port(camera_port: Any, default: str = "1985") -> str:
    """Extract the published host port from a docker ``-p`` spec for building the
    localhost streamer URL.

    Docker's form is ``[HOST:]HOSTPORT:CONTAINERPORT``: the container port is
    always the last colon field and the host port the one before it (this holds
    even for bracketed IPv6 hosts). Forms with no fixed host port — a bare
    container port (``"1984"``), an empty host port (``"127.0.0.1::1984"``), or a
    range (``"1985-1990:1984-1989"``) — are not derivable, so fall back to the
    documented default; users with such specs should set ``camera_stream_url``.
    """
    if not isinstance(camera_port, str):
        return default
    parts = camera_port.split(":")
    if len(parts) >= 2 and parts[-2].isdigit():
        return parts[-2]
    return default


_TRUE_WORDS = frozenset({"true", "1", "yes", "on"})
_FALSE_WORDS = frozenset({"false", "0", "no", "off", ""})


def _coerce_config_bool(key: str, value: Any, *, default: bool, unreadable: bool) -> bool:
    """Read a boolean config key strictly.

    ``bool()`` is wrong for hand-edited JSON: ``bool("false")`` is True. JSON
    booleans, the numbers 0/1 and the usual spellings (true/1/yes/on,
    false/0/no/off) are honoured; ``null`` means "not set" and gives ``default``. Anything else
    gives ``unreadable`` -- the safe side for that key -- and warns, so a
    security switch is never flipped by a value nobody meant.
    """
    if value is None:
        return default
    if value is True or value is False:
        return bool(value)
    if isinstance(value, int) and value in (0, 1):
        # JSON 0/1, consistent with the "0"/"1" strings below.
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in _TRUE_WORDS:
            return True
        if normalized in _FALSE_WORDS:
            return False
    from bambu_cli.logging_utils import logger

    logger.warning(
        f"⚠️  Ignoring non-boolean {key!r} value {value!r} in config; using {str(unreadable).lower()}. "
        f"Use a JSON boolean ({key}: true/false)."
    )
    return unreadable


def insecure_tls_reading(value: Any) -> bool | None:
    """How ``insecure_tls`` is read: True/False for a clear value, None when unreadable."""
    if value is True or value is False:
        return bool(value)
    if isinstance(value, str) and value.strip().lower() in _TRUE_WORDS | _FALSE_WORDS:
        return value.strip().lower() in _TRUE_WORDS
    return None


def _coerce_insecure_tls(value: Any) -> bool:
    """Strictly resolve the ``insecure_tls`` opt-out, failing CLOSED.

    ``insecure_tls`` is a security opt-*out*: any accidental truthiness disables
    TLS validation. A hand-edited ``"insecure_tls": "false"`` is a truthy
    ``str`` and would silently disable certificate validation while the user
    believes it is off. So only a clear true enables it; anything unreadable
    keeps validation on (and warns).
    """
    reading = insecure_tls_reading(value)
    if reading is not None:
        return reading
    from bambu_cli.logging_utils import logger

    logger.warning(
        f"⚠️  Ignoring non-boolean 'insecure_tls' value {value!r} in config; "
        "TLS certificate validation stays ENABLED. Use a JSON boolean "
        "(insecure_tls: true) to disable it deliberately."
    )
    return False


def camera_port_problem(value: Any) -> str | None:
    """Why ``value`` is not a usable ``camera_port`` (docker ``-p`` string or 1-65535 int), or None."""
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return f"{value!r} must be a port number (1-65535) or a docker port spec such as 127.0.0.1:1985:1984"
    if isinstance(value, int) and not 1 <= value <= 65535:
        return f"{value!r} is outside 1-65535"
    return None


def normalize_camera_port(value: Any, default: str) -> str:
    """A docker ``-p`` spec for ``value``; an int becomes a loopback-only mapping to the streamer's port 1984.

    An unusable value gives ``default`` rather than failing the whole config load.
    """
    if camera_port_problem(value):
        return default
    if isinstance(value, int):
        return f"127.0.0.1:{value}:1984"
    return str(value)


def _normalize_fingerprint(fp: str | None) -> str | None:
    """Normalize a pinned SHA-256 fingerprint (lowercase, separator-free)."""
    from bambu_cli.tlspin import normalize_fingerprint

    return normalize_fingerprint(fp)


def require_printer_model(settings: Settings | None = None, printer_name: str | None = None) -> Any:
    """Return the configured printer's model row, or raise ``ConfigError``.

    The one gate for slicing and starting prints: a printer model that is not
    set (or not one platecli knows) is refused before any download, slice or
    upload, never replaced with a default. Status, files, upload, pause and the
    like do not call this and keep working.
    """
    from bambu_cli.errors import ConfigError
    from bambu_cli.printer_models import model_refusal, resolve_model

    if settings is None:
        settings = current_settings()
    refusal = model_refusal(settings.printer_model)
    if refusal is not None:
        name = printer_name if printer_name is not None else get_current().printer_name
        if name:
            refusal += f" This is profile '{name}': plate setup --printer {name} --model <MODEL>."
        raise ConfigError(refusal)
    return resolve_model(settings.printer_model)


@dataclass
class Settings:
    """Typed snapshot of the printer/runtime configuration.

    Field defaults are the values an empty config resolves to.
    """

    printer_ip: str = "0.0.0.0"
    serial: str = "UNKNOWN"
    username: str = "bblp"
    mqtt_port: int = 8883
    insecure_tls: bool = False
    cert_fingerprint: str | None = None
    orca_slicer: str = ""
    profiles_dir: str = ""
    #: Empty means "not set": platecli never guesses a printer (see require_printer_model).
    printer_model: str = ""
    nozzle_size: str = "0.4"
    camera_image: str = "bambu_p1_streamer"
    camera_container_name: str = "bambu_camera"
    camera_port: str = "127.0.0.1:1985:1984"  # mirrors config.DEFAULT_CAMERA_PORT
    camera_stream_url: str = ""
    camera_direct_only: bool = False
    camera_allow_streamer: bool = False
    allow_private_ips: bool = False

    @classmethod
    def from_config(cls, cfg: dict[str, Any], *, printer_name: str | None = None) -> Settings:
        """Build a Settings from a config dict, using the same key names and
        parsing that ``bambu_cli.config.apply_config`` uses.
        """
        from bambu_cli.paths import expand_path as _expand_path

        cfg = cfg or {}

        default_orca = ""
        default_profiles = ""
        default_camera_port = "127.0.0.1:1985:1984"
        default_container = "bambu_camera"
        try:
            from bambu_cli import config as _config_mod

            default_orca = _config_mod._DEFAULT_ORCA or ""
            default_profiles = _config_mod._DEFAULT_PROFILES or ""
            default_camera_port = _config_mod.DEFAULT_CAMERA_PORT
            default_container = _config_mod.default_camera_container_name(printer_name)
        except Exception:
            pass

        from bambu_cli.errors import ConfigError

        raw_orca = cfg.get("orca_slicer", default_orca)
        if raw_orca is not None and not isinstance(raw_orca, str):
            raise ConfigError(f"config 'orca_slicer' must be a string, not {type(raw_orca).__name__}.")
        raw_profiles = cfg.get("profiles_dir", default_profiles)
        if raw_profiles is not None and not isinstance(raw_profiles, str):
            raise ConfigError(f"config 'profiles_dir' must be a string, not {type(raw_profiles).__name__}.")
        raw_fp = cfg.get("cert_fingerprint")
        if raw_fp is not None and not isinstance(raw_fp, str):
            raise ConfigError(f"config 'cert_fingerprint' must be a string, not {type(raw_fp).__name__}.")
        orca_slicer = _expand_path(raw_orca)
        profiles_dir = _expand_path(raw_profiles)
        raw_model = cfg.get("model", cfg.get("printer_model"))
        # Resolve product names ("A1 mini" -> "A1M"). A missing model stays empty
        # and an unrecognised name is kept as typed, never replaced with a
        # default: slicing and print start refuse both (see require_printer_model)
        # rather than producing G-code for a different printer.
        if raw_model is None or (isinstance(raw_model, str) and not raw_model.strip()):
            printer_model = ""
        else:
            try:
                from bambu_cli.config import resolve_printer_model

                printer_model = resolve_printer_model(raw_model) or str(raw_model).strip().upper()
            except ImportError:  # pragma: no cover -- config is always importable
                printer_model = str(raw_model).strip().upper()
        nozzle_size = str(cfg.get("nozzle", cfg.get("nozzle_size", "0.4")))
        camera_port = normalize_camera_port(cfg.get("camera_port", default_camera_port), default_camera_port)
        host_port = _stream_host_port(camera_port)
        camera_stream_url = cfg.get("camera_stream_url", f"http://localhost:{host_port}/api/frame.jpeg?src=p1s")
        raw_container = cfg.get("camera_container_name")
        camera_container_name = (
            raw_container.strip() if isinstance(raw_container, str) and raw_container.strip() else default_container
        )

        return cls(
            # A non-string address keeps the placeholder; `config validate` reports it.
            printer_ip=cfg["printer_ip"] if isinstance(cfg.get("printer_ip"), str) else "0.0.0.0",
            serial=cfg.get("serial", "UNKNOWN"),
            username=cfg.get("username", "bblp"),
            mqtt_port=cfg.get("mqtt_port", 8883),
            # Strict, fail-CLOSED coercion: a JSON string ("false"/"no"/…) must
            # NOT sneak through truthy and disable TLS validation. The camera
            # switches below use the same strict reader.
            insecure_tls=_coerce_insecure_tls(cfg.get("insecure_tls", False)),
            cert_fingerprint=raw_fp,
            orca_slicer=orca_slicer,
            profiles_dir=profiles_dir,
            printer_model=printer_model,
            nozzle_size=nozzle_size,
            camera_image=cfg.get("camera_image", "bambu_p1_streamer"),
            camera_container_name=camera_container_name,
            camera_port=camera_port,
            camera_stream_url=camera_stream_url,
            # Deliberately a sticky config key (unlike allow_private_ips below): it is a
            # security opt-in, so an unreadable value keeps it ON.
            camera_direct_only=_coerce_config_bool(
                "camera_direct_only", cfg.get("camera_direct_only"), default=False, unreadable=True
            ),
            # Sticky opt-in for the unpinned Docker streamer. It used bool(), so
            # "camera_allow_streamer": "false" turned the unpinned path ON; an
            # unreadable value now keeps it OFF.
            camera_allow_streamer=_coerce_config_bool(
                "camera_allow_streamer", cfg.get("camera_allow_streamer"), default=False, unreadable=False
            ),
            # Always false from config: private-IP downloads are a per-invocation
            # CLI override only (``--allow-private-ips``), never a sticky config key.
            allow_private_ips=False,
        )


@dataclass
class RuntimeContext:
    """Typed bundle of the state a command needs to run.

    Installed via ``set_current`` (by ``main`` and by tests) and read back
    through the ``current_*`` accessors below; it is the source of truth for
    per-run configuration.
    """

    settings: Settings = field(default_factory=Settings)
    config: dict[str, Any] = field(default_factory=dict)
    raw_config: dict[str, Any] = field(default_factory=dict)
    printer_name: str | None = None
    printer_explicit: bool = False
    simulation: bool = False
    json_mode: bool = False
    config_path: Path | None = None
    last_error: dict | None = None
    _printer: Any = field(default=None, repr=False, compare=False)

    def printer(self) -> Any:
        """Return a cached printer built by the installed printer factory.

        ``bambu_cli.printer`` registers the default factory on import (rank 35
        downward into this rank-20 module). Tests inject a fake via
        ``set_printer_factory``.
        """
        if self._printer is not None:
            return self._printer
        if _printer_factory is None:
            raise RuntimeError("No printer factory installed on RuntimeContext.")
        self._printer = _printer_factory(self)
        return self._printer

    @classmethod
    def for_request(cls, args: Any = None) -> RuntimeContext:
        """Return the installed RuntimeContext for the current command.

        ``json_mode`` is refreshed from ``args`` when provided. Handlers use the
        ``ctx = ctx or RuntimeContext.for_request(args)`` idiom so they work both
        under ``main`` (which installs the context) and when called directly.
        """
        ctx = get_current()
        if args is not None:
            from bambu_cli.argutils import explicit_printer_from_args as _explicit_printer_from_args
            from bambu_cli.jsonio import json_mode_requested as _json_mode_requested

            ctx.json_mode = _json_mode_requested(args)
            cli_printer = _explicit_printer_from_args(args)
            if cli_printer is not None:
                ctx.printer_name = cli_printer
                ctx.printer_explicit = True
        return ctx


_printer_factory: Callable[[RuntimeContext], Any] | None = None


def set_printer_factory(factory: Callable[[RuntimeContext], Any] | None) -> None:
    """Install (or, with ``None``, clear) the process printer factory."""
    global _printer_factory
    _printer_factory = factory


def get_printer_factory() -> Callable[[RuntimeContext], Any] | None:
    """Return the installed printer factory, or ``None`` if none is registered."""
    return _printer_factory


_current: RuntimeContext | None = None


def get_current() -> RuntimeContext:
    """Return the active RuntimeContext, installing a default one if none has
    been set yet (so library/test callers that never ran ``main()`` still get
    a usable, mutable context).
    """
    global _current
    if _current is None:
        _current = RuntimeContext()
    return _current


def set_current(ctx: RuntimeContext | None) -> None:
    """Set (or, with ``None``, clear) the process-wide current RuntimeContext."""
    global _current
    _current = ctx


# --- Runtime config accessors ------------------------------------------------
# The single funnel through which handlers read runtime config, backed by the
# installed RuntimeContext (see get_current).


def current_settings() -> Settings:
    """Typed settings for the active run."""
    return get_current().settings


def current_config() -> dict[str, Any]:
    """Effective (resolved) config dict for the active run."""
    return dict(get_current().config)


def current_raw_config() -> dict[str, Any]:
    """Raw on-disk config dict for the active run."""
    ctx = get_current()
    return dict(ctx.raw_config) if ctx.raw_config else dict(ctx.config)


def current_printer_name() -> str | None:
    """Name of the active printer profile, or None for flat single-printer config."""
    return get_current().printer_name


def current_simulation() -> bool:
    """Whether the active run is in simulation mode."""
    return get_current().simulation
