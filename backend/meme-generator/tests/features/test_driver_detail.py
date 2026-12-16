from concurrent.futures import ThreadPoolExecutor
import unittest
from unittest.mock import patch

import numpy as np

from meme_generator.features import driver_detail as detail
from meme_generator.features import expression_driver as driver
from meme_generator.features import expression_math as mesh
from meme_generator.features import expression_runtime as runtime


def face():
    points = np.full((478, 2), 90, np.float32)
    for group, x, y, w, h in [(mesh.OVAL, 90, 90, 75, 80),
                               (mesh.L_EYE, 55, 65, 10, 3), (mesh.R_EYE, 125, 65, 10, 3),
                               (mesh.OUTER, 90, 133, 25, 6)]:
        angle = np.linspace(0, np.pi * 2, len(group), endpoint=False)
        points[group, 0] = x + w * np.cos(angle)
        points[group, 1] = y + h * np.sin(angle)
    return points


def smile(level):
    return (0.,) * 4 + (level * .6,) + (0.,) * 3 + (level,) + (0.,) * 7 + (level * .9,)


class CutoutTests(unittest.TestCase):
    def test_only_intact_frontal_cutouts_skip_segmentation(self):
        points = face()
        alpha = np.full((180, 180), 255, np.uint8)
        self.assertIsNone(runtime.cutout_matte(alpha, points))
        alpha[:12] = 0
        matte = runtime.cutout_matte(alpha, points)
        self.assertIsNotNone(matte)
        self.assertAlmostEqual(float(matte[80, 90]), 1, places=5)
        self.assertEqual(float(matte[0, 0]), 0)
        profile = points.copy()
        profile[1, 0] = 132
        self.assertIsNone(runtime.cutout_matte(alpha, profile))
        self.assertIsNone(runtime.cutout_matte(alpha, points * .5))
        clipped = points.copy()
        clipped[33, 0] = -2
        self.assertIsNone(runtime.cutout_matte(alpha, clipped))
        alpha[72:88, 80:95] = 100
        self.assertIsNone(runtime.cutout_matte(alpha, points))

    def test_animal_cache_is_thread_safe_and_separate_from_full_segmenter(self):
        cache = {}
        def prepare(photo, *, animal_driver=False):
            return dict(cutout=animal_driver)
        with patch.object(runtime, 'prepare', side_effect=prepare) as mock:
            with ThreadPoolExecutor(max_workers=2) as pool:
                jobs = [pool.submit(runtime.prepared_portrait, None, 0, cache, animal_driver=True)
                        for _ in range(3)]
                self.assertTrue(all(job.result()['cutout'] for job in jobs))
            self.assertFalse(runtime.prepared_portrait(None, 0, cache)['cutout'])
            self.assertEqual(mock.call_count, 2)


class DriverDetailTests(unittest.TestCase):
    def test_independent_blink_brow_and_mouth_do_not_use_smile_anchor(self):
        peak = smile(.8)
        self.assertEqual(detail.smile_peak([smile(.2), peak]), peak)
        self.assertIsNone(detail.smile_peak([smile(.4)]))
        self.assertIsNone(detail.smile_peak([peak[:-1] + (0.,), peak]))
        self.assertIsNone(detail.smile_peak([(1.,) + peak[1:], peak]))
        self.assertIsNone(detail.smile_peak([peak[:14] + (.5, 0., .72), peak]))

    def test_weak_smile_retries_once_and_keeps_prediction_local(self):
        image = np.full((128, 128, 3), 150, np.uint8)
        changed = image.copy()
        changed[34:58, 19:108] = 100
        changed[72:104, 37:93] = 110
        cache = {}
        with patch.object(driver, 'predict', side_effect=[image, changed]) as predict:
            anchor = driver.smile_anchor({'rgb': image}, smile(.7), cache, 0)
            self.assertFalse(np.array_equal(image, anchor))
            self.assertIs(driver.smile_anchor({'rgb': image}, smile(.7), cache, 0), anchor)
            self.assertEqual(predict.call_count, 2)
        with patch.object(driver, 'predict', return_value=changed) as predict:
            self.assertIs(driver.smile_anchor({'rgb': image}, smile(.7), {}, 0), changed)
            predict.assert_called_once()

    def test_closed_smile_preserves_lenses_and_uses_source_lips(self):
        source = np.full((128, 128, 3), 140, np.uint8)
        source[35:57, 22:103] = 4
        source[84:87, 44:86] = 80
        points = np.full((478, 2), [64, 85], np.float32)
        result = detail.smile(dict(rgb=source, p=points), np.full_like(source, 255), smile(.8), smile(.8))
        np.testing.assert_array_equal(result[:71], source[:71])
        self.assertLess(int(result[71:].max()), 175)
        self.assertLess(int(result[81, 45, 0]), 120)

    def test_opening_tracks_template_intensity_and_bounds_missing_regions(self):
        points = face()
        guide = dict(p=points, original=np.full((180, 180, 3), 185, np.uint8))
        active = (0.,) * 14 + (.6, .7, .3)
        self.assertEqual(detail.measured_opening(guide, active), 0.)
        guide['original'][120:141, 77:103] = 30
        medium = detail.measured_opening(guide, active)
        guide['original'][112:151, 75:105] = 30
        self.assertGreater(detail.measured_opening(guide, active), medium)
        self.assertIsNone(detail.measured_opening(guide, (0.,) * 17))
        guide['p'][mesh.OUTER] = 0
        self.assertIsNone(detail.measured_opening(guide, active))

    def test_separation_preserves_outer_pixels_and_returns_to_rest(self):
        rgb = np.full((128, 128, 3), 146, np.uint8)
        points = np.full((478, 2), [64, 85], np.float32)
        points[[78, 308], 0] = [46, 82]
        self.assertIs(detail.open_lips(rgb, points, 0), rgb)
        opened = detail.open_lips(rgb, points, .8)
        self.assertLess(opened[85, 64, 0], 60)
        np.testing.assert_array_equal(opened[:71], rgb[:71])
        np.testing.assert_array_equal(opened[:, :30], rgb[:, :30])
        self.assertTrue(np.all(rgb == 146))

    def test_mouth_tones_are_local_and_keep_visible_contrast(self):
        original = np.full((40, 56, 3), 145, np.uint8)
        colors = original.copy()
        colors[16, 28, 0] = 0
        colors[23, 28, 0] = 255
        detail.mouth_tones(colors, original)
        self.assertGreater(colors[16, 28, 0], 0)
        self.assertLess(colors[23, 28, 0], 255)
        self.assertGreater(colors[23, 28, 0], colors[16, 28, 0])
        np.testing.assert_array_equal(colors[:, :6], original[:, :6])
