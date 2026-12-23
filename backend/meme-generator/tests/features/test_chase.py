from contextlib import closing
from io import BytesIO
import json
import os
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from PIL import Image


class ChaseTests(unittest.TestCase):
    def test_chase_catalog(self):
        with TemporaryDirectory() as state, patch.dict(os.environ, {
            'GENSTICKER_STATE_DIR': state, 'GENSTICKER_BOOTSTRAP_SEEDS': '0'
        }):
            from meme_generator import manager
            from meme_generator.app import app
            from meme_generator.features import catalog, chase, popularity
            from meme_generator.features.declarative import render
            from meme_generator.features.face_slot import FaceInputError
            from meme_generator.features.store import connect

            client = TestClient(app)
            self.addCleanup(client.close)
            keys = list(chase.SCENES)
            self.assertEqual(len(keys), 12)
            self.assertEqual(chase.restore(), 12)
            self.assertEqual(chase.restore(), 0)
            with patch.dict(manager._memes), patch.dict(catalog.loaded_versions, clear=True):
                catalog.refresh()
                self.assertEqual([item['key'] for item in catalog.catalog()[:12]], keys)
                self.assertEqual(client.get('/memes/keys').json()[:12], keys)
                popular = next(k for k in manager.get_meme_keys() if k not in keys)
                with patch.object(popularity, 'snapshot', return_value={popular: {'heat': 99999}}):
                    for compact in (True, False):
                        data = client.get('/memes/categories', params={'compact': compact}).json()
                        self.assertEqual(data['all'][:13], keys + [popular])
                        self.assertEqual(data['image_only'][:12], keys)
                        self.assertEqual([c['key'] for c in data['cards'][:12]], keys)
                        self.assertEqual([c['pin_order'] for c in data['cards'][:12]], list(range(1, 13)))
                        self.assertEqual(data['cards'][12]['heat'], 99999)
                preview = client.get(f'/memes/{keys[0]}/preview')
                with Image.open(BytesIO(preview.content)) as image:
                    self.assertEqual(image.size, (1024, 1024))
                spec = json.loads(catalog.declared(keys[0])['spec'])
                with patch('meme_generator.features.chase.renderer.locate', side_effect=ValueError('无正脸')):
                    with self.assertRaisesRegex(FaceInputError, '无正脸'):
                        render(spec, [Image.new('RGB', (100, 100))])
                with closing(connect()) as db, db:
                    db.execute('INSERT INTO template_blocks VALUES (?, ?, ?)', (keys[0], 'test', 0))
                    db.execute("UPDATE templates SET status='archived' WHERE key=?", (keys[1],))
                self.assertEqual(chase.restore(), 0)
                self.assertEqual(client.get('/memes/keys').json()[:10], keys[2:])
                self.assertEqual([item['key'] for item in catalog.catalog()[:10]], keys[2:])
