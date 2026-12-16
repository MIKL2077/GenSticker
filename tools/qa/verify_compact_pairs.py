"""Compare each newly compacted frame against normal layers before GIF quantization.

Only template indices, counts and CPU costs leave this isolated developer test.
"""
import argparse
from collections import Counter
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from unittest.mock import patch

from PIL import Image

from benchmark_fusion import unpack
from meme_generator.features import declarative, expression_runtime as runtime


def compare(row, image, source):
    spec = declarative.TemplateSpec.model_validate(row['spec'])
    texts = row['metadata'].get('default_texts', [])
    counters = Counter()
    render_pair = runtime.render_pair

    def paired(base, frame, images, cache, **options):
        multiple = len(frame.layers) == 4
        if not multiple and options.get('reference') is None:
            return render_pair(base, frame, images, cache, **options)
        static = spec.model_copy(update={'frames': [], 'layers': frame.layers, 'background_prepared': True})

        def generic():
            with runtime.placed_layers():
                return declarative._render_static(
                    static, images, texts, preview=False, _transparent=True, _base=base, _reference=base,
                    face_blend='replace', _fusion_inputs=control, _return_image=True).convert('RGB')

        results = {}
        functions = [('compact', lambda: render_pair(base, frame, images, cache, **options)),
                     ('generic', generic)]
        if counters['frames'] % 2:
            functions.reverse()
        for name, fn in functions:
            start = time.process_time_ns()
            results[name] = fn()
            counters[name+'_cpu_ns'] += time.process_time_ns() - start
        actual, expected = results['compact'], results['generic']
        if actual is None or actual.size != expected.size or actual.tobytes() != expected.tobytes():
            raise AssertionError(f'Pixel mismatch in frame {frame.source_index}')
        counters['frames'] += 1
        counters['double' if multiple else 'reference'] += 1
        return actual

    control = {('animal-portrait', 0): source}
    trial = {('animal-portrait', 0): source}
    with patch.object(runtime, 'render_pair', paired):
        declarative.render(row['spec'], [image], texts, _fusion_inputs=trial)
    if not counters['frames']:
        raise AssertionError('No compact pairs tested')
    return counters


def run(args, state):
    models = Path(os.environ['GENSTICKER_STATE_DIR']) / 'features/models'
    os.environ['GENSTICKER_STATE_DIR'] = str(state)
    assets = state / 'features/template_assets'
    assets.mkdir(parents=True)
    (state / 'features/models').symlink_to(models.resolve(), target_is_directory=True)
    fixtures = list(unpack(args.main, assets))
    extra = list(unpack(args.extra, assets))
    cases = [('main-07', fixtures[7]), ('main-10', fixtures[10]), ('extra-20', extra[20])]
    result = {}
    for path in sorted(args.inputs.glob('*.png')):
        with Image.open(path) as photo:
            image = photo.convert('RGBA')
        source = runtime.prepare(image, animal_driver=True)
        if not source:
            raise ValueError('Missing sample face')
        for name, item in cases:
            result[name + '-' + path.stem] = compare(item, image, source)
    if not result:
        raise ValueError('No test inputs')
    args.report.write_text(json.dumps(result, indent=2))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for field in ('main', 'extra', 'inputs', 'report'):
        parser.add_argument(field, type=Path)
    with TemporaryDirectory() as folder:
        try:
            run(parser.parse_args(), Path(folder))
        finally:
            runtime.close()
