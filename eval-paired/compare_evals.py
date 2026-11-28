"""Paired comparison of two evaluation result files over identical (scenario, seat, seed)."""
import json
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np


def load(path):
    data = json.loads(Path(path).read_text(encoding='utf-8'))
    rows = {}
    for row in data['episodes']:
        rows[(row['scenarioId'], row['learnerId'], row['seed'])] = row
    return data, rows


def mode_of(scenario):
    return 'duel' if '1v1' in scenario else ('team' if 'team' in scenario else 'ffa')


def main(left_path, right_path):
    left_data, left = load(left_path)
    right_data, right = load(right_path)
    keys = sorted(set(left) & set(right))
    missing = set(left) ^ set(right)
    print(f'left  {left_path}: {len(left)} episodes')
    print(f'right {right_path}: {len(right)} episodes')
    print(f'paired {len(keys)} episodes; unpaired {len(missing)}')
    deltas = []
    by_mode = defaultdict(list)
    detail = defaultdict(lambda: [0, 0, 0])
    for key in keys:
        d = left[key]['reward'] - right[key]['reward']
        deltas.append(d)
        mode = mode_of(key[0])
        by_mode[mode].append(d)
        bucket = detail[mode]
        bucket[0 if d > 0 else (1 if d < 0 else 2)] += 1
    rng = np.random.default_rng(20261127)
    def report(name, values):
        arr = np.array(values, dtype=float)
        boots = rng.choice(arr, size=(5000, arr.size), replace=True).mean(axis=1)
        low, high = np.quantile(boots, [.025, .975])
        print(f'{name:8s} n={arr.size:3d} meanDelta={arr.mean():+.4f} '
              f'CI95=[{low:+.4f},{high:+.4f}] '
              f'better/equal/worse={detail[name] if name in detail else "-"}')
    print('\nleft minus right reward (positive means left better):')
    report('all', deltas)
    for mode in ('duel', 'team', 'ffa'):
        report(mode, by_mode[mode])


if __name__ == '__main__':
    main(sys.argv[1], sys.argv[2])
