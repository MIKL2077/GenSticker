import base64
import hashlib
from io import BytesIO
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import cv2
import numpy as np
from PIL import Image
from pydantic import ValidationError
from starlette.requests import Request

from meme_generator.features import driver_mesh, expression_driver as driver, expression_math as mesh
from meme_generator.features.declarative import ExpressionDriver


def action(opening, blink=0):
    return (0.,) * 15 + (opening, blink)


class FusionTests(unittest.TestCase):
    def test_offscreen_cheek_cannot_fold_the_neutral_mesh(self):
        points = np.full((478, 2), 64, np.float32)
        points[mesh.IDS[:3]] = [[136, 61], [110.7, 68.1], [169.3, 57.8]]
        image = np.full((128, 128, 3), 145, np.uint8)
        with patch.object(driver_mesh, 'warp', wraps=driver_mesh.warp) as warp:
            result = driver.deform(image, points, points)
        self.assertLessEqual(warp.call_args.args[1].max(), 127)
        np.testing.assert_array_equal(result, image)

    def test_histogram_median_matches_sparse_even_and_odd_masks(self):
        random = np.random.default_rng(63)
        image = random.integers(0, 256, (41, 50, 3), np.uint8)[:, 3:44]
        mask = np.zeros(image.shape[:2], np.uint8)
        for count in (31, 32, 400, 401):
            mask.flat[:count] = 255
            np.testing.assert_array_equal(driver.masked_median(image, mask, count),
                                          np.median(image[mask > 0], axis=0))

    def test_fold_retry_reduces_displacement_and_never_accepts_inversion(self):
        points = np.full((478, 2), 32, np.float32)
        points[mesh.IDS[0]] = [36, 32]
        desired = points.copy()
        desired[mesh.IDS[0]] = [29, 32]
        source = np.zeros((128, 128, 3), np.uint8)
        with self.assertRaises(driver_mesh.FoldedMeshError):
            driver.deform(source, points, desired)
        safe = driver.bounded_deform(source, points, desired)
        np.testing.assert_array_equal(safe, driver.deform(source, points, (desired + points) / 2))
        with patch.object(driver, 'deform', side_effect=driver_mesh.FoldedMeshError):
            with self.assertRaises(driver_mesh.FoldedMeshError):
                driver.bounded_deform(source, points, desired)

    def test_retry_uses_one_alternate_crop_for_failed_peak_only(self):
        source = np.full((128, 128, 3), 168, np.uint8)
        opened = source.copy()
        opened[78:106, 49:79] = 15
        peak = (0.,) * 14 + (.6, .55, 0.)
        portrait = {'rgb': source}
        with patch.object(driver, 'predict', return_value=opened) as predict:
            self.assertIsNone(driver.mouth_anchor(portrait, peak, {}, 0))
            self.assertEqual(predict.call_count, 1)
        with patch.object(driver, 'predict', side_effect=[source, opened]) as predict:
            cache = {}
            anchor = driver.mouth_anchor(portrait, peak, cache, 0)
            self.assertIs(anchor, driver.mouth_anchor(portrait, peak, cache, 0))
            self.assertEqual(predict.call_count, 2)
            self.assertIsNotNone(anchor)
            self.assertEqual(driver.jaw_action((0.,) * 8 + (.6,) + peak[9:]), 0)
            self.assertIs(driver.recover_jaw(source, anchor, 0), source)
            repaired = driver.recover_jaw(source, anchor, 1)
            self.assertLess(repaired[85, 64, 0], 40)
            np.testing.assert_array_equal(repaired[:75], source[:75])
            np.testing.assert_array_equal(repaired[:, :36], source[:, :36])
            np.testing.assert_array_equal(source, np.full_like(source, 168))

    def test_rejected_retry_cannot_invent_an_opening(self):
        source = np.full((128, 128, 3), 168, np.uint8)
        with patch.object(driver, 'predict', return_value=source):
            self.assertIsNone(driver.mouth_anchor({'rgb': source}, action(.5), {}, 0))

    def test_jaw_curve_reuses_peak_and_returns_to_rest(self):
        source = np.full((128, 128, 3), 168, np.uint8)
        opened = source.copy()
        opened[78:106, 49:79] = 15
        session = Mock()
        session.run.side_effect = [[(pixels.astype(np.float32) / 127.5 - 1).transpose(2, 0, 1)[None]]
                                   for pixels in (source, opened)]
        states = [ExpressionDriver(method='ganimation-emotionnet-v1', aus=(0.,) * 14 + (level, level, 0.))
                  for level in (0., .3, .6, .3, 0.)]
        frames = [SimpleNamespace(layers=[SimpleNamespace(slot=0, expression=SimpleNamespace(
            domain='animal', driver=state))]) for state in states]
        cache = {}
        portrait = {'rgb': source, 'p': np.zeros((478, 2), np.float32)}
        with patch.object(driver, '_session', session), patch.object(driver, 'align', return_value=portrait), \
                patch.object(driver, 'eye_geometry', return_value=source), \
                patch.object(driver, 'preserve_identity', side_effect=lambda rgb, *_: rgb), \
                patch.object(driver, 'paste', side_effect=lambda rgb, *_: rgb), driver.animation_states(frames):
            results = [driver.render_frame({}, {'domain': 'animal'}, state, cache, 0) for state in states]
        self.assertEqual(session.run.call_count, 2)
        self.assertTrue(all(metrics['jaw_recovered'] for _, metrics in results))
        levels = [image.getpixel((64, 85))[0] for image, _ in results]
        self.assertEqual(levels, levels[::-1])
        self.assertGreater(levels[0], levels[1])
        self.assertGreater(levels[1], levels[2])
        for image, _ in results:
            np.testing.assert_array_equal(np.asarray(image)[:75], source[:75])

    def test_interpolation_is_local_and_preserves_extremes_and_blinks(self):
        values = [action(.2), action(.3), action(.4)]
        plan = driver.interpolation_plan(values + values[::-1])
        self.assertEqual(list(plan), [values[1]])
        first, last, weight = plan[values[1]]
        self.assertEqual((first, last), (values[0], values[2]))
        self.assertAlmostEqual(weight, .5)
        self.assertFalse(driver.interpolation_plan([action(0), action(.5), action(1)]))
        self.assertFalse(driver.interpolation_plan([action(.2), action(.3, .9), action(.4)]))

    def test_prediction_reuse_is_slot_and_request_local(self):
        session = Mock()
        session.run.return_value = [np.zeros((1, 3, 128, 128), np.float32)]
        portrait = {'rgb': np.zeros((128, 128, 3), np.uint8)}
        states = [ExpressionDriver(method='ganimation-emotionnet-v1', aus=action(level))
                  for level in (.2, .3, .4)]
        frames = [SimpleNamespace(layers=[SimpleNamespace(slot=0, expression=SimpleNamespace(
            domain='animal', driver=state))]) for state in states]
        cache = {}
        with patch.object(driver, '_session', session), patch.object(driver, 'align', return_value=portrait), \
                patch.object(driver, 'preserve_identity', side_effect=lambda pixels, *_: pixels), \
                patch.object(driver, 'paste', side_effect=lambda pixels, *_: pixels):
            with driver.animation_states(frames):
                for state in states:
                    driver.render_frame({}, {'domain': 'animal'}, state, cache, 0)
                self.assertEqual(session.run.call_count, 2)
                driver.render_frame({}, {'domain': 'animal'}, states[1], cache, 1)
            driver.render_frame({}, {'domain': 'animal'}, states[1], cache, 0)
            driver.render_frame({}, {'domain': 'animal'}, states[1], {}, 0)
            self.assertEqual(session.run.call_count, 5)

    def test_early_duplicate_does_not_exclude_the_next_valid_landmark(self):
        points = np.array([[2, 2], [2.1, 2], [2.2, 2], [10, 2], [5, 12]], np.float32)
        triangles = driver_mesh.triangles(points, 16, 16)
        active = set(vertex for triangle in triangles for vertex in triangle)
        self.assertEqual(active, {0, 2, 3, 4})

    def test_small_mesh_matches_original_warp_pixel_for_pixel(self):
        random = np.random.default_rng(12)
        image = random.integers(0, 256, (128, 128, 3), np.uint8)
        points = random.uniform(2, 125, size=(160, 2)).astype(np.float32)
        desired = points.copy()
        desired[50:80, 0] += .15
        original, alpha, folds = mesh.warp(image, np.ones((128, 128), np.float32),
                                           points, desired, image.shape[:2])
        self.assertEqual(folds, 0)
        original[alpha < .5] = image[alpha < .5]
        np.testing.assert_array_equal(driver_mesh.warp(image, points, desired), original)

    def test_feather_and_nose_protection_leave_props_and_mouth_intact(self):
        points = np.full((478, 2), 64, np.float32)
        points[mesh.L_EYE] = [42, 46]
        points[mesh.R_EYE] = [86, 46]
        points[mesh.OUTER] = [64, 85]
        matte = driver.feature_matte(points, np.ones((128, 128), np.float32))
        self.assertEqual(matte[85, 64], 1)
        self.assertEqual(matte[1, 1], 0)
        source = np.full((128, 128, 3), 170, np.uint8)
        portrait = dict(p=points, rgb=source, animal_matte=matte)
        edited = np.zeros_like(source)
        edited[64, 64] = [180, 30, 30]
        fixed = driver.preserve_identity(edited, portrait, action(.7))
        self.assertGreater(fixed[64, 64, 1], 100)
        self.assertFalse(fixed[85, 64].any())
        mask = np.zeros((128, 128), np.uint8)
        cv2.ellipse(mask, (64, 64), (50, 50), 0, 0, 360, 255, -1)
        mask[50:62, 22:78] = 0
        guide = dict(p=points, domain='animal', original=source, base=source // 2, mask=mask)
        result = driver.paste(fixed, portrait, guide)
        np.testing.assert_array_equal(result[mask == 0], source[mask == 0])
        self.assertLess(result[84, 64, 0], 30)


class SharedFrameTests(unittest.TestCase):
    def test_reference_decodes_once_and_keeps_transparent_pixels(self):
        from meme_generator.features import expression_runtime as runtime
        from meme_generator.features.declarative import render
        from meme_generator.safe_images import open_image
        from tests.features.test_expression_fusion import recipe
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {'GENSTICKER_STATE_DIR': folder}):
            directory = Path(folder) / 'features/template_assets'
            directory.mkdir(parents=True)
            def save(image, format_name):
                stream = BytesIO()
                image.save(stream, format_name)
                digest = hashlib.sha256(stream.getvalue()).hexdigest()
                (directory / (digest + '.' + format_name.lower())).write_bytes(stream.getvalue())
                return digest
            plate = Image.new('RGBA', (64, 64))
            plate.paste('red', (0, 0, 16, 16))
            digest = save(plate, 'GIF')
            mask = save(Image.new('L', (64, 64), 0), 'PNG')
            base = save(plate.convert('RGB'), 'PNG')
            rig = recipe() | dict(reference_asset=digest, reference_format='gif', base_asset=base, mask_asset=mask)
            layer = dict(type='face', box=[0, 0, 64, 64], expression=rig)
            frame = dict(asset=digest, asset_format='gif', layers=[layer])
            spec = dict(width=64, height=64, background='#00ff00', frames=[frame])
            self.addCleanup(runtime.reference_frames.cache_clear)
            with patch('meme_generator.safe_images.open_image', wraps=open_image) as loader, \
                    patch.object(runtime, 'prepare', return_value={}), \
                    patch.object(runtime.math, 'render_frame', return_value=(plate.convert('RGB'), {})):
                output = render(spec, [plate])
                cached = runtime.reference_frames(str(directory), digest)[0]
                self.assertEqual(cached.getpixel((32, 32))[3], 0)
                self.assertEqual(sum(str(call.args[0]).endswith('.gif') for call in loader.call_args_list), 1)
                with Image.open(output) as result:
                    self.assertEqual(result.getpixel((32, 32)), (0, 255, 0))
                    self.assertEqual(result.getpixel((4, 4)), (255, 0, 0))
                rig['points'][0] = [1000, 2]
                with self.assertRaises(ValidationError):
                    render(spec, [plate])


