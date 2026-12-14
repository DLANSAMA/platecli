"""A small software rasterizer: draw a posed model on its bed, shaded, into RGB pixels.

Used for the terminal preview (half-block cells, or a real image where the
terminal can show one) and the ``plate preview`` PNG sheet. Orthographic, flat
shaded, z-buffered; down-facing surface that would need support is tinted so
the person can see what a pose costs, not only what it looks like.
"""

from __future__ import annotations

import math
import struct
import zlib
from dataclasses import dataclass

from bambu_cli.mesh.geometry import IDENTITY, Matrix, Mesh, matmul, rotation_about
from bambu_cli.mesh.orient import CONTACT_EPS_MM, OVERHANG_COS

RGB = tuple[int, int, int]

BACKGROUND: RGB = (22, 25, 29)
BED: RGB = (44, 49, 56)
BED_GRID: RGB = (60, 67, 76)
MODEL: RGB = (126, 170, 214)
OVERHANG: RGB = (232, 110, 80)
_LIGHT = (-0.35, 0.45, 0.82)
_MAX_GRID_LINES = 64
_MAX_GRID_HALF_COUNT = (_MAX_GRID_LINES - 1) // 2

# Camera yaw/pitch per named view (degrees). "iso" looks from the front-right, above.
VIEWS: dict[str, tuple[float, float]] = {
    "iso": (-35.0, -60.0),
    "front": (0.0, -90.0),
    "side": (-90.0, -90.0),
    "top": (0.0, 0.0),
}


@dataclass
class Image:
    width: int
    height: int
    pixels: bytearray  # RGB, row-major

    @classmethod
    def blank(cls, width: int, height: int, color: RGB = BACKGROUND) -> Image:
        return cls(width, height, bytearray(bytes(color) * (width * height)))

    def get(self, x: int, y: int) -> RGB:
        o = 3 * (y * self.width + x)
        p = self.pixels
        return (p[o], p[o + 1], p[o + 2])

    def put(self, x: int, y: int, color: RGB) -> None:
        if 0 <= x < self.width and 0 <= y < self.height:
            o = 3 * (y * self.width + x)
            self.pixels[o : o + 3] = bytes(color)

    def fill(self, x0: int, y0: int, x1: int, y1: int, color: RGB) -> None:
        x0, x1 = max(0, x0), min(self.width, x1)
        row = bytes(color) * max(0, x1 - x0)
        for y in range(max(0, y0), min(self.height, y1)):
            o = 3 * (y * self.width + x0)
            self.pixels[o : o + len(row)] = row

    def blit(self, other: Image, x: int, y: int) -> None:
        for row in range(other.height):
            ty = y + row
            if not 0 <= ty < self.height:
                continue
            src = other.pixels[3 * row * other.width : 3 * (row + 1) * other.width]
            x0 = max(0, x)
            x1 = min(self.width, x + other.width)
            if x1 <= x0:
                continue
            o = 3 * (ty * self.width + x0)
            self.pixels[o : o + 3 * (x1 - x0)] = src[3 * (x0 - x) : 3 * (x1 - x)]

    def png(self) -> bytes:
        raw = bytearray()
        stride = 3 * self.width
        for y in range(self.height):
            raw.append(0)
            raw += self.pixels[y * stride : (y + 1) * stride]

        def chunk(kind: bytes, data: bytes) -> bytes:
            return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

        header = struct.pack(">IIBBBBB", self.width, self.height, 8, 2, 0, 0, 0)
        return (
            b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", header)
            + chunk(b"IDAT", zlib.compress(bytes(raw), 6))
            + chunk(b"IEND", b"")
        )


def _view_matrix(view: str) -> Matrix:
    yaw, pitch = VIEWS[view]
    return matmul(rotation_about("x", pitch), rotation_about("z", yaw))


