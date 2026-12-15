"""One parameter set per tile size, from a probe measurement.

The eight coefficients cannot flatten the whole field (12/11), so each set is solved for what its tile
needs: the two sides of every seam landing on each other. For a tile of side T the seam between two
neighbours is the line T/2 from one tile's centre and -T/2 from the other's; the mismatch there is
E(s, T/2) - E(s, -T/2), in both directions. A common offset cancels in it, size and rotation do not.
With the seam walking by +-w, the same for every line within w of the nominal seam.

Unknowns: bulge X, bulge Y, skew (the two skews tied: their difference is a rotation), trapezoid X,
trapezoid Y, rotation, size X, size Y.
"""

import numpy as np
from scipy.interpolate import RectBivariateSpline

from . import ProbeError, layout
from .measure import cubic

SEAM_STEP = 2.5
NODE_WEIGHT = 0.3  # the nodes' own errors, beside the seam mismatches
KEEP = [0, 1, 2, 3, 4, 7, 8, 9]  # of the ten columns of J: no translation
RESPONSE_RANGE = (0.4, 2.5)  # a pass's measured effect against the expected one
MAX_CONDITION = 1e4


def to_record(m, changes, dot_scale=(0.0, 0.0)):
    """The solver's whole input as plain lists (PRD 7.15): kept on the machine so another tile size can be
    solved later without marking again. Responses are per unit of the parameter."""
    changes = np.asarray(changes, float)
    resp = m['resp'] / changes[:, None, None]

    def rows(a):
        return [[None, None] if not np.isfinite(v[0]) else [round(float(v[0]), 4), round(float(v[1]), 4)] for v in a]

    return {
        'v': 1,
        'field': m['field'],
        'dotScale': [float(dot_scale[0]), float(dot_scale[1])],
        'err': rows(m['err_nodes']),
        'edge': rows(m['err_edge']),
        'resp': [
            [[None, None] if not np.isfinite(v[0]) else [round(float(v[0]), 3), round(float(v[1]), 3)] for v in p]
            for p in resp
        ],
        'centreError': [round(float(v), 3) for v in m['centre_error']],
    }


def _array(rows):
    return np.array([[np.nan if v is None else v for v in row] for row in rows], float).reshape(-1, 2)


def _named(base, angle, shape, sx, sy, ang):
    return {
        'field': {'angle': round(float(ang), 3)},
        'galvoParameters': {
            'x': {
                'bulge': round(float(shape[0]), 4),
                'scale': round(float(sx), 3),
                'skew': round(float(shape[2]), 4),
                'trapezoid': round(float(shape[4]), 4),
            },
            'y': {
                'bulge': round(float(shape[1]), 4),
                'scale': round(float(sy), 3),
                'skew': round(float(shape[3]), 4),
                'trapezoid': round(float(shape[5]), 4),
            },
        },
    }


def pairs(field, tile, walk=0.0):
    """Points on the two sides of every seam line of a `tile` mm grid, as seen from the two tiles' own centres."""
    pa, pb = [], []
    limit = field / 2 + 0.01
    for w in np.arange(-walk, walk + 1e-9, SEAM_STEP) if walk else [0.0]:
        for s in np.arange(-tile / 2 - walk, tile / 2 + walk + 1e-9, SEAM_STEP):
            if max(abs(s), tile / 2 + abs(w)) > limit:
                continue
            pa += [(s, tile / 2 + w), (tile / 2 + w, s)]
            pb += [(s, -tile / 2 + w), (-tile / 2 + w, s)]
    return np.array(pa, float).reshape(-1, 2), np.array(pb, float).reshape(-1, 2)


def tile_key(tile):
    return 'full' if tile is None else '%g' % tile


