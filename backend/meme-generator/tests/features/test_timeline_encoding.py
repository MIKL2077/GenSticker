"""Compare optimized paths to the original Pillow/NumPy operations."""
from io import BytesIO
import unittest
from unittest.mock import patch

import numpy as np
from PIL import Image, ImageSequence

from meme_generator.features import animation, expression_driver, frame_render
from meme_generator.safe_images import open_image


def legacy_gif(frames, durations, loop=0):
    raw = BytesIO()
    frames[0].save(raw, 'GIF', save_all=True, append_images=frames[1:], duration=durations,
                   loop=loop, disposal=1, optimize=False, palette=bytes(frames[0].getpalette()))
    return raw.getvalue()


def tiles(size=(384, 372)):
    frames = []
    for offset in [2, 12, 20, 14]:
        image = Image.new('RGB', size, '#123456')
        image.paste('red', (offset, 3, offset + 15, 35))
        image.info['background'] = 7
        frames.append(image)
    return frames


class TimelineTests(unittest.TestCase):
    times = [42, 70, 95, 143]

    def test_shared_palette_writes_identical_offsets_loop_and_durations(self):
        indexed = animation.shared_palette(tiles(), colors=256, edge=48)
        originals = [frame.tobytes() for frame in indexed]
        for loop in [0, 3]:
            actual = animation.encode_shared(indexed, self.times, loop)
            self.assertEqual(actual.getvalue(), legacy_gif(indexed, self.times, loop))
        self.assertEqual(originals, [frame.tobytes() for frame in indexed])

    def test_repeated_frames_and_mixed_palettes_retain_standard_encoder(self):
        indexed = animation.shared_palette(tiles(), colors=256, edge=48)
        for variant in (indexed[0].copy(), indexed[1].copy(), indexed[2].copy()):
            sequence = [indexed[0], variant, indexed[2], indexed[3]]
            if variant == indexed[1]:
                variant.info['transparency'] = 0
            if variant == indexed[2]:
                variant.putpalette(bytes(reversed(variant.getpalette())))
            self.assertIsNone(animation.encode_shared(sequence, self.times))
        indexed[1] = indexed[0].copy()
        output = frame_render._encode_gif(indexed, self.times, shared=True, keep_indexed=True)
        self.assertNotIsInstance(output, animation.IndexedGif)
        self.assertEqual(output.getvalue(), legacy_gif(indexed, self.times))

    def test_preview_matches_decode_roundtrip_including_large_downscales(self):
        for size in [(144, 144), (384, 372), (815, 480)]:
            output = frame_render.encode_timeline(tiles(size), self.times, driven=True, keep_indexed=True)
            self.assertIsInstance(output, animation.IndexedGif)
            reference = animation.encode_result(BytesIO(output.getvalue()))
            with patch.object(animation, 'open_image', side_effect=AssertionError('redundant decode')):
                self.assertEqual(animation.encode_result(output), reference)
            self.assertEqual(animation.encode_result(output), reference)

    def test_mutating_the_buffer_invalidates_saved_frames(self):
        output = frame_render.encode_timeline(tiles(), self.times, driven=True, keep_indexed=True)
        self.assertIsInstance(output, animation.IndexedGif)
        output.seek(0)
        output.truncate()
        Image.new('RGB', (32, 24), 'orange').save(output, 'PNG')
        self.assertEqual(animation.encode_result(output)[0], 'jpg')

    def test_one_pass_reference_keeps_transparency_and_disposal(self):
        frames = []
        for offset in (1, 10, 12, 3):
            frame = Image.new('RGBA', (64, 48))
            frame.paste('blue', (offset, 8, offset + 10, 30))
            frames.append(frame)
        output = BytesIO()
        frames[0].save(output, 'GIF', save_all=True, append_images=frames[1:],
                       disposal=[1, 2, 3, 1], duration=self.times)
        with open_image(BytesIO(output.getvalue())) as original:
            expected = [frame.convert('RGBA').tobytes() for frame in ImageSequence.Iterator(original)]
        collected = []
        with open_image(BytesIO(output.getvalue()), max_frames=4, collect_rgba=collected) as original:
            self.assertEqual(original.tell(), 0)
        self.assertEqual([f.tobytes() for f in collected], expected)
        for limits in [dict(max_frames=3), dict(max_total_pixels=64 * 48 * 3), dict(max_pixels=2000)]:
            partial = []
            with self.assertRaises(ValueError):
                open_image(BytesIO(output.getvalue()), collect_rgba=partial, **limits)
            self.assertFalse(partial)

    def test_region_blend_matches_truncation_and_channel_clipping(self):
        rng = np.random.default_rng(67)
        for height, width in [(1, 1), (2, 101), (113, 327)]:
            shape = (height, width, 3)
            first = rng.integers(0, 256, shape, dtype=np.uint8)
            last = rng.integers(0, 256, shape, dtype=np.uint8)
            for precision in [np.float32, np.float64]:
                alpha = rng.random(shape[:2], dtype=precision)
                for shift in [None, np.array([-18.24, 14.63, -.3])]:
                    adjusted = first.astype(np.float32)
                    if shift is not None:
                        adjusted = np.clip(adjusted + shift.astype(np.float32), 0, 255)
                    reference = last + (adjusted - last) * alpha[..., None]
                    result = expression_driver.blend_region(first, last, alpha, shift)
                    np.testing.assert_array_equal(result, np.clip(reference, 0, 255).astype(np.uint8))
