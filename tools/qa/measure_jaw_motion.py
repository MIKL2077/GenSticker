"""Probe the aligned driver before compositing. Only aggregate metrics leave memory."""
import argparse
import json
from pathlib import Path

import cv2
import numpy as np
from PIL import Image

from meme_generator.features import driver_timing, expression_driver as driver, expression_runtime as runtime
from meme_generator.features.declarative import TemplateSpec


def probe(spec, source, sample, key):
    cache = {}
    aligned = driver.align(source)
    threshold = np.clip(np.median(aligned['rgb'][76:102, 51:77]) * .5, 28, 90)
    guide = dict(original=aligned['rgb'], base=aligned['rgb'], p=aligned['p'], domain='animal',
                 mask=np.full((128, 128), 255, np.uint8))
    actions, areas, upper, texture = [], [], [], []
    separation = []
    reference = aligned['rgb'][32:65, 18:110]
    with driver.animation_states(spec.frames):
        for frame in spec.frames:
            layer = next(layer for layer in frame.layers if layer.expression)
            state = layer.expression.driver
            _, status = driver.render_frame(source, guide, state, cache, layer.slot)
            if not status['driver_state_generated']:
                continue
            # The probe owns a fresh cache. A newly inserted state can use a
            # reviewed timing correction rather than the raw control vector.
            state_key, pixels = next((k, value) for k, value in reversed(cache.items())
                                     if k[0] == 'expression-driver-state' and k[1] == layer.slot)
            effective = state_key[3]
            actions.append(driver.jaw_action(effective))
            separation.append(effective[14])
            areas.append(driver.mouth_response(pixels, threshold))
            upper.append(pixels[32:65, 18:110])
            gray = cv2.cvtColor(pixels[77:100, 50:78], cv2.COLOR_RGB2GRAY)
            texture.append(float(cv2.Laplacian(gray, cv2.CV_32F).var()))
    peak = max(range(len(actions)), key=lambda index: (actions[index], separation[index]))
    return dict(sample=sample, template=key, states=len(actions),
                predictions=sum(k[0] == 'expression-prediction' for k in cache),
                eye_region_mae=round(float(np.abs(np.asarray(upper, np.float32) - reference).mean()), 3),
                eye_region_temporal_std=round(float(np.std(upper, axis=0).mean()), 3),
                peak_detail=round(texture[peak], 2), peak_dark_pixels=areas[peak],
                source_dark_pixels=driver.mouth_response(aligned['rgb'], threshold),
                action=actions, lip_separation=separation, dark_pixels=areas)


def main(args):
    items = [item for path in sorted(args.batches.glob('*tenor-approved*.json'))
             for item in json.loads(path.read_text())['templates']]
    subset = [(item['key'], TemplateSpec.model_validate(item['spec'])) for item in items]
    results = []
    for path in sorted(args.inputs.glob('*.png')):
        with Image.open(path) as image:
            source = runtime.prepare(image)
        if source is None:
            raise ValueError('Test face not detected')
        for key, spec in subset:
            rigs = [layer.expression for frame in spec.frames for layer in frame.layers
                    if layer.expression and layer.expression.driver]
            if not rigs or any(rig.domain != 'animal' or rig.driver.method not in driver.LEARNED
                               for rig in rigs):
                continue
            motion = driver_timing.calibrate(rigs)
            states = {motion[id(rig.driver)].aus if motion else rig.driver.aus for rig in rigs}
            if (len(states) < 2 or max(map(driver.jaw_action, states)) < .4
                    or len({state[:14] + state[16:] for state in states}) != 1):
                continue
            results.append(probe(spec, source, path.stem, key))
    if not results:
        raise ValueError('No isolated jaw curves')
    args.report.write_text(json.dumps(results, indent=2))
    print('Jaw probes:', len(results))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('batches', type=Path)
    parser.add_argument('inputs', type=Path)
    parser.add_argument('report', type=Path)
    try:
        main(parser.parse_args())
    finally:
        runtime.close()
