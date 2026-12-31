"""Read the geometry of a 3MF package and rewrite its build-item placement.

Only what orientation needs: the meshes, the component tree, the ``<build>``
items and their transforms. Everything else in the package (Bambu/Orca project
settings, per-object settings, paint data, thumbnails) is copied through
byte-for-byte when the placement is rewritten, so the project keeps its settings.

XML is parsed with expat and refused outright if it declares a DTD or an entity,
which rules out entity-expansion bombs; every zip member is size-checked first.
"""

from __future__ import annotations

import math
import re
import zipfile
from array import array
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import IO
from xml.parsers import expat

from bambu_cli.constants import MAX_3MF_ARCHIVE_BYTES
from bambu_cli.mesh.formats import MAX_MODEL_FILE_BYTES
from bambu_cli.mesh.geometry import IDENTITY, MAX_TRIANGLES, Matrix, Mesh, MeshError, Vec3, apply, matmul
from bambu_cli.ziputil import (
    DEFAULT_CHUNK_BYTES,
    MAX_3MF_PART_BYTES,
    ZIP_READ_ERRORS,
    BoundedZipStream,
    ZipBudget,
    ZipSizeLimitError,
    format_byte_limit,
    open_bounded_member,
)

ROOT_MODEL_DEFAULT = "3D/3dmodel.model"
_MODEL_REL_TYPE = "http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"
_UNITS_MM = {
    "micron": 0.001,
    "millimeter": 1.0,
    "centimeter": 10.0,
    "inch": 25.4,
    "foot": 304.8,
    "meter": 1000.0,
}
_MAX_COMPONENT_DEPTH = 16
_MAX_COMPONENT_VISITS = 100_000
_MAX_RELS_BYTES = 1024 * 1024
_MAX_SETTINGS_BYTES = 16 * 1024 * 1024
# Element caps counted while a model part is parsed, so a small archive cannot
# make the parser build millions of records before anything else looks at them.
_MAX_OBJECTS = 100_000
_MAX_COMPONENTS = 100_000
_MAX_BUILD_ITEMS = 10_000
# 3MF object types that are real geometry (the slicer imports these two as well).
_GEOMETRY_OBJECT_TYPES = frozenset({None, "model", "other"})
# The only part subtype in the project settings that is printed geometry.
_MODEL_PART_SUBTYPE = "normal_part"

Affine = tuple[Matrix, Vec3]
IDENTITY_AFFINE: Affine = (IDENTITY, (0.0, 0.0, 0.0))


def compose(a: Affine, b: Affine) -> Affine:
    """Apply ``b`` first, then ``a``."""
    ra, ta = a
    rb, tb = b
    moved = apply(ra, tb)
    return matmul(ra, rb), (moved[0] + ta[0], moved[1] + ta[1], moved[2] + ta[2])


def parse_transform(text: str | None) -> Affine:
    """3MF's 12-number row-vector matrix (``x' = [x y z 1] M``) as ``(R, t)``."""
    if text is None or not text.strip():
        return IDENTITY_AFFINE
    try:
        m = [float(v) for v in text.split()]
    except ValueError as exc:
        raise MeshError(f"Malformed 3MF transform {text[:80]!r}.") from exc
    if len(m) != 12:
        raise MeshError(f"Malformed 3MF transform {text[:80]!r}: expected 12 numbers.")
    if not all(math.isfinite(v) for v in m):
        raise MeshError(f"Non-finite 3MF transform {text[:80]!r}.")
    rot: Matrix = ((m[0], m[3], m[6]), (m[1], m[4], m[7]), (m[2], m[5], m[8]))
    return rot, (m[9], m[10], m[11])


def format_transform(affine: Affine) -> str:
    """Inverse of :func:`parse_transform`."""
    r, t = affine
    values = [r[0][0], r[1][0], r[2][0], r[0][1], r[1][1], r[2][1], r[0][2], r[1][2], r[2][2], t[0], t[1], t[2]]
    return " ".join(_fmt(v) for v in values)


