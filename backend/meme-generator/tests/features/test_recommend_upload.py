import base64
from io import BytesIO
import os
import tempfile
import time
import unittest
from unittest.mock import patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from PIL import Image

from meme_generator.account import current_user
from meme_generator.features import recommend
from meme_generator.features.store import connect, root


def image_bytes(image, format, **options):
    output = BytesIO()
    image.save(output, format, **options)
    return output.getvalue()


class RecommendUploadTests(unittest.TestCase):
    def setUp(self):
        # These workflow fixtures use private test accounts and an offline provider.
        provider = patch('meme_generator.features.content_safety._check')
        provider.start(); self.addCleanup(provider.stop)
        self.directory = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {
            'GENSTICKER_STATE_DIR': self.directory.name,
            'GENSTICKER_BOOTSTRAP_SEEDS': '0',
            'GENSTICKER_MIN_FREE_BYTES': '1',
        })
        self.env.start()
        self.owner = 'upload-owner'
        app = FastAPI()
        app.include_router(recommend.router)
        app.dependency_overrides[current_user] = lambda: {'id': self.owner}
        self.client = TestClient(app)
        colour = Image.new('RGB', (80, 100))
        colour.putdata([(i % 256, (i // 80) % 256, 100) for i in range(8000)])
        self.colour = image_bytes(colour, 'JPEG', quality=85)
        self.alpha = Image.new('L', colour.size)
        self.alpha.putdata([i % 256 for i in range(8000)])
        # Canvas exports an opaque RGBA PNG whose RGB channels all hold alpha.
        self.mask = base64.b64encode(image_bytes(self.alpha.convert('RGBA'), 'PNG')).decode()

    def tearDown(self):
        self.client.close()
        self.env.stop()
        self.directory.cleanup()

    def upload(self, raw=None, mask=None, selected=False):
        data = {'subject_selected': str(selected).lower()}
        if mask is not None:
            data['image_mask'] = mask
        return self.client.post('/recommend/assets',
            files={'file': ('photo.jpg', self.colour if raw is None else raw, 'image/jpeg')}, data=data)

    def asset(self, identifier):
        db = connect()
        try:
            return dict(db.execute('SELECT * FROM assets WHERE id=?', (identifier,)).fetchone())
        finally:
            db.close()

    def assert_no_assets(self):
        db = connect()
        try:
            self.assertEqual(db.execute('SELECT count(*) FROM assets').fetchone()[0], 0)
        finally:
            db.close()
        self.assertEqual(list((root() / 'private').rglob('*')), [])

    def test_colour_pixels_and_alpha_survive_upload_with_wire_bytes_counted(self):
        response = self.upload(mask=self.mask, selected=True)
        self.assertEqual(response.status_code, 201, response.text)
        row = self.asset(response.json()['asset_id'])
        self.assertEqual(row['user_id'], self.owner)
        self.assertTrue(row['path'].endswith('.selected.png'))
        self.assertAlmostEqual(response.json()['expires_at'], row['created'] + 86400, delta=1)
        with Image.open(row['path']) as restored, Image.open(BytesIO(self.colour)) as colour:
            self.assertEqual(restored.format, 'PNG')
            self.assertEqual(restored.size, colour.size)
            self.assertEqual(restored.convert('RGB').tobytes(), colour.tobytes())
            self.assertEqual(restored.getchannel('A').tobytes(), self.alpha.tobytes())
        db = connect()
        try:
            self.assertEqual(db.execute('SELECT bytes FROM storage_ingress WHERE user_id=?',
                (self.owner,)).fetchone()[0], len(self.colour) + len(self.mask))
        finally:
            db.close()

    def test_old_jpeg_keeps_normalization_and_mask_upload_keeps_dedup_scope(self):
        jpeg = image_bytes(Image.new('RGB', (1600, 800), 'red'), 'JPEG')
        response = self.upload(jpeg)
        self.assertEqual(response.status_code, 201, response.text)
        with Image.open(self.asset(response.json()['asset_id'])['path']) as saved:
            self.assertEqual(saved.size, (1280, 640))
            self.assertEqual(saved.getchannel('A').getextrema(), (255, 255))
        first = self.upload(mask=self.mask, selected=True).json()['asset_id']
        self.assertEqual(self.upload(mask=self.mask, selected=True).json()['asset_id'], first)
        self.assertNotEqual(self.upload(mask=self.mask).json()['asset_id'], first)
        self.owner = 'other-upload-owner'
        self.assertNotEqual(self.upload(mask=self.mask, selected=True).json()['asset_id'], first)
        self.owner = 'upload-owner'
        db = connect()
        with db:
            db.execute('UPDATE assets SET created=? WHERE id=?', (time.time() - 86401, first))
        db.close()
        self.assertNotEqual(self.upload(mask=self.mask, selected=True).json()['asset_id'], first)

    def test_invalid_masks_and_colour_planes_are_rejected_before_asset_creation(self):
        animated = BytesIO()
        self.alpha.save(animated, 'PNG', save_all=True,
            append_images=[Image.new('L', self.alpha.size, 255)], duration=100)
        cases = [
            (self.colour, 'not base64!'),
            (self.colour, base64.b64encode(b'not an image').decode()),
            (self.colour, base64.b64encode(image_bytes(self.alpha, 'JPEG')).decode()),
            (self.colour, base64.b64encode(image_bytes(Image.new('L', (81, 100)), 'PNG')).decode()),
            (self.colour, base64.b64encode(animated.getvalue()).decode()),
            (image_bytes(Image.new('RGB', (80, 100)), 'PNG'), self.mask),
            (image_bytes(Image.new('RGB', (1025, 100)), 'JPEG'), self.mask),
        ]
        for orientation in (3, 6):
            exif = Image.Exif()
            exif[274] = orientation
            cases.append((image_bytes(Image.new('RGB', self.alpha.size), 'JPEG', exif=exif), self.mask))
        for raw, mask in cases:
            with self.subTest(bytes=len(raw), mask_length=len(mask)):
                response = self.upload(raw, mask)
                self.assertEqual(response.status_code, 422, response.text)
                self.assert_no_assets()

    def test_encoded_mask_and_combined_upload_limits_cannot_bypass_three_mb(self):
        oversized_mask = 'A' * (recommend.MAX_IMAGE_MASK_LENGTH + 1)
        with self.assertRaises(HTTPException) as caught:
            recommend.normalize_upload(self.colour, oversized_mask)
        self.assertEqual(caught.exception.status_code, 413)
        response = self.upload(mask=oversized_mask)
        self.assertIn(response.status_code, (400, 413, 422), response.text)
        self.assert_no_assets()
        # A valid JPEG may carry trailing bytes; account for both multipart planes.
        raw = self.colour + b'\0' * (recommend.MAX_PHOTO_BYTES - len(self.mask) + 1 - len(self.colour))
        response = self.upload(raw, self.mask)
        self.assertEqual(response.status_code, 413, response.text)
        self.assert_no_assets()
        response = self.upload(b'\0' * (recommend.MAX_PHOTO_BYTES + 1))
        self.assertEqual(response.status_code, 413, response.text)
        self.assert_no_assets()

    def test_alpha_bytes_count_toward_daily_ingress_before_writing_assets(self):
        with patch.dict(os.environ, {
            'GENSTICKER_DAILY_UPLOAD_BYTES': str(len(self.colour) + len(self.mask) - 1),
        }):
            response = self.upload(mask=self.mask)
        self.assertEqual(response.status_code, 429, response.text)
        self.assert_no_assets()


if __name__ == '__main__':
    unittest.main()
