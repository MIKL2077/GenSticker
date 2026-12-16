"""Build the read-only template pack exclusively from approved offline batches."""
import argparse
from collections import Counter
import os
from pathlib import Path
import tempfile
from zipfile import ZipFile, ZipInfo

from benchmark_fusion import unpack
from meme_generator.features import expression_runtime as runtime, template_pack as pack
from meme_generator.features.declarative import TemplateSpec


def write_templates(archive, directory, batches):
    counts = Counter()
    written = set()

    def put(key, data):
        if key not in written:
            archive.writestr(ZipInfo(key), data)
            written.add(key)
            counts[key.split('/')[1]] += 1

    for batch in batches:
        for template in unpack(batch, directory):
            spec = TemplateSpec.model_validate(template['spec'])
            counts['templates'] += 1
            for frame in spec.frames:
                if frame.asset_format != 'gif':
                    continue
                key = pack.gif_key(frame.asset)
                if key not in written:
                    frames = runtime.reference_frames(str(directory), frame.asset)
                    background = frames[0].info.get('background', 256)
                    if any(f.info.get('background', 256) != background or 'comment' in f.info for f in frames):
                        raise ValueError('Unexpected per-frame GIF metadata')
                    header = pack.GIF_HEADER.pack(*frames[0].size, len(frames), background)
                    put(key, header + b''.join(image.tobytes() for image in frames))
                for index, layer in enumerate(frame.layers):
                    rig = layer.expression
                    if not rig or not rig.driver:
                        continue
                    if (len(frame.layers) in (2, 4) and index % 2 == 1 and layer.type == 'face'
                            and frame.layers[index - 1].type == 'asset' and not rig.base_box
                            and (len(frame.layers) == 2 or not pack.jaw_plate(rig))):
                        overlay = frame.layers[index - 1]
                        size = (spec.width, spec.height)
                        pixels = runtime._covered_patch(str(directory), size, overlay, rig)
                        if pixels is not None:
                            put(pack.patch_key(size, overlay, rig), pixels.tobytes())
                            continue
                    for digest, mode in [(rig.base_asset, 'RGB'), (rig.mask_asset, 'L')]:
                        pixels = runtime._asset(str(directory), digest, mode)
                        h, w = pixels.shape[:2]
                        put(pack.png_key(digest, mode), pack.HEADER.pack(w, h, len(mode)) + pixels.tobytes())
    return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    parser.add_argument('batches', type=Path, nargs='+')
    parser.add_argument('--expected', type=int)
    args = parser.parse_args()
    if os.getenv('GENSTICKER_TEMPLATE_PACK'):
        raise ValueError('Build from source assets without a preexisting pack')
    with tempfile.TemporaryDirectory() as work, ZipFile(args.output, 'x') as archive:
        counts = write_templates(archive, Path(work), args.batches)
    print(dict(counts), 'bytes', args.output.stat().st_size, flush=True)
    if not counts['gif'] or (args.expected is not None and counts['templates'] != args.expected):
        raise ValueError('Incomplete template collection')


if __name__ == '__main__':
    main()
