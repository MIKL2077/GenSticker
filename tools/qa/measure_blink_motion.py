"""Offline diagnostic for template-driven blinking. Never exports facial pixels."""
import argparse
import json
from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np
from PIL import Image

from measure_local_pose import states
from meme_generator.features import expression_driver as driver, expression_math as mesh, expression_runtime
from meme_generator.features.declarative import TemplateSpec


def eyelid_weights(points, shape, scale=1.):
    """Protect the lid itself. Reduce movement outside the eye socket."""
    y, x = np.ogrid[:shape[0], :shape[1]]
    distance = np.full(shape, np.inf)
    for group in (mesh.L_EYE, mesh.R_EYE):
        eye = points[group]
        cx, cy = eye.mean(axis=0)
        width = max(6., .60 * np.ptp(eye[:, 0]))
        height = max(4., .90 * np.ptp(eye[:, 1]))
        radius = np.sqrt(((x - cx) / width)**2 + ((y - cy) / height)**2)
        np.minimum(distance, radius, out=distance)
    t = np.clip((distance - scale) / .65, 0, 1)
    return 1 - t*t*(3-2*t)


def compare(source, spec):
    # Compare each driver state with its open-eye counterpart at the same pose.
    controls = states(source, spec, False)
    if len({v[:16] for v in controls}) != 1 or min(v[16] for v in controls) != 0:
        raise ValueError('This comparison requires an isolated blink')
    aligned = driver.align(source)
    neutral = controls[min(controls, key=lambda v: v[16])]
    weights = eyelid_weights(aligned['p'], neutral.shape[:2])
    rows = []
    for values in sorted(controls, key=lambda v: v[16]):
        rgb = controls[values]
        original = cv2.absdiff(rgb, neutral)
        trial = np.rint(neutral + (rgb.astype(float) - neutral) * weights[..., None]).astype(np.uint8)
        updated = cv2.absdiff(trial, neutral)
        core = weights == 1
        outer = weights == 0
        if not np.array_equal(trial[core], rgb[core]) or np.any(updated[outer]):
            raise ValueError('Mask invariant violated')
        rows.append(dict(closure=round(values[16], 2), lid_mae=round(float(original[core].mean()), 3),
                         outside_changed=int((original[outer].max(axis=1) > 5).sum()),
                         outside_peak=int(original[outer].max()), outside_trial_peak=int(updated[outer].max()),
                         removed_fraction=round(1 - float(updated.sum()) / max(float(original.sum()), 1.), 4)
                         if original.any() else 0))
    return rows


def run(args):
    templates = [item for f in sorted(args.batches.glob('*tenor-approved*.json'))
                 for item in json.loads(f.read_text())['templates']]
    spec = TemplateSpec.model_validate(templates[args.index]['spec'])
    report = {}
    for sample in sorted(args.inputs.glob('*.png')):
        with Image.open(sample) as image:
            source = expression_runtime.prepare(image.convert('RGBA'), animal_driver=True)
        if source is None:
            raise ValueError('Missing face')
        report[sample.stem] = compare(source, spec)
    if not report:
        raise ValueError('Missing inputs')
    args.report.write_text(json.dumps(report, indent=2))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('batches', type=Path)
    parser.add_argument('inputs', type=Path)
    parser.add_argument('report', type=Path)
    parser.add_argument('--index', type=int, default=1)
    try:
        # Reconstruct the pre-calibration baseline on newer images.
        with patch.object(driver.driver_timing, 'BLINK', None, create=True):
            run(parser.parse_args())
    finally:
        expression_runtime.close()
