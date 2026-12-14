"""A triangle mesh in flat stdlib arrays, and the rigid rotations platecli applies to it.

Pure Python on purpose: platecli does not depend on numpy, and the work here is
a handful of linear passes over the vertices. Coordinates are millimetres.
Rotations are 3x3 row-major tuples that act on column vectors (``v' = R v``).
"""

from __future__ import annotations

import math
from array import array
from collections.abc import Sequence
from dataclasses import dataclass, field

from bambu_cli.constants import EXIT_FILE_ERROR
from bambu_cli.errors import FileError

Vec3 = tuple[float, float, float]
Matrix = tuple[Vec3, Vec3, Vec3]
_CellAABB = tuple[float, float, float, float, float, float]
_SpatialCell = tuple[_CellAABB, list[Vec3]]

IDENTITY: Matrix = ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0))

# A mesh bigger than this is refused rather than slowly eating the machine's
# memory in pure Python (about 60 bytes per triangle once loaded).
MAX_TRIANGLES = 2_000_000
_POSE_BOUNDS_CACHE_MAX = 32


def _unit_axis_extents(row: Vec3, lo: Vec3, hi: Vec3) -> tuple[float, float] | None:
    """Return ``(min, max)`` in O(1) when ``row`` is a signed unit axis, else ``None``."""
    a, b, c = row
    if b == 0.0 and c == 0.0:
        if a == 1.0:
            return lo[0], hi[0]
        if a == -1.0:
            return -hi[0], -lo[0]
    elif a == 0.0 and c == 0.0:
        if b == 1.0:
            return lo[1], hi[1]
        if b == -1.0:
            return -hi[1], -lo[1]
    elif a == 0.0 and b == 0.0:
        if c == 1.0:
            return lo[2], hi[2]
        if c == -1.0:
            return -hi[2], -lo[2]
    return None


# Spatial AABB-cell pruning threshold and uniform 3D grid resolution for
# exact extent projection queries on dense meshes.
_SPATIAL_MIN_VERTICES = 512
_SPATIAL_GRID_DIVS = 8


class MeshError(FileError):
    """A model file that cannot be read or oriented."""

    def __init__(self, message: str) -> None:
        super().__init__(message, exit_code=EXIT_FILE_ERROR, failed_step="orient")


def matmul(a: Matrix, b: Matrix) -> Matrix:
    """``a @ b``: apply ``b`` first, then ``a``."""
    rows = []
    for i in range(3):
        rows.append(
            (
                a[i][0] * b[0][0] + a[i][1] * b[1][0] + a[i][2] * b[2][0],
                a[i][0] * b[0][1] + a[i][1] * b[1][1] + a[i][2] * b[2][1],
                a[i][0] * b[0][2] + a[i][1] * b[1][2] + a[i][2] * b[2][2],
            )
        )
    return (rows[0], rows[1], rows[2])


def apply(m: Matrix, v: Vec3) -> Vec3:
    return (
        m[0][0] * v[0] + m[0][1] * v[1] + m[0][2] * v[2],
        m[1][0] * v[0] + m[1][1] * v[1] + m[1][2] * v[2],
        m[2][0] * v[0] + m[2][1] * v[1] + m[2][2] * v[2],
    )


def _trig(degrees: float) -> tuple[float, float]:
    """cos/sin with exact values on quarter turns (no 6e-17 residue in a 90° turn)."""
    quarter = degrees / 90.0
    if quarter == int(quarter):
        return ((1.0, 0.0), (0.0, 1.0), (-1.0, 0.0), (0.0, -1.0))[int(quarter) % 4]
    rad = math.radians(degrees)
    return math.cos(rad), math.sin(rad)


def rotation_about(axis: str, degrees: float) -> Matrix:
    """Right-handed rotation of ``degrees`` about the world ``x``, ``y`` or ``z`` axis."""
    c, s = _trig(degrees)
    if axis == "x":
        return ((1.0, 0.0, 0.0), (0.0, c, -s), (0.0, s, c))
    if axis == "y":
        return ((c, 0.0, s), (0.0, 1.0, 0.0), (-s, 0.0, c))
    if axis == "z":
        return ((c, -s, 0.0), (s, c, 0.0), (0.0, 0.0, 1.0))
    raise ValueError(f"unknown axis {axis!r}")


def normalize(v: Vec3) -> Vec3:
    length = math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2])
    if length == 0.0:
        raise ValueError("zero vector")
    return (v[0] / length, v[1] / length, v[2] / length)