class Solver:
    def __init__(self, record, baseline, size_correction=(0.0, 0.0)):
        """record: to_record()'s dict. baseline: {'field': {'angle'}, 'galvoParameters': {...}} the sheet was marked
        with. size_correction: an extra fractional size error of the measured field (X, Y), beside the dot sheet's
        own scale; for a sheet marked off the calibration height."""
        self.field = field = record['field']
        layout.check_field(field)
        self.nodes = layout.nodes(field)
        e = _array(record['err'])
        if len(e) != len(self.nodes) or not np.isfinite(e).all():
            raise ProbeError('RINGS_MISSING', 'the record does not hold every node')
        corr = np.asarray(record.get('dotScale', (0, 0)), float) + np.asarray(size_correction, float)
        self.e = e + self.nodes * corr
        edge = layout.edge_rings(field)
        ee = _array(record.get('edge') or np.full((len(edge), 2), np.nan).tolist())
        ok = np.isfinite(ee[:, 0]) if len(ee) == len(edge) else np.zeros(len(edge), bool)
        self.edge, self.e_edge = edge[ok], (ee[ok] + edge[ok] * corr if ok.any() else np.zeros((0, 2)))
        self.points = np.vstack([self.nodes, self.edge])
        self.errors = np.vstack([self.e, self.e_edge])

        gp = baseline['galvoParameters']
        self.base = np.array(
            [
                gp['x']['bulge'],
                gp['y']['bulge'],
                gp['x']['skew'],
                gp['y']['skew'],
                gp['x']['trapezoid'],
                gp['y']['trapezoid'],
            ],
            float,
        )
        self.scale = (float(gp['x']['scale']), float(gp['y']['scale']))
        self.angle = float(baseline.get('field', {}).get('angle', 0))

        # the error anywhere: the spline through the node grid inside it, the cubic through nodes and edge rings outside
        n = layout.GRID[field]
        axis = (np.arange(n) - (n - 1) // 2) * layout.PITCH
        grid = self.e.reshape(n, n, 2)  # [row y, column x]
        self._spline = [RectBivariateSpline(axis, axis, grid[..., k].T, kx=3, ky=3) for k in range(2)]
        self._cubic = np.linalg.lstsq(cubic(self.points), self.errors, rcond=None)[0]
        self._inside = axis[-1] + 1e-6

        clusters = layout.clusters(field)
        resp = np.array([_array(p) for p in record['resp']])
        if resp.shape != (6, len(clusters), 2):
            raise ProbeError('RINGS_MISSING', 'the record does not hold six passes of %d clusters' % len(clusters))
        self._coef, self.response_ratio = [], []
        radius = np.hypot(*clusters.T)
        for k in range(6):
            ok = np.isfinite(resp[k, :, 0])
            if ok.sum() < 12:
                raise ProbeError('RINGS_MISSING', 'pass %d has %d usable probe rings' % (k + 1, ok.sum()))
            self._coef.append(np.linalg.lstsq(cubic(clusters[ok]), resp[k, ok], rcond=None)[0])
            outer = ok & (radius >= 0.8 * radius.max())
            expected = layout.PROBES[k][3] * radius[outer]
            self.response_ratio.append(float(np.median(np.hypot(*resp[k, outer].T) / expected)))
        low, high = RESPONSE_RANGE
        bad = [k + 1 for k, v in enumerate(self.response_ratio) if not low <= v <= high]
        if bad:
            raise ProbeError(
                'RESPONSE_OUT_OF_RANGE',
                'pass %s moved the marks %s times what that parameter should'
                % (bad, [round(self.response_ratio[k - 1], 2) for k in bad]),
            )
        # each skew is a shear: x moves with y (skew X) and y with x (skew Y). Their slopes tie the two into one
        # unknown.
        a_ = np.c_[clusters, np.ones(len(clusters))]
        ok2, ok3 = np.isfinite(resp[2, :, 0]), np.isfinite(resp[3, :, 0])
        self._a = np.linalg.lstsq(a_[ok2], resp[2, ok2], rcond=None)[0][1, 0]
        self._b = np.linalg.lstsq(a_[ok3], resp[3, ok3], rcond=None)[0][0, 1]
        if abs(self._a) < 1e-6 or abs(self._b) < 1e-6:
            raise ProbeError('RESPONSE_OUT_OF_RANGE', 'the skew passes did not shear the field')

    def error(self, p):
        p = np.asarray(p, float).reshape(-1, 2)
        out = cubic(p) @ self._cubic
        inside = np.max(np.abs(p), axis=1) <= self._inside
        if inside.any():
            out[inside] = np.stack([self._spline[k].ev(p[inside, 0], p[inside, 1]) for k in range(2)], 1)
        return out

    def jacobian(self, p):
        """(N, 2, 10): what each unknown does at each point. Columns: bulge X, bulge Y, tied skew, trapezoid X,
        trapezoid Y, shift X, shift Y, rotation, size X, size Y."""
        p = np.asarray(p, float).reshape(-1, 2)
        c = cubic(p)
        r = [c @ self._coef[k] for k in range(6)]
        z = 0 * p[:, 0]
        o = 1 + z
        return np.stack(
            [
                r[0],
                r[1],
                r[2] / self._a + r[3] / self._b,
                r[4],
                r[5],
                np.c_[-o, z],
                np.c_[z, -o],
                np.c_[p[:, 1], -p[:, 0]],
                np.c_[-p[:, 0], z],
                np.c_[z, -p[:, 1]],
            ],
            axis=2,
        )

    def _centred(self, sol):
        left = self.errors + np.einsum('nij,j->ni', self.jacobian(self.points), sol)
        return left - left.mean(0)

    def solve(self, tile=None, walk=0.0):
        """tile: side in mm, or None for the whole field (one block standing alone: every mark's own error)."""
        jn = self.jacobian(self.points)
        en = self.errors - self.errors.mean(0)
        rows, rhs, weight = [], [], 1.0
        seam = None
        if tile is not None:
            pa, pb = pairs(self.field, float(tile), float(walk))
            if not len(pa):
                raise ProbeError('TILE_OUT_OF_RANGE', 'a %g mm tile does not fit a %g mm field' % (tile, self.field))
            d0 = self.error(pa) - self.error(pb)
            jd = self.jacobian(pa) - self.jacobian(pb)
            rows.append(np.r_[jd[:, 0, :], jd[:, 1, :]][:, KEEP])
            rhs.append(-np.r_[d0[:, 0], d0[:, 1]])
            weight = NODE_WEIGHT * np.sqrt(len(pa) / len(self.points))
            seam = (pa, pb, d0, jd)
        a = np.vstack(rows + [weight * np.r_[jn[:, 0, :], jn[:, 1, :]][:, KEEP]])
        b = np.concatenate(rhs + [weight * -np.r_[en[:, 0], en[:, 1]]])
        condition = float(np.linalg.cond(a / np.linalg.norm(a, axis=0)))
        if condition > MAX_CONDITION:
            raise ProbeError(
                'ILL_CONDITIONED', 'the measurement does not tell the parameters apart (condition %.0f)' % condition
            )
        sol = np.zeros(10)
        sol[KEEP] = np.linalg.lstsq(a, b, rcond=None)[0]
        shape = self.base + np.array([sol[0], sol[1], sol[2] / self._a, sol[2] / self._b, sol[3], sol[4]])
        out = _named(
            self.base,
            self.angle,
            shape,
            self.scale[0] / (1 + sol[8]),
            self.scale[1] / (1 + sol[9]),
            self.angle - np.degrees(sol[7]),
        )
        left = self._centred(sol)
        dist = np.hypot(*left.T)
        out['predicted'] = {
            'marks_rms': round(float(np.sqrt((dist**2).mean())), 3),
            'marks_max': round(float(dist.max()), 3),
        }
        if seam is not None:
            pa, pb, d0, jd = seam
            dd = np.hypot(*(d0 + np.einsum('nij,j->ni', jd, sol)).T)
            before = np.hypot(*d0.T)
            out['predicted'].update(
                seam_rms=round(float(np.sqrt((dd**2).mean())), 3),
                seam_max=round(float(dd.max()), 3),
                seam_rms_before=round(float(np.sqrt((before**2).mean())), 3),
                seam_max_before=round(float(before.max()), 3),
            )
        out['tile'] = tile
        out['walk'] = walk
        out['condition'] = round(condition, 1)
        return out

    def as_marked(self):
        dist = np.hypot(*(self.errors - self.errors.mean(0)).T)
        return {
            'marks_rms': round(float(np.sqrt((dist**2).mean())), 3),
            'marks_max': round(float(dist.max()), 3),
            'response_ratio': [round(v, 2) for v in self.response_ratio],
        }


def solve(record, baseline, tiles, size_correction=(0.0, 0.0)):
    """tiles: [{'tile': 50, 'walk': 7.5}, {'tile': 80}, {'tile': None}].
    Returns {'sets': {key: set}, 'as_marked': ..., 'field': ...}."""
    s = Solver(record, baseline, size_correction)
    sets = {}
    for t in tiles:
        sets[tile_key(t.get('tile'))] = s.solve(t.get('tile'), t.get('walk') or 0.0)
    return {'sets': sets, 'as_marked': s.as_marked(), 'field': s.field}