def _rasterize_tri(
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    d0: float,
    d1: float,
    d2: float,
    cr: int,
    cg: int,
    cb: int,
    width: int,
    height: int,
    zbuf: list[float],
    pixels: bytearray,
) -> None:
    """Rasterize a single screen-space triangle into ``zbuf`` and ``pixels``."""
    min_tx = x0 if x0 < x1 else x1
    if x2 < min_tx:
        min_tx = x2
    max_tx = x0 if x0 > x1 else x1
    if x2 > max_tx:
        max_tx = x2
    min_ty = y0 if y0 < y1 else y1
    if y2 < min_ty:
        min_ty = y2
    max_ty = y0 if y0 > y1 else y1
    if y2 > max_ty:
        max_ty = y2

    bx0 = int(min_tx)
    if bx0 < 0:
        bx0 = 0
    bx1 = int(max_tx)
    if bx1 >= width:
        bx1 = width - 1
    by0 = int(min_ty)
    if by0 < 0:
        by0 = 0
    by1 = int(max_ty)
    if by1 >= height:
        by1 = height - 1
    if bx1 < bx0 or by1 < by0:
        return

    area = (x1 - x0) * (y2 - y0) - (x2 - x0) * (y1 - y0)
    span_x = max_tx - min_tx
    span_y = max_ty - min_ty
    if -1.0 < area < 1.0 or (bx0 == bx1 and by0 == by1) or span_x < 1.0 or span_y < 1.0:
        depth = (d0 + d1 + d2) / 3.0
        if span_y < 1.0 <= span_x:
            row_y = int((min_ty + max_ty) * 0.5)
            if 0 <= row_y < height:
                row_off = row_y * width
                for px_ in range(bx0, bx1 + 1):
                    idx = row_off + px_
                    if depth > zbuf[idx]:
                        zbuf[idx] = depth
                        o = idx * 3
                        pixels[o] = cr
                        pixels[o + 1] = cg
                        pixels[o + 2] = cb
        elif span_x < 1.0 <= span_y:
            col_x = int((min_tx + max_tx) * 0.5)
            if 0 <= col_x < width:
                for py_ in range(by0, by1 + 1):
                    idx = py_ * width + col_x
                    if depth > zbuf[idx]:
                        zbuf[idx] = depth
                        o = idx * 3
                        pixels[o] = cr
                        pixels[o + 1] = cg
                        pixels[o + 2] = cb
        else:
            px_ = int((x0 + x1 + x2) / 3.0)
            py_ = int((y0 + y1 + y2) / 3.0)
            if 0 <= px_ < width and 0 <= py_ < height:
                idx = py_ * width + px_
                if depth > zbuf[idx]:
                    zbuf[idx] = depth
                    o = idx * 3
                    pixels[o] = cr
                    pixels[o + 1] = cg
                    pixels[o + 2] = cb
        return

    if y1 < y0:
        x0, x1 = x1, x0
        y0, y1 = y1, y0
        d0, d1 = d1, d0
        area = -area
    if y2 < y1:
        x1, x2 = x2, x1
        y1, y2 = y2, y1
        d1, d2 = d2, d1
        area = -area
        if y1 < y0:
            x0, x1 = x1, x0
            y0, y1 = y1, y0
            d0, d1 = d1, d0
            area = -area

    ceil = math.ceil
    floor = math.floor
    y_start = ceil(y0 - 0.5)
    if y_start < by0:
        y_start = by0
    y_end = floor(y2 - 0.5)
    if y_end > by1:
        y_end = by1
    if y_start > y_end:
        return

    inv = 1.0 / area
    dz_dx = ((y1 - y2) * (d0 - d2) + (y2 - y0) * (d1 - d2)) * inv
    dz_dy = ((x2 - x1) * (d0 - d2) + (x0 - x2) * (d1 - d2)) * inv
    dx02 = (x2 - x0) / (y2 - y0)
    y_mid = floor(y1 - 0.5)
    max_x_px = width - 1

    if y1 > y0 and y_start <= y_mid:
        top_end = y_mid if y_mid < y_end else y_end
        dx01 = (x1 - x0) / (y1 - y0)
        dy_init = y_start + 0.5 - y0
        if area > 0.0:
            xl = x0 + dy_init * dx02
            dxl = dx02
            xr = x0 + dy_init * dx01
            dxr = dx01
        else:
            xl = x0 + dy_init * dx01
            dxl = dx01
            xr = x0 + dy_init * dx02
            dxr = dx02
        z_row_0 = d0 + (0.5 - x0) * dz_dx + dy_init * dz_dy
        row = y_start * width
        for _py in range(y_start, top_end + 1):
            px0 = ceil(xl - 0.5)
            if px0 < 0:
                px0 = 0
            px1 = floor(xr - 0.5)
            if px1 > max_x_px:
                px1 = max_x_px
            if px0 <= px1:
                depth = z_row_0 + px0 * dz_dx
                for idx in range(row + px0, row + px1 + 1):
                    if depth > zbuf[idx]:
                        zbuf[idx] = depth
                        o = idx * 3
                        pixels[o] = cr
                        pixels[o + 1] = cg
                        pixels[o + 2] = cb
                    depth += dz_dx
            xl += dxl
            xr += dxr
            z_row_0 += dz_dy
            row += width

    if y2 > y1:
        bot_start = y_start if y1 == y0 else (y_mid + 1 if y_mid + 1 > y_start else y_start)
        if bot_start <= y_end:
            dx12 = (x2 - x1) / (y2 - y1)
            dy_long = bot_start + 0.5 - y0
            dy_short = bot_start + 0.5 - y1
            if area > 0.0:
                xl = x0 + dy_long * dx02
                dxl = dx02
                xr = x1 + dy_short * dx12
                dxr = dx12
            else:
                xl = x1 + dy_short * dx12
                dxl = dx12
                xr = x0 + dy_long * dx02
                dxr = dx02
            z_row_0 = d0 + (0.5 - x0) * dz_dx + dy_long * dz_dy
            row = bot_start * width
            for _py in range(bot_start, y_end + 1):
                px0 = ceil(xl - 0.5)
                if px0 < 0:
                    px0 = 0
                px1 = floor(xr - 0.5)
                if px1 > max_x_px:
                    px1 = max_x_px
                if px0 <= px1:
                    depth = z_row_0 + px0 * dz_dx
                    for idx in range(row + px0, row + px1 + 1):
                        if depth > zbuf[idx]:
                            zbuf[idx] = depth
                            o = idx * 3
                            pixels[o] = cr
                            pixels[o + 1] = cg
                            pixels[o + 2] = cb
                        depth += dz_dx
                xl += dxl
                xr += dxr
                z_row_0 += dz_dy
                row += width