def _fmt(v: float) -> str:
    if abs(v) < 1e-12:
        return "0"
    text = f"{v:.9f}".rstrip("0").rstrip(".")
    return text if text not in ("-0", "") else "0"


@dataclass
class _Object:
    xs: array[float] = field(default_factory=lambda: array("d"))
    ys: array[float] = field(default_factory=lambda: array("d"))
    zs: array[float] = field(default_factory=lambda: array("d"))
    tris: array[int] = field(default_factory=lambda: array("q"))
    components: list[tuple[str, str, Affine]] = field(default_factory=list)
    kind: str | None = None  # the 3MF ``type`` attribute; None when absent


@dataclass
class _ParseCounts:
    """What may still be read from every model part together."""

    vertices: int
    objects: int
    components: int
    items: int

    @classmethod
    def full(cls) -> _ParseCounts:
        return cls(MAX_TRIANGLES * 3, _MAX_OBJECTS, _MAX_COMPONENTS, _MAX_BUILD_ITEMS)


@dataclass
class _FlattenBudget:
    triangles: int
    vertices: int
    visits: int


@dataclass(frozen=True)
class BuildItem:
    objectid: str
    transform: Affine  # in the model's own unit
    printable: bool


@dataclass
class ThreeMF:
    """The world-space geometry of a 3MF's build plus what a rewrite needs."""

    mesh: Mesh  # every build item, in millimetres, world coordinates
    items: list[BuildItem]
    unit_mm: float
    root_path: str
    item_meshes: list[Mesh]


class _Rejected(Exception):
    pass


def _local(name: str) -> str:
    return name.rsplit(":", 1)[-1]


def _attr(attrs: dict[str, str], wanted: str) -> str | None:
    if wanted in attrs:
        return attrs[wanted]
    for key, value in attrs.items():
        if _local(key) == wanted:
            return value
    return None


def _safe_parser() -> expat.XMLParserType:
    parser = expat.ParserCreate()
    parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)

    def refuse(*_args: object) -> None:
        raise _Rejected("DTDs and entity declarations are not allowed in a 3MF model.")

    parser.StartDoctypeDeclHandler = refuse
    parser.EntityDeclHandler = refuse
    parser.UnparsedEntityDeclHandler = refuse
    parser.ExternalEntityRefHandler = refuse  # type: ignore[assignment]
    return parser


def _size_limit_error(exc: ZipSizeLimitError, *, copying: bool = False) -> MeshError:
    if exc.cumulative:
        verb = "copying" if copying else "reading"
        return MeshError(
            f"The 3MF exceeds the {format_byte_limit(exc.limit)} total decompressed size limit "
            f"while {verb} {exc.member}."
        )
    if copying:
        return MeshError(f"{exc.member} inside the 3MF is too large to copy.")
    return MeshError(f"{exc.member} inside the 3MF is larger than {format_byte_limit(exc.limit)}.")


def _open_member(
    zf: zipfile.ZipFile,
    name: str,
    limit: int,
    *,
    budget: ZipBudget | None = None,
) -> BoundedZipStream:
    try:
        info = zf.getinfo(name)
    except KeyError as exc:
        raise MeshError(f"The 3MF is missing {name}.") from exc
    try:
        return open_bounded_member(zf, info, limit, budget=budget)
    except ZipSizeLimitError as exc:
        raise _size_limit_error(exc) from exc
    except ZIP_READ_ERRORS as exc:
        raise MeshError(f"Could not read {name} from the 3MF: {exc}") from exc


