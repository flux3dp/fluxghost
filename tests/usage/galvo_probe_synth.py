"""Synthetic sheets for the probe calibration tests: what the head camera would show, already rectified.

A galvo with known wrong parameters marks the layout; the nozzle marks the dots where they are designed.
The 'camera' then looks at the bed with an error of its own (a size error and a shift), which the dots
are there to cancel.
"""

import cv2
import numpy as np

from fluxghost.utils.camera.galvo_probe import layout
from fluxghost.utils.camera.galvo_probe.photo import DEFAULT_BOX, PX

SHIFT = 4  # sub-pixel bits for cv2 drawing


def responses(p, field):
    """What one unit of each shape parameter does at field point (x, y), in the order of layout.PROBES: about the
    share of the radius layout.PROBES expects at the outer clusters."""
    x, y = np.asarray(p, float).reshape(-1, 2).T
    z = 0 * x
    r = layout.outer_cell(field)
    alpha, beta = 0.3 / r**2, 0.55 / r
    return [
        np.c_[alpha * x * y * y, z],
        np.c_[z, alpha * y * x * x],
        np.c_[0.87 * y, z],
        np.c_[z, 0.87 * x],
        np.c_[beta * x * y, z],
        np.c_[z, beta * x * y],
    ]


class Galvo:
    """Where a commanded field point lands on the bed. `off` is how far each shape parameter is from its ideal
    value, `size` the fractional size error per axis, `turn` radians, `mirror` flips an axis."""

    def __init__(
        self, field, centre, off=(0, 0, 0, 0, 0, 0), size=(0.0, 0.0), turn=0.0, shift=(0.0, 0.0), mirror=(1, 1)
    ):
        self.field = field
        self.centre = np.asarray(centre, float)
        self.off = np.asarray(off, float)
        self.size = np.asarray(size, float)
        self.turn = turn
        self.shift = np.asarray(shift, float)
        self.mirror = np.asarray(mirror, float)

    def land(self, p, override=None):
        p = np.asarray(p, float).reshape(-1, 2)
        off = self.off + (0 if override is None else np.asarray(override, float))
        out = p * (1 + self.size) + np.c_[-self.turn * p[:, 1], self.turn * p[:, 0]]
        for k, r in enumerate(responses(p, self.field)):
            out = out + off[k] * r
        return out * self.mirror + self.centre + self.shift


def densify(path, step=1.0):
    """A polyline with a vertex at least every `step` mm: the galvo bends a line all along it, not at its ends."""
    p = np.asarray(path, float)
    out = [p[:1]]
    for a, b in zip(p[:-1], p[1:]):
        n = max(1, int(np.ceil(np.linalg.norm(b - a) / step)))
        out.append(a + (b - a) * (np.arange(1, n + 1) / n)[:, None])
    return np.vstack(out)


def camera_view(bed, park, scale=1.004, shift=(0.3, -0.2)):
    """Bed mm -> where the rectified frame shows it, head-relative mm."""
    return (np.asarray(bed, float) - park) * scale + shift


def _px(p, box):
    return np.round((np.asarray(p, float) - box[:2]) * PX * (1 << SHIFT) - (1 << SHIFT) / 2).astype(np.int32)


def render(
    park,
    polylines_bed,
    dots_bed,
    polarity='bright',
    box=DEFAULT_BOX,
    sheet=30,
    mark=200,
    line_mm=0.25,
    dot_r=0.34,
    drop_dots=None,
):
    """A rectified frame: polylines (bed mm) as lines, dots as discs."""
    box = np.asarray(box, float)
    w, h = int((box[2] - box[0]) * PX), int((box[3] - box[1]) * PX)
    bg, fg = (sheet, mark) if polarity == 'bright' else (255 - sheet, 255 - mark)
    img = np.full((h, w), bg, np.uint8)
    thick = max(1, round(line_mm * PX))
    for path in polylines_bed:
        pts = _px(camera_view(path, park), box)
        cv2.polylines(img, [pts.reshape(-1, 1, 2)], False, int(fg), thick, cv2.LINE_AA, SHIFT)
    for i, d in enumerate(np.asarray(dots_bed, float).reshape(-1, 2)):
        if drop_dots is not None and i in drop_dots:
            continue
        c = _px(camera_view(d[None], park), box)[0]
        cv2.circle(img, (int(c[0]), int(c[1])), int(dot_r * PX * (1 << SHIFT)), int(fg), -1, cv2.LINE_AA, SHIFT)
    return cv2.GaussianBlur(img, (0, 0), 1.2).astype(np.float32)


def sheet_paths(field, galvo, changes):
    """Every pass's polylines as they land on the bed."""
    out = []
    for k in range(7):
        override = None
        if k:
            override = np.zeros(6)
            override[k - 1] = changes[k - 1]
        out += [galvo.land(densify(p), override) for p in layout.pass_paths(field, k)]
    return out


def changes(field):
    return [layout.probe_change(field, ratio) for _, _, _, ratio in layout.PROBES]
