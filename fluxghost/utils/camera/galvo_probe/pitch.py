"""The dot sheet's own scale against the gantry. Two photos whose head positions differ by a whole number
of dot pitches: a dot k pitches along the sheet lands on the same camera pixels, so the camera's own error
cancels and what is left is (k pitches on the sheet) - (the gantry's move).
"""

import numpy as np
from scipy.spatial import cKDTree

from . import ProbeError

MIN_MARKS = 20
MIN_MATCHED = 15


def compare(first, second, move, axis):
    """first, second: marks of the two photos, head-relative mm; the head moved `move` mm along `axis` (0 = x,
    1 = y) between them. Returns the sheet's scale along that axis as a fraction (+: k pitches on the sheet are
    longer than the move), its standard error, and how the sheet is turned."""
    a, b = np.asarray(first, float).reshape(-1, 2), np.asarray(second, float).reshape(-1, 2)
    if len(a) < MIN_MARKS or len(b) < MIN_MARKS:
        raise ProbeError('DOTS_TOO_FEW', 'the dot-scale photos show %d and %d marks' % (len(a), len(b)))
    tree = cKDTree(a)
    d, j = tree.query(b, distance_upper_bound=1.6)
    ok = np.isfinite(d)
    dv = b[ok] - a[j[ok]]
    hist, xe, ye = np.histogram2d(dv[:, 0], dv[:, 1], bins=32, range=[[-1.6, 1.6], [-1.6, 1.6]])
    i0, i1 = np.unravel_index(np.argmax(hist), hist.shape)
    shift = np.array([xe[i0] + 0.05, ye[i1] + 0.05])
    for _ in range(3):  # match again around the common shift, tightly
        d, j = cKDTree(a + shift).query(b, distance_upper_bound=0.3)
        ok = np.isfinite(d)
        if ok.sum() < MIN_MATCHED:
            break
        dv = b[ok] - a[j[ok]]
        shift = np.median(dv, axis=0)
    keep = np.hypot(*(dv - shift).T) < 0.2
    if keep.sum() < MIN_MATCHED:
        raise ProbeError('DOTS_TOO_FEW', 'only %d marks are in both dot-scale photos' % keep.sum())
    dv = dv[keep]
    mean, se = dv.mean(0), dv.std(0) / np.sqrt(len(dv))
    other = 1 - axis
    return {
        'scale': float(mean[axis] / move),
        'scale_se': float(se[axis] / abs(move)),
        'along_mm': float(mean[axis]),
        'across_mm': float(mean[other]),
        'turn_deg': float(np.degrees(mean[other] / move) * (1 if axis == 0 else -1)),
        'matched': len(dv),
        'marks': [len(a), len(b)],
    }
