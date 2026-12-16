"""Isolate the new mouth controls from unrelated templates and cached poses."""
from types import SimpleNamespace
import os
import unittest
from unittest.mock import patch

import cv2
import numpy as np

from meme_generator.features import driver_detail, driver_lips, driver_timing
from meme_generator.features import expression_driver as driver
from meme_generator.features.declarative import ExpressionDriver
from tests.features.test_contour_motion import aligned


class LocalPoseTests(unittest.TestCase):
    def test_snarl_opens_wider_than_a_round_shout_and_does_not_touch_nose(self):
        portrait = aligned()
        rgb = portrait['rgb']
        contour = driver_lips.measure(portrait)
        def width(frame):
            gray = cv2.cvtColor(frame[76:105], cv2.COLOR_RGB2GRAY)
            return int(np.max(np.sum(gray < 75, axis=1)))
        widths = []
        self.assertIs(driver_lips.articulate(rgb, contour, 0, snarl=True), rgb)
        for amount in (.3, .65, 1.):
            pose = driver_lips.articulate(rgb, contour, amount, snarl=True)
            np.testing.assert_array_equal(pose[:73], rgb[:73])
            np.testing.assert_array_equal(pose[111:], rgb[111:])
            np.testing.assert_array_equal(pose[:, :31], rgb[:, :31])
            np.testing.assert_array_equal(pose[:, 97:], rgb[:, 97:])
            widths.append(width(pose))
        self.assertGreaterEqual(min(np.diff(widths)), 0)
        self.assertGreater(widths[-1], width(driver_lips.articulate(rgb, contour, 1.)))

    def test_relaxing_corners_requires_rest_and_closed_eyes(self):
        rgb = np.full((128, 128, 3), 155, np.uint8)
        rgb[81:84, 42:49] = 52
        points = np.full((478, 2), [64, 85], np.float32)
        points[[61, 291]] = [[45, 82], [83, 82]]
        state = np.zeros(17, np.float32)
        state[16] = .9
        self.assertIs(driver_detail.neutral_lips(rgb, points, state), rgb)
        changed = driver_detail.neutral_lips(rgb, points, state, resting=True)
        self.assertLess(changed[85, 45, 0], 90)
        for lid, smile, opening in [(0., 0., 0.), (.9, .6, 0.), (.9, 0., .5)]:
            state[16], state[8], state[14] = lid, smile, opening
            self.assertIs(driver_detail.neutral_lips(rgb, points, state, resting=True), rgb)

    def test_edited_and_reversed_tracks_do_not_inherit_rest(self):
        values = [0.] * 17
        values[8], values[16] = .2, .9
        recipes = [SimpleNamespace(reference_asset='9'*64, reference_format='gif', reference_index=i,
                                   driver=ExpressionDriver(method='geometry-eye-v2', aus=values))
                   for i in range(3)]
        with patch.object(driver_timing, 'RESTING', driver_timing.track_id(recipes)), \
                patch.dict(os.environ, GENSTICKER_POSE_REVIEW='0'):
            self.assertFalse(driver_timing.calibrate(recipes))
            os.environ['GENSTICKER_POSE_REVIEW'] = '1'
            full = driver_timing.calibrate(recipes)
            self.assertEqual(len(full), len(recipes))
            self.assertTrue(all(v.resting and not v.snarl and v.aus == tuple(values) for v in full.values()))
            self.assertEqual(recipes[0].driver.aus[8], .2)
            self.assertFalse(driver_timing.calibrate(recipes[::-1]))
            recipes[0].reference_index = 3
            self.assertFalse(driver_timing.calibrate(recipes))

    def test_detail_cache_uses_both_arrays_and_only_current_portrait(self):
        original = np.full((128, 128, 3), 115, np.uint8)
        detail = np.full((144, 256, 3), 168, np.uint8)
        portrait = {}
        def draw(frame, upper):
            return driver.detailed_portrait(portrait, frame, upper)['enlarged']
        a = draw(original, detail)
        self.assertIs(draw(original, detail), a)
        self.assertIsNot(draw(original.copy(), detail), a)
        b = draw(original, detail)
        self.assertIsNot(draw(original, detail.copy()), b)
        np.testing.assert_array_equal(a[:144], detail)
        self.assertTrue(np.all(a[144:] == 115))
        self.assertNotIn('enlarged', portrait)
        self.assertIs(driver.detailed_portrait(portrait, original, None), portrait)
        self.assertIsNot(driver.detailed_portrait({}, original, detail)['enlarged'], a)
