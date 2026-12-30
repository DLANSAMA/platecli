"""Read STL (binary and ASCII) and OBJ meshes; write binary STL."""

from __future__ import annotations

import math
import os
import struct
from array import array

from bambu_cli.mesh.geometry import MAX_TRIANGLES, Mesh, MeshError

_STL_RECORD = struct.Struct("<12fH")
_STL_VERTS = struct.Struct("<12x9f2x")  # skip the stored normal and attribute
_STL_WRITE_CHUNK_TRIS = 4096
# A text model this large is not a printable part; refuse before reading it.
MAX_MODEL_FILE_BYTES = 1024 * 1024 * 1024


class _VertexPool:
    """De-duplicates vertices so shared corners are stored (and projected) once."""

    def __init__(self) -> None:
        self.index: dict[tuple[float, float, float], int] = {}
        self.xs = array("d")
        self.ys = array("d")
        self.zs = array("d")

    def add(self, x: float, y: float, z: float) -> int:
        key = (x, y, z)
        found = self.index.get(key)
        if found is not None:
            return found
        idx = len(self.xs)
        self.index[key] = idx
        self.xs.append(x)
        self.ys.append(y)
        self.zs.append(z)
        return idx

    def mesh(self, tris: array) -> Mesh:
        return Mesh(self.xs, self.ys, self.zs, tris)


def _too_many(name: str) -> MeshError:
    return MeshError(f"{name} has more than {MAX_TRIANGLES:,} triangles; platecli will not orient a mesh that large.")


def _too_many_vertices(name: str) -> MeshError:
    return MeshError(
        f"{name} has more than {MAX_TRIANGLES * 3:,} vertices; platecli will not orient a mesh that large."
    )


_UTF8_BOM = b"\xef\xbb\xbf"
_MAX_OBJ_FACE_LINE = 1 << 20  # characters


def _check_size(path: str) -> int:
    size = os.path.getsize(path)
    if size > MAX_MODEL_FILE_BYTES:
        raise MeshError(f"{os.path.basename(path)} is larger than {MAX_MODEL_FILE_BYTES // (1024 * 1024)} MB.")
    return size


def _is_binary_stl(head: bytes, size: int) -> bool:
    if size < 84 or len(head) < 84:
        return False
    (count,) = struct.unpack_from("<I", head, 80)
    if 84 + 50 * count == size:
        return True
    # "solid" opens ASCII files, but some binary writers put it in the header
    # too, so a matching size wins above. Without "solid" it is binary, and
    # load_stl reports a body shorter than the count declares as truncated.
    opening = head[len(_UTF8_BOM) :] if head.startswith(_UTF8_BOM) else head
    return not opening.lstrip().lower().startswith(b"solid") and count > 0


def load_stl(path: str) -> Mesh:
    name = os.path.basename(path)
    size = _check_size(path)
    with open(path, "rb") as fh:
        head = fh.read(84)
        if _is_binary_stl(head, size):
            (count,) = struct.unpack_from("<I", head, 80)
            if count > MAX_TRIANGLES:
                raise _too_many(name)
            data = fh.read(50 * count)
            if len(data) < 50 * count:
                raise MeshError(f"{name} is truncated: it declares {count} triangles but holds fewer.")
            return _binary_stl_mesh(data, count, name)
    return _ascii_stl_mesh(path, name)


def _binary_stl_mesh(data: bytes, count: int, name: str = "STL") -> Mesh:
    index: dict[tuple[float, float, float], int] = {}
    index_get = index.get
    isfinite = math.isfinite
    xs: list[float] = []
    ys: list[float] = []
    zs: list[float] = []
    xs_append = xs.append
    ys_append = ys.append
    zs_append = zs.append
    tris: list[int] = []
    tris_append = tris.append
    next_idx = 0
    with memoryview(data)[: 50 * count] as view:
        for x0, y0, z0, x1, y1, z1, x2, y2, z2 in _STL_VERTS.iter_unpack(view):
            k0 = (x0, y0, z0)
            i0 = index_get(k0)
            if i0 is None:
                if not (isfinite(x0) and isfinite(y0) and isfinite(z0)):
                    raise MeshError(f"{name}: non-finite vertex coordinate.")
                i0 = next_idx
                next_idx += 1
                index[k0] = i0
                xs_append(x0)
                ys_append(y0)
                zs_append(z0)
            k1 = (x1, y1, z1)
            i1 = index_get(k1)
            if i1 is None:
                if not (isfinite(x1) and isfinite(y1) and isfinite(z1)):
                    raise MeshError(f"{name}: non-finite vertex coordinate.")
                i1 = next_idx
                next_idx += 1
                index[k1] = i1
                xs_append(x1)
                ys_append(y1)
                zs_append(z1)
            k2 = (x2, y2, z2)
            i2 = index_get(k2)
            if i2 is None:
                if not (isfinite(x2) and isfinite(y2) and isfinite(z2)):
                    raise MeshError(f"{name}: non-finite vertex coordinate.")
                i2 = next_idx
                next_idx += 1
                index[k2] = i2
                xs_append(x2)
                ys_append(y2)
                zs_append(z2)
            tris_append(i0)
            tris_append(i1)
            tris_append(i2)
    return Mesh(array("d", xs), array("d", ys), array("d", zs), array("l", tris))


