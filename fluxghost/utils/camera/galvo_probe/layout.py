"""What gets marked: the galvo's seven passes and the nozzle's dots. Field mm, lens centre at the
origin, +x right and +y towards the front of the bed (image y).

Pass 0 is the pattern: a square grid of nodes, the centre ring of every cluster, a row of rings
against the field edge and one identity ring. Passes 1-6 each change one shape parameter and mark
one ring per cluster, in that pass's own slot around the centre: the slot says which pass a ring
belongs to.
"""

import math

import numpy as np

PITCH = 9.5
GRID = {70: 7, 90: 9, 110: 11}
NODE_R = 1.25
NODE_ARM = (2.0, 4.5)  # the four short lines of a node, from and to, mm from its centre
PROBE_R = 0.7  # cluster and edge rings
IDENTITY_R = PROBE_R  # the head camera cannot resolve the hole of a smaller ring (12/11: an r 0.5 one was never read)
SLOT_MM = 3.0  # cluster centre to each probe slot
EDGE_RING_MARGIN = 0.15  # an edge ring's outer edge is this far inside the field: the card skips what lies past it

DOT_R = 0.4
DOT_PITCH = PITCH / 2
DOT_CLEAR = 2.0  # least distance from a dot's centre to any galvo line, and between two dots
DOT_REACH = 5.5  # dots go this far past the field edge, so the edge rings have dots on both sides

# pass, card key, (axis, name) in galvoParameters, how far one unit moves a mark at radius R as a
# share of R. Measured on the MOPA 90 lens (2026-11-30); it only sizes the change a pass makes, the
# solve uses what each pass really did.
PROBES = [
    (1, 'cor_bucket_x', ('x', 'bulge'), 0.28),
    (2, 'cor_bucket_y', ('y', 'bulge'), 0.36),
    (3, 'cor_parallel_x', ('x', 'skew'), 0.87),
    (4, 'cor_parallel_y', ('y', 'skew'), 0.87),
    (5, 'cor_trapezoid_x', ('x', 'trapezoid'), 0.55),
    (6, 'cor_trapezoid_y', ('y', 'trapezoid'), 0.55),
]
PROBE_TARGET_MM = 0.4  # how far a probe should move the outermost clusters

COARSE_B_CHANGE = {'cor_bucket_x': -0.04, 'cor_bucket_y': 0.04}

# The head camera sees about 160 x 140 mm of the bed, and the half nearer the head is the better lit.
VIEW_HALF_W = 80.0
VIEW_GOOD_H = 65.0


def check_field(field):
    if field not in GRID:
        raise ValueError('no layout for a %s mm field lens' % field)
    return GRID[field]


def half_nodes(field):
    return (check_field(field) - 1) // 2


def node_edge(field):
    return half_nodes(field) * PITCH


def outer_cell(field):
    return (check_field(field) - 2) * PITCH / 2


def dot_reach(field):
    return field / 2 + DOT_REACH


def probe_change(field, ratio):
    """The parameter change that moves the outermost clusters about PROBE_TARGET_MM."""
    return PROBE_TARGET_MM / (ratio * outer_cell(field))


def ring(cx, cy, r, sides):
    """Closed polygon starting at the -y end, first segment towards +x."""
    return [
        [cx + r * math.sin(2 * math.pi * k / sides), cy - r * math.cos(2 * math.pi * k / sides)]
        for k in range(sides + 1)
    ]


def inward_ring(cx, cy, r, sides):
    """A ring that starts on its side facing the field centre, so a lead-in along the first segment stays inside."""
    a0 = math.atan2(-cy, -cx)
    return [
        [cx + r * math.cos(a0 + 2 * math.pi * k / sides), cy + r * math.sin(a0 + 2 * math.pi * k / sides)]
        for k in range(sides + 1)
    ]


def nodes(field):
    """Node centres, row by row from -y, as an (n * n, 2) array."""
    half = half_nodes(field)
    return np.array([[i * PITCH, j * PITCH] for j in range(-half, half + 1) for i in range(-half, half + 1)])