def _root_model_path(zf: zipfile.ZipFile, *, budget: ZipBudget | None = None) -> str:
    names = set(zf.namelist())
    if "_rels/.rels" in names:
        try:
            with _open_member(zf, "_rels/.rels", _MAX_RELS_BYTES, budget=budget) as fh:
                text = fh.read().decode("utf-8", "replace")
        except ZipSizeLimitError as exc:
            raise _size_limit_error(exc) from exc
        except ZIP_READ_ERRORS as exc:
            raise MeshError(f"Could not read _rels/.rels from the 3MF: {exc}") from exc
        for match in re.finditer(r"<Relationship\b[^>]*>", text):
            tag = match.group(0)
            rel_type = re.search(r'\bType="([^"]*)"', tag)
            target = re.search(r'\bTarget="([^"]*)"', tag)
            if rel_type and target and rel_type.group(1) == _MODEL_REL_TYPE:
                path = target.group(1).lstrip("/")
                if path in names:
                    return path
    if ROOT_MODEL_DEFAULT in names:
        return ROOT_MODEL_DEFAULT
    raise MeshError("Not a 3MF model: no 3D model part found.")


class _PartParser:
    """Streams one ``.model`` part into ``_Object`` records."""

    def __init__(self, part: str, budget: list[int], counts: _ParseCounts | None = None) -> None:
        self.part = part
        self.budget = budget  # [triangles still allowed], shared across parts
        self.counts = counts if counts is not None else _ParseCounts.full()
        self.objects: dict[str, _Object] = {}
        self.items: list[BuildItem] = []
        self.unit = "millimeter"
        self._current: _Object | None = None
        self._in_build = False
        self._parser: expat.XMLParserType | None = None
        self._flush_triangles: Callable[[], None] | None = None
        self._flush_vertices: Callable[[], None] | None = None

    def _enter_vertices(self, parser: expat.XMLParserType, name: str, obj: _Object) -> None:
        prefix, sep, _ = name.rpartition(":")
        vertex_tag = f"{prefix}:vertex" if sep else "vertex"
        xs_append = obj.xs.append
        ys_append = obj.ys.append
        zs_append = obj.zs.append
        to_float = float
        is_finite = math.isfinite
        part = self.part
        start_handler = self.start
        counts = self.counts
        remaining = counts.vertices

        def flush() -> None:
            counts.vertices = remaining

        self._flush_vertices = flush

        def vertex_start(tag_name: str, attrs: dict[str, str]) -> None:
            nonlocal remaining
            if tag_name == vertex_tag or _local(tag_name) == "vertex":
                remaining -= 1
                if remaining < 0:
                    raise MeshError(
                        f"The 3MF has more than {MAX_TRIANGLES * 3:,} vertices; platecli will not orient a mesh that large."
                    )
                try:
                    x = to_float(attrs["x"])
                    y = to_float(attrs["y"])
                    z = to_float(attrs["z"])
                except (KeyError, ValueError) as exc:
                    raise MeshError(f"Malformed vertex in {part}.") from exc
                if not (is_finite(x) and is_finite(y) and is_finite(z)):
                    raise MeshError(f"Non-finite vertex coordinate in {part}.")
                xs_append(x)
                ys_append(y)
                zs_append(z)
                return
            counts.vertices = remaining
            self._flush_vertices = None
            parser.StartElementHandler = start_handler
            start_handler(tag_name, attrs)

        parser.StartElementHandler = vertex_start

    def _enter_triangles(self, parser: expat.XMLParserType, name: str, obj: _Object) -> None:
        prefix, sep, _ = name.rpartition(":")
        tri_tag = f"{prefix}:triangle" if sep else "triangle"
        tris_append = obj.tris.append
        to_int = int
        part = self.part
        budget = self.budget
        remaining = budget[0]
        start_handler = self.start

        def flush() -> None:
            budget[0] = remaining

        self._flush_triangles = flush

        def triangle_start(tag_name: str, attrs: dict[str, str]) -> None:
            nonlocal remaining
            if tag_name == tri_tag or _local(tag_name) == "triangle":
                try:
                    v1 = to_int(attrs["v1"])
                    v2 = to_int(attrs["v2"])
                    v3 = to_int(attrs["v3"])
                except (KeyError, ValueError) as exc:
                    budget[0] = remaining
                    self._flush_triangles = None
                    raise MeshError(f"Malformed triangle in {part}.") from exc
                remaining -= 1
                if remaining < 0:
                    budget[0] = remaining
                    self._flush_triangles = None
                    raise MeshError(
                        f"The 3MF has more than {MAX_TRIANGLES:,} triangles; platecli will not orient a mesh that large."
                    )
                try:
                    tris_append(v1)
                    tris_append(v2)
                    tris_append(v3)
                except OverflowError as exc:  # an index too big for a 64-bit array
                    budget[0] = remaining
                    self._flush_triangles = None
                    raise MeshError(f"Malformed triangle in {part}.") from exc
                return
            budget[0] = remaining
            self._flush_triangles = None
            parser.StartElementHandler = start_handler
            start_handler(tag_name, attrs)

        parser.StartElementHandler = triangle_start

    def _spend(self, field_name: str, label: str) -> None:
        left = getattr(self.counts, field_name) - 1
        setattr(self.counts, field_name, left)
        if left < 0:
            limit = {"objects": _MAX_OBJECTS, "components": _MAX_COMPONENTS, "items": _MAX_BUILD_ITEMS}[field_name]
            raise MeshError(f"The 3MF has more than {limit:,} {label}; platecli will not orient a model this complex.")

    def start(self, name: str, attrs: dict[str, str]) -> None:
        tag = _local(name)
        obj = self._current
        parser = self._parser
        if tag == "vertices" and obj is not None and parser is not None:
            self._enter_vertices(parser, name, obj)
        elif tag == "triangles" and obj is not None and parser is not None:
            self._enter_triangles(parser, name, obj)
        elif tag == "object":
            obj_id = _attr(attrs, "id")
            if obj_id is None:
                raise MeshError(f"An object in {self.part} has no id.")
            self._spend("objects", "objects")
            self._current = _Object(kind=_attr(attrs, "type"))
            self.objects[obj_id] = self._current
        elif tag == "component" and obj is not None:
            ref = _attr(attrs, "objectid")
            if ref is None:
                raise MeshError(f"A component in {self.part} has no objectid.")
            self._spend("components", "components")
            path = _attr(attrs, "path")
            target = path.lstrip("/") if path else self.part
            obj.components.append((target, ref, parse_transform(_attr(attrs, "transform"))))
        elif tag == "build":
            self._current = None
            self._in_build = True
            if parser is not None:
                prefix, sep, _ = name.rpartition(":")
                build_tag = f"{prefix}:build" if sep else "build"

                def end_build(tag_name: str) -> None:
                    if tag_name == build_tag or _local(tag_name) == "build":
                        self._in_build = False
                        parser.EndElementHandler = None

                parser.EndElementHandler = end_build
        elif tag == "item" and self._in_build:
            ref = _attr(attrs, "objectid")
            if ref is None:
                raise MeshError("A 3MF build item has no objectid.")
            self._spend("items", "build items")
            printable = (_attr(attrs, "printable") or "1").strip() not in ("0", "false")
            self.items.append(BuildItem(ref, parse_transform(_attr(attrs, "transform")), printable))
        elif tag == "model":
            self.unit = attrs.get("unit", "millimeter")

    def parse(self, fh: IO[bytes] | BoundedZipStream) -> None:
        parser = _safe_parser()
        self._parser = parser
        parser.StartElementHandler = self.start
        try:
            while True:
                chunk = fh.read(DEFAULT_CHUNK_BYTES)
                if not chunk:
                    break
                parser.Parse(chunk, False)
            parser.Parse(b"", True)
        except _Rejected as exc:
            raise MeshError(str(exc)) from exc
        except expat.ExpatError as exc:
            raise MeshError(f"{self.part} is not well-formed XML: {exc}") from exc
        except ZipSizeLimitError as exc:
            raise _size_limit_error(exc) from exc
        except ZIP_READ_ERRORS as exc:
            raise MeshError(f"Could not read {self.part} from the 3MF: {exc}") from exc
        finally:
            if self._flush_triangles is not None:
                self._flush_triangles()
                self._flush_triangles = None
            if self._flush_vertices is not None:
                self._flush_vertices()
                self._flush_vertices = None
            self._parser = None


