"""Paired seed-cluster statistics for independent, two-look offline acceptance."""
from collections import defaultdict

import numpy as np

PROFILES = {'mixed': ('duel', 'team', 'ffa'), 'team': ('team',), 'ffa': ('ffa',)}
POLICY = {'minimumPracticalGain': .05, 'regressionTolerance': .05,
          'bootstrapSamples': 10000, 'bootstrapSeed': 73197,
          'familyAlpha': .05, 'looks': 2, 'seedsPerStage': 20}


def _metric(pairs, policy):
    # Average within seed and mode first. Four-seat modes must not outweigh duel.
    groups = defaultdict(lambda: defaultdict(list))
    for row, old in pairs:
        a, b = row['reward'], old['reward']
        groups[row['seed']][row['mode']].append((a, b, a == 1, b == 1))
    clusters = np.array([np.mean([np.mean(group, axis=0) for group in modes.values()], axis=0)
                         for _, modes in sorted(groups.items())])
    a, b, wins, previous = clusters.mean(axis=0).tolist()
    deltas = clusters[:, [0, 2]] - clusters[:, [1, 3]]
    rng = np.random.default_rng(policy['bootstrapSeed'])
    indices = rng.integers(len(clusters), size=(policy['bootstrapSamples'], len(clusters)))
    samples = np.column_stack([column[indices].mean(axis=1) for column in deltas.T])
    # Bonferroni across both planned looks. All mandatory gates must pass jointly.
    tail = policy['familyAlpha'] / (2 * policy['looks'])
    reward_ci, win_ci = np.quantile(samples, [tail, 1 - tail], axis=0).T.tolist()
    return {'episodesPaired': len(pairs), 'seedClusters': len(clusters),
            'candidateMeanReward': a, 'baselineMeanReward': b, 'pairedMeanDifference': a - b,
            'candidateWinRate': wins, 'baselineWinRate': previous, 'winRateDifference': wins - previous,
            'rewardDifferenceCI': reward_ci, 'winRateDifferenceCI': win_ci,
            'intervalConfidence': 1 - 2 * tail}


def compare(candidate, baseline, profile, look, policy=POLICY):
    """Input rows are validated and ordered by the same frozen task list."""
    groups = defaultdict(list)
    characters = defaultdict(list)
    for row, old in zip(candidate, baseline, strict=True):
        pair = row, old
        mode, opponent = row['mode'], row['opponent']
        teammate = row.get('teammate')
        if row['generalization'] == 'novelMechanisms':
            if not teammate or teammate == ('shared' if profile == 'team' else 'rules'):
                groups['novelMechanisms'].append(pair)
                characters[row['characterId']].append(pair)
            continue
        if teammate:
            groups[f'team/{teammate}/{opponent}'].append(pair)
            groups[f'team/{teammate}/all'].append(pair)
            if teammate != ('shared' if profile == 'team' else 'rules'):
                continue
        groups[f'vs/{opponent}'].append(pair)
        groups[f'mode/{mode}'].append(pair)
        groups[f'mode/{mode}/{opponent}'].append(pair)
        characters[row['characterId']].append(pair)
        if row['split'] == 'holdout':
            groups['heldOutSeenMechanisms'].append(pair)
        elif opponent == 'snapshot':
            groups['primary'].append(pair)

    gates = ['primary', 'heldOutSeenMechanisms', 'vs/rules']
    if profile == 'mixed':
        gates.extend(f'mode/{mode}/snapshot' for mode in PROFILES[profile])
    if profile == 'team':
        gates.append('team/rules/snapshot')
    metrics = {k: _metric(v, policy) for k, v in sorted(groups.items())}
    failures, uncertain = [], []
    for key in gates:
        m = metrics[key]
        if m['seedClusters'] != policy['seedsPerStage'] * look:
            raise ValueError(f'Incomplete seed coverage for {key}')
        lo, hi = m['rewardDifferenceCI']
        target = policy['minimumPracticalGain'] if key == 'primary' else -policy['regressionTolerance']
        bound = 0 if key == 'primary' else target
        m.update(requiredMean=target, requiredLowerBound=bound)
        if hi < target:
            failures.append(key)
            m['decision'] = 'rejected'
        elif lo > bound and m['pairedMeanDifference'] >= target:
            m['decision'] = 'accepted'
        else:
            uncertain.append(key)
            m['decision'] = 'inconclusive'

    by_character = {}
    for cid, pairs in sorted(characters.items()):
        metric = _metric(pairs, policy)
        metric.update(split=pairs[0][0]['split'], generalization=pairs[0][0]['generalization'],
                      regressionFlag=metric['rewardDifferenceCI'][1] < -policy['regressionTolerance'])
        by_character[cid] = metric
    decision = 'rejected' if failures else 'inconclusive' if uncertain else 'accepted'
    return {'decision': decision, 'failedGates': failures, 'uncertainGates': uncertain,
            'comparisons': metrics, 'byCharacter': by_character,
            'characterRegressionWarnings': [k for k, v in by_character.items() if v['regressionFlag']],
            'episodesPaired': len(candidate), 'look': look}


