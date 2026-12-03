"""The Bambu Lab printers platecli knows, one row each.

Adding a printer is one row in ``PRINTER_MODELS``. Everything that depends on
the model reads it from here: the OrcaSlicer preset names, how the camera is
captured, which URL starts a print, and whether platecli may slice for the
printer or start prints on it.

A model that is not in the table is refused rather than guessed: G-code built
for another printer's bed and start sequence can drive the head into the frame.

Rank 10: pure data, stdlib only, imports nothing from the package.
"""

from __future__ import annotations

from dataclasses import dataclass

__all__ = [
    "PRINTER_MODELS",
    "PrinterModel",
    "get_model",
    "model_for_product_name",
    "resolve_model",
    "supported_models_text",
]


@dataclass(frozen=True)
class PrinterModel:
    """What platecli needs to know about one printer model.

    ``key`` is the value ``config.json`` stores: upper case, no spaces
    (``"H2DPRO"``). ``full_name`` is OrcaSlicer's machine name, so the machine
    preset is ``machine/<full_name> <nozzle> nozzle.json``. ``token`` ends the
    names of its process presets (``0.20mm Standard @BBL <token>``); it differs
    from the key only for the H2D Pro (``H2DP``).
    """

    key: str
    full_name: str
    token: str
    #: 2 for dual-nozzle printers. platecli slices and starts prints only on
    #: single-nozzle printers: the dual-nozzle ones need a per-nozzle AMS mapping
    #: that platecli does not build yet.
    nozzles: int
    #: True: the camera is read with the direct port-6000 TLS grab (P1/A1
    #: class). False: it streams RTSP on port 322 (X1 class) and needs the
    #: opt-in Docker streamer.
    direct_camera: bool
    #: True: print start points at ``file:///sdcard/...``. Newer firmware
    #: refuses that (error 0500_4002 on the P2S) and wants ``ftp:///...``.
    sdcard_url: bool
    #: Run on real hardware by the maintainer. Everything else speaks the same
    #: LAN protocols but is unverified.
    hardware_tested: bool = False
    #: The oldest OrcaSlicer whose bundled profiles include this printer.
    min_orca: str | None = None

    @property
    def dual_nozzle(self) -> bool:
        return self.nozzles > 1

    @property
    def short_name(self) -> str:
        """``"H2D Pro"`` for ``"Bambu Lab H2D Pro"``."""
        prefix = "Bambu Lab "
        return self.full_name[len(prefix) :] if self.full_name.startswith(prefix) else self.full_name


def _row(key, full_name, token, nozzles, direct_camera, sdcard_url, hardware_tested=False, min_orca=None):
    return key, PrinterModel(key, full_name, token, nozzles, direct_camera, sdcard_url, hardware_tested, min_orca)


# Camera and URL facts for the 2025 printers come from the open-source
# ha-bambulab and Bambuddy clients and OrcaSlicer 2.5's profiles, not from
# hardware platecli has run on.
PRINTER_MODELS: dict[str, PrinterModel] = dict(
    [
        _row("P1P", "Bambu Lab P1P", "P1P", 1, True, True, hardware_tested=True),
        _row("P1S", "Bambu Lab P1S", "P1S", 1, True, True, hardware_tested=True),
        _row("X1C", "Bambu Lab X1 Carbon", "X1C", 1, False, True),
        _row("X1", "Bambu Lab X1", "X1", 1, False, True),
        _row("X1E", "Bambu Lab X1E", "X1E", 1, False, True),
        _row("A1", "Bambu Lab A1", "A1", 1, True, True),
        _row("A1M", "Bambu Lab A1 mini", "A1M", 1, True, True),
        _row("P2S", "Bambu Lab P2S", "P2S", 1, False, False, min_orca="2.5.0"),
        _row("H2S", "Bambu Lab H2S", "H2S", 1, False, False, min_orca="2.5.0"),
        _row("A2L", "Bambu Lab A2L", "A2L", 1, True, False, min_orca="2.5.0"),
        _row("H2D", "Bambu Lab H2D", "H2D", 2, False, False, min_orca="2.5.0"),
        _row("H2DPRO", "Bambu Lab H2D Pro", "H2DP", 2, False, False, min_orca="2.5.0"),
        _row("H2C", "Bambu Lab H2C", "H2C", 2, False, False, min_orca="2.5.0"),
        _row("X2D", "Bambu Lab X2D", "X2D", 2, False, False, min_orca="2.5.0"),
    ]
)

# Other spellings people type, keyed by their squashed form (see resolve_model).
# "A1 mini" is the printer's own name and once fell through to the P1P profile.
_ALIASES = {
    "A1MINI": "A1M",
    "X1CARBON": "X1C",
    "H2DP": "H2DPRO",
}


def _squash(raw: str) -> str:
    squashed = "".join(ch for ch in raw.upper() if ch not in " -_")
    if squashed.startswith("BAMBULAB"):
        squashed = squashed[len("BAMBULAB") :]
    return squashed


def resolve_model(raw: object) -> PrinterModel | None:
    """The model ``raw`` names, or ``None``.

    Case, spaces, hyphens, underscores and a ``Bambu Lab`` prefix are ignored,
    so ``"h2d pro"``, ``"Bambu Lab H2D Pro"`` and ``"H2DPRO"`` all resolve.
    Never guesses: anything else is ``None``.
    """
    if not isinstance(raw, str):
        return None
    squashed = _squash(raw)
    key = squashed if squashed in PRINTER_MODELS else _ALIASES.get(squashed)
    return PRINTER_MODELS.get(key) if key else None


def get_model(key: object) -> PrinterModel | None:
    """The row for an exact ``config.json`` key, or ``None``."""
    return PRINTER_MODELS.get(key) if isinstance(key, str) else None


def model_for_product_name(name: object) -> PrinterModel | None:
    """The model whose OrcaSlicer ``full_name`` equals ``name`` (case-insensitive).

    Firmware that reports ``product_name`` in ``get_version`` uses these same
    names (``"Bambu Lab H2D Pro"``); older firmware does not report one.
    """
    if not isinstance(name, str):
        return None
    wanted = " ".join(name.split()).casefold()
    for model in PRINTER_MODELS.values():
        if model.full_name.casefold() == wanted:
            return model
    return None


def supported_models_text() -> str:
    """``"P1P, P1S, ..."`` for messages."""
    return ", ".join(PRINTER_MODELS)


def dual_nozzle_slice_refusal(printer_model) -> str | None:
    """Why platecli will not slice for ``printer_model``, or ``None``.

    The one message behind ``plate slice`` and the job pipeline's slice refusal.
    """
    model = get_model(printer_model)
    if model is None or not model.dual_nozzle:
        return None
    return (
        f"platecli can't slice for the {model.short_name} yet: it is a dual-nozzle printer and "
        "platecli only builds single-nozzle jobs. Slice it in Bambu Studio or OrcaSlicer; "
        "plate status, plate upload and plate snapshot still work."
    )