def _ascii_stl_mesh(path: str, name: str) -> Mesh:
    pool = _VertexPool()
    tris = array("l")
    corner: list[int] = []
    isfinite = math.isfinite
    max_vertices = MAX_TRIANGLES * 3
    vertex_lines = 0
    with open(path, encoding="utf-8-sig", errors="replace") as fh:
        for line in fh:
            parts = line.split()
            if not parts:
                continue
            word = parts[0].lower()
            if word == "vertex":
                vertex_lines += 1
                if vertex_lines > max_vertices:
                    raise _too_many_vertices(name)
                if len(parts) < 4:
                    raise MeshError(f"{name}: malformed vertex line {line.strip()[:60]!r}.")
                try:
                    x, y, z = float(parts[1]), float(parts[2]), float(parts[3])
                except ValueError as exc:
                    raise MeshError(f"{name}: malformed vertex line {line.strip()[:60]!r}.") from exc
                if not (isfinite(x) and isfinite(y) and isfinite(z)):
                    raise MeshError(f"{name}: non-finite vertex coordinate in {line.strip()[:60]!r}.")
                corner.append(pool.add(x, y, z))
            elif word == "endloop":
                if len(corner) >= 3:
                    for k in range(1, len(corner) - 1):
                        tris.extend((corner[0], corner[k], corner[k + 1]))
                    if len(tris) // 3 > MAX_TRIANGLES:
                        raise _too_many(name)
                corner = []
    if not tris:
        raise MeshError(f"{name} is not a readable STL: no triangles found.")
    return pool.mesh(tris)


def load_obj(path: str) -> Mesh:
    """Wavefront OBJ: ``v`` vertices and ``f`` faces (polygons are fanned)."""
    name = os.path.basename(path)
    _check_size(path)
    max_triangles = MAX_TRIANGLES
    xs = array("d")
    ys = array("d")
    zs = array("d")
    tris = array("l")
    xs_append = xs.append
    ys_append = ys.append
    zs_append = zs.append
    tris_append = tris.append
    max_vertices = MAX_TRIANGLES * 3
    vert_count = 0
    tri_count = 0
    isfinite = math.isfinite
    with open(path, encoding="utf-8-sig", errors="replace") as fh:
        for lineno, line in enumerate(fh, 1):
            prefix = line[:2]
            if prefix == "v ":
                parts = line.split()
                try:
                    x = float(parts[1])
                    y = float(parts[2])
                    z = float(parts[3])
                except (IndexError, ValueError) as exc:
                    raise MeshError(f"{name}:{lineno}: malformed vertex.") from exc
                if not (isfinite(x) and isfinite(y) and isfinite(z)):
                    raise MeshError(
                        f"{name}:{lineno}: non-finite vertex coordinate ({line.strip()[:60]!r}); "
                        "NaN and infinity are not allowed, so fix or remove that line."
                    )
                if vert_count >= max_vertices:
                    raise _too_many_vertices(name)
                xs_append(x)
                ys_append(y)
                zs_append(z)
                vert_count += 1
            elif prefix == "f ":
                if len(line) > _MAX_OBJ_FACE_LINE:
                    # Splitting it would take many times its size in memory.
                    raise MeshError(f"{name}:{lineno}: face line is too long ({len(line)} characters).")
                parts = line.split()
                if len(parts) == 4 and "/" not in line:
                    try:
                        r0 = int(parts[1])
                        r1 = int(parts[2])
                        r2 = int(parts[3])
                    except ValueError:
                        pass
                    else:
                        if 0 < r0 <= vert_count and 0 < r1 <= vert_count and 0 < r2 <= vert_count:
                            tris_append(r0 - 1)
                            tris_append(r1 - 1)
                            tris_append(r2 - 1)
                            tri_count += 1
                            if tri_count > max_triangles:
                                raise _too_many(name)
                            continue
                refs: list[int] = []
                for token in parts[1:]:
                    slash = token.find("/")
                    head = token if slash < 0 else token[:slash]
                    try:
                        ref = int(head)
                    except ValueError as exc:
                        raise MeshError(f"{name}:{lineno}: malformed face.") from exc
                    idx = ref - 1 if ref > 0 else vert_count + ref
                    if ref == 0 or not 0 <= idx < vert_count:
                        raise MeshError(f"{name}:{lineno}: face refers to vertex {ref}, which does not exist.")
                    refs.append(idx)
                n_refs = len(refs)
                if n_refs >= 3:
                    first = refs[0]
                    for k in range(1, n_refs - 1):
                        tris_append(first)
                        tris_append(refs[k])
                        tris_append(refs[k + 1])
                    tri_count += n_refs - 2
                    if tri_count > max_triangles:
                        raise _too_many(name)
    if not tris:
        raise MeshError(f"{name} has no faces.")
    return Mesh(xs, ys, zs, tris)


def write_stl(path: str, mesh: Mesh, header: bytes = b"platecli oriented mesh") -> None:
    """Binary STL, normals recomputed from the (rotated) geometry."""
    facets = mesh.facets()
    xs, ys, zs, tris = mesh.xs, mesh.ys, mesh.zs, mesh.tris
    nx, ny, nz = facets.nx, facets.ny, facets.nz
    count = mesh.triangle_count
    pack_into = _STL_RECORD.pack_into
    chunk_tris = min(count, _STL_WRITE_CHUNK_TRIS)
    buf = bytearray(50 * chunk_tris)
    with memoryview(buf) as view, open(path, "wb") as fh:
        fh.write(header[:80].ljust(80, b"\0"))
        fh.write(struct.pack("<I", count))
        t = 0
        while t < count:
            end = min(t + chunk_tris, count)
            offset = 0
            tri_idx = 3 * t
            for idx in range(t, end):
                i = tris[tri_idx]
                j = tris[tri_idx + 1]
                k = tris[tri_idx + 2]
                pack_into(
                    buf,
                    offset,
                    nx[idx],
                    ny[idx],
                    nz[idx],
                    xs[i],
                    ys[i],
                    zs[i],
                    xs[j],
                    ys[j],
                    zs[j],
                    xs[k],
                    ys[k],
                    zs[k],
                    0,
                )
                offset += 50
                tri_idx += 3
            fh.write(view[:offset])
            t = end