def node_paths(x, y):
    """A node: its ring, then four short lines, each drawn towards the field centre's side of the node."""
    lo, hi = NODE_ARM
    arms = []
    for ux, uy in ((-1, 0), (1, 0), (0, -1), (0, 1)):
        a, b = [x + ux * hi, y + uy * hi], [x + ux * lo, y + uy * lo]
        # start from the end nearer the field centre, so a lead-in never leaves the field
        arms.append([a, b] if math.hypot(*a) <= math.hypot(*b) else [b, a])
    return [ring(x, y, NODE_R, 36)] + arms


def _ring_of_clusters(r, mid):
    return (
        [(sx * r, sy * r) for sx in (-1, 1) for sy in (-1, 1)]
        + [(sx * r, sy * mid) for sx in (-1, 1) for sy in (-1, 1)]
        + [(sx * mid, sy * r) for sx in (-1, 1) for sy in (-1, 1)]
    )


def clusters(field):
    """Cell centres that hold a cluster, (24, 2): the corners and two per side of the outer ring of cells, and the
    same again one and a half cells out from the centre."""
    return np.array(_ring_of_clusters(outer_cell(field), PITCH / 2) + _ring_of_clusters(1.5 * PITCH, PITCH / 2))


def slot(pass_no):
    """Offset of a pass's ring from the cluster centre. Pass 0 is the centre."""
    if pass_no == 0:
        return (0.0, 0.0)
    a = math.radians(60 * (pass_no - 1))
    return (SLOT_MM * math.cos(a), SLOT_MM * math.sin(a))


def edge_rings(field):
    """Rings against the field edge, pass 0 only: between the node columns on every side and one per corner."""
    half = half_nodes(field)
    c = field / 2 - PROBE_R - EDGE_RING_MARGIN
    along = [(k + 0.5) * PITCH for k in range(-half, half)]
    out = [(a, sy * c) for sy in (-1, 1) for a in along] + [(sx * c, a) for sx in (-1, 1) for a in along]
    return np.array(out + [(sx * c, sy * c) for sx in (-1, 1) for sy in (-1, 1)])


def identity(field):
    """The one mark that is not symmetric: an empty cell of the outer ring, on the -x, -y side."""
    outer = outer_cell(field)
    return (-(outer - PITCH), -outer)


def pass_paths(field, pass_no):
    dx, dy = slot(pass_no)
    rings = [ring(cx + dx, cy + dy, PROBE_R, 24) for cx, cy in clusters(field)]
    if pass_no != 0:
        return rings
    half = half_nodes(field)
    paths = []
    for j in range(-half, half + 1):  # row by row, every other row backwards
        cols = range(-half, half + 1) if (j + half) % 2 == 0 else range(half, -half - 1, -1)
        for i in cols:
            paths += node_paths(i * PITCH, j * PITCH)
    paths += rings
    paths += [inward_ring(x, y, PROBE_R, 24) for x, y in edge_rings(field)]
    paths.append(ring(*identity(field), IDENTITY_R, 24))
    return paths


def extent(paths):
    return max(max(abs(p[0]), abs(p[1])) for path in paths for p in path)


def _distance_to_segments(points, segments):
    """Least distance from each point to any of the segments: (P, 2), (S, 2, 2) -> (P,)."""
    a, b = segments[:, 0], segments[:, 1]
    ab = b - a
    den = np.maximum((ab**2).sum(1), 1e-12)
    out = np.full(len(points), np.inf)
    for start in range(0, len(points), 256):
        p = points[start : start + 256, None, :]
        t = np.clip(((p - a[None]) * ab[None]).sum(2) / den[None], 0, 1)
        d = np.linalg.norm(p - (a[None] + t[..., None] * ab[None]), axis=2)
        out[start : start + 256] = d.min(1)
    return out


