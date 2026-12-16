"""Measure a fixed eye-aligned mouth window on final GIFs, independently of driver controls."""
import argparse
import json
from pathlib import Path

import cv2
import numpy as np

from meme_generator.features import expression_math as mesh
from meme_generator.safe_images import open_image


def mouth_levels(path, frames):
    levels = []
    # Map output pixels back to the 128px alignment of the driver. The crop
    # around the mouth is only a proxy: teeth, shadow and head angle affect it.
    with open_image(path) as image:
        if image.n_frames != len(frames):
            raise ValueError(f'Frame count mismatch: {path.name}')
        for i, frame in enumerate(frames):
            image.seek(i)
            if image.info['duration'] != frame['duration_ms']:
                raise ValueError(f'Duration mismatch: {path.name} frame {i}')
            rig, = [layer['expression'] for layer in frame['layers'] if layer.get('expression')]
            points = np.asarray(rig['points'], np.float32)
            eyes = np.array([points[group].mean(axis=0) for group in (mesh.L_EYE, mesh.R_EYE)])
            direction = (eyes[1] - eyes[0]) / 44.
            dx, dy = direction
            # Approximate the nominal animal scale. Do not fit to predicted
            # opening, and use the same transform for both versions.
            transform = np.array([[dx, -dy], [dy, dx]], np.float32) * .94
            offset = eyes.mean(axis=0) + transform @ np.float32([-13, 31])
            gray = np.asarray(image.convert('L'))
            region = cv2.warpAffine(gray, np.column_stack([transform, offset]), (26, 22),
                                    flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP,
                                    borderMode=cv2.BORDER_CONSTANT, borderValue=255)
            levels.append(round(100 * np.count_nonzero(region < 80) / region.size, 2))
    return levels


def main(args):
    templates = [t for file in sorted(args.batches.glob('*tenor-approved*.json'))
                 for t in json.loads(file.read_text())['templates']]
    result = {}
    for i in args.cases:
        frames = templates[i]['spec']['frames']
        for path in sorted(args.before.glob(f'{i:02d}-*.gif')):
            previous = mouth_levels(path, frames)
            current = mouth_levels(args.after / path.name, frames)
            result[path.stem] = dict(before=previous, after=current)
            print(path.stem, 'old and new peak indices', previous.index(max(previous)), current.index(max(current)))
    if any(not any(key.startswith(f'{i:02d}-') for key in result) for i in args.cases):
        raise ValueError('Missing rendered samples')
    args.report.write_text(json.dumps(result, indent=2))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('batches', 'before', 'after', 'report'):
        parser.add_argument(name, type=Path)
    parser.add_argument('--cases', required=True, nargs='+', type=int)
    main(parser.parse_args())
