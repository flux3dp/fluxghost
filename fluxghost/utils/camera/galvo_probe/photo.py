"""One raw head-camera frame -> the nozzle dots and the galvo rings on it, in bed mm.

The frame is rectified onto the bed with the camera's parameters (k, d, rvec, tvec), which only has to
be good to a millimetre or so: it makes the dots round and puts each one near where it is looked for.
Every ring is then placed by the dots within RULER_MM of it in the same frame (a local affine from
where the dots were found to where they were designed), so the camera's own error and the sheet's
height cancel.

Marks are brighter than the sheet (black card, MOPA) or darker (cardboard / wood, CO2): `polarity`.
"""

import cv2
import numpy as np

from ..constants import IMAGE_H, IMAGE_W, L_PAD, T_PAD

PX = 20  # px per mm of the rectified image
RULER_MM = 16.0  # dots this near a ring place it
RULER_MIN_DOTS = 6
RULER_MAX_RES = 0.25  # a dot the affine cannot place within this is dropped and the affine fitted again
DOT_MIN_PEAK = 25.0  # least contrast of a dot over its window's sheet
# mm^2 at half its peak. The dots are drawn 0.5 mm^2; at 20% / 500 mm/s / 250 DPI on black card they read
# 0.64-0.96 at exposure 2500 and 0.85-1.22 at 5000 (2026-12-15), and with 0.6 as the limit none was taken.
DOT_AREA = (0.08, 1.6)
DOT_ELONG = 2.0  # longest / shortest axis of a dot: the camera already makes dots 1.3-1.5 tall
DOT_WINDOW = (1.6, 0.9)  # half window, mm: first look, then again around the photo's own offset
SHIFT_MM = 12.0  # the second look is placed by the dots found this near
SHIFT_MIN_DOTS = 5
SATURATED = 250
# Head-relative bed area read from a frame, mm. The frame shows more (the camera looks forwards and down), but
# behind this the head is in the way and beyond it there are under 3 px per mm. Beam Studio's region preview of the
# head camera uses the same area; it can send its own.
DEFAULT_BOX = (-160.0, 0.0, 0.0, 140.0)


def camera(params):
    """k, d, rvec, tvec as arrays, from the parameters Beam Studio keeps for the head camera."""
    try:
        return (
            np.array(params['k'], float).reshape(3, 3),
            np.array(params['d'], float).reshape(4, 1),
            np.array(params['rvec'], float).reshape(1, 1, 3),
            np.array(params['tvec'], float).reshape(1, 1, 3),
        )
    except (KeyError, ValueError, TypeError) as e:
        raise ValueError('camera parameters need k, d, rvec and tvec: %s' % e)


def _project(cam, pts):
    """Head-relative bed mm (N, 2) -> pixel in the frame as the camera sends it, full resolution."""
    k, d, rvec, tvec = cam
    obj = np.c_[pts, np.zeros(len(pts))].reshape(-1, 1, 3)
    return cv2.fisheye.projectPoints(obj, rvec, tvec, k, d)[0].reshape(-1, 2) - (L_PAD, T_PAD)


def rectify(img, cam, box):
    """The frame as a top-down image of `box` (head-relative mm) at PX px/mm. A frame smaller than the sensor's
    full size is taken as the same view scaled down."""
    x0, y0, x1, y1 = box
    w, h = int((x1 - x0) * PX), int((y1 - y0) * PX)
    xs = x0 + (np.arange(w) + 0.5) / PX
    ys = y0 + (np.arange(h) + 0.5) / PX
    gx, gy = np.meshgrid(xs, ys)
    uv = _project(cam, np.stack([gx.ravel(), gy.ravel()], 1)).reshape(h, w, 2)
    sx, sy = img.shape[1] / IMAGE_W, img.shape[0] / IMAGE_H
    return cv2.remap(
        img,
        (uv[..., 0] * sx).astype(np.float32),
        (uv[..., 1] * sy).astype(np.float32),
        cv2.INTER_CUBIC,
        borderMode=cv2.BORDER_CONSTANT,
        borderValue=0,
    )


def marks_image(gray, sign, size_mm=2.0):
    """What stands out of the sheet by `sign`, as a top-hat image (uint8): lines and dots up to size_mm wide."""
    g = np.clip(gray if sign > 0 else 255.0 - gray, 0, 255).astype(np.uint8)
    k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (int(size_mm * PX) | 1, int(size_mm * PX) | 1))
    return cv2.morphologyEx(g, cv2.MORPH_TOPHAT, k).astype(np.float32)


