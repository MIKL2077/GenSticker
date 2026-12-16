"""Queue wakeups, selection order and lazy spec loading for the nine-result worker."""
import json
import os
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from meme_generator.features import recommendation, studio, vision, worker
from meme_generator.features.store import connect


class DispatchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        env = patch.dict(os.environ, GENSTICKER_STATE_DIR=temp.name)
        env.start()
        self.addCleanup(env.stop)
        self.db = studio.init()
        self.addCleanup(self.db.close)

    def test_idle_wait_releases_writer_and_ignores_non_queue_updates(self):
        writer = connect()
        self.addCleanup(writer.close)
        pauses = []

        def enqueue(seconds):
            pauses.append(seconds)
            self.assertEqual(seconds, .08)
            with writer:
                if len(pauses) == 1:
                    writer.execute("INSERT INTO feature_settings VALUES ('unrelated', 'new')")
                elif len(pauses) == 2:
                    writer.execute(
                        "INSERT INTO jobs(id,user_id,idempotency,asset_id,day,status,created,updated) "
                        "VALUES('next','user','token','photo','day','queued',1,1)")
                else:
                    self.fail('Worker did not wake on a committed job')

        with patch.object(worker.time, 'sleep', side_effect=enqueue):
            self.assertIsNone(worker.claim(wait_if_idle=True))
        self.assertEqual(len(pauses), 2)
        self.assertEqual(worker.claim()['id'], 'next')
        self.assertIsNone(worker.claim())

    def test_studio_work_is_visible_before_first_sleep(self):
        with self.db:
            self.db.execute(
                "INSERT INTO studio_jobs(id,user_id,kind,idem,digest,payload,status,created,updated) "
                "VALUES('s','user','manual','request','hash','{}','queued',1,1)")
        with patch.object(worker.time, 'sleep', side_effect=AssertionError('missed studio job')):
            self.assertIsNone(worker.claim(wait_if_idle=True))

    def test_idle_timeout_does_not_rescan_when_database_is_quiet(self):
        statements = []
        self.db.set_trace_callback(statements.append)
        with patch.object(worker.time, 'monotonic', side_effect=[0, 0, .95, 1.01]), \
                patch.object(worker.time, 'sleep') as delay:
            worker.wait_for_work(self.db)
        self.assertEqual(delay.call_count, 2)
        self.assertAlmostEqual(delay.call_args.args[0], .05)
        self.assertEqual(sum('SELECT EXISTS' in stmt for stmt in statements), 1)
        self.assertFalse(self.db.in_transaction)

    def populate(self):
        with self.db:
            for index in range(21):
                item = dict(min_images=1, max_images=1, max_texts=0, tags=['general'],
                            subject_types=['object'] if index == 18 else ['person'])
                spec = [None, ''][index-19] if index >= 19 else json.dumps({'id': index})
                self.db.execute("INSERT INTO templates(id,key,version,fingerprint,metadata,spec) "
                                "VALUES(?,?,1,?,?,?)", (str(index), f'fixture{index}', f'h{index}',
                                                       json.dumps(item), spec))
        job = {'user_id': 'test', 'id': 'request'}
        analysis = {'subject': 'person', 'expression': 'general', 'confidence': .6}
        with patch.object(recommendation, 'bundled_policy', return_value={'keys': ['fixture19']}):
            complete = worker.candidates(job, analysis)
            summaries = worker.candidates(job, analysis, summaries=True)
        self.assertEqual([r['key'] for r in complete], [r['key'] for r in summaries])
        self.assertEqual(len(complete), 19)
        self.assertTrue(all('spec' not in r for r in summaries))
        return complete, summaries

    def test_lazy_selection_reads_only_the_assigned_specs(self):
        complete, summaries = self.populate()
        statements = []
        self.db.set_trace_callback(statements.append)
        remaining = worker.render_candidates(self.db, summaries, {complete[0]['key']})
        batch = [next(remaining) for _ in range(9)]
        self.assertEqual(batch, complete[1:10])
        self.assertEqual(len(statements), 9)
        self.assertEqual(next(remaining), complete[10])

    def test_changed_and_archived_templates_are_skipped_without_losing_backups(self):
        complete, summaries = self.populate()
        with self.db:
            self.db.execute("UPDATE templates SET version=2 WHERE key=?", (complete[0]['key'],))
            self.db.execute("UPDATE templates SET status='archived' WHERE key=?", (complete[1]['key'],))
            self.db.execute("UPDATE templates SET fingerprint='other' WHERE key=?", (complete[2]['key'],))
        self.assertEqual(list(worker.render_candidates(self.db, summaries, set())), complete[3:])

    def test_vision_sessions_use_one_thread_and_disable_spinning(self):
        entries = {}
        options = SimpleNamespace(add_session_config_entry=entries.__setitem__)
        result = vision._cpu_options(SimpleNamespace(SessionOptions=lambda: options))
        self.assertEqual((result.intra_op_num_threads, result.inter_op_num_threads), (1, 1))
        self.assertEqual(entries, {'session.intra_op.allow_spinning': '0',
                                   'session.inter_op.allow_spinning': '0'})