def rotation_between(u: Vec3, v: Vec3) -> Matrix:
    """The smallest rotation taking unit vector ``u`` onto unit vector ``v``."""
    u = normalize(u)
    v = normalize(v)
    cos_t = u[0] * v[0] + u[1] * v[1] + u[2] * v[2]
    if cos_t > 1.0 - 1e-12:
        return IDENTITY
    if cos_t < -1.0 + 1e-12:
        # Half turn about any axis perpendicular to u. Prefer a world axis so a
        # face that already points straight up flips cleanly about X.
        helper = (1.0, 0.0, 0.0) if abs(u[0]) < 0.9 else (0.0, 1.0, 0.0)
        axis = normalize(cross(u, helper))
        x, y, z = axis
        return (
            (2 * x * x - 1, 2 * x * y, 2 * x * z),
            (2 * x * y, 2 * y * y - 1, 2 * y * z),
            (2 * x * z, 2 * y * z, 2 * z * z - 1),
        )
    k = cross(u, v)
    s2 = k[0] * k[0] + k[1] * k[1] + k[2] * k[2]
    f = (1.0 - cos_t) / s2
    kx, ky, kz = k
    # Rodrigues: R = I + [k]x + [k]x^2 * (1 - cos) / sin^2
    return (
        (1 - f * (ky * ky + kz * kz), -kz + f * kx * ky, ky + f * kx * kz),
        (kz + f * kx * ky, 1 - f * (kx * kx + kz * kz), -kx + f * ky * kz),
        (-ky + f * kx * kz, kx + f * ky * kz, 1 - f * (kx * kx + ky * ky)),
    )


def cross(a: Vec3, b: Vec3) -> Vec3:
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def clean_matrix(m: Matrix) -> Matrix:
    """Snap float noise (|x| < 1e-12) to 0 and near-units to ±1 for stable output."""

    def snap(x: float) -> float:
        if abs(x) < 1e-12:
            return 0.0
        if abs(abs(x) - 1.0) < 1e-12:
            return math.copysign(1.0, x)
        return x

    return (
        (snap(m[0][0]), snap(m[0][1]), snap(m[0][2])),
        (snap(m[1][0]), snap(m[1][1]), snap(m[1][2])),
        (snap(m[2][0]), snap(m[2][1]), snap(m[2][2])),
    )


def is_identity(m: Matrix, tol: float = 1e-9) -> bool:
    return all(abs(m[i][j] - IDENTITY[i][j]) <= tol for i in range(3) for j in range(3))


@dataclass
class Facets:
    """Per-triangle unit normals and areas, plus whole-mesh totals."""

    nx: array
    ny: array
    nz: array
    area: array
    total_area: float
    centroid: Vec3  # centre of mass for a closed mesh, area centroid otherwise
    closed: bool  # encloses a volume (so back faces can be skipped when drawing)
    _normal_tuples: tuple[tuple[float, ...], tuple[float, ...], tuple[float, ...]] | None = field(
        default=None, repr=False, compare=False
    )

    def normal_tuples(self) -> tuple[tuple[float, ...], tuple[float, ...], tuple[float, ...]]:
        """Cached Python tuples of per-triangle unit normals to avoid repeated array boxing."""
        if self._normal_tuples is None:
            self._normal_tuples = (tuple(self.nx), tuple(self.ny), tuple(self.nz))
        return self._normal_tuples


