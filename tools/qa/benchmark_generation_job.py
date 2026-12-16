"""Run the production nine-result worker in a temporary, offline fixture catalog."""
import argparse
from contextlib import ExitStack, contextmanager
import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile
import time
from unittest.mock import patch

from PIL import Image, ImageSequence

from benchmark_fusion import unpack


def inspect_gif(path):
    with Image.open(path) as image:
        durations = [frame.info['duration'] for frame in ImageSequence.Iterator(image)]
        return dict(size=image.size, loop=image.info.get('loop'), durations=durations,
                    bytes=path.stat().st_size, sha256=hashlib.sha256(path.read_bytes()).hexdigest())


def timed(function, observations):
    def measure(*args, **kwargs):
        start = time.perf_counter()
        try:
            return function(*args, **kwargs)
        finally:
            observations.append(round((time.perf_counter() - start) * 1000, 2))
    return measure


def run_sample(worker, sample, db, items, directory, job_id, keep_media):
    from meme_generator.features import animation, expression_runtime, storage
    from meme_generator.features.store import root

    owner = 'fixture-' + job_id
    photo = root() / 'private' / owner / (job_id + '.selected.png')
    photo.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(sample, photo)
    stamp = time.time()
    with db:
        db.execute('INSERT INTO assets VALUES(?,?,?,?,?)', (job_id, owner, job_id, stamp, str(photo)))
        db.execute('INSERT INTO jobs(id,user_id,idempotency,asset_id,day,status,created,updated) '
                   'VALUES(?,?,?,?,?,?,?,?)', (job_id, owner, job_id, job_id, '2026-12-15', 'queued', stamp, stamp))
        db.execute('INSERT INTO quotas VALUES(?,?,?,?)', (job_id, owner, '2026-12-15', 'reserved'))

    observations = {}
    completed = []
    original_save = animation.save_result_files

    def save(*args, **kwargs):
        saved = original_save(*args, **kwargs)
        completed.append(time.perf_counter())
        return saved

    with ExitStack() as stack:
        stack.enter_context(patch.object(animation, 'save_result_files', save))
        for module, name in ((worker, 'process'), (worker, 'render'), (expression_runtime, 'prepare'),
                             (animation, 'gif_frames'), (animation, 'save_gif'), (storage, 'state_usage')):
            observations[name] = []
            stack.enter_context(patch.object(module, name, timed(getattr(module, name), observations[name])))
        started = time.perf_counter()
        cpu = time.process_time()
        job = worker.claim()
        if not job or job['id'] != job_id:
            raise RuntimeError('Wrong job claimed')
        worker.run_job(job)
        cpu_ms = (time.process_time() - cpu) * 1000
        elapsed = (time.perf_counter() - started) * 1000

    status = db.execute('SELECT status FROM jobs WHERE id=?', (job_id,)).fetchone()[0]
    quota = db.execute('SELECT status FROM quotas WHERE job_id=?', (job_id,)).fetchone()[0]
    rows = list(db.execute('SELECT * FROM results WHERE job_id=? ORDER BY slot', (job_id,)))
    if status != 'completed' or quota != 'consumed' or len(rows) != 9:
        raise AssertionError((sample.name, status, quota, len(rows), observations))
    results = []
    for row in rows:
        spec = items[row['key']]['spec']
        full, preview = (inspect_gif(Path(row[field])) for field in ('path', 'preview'))
        expected = [frame['duration_ms'] for frame in spec['frames']]
        if full['size'] != (spec['width'], spec['height']) or max(preview['size']) > 192:
            raise AssertionError('Unexpected dimensions')
        if any(info['loop'] != 0 or info['durations'] != expected for info in (full, preview)):
            raise AssertionError((row['key'], expected, full, preview))
        if keep_media:
            media = directory / job_id
            media.mkdir(mode=0o700, exist_ok=True)
            for name in ('path', 'preview'):
                shutil.copyfile(row[name], media / Path(row[name]).name)
        results.append(dict(slot=row['slot'], key=row['key'], full=full, preview=preview))
    report = dict(sample=sample.stem, job=job_id, first_saved_ms=round((min(completed) - started) * 1000, 2),
                  elapsed_ms=round(elapsed, 2), cpu_ms=round(cpu_ms, 2), intervals_ms=observations, results=results)
    (directory / (job_id + '.json')).write_text(json.dumps(report, indent=2))
    print(sample.stem, job_id, report['first_saved_ms'], report['elapsed_ms'], report['cpu_ms'],
          {key: (len(values), round(sum(values))) for key, values in observations.items()}, flush=True)


@contextmanager
def synthetic_history(root, job_id, count):
    """Populate only unreferenced private files in the disposable test state.

    Keep them out of exposure history so every variant selects the same slots.
    Create and discard the files outside the timed region.
    """
    if not count:
        yield
        return
    owner = root / 'private' / ('fixture-' + job_id)
    owner.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=owner) as folder:
        for i in range(count):
            batch = Path(folder) / str(i)
            batch.mkdir()
            for slot in range(9):
                (batch / f'{slot}.gif').write_bytes(b'example')
                (batch / f'{slot}-preview.gif').write_bytes(b'thumb')
        yield


def benchmark(args, state):
    models = Path(os.environ['GENSTICKER_STATE_DIR']) / 'features/models'
    os.environ['GENSTICKER_STATE_DIR'] = str(state)
    os.environ['GENSTICKER_BOOTSTRAP_SEEDS'] = '0'
    assets = state / 'features/template_assets'
    assets.mkdir(parents=True)
    (state / 'features/models').symlink_to(models.resolve(), target_is_directory=True)
    from meme_generator.features import expression_driver, expression_runtime, studio, worker

    fixtures = list(unpack(args.batches, assets))
    items = {fixtures[index]['key']: fixtures[index] for index in (0, 1, 2, 3, 4, 5, 6, 9, 10)}
    samples = sorted(args.inputs.glob('*.png'))
    if not samples or not worker.warmup() or not expression_runtime.warmup() or not expression_driver.warmup():
        raise RuntimeError('Missing fixtures or model')
    args.output.mkdir(mode=0o700, exist_ok=True)
    db = studio.init()
    try:
        with db:
            for index, (key, item) in enumerate(items.items()):
                db.execute('INSERT INTO templates(id,key,version,fingerprint,metadata,spec) VALUES(?,?,?,?,?,?)',
                           (str(index), key, item['version'], key, json.dumps(item['metadata']), json.dumps(item['spec'])))
        worker.refresh()
        for iteration in range(args.repeat):
            for sample in samples:
                job_id = hashlib.sha256(f'{sample.stem}-{iteration}'.encode()).hexdigest()[:32]
                with synthetic_history(state / 'features', job_id, args.history):
                    run_sample(worker, sample, db, items, args.output, job_id, args.keep_media)
    finally:
        db.close()
        expression_runtime.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('batches', type=Path)
    parser.add_argument('inputs', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--repeat', type=int, default=1)
    parser.add_argument('--history', type=int, choices=range(201), metavar='0..200', default=0)
    parser.add_argument('--keep-media', action='store_true')
    with tempfile.TemporaryDirectory() as folder:
        benchmark(parser.parse_args(), Path(folder))
