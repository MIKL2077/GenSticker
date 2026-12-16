"""Measure write admission against synthetic files in a disposable state directory."""
import argparse
import json
import os
from pathlib import Path
from statistics import median
import tempfile
import time


def populate(root, count):
    owner = root / 'private' / 'fixture'
    assets = root / 'template_assets'
    assets.mkdir()
    for i in range(6000):
        (assets / f'{i:064x}.png').write_bytes(b'abc')
    for i in range(count):
        job = owner / str(i)
        job.mkdir(parents=True)
        for k in range(9):
            (job / f'{k}.gif').write_bytes(b'example')
            (job / f'{k}-preview.gif').write_bytes(b'thumb')
    return owner


def sample(storage, owner, jobs):
    db = storage.connect()
    try:
        before = storage.user_usage('fixture', db)
        if before != (108 * jobs, 0):
            raise ValueError(before)
        rows = []
        for i in range(12):
            wall = time.perf_counter_ns()
            cpu = time.process_time_ns()
            with storage.write_guard('fixture', 256):
                pass
            elapsed = time.process_time_ns() - cpu
            total = time.perf_counter_ns() - wall
            rows.append([round(elapsed / 1e6, 3), round(total / 1e6, 3)])
        if storage.user_usage('fixture', db) != before:
            raise ValueError('Unexpected change in user files')
    finally:
        db.close()
    return dict(jobs=jobs, files=sum(1 for p in owner.rglob('*') if p.is_file()),
                cpu_ms=median(r[0] for r in rows[1:]), wall_ms=median(r[1] for r in rows[1:]), runs=rows)


def main(report):
    results = []
    for count in (1, 100, 200):
        with tempfile.TemporaryDirectory() as state:
            os.environ['GENSTICKER_STATE_DIR'] = state
            os.environ['GENSTICKER_BOOTSTRAP_SEEDS'] = '0'
            from meme_generator.features import storage
            directory = populate(storage.root(), count)
            row = sample(storage, directory, count)
            results.append(row)
            print(count, row['cpu_ms'], row['wall_ms'], flush=True)
    report.write_text(json.dumps(results, indent=2))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('report', type=Path)
    main(parser.parse_args().report)
