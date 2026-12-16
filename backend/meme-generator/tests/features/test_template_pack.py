"""Packed templates must give exactly the ordinary decoded pixels or fall back."""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from zipfile import ZipFile, ZIP_DEFLATED

import numpy as np
from PIL import Image

from meme_generator.features import driver_detail, expression_runtime as runtime, template_pack as pack


class PlateRepairTests(unittest.TestCase):
    def test_relaxed_lips_keep_active_mouth_and_large_gaps_untouched(self):
        source = np.full((128, 128, 3), 155, np.uint8)
        source[83:87, 53:75] = 25
        points = np.full((478, 2), [64, 85], np.float32)
        points[[13, 14, 78, 308]] = [[64, 82], [64, 88], [48, 85], [80, 85]]
        state = np.zeros(17, np.float32)
        posed = driver_detail.rest_lips(source, points, state)
        self.assertLess(np.count_nonzero(posed < 60), np.count_nonzero(source < 60))
        np.testing.assert_array_equal(posed[:70], source[:70])
        np.testing.assert_array_equal(posed[:, :38], source[:, :38])
        for i in (8, 13, 14, 15):
            active = state.copy()
            active[i] = .5
            self.assertIs(driver_detail.rest_lips(source, points, active), source)
        points[14, 1] = 96
        self.assertIs(driver_detail.rest_lips(source, points, state), source)

    def test_local_plate_repair_respects_mask_holes_and_upper_face(self):
        image = np.full((160, 160, 3), 41, np.uint8)
        image[117:149, 66:108] = [130, 53, 68]
        mask = np.full((160, 160), 255, np.uint8)
        mask[120:128, 78:83] = 0
        original = image.copy()
        result = driver_detail.clean_chin(image, mask)
        np.testing.assert_array_equal(image, original)
        np.testing.assert_array_equal(result[:94], image[:94])
        np.testing.assert_array_equal(result[mask == 0], image[mask == 0])
        self.assertLess(result[135, 83, 0], 70)
        self.assertGreaterEqual(result[135, 83, 0], 39)

    def test_unreliable_flanks_small_plates_and_neutral_material_are_unchanged(self):
        image = np.full((100, 100, 3), 150, np.uint8)
        mask = np.full((100, 100), 255, np.uint8)
        self.assertIs(driver_detail.clean_chin(image, mask), image)
        image[:, :34] = 0
        self.assertIs(driver_detail.clean_chin(image, mask), image)
        mask[:, 40:] = 0
        self.assertIs(driver_detail.clean_chin(image, mask), image)
        small = image[:36, :36]
        self.assertIs(driver_detail.clean_chin(small, mask[:36, :36]), small)

    def test_tooth_lift_is_bounded_and_spares_background_and_dark_center(self):
        frame = np.full((40, 56, 3), 128, np.uint8)
        frame[:, :, 0] = 190
        frame[7:23, 15:41, 0] = 24
        frame[11:17, 22:33, 0] = 96
        original = frame.copy()
        driver_detail.mouth_tones(frame, original)
        self.assertGreater(frame[14, 27, 0], 108)
        self.assertLess(frame[19, 26, 0], 87)
        np.testing.assert_array_equal(frame[:3], original[:3])
        np.testing.assert_array_equal(frame[:, 49:], original[:, 49:])


class TemplatePackTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.directory = Path(folder.name)
        self.archive = self.directory / 'plates.zip'
        env = patch.dict(os.environ, GENSTICKER_TEMPLATE_PACK=str(self.archive))
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(pack._open.cache_clear)
        self.addCleanup(runtime._assets.clear)
        self.addCleanup(runtime.reference_frames.cache_clear)

    def asset(self, suffix, data):
        digest = sha256(data).hexdigest()
        (self.directory / (digest + suffix)).write_bytes(data)
        return digest

    def test_transparent_disposal_and_frame_order_match_reference(self):
        frames = []
        for offset in (1, 8, 2, 11):
            image = Image.new('RGBA', (36, 18))
            image.paste('tomato', (offset, 1, offset+13, 13))
            frames.append(image)
        raw = self.directory / 'input.gif'
        frames[0].save(raw, 'GIF', save_all=True, append_images=frames[1:],
                       disposal=[1, 2, 3, 1], loop=0, duration=80)
        digest = self.asset('.gif', raw.read_bytes())
        with patch.dict(os.environ, GENSTICKER_TEMPLATE_PACK=''):
            expected = runtime.reference_frames(str(self.directory), digest)
        runtime.reference_frames.cache_clear()
        with ZipFile(self.archive, 'w') as archive:
            archive.writestr(pack.gif_key(digest), pack.GIF_HEADER.pack(36, 18, 4, 31)
                             + b''.join(frame.tobytes() for frame in expected))
        with patch('meme_generator.safe_images.open_image', side_effect=AssertionError('read decoded frames')):
            actual = runtime.reference_frames(str(self.directory), digest)
        self.assertTrue(all(frame.readonly for frame in actual))
        self.assertTrue(all(frame.info['background'] == 31 for frame in actual))
        self.assertEqual([f.tobytes() for f in actual], [f.tobytes() for f in expected])
        (self.directory / (digest + '.gif')).unlink()
        self.assertIsNone(pack.timeline(self.directory, digest))

    def test_patch_binds_dimensions_position_and_all_three_assets(self):
        layer = SimpleNamespace(value=self.asset('.png', b'overlay'), box=(5, 8, 4, 3))
        recipe = SimpleNamespace(base_asset=self.asset('.png', b'base'), mask_asset=self.asset('.png', b'mask'))
        size = (21, 32)
        data = bytes(range(48))
        with ZipFile(self.archive, 'w') as archive:
            archive.writestr(pack.patch_key(size, layer, recipe), data)
        def fetch():
            return pack.patch(self.directory, size, layer, recipe)
        with ThreadPoolExecutor(max_workers=3) as pool:
            outputs = list(pool.map(lambda _: fetch(), range(12)))
        for output in outputs:
            self.assertFalse(output.flags.writeable)
            self.assertEqual(output.shape, (3, 4, 4))
            self.assertEqual(output.tobytes(), data)
        self.assertIsNone(pack.patch(self.directory, size[::-1], layer, recipe))
        recipe.driver = SimpleNamespace(method='ganimation-mouth-eye-v3', aus=(0.,)*14 + (.6, .6, 0.))
        self.assertIsNone(fetch())
        recipe.driver = None
        layer.box = (4, 8, 4, 3)
        self.assertIsNone(fetch())
        layer.box = (5, 8, 4, 3)
        for digest in (layer.value, recipe.base_asset, recipe.mask_asset):
            path = self.directory / (digest + '.png')
            old = path.read_bytes()
            path.write_bytes(b'changed')
            self.assertIsNone(fetch())
            path.write_bytes(old)

    def test_checksum_error_uses_original_png(self):
        pixels = np.arange(24, dtype=np.uint8).reshape(2, 4, 3)
        source = self.directory / 'original.png'
        Image.fromarray(pixels).save(source)
        digest = self.asset('.png', source.read_bytes())
        with ZipFile(self.archive, 'w') as archive:
            archive.writestr(pack.png_key(digest, 'RGB'), pack.HEADER.pack(4, 2, 3) + pixels.tobytes())
        raw = self.archive.read_bytes()
        self.archive.write_bytes(raw.replace(pixels.tobytes(), bytes(24)))
        self.assertIsNone(pack.png(self.directory, digest, 'RGB'))
        np.testing.assert_array_equal(runtime._asset(str(self.directory), digest, 'RGB'), pixels)

    def test_invalid_header_truncation_and_compressed_entries_are_rejected(self):
        digest = self.asset('.gif', b'placeholder')
        invalid = [b'x', pack.GIF_HEADER.pack(2, 3, 4, 0) + bytes(2),
                   pack.GIF_HEADER.pack(1, 1, 41, 0) + bytes(164), pack.GIF_HEADER.pack(0, 1, 1, 0)]
        for data in invalid:
            with ZipFile(self.archive, 'w') as archive:
                archive.writestr(pack.gif_key(digest), data)
            pack._open.cache_clear()
            self.assertIsNone(pack.timeline(self.directory, digest))
        with ZipFile(self.archive, 'w', compression=ZIP_DEFLATED) as archive:
            archive.writestr(pack.gif_key(digest), pack.GIF_HEADER.pack(1, 1, 1, 0) + bytes(4))
        pack._open.cache_clear()
        self.assertIsNone(pack.timeline(self.directory, digest))

    def test_missing_or_broken_archive_is_optional(self):
        self.assertIsNone(pack.timeline(self.directory, 'x'))
        self.archive.write_bytes(b'bad')
        pack._open.cache_clear()
        self.assertIsNone(pack.timeline(self.directory, 'x'))
        with patch.dict(os.environ, GENSTICKER_TEMPLATE_PACK=''):
            self.assertIsNone(pack.png(self.directory, 'x', 'L'))
