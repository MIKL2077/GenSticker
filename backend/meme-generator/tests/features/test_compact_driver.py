"""Guards for collapsing covered layers and applying reviewed response curves."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np
from PIL import Image

from meme_generator.features import driver_timing, expression_driver as driver
from meme_generator.features import expression_runtime as runtime
from meme_generator.features.declarative import ExpressionDriver


class CoveredLayerTests(unittest.TestCase):
    def setUp(self):
        runtime._assets.clear()
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.addCleanup(runtime._assets.clear)
        self.root = Path(folder.name)
        self.assets = self.root / 'template_assets'
        self.assets.mkdir()
        self.overlay = SimpleNamespace(type='asset', value='overlay', box=(3, 4, 12, 9))
        self.recipe = SimpleNamespace(domain='animal', driver=SimpleNamespace(method='geometry-eye-v2'),
                                      base_box=None, base_asset='clean', mask_asset='mask',
                                      mode='A', reference_format='gif', reference_asset='x',
                                      reference_index=0, points=[])
        face = SimpleNamespace(type='face', slot=0, expression=self.recipe)
        self.frame = SimpleNamespace(layers=[self.overlay, face], asset='x', source_index=0)
        self.base = Image.new('RGBA', (24, 20), 'blue')
        Image.new('RGB', self.base.size, 'green').save(self.assets / 'clean.png')
        self.mask = Image.new('L', self.base.size)
        self.mask.paste(190, (3, 4, 15, 13))
        self.mask.putpixel((7, 6), 0)
        self.mask.save(self.assets / 'mask.png')
        self.layer = Image.new('RGBA', (12, 9), 'red')
        self.layer.putpixel((4, 2), (10, 20, 30, 0))
        self.layer.save(self.assets / 'overlay.png')

    def load(self):
        return runtime._covered_patch(str(self.assets), self.base.size, self.overlay, self.recipe)

    def test_cover_preserves_holes_and_fits_same_cache_budget(self):
        pixels = self.load()
        self.assertEqual(pixels.shape, (9, 12, 4))
        self.assertEqual(runtime._assets.used, pixels.nbytes)
        self.assertFalse(pixels.flags.writeable)
        self.assertIs(self.load(), pixels)
        cache = {}
        with patch.object(runtime, 'root', return_value=self.root), \
                patch.object(runtime, 'prepared_portrait', return_value={}), \
                patch.object(driver, 'render_frame', return_value=(Image.new('RGB', (12, 9), 'red'), {})):
            result = runtime.render_pair(self.base, self.frame, [None], cache)
        expected = self.base.convert('RGB')
        expected.paste('red', (3, 4, 15, 13))
        expected.putpixel((7, 6), (0, 0, 255))
        self.assertEqual(result, expected)
        self.assertEqual(self.base.getpixel((3, 4)), (0, 0, 255, 255))
        self.assertEqual(len(cache['expression_stats']), 1)

    def test_one_uncovered_alpha_or_rescaled_overlay_requires_normal_layers(self):
        self.layer.putpixel((4, 2), (28, 20, 12, 1))
        self.layer.save(self.assets / 'overlay.png')
        self.assertIsNone(self.load())
        self.layer.resize((5, 4)).save(self.assets / 'overlay.png')
        self.assertIsNone(self.load())

    def test_mask_extent_beyond_overlay_requires_normal_layers(self):
        self.mask.putpixel((2, 4), 1)
        self.mask.save(self.assets / 'mask.png')
        self.assertIsNone(self.load())

    def test_missing_portrait_or_driver_preserves_original_fallback(self):
        cache = {}
        with patch.object(runtime, 'root', return_value=self.root), \
                patch.object(runtime, 'prepared_portrait', side_effect=[None, {}]), \
                patch.object(driver, 'render_frame', return_value=None) as drive:
            self.assertIsNone(runtime.render_pair(self.base, self.frame, [None], cache))
            self.assertIsNone(runtime.render_pair(self.base, self.frame, [None], cache))
            drive.assert_called_once()
        self.assertNotIn('expression_stats', cache)

    def test_reference_dependent_driver_keeps_full_guide(self):
        self.recipe.driver.method = 'geometry-eye-v4'
        with patch.object(runtime, 'prepared_portrait', side_effect=AssertionError):
            self.assertIsNone(runtime.render_pair(self.base, self.frame, [None], {}))


class TimingTests(unittest.TestCase):
    def test_two_calls_are_separated_and_hold_the_full_timeline(self):
        track = driver_timing.JAW_TRACKS[driver_timing.TWO_CALLS]
        self.assertEqual(len(track), 24)
        self.assertGreater(min(track[6:9]), 90)
        self.assertEqual(max(track[11:18]), 0)
        self.assertGreater(min(track[19:23]), 80)
        self.assertEqual(len(driver_timing.JAW_TRACKS[driver_timing.STANDING_YAWN]), 40)
        for levels in driver_timing.JAW_TRACKS.values():
            self.assertEqual(max(levels), 100)
            self.assertGreaterEqual(min(levels), 0)

    def test_only_matching_track_can_receive_calibration(self):
        states = [ExpressionDriver(method='ganimation-mouth-eye-v3',
                                   aus=(0.,)*14 + (amount, amount, 0.)) for amount in (.2, .4, .6)]
        recipes = [SimpleNamespace(reference_asset='a'*64, reference_format='gif', reference_index=i,
                                   domain='animal', driver=state) for i, state in enumerate(states)]
        frames = [SimpleNamespace(layers=[SimpleNamespace(slot=0, expression=r)]) for r in recipes]
        key = driver_timing.track_id(recipes)
        with patch.dict(driver_timing.JAW_TRACKS, {key: (0, 100, 0)}):
            self.assertFalse(driver_timing.calibrate(recipes[::-1]))
            self.assertFalse(driver_timing.calibrate(recipes[:2]))
            with driver.animation_states(frames):
                plans, timing = driver._plans.get()
                self.assertEqual(plans[0, states[0].method][1][14:16], (.65, .60))
                self.assertEqual(timing[id(states[2])].aus[14:16], (0., 0.))
            self.assertIsNone(driver._plans.get())
            self.assertEqual(states[2].aus[14:16], (.6, .6))
            recipes[0].reference_asset = 'b'*64
            self.assertFalse(driver_timing.calibrate(recipes))

    def test_calibrated_yawn_includes_a_closed_mouth_blink(self):
        gap, lids = driver_timing.YAWN_GAP, driver_timing.YAWN_LIDS
        self.assertEqual((len(gap), len(lids)), (40, 40))
        self.assertEqual(gap.index(max(gap)), 8)
        self.assertLess(gap[0], gap[8])
        self.assertEqual(max(gap[12:]), 0)
        self.assertGreater(lids[26], 80)
        self.assertLess(lids[29], 15)