def blobs(gray, box, sign):
    """Every dot-sized mark of a rectified frame, head-relative mm (N, 2): what the dot-scale check compares
    between two photos. Dots and rings both serve."""
    top = marks_image(gray, sign)
    n, lab, stats, _ = cv2.connectedComponentsWithStats((top > 22).astype(np.uint8))
    out = []
    for i in range(1, n):
        x, y, w, h, area = stats[i]
        if not (4 <= h <= 40 and 4 <= w <= 40) or not 0.08 <= area / PX**2 <= 2.0:
            continue
        v = top[y : y + h, x : x + w] * (lab[y : y + h, x : x + w] == i)
        yy, xx = np.mgrid[y : y + h, x : x + w]
        out.append(((xx * v).sum() / v.sum() / PX + box[0], (yy * v).sum() / v.sum() / PX + box[1]))
    return np.array(out).reshape(-1, 2)


def to_gray(img):
    return (img if img.ndim == 2 else cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)).astype(np.float32)


def _core(window, sign, xx, yy, glare=False):
    """Centroid (window px) of a round, dot-sized blob standing out of the window by `sign` (+1 brighter, -1 darker).
    With `glare`, a window with white in it other than the blob itself is refused: a bright dot cannot be told from
    a reflection. The dot's own white does not count -- a well exposed dot is white (2026-12-15: at exposure 5000
    every window was refused for the dot in it)."""
    v = sign * (window - np.median(window))
    peak = v.max()
    if peak < DOT_MIN_PEAK:
        return None
    mask = (v >= 0.5 * peak).astype(np.uint8)
    lab = cv2.connectedComponents(mask)[1]
    mask = lab == lab[np.unravel_index(np.argmax(v), v.shape)]
    if glare and ((window >= SATURATED) & ~mask).mean() > 0.02:
        return None
    area = mask.sum() / PX**2
    if not DOT_AREA[0] <= area <= DOT_AREA[1]:
        return None  # a galvo line, a blotch, a speck
    ys, xs = np.nonzero(mask)
    if len(xs) <= 2:
        return None
    ev = np.linalg.eigvalsh(np.cov(np.stack([xs, ys])))
    if ev[0] <= 0 or np.sqrt(ev[1] / ev[0]) > DOT_ELONG:
        return None  # part of a line
    weight = v * mask
    return np.array([(xx * weight).sum(), (yy * weight).sum()]) / weight.sum()


def dot_cores(gray, nominal, box, win, sign):
    """Where the dot near each designed position is, head-relative mm; NaN where there is none. Only a round blob of
    a dot's size counts: a galvo line reaching into the window is longer."""
    out = np.full(nominal.shape, np.nan)
    h = int(win * PX)
    yy, xx = np.mgrid[0 : 2 * h, 0 : 2 * h]
    for i, (x, y) in enumerate(nominal):
        cx, cy = (x - box[0]) * PX, (y - box[1]) * PX
        if not (np.isfinite(cx) and np.isfinite(cy)):
            continue
        x0, y0 = int(cx) - h, int(cy) - h
        if x0 < 0 or y0 < 0 or x0 + 2 * h >= gray.shape[1] or y0 + 2 * h >= gray.shape[0]:
            continue
        window = gray[y0 : y0 + 2 * h, x0 : x0 + 2 * h]
        c = _core(window, sign, xx, yy, glare=sign > 0)
        if c is not None:
            out[i] = (np.array([x0, y0]) + c + 0.5) / PX + box[:2]
    return out