# The one pattern for a sliced plate member: a canonical plate number (1-9999, no
# leading zeros), so a member name cannot carry a number too long to be a plate.
# Always use ``fullmatch``.
PLATE_GCODE_RE = re.compile(r"Metadata/plate_([1-9][0-9]{0,3})\.gcode")


def plate_number(member_name: str) -> int | None:
    """The plate number of a ``Metadata/plate_<n>.gcode`` member name, or None for any other name."""
    match = PLATE_GCODE_RE.fullmatch(member_name.replace("\\", "/"))
    return int(match.group(1)) if match else None


def inspect_3mf(
    path: str,
    *,
    archive_check: Callable[[zipfile.ZipFile], str | None] | None = None,
) -> tuple[bool, list[int], str | None]:
    """Inspect a 3MF archive in a single ``ZipFile`` open.

    Returns ``(is_unsliced, plates, check_result)`` where ``plates`` are sorted
    plate numbers matching ``Metadata/plate_<n>.gcode``, ``is_unsliced`` is True
    when the archive holds a readable root model with no sliced plates, and
    ``check_result`` is the result of ``archive_check(zf)`` when sliced plates
    exist and ``archive_check`` is provided (otherwise ``None``).
    """
    try:
        with zipfile.ZipFile(path) as zf:
            plate_set: set[int] = set()
            for name in zf.namelist():
                number = plate_number(name)
                if number is not None:
                    plate_set.add(number)
            plates = sorted(plate_set)
            if plates:
                check_result = archive_check(zf) if archive_check is not None else None
                return False, plates, check_result
            try:
                _root_model_path(zf)
                return True, [], None
            except MeshError:
                return False, [], None
    except (OSError, zipfile.BadZipFile):
        return False, [], None


