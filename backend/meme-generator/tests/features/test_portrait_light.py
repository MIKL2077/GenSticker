"""Lighting, pose isolation and clean plate crop regression checks."""
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import cv2
import numpy as np
from PIL import Image

from meme_generator.features import driver_detail, expression_driver, expression_math as mesh
from meme_generator.features import expression_runtime as runtime


class PortraitLightTests(unittest.TestCase):
    def test_blink_reuses_only_the_same_portrait_and_mesh(self):
        points = np.full((478, 2), [64, 64], np.float32)
        for indices, x in ((mesh.L_EYE, 42), (mesh.R_EYE, 86)):
            theta = np.linspace(0, 2*np.pi, len(indices), endpoint=False)
            points[indices] = np.column_stack((x + 10*np.cos(theta), 48 + 4*np.sin(theta)))
        rgb = np.random.default_rng(9).integers(130, 255, (128, 128, 3), dtype=np.uint8)
        portrait = dict(p=points, rgb=rgb)
        state = np.zeros(len(expression_driver.AU_ORDER), np.float32)
        state[0] = .35
        with patch.object(expression_driver, 'bounded_deform', return_value=rgb) as warp:
            before = expression_driver.eye_geometry(rgb, points, state, portrait=portrait)
            state[-1] = .85
            after = expression_driver.eye_geometry(rgb, points, state, portrait=portrait)
            self.assertEqual(warp.call_count, 1)
            self.assertFalse(np.array_equal(before, after))
            np.testing.assert_array_equal(after, expression_driver.eye_geometry(rgb, points, state))
            state[0] = .7
            expression_driver.eye_geometry(rgb, points, state, portrait=portrait)
            self.assertEqual(warp.call_count, 3)
            with self.assertRaisesRegex(ValueError, 'mismatched'):
                expression_driver.eye_geometry(rgb.copy(), points, state, portrait=portrait)

    def test_low_frequency_shift_follows_light_direction_and_preserves_detail(self):
        face = np.full((128, 128, 3), 137, np.uint8)
        face[:, 1::2] += 12
        plate = np.full_like(face, 190)
        plate[:, :64] = 100
        alpha = np.ones(face.shape[:2], np.float32)
        original = face.copy()
        result = driver_detail.relight(face, plate, alpha)
        self.assertLess(result[64, 20, 0], 130)
        self.assertGreater(result[64, 110, 0], 145)
        self.assertAlmostEqual(float(result[64, 19, 1] - result[64, 18, 1]), 12, delta=1)
        np.testing.assert_array_equal(original, face)

    def test_dark_lenses_and_bright_teeth_receive_less_shift_than_skin(self):
        image = np.full((96, 96, 3), 144, np.uint8)
        image[20:44, 12:36] = 9
        image[20:44, 60:84] = 253
        for value in (0, 255):
            lit = driver_detail.relight(image, np.full_like(image, value), np.ones((96, 96), np.float64))
            self.assertTrue(np.all((lit >= 0) & (lit <= 255)))
            changes = np.abs(lit - image)
            self.assertLess(changes[32, 24, 0], changes[65, 48, 0])
            self.assertLess(changes[32, 72, 0], changes[65, 48, 0])

    def test_sparse_or_tiny_support_requests_existing_color_match(self):
        for size, intensity in ((8, 1), (32, 0)):
            face = np.full((size, size, 3), 170, np.uint8)
            alpha = np.full((size, size), intensity, np.float32)
            self.assertIsNone(driver_detail.relight(face, face, alpha))

    def test_straightening_a_smile_requires_a_neutral_wide_eyed_pose(self):
        points = np.full((478, 2), [64, 85], np.float32)
        points[[61, 291]] = [[45, 82], [83, 82]]
        rgb = np.full((128, 128, 3), 165, np.uint8)
        rgb[81:84, 42:49] = 54
        state = np.zeros(17, np.float32)
        self.assertIs(driver_detail.neutral_lips(rgb, points, state), rgb)
        state[3] = .85
        changed = driver_detail.neutral_lips(rgb, points, state)
        np.testing.assert_array_equal(changed[:72], rgb[:72])
        self.assertLess(changed[85, 45, 0], 90)
        for action in (8, 14, 15, 16):
            active = state.copy()
            active[action] = .5
            self.assertIs(driver_detail.neutral_lips(rgb, points, active), rgb)

    def test_partial_guide_matches_full_image_even_with_protected_hole(self):
        rng = np.random.default_rng(42)
        frame = Image.fromarray(rng.integers(0, 256, (160, 220, 4), dtype=np.uint8))
        clean = rng.integers(0, 256, (100, 125, 3), dtype=np.uint8)
        mask = np.zeros((160, 220), np.uint8)
        cv2.ellipse(mask, (104, 87), (48, 42), 0, 0, 360, 255, -1)
        mask[76:92, 102:110] = 0
        points = np.full((478, 2), [64, 64], np.float32)
        points[mesh.L_EYE] = [42, 46]
        points[mesh.R_EYE] = [86, 46]
        target = points + np.float32([39.75, 22.2])
        recipe = SimpleNamespace(driver=SimpleNamespace(method='geometry-v1'), domain='animal',
                                 points=target, reference_format='gif', reference_asset='x',
                                 reference_index=0, base_box=(44, 35, 125, 100), base_asset='base',
                                 mask_asset='mask', controls=None)
        def asset(directory, key, mode):
            return mask if key == 'mask' else clean
        with patch.object(runtime, '_asset', asset), patch.object(runtime, 'root', return_value=Path('.')), \
                patch.object(runtime, 'reference_frames', return_value=[frame]):
            full = runtime.guide(recipe)
            cropped = runtime.guide(recipe, canvas_size=frame.size)
            self.assertEqual(cropped['offset'], (44, 35))
            rgb = rng.integers(0, 256, (128, 128, 3), dtype=np.uint8)
            portrait = dict(p=points, animal_matte=np.ones((128, 128), np.float32))
            a = expression_driver.paste(rgb, portrait, dict(full, domain='animal'))
            b = expression_driver.paste(rgb, portrait, dict(cropped, domain='animal'))
            combined = np.array(frame.convert('RGB'))
            cv2.copyTo(b, cropped['mask'], combined[35:135, 44:169])
            np.testing.assert_array_equal(a, combined)
            np.testing.assert_array_equal(a[mask == 0], full['original'][mask == 0])
            mask[0, 0] = 255
            self.assertNotIn('offset', runtime.guide(recipe, canvas_size=frame.size))
            with self.assertRaisesRegex(ValueError, 'guide size'):
                runtime.guide(recipe, canvas_size=(220, 159))
