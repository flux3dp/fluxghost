"""Unit tests for the probe-based galvo calibration (fluxghost/utils/camera/galvo_probe).

No server, no hardware. Synthetic sheets (tests/usage/galvo_probe_synth.py) for every field lens and
both mark polarities, and one real run (2026-12-11, MOPA 90) kept as the rings read from its twelve
photos plus one of the photos. Spec: beam-studio docs/prd/hexa-ii-galvo/galvo-probe-calibration.md.
"""

import json
import os
import unittest

import cv2
import numpy as np

from fluxghost.utils.camera.galvo_probe import ProbeError, coarse, layout, measure, photo, pitch, solve
from fluxghost.utils.camera.general import open_frame
from tests.usage import galvo_probe_synth as synth

FIXTURES = os.path.join(os.path.dirname(__file__), 'fixtures', 'galvo_probe')
CENTRE = np.array([350.0, 250.0])
BASELINE = {
    'field': {'angle': 0.1},
    'galvoParameters': {
        'x': {'bulge': 0.95, 'scale': 80.0, 'skew': 1.0, 'trapezoid': 1.0},
        'y': {'bulge': 1.05, 'scale': 71.0, 'skew': 1.0, 'trapezoid': 1.0},
    },
}
OFF = (0.012, -0.015, 0.003, 0.0, -0.004, 0.005)  # how far each shape parameter is from its ideal value


def _segments(paths):
    return np.array([(p[i], p[i + 1]) for p in paths for i in range(len(p) - 1)], float)


def read_sheet(field, galvo, polarity='bright', drop_node=None):
    """Photograph a synthetic sheet at the layout's parks and return the merged rings."""
    ch = synth.changes(field)
    paths = synth.sheet_paths(field, galvo, ch)
    if drop_node is not None:
        paths = paths[: drop_node * 5] + paths[drop_node * 5 + 5 :]  # a node is its ring and four arms
    dots = layout.dots(field) + CENTRE
    sets, found = [], []
    for dx, dy in layout.photo_parks(field):
        park = CENTRE + (dx, dy)
        r = photo.read_gray(synth.render(park, paths, dots, polarity), photo.DEFAULT_BOX, park, dots, polarity)
        sets.append(r['rings'])
        found.append(r['dots_found'] / max(r['dots_in_view'], 1))
    rings, count, scatter = photo.merge(sets)
    return rings, ch, {'found': found, 'scatter': scatter, 'count': count}


