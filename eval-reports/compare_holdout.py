"""Paired, per-mode comparison of two holdout evaluations over identical episodes.

Usage:
    python eval-reports/compare_holdout.py <baseline.json> <candidate.json> [out.json]

Both reports must cover the same (opponent, scenarioId, learnerId, seed) episodes.
The bootstrap resamples whole seed clusters, matching evaluate.summarize().
"""
import json
import sys

import numpy as np

MODES = ('duel', 'team', 'ffa')
RNG = np.random.default_rng(5917)


def load(path):
    with open(path, encoding='utf-8') as f:
        data = json.load(f)
    rows = {(r['opponent'], r['scenarioId'], r['learnerId'], r['seed']): r for r in data['episodes']}
    return data, rows


def rate(rows):
    done = [r for r in rows if r['terminated'] and not r['truncated']]
    wins = sum(r['reward'] == 1 for r in done)
    return {'episodes': len(rows), 'completed': len(done), 'wins': wins,
            'winRate': wins / len(done) if done else None,
            'meanReward': float(np.mean([r['reward'] for r in done])) if done else None}


def cluster_bootstrap(diffs_by_seed):
    means = np.array([float(np.mean(v)) for v in diffs_by_seed.values()])
    draws = RNG.choice(means, size=(20000, len(means)), replace=True).mean(axis=1)
    lo, hi = np.quantile(draws, [.025, .975])
    return means, (float(lo), float(hi))


def compare(base, cand):
    keys = sorted(set(base) & set(cand))
    assert keys == sorted(set(base)), 'baseline episodes missing from candidate'
    assert keys == sorted(set(cand)), 'candidate has episodes the baseline lacks'
    diff = np.array([cand[k]['reward'] - base[k]['reward'] for k in keys], dtype=float)
    by_seed = {}
    for k in keys:
        by_seed.setdefault(k[3], []).append(cand[k]['reward'] - base[k]['reward'])
    out = {'episodesPaired': len(keys),
           'headToHead': {'candidateAhead': int((diff > 0).sum()), 'baselineAhead': int((diff < 0).sum()),
                          'tied': int((diff == 0).sum())},
           'pairedMeanRewardDifference': float(diff.mean()), 'clusters': len(by_seed)}
    means, ci = cluster_bootstrap(by_seed)
    out['perSeedClusterDifferenceMean'] = float(means.mean())
    out['clustersCandidateAhead'] = int((means > 0).sum())
    out['bootstrap95CI'] = list(ci)
    out['byMode'] = {}
    for mode in MODES:
        mk = [k for k in keys if base[k]['mode'] == mode]
        if not mk:
            continue
        md = np.array([cand[k]['reward'] - base[k]['reward'] for k in mk], dtype=float)
        mode_seed = {}
        for k in mk:
            mode_seed.setdefault(k[3], []).append(cand[k]['reward'] - base[k]['reward'])
        mmeans, mci = cluster_bootstrap(mode_seed)
        out['byMode'][mode] = {
            'baseline': rate([base[k] for k in mk]), 'candidate': rate([cand[k] for k in mk]),
            'pairedMeanRewardDifference': float(md.mean()),
            'bootstrap95CI': list(mci),
            'clustersCandidateAhead': int((mmeans > 0).sum()), 'clusters': len(mmeans)}
    return out


def pct(x):
    return 'n/a' if x is None else f'{100 * x:.1f}%'


def main():
    base_path, cand_path = sys.argv[1], sys.argv[2]
    out_path = sys.argv[3] if len(sys.argv) > 3 else None
    base_doc, base = load(base_path)
    cand_doc, cand = load(cand_path)
    result = compare(base, cand)
    result['baseline'] = {'report': base_path, 'model': base_doc.get('model'),
                          'numTimesteps': base_doc.get('numTimesteps'), 'overall': rate(list(base.values()))}
    result['candidate'] = {'report': cand_path, 'model': cand_doc.get('model'),
                           'numTimesteps': cand_doc.get('numTimesteps'), 'overall': rate(list(cand.values()))}
    print(f"baseline : {base_path}  steps={base_doc.get('numTimesteps')}")
    print(f"candidate: {cand_path}  steps={cand_doc.get('numTimesteps')}")
    b, c = result['baseline']['overall'], result['candidate']['overall']
    print(f"\noverall  baseline {pct(b['winRate'])} ({b['wins']}/{b['completed']})"
          f"  ->  candidate {pct(c['winRate'])} ({c['wins']}/{c['completed']})"
          f"  delta {100 * (c['winRate'] - b['winRate']):+.1f} pp")
    h = result['headToHead']
    print(f"paired on {result['episodesPaired']} identical episodes:"
          f" candidate ahead {h['candidateAhead']}, baseline ahead {h['baselineAhead']}, tied {h['tied']}"
          f"  mean reward delta {result['pairedMeanRewardDifference']:+.4f}"
          f"  95% seed-cluster CI [{result['bootstrap95CI'][0]:+.4f}, {result['bootstrap95CI'][1]:+.4f}]")
    print(f"seed clusters: candidate ahead {result['clustersCandidateAhead']}/{result['clusters']}")
    print('\nby mode:')
    for mode, row in result['byMode'].items():
        bb, cc = row['baseline'], row['candidate']
        print(f"  {mode:4s} baseline {pct(bb['winRate']):>6s} ({bb['wins']}/{bb['completed']})"
              f"  ->  candidate {pct(cc['winRate']):>6s} ({cc['wins']}/{cc['completed']})"
              f"  delta {100 * (cc['winRate'] - bb['winRate']):+.1f} pp"
              f"  paired delta {row['pairedMeanRewardDifference']:+.4f}"
              f"  CI [{row['bootstrap95CI'][0]:+.4f}, {row['bootstrap95CI'][1]:+.4f}]"
              f"  clusters {row['clustersCandidateAhead']}/{row['clusters']}")
    if out_path:
        with open(out_path, 'w', encoding='utf-8', newline='\n') as f:
            json.dump(result, f, ensure_ascii=False, indent=2)
            f.write('\n')
        print(f'\nwrote {out_path}')


if __name__ == '__main__':
    main()