def is_3mf_sliced(path: str) -> bool:
    """True when the package carries sliced G-code (``Metadata/plate_<n>.gcode``)."""
    try:
        with zipfile.ZipFile(path) as zf:
            return any(plate_number(n) is not None for n in zf.namelist())
    except (OSError, zipfile.BadZipFile):
        return False


def is_unsliced_3mf(path: str) -> bool:
    """True for a readable 3MF that holds a model but no sliced G-code: a project to slice."""
    try:
        with zipfile.ZipFile(path) as zf:
            if any(plate_number(n) is not None for n in zf.namelist()):
                return False
            _root_model_path(zf)
            return True
    except (OSError, zipfile.BadZipFile, MeshError):
        return False


SETTINGS_MEMBER = "Metadata/model_settings.config"


def _part_subtypes(zf: zipfile.ZipFile, budget: ZipBudget) -> dict[str, dict[str, str]]:
    """``{object id: {part id: subtype}}`` from the project settings, or ``{}`` when there are none.

    A part's id is the ``objectid`` of the component that carries its mesh.
    Subtypes are ``normal_part``, ``negative_part``, ``modifier_part``,
    ``support_blocker``, ``support_enforcer`` and a few seam kinds.
    """
    if SETTINGS_MEMBER not in set(zf.namelist()):
        return {}
    try:
        with _open_member(zf, SETTINGS_MEMBER, _MAX_SETTINGS_BYTES, budget=budget) as fh:
            raw = fh.read()
    except ZipSizeLimitError as exc:
        raise _size_limit_error(exc) from exc
    except ZIP_READ_ERRORS as exc:
        raise MeshError(f"Could not read {SETTINGS_MEMBER} from the 3MF: {exc}") from exc
    found: dict[str, dict[str, str]] = {}
    stack: list[str] = []
    current: list[dict[str, str] | None] = [None]

    def start(name: str, attrs: dict[str, str]) -> None:
        tag = _local(name)
        if tag == "object" and len(stack) == 1:
            obj_id = _attr(attrs, "id")
            current[0] = found.setdefault(obj_id, {}) if obj_id is not None else None
        elif tag == "part" and stack and stack[-1] == "object" and current[0] is not None:
            part_id = _attr(attrs, "id")
            if part_id is not None:
                current[0][part_id] = _attr(attrs, "subtype") or _MODEL_PART_SUBTYPE
        stack.append(tag)

    def end(_name: str) -> None:
        stack.pop()

    parser = _safe_parser()
    parser.StartElementHandler = start
    parser.EndElementHandler = end
    try:
        parser.Parse(raw, True)
    except (_Rejected, expat.ExpatError):
        return {}  # unreadable settings: fall back to counting every part
    return found


