"""Paired comparison of the two holdout evaluations (same seeds/cases/opponents)."""
import json

import numpy as np


def load(name):
    with open(f'eval-reports/{name}-holdout.json', encoding='utf-8') as f:
        data = json.load(f)
    return {(r['opponent'], r['scenarioId'], r['learnerId'], r['seed']): r for r in data['episodes']}


a, b = load('hybrid'), load('winloss')
assert a.keys() == b.keys(), 'evaluations cover different episodes'

keys = sorted(a)
diff = np.array([a[k]['reward'] - b[k]['reward'] for k in keys], dtype=float)
clusters, cluster_diff = {}, {}
for k in keys:
    clusters.setdefault(k[3], []).append(a[k]['reward'])
    cluster_diff.setdefault(k[3], []).append(a[k]['reward'] - b[k]['reward'])
cluster_means = np.array([float(np.mean(v)) for v in cluster_diff.values()])
cluster_a = np.array([float(np.mean(v)) for v in clusters.values()])

rng = np.random.default_rng(5917)
res = rng.choice(cluster_means, size=(20000, len(cluster_means)), replace=True).mean(axis=1)
ci = np.quantile(res, [.025, .975])
h2h = int(np.sum(diff > 0)), int(np.sum(diff < 0)), int(np.sum(diff == 0))
print(f'episodes paired: {len(keys)}')
print(f'hybrid win/loss/tie head-to-head: {h2h}')
print(f'paired mean reward difference (hybrid - winloss): {diff.mean():+.4f}')
print(f'per-seed-cluster difference: {len(cluster_means)} clusters, mean {cluster_means.mean():+.4f}, '
      f'clusters hybrid ahead {int((cluster_means > 0).sum())}/{len(cluster_means)}')
print(f'95% cluster-bootstrap CI of the difference: [{ci[0]:+.4f}, {ci[1]:+.4f}]')
print(f'hybrid cluster mean: {cluster_a.mean():+.4f}')
