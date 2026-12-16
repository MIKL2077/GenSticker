"""Guards for local eyelid motion and ordered compact face overlays."""
from pathlib import Path
from types import SimpleNamespace as Item
import unittest
from unittest.mock import patch

import numpy as np
from PIL import Image

from meme_generator.features import driver_detail, driver_timing, expression_driver as driver
from meme_generator.features import expression_math as mesh, expression_runtime as runtime
from meme_generator.features.declarative import ExpressionDriver


def landmarks():
    p = np.full((478, 2), 64, np.float32)
    for group, center in ((mesh.L_EYE, 42), (mesh.R_EYE, 86)):
        phase = np.arange(len(group)) * 2 * np.pi / len(group)
        p[group, 0] = center + 9 * np.cos(phase)
        p[group, 1] = 46 + 3 * np.sin(phase)
    return p


def actions(level):
    return (0.,)*8 + (.15,) + (0.,)*7 + (level,)


class BlinkTests(unittest.TestCase):
    def test_window_preserves_core_and_stabilizes_periphery(self):
        before = np.full((128, 128, 3), 120, np.uint8)
        after = np.full_like(before, 170)
        w = driver_detail.blink_window(landmarks(), before, after)
        self.assertEqual(w.shape, (128, 128, 1))
        for x in (42, 86):
            self.assertTrue(np.all(w[44:49, x-5:x+6] == 1))
            self.assertTrue(np.all(np.diff(w[46, x:x+19, 0]) <= 0))
        self.assertFalse(np.any(w[57:]))
        self.assertFalse(np.any(w[:35]))
        self.assertTrue(np.any((w > 0) & (w < 1)))

    def test_obscured_eye_or_unreliable_points_skip_both_eyes(self):
        a = np.full((128, 128, 3), 120, np.uint8)
        for x in (42, 86):
            b = a.copy()
            b[38:55, x-10:x+11] = 0
            self.assertIsNone(driver_detail.blink_window(landmarks(), a, b))
        points = landmarks()
        points[mesh.L_EYE] = 42
        self.assertIsNone(driver_detail.blink_window(points, a, a + 55))

    def test_reuse_endpoints_in_any_order_and_do_not_mutate_original(self):
        portrait = {'p': landmarks()}
        samples = []

        def pose(_, values, animal):
            self.assertTrue(animal)
            samples.append(float(values[-1]))
            return np.full((128, 128, 3), round(120*float(values[-1])), np.uint8)

        with patch.object(driver, 'geometry_pose', pose):
            def frame(v):
                return driver.isolated_blink(portrait, np.array(actions(v), np.float32), .95)
            half, peak, opened = frame(.4), frame(.95), frame(0)
            np.testing.assert_array_equal(peak, frame(.95))
        self.assertEqual(len(samples), 3)
        self.assertEqual(int(peak[46, 42, 0]), 114)
        self.assertEqual(int(half[46, 42, 0]), 48)
        self.assertFalse(np.any(peak[70:]))
        self.assertFalse(np.any(opened))

    def test_calibration_bound_to_order_asset_and_single_action(self):
        recipes = [Item(reference_asset='a'*64, reference_format='gif', reference_index=i,
                        driver=ExpressionDriver(method='geometry-v1', aus=actions(v)))
                   for i, v in enumerate((0., .4, .95, 0.))]
        with patch.object(driver_timing, 'BLINK', driver_timing.track_id(recipes)):
            controls = driver_timing.calibrate(recipes)
            self.assertEqual([v.blink_peak for v in controls.values()], [.95]*4)
            self.assertFalse(driver_timing.calibrate(recipes[::-1]))
            self.assertFalse(driver_timing.calibrate(recipes[1:]))
            recipes[1].reference_asset = 'b'*64
            self.assertFalse(driver_timing.calibrate(recipes))
        recipes[1].driver = ExpressionDriver(method='geometry-v1', aus=(.1,) + actions(.4)[1:])
        with patch.object(driver_timing, 'BLINK', driver_timing.track_id(recipes)):
            self.assertFalse(driver_timing.calibrate(recipes))


class PairTests(unittest.TestCase):
    def setUp(self):
        self.base = Image.new('RGBA', (80, 80), 'white')
        self.frame = Item(asset='x', source_index=0, layers=[])
        for x in (5, 15):
            recipe = Item(mode='A', driver=Item(method='geometry-eye-v2'), domain='animal',
                          reference_format='gif', reference_asset='x', reference_index=0,
                          base_box=None, points=[])
            self.frame.layers.extend([Item(type='asset', box=(x, 20, 20, 20)),
                                      Item(type='face', slot=0, expression=recipe)])
        self.cover = np.full((20, 20, 4), 255, np.uint8)
        self.cache = {}
        for fn, value in [('root', Path('.')), ('prepared_portrait', {})]:
            p = patch.object(runtime, fn, return_value=value)
            p.start()
            self.addCleanup(p.stop)

    def render(self, reference=None):
        return runtime.render_pair(self.base, self.frame, [None], self.cache, reference=reference)

    def test_second_overlay_wins_without_mutating_first_base(self):
        outputs = [(Image.new('RGB', (20, 20), c), {}) for c in ('red', 'blue')]
        with patch.object(runtime, '_covered_patch', return_value=self.cover), \
                patch.object(driver, 'render_frame', side_effect=outputs), runtime.placed_layers() as placed:
            result = self.render()
        self.assertEqual(result.getpixel((10, 25)), (255, 0, 0))
        self.assertEqual(result.getpixel((20, 25)), (0, 0, 255))
        self.assertEqual(len(placed), 2)
        self.assertEqual(len(self.cache['expression_stats']), 2)
        self.assertEqual(self.base.getpixel((20, 25)), (255, 255, 255, 255))

    def test_invalid_second_layer_and_failed_driver_never_place_half_a_frame(self):
        first = Image.new('RGB', (20, 20), 'blue'), {}
        for masks in ([self.cover, None], [self.cover, self.cover]):
            with patch.object(runtime, '_covered_patch', side_effect=masks), \
                    patch.object(driver, 'render_frame', side_effect=[first, None]) as render, \
                    runtime.placed_layers() as placed:
                self.assertIsNone(self.render())
                self.assertEqual(placed, [])
                self.assertNotIn('expression_stats', self.cache)
                self.assertEqual(render.call_count, 0 if masks[1] is None else 2)

    def test_opening_uses_unflattened_gif_not_the_covered_overlay(self):
        self.frame.layers = self.frame.layers[:2]
        self.frame.layers[1].expression.driver.method = 'geometry-eye-v4'
        points = landmarks()
        points[mesh.OUTER] = (40, 40)
        self.frame.layers[1].expression.points = points
        reference = Image.new('RGBA', self.base.size, 'white')
        reference.paste((20, 20, 20, 0), (34, 32, 46, 48))

        def render(_, guide, *args):
            state = np.ones(17)
            opening = driver_detail.measured_opening(guide, state)
            self.assertGreater(opening, 0)
            self.assertEqual(opening, driver_detail.measured_opening(
                {'original': np.asarray(reference.convert('RGB')), 'p': points}, state))
            return Image.new('RGB', (20, 20)), {}

        with patch.object(runtime, '_covered_patch', return_value=self.cover), \
                patch.object(driver, 'render_frame', side_effect=render):
            self.assertIsNone(self.render())
            self.assertIsNotNone(self.render(reference))
