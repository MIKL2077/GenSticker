"""Benchmark approved templates in an isolated directory, never against a live database."""
import argparse
import base64
from collections import Counter
from contextlib import ExitStack, contextmanager, nullcontext
import cProfile
import hashlib
import io
import json
import os
from pathlib import Path
import pstats
import statistics
import tempfile
import time
from unittest.mock import patch

from PIL import Image


def unpack(directory, assets):
    for path in sorted(directory.glob('*tenor-approved*.json')):
        batch = json.loads(path.read_text())
        if batch['format'] != 'gensticker-reviewed-face-v1':
            raise ValueError(path.name)
        for digest, encoded in batch['assets'].items():
            content = base64.b64decode(encoded, validate=True)
            if hashlib.sha256(content).hexdigest() != digest:
                raise ValueError('Invalid test asset')
            suffix = '.gif' if content.startswith(b'GIF') else '.png'
            (assets / (digest + suffix)).write_bytes(content)
        yield from batch['templates']


@contextmanager
def stage_costs():
    """Exclusive process CPU time for this single-threaded offline benchmark."""
    from meme_generator.features import animation, expression_driver, expression_runtime, frame_render
    from meme_generator.features.declarative import TemplateSpec

    totals = Counter()
    active = ['other']

    def timed(name, fn):
        def measure(*args, **kwargs):
            parent = active[-1]
            active.append(name)
            start = time.process_time_ns()
            try:
                return fn(*args, **kwargs)
            finally:
                elapsed = time.process_time_ns() - start
                totals[parent] -= elapsed
                totals[name] += elapsed
                active.pop()
        return measure

    with ExitStack() as stack:
        for module, method, name in (
            (expression_runtime, 'prepare', 'portrait'),
            (TemplateSpec, 'model_validate', 'validate'),
            (expression_driver, 'render_frame', 'drive'),
            (expression_driver, 'predict', 'predict'),
            (expression_driver, 'paste', 'blend'),
            (frame_render, 'encode_timeline', 'encode_other'),
            (animation, 'shared_palette', 'palette'),
            (frame_render, '_encode_gif', 'gif'),
        ):
            stack.enter_context(patch.object(module, method, timed(name, getattr(module, method))))
        start = time.process_time_ns()
        yield totals
        totals['other'] += time.process_time_ns() - start