def render(
    mesh: Mesh,
    pose: Matrix = IDENTITY,
    width: int = 320,
    height: int = 240,
    *,
    view: str = "iso",
    background: RGB = BACKGROUND,
    margin: float = 0.08,
    grid: bool = True,
) -> Image:
    """Draw ``mesh`` rotated by ``pose`` and set on a bed at z=0.

    ``grid`` draws 10 mm lines on the bed; leave it off for a picture only a
    few dozen pixels wide, where one-pixel lines break up into noise.
    """
    img = Image.blank(width, height, background)
    if width < 2 or height < 2 or mesh.triangle_count == 0:
        return img
    view_m = _view_matrix(view)
    full = matmul(view_m, pose)
    xs, ys, zs, tris = mesh.render_buffers()
    isfinite = math.isfinite
    if not (all(map(isfinite, xs)) and all(map(isfinite, ys)) and all(map(isfinite, zs))):
        return img

    p20, p21, p22 = pose[2]
    r00, r01, r02 = full[0]
    r10, r11, r12 = full[1]
    r20, r21, r22 = full[2]
    v0, v1, v2 = view_m

    # Compute pose-frame bounds (cached per pose) and view-frame coordinates/bounds.
    px_min, px_max, py_min, py_max, zmin = mesh._pose_bounds(pose)

    lo, hi = mesh.bounds()
    verts = None
    sx: tuple[float, ...] | list[float]
    if r01 == 0.0 and r02 == 0.0 and r00 == 1.0:
        sx, sx_min, sx_max = xs, lo[0], hi[0]
    elif r00 == 0.0 and r02 == 0.0 and r01 == 1.0:
        sx, sx_min, sx_max = ys, lo[1], hi[1]
    elif r00 == 0.0 and r01 == 0.0 and r02 == 1.0:
        sx, sx_min, sx_max = zs, lo[2], hi[2]
    else:
        verts = mesh._vertex_tuples()
        sx = [r00 * x + r01 * y + r02 * z for x, y, z in verts]
        sx_min = min(sx)
        sx_max = max(sx)

    sy: tuple[float, ...] | list[float]
    if r11 == 0.0 and r12 == 0.0 and r10 == 1.0:
        sy, sy_min, sy_max = xs, lo[0], hi[0]
    elif r10 == 0.0 and r12 == 0.0 and r11 == 1.0:
        sy, sy_min, sy_max = ys, lo[1], hi[1]
    elif r10 == 0.0 and r11 == 0.0 and r12 == 1.0:
        sy, sy_min, sy_max = zs, lo[2], hi[2]
    else:
        if verts is None:
            verts = mesh._vertex_tuples()
        sy = [r10 * x + r11 * y + r12 * z for x, y, z in verts]
        sy_min = min(sy)
        sy_max = max(sy)

    sz: tuple[float, ...] | list[float]
    if r21 == 0.0 and r22 == 0.0 and r20 == 1.0:
        sz = xs
    elif r20 == 0.0 and r22 == 0.0 and r21 == 1.0:
        sz = ys
    elif r20 == 0.0 and r21 == 0.0 and r22 == 1.0:
        sz = zs
    else:
        if verts is None:
            verts = mesh._vertex_tuples()
        sz = [r20 * x + r21 * y + r22 * z for x, y, z in verts]

    cx = (px_min + px_max) * 0.5
    cy = (py_min + py_max) * 0.5
    half = max(px_max - px_min, py_max - py_min) * 0.62 + 1.0

    # Pose-frame offset centres the model over the origin with its lowest point on the bed.
    # Fold (ox, oy, oz) into screen transform constants and bed depth to avoid extra vertex passes.
    ox = v0[0] * cx + v0[1] * cy + v0[2] * zmin
    oy = v1[0] * cx + v1[1] * cy + v1[2] * zmin
    oz = v2[0] * cx + v2[1] * cy + v2[2] * zmin

    bed = ((-half, -half, 0.0), (half, -half, 0.0), (half, half, 0.0), (-half, half, 0.0))
    bed_s = [(v0[0] * a + v0[1] * b + v0[2] * c, v1[0] * a + v1[1] * b + v1[2] * c) for a, b, c in bed]
    min_x = min(sx_min - ox, *(p[0] for p in bed_s))
    max_x = max(sx_max - ox, *(p[0] for p in bed_s))
    min_y = min(sy_min - oy, *(p[1] for p in bed_s))
    max_y = max(sy_max - oy, *(p[1] for p in bed_s))
    span_x = max(max_x - min_x, 1e-6)
    span_y = max(max_y - min_y, 1e-6)
    usable_w = width * (1.0 - 2 * margin)
    usable_h = height * (1.0 - 2 * margin)
    scale = min(usable_w / span_x, usable_h / span_y)
    mid_x = (min_x + max_x) * 0.5
    mid_y = (min_y + max_y) * 0.5
    hw, hh = width * 0.5, height * 0.5

    x_off = hw - (ox + mid_x) * scale
    y_off = hh + (oy + mid_y) * scale
    if not (
        isfinite(half)
        and half > 0.0
        and isfinite(scale)
        and scale > 0.0
        and isfinite(mid_x)
        and isfinite(mid_y)
        and isfinite(x_off)
        and isfinite(y_off)
        and isfinite(oz)
        and all(map(isfinite, sz))
    ):
        return img
    screen_x = [x_off + v * scale for v in sx]
    screen_y = [y_off - v * scale for v in sy]

    zbuf = [-math.inf] * (width * height)
    pixels = img.pixels

    # Bed: a square under the model with a 10 mm grid, drawn as far-back quads.
    bed_depth = [v2[0] * a + v2[1] * b + v2[2] * c + oz - 1e6 for a, b, c in bed]
    bed_px = [(hw + (p[0] - mid_x) * scale, hh - (p[1] - mid_y) * scale) for p in bed_s]
    bed_r, bed_g, bed_b = BED
    for i0, i1, i2 in ((0, 1, 2), (0, 2, 3)):
        _rasterize_tri(
            bed_px[i0][0],
            bed_px[i0][1],
            bed_px[i1][0],
            bed_px[i1][1],
            bed_px[i2][0],
            bed_px[i2][1],
            bed_depth[i0],
            bed_depth[i1],
            bed_depth[i2],
            bed_r,
            bed_g,
            bed_b,
            width,
            height,
            zbuf,
            pixels,
        )
    if grid and isfinite(half) and half > 0.0:
        step = 10.0 if half < 150 else 50.0
        if half / step > _MAX_GRID_HALF_COUNT:
            step = half / _MAX_GRID_HALF_COUNT
        count = min(math.floor(half / step), _MAX_GRID_HALF_COUNT)
        bed_grid_thresh = oz - 1e5
        gr, gg, gb = BED_GRID
        v00, v01 = v0[0], v0[1]
        v10, v11 = v1[0], v1[1]
        for i in range(-count, count + 1):
            g = i * step
            for start, end in (((g, -half), (g, half)), ((-half, g), (half, g))):
                ax_ = hw + (v00 * start[0] + v01 * start[1] - mid_x) * scale
                ay_ = hh - (v10 * start[0] + v11 * start[1] - mid_y) * scale
                bx_ = hw + (v00 * end[0] + v01 * end[1] - mid_x) * scale
                by_ = hh - (v10 * end[0] + v11 * end[1] - mid_y) * scale
                dx_ = bx_ - ax_
                dy_ = by_ - ay_
                if not (isfinite(dx_) and isfinite(dy_)):
                    continue
                n = int(max(abs(dx_), abs(dy_))) + 1
                inv_n = 1.0 / n
                for k in range(n + 1):
                    t = k * inv_n
                    gx = int(ax_ + dx_ * t)
                    gy = int(ay_ + dy_ * t)
                    if 0 <= gx < width and 0 <= gy < height:
                        idx = gy * width + gx
                        if zbuf[idx] < bed_grid_thresh:
                            o = idx * 3
                            pixels[o] = gr
                            pixels[o + 1] = gg
                            pixels[o + 2] = gb

    facets = mesh.facets()
    nxs, nys, nzs = facets.normal_tuples()
    lx, ly, lz = _LIGHT
    ll = math.sqrt(lx * lx + ly * ly + lz * lz)
    lx, ly, lz = lx / ll, ly / ll, lz / ll
    olx = r00 * lx + r10 * ly + r20 * lz
    oly = r01 * lx + r11 * ly + r21 * lz
    olz = r02 * lx + r12 * ly + r22 * lz
    cull = facets.closed
    mr, mg, mb = MODEL
    ohr, ohg, ohb = OVERHANG
    overhang_thresh = -OVERHANG_COS
    contact_thresh = zmin + CONTACT_EPS_MM
    max_x_px = width - 1
    max_y_px = height - 1
    ceil = math.ceil
    floor = math.floor
    t3 = 0
    for t in range(mesh.triangle_count):
        nx = nxs[t]
        ny = nys[t]
        nz = nzs[t]
        vz = r20 * nx + r21 * ny + r22 * nz
        if cull and vz <= 0.0:
            t3 += 3
            continue

        i = tris[t3]
        j = tris[t3 + 1]
        k = tris[t3 + 2]
        t3 += 3

        x0 = screen_x[i]
        y0 = screen_y[i]
        x1 = screen_x[j]
        y1 = screen_y[j]
        x2 = screen_x[k]
        y2 = screen_y[k]

        min_tx = x0 if x0 < x1 else x1
        if x2 < min_tx:
            min_tx = x2
        max_tx = x0 if x0 > x1 else x1
        if x2 > max_tx:
            max_tx = x2
        min_ty = y0 if y0 < y1 else y1
        if y2 < min_ty:
            min_ty = y2
        max_ty = y0 if y0 > y1 else y1
        if y2 > max_ty:
            max_ty = y2

        bx0 = int(min_tx)
        if bx0 < 0:
            bx0 = 0
        bx1 = int(max_tx)
        if bx1 > max_x_px:
            bx1 = max_x_px
        by0 = int(min_ty)
        if by0 < 0:
            by0 = 0
        by1 = int(max_ty)
        if by1 > max_y_px:
            by1 = max_y_px
        if bx1 < bx0 or by1 < by0:
            continue

        light = nx * olx + ny * oly + nz * olz
        if vz < 0.0:
            light = -light
        lk = 0.32 + 0.68 * light if light > 0.0 else 0.32
        # The analyzer's rule: steep and down-facing, unless it lies on the bed.
        if p20 * nx + p21 * ny + p22 * nz < overhang_thresh and (
            p20 * xs[i] + p21 * ys[i] + p22 * zs[i] > contact_thresh
            or p20 * xs[j] + p21 * ys[j] + p22 * zs[j] > contact_thresh
            or p20 * xs[k] + p21 * ys[k] + p22 * zs[k] > contact_thresh
        ):
            cr = int(ohr * lk)
            cg = int(ohg * lk)
            cb = int(ohb * lk)
        else:
            cr = int(mr * lk)
            cg = int(mg * lk)
            cb = int(mb * lk)

        d0 = sz[i]
        d1 = sz[j]
        d2 = sz[k]
        area = (x1 - x0) * (y2 - y0) - (x2 - x0) * (y1 - y0)
        tri_span_x = max_tx - min_tx
        tri_span_y = max_ty - min_ty
        if -1.0 < area < 1.0 or (bx0 == bx1 and by0 == by1) or tri_span_x < 1.0 or tri_span_y < 1.0:
            # Thinner than a pixel one way (a 3 mm slab seen edge-on in a small
            # picture): sampling at pixel centres can miss it altogether, so draw
            # it as a one-pixel line through its middle (a dot when it is small
            # both ways) and the slab still shows.
            depth = (d0 + d1 + d2) / 3.0
            if tri_span_y < 1.0 <= tri_span_x:
                row_y = int((min_ty + max_ty) * 0.5)
                if 0 <= row_y < height:
                    row_off = row_y * width
                    for px_ in range(bx0, bx1 + 1):
                        idx = row_off + px_
                        if depth > zbuf[idx]:
                            zbuf[idx] = depth
                            o = idx * 3
                            pixels[o] = cr
                            pixels[o + 1] = cg
                            pixels[o + 2] = cb
            elif tri_span_x < 1.0 <= tri_span_y:
                col_x = int((min_tx + max_tx) * 0.5)
                if 0 <= col_x < width:
                    for py_ in range(by0, by1 + 1):
                        idx = py_ * width + col_x
                        if depth > zbuf[idx]:
                            zbuf[idx] = depth
                            o = idx * 3
                            pixels[o] = cr
                            pixels[o + 1] = cg
                            pixels[o + 2] = cb
            else:
                px_ = int((x0 + x1 + x2) / 3.0)
                py_ = int((y0 + y1 + y2) / 3.0)
                if 0 <= px_ < width and 0 <= py_ < height:
                    idx = py_ * width + px_
                    if depth > zbuf[idx]:
                        zbuf[idx] = depth
                        o = idx * 3
                        pixels[o] = cr
                        pixels[o + 1] = cg
                        pixels[o + 2] = cb
            continue

        if y1 < y0:
            x0, x1 = x1, x0
            y0, y1 = y1, y0
            d0, d1 = d1, d0
            area = -area
        if y2 < y1:
            x1, x2 = x2, x1
            y1, y2 = y2, y1
            d1, d2 = d2, d1
            area = -area
            if y1 < y0:
                x0, x1 = x1, x0
                y0, y1 = y1, y0
                d0, d1 = d1, d0
                area = -area

        y_start = ceil(y0 - 0.5)
        if y_start < by0:
            y_start = by0
        y_end = floor(y2 - 0.5)
        if y_end > by1:
            y_end = by1
        if y_start > y_end:
            continue

        inv = 1.0 / area
        dz_dx = ((y1 - y2) * (d0 - d2) + (y2 - y0) * (d1 - d2)) * inv
        dz_dy = ((x2 - x1) * (d0 - d2) + (x0 - x2) * (d1 - d2)) * inv
        dx02 = (x2 - x0) / (y2 - y0)
        y_mid = floor(y1 - 0.5)

        if y1 > y0 and y_start <= y_mid:
            top_end = y_mid if y_mid < y_end else y_end
            dx01 = (x1 - x0) / (y1 - y0)
            dy_init = y_start + 0.5 - y0
            if area > 0.0:
                xl = x0 + dy_init * dx02
                dxl = dx02
                xr = x0 + dy_init * dx01
                dxr = dx01
            else:
                xl = x0 + dy_init * dx01
                dxl = dx01
                xr = x0 + dy_init * dx02
                dxr = dx02
            z_row_0 = d0 + (0.5 - x0) * dz_dx + dy_init * dz_dy
            row = y_start * width
            for _py in range(y_start, top_end + 1):
                px0 = ceil(xl - 0.5)
                if px0 < 0:
                    px0 = 0
                px1 = floor(xr - 0.5)
                if px1 > max_x_px:
                    px1 = max_x_px
                if px0 <= px1:
                    depth = z_row_0 + px0 * dz_dx
                    for idx in range(row + px0, row + px1 + 1):
                        if depth > zbuf[idx]:
                            zbuf[idx] = depth
                            o = idx * 3
                            pixels[o] = cr
                            pixels[o + 1] = cg
                            pixels[o + 2] = cb
                        depth += dz_dx
                xl += dxl
                xr += dxr
                z_row_0 += dz_dy
                row += width

        if y2 > y1:
            bot_start = y_start if y1 == y0 else (y_mid + 1 if y_mid + 1 > y_start else y_start)
            if bot_start <= y_end:
                dx12 = (x2 - x1) / (y2 - y1)
                dy_long = bot_start + 0.5 - y0
                dy_short = bot_start + 0.5 - y1
                if area > 0.0:
                    xl = x0 + dy_long * dx02
                    dxl = dx02
                    xr = x1 + dy_short * dx12
                    dxr = dx12
                else:
                    xl = x1 + dy_short * dx12
                    dxl = dx12
                    xr = x0 + dy_long * dx02
                    dxr = dx02
                z_row_0 = d0 + (0.5 - x0) * dz_dx + dy_long * dz_dy
                row = bot_start * width
                for _py in range(bot_start, y_end + 1):
                    px0 = ceil(xl - 0.5)
                    if px0 < 0:
                        px0 = 0
                    px1 = floor(xr - 0.5)
                    if px1 > max_x_px:
                        px1 = max_x_px
                    if px0 <= px1:
                        depth = z_row_0 + px0 * dz_dx
                        for idx in range(row + px0, row + px1 + 1):
                            if depth > zbuf[idx]:
                                zbuf[idx] = depth
                                o = idx * 3
                                pixels[o] = cr
                                pixels[o + 1] = cg
                                pixels[o + 2] = cb
                            depth += dz_dx
                    xl += dxl
                    xr += dxr
                    z_row_0 += dz_dy
                    row += width
    return img