def load_3mf(path: str) -> ThreeMF:
    try:
        zf = zipfile.ZipFile(path)
    except ZIP_READ_ERRORS as exc:
        raise MeshError(f"Not a readable 3MF (zip) file: {exc}") from exc
    archive_budget = ZipBudget(MAX_3MF_ARCHIVE_BYTES)
    with zf:
        root = _root_model_path(zf, budget=archive_budget)
        subtypes = _part_subtypes(zf, archive_budget)
        budget = [MAX_TRIANGLES]
        counts = _ParseCounts.full()
        parts: dict[str, _PartParser] = {}

        def part(name: str) -> _PartParser:
            if name not in parts:
                parser = _PartParser(name, budget, counts)
                with _open_member(zf, name, MAX_3MF_PART_BYTES, budget=archive_budget) as fh:
                    parser.parse(fh)
                parts[name] = parser
            return parts[name]

        root_part = part(root)
        unit_mm = _UNITS_MM.get(root_part.unit)
        if unit_mm is None:
            raise MeshError(f"Unknown 3MF unit {root_part.unit!r}.")
        if not root_part.items:
            raise MeshError("The 3MF has no build items (nothing is placed on the plate).")

        item_meshes: list[Mesh] = []
        flatten_budget = _FlattenBudget(
            triangles=MAX_TRIANGLES,
            vertices=MAX_TRIANGLES * 3,
            visits=_MAX_COMPONENT_VISITS,
        )
        for item in root_part.items:
            xs: list[float] = []
            ys: list[float] = []
            zs: list[float] = []
            tris: list[int] = []
            _flatten(
                part,
                root,
                item.objectid,
                item.transform,
                xs,
                ys,
                zs,
                tris,
                depth=0,
                seen=(),
                budget=flatten_budget,
                subtypes=subtypes,
            )
            if unit_mm != 1.0:
                item_meshes.append(
                    Mesh(
                        array("d", [v * unit_mm for v in xs]),
                        array("d", [v * unit_mm for v in ys]),
                        array("d", [v * unit_mm for v in zs]),
                        array("l", tris),
                    )
                )
            else:
                item_meshes.append(Mesh(array("d", xs), array("d", ys), array("d", zs), array("l", tris)))

    merged = _merge(item_meshes)
    if merged.triangle_count == 0:
        raise MeshError("The 3MF build holds no triangles.")
    return ThreeMF(merged, list(root_part.items), unit_mm, root, item_meshes)