@dataclass
class Mesh:
    """Indexed triangles: vertex ``i`` is ``(xs[i], ys[i], zs[i])``; triangle ``t``
    uses vertices ``tris[3t]``, ``tris[3t+1]``, ``tris[3t+2]``."""

    xs: array
    ys: array
    zs: array
    tris: array
    _facets: Facets | None = field(default=None, repr=False, compare=False)
    _bounds: tuple[Vec3, Vec3] | None = field(default=None, repr=False, compare=False)
    _bounds_len: int = field(default=-1, repr=False, compare=False)
    _vertices: list[Vec3] | None = field(default=None, repr=False, compare=False)
    _vertices_len: tuple[int, int, int] = field(default=(-1, -1, -1), repr=False, compare=False)
    _spatial_cells: tuple[_SpatialCell, ...] | None = field(default=None, repr=False, compare=False)
    _spatial_cells_len: tuple[int, int, int] = field(default=(-1, -1, -1), repr=False, compare=False)
    _render_xyz: tuple[tuple[float, ...], tuple[float, ...], tuple[float, ...]] | None = field(
        default=None, repr=False, compare=False
    )
    _render_xyz_len: int = field(default=-1, repr=False, compare=False)
    _render_tris: tuple[int, ...] | None = field(default=None, repr=False, compare=False)
    _render_tris_len: int = field(default=-1, repr=False, compare=False)
    _pose_bounds_cache: dict[Matrix, tuple[float, float, float, float, float]] = field(
        default_factory=dict, repr=False, compare=False
    )
    _pose_bounds_len: tuple[int, int, int] = field(default=(-1, -1, -1), repr=False, compare=False)

    @classmethod
    def empty(cls) -> Mesh:
        return cls(array("d"), array("d"), array("d"), array("l"))

    def render_buffers(
        self,
    ) -> tuple[tuple[float, ...], tuple[float, ...], tuple[float, ...], tuple[int, ...]]:
        """Cached Python tuples of vertex coordinates and triangle indices for rendering."""
        n_verts = len(self.xs)
        if self._render_xyz is None or self._render_xyz_len != n_verts:
            self._render_xyz = (tuple(self.xs), tuple(self.ys), tuple(self.zs))
            self._render_xyz_len = n_verts
        n_tris = len(self.tris)
        if self._render_tris is None or self._render_tris_len != n_tris:
            self._render_tris = tuple(self.tris)
            self._render_tris_len = n_tris
        return self._render_xyz[0], self._render_xyz[1], self._render_xyz[2], self._render_tris

    @property
    def vertex_count(self) -> int:
        return len(self.xs)

    @property
    def triangle_count(self) -> int:
        return len(self.tris) // 3

    def bounds(self) -> tuple[Vec3, Vec3]:
        n = len(self.xs)
        if n == 0:
            raise MeshError("The model has no vertices.")
        if self._bounds is None or self._bounds_len != n:
            self._bounds = (
                (min(self.xs), min(self.ys), min(self.zs)),
                (max(self.xs), max(self.ys), max(self.zs)),
            )
            self._bounds_len = n
        return self._bounds

    def size(self) -> Vec3:
        lo, hi = self.bounds()
        return (hi[0] - lo[0], hi[1] - lo[1], hi[2] - lo[2])

    def _vertex_tuples(self) -> list[Vec3]:
        """Cached boxed ``(x, y, z)`` tuples, invalidated when vertex array lengths change."""
        key = (len(self.xs), len(self.ys), len(self.zs))
        if self._vertices is None or self._vertices_len != key:
            self._vertices = list(zip(self.xs.tolist(), self.ys.tolist(), self.zs.tolist(), strict=True))
            self._vertices_len = key
        return self._vertices

    def _get_spatial_cells(self) -> tuple[_SpatialCell, ...] | None:
        """Lazy 3D grid of tight AABB cells for exact extent pruning on dense meshes."""
        key = (len(self.xs), len(self.ys), len(self.zs))
        if self._spatial_cells is not None and self._spatial_cells_len == key:
            return self._spatial_cells
        if min(key) < _SPATIAL_MIN_VERTICES:
            if self._spatial_cells is not None:
                self._spatial_cells = None
                self._spatial_cells_len = (-1, -1, -1)
            return None
        verts = self._vertex_tuples()
        (bmin_x, bmin_y, bmin_z), (bmax_x, bmax_y, bmax_z) = self.bounds()
        divs = _SPATIAL_GRID_DIVS
        dx = bmax_x - bmin_x
        dy = bmax_y - bmin_y
        dz = bmax_z - bmin_z
        scale_max = divs - 1e-9
        sx = scale_max / dx if dx > 0.0 and math.isfinite(dx) else 0.0
        sy = scale_max / dy if dy > 0.0 and math.isfinite(dy) else 0.0
        sz = scale_max / dz if dz > 0.0 and math.isfinite(dz) else 0.0
        if not math.isfinite(sx):
            sx = 0.0
        if not math.isfinite(sy):
            sy = 0.0
        if not math.isfinite(sz):
            sz = 0.0

        buckets: list[list[Vec3]] = [[] for _ in range(divs * divs * divs)]
        appends = [bucket.append for bucket in buckets]
        d2 = divs * divs
        to_int = int
        for v in verts:
            x, y, z = v
            appends[to_int((x - bmin_x) * sx) * d2 + to_int((y - bmin_y) * sy) * divs + to_int((z - bmin_z) * sz)](v)

        cells: list[_SpatialCell] = []
        for bucket in buckets:
            if not bucket:
                continue
            x0, y0, z0 = bucket[0]
            xmin = xmax = x0
            ymin = ymax = y0
            zmin = zmax = z0
            for x, y, z in bucket:
                if x < xmin:
                    xmin = x
                elif x > xmax:
                    xmax = x
                if y < ymin:
                    ymin = y
                elif y > ymax:
                    ymax = y
                if z < zmin:
                    zmin = z
                elif z > zmax:
                    zmax = z
            cells.append(((xmin, xmax, ymin, ymax, zmin, zmax), bucket))

        result = tuple(cells)
        self._spatial_cells = result
        self._spatial_cells_len = key
        return result

    @staticmethod
    def _project_extents_cells(cells: tuple[_SpatialCell, ...], d: Vec3) -> tuple[float, float]:
        """Exact ``(min, max)`` of ``v . d`` using AABB-cell support pruning."""
        a, b, c = d
        ix_lo = 0 if a >= 0.0 else 1
        ix_hi = 1 - ix_lo
        iy_lo = 2 if b >= 0.0 else 3
        iy_hi = 5 - iy_lo
        iz_lo = 4 if c >= 0.0 else 5
        iz_hi = 9 - iz_lo

        # Evaluate each occupied cell's exact left-to-right IEEE-754 support bounds.
        aabb0, verts0 = cells[0]
        best_min = a * aabb0[ix_lo] + b * aabb0[iy_lo] + c * aabb0[iz_lo]
        best_max = a * aabb0[ix_hi] + b * aabb0[iy_hi] + c * aabb0[iz_hi]
        min_idx = 0
        max_idx = 0
        bounds: list[tuple[float, float, list[Vec3]]] = [(best_min, best_max, verts0)]
        append_bound = bounds.append
        for idx in range(1, len(cells)):
            aabb, cell_verts = cells[idx]
            cmin = a * aabb[ix_lo] + b * aabb[iy_lo] + c * aabb[iz_lo]
            cmax = a * aabb[ix_hi] + b * aabb[iy_hi] + c * aabb[iz_hi]
            append_bound((cmin, cmax, cell_verts))
            if cmin < best_min:
                best_min = cmin
                min_idx = idx
            if cmax > best_max:
                best_max = cmax
                max_idx = idx

        # Seed lo and hi from the best-bound cell(s).
        min_verts = bounds[min_idx][2]
        x0, y0, z0 = min_verts[0]
        lo = hi = a * x0 + b * y0 + c * z0
        for x, y, z in min_verts:
            v = a * x + b * y + c * z
            if v < lo:
                lo = v
            elif v > hi:
                hi = v
        if max_idx != min_idx:
            for x, y, z in bounds[max_idx][2]:
                v = a * x + b * y + c * z
                if v < lo:
                    lo = v
                elif v > hi:
                    hi = v

        # Scan only cells whose exact support interval can strictly improve lo or hi.
        for idx, (cmin, cmax, cell_verts) in enumerate(bounds):
            if idx in (min_idx, max_idx):
                continue
            if cmin < lo:
                if cmax > hi:
                    for x, y, z in cell_verts:
                        v = a * x + b * y + c * z
                        if v < lo:
                            lo = v
                        elif v > hi:
                            hi = v
                else:
                    for x, y, z in cell_verts:
                        v = a * x + b * y + c * z
                        if v < lo:
                            lo = v
            elif cmax > hi:
                for x, y, z in cell_verts:
                    v = a * x + b * y + c * z
                    if v > hi:
                        hi = v
        return lo, hi

    def _project_extents(self, d: Vec3) -> tuple[float, float]:
        """Return ``(min, max)`` of ``v . d`` without allocating a projection list."""
        cells = self._get_spatial_cells()
        if cells is not None:
            return self._project_extents_cells(cells, d)
        verts = self._vertex_tuples()
        if not verts:
            raise MeshError("The model has no vertices.")
        a, b, c = d
        x0, y0, z0 = verts[0]
        lo = hi = a * x0 + b * y0 + c * z0
        for x, y, z in verts:
            v = a * x + b * y + c * z
            if v < lo:
                lo = v
            elif v > hi:
                hi = v
        return lo, hi

    def _project_extents_pair(self, d0: Vec3, d1: Vec3) -> tuple[float, float, float, float]:
        """Return ``(min0, max0, min1, max1)`` along ``d0`` and ``d1`` without list allocations."""
        cells = self._get_spatial_cells()
        if cells is not None:
            lo0, hi0 = self._project_extents_cells(cells, d0)
            lo1, hi1 = self._project_extents_cells(cells, d1)
            return lo0, hi0, lo1, hi1
        verts = self._vertex_tuples()
        if not verts:
            raise MeshError("The model has no vertices.")
        a0, b0, c0 = d0
        a1, b1, c1 = d1
        x0, y0, z0 = verts[0]
        lo0 = hi0 = a0 * x0 + b0 * y0 + c0 * z0
        lo1 = hi1 = a1 * x0 + b1 * y0 + c1 * z0
        for x, y, z in verts:
            v0 = a0 * x + b0 * y + c0 * z
            if v0 < lo0:
                lo0 = v0
            elif v0 > hi0:
                hi0 = v0
            v1 = a1 * x + b1 * y + c1 * z
            if v1 < lo1:
                lo1 = v1
            elif v1 > hi1:
                hi1 = v1
        return lo0, hi0, lo1, hi1

    def _pose_bounds(self, pose: Matrix) -> tuple[float, float, float, float, float]:
        """Return cached ``(px_min, px_max, py_min, py_max, zmin)`` for ``pose``.

        Uses ``self.bounds()`` in O(1) for signed unit-axis rows and streams any
        remaining rows in a single pass over ``self._vertex_tuples()`` without
        allocating full-vertex lists.
        """
        key_len = (len(self.xs), len(self.ys), len(self.zs))
        if self._pose_bounds_len != key_len:
            self._pose_bounds_cache.clear()
            self._pose_bounds_len = key_len
        cached = self._pose_bounds_cache.get(pose)
        if cached is not None:
            return cached
        if key_len[0] == 0:
            raise MeshError("The model has no vertices.")

        lo, hi = self.bounds()
        r0, r1, r2 = pose
        x_ext = _unit_axis_extents(r0, lo, hi)
        y_ext = _unit_axis_extents(r1, lo, hi)
        z_ext = _unit_axis_extents(r2, lo, hi)

        if x_ext is not None and y_ext is not None and z_ext is not None:
            result = (x_ext[0], x_ext[1], y_ext[0], y_ext[1], z_ext[0])
        elif x_ext is None and y_ext is None and z_ext is None:
            verts = self._vertex_tuples()
            p00, p01, p02 = r0
            p10, p11, p12 = r1
            p20, p21, p22 = r2
            x0, y0, z0 = verts[0]
            px_min = px_max = p00 * x0 + p01 * y0 + p02 * z0
            py_min = py_max = p10 * x0 + p11 * y0 + p12 * z0
            zmin = p20 * x0 + p21 * y0 + p22 * z0
            for x, y, z in verts:
                vx = p00 * x + p01 * y + p02 * z
                if vx < px_min:
                    px_min = vx
                elif vx > px_max:
                    px_max = vx
                vy = p10 * x + p11 * y + p12 * z
                if vy < py_min:
                    py_min = vy
                elif vy > py_max:
                    py_max = vy
                vz = p20 * x + p21 * y + p22 * z
                if vz < zmin:
                    zmin = vz
            result = (px_min, px_max, py_min, py_max, zmin)
        elif x_ext is None and y_ext is None and z_ext is not None:
            px_min, px_max, py_min, py_max = self._project_extents_pair(r0, r1)
            result = (px_min, px_max, py_min, py_max, z_ext[0])
        elif x_ext is None and z_ext is None and y_ext is not None:
            verts = self._vertex_tuples()
            p00, p01, p02 = r0
            p20, p21, p22 = r2
            x0, y0, z0 = verts[0]
            px_min = px_max = p00 * x0 + p01 * y0 + p02 * z0
            zmin = p20 * x0 + p21 * y0 + p22 * z0
            for x, y, z in verts:
                vx = p00 * x + p01 * y + p02 * z
                if vx < px_min:
                    px_min = vx
                elif vx > px_max:
                    px_max = vx
                vz = p20 * x + p21 * y + p22 * z
                if vz < zmin:
                    zmin = vz
            result = (px_min, px_max, y_ext[0], y_ext[1], zmin)
        elif y_ext is None and z_ext is None and x_ext is not None:
            verts = self._vertex_tuples()
            p10, p11, p12 = r1
            p20, p21, p22 = r2
            x0, y0, z0 = verts[0]
            py_min = py_max = p10 * x0 + p11 * y0 + p12 * z0
            zmin = p20 * x0 + p21 * y0 + p22 * z0
            for x, y, z in verts:
                vy = p10 * x + p11 * y + p12 * z
                if vy < py_min:
                    py_min = vy
                elif vy > py_max:
                    py_max = vy
                vz = p20 * x + p21 * y + p22 * z
                if vz < zmin:
                    zmin = vz
            result = (x_ext[0], x_ext[1], py_min, py_max, zmin)
        elif x_ext is None and y_ext is not None and z_ext is not None:
            px_min, px_max = self._project_extents(r0)
            result = (px_min, px_max, y_ext[0], y_ext[1], z_ext[0])
        elif y_ext is None and x_ext is not None and z_ext is not None:
            py_min, py_max = self._project_extents(r1)
            result = (x_ext[0], x_ext[1], py_min, py_max, z_ext[0])
        elif x_ext is not None and y_ext is not None:
            verts = self._vertex_tuples()
            p20, p21, p22 = r2
            x0, y0, z0 = verts[0]
            zmin = p20 * x0 + p21 * y0 + p22 * z0
            for x, y, z in verts:
                vz = p20 * x + p21 * y + p22 * z
                if vz < zmin:
                    zmin = vz
            result = (x_ext[0], x_ext[1], y_ext[0], y_ext[1], zmin)
        else:  # pragma: no cover -- unreachable; all 8 (x, y, z) None combinations handled above
            raise RuntimeError("unreachable")

        if len(self._pose_bounds_cache) >= _POSE_BOUNDS_CACHE_MAX:
            self._pose_bounds_cache.pop(next(iter(self._pose_bounds_cache)))
        self._pose_bounds_cache[pose] = result
        return result

    def _project_readonly(self, d: Vec3) -> Sequence[float]:
        """Read-only vertex coordinates along ``d``, avoiding copies on unit axes."""
        a, b, c = d
        if b == 0.0 and c == 0.0:
            if a == 1.0:
                return self.xs
            if a == -1.0:
                return [-x for x in self.xs]
        elif a == 0.0 and c == 0.0:
            if b == 1.0:
                return self.ys
            if b == -1.0:
                return [-y for y in self.ys]
        elif a == 0.0 and b == 0.0:
            if c == 1.0:
                return self.zs
            if c == -1.0:
                return [-z for z in self.zs]
        return [a * x + b * y + c * z for x, y, z in self._vertex_tuples()]

    def projection(self, d: Vec3) -> list[float]:
        """``v . d`` for every vertex (the coordinate along ``d``)."""
        proj = self._project_readonly(d)
        return proj if isinstance(proj, list) else list(proj)

    def rotated(self, m: Matrix) -> Mesh:
        """A copy with every vertex rotated by ``m`` about the origin."""
        r0, r1, r2 = m
        r00, r01, r02 = r0
        r10, r11, r12 = r1
        r20, r21, r22 = r2
        xs, ys, zs = self.xs, self.ys, self.zs
        facets = self._facets
        if facets is not None and m != IDENTITY:
            nx, ny, nz = facets.nx, facets.ny, facets.nz
            facets = Facets(
                array("d", [r00 * x + r01 * y + r02 * z for x, y, z in zip(nx, ny, nz, strict=True)]),
                array("d", [r10 * x + r11 * y + r12 * z for x, y, z in zip(nx, ny, nz, strict=True)]),
                array("d", [r20 * x + r21 * y + r22 * z for x, y, z in zip(nx, ny, nz, strict=True)]),
                facets.area,
                facets.total_area,
                apply(m, facets.centroid),
                facets.closed,
            )
        return Mesh(
            array("d", [r00 * x + r01 * y + r02 * z for x, y, z in zip(xs, ys, zs, strict=True)]),
            array("d", [r10 * x + r11 * y + r12 * z for x, y, z in zip(xs, ys, zs, strict=True)]),
            array("d", [r20 * x + r21 * y + r22 * z for x, y, z in zip(xs, ys, zs, strict=True)]),
            self.tris,
            _facets=facets,
        )

    def translated(self, t: Vec3) -> Mesh:
        tx, ty, tz = t
        facets = self._facets
        if facets is not None:
            cx, cy, cz = facets.centroid
            facets = Facets(
                facets.nx,
                facets.ny,
                facets.nz,
                facets.area,
                facets.total_area,
                (cx + tx, cy + ty, cz + tz),
                facets.closed,
            )
        return Mesh(
            array("d", [x + tx for x in self.xs]),
            array("d", [y + ty for y in self.ys]),
            array("d", [z + tz for z in self.zs]),
            self.tris,
            _facets=facets,
        )

    def facets(self) -> Facets:
        """Normals, areas and centroid, computed once and cached."""
        if self._facets is not None:
            return self._facets
        if not self.tris:
            raise MeshError("The model has no surface (every triangle is degenerate).")
        xs = self.xs.tolist()
        ys = self.ys.tolist()
        zs = self.zs.tolist()
        tris = self.tris.tolist()
        n_tris = len(tris) // 3
        nx_list = [0.0] * n_tris
        ny_list = [0.0] * n_tris
        nz_list = [0.0] * n_tris
        area_list = [0.0] * n_tris
        sqrt = math.sqrt
        total = 0.0
        vol6 = 0.0
        cvx = cvy = cvz = 0.0  # volume-weighted centroid accumulators (scaled by 4)
        cax = cay = caz = 0.0  # area-weighted centroid accumulators (scaled by 3)
        ox, oy, oz = xs[tris[0]], ys[tris[0]], zs[tris[0]]
        t3 = 0
        for idx in range(n_tris):
            i = tris[t3]
            j = tris[t3 + 1]
            k = tris[t3 + 2]
            t3 += 3
            ax = xs[i]
            ay = ys[i]
            az = zs[i]
            bx = xs[j]
            by = ys[j]
            bz = zs[j]
            dx = xs[k]
            dy = ys[k]
            dz = zs[k]
            ux = bx - ax
            uy = by - ay
            uz = bz - az
            vx = dx - ax
            vy = dy - ay
            vz = dz - az
            cx = uy * vz - uz * vy
            cy = uz * vx - ux * vz
            cz = ux * vy - uy * vx
            length = sqrt(cx * cx + cy * cy + cz * cz)
            if length > 0.0:
                inv_len = 1.0 / length
                nx_list[idx] = cx * inv_len
                ny_list[idx] = cy * inv_len
                nz_list[idx] = cz * inv_len
                a = 0.5 * length
                area_list[idx] = a
                total += a
                cax += a * (ax + bx + dx)
                cay += a * (ay + by + dy)
                caz += a * (az + bz + dz)
                # Signed volume of the tetrahedron (ref_origin, a, b, c), times 6.
                # Shifting to a vertex on the mesh keeps open planar meshes at zero
                # volume regardless of translation and avoids far-origin cancellation.
                rx = ax - ox
                ry = ay - oy
                rz = az - oz
                v6 = rx * cx + ry * cy + rz * cz
                vol6 += v6
                # Tetra centroid relative to ref_origin is 0.75 * (tri_centroid - ref_origin)
                # = 0.25 * (3 * (a - ref_origin) + u + v); factor 0.25 is hoisted outside the loop.
                cvx += v6 * (3.0 * rx + ux + vx)
                cvy += v6 * (3.0 * ry + uy + vy)
                cvz += v6 * (3.0 * rz + uz + vz)
        if total <= 0.0:
            raise MeshError("The model has no surface (every triangle is degenerate).")
        # A closed, consistently wound mesh has a real volume; an open or
        # inconsistent one does not, and its surface centroid is the best guess.
        closed = abs(vol6) > 1e-9 * max(total, 1.0) ** 1.5
        if closed:
            inv_vol24 = 0.25 / vol6
            centroid = (ox + cvx * inv_vol24, oy + cvy * inv_vol24, oz + cvz * inv_vol24)
        else:
            inv_total3 = 1.0 / (3.0 * total)
            centroid = (cax * inv_total3, cay * inv_total3, caz * inv_total3)
        if closed and vol6 < 0.0:
            # Closed mesh wound inside out (normals point inward): flip them
            # so every "down-facing" test sees outward normals. Never flip an
            # open mesh whose tiny residual signed volume happens to be negative.
            nx_list = [-v for v in nx_list]
            ny_list = [-v for v in ny_list]
            nz_list = [-v for v in nz_list]
        self._facets = Facets(
            array("d", nx_list),
            array("d", ny_list),
            array("d", nz_list),
            array("d", area_list),
            total,
            centroid,
            closed,
        )
        return self._facets