# --- a 5x7 bitmap font for sheet labels -------------------------------------------

_FONT_ROWS = {
    "0": "01110 10001 10011 10101 11001 10001 01110",
    "1": "00100 01100 00100 00100 00100 00100 01110",
    "2": "01110 10001 00001 00010 00100 01000 11111",
    "3": "11110 00001 00001 01110 00001 00001 11110",
    "4": "00010 00110 01010 10010 11111 00010 00010",
    "5": "11111 10000 11110 00001 00001 10001 01110",
    "6": "00110 01000 10000 11110 10001 10001 01110",
    "7": "11111 00001 00010 00100 01000 01000 01000",
    "8": "01110 10001 10001 01110 10001 10001 01110",
    "9": "01110 10001 10001 01111 00001 00010 01100",
    "A": "01110 10001 10001 11111 10001 10001 10001",
    "B": "11110 10001 10001 11110 10001 10001 11110",
    "C": "01110 10001 10000 10000 10000 10001 01110",
    "D": "11110 10001 10001 10001 10001 10001 11110",
    "E": "11111 10000 10000 11110 10000 10000 11111",
    "F": "11111 10000 10000 11110 10000 10000 10000",
    "G": "01110 10001 10000 10111 10001 10001 01111",
    "H": "10001 10001 10001 11111 10001 10001 10001",
    "I": "01110 00100 00100 00100 00100 00100 01110",
    "J": "00111 00010 00010 00010 00010 10010 01100",
    "K": "10001 10010 10100 11000 10100 10010 10001",
    "L": "10000 10000 10000 10000 10000 10000 11111",
    "M": "10001 11011 10101 10101 10001 10001 10001",
    "N": "10001 10001 11001 10101 10011 10001 10001",
    "O": "01110 10001 10001 10001 10001 10001 01110",
    "P": "11110 10001 10001 11110 10000 10000 10000",
    "Q": "01110 10001 10001 10001 10101 10010 01101",
    "R": "11110 10001 10001 11110 10100 10010 10001",
    "S": "01111 10000 10000 01110 00001 00001 11110",
    "T": "11111 00100 00100 00100 00100 00100 00100",
    "U": "10001 10001 10001 10001 10001 10001 01110",
    "V": "10001 10001 10001 10001 10001 01010 00100",
    "W": "10001 10001 10001 10101 10101 10101 01010",
    "X": "10001 10001 01010 00100 01010 10001 10001",
    "Y": "10001 10001 01010 00100 00100 00100 00100",
    "Z": "11111 00001 00010 00100 01000 10000 11111",
    ".": "00000 00000 00000 00000 00000 01100 01100",
    ",": "00000 00000 00000 00000 01100 00100 01000",
    "-": "00000 00000 00000 11111 00000 00000 00000",
    "+": "00000 00100 00100 11111 00100 00100 00000",
    ":": "00000 01100 01100 00000 01100 01100 00000",
    "/": "00001 00010 00010 00100 01000 01000 10000",
    "(": "00010 00100 01000 01000 01000 00100 00010",
    ")": "01000 00100 00010 00010 00010 00100 01000",
    "#": "01010 01010 11111 01010 11111 01010 01010",
    " ": "00000 00000 00000 00000 00000 00000 00000",
}
_FONT = {ch: [[c == "1" for c in row] for row in rows.split()] for ch, rows in _FONT_ROWS.items()}
GLYPH_W, GLYPH_H = 6, 8  # advance, line height (5x7 glyph plus spacing)


