"""Compare decoded GIFs with the very same unquantized frames. No media is exported."""
import argparse
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import tempfile
from unittest.mock import patch

import numpy as np
from PIL import Image

from benchmark_fusion import unpack


def landmarks(frame):
    """Approximate eye and lip windows from the authored rig, never from a prediction."""
    rig, = [layer['expression'] for layer in frame['layers'] if layer.get('expression')]
    points = np.asarray(rig['points'])
    span = np.linalg.norm(points[263] - points[33])
    for name, ids, width, height in [('eye', [33, 133], .24, .15),
                                     ('eye', [362, 263], .24, .15),
                                     ('mouth', [13, 14], .36, .23)]:
        x, y = points[ids].mean(axis=0)
        left, right = max(0, round(x-width*span)), round(x+width*span)
        top, bottom = max(0, round(y-height*span)), round(y+height*span)
        if right > left and bottom > top:
            yield name, np.s_[top:bottom, left:right]


def measure(raw, frames, durations, boxes, rigs=None):
    errors = []
    regions = {'eye': [], 'mouth': []}
    temporal = []
    previous = None
    with Image.open(BytesIO(raw)) as decoded:
        if decoded.n_frames != len(frames) or decoded.info.get('loop') != 0:
            raise AssertionError('Timeline changed')
        for index, original in enumerate(frames):
            decoded.seek(index)
            if decoded.size != original.size or decoded.info['duration'] != durations[index]:
                raise AssertionError('Frame dimensions or duration changed')
            residual = np.asarray(original, dtype=np.float32) - np.asarray(decoded.convert('RGB'))
            delta = np.abs(residual)
            if rigs:
                for name, region in landmarks(rigs[index]):
                    if delta[region].size:
                        regions[name].append(float(delta[region].mean()))
                if previous is not None:
                    # Compare the change between adjacent raw and decoded frames
                    # at identical screen coordinates in the current face box.
                    (x, y, w, h), = boxes[index]
                    area = np.s_[y:y+h, x:x+w]
                    temporal.append(float(np.abs(residual[area] - previous[area]).mean()))
                previous = residual
            errors.append((float(delta.mean()), [
                float(delta[top:top + height, left:left + width].mean())
                for left, top, width, height in boxes[index]
            ]))
    metrics = dict(bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest(),
                   frame_mae=float(np.mean([value for value, _ in errors])),
                   face_box_mae=float(np.mean([value for _, region in errors for value in region])))
    if rigs:
        if not temporal or not all(regions.values()):
            raise ValueError('Insufficient visible pose measurements')
        metrics.update(eye_mae=float(np.mean(regions['eye'])), mouth_mae=float(np.mean(regions['mouth'])),
                       motion_mae=float(np.mean(temporal)))
    return metrics


def compare(args, state):
    models = Path(os.environ['GENSTICKER_STATE_DIR']) / 'features/models'
    os.environ['GENSTICKER_STATE_DIR'] = str(state)
    folder = state / 'features/template_assets'
    folder.mkdir(parents=True)
    (state / 'features/models').symlink_to(models.resolve(), target_is_directory=True)
    from meme_generator.features import expression_runtime, frame_render
    from meme_generator.features.declarative import render, TemplateSpec

    items = list(unpack(args.batches, folder))
    samples = sorted(args.inputs.glob('*.png'))
    if not items or not samples:
        raise ValueError('Missing fixtures')
    reports = []
    encode = frame_render.encode_timeline
    selected = [(i, item) for i, item in enumerate(items)
                if not args.face_palette or frame_render.palette_regions(TemplateSpec.model_validate(item['spec']))]
    for sample in samples:
        with Image.open(sample) as image:
            source = image.convert('RGBA')
        portrait = expression_runtime.prepare(source, animal_driver=args.face_palette)
        if portrait is None:
            raise ValueError('Test face not detected')
        for index, item in selected:
            spec = item['spec']
            boxes = [[layer['box'] for layer in frame['layers'] if layer.get('expression')]
                     for frame in spec['frames']]
            rigs = spec['frames'] if args.face_palette else None
            cache = {('animal-portrait' if args.face_palette else 'expression', 0): portrait}

            def audit(frames, durations, *, driven, face_boxes=None, **options):
                if not driven:
                    raise AssertionError('Missing expression driver')
                if args.face_palette and not face_boxes:
                    raise AssertionError('Missing palette regions')
                old = encode(frames, durations, driven=args.face_palette).getvalue()
                current = encode(frames, durations, driven=True, face_boxes=face_boxes, **options)
                new = current.getvalue()
                reports.append(dict(case=f'{index:02d}-{sample.stem}', frames=len(frames), unchanged=old == new,
                                    previous=measure(old, frames, durations, boxes, rigs),
                                    current=measure(new, frames, durations, boxes, rigs)))
                return current

            with patch.object(frame_render, 'encode_timeline', audit):
                render(spec, [source], item['metadata'].get('default_texts', []), _fusion_inputs=cache)
            if not all(entry['applied'] for entry in cache['expression_stats']):
                raise AssertionError('Unexpected fallback')
    expression_runtime.close()
    if not selected or len(reports) != len(selected) * len(samples):
        raise AssertionError('Missing cases')
    args.report.write_text(json.dumps(reports, indent=2))
    print('Cases:', len(reports), 'identical:', sum(row['unchanged'] for row in reports))
    for key in sorted(reports[0]['previous'].keys() - {'sha256'}):
        print(key, *(round(np.mean([row[stage][key] for row in reports]), 4)
                     for stage in ('previous', 'current')),
              'lower:', sum(row['current'][key] < row['previous'][key] for row in reports))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('batches', type=Path)
    parser.add_argument('inputs', type=Path)
    parser.add_argument('report', type=Path)
    parser.add_argument('--face-palette', action='store_true',
                        help='Compare small-face sampling with the ordinary shared palette')
    with tempfile.TemporaryDirectory() as folder:
        compare(parser.parse_args(), Path(folder))