class LayoutTest(unittest.TestCase):
    def test_every_field_keeps_its_clearances(self):
        for field in (70, 90, 110):
            with self.subTest(field=field):
                paths = [p for k in range(7) for p in layout.pass_paths(field, k)]
                dots = layout.dots(field)
                self.assertGreaterEqual(layout._distance_to_segments(dots, _segments(paths)).min(), layout.DOT_CLEAR)
                gaps = np.linalg.norm(dots[:, None] - dots[None], axis=2) + np.eye(len(dots)) * 99
                self.assertGreaterEqual(gaps.min(), layout.DOT_CLEAR)
                # nothing the galvo marks leaves the field, and the edge rings reach its edge
                self.assertLessEqual(layout.extent(paths), field / 2 - layout.EDGE_RING_MARGIN + 1e-9)
                self.assertAlmostEqual(layout.extent(paths), field / 2 - layout.EDGE_RING_MARGIN, places=6)
                self.assertEqual(len(layout.nodes(field)), layout.GRID[field] ** 2)
                self.assertEqual(len(layout.clusters(field)), 24)
                self.assertEqual(len(layout.edge_rings(field)), 4 * (layout.GRID[field] - 1) + 4)
                self.assertGreater(len(dots), 250)

    def test_marks_do_not_touch_each_other(self):
        for field in (70, 90, 110):
            with self.subTest(field=field):
                # every ring centre of every pass, with its radius: no two rings nearer than 0.6 mm edge to edge
                rings = [(p, layout.NODE_R) for p in layout.nodes(field)]
                rings += [
                    (np.array(c) + layout.slot(k), layout.PROBE_R) for c in layout.clusters(field) for k in range(7)
                ]
                rings += [(p, layout.PROBE_R) for p in layout.edge_rings(field)]
                rings.append((np.array(layout.identity(field)), layout.IDENTITY_R))
                c = np.array([r[0] for r in rings])
                rad = np.array([r[1] for r in rings])
                gap = np.linalg.norm(c[:, None] - c[None], axis=2) - rad[:, None] - rad[None] + np.eye(len(c)) * 99
                self.assertGreaterEqual(gap.min(), 0.6)
                # and no small ring nearer than 0.6 mm to a node's arms
                arms = _segments([a for x, y in layout.nodes(field) for a in layout.node_paths(x, y)[1:]])
                small = c[len(layout.nodes(field)) :]
                self.assertGreaterEqual(layout._distance_to_segments(small, arms).min() - layout.PROBE_R, 0.6)

    def test_ninety_is_the_sheet_marked_on_the_machine(self):
        # 2026-12-14: the 90edge3 layout of the prototype had 400 dots out to 49.875
        dots = layout.dots(90)
        self.assertEqual(len(dots), 400)
        self.assertAlmostEqual(np.abs(dots).max(), 49.875)

    def test_parks_put_every_part_of_the_sheet_in_the_good_half_twice(self):
        for field in (70, 90, 110):
            reach = layout.dot_reach(field)
            for y in np.arange(-reach, reach + 0.1, 1.0):
                seen = sum(1 for _, py in layout.photo_parks(field) if py <= y <= py + layout.VIEW_GOOD_H)
                self.assertGreaterEqual(seen, 2, 'field %d, y %g' % (field, y))
            for px, _ in layout.photo_parks(field):  # and the whole width is in every photo
                self.assertLessEqual(px - 160 + 2, -reach)
                self.assertGreaterEqual(px - 2, reach)

    def test_build_is_plain_data_and_quick(self):
        out = layout.build(110)
        json.dumps(out)
        self.assertEqual([p['pass'] for p in out['passes']], list(range(7)))
        self.assertEqual(len(out['parks']), 6)
        with self.assertRaises(ValueError):
            layout.build(100)