def dots(field):
    """Nozzle dots, (N, 2): the four quarter points of every cell, dropped where a galvo mark of any pass comes
    within DOT_CLEAR; and outside the field a second lattice, half a pitch over, wherever it keeps DOT_CLEAR from the
    marks and from the first lattice. The edge rings so have dots on their outer side as well."""
    paths = [p for k in range(7) for p in pass_paths(field, k)]
    segments = np.array([(p[i], p[i + 1]) for p in paths for i in range(len(p) - 1)], float)
    reach = dot_reach(field)
    n = int(reach // DOT_PITCH) + 1
    idx = np.arange(-n, n + 1)
    gx, gy = np.meshgrid(idx, idx)  # rows of constant y, as a raster engraves them
    first = np.stack([gx.ravel() * DOT_PITCH + DOT_PITCH / 2, gy.ravel() * DOT_PITCH + DOT_PITCH / 2], 1)
    first = first[np.abs(first).max(1) <= reach]
    first = first[_distance_to_segments(first, segments) >= DOT_CLEAR]
    second = np.stack([gx.ravel() * DOT_PITCH, gy.ravel() * DOT_PITCH], 1)
    far = np.abs(second).max(1)
    second = second[(far >= field / 2 + 0.5) & (far <= reach)]
    second = second[_distance_to_segments(second, segments) >= DOT_CLEAR]
    gap = np.linalg.norm(second[:, None, :] - first[None, :, :], axis=2).min(1)
    return np.vstack([first, second[gap >= DOT_CLEAR]])


def coarse(field):
    """The two sets of the coarse stage, marked at one station. A (the starting parameters): two frames, a centre
    cross and a corner tick on the +x, -y side that tells a mirrored axis. B (bulge changed by COARSE_B_CHANGE): one
    frame between A's two."""
    k = 26.0 / 35.0 if field < 90 else 1.0
    outer, inner, b = 35.0 * k, 17.5 * k, 31.0 * k

    def frame(h):
        return [[0, -h], [h, -h], [h, h], [-h, h], [-h, -h], [0, -h]]

    t = 24.0 * k  # between the inner frame and B, clear of both
    tick = [[t - 4 * k, -t], [t, -t], [t, -t + 4 * k]]
    set_a = [frame(outer), frame(inner), [[-6 * k, 0], [6 * k, 0]], [[0, -6 * k], [0, 6 * k]], tick]
    return {'set_a': set_a, 'set_b': [frame(b)], 'outer': outer, 'inner': inner, 'b': b, 'tick': tick[1]}


def photo_parks(field):
    """Six gantry positions (relative to the lens centre's bed position) for the measurement photos. The camera
    looks at x from -160 to 0 and y from 0 to 140 of the head position, and its near half is the better lit, so the
    parks step in y until every part of the sheet has been in that half of two photos."""
    reach = dot_reach(field)
    span = 2 * reach
    last = span - VIEW_GOOD_H
    starts = [-5.0, -2.0, -2.0 + (last + 2.0) / 3, -2.0 + 2 * (last + 2.0) / 3, last, last + 3.0]
    shifts = [10.0, -10.0, 0.0, -15.0, 15.0, -5.0]
    return [[round(VIEW_HALF_W + dx, 3), round(-reach + s, 3)] for s, dx in zip(starts, shifts)]


def pitch_moves(field):
    """Whole dot pitches the gantry moves between the two photos of the dot-scale check."""
    n = 10 if field < 90 else 14
    return {'pitches': n, 'move': n * DOT_PITCH}


def build(field):
    """Everything Beam Studio needs to run the flow for one field lens, as plain lists."""
    check_field(field)
    d = dots(field)
    return {
        'field': field,
        'pitch': PITCH,
        'grid': GRID[field],
        'passes': [
            {
                'pass': 0,
                'paths': pass_paths(field, 0),
            }
        ]
        + [
            {
                'pass': k,
                'key': key,
                'param': list(param),
                'change': round(probe_change(field, ratio), 6),
                'paths': pass_paths(field, k),
            }
            for k, key, param, ratio in PROBES
        ],
        'dots': np.round(d, 4).tolist(),
        'dot_r': DOT_R,
        'dot_pitch': DOT_PITCH,
        'dot_reach': dot_reach(field),
        'coarse': dict(coarse(field), change=COARSE_B_CHANGE),
        'parks': photo_parks(field),
        'pitch_check': pitch_moves(field),
        'extent': round(max(extent(pass_paths(field, k)) for k in range(7)), 3),
    }
