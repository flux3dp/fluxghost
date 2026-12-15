"""The probe calibration as the /ws/opencv commands see it: plain dicts in, plain dicts out.

Photos come one per command and are answered with what was read from them; the commands that solve take
those answers back as JSON. Nothing is kept between commands. See docs/api/opencv.md.
"""

import cv2
import numpy as np

from ..general import open_frame
from . import ProbeError, coarse, layout, measure, photo, pitch, solve

DEFAULT_TILES = {70: [50, 60], 90: [50, 80, 90], 110: [50, 100, 110]}
DEFAULT_TILE = {70: 60, 90: 80, 110: 100}
WALK_MM = {50: 7.5}  # the seam of a 50 mm tile walks; the larger tiles' do not


def _polarity(options):
    p = options.get('polarity', 'bright')
    if p not in ('bright', 'dark'):
        raise ValueError('polarity is "bright" or "dark"')
    return p


def _gray(buf, options):
    """The uploaded raw frame, rectified with the camera parameters in the options."""
    cam = photo.camera(options['camera'])
    box = np.array(options.get('box') or photo.DEFAULT_BOX, float)
    img = cv2.cvtColor(np.array(open_frame(buf).convert('RGB')), cv2.COLOR_RGB2BGR)
    return photo.to_gray(photo.rectify(img, cam, box)), box


def get_layout(options):
    return layout.build(int(options['field']))


def default_tiles(field):
    """What a calibration solves unless told otherwise: the field's tile sizes and the whole field."""
    return [{'tile': t, 'walk': WALK_MM.get(t, 0.0)} for t in DEFAULT_TILES[field]] + [{'tile': None}]


def detect(buf, options):
    """One measurement photo: the rings on it (bed mm, placed by the dots) and how well the dots were read."""
    field = int(options['field'])
    polarity = _polarity(options)
    gray, box = _gray(buf, options)
    dots = layout.dots(field) + np.asarray(options['centre'], float)
    r = photo.read_gray(gray, box, options['park'], dots, polarity)
    advice = photo.exposure_advice(r['stats'], polarity, options.get('band'), options.get('min_share', 0.85))
    return {
        'rings': np.round(r['rings'], 4).tolist(),
        'dots_found': r['dots_found'],
        'dots_in_view': r['dots_in_view'],
        'halves': [dict(h, advice=a) for h, a in zip(r['stats'], advice)],
    }


def pitch_photo(buf, options):
    """A dot-scale photo. Without `first` its marks are returned; with the first photo's marks, the two are
    compared for a head move of `move` mm along `axis` ('x' or 'y')."""
    polarity = _polarity(options)
    gray, box = _gray(buf, options)
    marks = photo.blobs(gray, box, 1 if polarity == 'bright' else -1)
    if options.get('first') is None:
        return {'marks': np.round(marks, 3).tolist()}
    axis = {'x': 0, 'y': 1}[options['axis']]
    return pitch.compare(options['first'], marks, float(options['move']), axis)


def coarse_photo(buf, options):
    gray, box = _gray(buf, options)
    return coarse.read_gray(
        gray, box, np.asarray(options['park'], float), options['centre'], int(options['field']), _polarity(options)
    )


def coarse_solve(options):
    return coarse.solve(options['readings'], int(options['field']), options['baseline'])


def probe_solve(options):
    """From the photos' rings (or a kept record) to one parameter set per tile."""
    baseline = options['baseline']
    out = {}
    if options.get('record') is not None:
        record = options['record']
        field = int(record['field'])
    else:
        field = int(options['field'])
        rings, count, scatter = photo.merge(options['photos'])
        m = measure.measure(rings, field, options['centre'])
        if m['identity'].startswith('mirrored'):
            raise ProbeError(
                'MIRRORED',
                "the sheet is %s: check the galvo head's invert X / invert Y settings"
                % m['identity'].replace('_', ' '),
            )
        record = solve.to_record(m, options['changes'], options.get('dot_scale') or (0.0, 0.0))
        out['measured'] = {
            'rings': len(rings),
            'identity': m['identity'],
            'unassigned': m['unassigned'],
            'edge_rings': int(np.isfinite(m['err_edge'][:, 0]).sum()),
            'photo_scatter_mean': round(float(scatter.mean()), 4) if len(scatter) else None,
            'photo_scatter_max': round(float(scatter.max()), 4) if len(scatter) else None,
            'centre_error': record['centreError'],
        }
    tiles = options.get('tiles') or default_tiles(field)
    out.update(solve.solve(record, baseline, tiles, options.get('size_correction') or (0.0, 0.0)))
    out['record'] = record
    out['default_tile'] = solve.tile_key(DEFAULT_TILE[field])
    return out