def markdown(result):
    """Human-readable companion to the canonical JSON report."""
    lines = ['# AI 离线验收', '', f"**{result['decision']}** · {result.get('acceptanceProfile', '未确认配置')}", '']
    if result['reasons']:
        lines.extend(['## 判定依据', '', *[f'- {reason}' for reason in result['reasons']], ''])
    if result.get('extensionAvailable'):
        lines.extend(['证据不足，可复用首轮缓存继续补评。', ''])
    if 'models' in result:
        lines.extend([f"- 套件 `{result['suiteId']}`", f"- 冻结对手 `{result['opponentSha256']}`"])
        for role, model in result['models'].items():
            lines.append(f"- {role} ({model['algorithm']}) `{model['sha256']}`")
        lines.append('')
    for stage in result['stages']:
        if 'decision' in stage:
            reused = [k for k in ('candidate', 'baseline') if stage[k]['reused']]
            lines.append(f"- {stage['stage']} · {stage['decision']} · 复用缓存 {', '.join(reused) or '无'}")
    if 'comparisons' not in result:
        return '\n'.join(lines) + '\n'

    def interval(bounds, spec):
        return '[' + ', '.join(format(n, spec) for n in bounds) + ']'

    primary = result['comparisons']['primary']
    lines.extend(['', f"共 {result['episodesPaired']:,} 对对局，按种子配对，模式等权。"
                  f"差值为候选减基线，区间为 {primary['intervalConfidence']:.1%} Bootstrap 置信区间。",
                  '', '主指标使用训练角色对冻结快照的终局收益。Team 专项使用共享队友，混合模式使用规则队友。',
                  '角色退化标记仅用于排查，未做多角色同时推断。', ''])
    for title, group in [('验收指标', 'comparisons'), ('逐角色表现', 'byCharacter')]:
        lines.extend([f'## {title}', '', '| 分组 | 配对局数 | 候选收益 | 基线收益 | 收益差及区间 | '
                      '候选胜率 | 基线胜率 | 胜率差及区间 | 判定 |', '|---|---:|---:|---:|---|---:|---:|---|---|'])
        for name, m in result[group].items():
            label = m.get('decision', '退化预警' if m.get('regressionFlag') else '诊断')
            lines.append(f"| {name} | {m['episodesPaired']} | {m['candidateMeanReward']:.3f} | "
                         f"{m['baselineMeanReward']:.3f} | {m['pairedMeanDifference']:+.3f} "
                         f"{interval(m['rewardDifferenceCI'], '+.3f')} | {m['candidateWinRate']:.1%} | "
                         f"{m['baselineWinRate']:.1%} | {m['winRateDifference']:+.1%} "
                         f"{interval(m['winRateDifferenceCI'], '+.1%')} | {label} |")
        lines.append('')
    return '\n'.join(lines)
