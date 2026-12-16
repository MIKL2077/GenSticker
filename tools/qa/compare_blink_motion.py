"""Compare an isolated blink against the same timeline with open eyes.

All images stay in memory inside the offline test. Never run this in a worker:
the renderer and step after mouth correction are patched for the comparison.
"""
import argparse
import hashlib
import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import cv2
import numpy as np
from PIL import Image

from benchmark_fusion import unpack
from measure_blink_motion import eyelid_weights, states
from meme_generator.features import expression_driver as driver, expression_math as mesh, expression_runtime
from meme_generator.features.declarative import TemplateSpec, render


def window(positions, size):
    # Template coordinates only, independent of the measured output.
    eyes = np.array([positions[group].mean(axis=0) for group in (mesh.L_EYE, mesh.R_EYE)])
    dx, dy = (eyes[1] - eyes[0]) / 44
    y, x = np.ogrid[:size[1], :size[0]]
    norm = dx*dx + dy*dy
    if norm < .01:
        raise ValueError('Missing eye separation')
    u = ((x - eyes[0, 0]) * dx + (y - eyes[0, 1]) * dy) / norm
    v = ((y - eyes[0, 1]) * dx - (x - eyes[0, 0]) * dy) / norm
    u = np.minimum(abs(u), abs(u - 44))
    region = (u/10)**2 + (v/5)**2 <= 1
    outer = (u/16)**2 + (v/9)**2 > 1
    outer &= (u/23)**2 + (v/18)**2 <= 1
    return region, outer


def measure(controls, neutral, trial, spec):
    rows = []
    with Image.open(io.BytesIO(controls)) as original, Image.open(io.BytesIO(neutral)) as fixed, \
            Image.open(io.BytesIO(trial)) as candidate:
        images = original, fixed, candidate
        if not all(im.n_frames == len(spec.frames) and im.info['loop'] == 0 for im in images):
            raise ValueError('Invalid timeline')
        for i, frame in enumerate(spec.frames):
            for im in images:
                im.seek(i)
                if im.info['duration'] != frame.duration_ms or im.size != (spec.width, spec.height):
                    raise ValueError('Frame metadata changed')
            rig, = [layer.expression for layer in frame.layers if layer.expression]
            if not rig.driver.aus[16]:
                continue
            inside, outer = window(np.asarray(rig.points), fixed.size)
            a, b, c = [np.asarray(im.convert('RGB')) for im in images]
            row = dict(frame=i, closure=round(rig.driver.aus[16], 2))
            for name, changed in [('control', a), ('trial', c)]:
                diff = cv2.absdiff(changed, b)
                row[name] = [round(float(diff[zone].mean()), 4) for zone in (inside, outer)]
            rows.append(row)
    return rows


def compare(image, item, scales):
    spec = TemplateSpec.model_validate(item['spec'])
    source = expression_runtime.prepare(image, animal_driver=True)
    if not source:
        raise ValueError('Missing portrait')
    variants = states(source, spec, False)
    if len({v[:16] for v in variants}) != 1 or min(v[16] for v in variants) != 0:
        raise ValueError('Expected only blink motion')
    neutral = variants[min(variants, key=lambda v: v[16])]
    peak = variants[max(variants, key=lambda v: v[16])]
    points = driver.align(source)['p']
    weights = eyelid_weights(points, neutral.shape[:2])
    # If the eyelid itself hardly moves, removing secondary motion may erase
    # the whole cue. Retain the exact control in that case.
    visible = float(cv2.absdiff(peak, neutral)[weights == 1].mean()) >= 5
    original = driver.driver_detail.rest_lips

    def encode(mode, window_weights=None):
        def filter_lids(rgb, points, values):
            current = original(rgb, points, values)
            if mode == 'open':
                return neutral
            if mode == 'control' or not visible or not values[16]:
                return current
            return np.rint(neutral + (current.astype(float) - neutral) * window_weights[..., None]).astype(np.uint8)

        cache = {('animal-portrait', 0): source}
        with patch.object(driver.driver_detail, 'rest_lips', filter_lids):
            raw = render(item['spec'], [image], item['metadata'].get('default_texts', []),
                         _fusion_inputs=cache).getvalue()
        if len(cache['expression_stats']) != len(spec.frames) or not all(
                row['applied'] for row in cache['expression_stats']):
            raise AssertionError('Driver fallback')
        return raw

    control, fixed = encode('control'), encode('open')
    reports = {}
    for scale in scales:
        if not 1 <= scale <= 2:
            raise ValueError('Invalid eye protection radius')
        trial = encode('trial', eyelid_weights(points, neutral.shape[:2], scale))
        if (control != trial) != visible:
            raise AssertionError('Unexpected frame change')
        reports[str(scale)] = dict(visible=visible, sha256=hashlib.sha256(control).hexdigest(),
                                   trial_sha256=hashlib.sha256(trial).hexdigest(),
                                   motion=measure(control, fixed, trial, spec))
    return reports if len(scales) > 1 else next(iter(reports.values()))


def run(args, state):
    models = Path(os.environ['GENSTICKER_STATE_DIR']) / 'features/models'
    os.environ['GENSTICKER_STATE_DIR'] = str(state)
    assets = state / 'features/template_assets'
    assets.mkdir(parents=True)
    (state / 'features/models').symlink_to(models.resolve(), target_is_directory=True)
    item = list(unpack(args.batches, assets))[args.index]
    results = {}
    for path in sorted(args.inputs.glob('*.png')):
        with Image.open(path) as photo:
            results[path.stem] = compare(photo.convert('RGBA'), item, args.scales)
    if not results:
        raise ValueError('Missing samples')
    args.report.write_text(json.dumps(results, indent=2))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('batches', type=Path)
    parser.add_argument('inputs', type=Path)
    parser.add_argument('report', type=Path)
    parser.add_argument('--index', type=int, default=1)
    parser.add_argument('--scales', type=float, nargs='+', default=[1.])
    with TemporaryDirectory() as folder:
        try:
            with patch.object(driver.driver_timing, 'BLINK', None, create=True):
                run(parser.parse_args(), Path(folder))
        finally:
            expression_runtime.close()