class PrivateRenderTests(unittest.IsolatedAsyncioTestCase):
    async def test_cache_is_versioned_private_and_never_bypasses_checks(self):
        from meme_generator import app as api
        from meme_generator.features import catalog, content_safety, popularity
        from meme_generator.features.render_cache import RenderCache

        key = 'tenor_face_' + 'a' * 24
        meme = Mock(return_value=BytesIO(b'GIF89a'))
        meme.params_type.args_type = None
        request = Request({'type': 'http', 'headers': []})
        params = api.GenerateRequest(images=[base64.b64encode(b'test').decode()])
        with patch.object(api, 'render_cache', RenderCache()), patch.object(api, 'get_meme', return_value=meme), \
                patch.object(catalog, 'refresh'), patch.dict(catalog.loaded_versions, {key: 1}), \
                patch.object(popularity, 'record'), patch.object(popularity, 'actor') as actor, \
                patch.object(content_safety, 'check_text'), patch.object(content_safety, 'check_image') as check:
            for identity, version, expected in [('user:one', 1, 'miss'), ('user:one', 1, 'hit'),
                                                ('user:two', 1, 'miss'), ('user:one', 2, 'miss'),
                                                ('guest:two', 2, 'miss'), ('guest:two', 2, 'miss')]:
                actor.return_value = identity
                catalog.loaded_versions[key] = version
                response = await api.generate_json(key, params, request)
                self.assertEqual(response.headers.get('x-gensticker-cache', 'miss'), expected)
                self.assertEqual(response.headers['cache-control'], 'private, no-store')
            self.assertEqual(check.call_count, 6)
            self.assertEqual(meme.call_count, 5)
