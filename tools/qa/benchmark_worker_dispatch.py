"""Isolated dispatch probes. No production data, media, network or server writes."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
from itertools import islice
import json
import os
from pathlib import Path
from statistics import median
import tempfile
import time


def catalog(db, worker):
    # Match the approximate row count and total spec/metadata sizes, not the
    # distribution of actual user choices. No synthetic spec is rendered.
    metadata = dict(min_images=1, max_images=1, default_texts=[], tags=['general'],
                    subject_types=['person'], note='m' * 2400)
    spec = json.dumps({'payload': 'x' * 696376})
    with db:
        for i in range(1010):
            key = f'fixture{i:04d}'
            db.execute("INSERT INTO templates(id,key,version,fingerprint,metadata,spec) VALUES(?,?,1,?,?,?)",
                       (key, key, key, json.dumps(metadata), spec if i < 80 else None))
    analysis = dict(expression='general', confidence=0, subject='person')
    samples = []
    for i in range(7):
        job = dict(id=f'job{i}', user_id='fixture')
        pair = {}
        for compact in ((False, True) if i % 2 else (True, False)):
            start, cpu = time.perf_counter(), time.process_time()
            choices = worker.candidates(job, analysis, summaries=compact)
            selected = list(islice(worker.render_candidates(db, choices, set()), 9))
            cpu_ms = (time.process_time() - cpu) * 1000
            elapsed = (time.perf_counter() - start) * 1000
            order = [row['key'] for row in choices]
            signature = hashlib.sha256(json.dumps([order, selected], sort_keys=True).encode()).hexdigest()
            if len(order) != 80 or len(selected) != 9:
                raise ValueError('Missing candidates')
            pair['lazy' if compact else 'all'] = dict(
                cpu_ms=round(cpu_ms, 3), elapsed_ms=round(elapsed, 3), signature=signature)
            del choices, selected
        if pair['lazy']['signature'] != pair['all']['signature']:
            raise ValueError('Candidate sequence or recipe changed')
        samples.append(pair)
    return samples


def enqueue(connect, key, delay):
    with closing(connect()) as writer:
        time.sleep(delay)
        with writer:
            writer.execute(
                "INSERT INTO jobs(id,user_id,idempotency,asset_id,day,status,created,updated) "
                "VALUES(?,?,?,?,?,'queued',1,1)", (key, 'fixture', key, 'photo', 'day'))
        return time.monotonic()


def dispatch(db, worker, connect):
    # Isolate the idle wait. Exclude studio and worker-state bookkeeping.
    rows = []
    with ThreadPoolExecutor(max_workers=1) as pool:
        for i, delay in enumerate((.05, .15, .25, .35, .45, .55, .65, .75, .85, .95)):
            pair = dict(delay=delay)
            for new in ((True, False) if i % 2 else (False, True)):
                name = 'check' if new else 'sleep'
                key = f'{name}{i}'
                future = pool.submit(enqueue, connect, key, delay)
                if new:
                    worker.wait_for_work(db)
                else:
                    time.sleep(1)
                committed = future.result(timeout=3)
                job = worker.claim()
                taken = time.monotonic()
                if not job or job['id'] != key:
                    raise ValueError('Wakeup failed')
                pair[name] = round(1000 * (taken - committed), 3)
                with db:
                    db.execute("UPDATE jobs SET status='completed' WHERE id=?", (key,))
            rows.append(pair)
    return rows


def main(report):
    with tempfile.TemporaryDirectory() as state:
        os.environ['GENSTICKER_STATE_DIR'] = state
        os.environ['GENSTICKER_BOOTSTRAP_SEEDS'] = '0'
        from meme_generator.features import studio, worker
        from meme_generator.features.store import connect
        with closing(studio.init()) as db:
            costs = catalog(db, worker)
            waits = dispatch(db, worker, connect)
    report.write_text(json.dumps(dict(ranking=costs, queue=waits), indent=2))
    print('Candidate CPU ms', [median(x[k]['cpu_ms'] for x in costs) for k in ('all','lazy')])
    print('Idle ms', [median(x[k] for x in waits) for k in ('sleep','check')])


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('report', type=Path)
    main(parser.parse_args().report)
