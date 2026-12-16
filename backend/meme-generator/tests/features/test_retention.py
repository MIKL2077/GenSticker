import hashlib
import json
import os
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from PIL import Image
from meme_generator import account
from meme_generator.features import storage, studio, recommend, worker
from meme_generator.features.store import connect, root


class RetentionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {'GENSTICKER_STATE_DIR':self.temp.name,'GENSTICKER_MIN_FREE_BYTES':'1'})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.addCleanup(self.temp.cleanup)
        db=account.connection()
        with db:db.executemany('INSERT INTO users(id,openid,name) VALUES(?,?,?)',[('alice','alice-openid','Alice'),('bob','bob-openid','Bob')])
        db.close()
        studio.init().close()
        self.sequence=0

    def identifier(self):
        self.sequence+=1
        return f'{self.sequence:032x}'

    def stamp(self, day):
        return datetime.fromisoformat(day+'T12:00:00').replace(tzinfo=ZoneInfo('Asia/Shanghai')).timestamp()

    def photo(self, owner='alice', *, created=None):
        identifier=self.identifier();directory=root()/'private'/owner;directory.mkdir(parents=True,exist_ok=True)
        path=directory/(identifier+'.png');path.write_bytes(b'p'*32)
        path.with_suffix('.subject.png').write_bytes(b's'*16);path.with_suffix('.analysis.json').write_bytes(b'{}')
        thumbs=root()/'history_thumbs';thumbs.mkdir(exist_ok=True);(thumbs/(identifier+'.jpg')).write_bytes(b't'*10)
        db=connect()
        with db:db.execute('INSERT INTO assets VALUES(?,?,?,?,?)',(identifier,owner,identifier,created if created is not None else self.stamp('2026-01-01'),str(path)))
        db.close()
        return identifier,path

    def rec(self, day='2026-01-01', *, owner='alice', count=500, status='completed', asset=None):
        asset_id,source=asset or self.photo(owner)
        identifier=self.identifier();directory=root()/'private'/owner/identifier;directory.mkdir(parents=True,exist_ok=True)
        path=directory/'0.jpg';path.write_bytes(b'r'*count)
        db=connect()
        with db:
            db.execute('INSERT INTO jobs(id,user_id,idempotency,asset_id,day,status,created,updated) VALUES(?,?,?,?,?,?,?,?)',(identifier,owner,identifier,asset_id,day,status,self.stamp(day),self.stamp(day)))
            db.execute('INSERT INTO results VALUES(?,?,?,?,?,?,?,?)',(identifier,0,'template',1,'fixture','[]',str(path),str(path)))
            db.execute('INSERT INTO quotas VALUES(?,?,?,?)',(identifier,owner,day,'consumed'))
            db.execute('INSERT INTO cost_ledger VALUES(?,?,?,?,?)',(identifier,'local',0,1,count))
            db.execute('INSERT INTO events VALUES(?,?,?,?,?,?)',(identifier,owner,identifier,'exposure','[]',time.time()))
            db.execute('INSERT INTO feedback_history VALUES(?,?,?,?,?,?)',(identifier,owner,time.time(),'[0]','[]','test'))
        db.close()
        return identifier,asset_id,source,path

    def manual(self, day='2026-01-01', *, count=500, status='completed', kind='manual', owner='alice'):
        identifier=self.identifier();db=studio.init()
        with db:db.execute('INSERT INTO studio_jobs(id,user_id,kind,idem,digest,payload,status,created,updated) VALUES(?,?,?,?,?,?,?,?,?)',(identifier,owner,kind,identifier,'digest','{}',status,self.stamp(day),self.stamp(day)))
        db.close()
        directory=root()/'studio_results';directory.mkdir(exist_ok=True);path=directory/identifier;path.write_bytes(b'm'*count)
        replays=root()/'studio_replays';replays.mkdir(exist_ok=True);replay=replays/(identifier+'.json');replay.write_text('{}')
        return identifier,path,replay

    def exists(self, table, identifier):
        db=connect()
        try:return db.execute(f'SELECT 1 FROM {table} WHERE id=?',(identifier,)).fetchone() is not None
        finally:db.close()

    def used(self):
        db=connect()
        try:return storage.user_usage('alice',db)[0]
        finally:db.close()

    def test_oldest_shanghai_day_is_one_batch_and_stops_before_next_day(self):
        old=self.rec(count=600);manual=self.manual(count=400);later=self.rec('2026-01-02',count=600);other=self.rec(owner='bob',count=1000)
        source=root()/'live_sources';source.mkdir();(source/'keep.media').write_bytes(b'video');(source/'keep.json').write_text(json.dumps({'user_id':'alice'}))
        template=root()/'template_assets';template.mkdir();(template/'keep.png').write_bytes(b'template')
        with patch.dict(os.environ,{'GENSTICKER_USER_STORAGE_BYTES':'1500'}):
            with storage.write_guard('alice',500):pass
        self.assertFalse(self.exists('jobs',old[0]));self.assertFalse(self.exists('studio_jobs',manual[0]))
        self.assertFalse(old[3].exists());self.assertFalse(old[2].exists());self.assertFalse(manual[1].exists());self.assertFalse(manual[2].exists())
        self.assertTrue(later[3].exists());self.assertTrue(other[3].exists());self.assertTrue((source/'keep.media').exists());self.assertTrue((template/'keep.png').exists())
        self.assertLessEqual(self.used()+500,1500)

    def test_day_boundary_uses_shanghai_not_utc(self):
        first=self.rec(count=600);same=self.manual(count=300);newer=self.rec('2026-01-02',count=600)
        db=connect()
        with db:
            db.execute('UPDATE jobs SET created=? WHERE id=?',(datetime.fromisoformat('2026-01-01T15:59:00+00:00').timestamp(),first[0]))
            db.execute('UPDATE studio_jobs SET created=? WHERE id=?',(datetime.fromisoformat('2026-01-01T14:00:00+00:00').timestamp(),same[0]))
            db.execute('UPDATE jobs SET created=? WHERE id=?',(datetime.fromisoformat('2026-01-01T16:01:00+00:00').timestamp(),newer[0]))
        db.close()
        with patch.dict(os.environ,{'GENSTICKER_USER_STORAGE_BYTES':'1500'}):
            with storage.write_guard('alice',500):pass
        self.assertFalse(first[3].exists());self.assertFalse(same[1].exists());self.assertTrue(newer[3].exists())

    def test_shared_assets_and_active_parent_and_explicit_input_are_protected(self):
        shared=self.photo();old=self.rec(asset=shared,count=400);remaining=self.rec('2026-01-02',asset=shared,count=400)
        parent=self.rec(count=400);active=self.rec('2026-01-03',status='running',count=100)
        db=connect()
        with db:db.execute('INSERT INTO job_variations VALUES(?,?,?,?)',(active[0],parent[0],'[]','[]'))
        db.close()
        with patch.dict(os.environ,{'GENSTICKER_USER_STORAGE_BYTES':'1500'}):
            with storage.write_guard('alice',300,protected_jobs={remaining[0]},protected_assets={shared[0]}):pass
        self.assertFalse(old[3].exists());self.assertTrue(shared[1].exists());self.assertTrue(remaining[3].exists());self.assertTrue(parent[3].exists());self.assertTrue(active[3].exists())

    def test_insufficient_reclaim_and_oversized_incoming_do_not_delete(self):
        old=self.rec(count=600);private=root()/'private'/'alice'/'unmanaged.bin';private.write_bytes(b'x'*2000)
        with patch.dict(os.environ,{'GENSTICKER_USER_STORAGE_BYTES':'1000'}):
            for incoming in (100,1001):
                with self.assertRaises(HTTPException):
                    with storage.write_guard('alice',incoming):pass
                self.assertTrue(old[3].exists());self.assertTrue(self.exists('jobs',old[0]))

    def test_daily_ingress_and_video_or_template_limits_fail_before_reclaim(self):
        old=self.rec(count=900)
        with patch.dict(os.environ,{'GENSTICKER_DAILY_UPLOAD_BYTES':'100'}):
            with storage.write_guard('alice',0,ingress=100):pass
            with patch.dict(os.environ,{'GENSTICKER_USER_STORAGE_BYTES':'1000'}):
                with self.assertRaises(HTTPException) as error:
                    with storage.write_guard('alice',200,ingress=1):pass
                self.assertEqual(error.exception.status_code,429);self.assertTrue(old[3].exists())
        media=root()/'live_sources';media.mkdir();(media/'source.json').write_text(json.dumps({'user_id':'alice'}))
        with patch.dict(os.environ,{'GENSTICKER_USER_STORAGE_BYTES':'1000','GENSTICKER_USER_MEDIA_LIMIT':'1'}):
            with self.assertRaises(HTTPException):
                with storage.write_guard('alice',200,media=True):pass
            self.assertTrue(old[3].exists())
        db=studio.init()
        with db:db.execute("INSERT INTO studio_templates VALUES('template','alice','keep','{}','{}','private',0,0,'')")
        db.close()
        with patch.dict(os.environ,{'GENSTICKER_USER_STORAGE_BYTES':'1000','GENSTICKER_USER_TEMPLATE_LIMIT':'1'}):
            with self.assertRaises(HTTPException):
                with storage.write_guard('alice',200,template=True):pass
            self.assertTrue(old[3].exists())

    def test_jobs_and_old_photos_reclaim_without_refunding_ledgers(self):
        old=self.rec(count=100);new=self.rec('2026-01-02',count=100)
        db=connect()
        with db:
            db.execute('CREATE TABLE generation_admissions(id TEXT PRIMARY KEY,user_id TEXT,created REAL)')
            db.execute('INSERT INTO generation_admissions VALUES(?,?,?)',(old[0],'alice',time.time()))
        db.close()
        with storage.write_guard('alice',0):pass
        db=connect()
        with db:
            db.execute('INSERT INTO photo_upload_admissions VALUES(?,?,?)',(old[1],'alice',time.time()))
        db.close()
        with patch.dict(os.environ,{'GENSTICKER_USER_JOB_LIMIT':'2','GENSTICKER_USER_PHOTO_LIMIT':'2'}):
            with storage.write_guard('alice',0,job=True,photo=True,ingress=1):pass
        self.assertFalse(self.exists('jobs',old[0]));self.assertTrue(self.exists('jobs',new[0]))
        db=connect()
        for table,column in [('quotas','job_id'),('generation_admissions','id'),('cost_ledger','job_id'),('events','job_id'),('feedback_history','job_id')]:
            self.assertIsNotNone(db.execute(f'SELECT 1 FROM {table} WHERE {column}=?',(old[0],)).fetchone())
        self.assertEqual(db.execute('SELECT status FROM quotas WHERE job_id=?',(old[0],)).fetchone()[0],'consumed')
        self.assertIsNotNone(db.execute('SELECT 1 FROM photo_upload_admissions WHERE id=?',(old[1],)).fetchone())
        self.assertEqual(db.execute('SELECT sum(bytes) FROM storage_ingress').fetchone()[0],1)
        db.close()

    def test_fresh_photo_and_failed_studio_cleanup_and_untrusted_path(self):
        fresh=self.photo(created=time.time());old=self.manual(status='failed',count=600)
        outside=Path(self.temp.name)/'outside.bin';outside.write_bytes(b'do not remove')
        bad=self.rec(count=600)
        db=connect()
        with db:db.execute('UPDATE results SET path=?,preview=? WHERE job_id=?',(str(outside),str(outside),bad[0]))
        db.close()
        with patch.dict(os.environ,{'GENSTICKER_USER_STORAGE_BYTES':'1000'}):
            with storage.write_guard('alice',300):pass
        self.assertTrue(fresh[1].exists());self.assertTrue(outside.exists());self.assertFalse(old[1].exists())

    def test_preflight_error_and_idempotent_job_do_not_reclaim(self):
        old=self.manual(count=700)
        with patch.dict(os.environ,{'GENSTICKER_USER_STORAGE_BYTES':'1000'}):
            def reject(db):raise HTTPException(429,'rate limited')
            with self.assertRaises(HTTPException):
                with storage.write_guard('alice',500,before_reclaim=reject):pass
            self.assertTrue(old[1].exists())
        payload={'template_key':'fixture','images':[]}
        digest=hashlib.sha256(json.dumps(payload,sort_keys=True).encode()).hexdigest()
        db=studio.init()
        with db:db.execute('UPDATE studio_jobs SET digest=?,payload=?,idem=? WHERE id=?',(digest,json.dumps(payload),'idempotent',old[0]))
        db.close()
        with patch.dict(os.environ,{'GENSTICKER_USER_STORAGE_BYTES':'600000','GENSTICKER_USER_JOB_LIMIT':'1'}):
            result=studio.enqueue('manual',payload,'idempotent',{'id':'alice'})
            self.assertEqual(result['id'],old[0]);self.assertTrue(old[1].exists())

    def test_maintenance_never_deletes_old_active_jobs(self):
        active=self.rec(status='running');manual=self.manual(status='queued')
        worker.maintenance();studio.cleanup()
        self.assertTrue(self.exists('jobs',active[0]));self.assertTrue(self.exists('studio_jobs',manual[0]));self.assertTrue(active[2].exists());self.assertTrue(active[3].exists());self.assertTrue(manual[1].exists())

    def test_invalid_parent_daily_quota_and_frequency_do_not_delete_history(self):
        asset=self.photo(created=time.time());old=self.rec(count=2*1024*1024,asset=asset)
        db=connect()
        with db:db.execute('INSERT INTO worker_state VALUES(1,?,1)',(time.time(),))
        db.close()
        with patch.dict(os.environ,{'GENSTICKER_USER_STORAGE_BYTES':str(6*1024*1024)}):
            with self.assertRaises(HTTPException) as error:
                recommend.create(recommend.CreateJob(previous_job_id='f'*32,idempotency_key='invalid-parent'),{'id':'alice'})
            self.assertEqual(error.exception.status_code,404);self.assertTrue(old[3].exists())
            db=connect()
            with db:db.execute('UPDATE quotas SET day=? WHERE job_id=?',(recommend.day(),old[0]))
            db.close()
            with patch.multiple(recommend,USER_LIMIT=1,GLOBAL_LIMIT=0):
                with self.assertRaises(HTTPException) as error:
                    recommend.create(recommend.CreateJob(asset_id=asset[0],idempotency_key='quota-full'),{'id':'alice'})
                self.assertEqual(error.exception.status_code,429);self.assertTrue(old[3].exists())
            db=connect()
            with db:
                for index in range(8):recommend.admit_generation(db,'alice',f'reserved-{index}',time.time())
            db.close()
            # The byte-count fixture is deliberately not a photo. It must fail
            # local decoding before the frequency check can be reached.
            with patch('meme_generator.features.content_safety._check') as provider:
                with self.assertRaises(HTTPException) as error:
                    recommend.create(recommend.CreateJob(asset_id=asset[0],idempotency_key='invalid-photo'),{'id':'alice'})
                self.assertEqual(error.exception.status_code, 422)
                self.assertTrue(old[3].exists())
                provider.assert_not_called()
                Image.new('RGB', (32, 32), 'green').save(asset[1])
                with self.assertRaises(HTTPException) as error:
                    recommend.create(recommend.CreateJob(asset_id=asset[0],idempotency_key='rate-full'),{'id':'alice'})
                provider.assert_not_called()
            self.assertEqual(error.exception.status_code, 429)
            self.assertTrue(old[3].exists())

    def test_photo_bound_preserves_fresh_sources_and_old_shared_source(self):
        fresh=self.photo(created=time.time());old=self.photo()
        with patch.dict(os.environ,{'GENSTICKER_USER_PHOTO_LIMIT':'2'}):
            with storage.write_guard('alice',0,photo=True):pass
        self.assertTrue(fresh[1].exists());self.assertFalse(old[1].exists())
        with patch.dict(os.environ,{'GENSTICKER_USER_PHOTO_LIMIT':'1'}):
            with self.assertRaises(HTTPException):
                with storage.write_guard('alice',0,photo=True):pass
        self.assertTrue(fresh[1].exists())

    def test_expiry_keeps_24h_original_and_7day_thumbnail_rules(self):
        old_source=self.photo(created=time.time()-86401)
        job=self.rec(datetime.now(ZoneInfo('Asia/Shanghai')).date().isoformat(),asset=old_source)
        metadata=self.manual(kind='template',status='needs_manual')
        db=studio.init()
        with db:db.execute("INSERT INTO studio_templates VALUES('keep-template','alice','keep','{}','{}','private',0,0,'')")
        db.close()
        worker.maintenance();studio.cleanup()
        self.assertFalse(old_source[1].exists());self.assertFalse(self.exists('assets',old_source[0]))
        self.assertTrue(self.exists('jobs',job[0]));self.assertTrue((root()/'history_thumbs'/(old_source[0]+'.jpg')).exists())
        self.assertFalse(self.exists('studio_jobs',metadata[0]));self.assertTrue(self.exists('studio_templates','keep-template'))

    def test_last_reference_cleans_thumbnail_even_after_asset_row_expired(self):
        shared=self.photo();first=self.rec(asset=shared);second=self.rec('2026-01-02',asset=shared)
        db=connect()
        with db:db.execute('DELETE FROM assets WHERE id=?',(shared[0],))
        db.close()
        thumb=root()/'history_thumbs'/(shared[0]+'.jpg')
        recommend.delete(first[0],{'id':'alice'});self.assertTrue(thumb.exists())
        recommend.delete(second[0],{'id':'alice'});self.assertFalse(thumb.exists())

    def test_no_pressure_avoids_global_retention_reference_scan(self):
        with patch('meme_generator.features.retention.snapshot',side_effect=AssertionError('unneeded global scan')):
            with storage.write_guard('alice',1):pass

    def test_expiry_preserves_any_other_accounts_surviving_path_reference(self):
        from meme_generator.features.retention import expire
        source=self.photo(created=time.time()-86401)
        today=datetime.now(ZoneInfo('Asia/Shanghai')).date().isoformat()
        self.rec(today,asset=source)
        other=self.rec(today,owner='bob')
        db=connect()
        with db:
            db.execute('UPDATE assets SET path=?,created=? WHERE id=?',(str(source[1].with_suffix('.subject.png')),time.time(),other[1]))
            db.execute('UPDATE results SET path=?,preview=? WHERE job_id=?',(str(source[1].with_suffix('.analysis.json')),str(source[1].with_suffix('.analysis.json')),other[0]))
        with storage.exclusive():expire(db,'alice',time.time())
        db.close()
        self.assertFalse(source[1].exists());self.assertTrue(source[1].with_suffix('.subject.png').exists());self.assertTrue(source[1].with_suffix('.analysis.json').exists())

    def test_unbilled_expired_thumbnail_cannot_make_insufficient_plan_look_safe(self):
        job=self.rec(count=20)
        db=connect()
        with db:db.execute('DELETE FROM assets WHERE id=?',(job[1],))
        db.close()
        (root()/'history_thumbs'/(job[1]+'.jpg')).write_bytes(b't'*200)
        with patch.dict(os.environ,{'GENSTICKER_USER_STORAGE_BYTES':'100'}):
            with self.assertRaises(HTTPException):
                with storage.write_guard('alice',80):pass
        self.assertTrue(self.exists('jobs',job[0]));self.assertTrue(job[3].exists())

    def test_unvalidated_auxiliary_request_can_disable_reclamation(self):
        old=self.rec(count=600)
        with patch.dict(os.environ,{'GENSTICKER_USER_STORAGE_BYTES':'1000'}):
            with self.assertRaises(HTTPException):
                with storage.write_guard('alice',500,auto_reclaim=False):pass
        self.assertTrue(old[3].exists())

    def test_photo_upload_frequency_ledger_expires_after_one_hour(self):
        with storage.write_guard('alice',0):pass
        db=connect()
        with db:
            db.execute('INSERT INTO photo_upload_admissions VALUES(?,?,?)',('old','alice',time.time()-3601))
            db.execute('INSERT INTO photo_upload_admissions VALUES(?,?,?)',('recent','alice',time.time()))
        db.close()
        worker.maintenance()
        db=connect()
        self.assertIsNone(db.execute("SELECT 1 FROM photo_upload_admissions WHERE id='old'").fetchone())
        self.assertIsNotNone(db.execute("SELECT 1 FROM photo_upload_admissions WHERE id='recent'").fetchone())
        db.close()

    def test_sixty_five_rerolls_reclaim_ancestors_without_pinning_entire_chain(self):
        for active_last in (False,True):
            with self.subTest(active_last=active_last):
                # Reuse one source as real rerolls do, and preserve the complete
                # exclusion snapshot independently from all ancestor job rows.
                source=self.photo(created=time.time())
                chain=[]
                for index in range(65):
                    item=self.rec(count=30,asset=source,status='running' if active_last and index==64 else 'completed')
                    chain.append(item)
                    if index:
                        db=connect()
                        with db:db.execute('INSERT INTO job_variations VALUES(?,?,?,?)',(item[0],chain[index-1][0],json.dumps([f'template-{i}' for i in range(index)]),json.dumps([f'template-{index-1}'])))
                        db.close()
                last=chain[-1];direct_parent=chain[-2]
                db=connect();expected=tuple(db.execute('SELECT excluded_keys,previous_keys FROM job_variations WHERE job_id=?',(last[0],)).fetchone());db.close()
                protected={direct_parent[0]} if active_last else {last[0]}
                with patch.dict(os.environ,{'GENSTICKER_USER_JOB_LIMIT':'65','GENSTICKER_USER_STORAGE_BYTES':'1500'}):
                    with storage.write_guard('alice',200,job=True,protected_jobs=protected,protected_assets={source[0]}):pass
                self.assertFalse(self.exists('jobs',chain[0][0]));self.assertFalse(chain[0][3].exists())
                self.assertTrue(self.exists('jobs',last[0]));self.assertTrue(last[3].exists());self.assertTrue(source[1].exists())
                if active_last:self.assertTrue(self.exists('jobs',direct_parent[0]))
                db=connect()
                actual=tuple(db.execute('SELECT excluded_keys,previous_keys FROM job_variations WHERE job_id=?',(last[0],)).fetchone())
                count=db.execute("SELECT count(*) FROM jobs WHERE user_id='alice'").fetchone()[0]
                db.close()
                self.assertEqual(actual,expected);self.assertLess(count,65);self.assertLessEqual(self.used()+200,1500)


if __name__=='__main__':unittest.main()
