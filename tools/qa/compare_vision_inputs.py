"""Offline image equivalence probe. Save only checksums of pixels and metadata."""
import argparse
import hashlib
import json
from io import BytesIO
from pathlib import Path

from PIL import Image


def signature(image):
    return dict(mode=image.mode, size=image.size,
                sha256=hashlib.sha256(image.tobytes()).hexdigest())


def probe(inputs):
    from meme_generator.features import subjects, vision
    if not vision.warmup():
        raise RuntimeError('Missing segmentation model')
    results = {}
    for path in sorted(inputs.glob('*.png')):
        sample = {}
        for name, selected in [('automatic', False), ('selected', True)]:
            rendered, analysis = vision.process(path, subject_selected=selected)
            analysis_hash = hashlib.sha256(json.dumps(analysis, sort_keys=True).encode()).hexdigest()
            sample[name] = dict(image=signature(rendered), analysis=analysis_hash)
        raw = path.read_bytes()
        for name, fn in [('mask', subjects.extract_subject_mask), ('editor', subjects.extract_subject)]:
            with Image.open(BytesIO(fn(raw))) as image:
                sample[name] = signature(image)
        results[path.stem] = sample
    if not results:
        raise ValueError('No fixtures')
    return results


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('inputs', type=Path)
    parser.add_argument('report', type=Path)
    args = parser.parse_args()
    args.report.write_text(json.dumps(probe(args.inputs), indent=2))