class ProbeFlowTest(unittest.TestCase):
    def check(self, field, polarity):
        galvo = synth.Galvo(field, CENTRE, off=OFF, size=(0.004, -0.003), turn=np.radians(0.2), shift=(0.8, -0.5))
        rings, ch, info = read_sheet(field, galvo, polarity)
        self.assertGreater(min(info['found']), 0.9)
        m = measure.measure(rings, field, CENTRE)
        self.assertEqual(m['identity'], 'ok')
        self.assertTrue(np.isfinite(m['err_edge']).all())
        self.assertTrue(np.isfinite(m['resp']).all())
        np.testing.assert_allclose(m['centre_error'], (0.8, -0.5), atol=0.03)
        record = solve.to_record(m, ch)
        json.dumps(record)
        out = solve.solve(record, BASELINE, [{'tile': None}, {'tile': 50, 'walk': 7.5}, {'tile': field - 10}])
        full = out['sets']['full']
        gp, base = full['galvoParameters'], BASELINE['galvoParameters']
        got = [
            gp['x']['bulge'] - base['x']['bulge'],
            gp['y']['bulge'] - base['y']['bulge'],
            gp['x']['skew'] - 1,
            gp['y']['skew'] - 1,
            gp['x']['trapezoid'] - 1,
            gp['y']['trapezoid'] - 1,
        ]
        # the two skews are tied: only their sum (the shear) is solved, the difference goes to the angle
        want = [-OFF[0], -OFF[1], -(OFF[2] + OFF[3]) / 2, -(OFF[2] + OFF[3]) / 2, -OFF[4], -OFF[5]]
        np.testing.assert_allclose(got, want, atol=0.0012)
        self.assertAlmostEqual(gp['x']['scale'], base['x']['scale'] / 1.004, delta=0.03)
        self.assertAlmostEqual(gp['y']['scale'], base['y']['scale'] / 0.997, delta=0.03)
        self.assertLess(full['predicted']['marks_max'], 0.06)
        self.assertGreater(out['as_marked']['marks_max'], 0.3)
        for key in ('50', '%g' % (field - 10)):
            self.assertLess(out['sets'][key]['predicted']['seam_max'], 0.06)
            self.assertGreater(out['sets'][key]['predicted']['seam_max_before'], 0.2)

    def test_field_70(self):
        self.check(70, 'bright')

    def test_field_90(self):
        self.check(90, 'bright')

    def test_field_110(self):
        self.check(110, 'bright')

    def test_dark_marks_on_a_light_sheet(self):
        self.check(90, 'dark')

    def test_the_camera_error_cancels(self):
        # the synthetic camera is 0.4 % large and 0.36 mm off: rings placed by the dots must not show it
        galvo = synth.Galvo(90, CENTRE)
        rings, _, info = read_sheet(90, galvo)
        m = measure.measure(rings, 90, CENTRE)
        self.assertLess(np.abs(m['err_nodes']).max(), 0.03)
        self.assertLess(np.abs(m['err_edge']).max(), 0.04)
        self.assertLess(info['scatter'].max(), 0.03)

    def test_a_missing_node_is_reported(self):
        with self.assertRaises(ProbeError) as e:
            rings, _, _ = read_sheet(90, synth.Galvo(90, CENTRE), drop_node=40)
            measure.measure(rings, 90, CENTRE)
        self.assertEqual(e.exception.info, 'RINGS_MISSING')

    def test_a_mirrored_axis_shows_in_the_identity_ring(self):
        rings, _, _ = read_sheet(90, synth.Galvo(90, CENTRE, mirror=(-1, 1)))
        self.assertEqual(measure.measure(rings, 90, CENTRE)['identity'], 'mirrored_x')

    def test_a_pass_that_did_nothing_is_refused(self):
        rings, ch, _ = read_sheet(90, synth.Galvo(90, CENTRE, off=OFF))
        m = measure.measure(rings, 90, CENTRE)
        m['resp'][2] *= 0.1
        with self.assertRaises(ProbeError) as e:
            solve.solve(solve.to_record(m, ch), BASELINE, [{'tile': None}])
        self.assertEqual(e.exception.info, 'RESPONSE_OUT_OF_RANGE')

    def test_a_tile_larger_than_the_field_is_refused(self):
        rings, ch, _ = read_sheet(70, synth.Galvo(70, CENTRE))
        record = solve.to_record(measure.measure(rings, 70, CENTRE), ch)
        with self.assertRaises(ProbeError) as e:
            solve.solve(record, BASELINE, [{'tile': 80}])
        self.assertEqual(e.exception.info, 'TILE_OUT_OF_RANGE')

    def test_the_dot_scale_goes_into_the_size(self):
        rings, ch, _ = read_sheet(90, synth.Galvo(90, CENTRE))
        m = measure.measure(rings, 90, CENTRE)
        plain = solve.solve(solve.to_record(m, ch), BASELINE, [{'tile': None}])['sets']['full']
        long_x = solve.solve(solve.to_record(m, ch, dot_scale=(0.001, 0.0)), BASELINE, [{'tile': None}])['sets']['full']
        # dots 0.1 % long in X: the field is that much larger than it reads, so the scale comes down by 0.1 %
        self.assertAlmostEqual(
            long_x['galvoParameters']['x']['scale'] / plain['galvoParameters']['x']['scale'], 1 / 1.001, places=4
        )
        self.assertAlmostEqual(
            long_x['galvoParameters']['y']['scale'], plain['galvoParameters']['y']['scale'], places=2
        )