def find_rings(gray, box, sign):
    """Every closed loop of a ring's size: (x, y, r, stroke width) in head-relative mm. The centre and radius come
    from the stroke's outer and inner edges, so a thicker or thinner stroke does not move them."""
    g = np.clip(gray if sign > 0 else 255.0 - gray, 0, 255).astype(np.uint8)
    k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (int(4 * PX) | 1, int(4 * PX) | 1))
    top = cv2.morphologyEx(g, cv2.MORPH_TOPHAT, k)
    thr = max(12, int(np.percentile(top, 99.5) * 0.35))
    mask = (top > thr).astype(np.uint8)
    contours, hier = cv2.findContours(mask, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_NONE)
    out = []
    if hier is None:
        return np.zeros((0, 4))
    hier = hier[0]
    for i, c in enumerate(contours):
        if hier[i][3] != -1 or hier[i][2] == -1:  # outer contours that enclose a hole
            continue
        hole = contours[hier[i][2]]
        if len(c) < 12 or len(hole) < 8:
            continue
        (ox, oy), (ow, oh), _ = cv2.fitEllipse(c)
        (ix, iy), (iw, ih), _ = cv2.fitEllipse(hole)
        ro, ri = (ow + oh) / 4 / PX, (iw + ih) / 4 / PX
        if not (0.2 < ri < ro < 2.5) or max(ow, oh) > 1.4 * min(ow, oh):
            continue
        cx, cy = (ox + ix) / 2, (oy + iy) / 2
        out.append((box[0] + cx / PX, box[1] + cy / PX, (ro + ri) / 2, ro - ri))
    return np.array(out).reshape(-1, 4)


def _halves(gray, box, region, found, expected):
    """Exposure figures for the near and far half of the sheet in this frame (frame y below / above its middle)."""
    x0, y0, x1, y1 = box
    mid = (y0 + y1) / 2
    out = []
    for name, lo, hi in (('near', y0, mid), ('far', mid, y1)):
        rx0, ry0, rx1, ry1 = max(region[0], x0), max(region[1], lo), min(region[2], x1), min(region[3], hi)
        if rx1 - rx0 < 5 or ry1 - ry0 < 5:
            out.append({'half': name, 'expected': 0, 'found': 0})
            continue
        crop = gray[int((ry0 - y0) * PX) : int((ry1 - y0) * PX), int((rx0 - x0) * PX) : int((rx1 - x0) * PX)]
        sel = (expected[:, 1] >= lo) & (expected[:, 1] < hi)
        out.append(
            {
                'half': name,
                'expected': int(sel.sum()),
                'found': int((sel & found).sum()),
                'sheet': round(float(np.median(crop)), 1),
                'saturated': round(float((crop >= SATURATED).mean()), 4),
            }
        )
    return out


def exposure_advice(halves, polarity, band=None, min_share=0.85, max_saturated=0.02):
    """For each half: 'ok', 'lower', 'raise' or 'none' (nothing of the sheet is in it). Enough dots found is ok
    whatever the sheet looks like; otherwise too much white, or a sheet brighter than the band, asks for less
    exposure and a sheet darker than it for more."""
    band = band or ((40, 100) if polarity == 'bright' else (120, 200))
    out = []
    for h in halves:
        if h['expected'] < 8:
            out.append('none')
        elif h['found'] >= min_share * h['expected']:
            out.append('ok')
        elif h['saturated'] > max_saturated or h['sheet'] > band[1]:
            out.append('lower')
        elif h['sheet'] < band[0]:
            out.append('raise')
        else:
            out.append('lower' if polarity == 'bright' else 'raise')  # in the band and still not read: less glare
    return out


def read(img, cam, park, dots_bed, polarity='bright', box=None):
    """One raw frame taken with the head at `park` (bed mm): rectified, then read_gray()."""
    box = np.array(box if box is not None else DEFAULT_BOX, float)
    return read_gray(to_gray(rectify(img, cam, box)), box, park, dots_bed, polarity)


