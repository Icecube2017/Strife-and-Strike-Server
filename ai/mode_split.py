"""Build mode-specialised training configs from a shared full-match curriculum.

The engine, observation encoding and candidate scorer are unchanged.  Only the
episode mix changes: a specialist run keeps the cases of one mode and therefore
never samples the other modes.  All scenarios stay in the frozen assets, so the
same checkpoint can still be evaluated in every mode afterwards.

Run from the repository root, for example:

    python ai/mode_split.py prepare \
        --base-config ai/generated/curricula/composable-official.json \
        --base-run ai/runs/composable-official-1024-v1.1 \
        --out mode-split/configs --steps 30000

The generated configs are new experiments: train them with ``--warm-start``
from the shared checkpoint, never with ``--resume``.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
from pathlib import Path


MODES = ('duel', 'team', 'ffa')


def read_json(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def checkpoint_for(run):
    """The frozen latest checkpoint of a completed local experiment."""
    run = Path(run)
    latest = read_json(run / 'latest.json')
    model = (run / latest['model']).resolve()
    metadata = read_json(model.parent / 'checkpoint.json')
    return model, metadata


def filtered(base, mode, steps, name):
    """One config whose training and development cases belong to ``mode``."""
    if base.get('configVersion') != 1:
        raise ValueError('Base config must be configVersion 1')
    if not base.get('scenarioSet') or not base.get('cases'):
        raise ValueError('Base config requires scenarioSet and training cases')
    if mode not in MODES:
        raise ValueError(f'Unknown mode: {mode}')
    cases = [copy.deepcopy(case) for case in base['cases'] if case.get('mode') == mode]
    if not cases:
        raise ValueError(f'Base config has no {mode} cases')
    if any(case.get('mode') != mode for case in cases):
        raise ValueError('Mixed modes leaked into the filtered cases')
    config = copy.deepcopy(base)
    config['cases'] = cases
    config['totalDecisionSteps'] = steps
    config['taskName'] = f"{base.get('taskName', 'mode-split')}-{name}"
    evaluation = config.setdefault('evaluation', {})
    if evaluation.get('cases'):
        chosen = [copy.deepcopy(case) for case in evaluation['cases'] if case.get('mode') == mode]
        if not chosen:
            raise ValueError(f'Base evaluation has no {mode} cases')
        evaluation['cases'] = chosen
    return config


def balanced_control(base, steps, name):
    """Same extra budget on the original mixed curriculum: the fair control."""
    if not base.get('cases'):
        raise ValueError('Base config requires training cases')
    config = copy.deepcopy(base)
    config['totalDecisionSteps'] = steps
    config['taskName'] = f"{base.get('taskName', 'mode-split')}-{name}"
    return config


def prepare(base_path, base_run, out, steps, modes):
    base = read_json(base_path)
    model, metadata = checkpoint_for(base_run)
    counts = {mode: sum(case.get('mode') == mode for case in base['cases']) for mode in MODES}
    variants = {}
    for mode in modes:
        name = f'mode-{mode}'
        config = filtered(base, mode, steps, name)
        path = Path(out) / f'{name}.json'
        write_json(path, config)
        variants[name] = {'mode': mode, 'config': str(path), 'trainingCases': len(config['cases']),
                          'developmentCases': len(config['evaluation'].get('cases', [])),
                          'episodesPerCycle': sum(c.get('weight', 1) for c in config['cases']),
                          'suggestedRun': f'ai/runs/mode-split/{name}-{steps}'}
    control = balanced_control(base, steps, 'mixed-control')
    control_path = Path(out) / 'mixed-control.json'
    write_json(control_path, control)
    variants['mixed-control'] = {'mode': 'all', 'config': str(control_path),
                                 'trainingCases': len(control['cases']),
                                 'developmentCases': len(control['evaluation'].get('cases', [])),
                                 'episodesPerCycle': sum(c.get('weight', 1) for c in control['cases']),
                                 'suggestedRun': f'ai/runs/mode-split/mixed-control-{steps}'}
    manifest = {
        'modeSplitVersion': 1,
        'baseConfig': str(base_path),
        'baseConfigSha256': sha256(base_path),
        'scenarioSet': base['scenarioSet'],
        'baseRun': str(base_run),
        'baseCheckpoint': str(model),
        'baseCheckpointSha256': sha256(model),
        'baseNumTimesteps': metadata['numTimesteps'],
        'stepsPerVariant': steps,
        'caseCountsInBase': counts,
        'variants': variants,
        'scenarioCount': len(list((Path(base['scenarioSet'])).glob('*.json'))),
        'note': ('Each variant starts from the shared checkpoint with --warm-start, '
                 'so the comparison isolates the episode mix, not the initialization.'),
    }
    write_json(Path(out) / 'manifest.json', manifest)
    return manifest


def report_rows(paths):
    """Flatten screening compare reports into per-mode paired rows."""
    rows = []
    for path in paths:
        document = read_json(path)
        comparisons = document.get('comparisons') or {}
        for opponent in ('snapshot', 'rules'):
            for mode in ('macro', 'duel', 'team', 'ffa'):
                metric = comparisons.get(f'{opponent}/{mode}')
                if not metric:
                    continue
                interval = metric.get('bootstrap95CI') or [None, None]
                rows.append({
                    'comparison': Path(path).stem,
                    'opponent': opponent,
                    'mode': mode,
                    'pairedMeanDifference': metric.get('pairedMeanDifference'),
                    'ciLow': interval[0],
                    'ciHigh': interval[1],
                    'candidateMeanReward': metric.get('candidateMeanReward'),
                    'baselineMeanReward': metric.get('baselineMeanReward'),
                    'seedClusters': metric.get('seedClusters'),
                    'episodesPaired': metric.get('episodesPaired'),
                    'decision': document.get('decision'),
                    'reason': document.get('reason'),
                })
    return rows


def print_report(paths):
    rows = report_rows(paths)
    if not rows:
        raise ValueError('No screening comparisons found in the supplied reports')
    header = ('comparison', 'opponent', 'mode', 'pairedDiff', '95%CI', 'candidate', 'baseline', 'decision')
    print(f'{header[0]:<28} {header[1]:<8} {header[2]:<5} {header[3]:>10} '
          f'{header[4]:>18} {header[5]:>9} {header[6]:>9} {header[7]}')
    for row in rows:
        interval = (f"[{row['ciLow']:+.3f}, {row['ciHigh']:+.3f}]"
                    if row['ciLow'] is not None and row['ciHigh'] is not None else 'n/a')
        print(f"{row['comparison']:<28} {row['opponent']:<8} {row['mode']:<5} "
              f"{row['pairedMeanDifference']:>+10.3f} {interval:>18} "
              f"{row['candidateMeanReward']:>+9.3f} {row['baselineMeanReward']:>+9.3f} {row['decision']}")
    print()
    print('Read the specialist mode row for the claimed gain and every other mode row for regression; '
          'absolute reward means are not comparable across modes.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    builder = sub.add_parser('prepare', help='Write per-mode and mixed-control training configs')
    builder.add_argument('--base-config', type=Path, required=True,
                         help='Shared full-match curriculum config, e.g. composable-official.json')
    builder.add_argument('--base-run', type=Path, required=True,
                         help='Completed run of the base config; its latest checkpoint is the warm start')
    builder.add_argument('--out', type=Path, required=True)
    builder.add_argument('--steps', type=int, default=30000,
                         help='Additional learner decisions per variant (rounded up to a rollout)')
    builder.add_argument('--modes', nargs='+', choices=MODES, default=['team', 'ffa'])
    reporter = sub.add_parser('report', help='Tabulate per-mode paired differences from screening output')
    reporter.add_argument('comparisons', nargs='+', type=Path)
    args = parser.parse_args()
    if args.command == 'report':
        print_report(args.comparisons)
        return
    if args.steps < 1:
        parser.error('--steps must be positive')
    manifest = prepare(args.base_config, args.base_run, args.out, args.steps, args.modes)
    print(json.dumps({'out': str(args.out), 'checkpoint': manifest['baseCheckpoint'],
                      'variants': {name: value['trainingCases'] for name, value in manifest['variants'].items()}},
                     ensure_ascii=False))


if __name__ == '__main__':
    main()