def _flatten(
    part_of: Callable[[str], _PartParser],
    part_name: str,
    obj_id: str,
    affine: Affine,
    xs: list[float],
    ys: list[float],
    zs: list[float],
    tris: list[int],
    *,
    depth: int,
    seen: tuple[tuple[str, str], ...],
    budget: _FlattenBudget,
    subtypes: dict[str, dict[str, str]],
) -> None:
    budget.visits -= 1
    if budget.visits < 0:
        raise MeshError(
            f"The 3MF component tree exceeds {_MAX_COMPONENT_VISITS:,} component visits; "
            "platecli will not orient a model this complex."
        )
    key = (part_name, obj_id)
    if depth > _MAX_COMPONENT_DEPTH or key in seen:
        raise MeshError("The 3MF component tree is cyclic or too deep.")
    obj = part_of(part_name).objects.get(obj_id)
    if obj is None:
        raise MeshError(f"The 3MF refers to object {obj_id} in {part_name}, which does not exist.")
    if obj.kind not in _GEOMETRY_OBJECT_TYPES:
        return  # a support, surface or solid-support object is not part of the print
    if obj.tris:
        budget.triangles -= len(obj.tris) // 3
        if budget.triangles < 0:
            raise MeshError(
                f"The 3MF has more than {MAX_TRIANGLES:,} triangles; platecli will not orient a mesh that large."
            )
        count = len(obj.xs)
        budget.vertices -= count
        if budget.vertices < 0:
            raise MeshError(
                f"The 3MF has more than {MAX_TRIANGLES * 3:,} vertices; platecli will not orient a mesh that large."
            )
        obj_tris = obj.tris
        if min(obj_tris) < 0 or max(obj_tris) >= count:
            raise MeshError(f"A triangle in object {obj_id} refers to a vertex that does not exist.")
        base = len(xs)
        if affine == IDENTITY_AFFINE:
            xs.extend(obj.xs)
            ys.extend(obj.ys)
            zs.extend(obj.zs)
        else:
            rot, (tx, ty, tz) = affine
            if rot == IDENTITY:
                xs.extend([x + tx for x in obj.xs] if tx else obj.xs)
                ys.extend([y + ty for y in obj.ys] if ty else obj.ys)
                zs.extend([z + tz for z in obj.zs] if tz else obj.zs)
            else:
                (r00, r01, r02), (r10, r11, r12), (r20, r21, r22) = rot
                xs_append = xs.append
                ys_append = ys.append
                zs_append = zs.append
                for x, y, z in zip(obj.xs, obj.ys, obj.zs, strict=True):
                    xs_append(r00 * x + r01 * y + r02 * z + tx)
                    ys_append(r10 * x + r11 * y + r12 * z + ty)
                    zs_append(r20 * x + r21 * y + r22 * z + tz)
        if base == 0:
            tris.extend(obj_tris)
        else:
            tris.extend([idx + base for idx in obj_tris])
    # A project lists each component of a top-level object as a part with a subtype;
    # only ``normal_part`` is printed geometry (not a modifier, negative volume or support).
    part_subtypes = subtypes.get(obj_id, {}) if depth == 0 else {}
    for comp_part, comp_id, comp_affine in obj.components:
        if part_subtypes.get(comp_id, _MODEL_PART_SUBTYPE) != _MODEL_PART_SUBTYPE:
            continue
        _flatten(
            part_of,
            comp_part,
            comp_id,
            compose(affine, comp_affine),
            xs,
            ys,
            zs,
            tris,
            depth=depth + 1,
            seen=(*seen, key),
            budget=budget,
            subtypes=subtypes,
        )


def _merge(meshes: list[Mesh]) -> Mesh:
    if len(meshes) == 1:
        return meshes[0]
    out = Mesh.empty()
    for m in meshes:
        base = len(out.xs)
        out.xs.extend(m.xs)
        out.ys.extend(m.ys)
        out.zs.extend(m.zs)
        out.tris.extend(i + base for i in m.tris)
    return out