class RealRunTest(unittest.TestCase):
    """2026-12-11, HEXA G MOPA 90, black card: the sheet of the full flow from the initial state."""

    def setUp(self):
        with open(os.path.join(FIXTURES, 'run-1211.json')) as f:
            self.run = json.load(f)

    def test_one_photo_reads_as_it_did(self):
        cam = photo.camera(self.run['camera'])
        with open(os.path.join(FIXTURES, 'mk-p1-x420-y200-e2500.jpg'), 'rb') as f:
            buf = f.read()
        img = cv2.cvtColor(np.array(open_frame(buf).convert('RGB')), cv2.COLOR_RGB2BGR)
        r = photo.read(img, cam, [420, 200], np.array(self.run['dots']) + self.run['centre'])
        self.assertEqual(len(r['rings']), 257)
        self.assertEqual(r['dots_found'], 283)
        self.assertEqual(photo.exposure_advice(r['stats'], 'bright'), ['ok', 'ok'])
        want = np.array(self.run['photos']['mk-p1-x420-y200-e2500'])
        np.testing.assert_allclose(
            r['rings'][np.lexsort(r['rings'][:, :2].T)], want[np.lexsort(want[:, :2].T)], atol=1e-3
        )

    def test_the_sets_are_the_ones_the_machine_was_left_with(self):
        rings, count, scatter = photo.merge(list(self.run['photos'].values()))
        self.assertEqual(len(rings), 257)
        self.assertLess(scatter.mean(), 0.02)
        # that sheet had no edge rings yet and its identity ring was too small to read
        m = measure.measure(rings, 90, self.run['centre'], edge_min_share=0)
        record = solve.to_record(m, self.run['changes'], dot_scale=self.run['dot_scale'])
        out = solve.solve(
            record,
            self.run['baseline'],
            [{'tile': None}, {'tile': 50, 'walk': 7.5}, {'tile': 80}, {'tile': 90}],
            size_correction=self.run['size_correction'],
        )
        self.assertAlmostEqual(out['as_marked']['marks_rms'], 0.15, delta=0.01)
        for key, want in self.run['expected'].items():
            got = out['sets'][key]
            gp = got['galvoParameters']
            shape = [
                gp['x']['bulge'],
                gp['y']['bulge'],
                gp['x']['skew'],
                gp['y']['skew'],
                gp['x']['trapezoid'],
                gp['y']['trapezoid'],
            ]
            np.testing.assert_allclose(shape, want[:6], atol=0.0005, err_msg=key)
            np.testing.assert_allclose([gp['x']['scale'], gp['y']['scale']], want[6:8], rtol=1.5e-4, err_msg=key)
            self.assertAlmostEqual(got['field']['angle'], want[8], delta=0.005, msg=key)
        self.assertLess(out['sets']['80']['predicted']['seam_max'], 0.02)


class PitchTest(unittest.TestCase):
    def test_a_long_sheet_reads_long(self):
        rng = np.random.RandomState(3)
        dots = layout.dots(90)
        move = layout.pitch_moves(90)['move']
        true = 0.0012  # the sheet's dots are 0.12 % further apart in X than designed
        sheet = dots * (1 + np.array([true, 0.0]))
        a = sheet + rng.normal(0, 0.01, sheet.shape)
        b = sheet - (move, 0) + rng.normal(0, 0.01, sheet.shape)  # the head moved +move: the sheet shows that far back
        r = pitch.compare(a, b, move, 0)
        self.assertAlmostEqual(r['scale'], true, delta=0.0002)
        self.assertGreater(r['matched'], 100)

    def test_too_few_marks(self):
        with self.assertRaises(ProbeError) as e:
            pitch.compare(np.zeros((5, 2)), np.zeros((5, 2)), 66.5, 0)
        self.assertEqual(e.exception.info, 'DOTS_TOO_FEW')

    def test_blobs_of_a_frame(self):
        dots = layout.dots(90) + CENTRE
        park = CENTRE + (80, -70)
        got = photo.blobs(synth.render(park, [], dots), photo.DEFAULT_BOX, 1)
        self.assertGreater(len(got), 300)


