"""Offline comparison of the reviewed rest and snarl poses. No image output."""
import argparse
import json
import os
from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np
from PIL import Image

from meme_generator.features import driver_timing, expression_driver as driver, expression_runtime
from meme_generator.features.declarative import TemplateSpec


def states(source, spec, enabled):
    cache = {}
    aligned = driver.align(source)
    guide = dict(original=aligned['rgb'], base=aligned['rgb'], p=aligned['p'], domain='animal',
                 mask=np.full((128, 128), 255, np.uint8))
    with patch.dict(os.environ, GENSTICKER_POSE_REVIEW=str(int(enabled))), driver.animation_states(spec.frames):
        for frame in spec.frames:
            layer, = [item for item in frame.layers if item.expression]
            driver.render_frame(source, guide, layer.expression.driver, cache, layer.slot)
    return {key[3]: rgb for key, rgb in cache.items() if isinstance(key, tuple)
            and key[0] == 'expression-driver-state'}


def aspect(rgb, cutoff):
    # Ratio of horizontal to vertical spread of dark pixels in the aligned mouth.
    gray = cv2.cvtColor(rgb[76:104, 41:87], cv2.COLOR_RGB2GRAY)
    y, x = np.nonzero(gray < cutoff)
    if x.size < 20 or y.std() < 1:
        return None
    return round(float(x.std() / y.std()), 3)


def compare(source, spec, track):
    before, after = (states(source, spec, active) for active in (False, True))
    resting = track == driver_timing.RESTING
    if resting:
        if len(before) != 1 or len(after) != 1:
            raise ValueError('Expected a held pose')
        pairs = [(next(iter(before.values())), next(iter(after.values())))]
    else:
        if before.keys() != after.keys():
            raise ValueError('Jaw controls changed')
        order = sorted(before, key=driver.jaw_action)
        pairs = [(before[k], after[k]) for k in order]
        for k in order:
            if not driver.jaw_action(k) and not np.array_equal(before[k], after[k]):
                raise ValueError('Closed mouth changed')
    for a, b in pairs:
        if not (np.array_equal(a[:72], b[:72]) and np.array_equal(a[112:], b[112:])):
            raise ValueError('Change outside the mouth band')
    original, updated = pairs[-1]
    result = dict(states=len(pairs), changed=sum(not np.array_equal(a, b) for a, b in pairs),
                  outside_mouth_rows_unchanged=True)
    if not resting:
        sample = driver.align(source)['rgb']
        cutoff = np.clip(np.median(sample[76:102, 51:77]) * .5, 28, 90)
        result.update(peak_aspect_before=aspect(original, cutoff), peak_aspect_after=aspect(updated, cutoff))
    return result


def run(args):
    tracks = {driver_timing.RESTING: 'rest', driver_timing.TABBY_ROAR: 'roar',
              driver_timing.GRAY_SNARL: 'snarl'}
    selected = {}
    for batches in args.batches:
        for path in sorted(batches.glob('*tenor-approved*.json')):
            for item in json.loads(path.read_text())['templates']:
                spec = TemplateSpec.model_validate(item['spec'])
                rigs = [layer.expression for frame in spec.frames for layer in frame.layers
                        if layer.expression and layer.expression.driver]
                key = driver_timing.track_id(rigs)
                if key in tracks:
                    selected[key] = spec
    if selected.keys() != tracks.keys():
        raise ValueError('Missing reviewed control tracks')
    results = []
    for sample in sorted(args.inputs.glob('*.png')):
        with Image.open(sample) as photo:
            source = expression_runtime.prepare(photo.convert('RGBA'), animal_driver=True)
        if source is None:
            raise ValueError('Missing portrait')
        for key, name in tracks.items():
            results.append(dict(sample=sample.stem, pose=name, **compare(source, selected[key], key)))
    if not results:
        raise ValueError('No test images')
    args.report.write_text(json.dumps(results, indent=2))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('inputs', type=Path)
    parser.add_argument('report', type=Path)
    parser.add_argument('batches', type=Path, nargs='+')
    try:
        run(parser.parse_args())
    finally:
        expression_runtime.close()
