"""Summarize an sns_ai evaluation result file (reward +1/-1/0 per episode)."""
import json
import math
import sys
from collections import defaultdict
from pathlib import Path


def wilson(wins, n, z=1.96):
    if n == 0:
        return (None, None)
    p = wins / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    spread = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return (centre - spread, centre + spread)


def bucket(rows, key):
    groups = defaultdict(list)
    for row in rows:
        groups[key(row)].append(row)
    out = {}
    for name, items in sorted(groups.items()):
        w = sum(1 for r in items if r['reward'] == 1)
        l = sum(1 for r in items if r['reward'] == -1)
        d = sum(1 for r in items if r['reward'] == 0)
        low, high = wilson(w, len(items))
        out[name] = dict(n=len(items), wins=w, losses=l, draws=d,
                         winRate=round(w / len(items), 4) if items else None,
                         ci95=[round(low, 4), round(high, 4)],
                         meanReward=round((w - l) / len(items), 4) if items else None,
                         truncated=sum(1 for r in items if r['truncated']))
    return out


def main(path):
    data = json.loads(Path(path).read_text(encoding='utf-8'))
    rows = data['episodes']
    print('file:', path)
    print('settings:', {k: data['settings'][k] for k in ('opponents', 'seeds', 'deterministic')
                        if k in data['settings']})
    print('episodes:', len(rows), 'wallSeconds:', round(data.get('wallSeconds', 0), 1))
    for label, key in (('all', lambda r: 'all'),
                       ('mode', lambda r: r['mode']),
                       ('scenario', lambda r: r['scenarioId']),
                       ('seat', lambda r: r['learnerId']),
                       ('mode+seat', lambda r: f"{r['mode']}/{r['learnerId']}")):
        print(f'\n-- by {label} --')
        for name, stats in bucket(rows, key).items():
            print(f"{name:28s} "
                  f"n={stats['n']:3d} W{stats['wins']:3d} L{stats['losses']:3d} D{stats['draws']:2d} "
                  f"win={stats['winRate']:.3f} CI95=[{stats['ci95'][0]:.3f},{stats['ci95'][1]:.3f}] "
                  f"meanR={stats['meanReward']:+.3f} trunc={stats['truncated']}")


if __name__ == '__main__':
    for arg in sys.argv[1:] or ['eval-paired/selfplay-100k-vs-random.json']:
        main(arg)
