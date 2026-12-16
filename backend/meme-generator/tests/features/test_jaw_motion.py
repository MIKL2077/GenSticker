from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np
from PIL import Image

from meme_generator.features import expression_driver as driver
from meme_generator.features.expression_runtime import TemplateAssets


def action(part, drop, blink=0.):
    return (0.,) * 14 + (part, drop, blink)


class JawMotionTests(unittest.TestCase):
    def test_lip_peak_is_order_independent_at_equal_jaw_drop(self):
        states = [action(.4, .3), action(.6, .55), action(.65, .55)]
        self.assertEqual(driver.isolated_peak(states), states[-1])
        self.assertEqual(driver.isolated_peak(states[::-1]), states[-1])

    def test_curve_rejects_independent_motion_and_static_poses(self):
        peak = action(.65, .6)
        self.assertEqual(driver.isolated_peak([action(.15, .1), peak]), peak)
        for other in [action(.7, .55), action(.35, .1), action(.1, .1, .7), peak]:
            self.assertIsNone(driver.isolated_peak([other, peak]))

    def test_ambiguous_or_already_open_mouth_keeps_full_driver(self):
        closed = np.full((128, 128, 3), 160, np.uint8)
        opened = closed.copy()
        opened[81:94, 53:75] = 25
        for photo, prediction in [(closed, closed), (opened, opened), (closed, np.zeros_like(closed))]:
            with patch.object(driver, 'predict', return_value=prediction):
                self.assertIsNone(driver.primary_opening({'rgb': photo}, action(.6, .6), {}, 0))

    def test_varying_jaw_keeps_eye_pixels_and_uses_one_prediction(self):
        face = np.full((128, 128, 3), 166, np.uint8)
        peak = face.copy()
        peak[80:96, 54:74] = [44, 9, 9]
        peak[30:60] = 0
        session = Mock()
        session.run.return_value = [(peak.astype(np.float32) / 127.5 - 1).transpose(2, 0, 1)[None]]
        states = [SimpleNamespace(method='ganimation-emotionnet-v1', aus=action(a, a), gaze_x=0)
                  for a in [0., .2, .4, .6, .2, 0.]]
        frames = [SimpleNamespace(layers=[SimpleNamespace(slot=0, expression=SimpleNamespace(
            domain='animal', driver=state))]) for state in states]
        cache = {}
        points = np.full((478, 2), 64, np.float32)
        aligned = {'rgb': face, 'p': points}
        with patch.object(driver, '_session', session), patch.object(driver, 'align', return_value=aligned), \
                patch.object(driver, 'eye_geometry', return_value=face), \
                patch.object(driver, 'paste', side_effect=lambda rgb, *_: rgb), driver.animation_states(frames):
            output = [driver.render_frame({}, {'domain': 'animal'}, state, cache, 0) for state in states]
        self.assertEqual(session.run.call_count, 1)
        self.assertTrue(all(stats['jaw_local'] and not stats['jaw_recovered'] for _, stats in output))
        results = [np.asarray(image) for image, _ in output]
        for result in results:
            np.testing.assert_array_equal(result[30:55], face[30:55])
            np.testing.assert_array_equal(result[:72], results[0][:72])
        areas = [driver.mouth_response(result, 80) for result in results]
        self.assertTrue(areas[0] < areas[1] < areas[2] < areas[3])
        np.testing.assert_array_equal(results[0], results[-1])
        np.testing.assert_array_equal(results[1], results[-2])

    def test_high_resolution_detail_preserves_moving_eyelids(self):
        face = np.full((128, 128, 3), 128, np.uint8)
        source = {'rgb': np.full((256, 256, 3), 165, np.uint8)}
        photo = {'rgb': face, 'alignment': np.eye(2, 3) * .5}
        edited = face.copy()
        edited[40:55, 28:50] = 40
        result = driver.upper_detail(source, photo, edited)
        self.assertEqual(result.shape, (144, 256, 3))
        self.assertEqual(result[90, 75, 0], 40)
        self.assertEqual(result[56, 120, 0], 165)
        self.assertIsNone(driver.upper_detail(source, dict(photo, alignment=np.eye(2, 3)), edited))


class TemplateAssetTests(unittest.TestCase):
    def test_cache_bounds_and_eviction_account_for_pixel_bytes_and_mode(self):
        with TemporaryDirectory() as root:
            for name in ('a', 'b', 'c'):
                Image.new('RGB', (8, 8), 'red').save(Path(root) / (name + '.png'))
            assets = TemplateAssets(128)
            a = assets.load(root, 'a', 'L')
            self.assertFalse(a.flags.writeable)
            assets.load(root, 'b', 'L')
            self.assertIs(assets.load(root, 'a', 'L'), a)
            assets.load(root, 'c', 'L')
            self.assertNotIn((root, 'b', 'L'), assets.entries)
            self.assertEqual(assets.load(root, 'a', 'RGB').shape, (8, 8, 3))
            self.assertEqual(assets.used, 128)
            self.assertEqual(len(assets.entries), 2)
            assets.clear()
            self.assertEqual(assets.used, 0)
            self.assertFalse(assets.entries)

    def test_concurrent_reads_do_not_double_charge_or_share_between_roots(self):
        assets = TemplateAssets(200)
        with TemporaryDirectory() as first, TemporaryDirectory() as second:
            for root, value in [(first, 56), (second, 95)]:
                Image.new('L', (10, 10), value).save(Path(root) / 'asset.png')
            with ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(lambda path: assets.load(path, 'asset', 'L'), [first, second] * 5))
            self.assertEqual([image[0, 0] for image in results], [56, 95] * 5)
            self.assertEqual(assets.used, 200)
