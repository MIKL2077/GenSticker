import json
import os
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi import HTTPException
from meme_generator.features import storage, worker


class GenerationStorageTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, GENSTICKER_STATE_DIR=tmp.name,
                         GENSTICKER_MIN_FREE_BYTES='1', GENSTICKER_STATE_MAX_FILES='1000')
        env.start()
        self.addCleanup(env.stop)
        self.db = storage.connect()
        self.addCleanup(self.db.close)
        self.directory = storage.root() / 'private' / 'alice'
        self.directory.mkdir(parents=True)
        self.photo = self.directory / 'test.subject.png'
        self.details = self.directory / 'test.analysis.json'

    def save(self):
        worker.save_subject(self.photo, b'png', self.details, {'test': '中文'}, 'alice')

    def test_count_unreferenced_files_but_do_not_double_count_database_upload(self):
        legacy = self.directory / 'legacy'
        legacy.mkdir()
        (legacy / 'unreferenced').write_bytes(b'abcde')
        (legacy / 'cycle').symlink_to(self.directory)
        (legacy / 'alias').symlink_to(self.photo)
        self.photo.write_bytes(b'12345')
        outside = storage.root() / 'elsewhere'
        outside.write_bytes(b'abc')
        (self.directory / 'dangling').symlink_to(self.details)
        with self.db:
            for i, path in enumerate((self.photo, self.photo, outside)):
                self.db.execute('INSERT INTO assets(id,user_id,hash,path,created) VALUES(?,?,?,?,0)', (str(i), 'alice', 'hash', str(path)))
        self.assertEqual(storage.user_usage('alice', self.db), (13, 0))
        self.assertEqual(storage.user_usage('bob', self.db), (0, 0))
        self.photo.unlink()
        self.assertEqual(storage.user_usage('alice', self.db), (8, 0))

    def test_admit_two_files_once_with_exact_utf8_bytes(self):
        data = json.dumps({'test': '中文'}, ensure_ascii=False).encode()
        with patch.object(storage, 'write_guard', wraps=storage.write_guard) as guard, \
                patch.object(storage, 'state_usage', wraps=storage.state_usage) as inventory, \
                patch.object(storage, '_ingress_identity', side_effect=AssertionError):
            self.save()
        guard.assert_called_once_with('alice', 3 + len(data), files=2)
        inventory.assert_called_once()
        self.assertEqual(self.photo.read_bytes(), b'png')
        self.assertEqual(self.details.read_bytes(), data)

    def test_one_file_slot_left_blocks_both_writes(self):
        with patch.object(storage, 'state_usage', return_value=(0, 999)):
            with self.assertRaises(HTTPException) as ctx:
                self.save()
            self.assertEqual(ctx.exception.status_code, 507)
            self.assertFalse(self.photo.exists())
            self.assertFalse(self.details.exists())
        with patch.object(storage, 'state_usage', return_value=(0, 998)):
            self.save()
        self.assertTrue(self.details.exists())

    def test_recover_partial_pair_with_one_slot_remaining(self):
        self.photo.write_bytes(b'old')
        with patch.object(storage, 'state_usage', return_value=(0, 999)) as inventory:
            self.save()
        self.assertEqual(inventory.call_count, 2)
        self.assertEqual(self.photo.read_bytes(), b'png')
        self.assertTrue(self.details.is_file())

    def test_admission_cannot_bypass_deleted_account_or_file_reservation(self):
        with self.assertRaises(ValueError):
            with storage.write_guard('alice', files=0):
                self.fail()
        with storage.write_guard('alice'):
            pass
        with self.db:
            self.db.execute("INSERT INTO deleted_accounts VALUES ('alice',0)")
        with self.assertRaises(HTTPException) as ctx:
            self.save()
        self.assertEqual(ctx.exception.status_code, 401)
        self.assertFalse(self.photo.exists())

    def test_recheck_usage_after_callback_and_failed_reclaim(self):
        def add_file(db):
            self.photo.write_bytes(b'12345')

        with patch.dict(os.environ, GENSTICKER_USER_STORAGE_BYTES='6'):
            with self.assertRaises(HTTPException) as ctx:
                with storage.write_guard('alice', 2, before_reclaim=add_file):
                    self.fail()
            self.assertEqual(ctx.exception.status_code, 413)
            with patch('meme_generator.features.retention.reclaim') as reclaim:
                with self.assertRaises(HTTPException) as ctx:
                    with storage.write_guard('alice', 2):
                        self.fail()
                reclaim.assert_called_once()
                self.assertEqual(ctx.exception.status_code, 413)