class CoarseTest(unittest.TestCase):
    def frames(self, field, galvo, polarity='bright'):
        spec = layout.coarse(field)
        b_change = np.array(
            [layout.COARSE_B_CHANGE['cor_bucket_x'], layout.COARSE_B_CHANGE['cor_bucket_y'], 0, 0, 0, 0]
        )
        paths = [galvo.land(synth.densify(p)) for p in spec['set_a']] + [
            galvo.land(synth.densify(p), b_change) for p in spec['set_b']
        ]
        out = []
        for dx, dy in ((80, -70), (70, -60)):
            park = CENTRE + (dx, dy)
            gray = synth.render(park, paths, [], polarity)
            out.append(coarse.read_gray(gray, np.array(photo.DEFAULT_BOX), park, CENTRE, field, polarity))
        return out

    def check(self, field, polarity='bright'):
        off = np.array([0.05, -0.04, 0, 0, 0, 0])
        galvo = synth.Galvo(field, CENTRE, off=off, size=(0.03, -0.02), shift=(1.0, -0.6))
        out = coarse.solve(self.frames(field, galvo, polarity), field, BASELINE)
        gp, base = out['galvoParameters'], BASELINE['galvoParameters']
        self.assertFalse(out['converged'])
        # the synthetic camera is 0.4 % large, which the camera-only stage cannot know. 0.25 % is under 0.15 mm at
        # the field edge; the stage only has to get within 0.6
        self.assertAlmostEqual(gp['x']['scale'], base['x']['scale'] / (1.03 * 1.004), delta=0.2)
        self.assertAlmostEqual(gp['y']['scale'], base['y']['scale'] / (0.98 * 1.004), delta=0.2)
        self.assertAlmostEqual(gp['x']['bulge'], base['x']['bulge'] - off[0], delta=0.006)
        self.assertAlmostEqual(gp['y']['bulge'], base['y']['bulge'] - off[1], delta=0.006)
        self.assertEqual(gp['x']['skew'], base['x']['skew'])

    def test_field_70(self):
        self.check(70)

    def test_field_90(self):
        self.check(90)

    def test_field_110_dark(self):
        self.check(110, 'dark')

    def test_good_parameters_converge(self):
        out = coarse.solve(self.frames(90, synth.Galvo(90, CENTRE, size=(-0.004, -0.004))), 90, BASELINE)
        self.assertTrue(out['converged'])
        self.assertLess(out['edge_error_mm'], 0.2)

    def test_a_mirrored_axis_is_refused(self):
        with self.assertRaises(ProbeError) as e:
            coarse.solve(self.frames(90, synth.Galvo(90, CENTRE, mirror=(1, -1))), 90, BASELINE)
        self.assertEqual(e.exception.info, 'MIRRORED')

    def test_a_photo_without_the_pattern(self):
        with self.assertRaises(ProbeError) as e:
            coarse.read_gray(synth.render(CENTRE, [], []), np.array(photo.DEFAULT_BOX), CENTRE + (80, -70), CENTRE, 90)
        self.assertEqual(e.exception.info, 'COARSE_NOT_READ')


class DotSizeTest(unittest.TestCase):
    """2026-12-15, MOPA 90: dots engraved at 20% / 500 mm/s / 250 DPI read 1 mm across and white, and none was
    taken -- 0 of 353 at exposure 5000, 30 at 2500."""

    @staticmethod
    def _window(dot_mm2, sheet=50.0, level=255.0):
        h = int(photo.DOT_WINDOW[0] * photo.PX)
        yy, xx = np.mgrid[0 : 2 * h, 0 : 2 * h]
        window = np.full((2 * h, 2 * h), sheet, np.float32)
        window[np.hypot(xx - h, yy - h) <= np.sqrt(dot_mm2 / np.pi) * photo.PX] = level
        return window, xx, yy

    def test_a_large_white_dot_is_a_dot(self):
        for area in (0.5, 0.9, 1.2):
            window, xx, yy = self._window(area)
            c = photo._core(window, 1, xx, yy, glare=True)
            self.assertIsNotNone(c, area)
            self.assertLess(np.hypot(*(c - window.shape[0] / 2)), 0.6)

    def test_white_beside_the_dot_is_a_reflection(self):
        window, xx, yy = self._window(0.9)
        window[:6, :] = 255.0
        self.assertIsNone(photo._core(window, 1, xx, yy, glare=True))

    def test_a_blotch_is_not_a_dot(self):
        window, xx, yy = self._window(2.5)
        self.assertIsNone(photo._core(window, 1, xx, yy, glare=True))


class ExposureAdviceTest(unittest.TestCase):
    def half(self, found, sheet, saturated=0.0):
        return {'half': 'near', 'expected': 100, 'found': found, 'sheet': sheet, 'saturated': saturated}

    def test_advice(self):
        for half, polarity, want in (
            (self.half(90, 5), 'bright', 'ok'),  # enough dots, whatever the sheet looks like
            (self.half(40, 5), 'bright', 'raise'),
            (self.half(40, 180), 'bright', 'lower'),
            (self.half(40, 60, saturated=0.1), 'bright', 'lower'),
            (self.half(40, 60), 'dark', 'raise'),
            (self.half(40, 230), 'dark', 'lower'),
            ({'half': 'far', 'expected': 0, 'found': 0}, 'bright', 'none'),
        ):
            self.assertEqual(photo.exposure_advice([half], polarity), [want])


if __name__ == '__main__':
    unittest.main()
