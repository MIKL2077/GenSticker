"""Verify edge feathering, masked placement and timeline-local color sampling."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import cv2
import numpy as np
from PIL import Image

from meme_generator.features import animation, frame_render
from meme_generator.features import expression_driver as driver, expression_runtime as runtime


def original_alpha(matte, mask, scale, animal):
    allowed = mask.astype(np.float32) / 255
    support = ((matte > .2) & (allowed > .5)).astype(np.uint8)
    edge = cv2.distanceTransform(np.pad(support, 1), cv2.DIST_L2, 3)[1:-1, 1:-1]
    feather = max(1.5, scale * (7 if animal else 2))
    alpha = np.clip(matte, 0, 1) * np.minimum(1, edge / feather) * allowed
    return cv2.GaussianBlur(alpha, (0, 0), max(.5, scale * .4)) * allowed


class BlendTests(unittest.TestCase):
    def test_fractional_edges_and_clipping_preserve_values_and_precision(self):
        rng = np.random.default_rng(931)
        for size in [(1, 1), (2, 76), (93, 128), (315, 251)]:
            for dtype in (np.float32, np.float64):
                matte = rng.uniform(-.2, 1.2, size).astype(dtype)
                matte[0, 0] = .2
                mask = rng.choice([0, 10, 127, 128, 254, 255], (*size, 4)).astype(np.uint8)[:, :, 3]
                matte.flags.writeable = mask.flags.writeable = False
                for scale in (.17, 1.1, np.float64(2.5), np.float32(3.5)):
                    for animal in (True, False):
                        expected = original_alpha(matte, mask, scale, animal)
                        actual = driver.feather_alpha(matte, mask, scale, animal)
                        self.assertEqual(actual.dtype, expected.dtype)
                        np.testing.assert_array_equal(actual, expected)

    def test_all_supported_pixels_still_have_a_feathered_outer_edge(self):
        matte = np.ones((48, 48), np.float32)
        mask = np.full(matte.shape, 255, np.uint8)
        actual = driver.feather_alpha(matte, mask, 1.4, True)
        np.testing.assert_array_equal(actual, original_alpha(matte, mask, 1.4, True))
        self.assertLess(actual[0, 24], actual[24, 24])
        mask[:] = 0
        self.assertFalse(driver.feather_alpha(matte, mask, 1.4, True).any())

    def test_covered_pair_keeps_rgb_order_and_partial_mask_values(self):
        pixels = np.zeros((18, 23, 4), np.uint8)
        pixels[:] = [211, 92, 32, 105]
        pixels[3, 7, 3] = 0
        pixels.flags.writeable = False
        plate = SimpleNamespace(type='asset', box=(1, 2, 23, 18))
        recipe = SimpleNamespace(driver=SimpleNamespace(method='geometry-eye-v2'),
                                 domain='animal', base_box=None, reference_format='gif',
                                 reference_asset='test', reference_index=0, points=[], mode='A')
        face = SimpleNamespace(type='face', slot=0, expression=recipe)
        frame = SimpleNamespace(layers=[plate, face], asset='test', source_index=0)
        base = Image.new('RGBA', (25, 22), 'blue')

        def capture(portrait, guide, *_):
            self.assertTrue(guide['base'].flags.c_contiguous)
            self.assertTrue(guide['mask'].flags.c_contiguous)
            np.testing.assert_array_equal(guide['base'], pixels[:, :, :3])
            np.testing.assert_array_equal(guide['mask'], pixels[:, :, 3])
            return Image.fromarray(guide['base']), {}

        with patch.object(runtime, 'prepared_portrait', return_value={}), \
                patch.object(runtime, '_covered_patch', return_value=pixels), \
                patch.object(driver, 'render_frame', side_effect=capture):
            result = runtime.render_pair(base, frame, [None], {})
        self.assertEqual(result.getpixel((8, 5)), (0, 0, 255))
        self.assertEqual(result.getpixel((7, 5)), (211, 92, 32))
        self.assertEqual(base.getpixel((7, 5)), (0, 0, 255, 255))


class SamplingTests(unittest.TestCase):
    def test_parallel_timelines_share_metrics_but_not_placement_decisions(self):
        cache = {}
        barrier = Barrier(2, timeout=10)
        def render(complete):
            recipe = SimpleNamespace(domain='animal', driver=True, mode='A')
            face = SimpleNamespace(type='face', box=(0, 0, 80, 80), expression=recipe)
            frame = SimpleNamespace(layers=[face], asset_format='gif')
            spec = SimpleNamespace(width=192, height=192, frames=[frame, frame])
            image = Image.new('RGB', (80, 80), 'blue')
            guide = {'mask': np.full((80, 80), 255, np.uint8)}
            with runtime.placed_layers() as placed:
                for i in range(2):
                    if complete or not i:
                        runtime._place(image.copy(), guide, recipe, cache, image, {})
                    barrier.wait()
                return frame_render.palette_regions(spec, placed)
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(list(pool.map(render, [True, False])), [[(0, 0, 80, 80)] * 2, None])
        self.assertEqual(len(cache['expression_stats']), 3)
        self.assertIsNone(runtime._placed_layers.get())

    def test_sample_tracks_a_moving_face_without_adding_black_padding(self):
        images, boxes = [], []
        for x in (4, 91, 64):
            image = Image.new('RGB', (192, 192), 'white')
            image.paste('red', (x, 20, x+80, 60))
            image.paste('blue', (x, 60, x+80, 100))
            boxes.append((x, 20, x+80, 100))
            images.append(image)
        sample = animation.palette_swatch(images, 40, boxes)
        self.assertEqual(sample.size, (40, 150))
        for i, image in enumerate(images):
            y = i * 50
            self.assertEqual(sample.crop((0, y, 40, y+40)),
                             image.resize((40, 40), Image.Resampling.NEAREST))
            self.assertEqual(sample.crop((0, y+40, 20, y+50)), Image.new('RGB', (20, 10), 'red'))
            self.assertEqual(sample.crop((20, y+40, 40, y+50)), Image.new('RGB', (20, 10), 'blue'))
        with self.assertRaises(ValueError):
            animation.palette_swatch(images, 40, boxes[:1])

    def test_all_frames_must_qualify_for_extra_sampling(self):
        face = SimpleNamespace(type='face', box=(5, 8, 96, 96),
                               expression=SimpleNamespace(driver=True, domain='animal'))
        frame = SimpleNamespace(layers=[face], asset_format='gif')
        spec = SimpleNamespace(width=192, height=192, frames=[frame, frame])
        self.assertEqual(frame_render.palette_regions(spec), [(5, 8, 101, 104)] * 2)
        for target, field, value in [(face, 'box', (5, 8, 97, 96)), (frame, 'asset_format', 'png'),
                                     (face.expression, 'domain', 'human'), (face.expression, 'driver', None),
                                     (spec, 'height', 191), (frame, 'layers', [face, face]),
                                     (frame, 'layers', []), (face, 'expression', None)]:
            with self.subTest(field=field), patch.object(target, field, value):
                self.assertIsNone(frame_render.palette_regions(spec))

    def test_normal_sampling_retains_original_grid(self):
        frames = [Image.new('RGB', (83, 95), c) for c in ('teal', 'red', 'blue')]
        grid = animation.palette_swatch(frames, 48)
        self.assertEqual(grid.size, (48, 144))
        for i, image in enumerate(frames):
            self.assertEqual(grid.crop((0, i*48, 48, (i+1)*48)), image.resize((48, 48)))

    def test_rejected_face_palette_retries_the_full_grid(self):
        frames = [Image.new('RGB', (192, 192), c) for c in ('teal', 'red', 'blue')]
        durations = [80, 100, 120]
        expected = frame_render.encode_timeline(frames, durations, driven=True).getvalue()
        ordinary = animation.shared_palette(frames, colors=256, edge=48)
        with patch.object(animation, 'shared_palette', side_effect=[None, ordinary]) as sample:
            result = frame_render.encode_timeline(frames, durations, driven=True,
                                                 face_boxes=[(2, 5, 88, 94)] * 3)
        self.assertEqual([c.kwargs['edge'] for c in sample.call_args_list], [40, 48])
        self.assertEqual(result.getvalue(), expected)