def benchmark(args, state):
    models = Path(os.environ['GENSTICKER_STATE_DIR']) / 'features/models'
    os.environ['GENSTICKER_STATE_DIR'] = str(state)
    assets = state / 'features/template_assets'
    assets.mkdir(parents=True)
    (state / 'features/models').symlink_to(models.resolve(), target_is_directory=True)
    from meme_generator.features import animation, expression_driver, expression_runtime
    from meme_generator.features.declarative import render

    rows = list(unpack(args.batches, assets))
    if not rows or not expression_runtime.warmup() or not expression_driver.warmup():
        raise RuntimeError('Missing template batches or local models')
    args.output.mkdir(mode=0o700, exist_ok=True)
    samples = sorted(args.inputs.glob('*.png'))
    if not samples:
        raise ValueError('No PNG fixtures')
    records = []
    profiler = cProfile.Profile()
    for index in args.cases or range(len(rows)):
        item = rows[index]
        spec = item['spec']
        expected = [frame['duration_ms'] for frame in spec['frames']]
        regions = sum(bool(layer.get('expression')) for frame in spec['frames'] for layer in frame['layers'])
        rigs = [layer['expression'] for frame in spec['frames'] for layer in frame['layers']
                if layer.get('expression')]
        animal = bool(rigs) and all(r.get('driver') and r.get('domain') == 'animal' for r in rigs)
        animal = animal and hasattr(expression_runtime, 'cutout_matte')
        for sample in samples:
            with Image.open(sample) as image:
                source = image.convert('RGBA')
            for iteration in range(args.repeat):
                cache = {'worker_preview': True} if args.audit_preview else {}
                if args.profile:
                    profiler.enable()
                with stage_costs() if args.stage_cpu else nullcontext() as costs:
                    start = time.perf_counter()
                    options = {'animal_driver': True} if animal else {}
                    portrait = expression_runtime.prepared_portrait(source, 0, cache, **options)
                    prepared = time.perf_counter()
                    output = render(spec, [source], item['metadata'].get('default_texts', []),
                                    _fusion_inputs=cache)
                    raw = output.getvalue()
                    end = time.perf_counter()
                if args.profile:
                    profiler.disable()
                metrics = cache['expression_stats']
                if len(metrics) != regions or not all(entry['applied'] for entry in metrics):
                    raise AssertionError('Missing expression or driver fallback')
                with Image.open(io.BytesIO(raw)) as result:
                    durations = []
                    for frame in range(result.n_frames):
                        result.seek(frame)
                        durations.append(result.info['duration'])
                    if (result.size != (spec['width'], spec['height']) or durations != expected
                            or result.info.get('loop') != 0):
                        raise AssertionError((index, sample.name, durations, expected))
                name = f'{index:02d}-{sample.stem}'
                if iteration == 0 and not args.hash_only:
                    (args.output / (name + '.gif')).write_bytes(raw)
                record = dict(case=name, driver=metrics[0]['driver'], frames=len(expected),
                              cutout=bool(portrait and portrait.get('cutout')),
                              smile_frames=sum(bool(entry.get('smile_local')) for entry in metrics),
                              jaw_frames=sum(bool(entry.get('jaw_recovered')) for entry in metrics),
                              states=sum(entry['driver_state_generated'] for entry in metrics),
                              predictions=sum(isinstance(key, tuple) and key[0] == 'expression-prediction'
                                              for key in cache),
                              prepare_ms=round((prepared - start) * 1000, 2),
                              total_ms=round((end - start) * 1000, 2), size=len(raw),
                              sha256=hashlib.sha256(raw).hexdigest())
                if costs is not None:
                    record['stage_cpu_ms'] = {key: round(ns / 1e6, 3) for key, ns in costs.items()}
                if args.audit_preview:
                    started = time.perf_counter()
                    extension, original, preview = animation.encode_result(output)
                    record['preview_ms'] = round((time.perf_counter() - started) * 1000, 2)
                    record['preview_sha256'] = hashlib.sha256(preview).hexdigest()
                    if extension != 'gif' or original != raw:
                        raise AssertionError('Preview changed the original GIF')
                    with Image.open(io.BytesIO(preview)) as result:
                        times = []
                        for frame in range(result.n_frames):
                            result.seek(frame)
                            times.append(result.info['duration'])
                        if (max(result.size) > 192 or sum(times) != sum(expected)
                                or result.info.get('loop') != 0):
                            raise AssertionError((name, 'preview', times, expected))
                        record['preview_durations'] = times
                records.append(record)
                print(json.dumps(record), flush=True)
    if args.profile:
        pstats.Stats(profiler).strip_dirs().sort_stats('cumulative').print_stats(35)
    print('Median ms:', statistics.median(row['total_ms'] for row in records))
    (args.output / 'results.json').write_text(json.dumps(records, indent=2))
    expression_runtime.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('batches', type=Path)
    parser.add_argument('inputs', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--repeat', type=int, default=1)
    parser.add_argument('--cases', type=int, nargs='+')
    parser.add_argument('--profile', action='store_true')
    parser.add_argument('--stage-cpu', action='store_true', help='Measure exclusive CPU time by render stage')
    parser.add_argument('--audit-preview', action='store_true', help='Time and hash worker preview separately')
    parser.add_argument('--hash-only', action='store_true', help='Do not write any generated GIFs to disk')
    with tempfile.TemporaryDirectory() as folder:
        benchmark(parser.parse_args(), Path(folder))
