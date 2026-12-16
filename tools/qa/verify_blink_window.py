"""Test a fixed renderer against its uncalibrated blink on in-memory input variants."""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from PIL import Image, ImageEnhance, ImageOps

from benchmark_fusion import unpack
from compare_blink_motion import measure
from meme_generator.features import driver_timing, expression_driver as driver, expression_runtime
from meme_generator.features.declarative import TemplateSpec, render


def variants(photo):
    # Treat all variants as correlated checks of the same source.
    yield 'source', photo
    yield 'mirror', ImageOps.mirror(photo)
    yield 'smaller', ImageOps.contain(photo, (384, 384), Image.Resampling.LANCZOS)
    yield 'dim', ImageEnhance.Brightness(photo).enhance(.78)


def compare(image, item, spec):
    source = expression_runtime.prepare(image, animal_driver=True)
    if source is None:
        return {'detected': False}
    original = driver.geometry_pose

    def open_eyes(portrait, values, animal):
        values = values.copy()
        values[16] = 0
        return original(portrait, values, animal)

    def encode():
        cache = {('animal-portrait', 0): source}
        data = render(item['spec'], [image], item['metadata'].get('default_texts', []),
                      _fusion_inputs=cache).getvalue()
        stats = cache['expression_stats']
        if len(stats) != len(spec.frames) or not all(s['applied'] for s in stats):
            raise AssertionError('Driver fallback')
        return data

    with patch.object(driver_timing, 'BLINK', None):
        baseline = encode()
        with patch.object(driver, 'geometry_pose', open_eyes):
            neutral = encode()
    candidate = encode()
    return dict(detected=True, old=sha256(baseline).hexdigest(), new=sha256(candidate).hexdigest(),
                motion=measure(baseline, neutral, candidate, spec))


def main(args, state):
    models = Path(os.environ['GENSTICKER_STATE_DIR']) / 'features/models'
    os.environ['GENSTICKER_STATE_DIR'] = str(state)
    assets = state / 'features/template_assets'
    assets.mkdir(parents=True)
    (state / 'features/models').symlink_to(models.resolve(), target_is_directory=True)
    item = list(unpack(args.batches, assets))[args.index]
    spec = TemplateSpec.model_validate(item['spec'])
    rigs = [layer.expression for frame in spec.frames for layer in frame.layers if layer.expression]
    if driver_timing.track_id(rigs) != driver_timing.BLINK:
        raise ValueError('Expected the reviewed blink track')
    rows = {}
    for path in sorted(args.inputs.glob('*.png')):
        with Image.open(path) as photo:
            for variant, image in variants(photo.convert('RGBA')):
                rows[path.stem + '-' + variant] = compare(image, item, spec)
    if not rows:
        raise ValueError('Missing samples')
    args.report.write_text(json.dumps(rows, indent=2))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('batches', type=Path)
    parser.add_argument('inputs', type=Path)
    parser.add_argument('report', type=Path)
    parser.add_argument('--index', type=int, default=1)
    with TemporaryDirectory() as folder:
        try:
            main(parser.parse_args(), Path(folder))
        finally:
            expression_runtime.close()
