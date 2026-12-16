"""Equivalence of channel histograms and direct GIF palette refinement."""
import unittest
from unittest.mock import patch

import numpy as np
from PIL import Image

from meme_generator.features import animation


class HistogramTests(unittest.TestCase):
    def test_saturated_repeated_bin_and_asymmetric_channels(self):
        rng = np.random.default_rng(194)
        palette = rng.integers(25, 230, (256, 3), np.uint8)
        frames, mapped = [], []
        for n in (0, 3, 9, 12):
            labels = rng.integers(0, 256, (328, 421), np.uint8)
            labels[:202] = 255
            mapped.append(Image.fromarray(labels))
            frames.append(Image.fromarray(palette[labels] + np.uint8(n)))
        expected = animation._direct_palette(frames, mapped)
        self.assertEqual(animation._histogram_palette(frames, mapped), expected)
        self.assertEqual(len(expected), 768)

    def test_one_rare_channel_value_can_reject_palette(self):
        frame = Image.new('RGB', (384, 384), (0, 40, 70))
        mapped = Image.new('P', frame.size)
        for index in range(3):
            for delta in (96, 97):
                rgb = [0, 40, 70]
                rgb[index] += delta
                frame.putpixel((237, 60), tuple(rgb))
                table = animation._histogram_palette([frame], [mapped])
                self.assertEqual(table is None, delta > 96)
                if table:
                    self.assertEqual(table, bytes([0, 40, 70, 0, 0, 0]))

    def test_bytes_match_direct_method_with_optional_dependency_absent(self):
        frames = []
        for x in range(0, 120, 8):
            image = Image.new('RGB', (192, 192), '#234a73')
            image.paste('#c57980', (x, 7, x+12, 103))
            frames.append(image)

        def render():
            indexed = animation.shared_palette(frames, colors=120, edge=56)
            return animation.encode_shared(indexed, [80] * len(frames)).getvalue()

        actual = render()
        with patch.object(animation, '_histogram_palette', side_effect=ImportError) as hist:
            self.assertEqual(actual, render())
            hist.assert_called_once()

    def test_lost_motion_still_selects_original_encoder(self):
        frames = [Image.new('RGB', (384, 384), (160, 160, 160)) for _ in range(3)]
        frames[1].putpixel((0, 0), (161, 161, 161))
        self.assertIsNone(animation.shared_palette(frames, colors=256, edge=48))