def ansi_half_blocks(image: Image) -> list[str]:
    """``image`` as terminal lines of ``▀`` cells in 24-bit ANSI colour, two pixels per cell.

    The foreground is the upper pixel and the background the lower one; each
    line ends with a reset, so nothing bleeds into the text after it.
    """
    lines: list[str] = []
    pixels = image.pixels
    width, height = image.width, image.height
    stride = width * 3
    for y in range(0, height, 2):
        top_off = y * stride
        bot_off = (y + 1) * stride if y + 1 < height else top_off
        parts: list[str] = []
        append = parts.append
        last_tr = last_tg = last_tb = last_br = last_bg = last_bb = -1
        run = 0
        for o in range(0, stride, 3):
            ti = top_off + o
            bi = bot_off + o
            tr = pixels[ti]
            tg = pixels[ti + 1]
            tb = pixels[ti + 2]
            br = pixels[bi]
            bg = pixels[bi + 1]
            bb = pixels[bi + 2]
            if tr == last_tr and tg == last_tg and tb == last_tb and br == last_br and bg == last_bg and bb == last_bb:
                run += 1
                continue
            if run:
                append("\u2580" * run)
            append(f"\x1b[38;2;{tr};{tg};{tb};48;2;{br};{bg};{bb}m")
            last_tr, last_tg, last_tb = tr, tg, tb
            last_br, last_bg, last_bb = br, bg, bb
            run = 1
        if run:
            append("\u2580" * run)
        append("\x1b[0m")
        lines.append("".join(parts))
    return lines


def draw_text(img: Image, x: int, y: int, text: str, color: RGB, scale: int = 1) -> int:
    """Draw ``text`` (upper-cased; unknown characters become spaces). Returns the end x."""
    for ch in text.upper():
        glyph = _FONT.get(ch, _FONT[" "])
        for gy, row in enumerate(glyph):
            for gx, on in enumerate(row):
                if on:
                    img.fill(x + gx * scale, y + gy * scale, x + (gx + 1) * scale, y + (gy + 1) * scale, color)
        x += GLYPH_W * scale
    return x


def text_width(text: str, scale: int = 1) -> int:
    return len(text) * GLYPH_W * scale
