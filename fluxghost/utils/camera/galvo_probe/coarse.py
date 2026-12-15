"""The coarse stage: a first size and bulge, from the head camera alone (no dots yet).

One station holds two sets (layout.coarse): A, marked with the starting parameters, is two frames, a
centre cross and a corner tick; B is one frame marked with both bulges changed by a known amount. Size
comes from A's frames against their commanded sides. Each side of a frame bows with its axis's bulge
(corners against the middle, as h^3), so A's bow says how far off the bulge is and B's bow against A's
says what one unit of bulge does. The tick tells a mirrored axis.

Good to about 0.3-0.6 mm at the field edge, which is all the probe stage needs: its marks only have to
miss the dots and be found near where they are expected.
"""

import numpy as np

from . import ProbeError, layout
from .photo import PX, marks_image

BAND = 12.0  # half width of the band through the centre the frame sides are looked for in, mm
MIN_LINE = 20.0  # least top-hat height of a line
LIMIT_MM = 0.6  # size and bow error at the field edge the probe stage accepts


def _peaks(profile, origin):
    """Centres (mm) of the runs of the profile above 35 % of its top."""
    thr = 0.35 * profile.max()
    out, i = [], 0
    while i < len(profile):
        if profile[i] > thr:
            j = i
            while j < len(profile) and profile[j] > thr:
                j += 1
            k = np.arange(i, j)
            out.append(((k * profile[i:j]).sum() / profile[i:j].sum() + 0.5) / PX + origin)
            i = j
        else:
            i += 1
    return np.array(out)


def _across(top, box, x, y, vertical, half_px=24):
    """Where a line's centre is, across it, near (x, y) head-relative mm: offset in mm, or None."""
    ix, iy = round((x - box[0]) * PX), round((y - box[1]) * PX)
    h = half_px
    if not (h + 3 <= ix < top.shape[1] - h - 3 and h + 3 <= iy < top.shape[0] - h - 3):
        return None
    prof = (
        top[iy - 2 : iy + 3, ix - h : ix + h + 1].mean(0)
        if vertical
        else top[iy - h : iy + h + 1, ix - 2 : ix + 3].mean(1)
    )
    if prof.max() < MIN_LINE:
        return None
    j = int(np.argmax(prof))
    lo, hi = max(j - 5, 0), min(j + 6, len(prof))
    w = np.clip(prof[lo:hi] - 0.3 * prof.max(), 0, None)
    return ((np.arange(lo, hi) * w).sum() / w.sum() - h) / PX


def _bow(top, box, pos, mid, half, vertical, skip):
    """A frame side's bow: its corners against its middle, mm, towards + of the axis across it. `pos` is the
    side's place across, `mid` the frame's centre along it, `half` its half length; `skip` are places along it
    (from mid) where other lines cross or end."""
    pts = []
    for a in np.arange(-half + 2, half - 2 + 1e-9, 1.0):
        if any(abs(abs(a) - s) < 1.5 for s in skip):
            continue
        x, y = (pos, mid + a) if vertical else (mid + a, pos)
        off = _across(top, box, x, y, vertical)
        if off is not None and abs(off) < 1.0:
            pts.append((a, off))
    if len(pts) < max(12, 0.5 * (2 * half - 4)):
        return None
    pts = np.array(pts)
    q = np.polyfit(pts[:, 0], pts[:, 1], 2)
    return float(q[0] * half * half)


def read_gray(gray, box, park, centre, field, polarity='bright'):
    """One rectified frame of the coarse station. centre: where the lens centre was commanded, bed mm.
    Returns size ratios, the bow of A's outer frame and of B's frame on each side, and where the tick is."""
    sign = 1 if polarity == 'bright' else -1
    spec = layout.coarse(field)
    outer, inner, b = spec['outer'], spec['inner'], spec['b']
    top = marks_image(gray, sign)
    c = np.asarray(centre, float) - np.asarray(park, float)  # head-relative

    def sides(vertical):
        lo, hi = (c[1] - BAND, c[1] + BAND) if vertical else (c[0] - BAND, c[0] + BAND)
        o = box[1] if vertical else box[0]
        i0, i1 = int((lo - o) * PX), int((hi - o) * PX)
        size = top.shape[0] if vertical else top.shape[1]
        if i0 < 0 or i1 > size:
            return None
        band = top[i0:i1, :] if vertical else top[:, i0:i1]
        prof = band.sum(0 if vertical else 1)
        prof = prof - np.median(prof)
        if prof.max() <= 0:
            return None
        v = _peaks(prof, box[0] if vertical else box[1])
        mid = c[0] if vertical else c[1]
        low, high = v[v < mid - 0.5 * inner], v[v > mid + 0.5 * inner]
        if len(low) < 3 or len(high) < 3:
            return None
        return low[-3:], high[:3]  # each side from the centre outwards: inner, B, outer (low side reversed)

    vx, hy = sides(True), sides(False)
    if vx is None or hy is None:
        raise ProbeError('COARSE_NOT_READ', 'the two frames of the coarse pattern are not all in this photo')
    (xl, xr), (yl, yr) = vx, hy
    # low side arrays run outwards-in: [outer, B, inner]
    size_x = [(xr[2] - xl[0]) / (2 * outer), (xr[0] - xl[2]) / (2 * inner)]
    size_y = [(yr[2] - yl[0]) / (2 * outer), (yr[0] - yl[2]) / (2 * inner)]
    cx, cy = np.mean([xl[0], xr[2], xl[2], xr[0]]), np.mean([yl[0], yr[2], yl[2], yr[0]])
    sx, sy = float(np.mean(size_x)), float(np.mean(size_y))

    def bows(pos_x, pos_y, half_x, half_y, skip_x, skip_y):
        # left, right (vertical sides: bow in x along y), top, bottom (horizontal sides: bow in y along x)
        return [
            _bow(top, box, pos_x[0], cy, half_y, True, skip_y),
            _bow(top, box, pos_x[1], cy, half_y, True, skip_y),
            _bow(top, box, pos_y[0], cx, half_x, False, skip_x),
            _bow(top, box, pos_y[1], cx, half_x, False, skip_x),
        ]

    bow_a = bows(
        (xl[0], xr[2]), (yl[0], yr[2]), outer * sx, outer * sy, [b * sx, inner * sx, 0], [b * sy, inner * sy, 0]
    )
    bow_b = bows((xl[1], xr[1]), (yl[1], yr[1]), b * sx, b * sy, [inner * sx, 0], [inner * sy, 0])

    # the tick: an L in the +x, -y corner between the inner frame and B
    tx, ty = spec['tick']
    energy = {}
    for name, (ux, uy) in (('ok', (1, 1)), ('mirrored_x', (-1, 1)), ('mirrored_y', (1, -1)), ('mirrored_xy', (-1, -1))):
        px, py = cx + ux * (tx - 2.0) * sx, cy + uy * (ty + 2.0) * sy
        x0, y0 = int((px - 3.5 - box[0]) * PX), int((py - 3.5 - box[1]) * PX)
        w = int(7 * PX)
        if x0 < 0 or y0 < 0 or x0 + w > top.shape[1] or y0 + w > top.shape[0]:
            energy[name] = None
            continue
        energy[name] = float((top[y0 : y0 + w, x0 : x0 + w] > MIN_LINE).sum())
    seen = {k: v for k, v in energy.items() if v is not None}
    tick = 'missing'
    if seen:
        best = max(seen, key=seen.get)
        rest = [v for k, v in seen.items() if k != best]
        if seen[best] >= 40 and (not rest or seen[best] >= 3 * max(rest + [1.0])):
            tick = best
    return {
        'size_x': sx,
        'size_y': sy,
        'centre': [float(cx + park[0]), float(cy + park[1])],
        'bow_a': bow_a,
        'bow_b': bow_b,
        'tick': tick,
    }


