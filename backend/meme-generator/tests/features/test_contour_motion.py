"""Regression coverage for geometric mouth motion and transient mesh reuse."""
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np

from meme_generator.features import driver_lips as lips, driver_mesh, expression_driver as driver
from meme_generator.features import expression_math as mesh
from meme_generator.features.declarative import ExpressionDriver


def aligned():
    rgb = np.full((128, 128, 3), (192, 135, 119), np.uint8)
    rgb[81:91, 46:83] = (161, 75, 69)
    rgb[85:86, 46:83] = (80, 41, 35)
    points = np.full((478, 2), 64, np.float32)
    theta = np.linspace(-np.pi, np.pi, 20, endpoint=False)
    points[mesh.INNER] = np.column_stack((64 + 18*np.cos(theta), 85 + .25*np.sin(theta)))
    return dict(rgb=rgb, p=points, matte=np.ones((128, 128), np.float32))


class ContourTests(unittest.TestCase):
    def test_folded_occluded_wide_and_low_contrast_sources_request_fallback(self):
        for condition in ('fold', 'open', 'hidden', 'flat', 'tilt', 'missing', 'invalid'):
            with self.subTest(condition=condition):
                portrait = aligned()
                if condition == 'fold':
                    portrait['p'][13, 0] = 81
                if condition == 'open':
                    portrait['p'][14, 1] = 93
                if condition == 'hidden':
                    portrait['matte'][80:90, 60:70] = .2
                if condition == 'flat':
                    portrait['rgb'][:] = 154
                if condition == 'tilt':
                    portrait['p'][78, 1] = 79
                if condition == 'missing':
                    del portrait['matte']
                if condition == 'invalid':
                    portrait['p'][78, 0] = np.nan
                self.assertIsNone(lips.measure(portrait))

    def test_lip_motion_keeps_source_detail_and_extremes(self):
        portrait = aligned()
        contour = lips.measure(portrait)
        self.assertIsNotNone(contour)
        rgb = portrait['rgb']
        initial = rgb.copy()
        self.assertIs(lips.articulate(rgb, contour, 0), rgb)
        areas = []
        for t in (.2, .5, .8, 1.):
            result = lips.articulate(rgb, contour, t)
            self.assertEqual(result.dtype, rgb.dtype)
            np.testing.assert_array_equal(result[:72], initial[:72])
            np.testing.assert_array_equal(result[112:], initial[112:])
            np.testing.assert_array_equal(result[:, :30], initial[:, :30])
            np.testing.assert_array_equal(result[:, 98:], initial[:, 98:])
            areas.append(driver.mouth_response(result, 80))
        self.assertTrue(np.all(np.diff(areas) > 0), areas)
        self.assertFalse(np.array_equal(result, lips.articulate(rgb, contour, 1., .43)))
        np.testing.assert_array_equal(initial, rgb)

    def test_consecutive_frames_share_only_current_portrait_geometry(self):
        states = [ExpressionDriver(method='ganimation-mouth-eye-v3', aus=(0.,)*14 + (v, v, 0.))
                  for v in (0., .3, .6, .3, 0.)]
        frames = [SimpleNamespace(layers=[SimpleNamespace(slot=0, expression=SimpleNamespace(
            driver=s, domain='animal'))]) for s in states]
        with patch.object(driver, 'warmup', return_value=True), \
                patch.object(driver, 'predict', side_effect=AssertionError('redundant inference')), \
                patch.object(driver, 'align', side_effect=lambda _: aligned()), \
                patch.object(driver, 'eye_geometry', side_effect=lambda rgb, *_a, **_k: rgb), \
                patch.object(driver, 'paste', side_effect=lambda rgb, *_: rgb), \
                patch.object(lips, 'measure', wraps=lips.measure) as measure, driver.animation_states(frames):
            for i in range(2):
                cache = {}
                results = [driver.render_frame({}, {'domain':'animal'}, s, cache, 0) for s in states]
                self.assertTrue(all(m['lip_contour'] and m['jaw_local'] for _, m in results))
                self.assertEqual(results[1][0], results[3][0])
                self.assertEqual(results[0][0], results[4][0])
                self.assertEqual(measure.call_count, i+1)

    def test_reusing_topology_preserves_pixels_and_checks_landmarks(self):
        rng = np.random.default_rng(12)
        rgb = rng.integers(0, 256, (128, 128, 3), np.uint8)
        before = rng.uniform(2, 125, (124, 2)).astype(np.float32)
        portrait = {}
        with patch.object(driver_mesh, 'triangles', wraps=driver_mesh.triangles) as spy:
            for offset in (0., .03, .12, -.03):
                after = before.copy()
                after[10:29, 0] += offset
                expected, alpha, folds = mesh.warp(rgb, np.ones(rgb.shape[:2], np.float32),
                                                    before, after, rgb.shape[:2])
                self.assertFalse(folds)
                expected[alpha < .5] = rgb[alpha < .5]
                np.testing.assert_array_equal(expected, driver_mesh.warp(rgb, before, after, portrait=portrait))
            self.assertEqual(spy.call_count, 1)
            before[8, 1] += .1
            driver_mesh.warp(rgb, before, before, portrait=portrait)
            self.assertEqual(spy.call_count, 2)
