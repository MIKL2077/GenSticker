"""Time the two pixel paths on identical buffers inside one offline QA process.

This script temporarily switches module implementations. Do not import it in
a running application. Only aggregate costs and benchmark hashes are saved.
"""
import argparse
from collections import Counter
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from unittest.mock import patch

import numpy as np

from benchmark_fusion import benchmark


def paired(module, function, equal, costs):
    accelerator = module._pixels
    if accelerator is None:
        raise RuntimeError('Build the native image before running this comparison')

    def measure(*args, **kwargs):
        # Switch order on every call to distribute cold input reads.
        order = (False, True) if costs['calls'] % 2 == 0 else (True, False)
        outputs = {}
        for enabled in order:
            with patch.object(module, '_pixels', accelerator if enabled else None):
                start = time.process_time_ns()
                result = function(*args, **kwargs)
                elapsed = time.process_time_ns() - start
            costs['native_ns' if enabled else 'reference_ns'] += elapsed
            outputs[enabled] = result
        if not equal(outputs[False], outputs[True]):
            raise AssertionError(f'{function.__name__} changed pixels')
        costs['calls'] += 1
        return outputs[True]

    return measure


def main(args):
    from meme_generator.features import animation, expression_driver as driver

    observations = dict(palette=Counter(), lighting=Counter())
    palette = paired(animation, animation.shared_palette, lambda a, b: a == b, observations['palette'])
    lighting = paired(driver, driver.blend_lit, np.array_equal, observations['lighting'])
    with TemporaryDirectory() as state, patch.object(animation, 'shared_palette', palette), \
            patch.object(driver, 'blend_lit', lighting):
        benchmark(args, Path(state))
    if not all(row['calls'] for row in observations.values()):
        raise AssertionError('One or more paths were not exercised')
    (args.output / 'cpu.json').write_text(json.dumps(observations, indent=2))
    print(json.dumps(observations))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('batches', type=Path)
    parser.add_argument('inputs', type=Path)
    parser.add_argument('output', type=Path)
    parser.set_defaults(repeat=1, cases=None, profile=False, stage_cpu=False,
                        audit_preview=True, hash_only=True)
    main(parser.parse_args())
