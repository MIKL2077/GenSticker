"""Reference checks for the optional packed-pixel accelerator."""
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import unittest
from unittest.mock import patch

import numpy as np
from PIL import Image

from meme_generator.features import animation, expression_driver as driver, frame_render


def lighting(rng, height, width, precision):
    size = (height, width, 3)
    front = rng.integers(0, 256, size, np.uint8)
    back = rng.integers(0, 256, (height, width+7, 3), np.uint8)[:, :width]
    shift = rng.uniform(-175, 175, size=size).astype(np.float32)
    weight = rng.uniform(-.01, 1.01, size=size[:2]).astype(precision)
    weight[::3] = 0
    weight[1::4] = 1
    return front, back, weight, shift


def indexed_pair(seed):
    rng = np.random.default_rng(seed)
    ids = rng.integers(0, 256, (176, 264), np.uint8)
    colors = rng.integers(15, 240, (256, 3), np.uint8)
    rgb = colors[ids] + rng.integers(0, 16, (*ids.shape, 3), np.uint8)
    return Image.fromarray(rgb), Image.fromarray(ids)


class PixelEquivalenceTests(unittest.TestCase):
    def test_lighting_with_strided_views_and_both_mask_precisions(self):
        rng = np.random.default_rng(28)
        for shape in [(1, 1), (14, 31), (229, 308)]:
            for dtype in (np.float32, np.float64):
                args = lighting(rng, *shape, dtype)
                for array in args:
                    array.flags.writeable = False
                actual = driver.blend_lit(*args)
                with patch.object(driver, '_pixels', None):
                    reference = driver.blend_lit(*args)
                np.testing.assert_array_equal(actual, reference)
                self.assertEqual(actual.dtype, np.uint8)

    def test_same_gif_and_preview_without_extension(self):
        frames = []
        # Use a smooth gradient so quantization is within the error limit.
        for i in range(4):
            gradient = Image.linear_gradient('L').resize((264, 176)).convert('RGB')
            gradient.paste('#303030', (13*i, 44, 13*i+14, 89))
            frames.append(gradient)

        def render():
            output = frame_render.encode_timeline(frames, [70, 90, 110, 60], driven=True, keep_indexed=True)
            self.assertIsInstance(output, animation.IndexedGif)
            return animation.encode_result(output)

        actual = render()
        with patch.object(animation, '_pixels', None):
            self.assertEqual(actual, render())
        with Image.open(BytesIO(actual[2])) as preview:
            self.assertEqual(preview.n_frames, 4)


@unittest.skipIf(animation._pixels is None, 'requires compiled image')
class NativePixelTests(unittest.TestCase):
    def test_nearest_even_ties_and_sparse_high_index(self):
        native = animation._pixels
        # Each channel ties halfway between consecutive integers.
        data = bytes((20, 21, 22, 21, 22, 23))
        result = native.refine([(bytes([255, 255]), data)])
        self.assertEqual(result, bytes(255*3) + bytes([20, 22, 22]))
        self.assertEqual(native.refine([(b'\0', bytes([11, 12, 13]))]), bytes([11, 12, 13, 0, 0, 0]))

    def test_one_extreme_at_either_end(self):
        for base, direction in [(0, 1), (255, -1)]:
            for channel in range(3):
                for distance in (96, 97):
                    rare = bytearray([base]*3)
                    rare[channel] += distance * direction
                    result = animation._pixels.refine([
                        (bytes(512), bytes([base])*1536), (b'\0', bytes(rare))])
                    self.assertEqual(result is None, distance == 97)

    def test_no_global_accumulators_across_threads(self):
        def compare(seed):
            frame, labels = indexed_pair(seed)
            expected = animation._direct_palette([frame], [labels])
            pair = labels.tobytes(), frame.tobytes()
            self.assertEqual(animation._pixels.refine(iter([pair]*6)), expected)
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(compare, range(16)))

    def test_size_limits_and_malformed_buffers(self):
        native = animation._pixels
        for obj in ([], [(b'', b'')], [(b'a', b'bb')], [(b'a', b'ccc', b'')], [None], [(b'a', 7)]):
            with self.assertRaises((ValueError, TypeError)):
                native.refine(obj)
        pair = bytes(1024*1024), bytes([255])*(3*1024*1024)
        self.assertEqual(native.refine([pair]*16), bytes([255]*3+[0]*3))
        with self.assertRaises(ValueError):
            native.refine([pair]*17)
        for args in [(1, 1, 4, 8), (3, 4, 12, 8), (3, 3, 11, 8), (3, 3, 12, 4), (0, 0, 0, 0)]:
            with self.assertRaises(ValueError):
                native.blend(*map(bytes, args))

    def test_iterator_failures_propagate(self):
        def broken():
            yield b'\0', bytes(3)
            raise RuntimeError('invalid frame')
        with self.assertRaisesRegex(RuntimeError, 'invalid frame'):
            animation._pixels.refine(broken())
