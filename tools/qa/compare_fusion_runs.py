"""Audit two benchmark_fusion.py reports. Reads measurements only, never photos."""
import argparse
from collections import defaultdict
import json
import math
from pathlib import Path
from statistics import mean, median


def load(path, strict):
    cases = defaultdict(list)
    for row in json.loads(path.read_text()):
        key = row['case']
        if not math.isfinite(row['total_ms']) or not 0 <= row['prepare_ms'] <= row['total_ms'] or row['total_ms'] <= 0:
            raise ValueError(f'{path}: invalid time for {key}')
        if strict:
            if not row.get('preview_durations'):
                raise ValueError(f'{path}: missing preview timings for {key}')
            for field in ('sha256', 'preview_sha256'):
                if len(bytes.fromhex(row[field])) != 32:
                    raise ValueError(f'{path}: invalid {field} for {key}')
        cases[key].append(row)
    if not cases or len({len(group) for group in cases.values()}) != 1:
        raise ValueError(f'{path}: empty or incomplete repeats')
    return dict(cases)


def signature(row, strict):
    result = (row['driver'], row['frames'], row.get('preview_durations'))
    if strict:
        result += (row['sha256'], row['preview_sha256'])
    return result


def overview(times):
    values = sorted(times.values())
    return dict(sum_ms=round(sum(values), 3), median_ms=round(median(values), 3),
                p95_ms=round(values[math.ceil(.95 * len(values)) - 1], 3))


def compare(before, after, strict=False):
    if before.keys() != after.keys():
        raise ValueError(f'Unpaired cases: {sorted(before.keys() ^ after.keys())}')
    for key in before:
        old, new = before[key], after[key]
        if strict and len(old) != len(new):
            raise ValueError(f'Unequal repeats for {key}')
        expected = signature(old[0], strict)
        for row in old + new:
            actual = signature(row, strict)
            # Reports predating preview measurement only have driver and frame count.
            if not strict and expected[2] is None:
                actual = actual[:2] + (None,)
            if actual != expected:
                raise ValueError(f'Driver, timeline or output changed for {key}')

    def by_case(data):
        return {key: mean(row['total_ms'] for row in rows) for key, rows in data.items()}

    baseline, candidate = by_case(before), by_case(after)
    change = {k: candidate[k] - baseline[k] for k in baseline}
    slowest = max(change, key=change.get)
    return dict(cases=len(change), before=overview(baseline), after=overview(candidate),
                aggregate_speedup=round(sum(baseline.values()) / sum(candidate.values()), 4),
                faster=sum(delta < 0 for delta in change.values()),
                slowest_delta_ms={slowest: round(change[slowest], 3)},
                frames=sum(rows[0]['frames'] for rows in after.values()),
                require_identical=strict)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('before', type=Path)
    parser.add_argument('after', type=Path)
    parser.add_argument('--identical', action='store_true',
                        help='Require equal repetitions and matching GIF and preview hashes throughout.')
    args = parser.parse_args()
    print(json.dumps(compare(load(args.before, args.identical), load(args.after, args.identical),
                             args.identical), indent=2))