def read_gray(gray, box, park, dots_bed, polarity='bright'):
    """A rectified frame (PX px/mm, covering `box` head-relative mm) taken with the head at `park`. Returns
    rings   (N, 4): x, y (bed mm, placed by the dots), r, stroke width
    dots    (D, 2): where each of dots_bed was found, bed mm as the camera alone puts it (NaN: not found)
    raw     (M, 4): every ring as the camera alone puts it, for the stages that have no dots yet
    stats   dots found / expected and the sheet's brightness, for each half of the frame
    """
    sign = 1 if polarity == 'bright' else -1
    park = np.asarray(park, float)
    box = np.asarray(box, float)
    raw = find_rings(gray, box, sign)
    dots_bed = np.asarray(dots_bed, float).reshape(-1, 2)
    rel = dots_bed - park
    first = dot_cores(gray, rel, box, DOT_WINDOW[0], sign)
    seen = np.isfinite(first[:, 0])
    in_view = (rel[:, 0] > box[0] + 2) & (rel[:, 0] < box[2] - 2) & (rel[:, 1] > box[1] + 2) & (rel[:, 1] < box[3] - 2)
    if seen.sum() >= 3:
        shift = np.median(first[seen] - rel[seen], axis=0)  # the photo's own offset, from the dots
        meas = dot_cores(gray, rel + shift, box, DOT_WINDOW[1], sign)  # a window that misses the galvo marks
        # One offset for the whole photo does not hold everywhere: it differs across a frame by more than a 1 mm
        # dot leaves spare in the window, and a dot cut by the window's edge reads as part of a line (2026-12-15:
        # 33 dots in one corner of a frame, every one found by the first look). A dot not read that way is looked
        # for again where the dots around it say it is -- the median offset of those found within SHIFT_MM, not
        # the dot's own first reading, which may be a galvo mark.
        off = first - rel
        lost = np.where(~np.isfinite(meas[:, 0]))[0]
        local = np.full(rel.shape, np.nan)
        for i in lost:
            near = seen & (np.hypot(*(rel - rel[i]).T) <= SHIFT_MM)
            if near.sum() >= SHIFT_MIN_DOTS:
                local[i] = rel[i] + np.median(off[near], axis=0)
        if len(lost):
            meas[lost] = dot_cores(gray, local, box, DOT_WINDOW[1], sign)[lost]
    else:
        meas = first
    ok = np.isfinite(meas[:, 0])
    rings = []
    for x, y, r, w in raw:
        p = np.array([x, y])
        sel = ok & (np.hypot(*(rel - p).T) <= RULER_MM)
        if sel.sum() < RULER_MIN_DOTS:
            continue
        if np.min(np.hypot(*(meas[ok] - p).T)) < 0.8:
            continue  # a dot read as a ring
        keep = np.where(sel)[0]
        for _ in range(2):
            a = np.c_[meas[keep], np.ones(len(keep))]
            t, *_ = np.linalg.lstsq(a, rel[keep], rcond=None)
            res = np.hypot(*(a @ t - rel[keep]).T)
            good = keep[res <= RULER_MAX_RES]
            if len(good) == len(keep) or len(good) < RULER_MIN_DOTS:
                break
            keep = good
        if len(good) < RULER_MIN_DOTS:
            continue
        q = np.r_[p, 1] @ t
        rings.append((q[0] + park[0], q[1] + park[1], r, w))
    region = (rel[:, 0].min() - 1, rel[:, 1].min() - 1, rel[:, 0].max() + 1, rel[:, 1].max() + 1) if len(rel) else box
    stats = _halves(gray, box, region, ok & in_view, np.where(in_view[:, None], rel, np.nan))
    raw_bed = raw.copy()
    raw_bed[:, :2] += park
    return {
        'rings': np.array(rings).reshape(-1, 4),
        'dots': meas + park,
        'raw': raw_bed,
        'stats': stats,
        'dots_found': int((ok & in_view).sum()),
        'dots_in_view': int(in_view.sum()),
        'box': box.tolist(),
    }


def merge(sets, tol=0.8, max_spread=0.08):
    """The same ring across photos, averaged. A reading further than max_spread from the ring's median is left out;
    a ring left with fewer than two readings is kept only when it was seen in one photo alone (`single`).
    Returns rings (N, 4), how many readings each has, and every reading's distance from its ring's mean."""
    pts = [(i, r) for i, s in enumerate(sets) for r in np.asarray(s).reshape(-1, 4)]
    used = [False] * len(pts)
    out, count, scatter = [], [], []
    for a, (i, r) in enumerate(pts):
        if used[a]:
            continue
        group, photos = [r], {i}
        used[a] = True
        for b in range(a + 1, len(pts)):
            j, s = pts[b]
            if not used[b] and j not in photos and np.hypot(*(s[:2] - r[:2])) < tol:
                group.append(s)
                photos.add(j)
                used[b] = True
        g = np.array(group)
        if len(g) > 2:
            keep = np.hypot(*(g[:, :2] - np.median(g[:, :2], axis=0)).T) <= max_spread
            if keep.sum() >= 2:
                g = g[keep]
        elif len(g) == 2 and np.hypot(*(g[0, :2] - g[1, :2])) > 2 * max_spread:
            continue  # two readings that disagree: neither can be trusted
        out.append(g.mean(0))
        count.append(len(g))
        if len(g) > 1:
            scatter.extend(np.hypot(*(g[:, :2] - g[:, :2].mean(0)).T))
    return np.array(out).reshape(-1, 4), np.array(count, int), np.array(scatter)