def _mean(values):
    v = [x for x in values if x is not None]
    return float(np.mean(v)) if v else None


def solve(readings, field, baseline):
    """readings: read_gray()'s dicts, one per photo. baseline: the parameters set A was marked with.
    Returns the new scale and bulge, what was measured, and whether the marks were already within LIMIT_MM."""
    if not readings:
        raise ProbeError('COARSE_NOT_READ', 'no photo of the coarse pattern could be read')
    ticks = [r['tick'] for r in readings if r['tick'] != 'missing']
    if not ticks:
        raise ProbeError('COARSE_NOT_READ', 'the corner tick of the coarse pattern was not found')
    tick = max(set(ticks), key=ticks.count)
    if tick != 'ok':
        raise ProbeError(
            'MIRRORED',
            "the pattern is %s: check the galvo head's invert X / invert Y settings" % tick.replace('_', ' '),
        )
    spec = layout.coarse(field)
    outer, b = spec['outer'], spec['b']
    sx = float(np.mean([r['size_x'] for r in readings]))
    sy = float(np.mean([r['size_y'] for r in readings]))
    if not (0.6 <= sx <= 1.6 and 0.6 <= sy <= 1.6):
        raise ProbeError('COARSE_OUT_OF_RANGE', 'the pattern is %.2f x %.2f of its size' % (sx, sy))
    a_sides = [_mean([r['bow_a'][i] for r in readings]) for i in range(4)]
    b_sides = [_mean([r['bow_b'][i] for r in readings]) for i in range(4)]
    if any(v is None for v in a_sides + b_sides):
        raise ProbeError('COARSE_NOT_READ', 'a side of the coarse frames could not be followed')
    # a side at +h and the one at -h bow opposite ways for the same bulge: take them as one figure, outwards +
    a_x, a_y = (a_sides[1] - a_sides[0]) / 2, (a_sides[3] - a_sides[2]) / 2
    b_x, b_y = (b_sides[1] - b_sides[0]) / 2, (b_sides[3] - b_sides[2]) / 2
    k3 = (outer / b) ** 3  # B's bow as it would be at A's size
    dx, dy = layout.COARSE_B_CHANGE['cor_bucket_x'], layout.COARSE_B_CHANGE['cor_bucket_y']
    gain_x, gain_y = (b_x * k3 - a_x) / dx, (b_y * k3 - a_y) / dy  # mm of bow at A's outer frame per unit
    if abs(gain_x * dx) < 0.05 or abs(gain_y * dy) < 0.05:
        raise ProbeError(
            'COARSE_OUT_OF_RANGE',
            'changing the bulge by %g moved the frame by only %.2f / %.2f mm'
            % (abs(dx), abs(gain_x * dx), abs(gain_y * dy)),
        )
    gp = baseline['galvoParameters']
    half = field / 2
    edge = max(abs(sx - 1), abs(sy - 1)) * half + max(abs(a_x), abs(a_y)) * (half / outer) ** 3
    return {
        'galvoParameters': {
            'x': dict(gp['x'], scale=round(gp['x']['scale'] / sx, 3), bulge=round(gp['x']['bulge'] - a_x / gain_x, 4)),
            'y': dict(gp['y'], scale=round(gp['y']['scale'] / sy, 3), bulge=round(gp['y']['bulge'] - a_y / gain_y, 4)),
        },
        'size': [round(sx, 5), round(sy, 5)],
        'bow': [round(a_x, 3), round(a_y, 3)],
        'gain': [round(gain_x, 2), round(gain_y, 2)],
        'edge_error_mm': round(float(edge), 3),
        'converged': bool(edge <= LIMIT_MM),
        'photos': len(readings),
    }