_ITEM_TAG = re.compile(r"<(?:[A-Za-z_][\w.-]*:)?item\b[^>]*>")
_BUILD_SPAN = re.compile(r"<(?:[A-Za-z_][\w.-]*:)?build\b[^>]*>.*?</(?:[A-Za-z_][\w.-]*:)?build>", re.S)
_TRANSFORM_ATTR = re.compile(r'(\stransform\s*=\s*)(["\'])(.*?)\2', re.S)


def rewrite_item_transforms(src: str, dst: str, root_path: str, transforms: dict[int, Affine]) -> None:
    """Copy ``src`` to ``dst`` with build item ``i``'s transform replaced.

    A targeted text edit of the ``<build>`` section rather than an XML
    round-trip: re-serialising would rename namespace prefixes, which the
    Bambu/Orca loaders are not obliged to accept.
    """
    try:
        zin = zipfile.ZipFile(src)
    except ZIP_READ_ERRORS as exc:
        raise MeshError(f"Not a readable 3MF (zip) file: {exc}") from exc
    archive_budget = ZipBudget(MAX_3MF_ARCHIVE_BYTES)
    with zin:
        try:
            with _open_member(zin, root_path, MAX_3MF_PART_BYTES, budget=archive_budget) as fh:
                raw = fh.read()
        except ZipSizeLimitError as exc:
            raise _size_limit_error(exc) from exc
        except ZIP_READ_ERRORS as exc:
            raise MeshError(f"Could not read {root_path} from the 3MF: {exc}") from exc
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise MeshError(f"{root_path} is not UTF-8 text.") from exc
        build = _BUILD_SPAN.search(text)
        if build is None:
            raise MeshError("The 3MF has no <build> section to rewrite.")
        counter = [0]

        def edit(match: re.Match[str]) -> str:
            index = counter[0]
            counter[0] += 1
            tag = match.group(0)
            if index not in transforms:
                return tag
            value = format_transform(transforms[index])
            if _TRANSFORM_ATTR.search(tag):
                return _TRANSFORM_ATTR.sub(lambda m: f"{m.group(1)}{m.group(2)}{value}{m.group(2)}", tag, count=1)
            head = re.match(r"<(?:[A-Za-z_][\w.-]*:)?item\b", tag)
            assert head is not None  # noqa: S101 -- _ITEM_TAG guarantees the prefix
            return f'{tag[: head.end()]} transform="{value}"{tag[head.end() :]}'

        new_build = _ITEM_TAG.sub(edit, build.group(0))
        if counter[0] <= max(transforms, default=-1):
            raise MeshError("The 3MF build has fewer items than expected.")
        new_text = text[: build.start()] + new_build + text[build.end() :]
        with zipfile.ZipFile(dst, "w") as zout:
            for info in zin.infolist():
                if info.filename == root_path:
                    zout.writestr(info, new_text.encode("utf-8"), compress_type=zipfile.ZIP_DEFLATED)
                elif info.is_dir():
                    zout.writestr(info, b"")
                else:
                    out_info = zipfile.ZipInfo(info.filename, date_time=info.date_time)
                    out_info.compress_type = info.compress_type
                    out_info.external_attr = info.external_attr
                    try:
                        with (
                            open_bounded_member(zin, info, MAX_MODEL_FILE_BYTES, budget=archive_budget) as src_fh,
                            zout.open(out_info, "w") as dst_fh,
                        ):
                            while True:
                                chunk = src_fh.read(DEFAULT_CHUNK_BYTES)
                                if not chunk:
                                    break
                                dst_fh.write(chunk)
                    except ZipSizeLimitError as exc:
                        raise _size_limit_error(exc, copying=True) from exc
                    except ZIP_READ_ERRORS as exc:
                        raise MeshError(f"Could not read {info.filename} from the 3MF: {exc}") from exc


def item_affine_mm(item: BuildItem, unit_mm: float) -> Affine:
    """A build item's transform with its translation expressed in millimetres."""
    rot, t = item.transform
    return rot, (t[0] * unit_mm, t[1] * unit_mm, t[2] * unit_mm)
