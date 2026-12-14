"""Independent offline acceptance. Run python -m sns_ai.acceptance --help."""
from __future__ import annotations

import argparse
from collections import defaultdict
from pathlib import Path

import torch
from sb3_contrib import MaskablePPO

from .acceptance_stats import POLICY, PROFILES, compare, markdown
from .evaluate import evaluate_model, require_completed_episode
from .experiment import (ACCEPTANCE_SEEDS, DECISION_POLICY_ID, bundle_paths,
                         evaluation_runtime_identity, read_json, verify_source, write_json)
from .screening import STAGE_SEEDS, file_hash, fingerprint
from .tasks import evaluation_tasks, resolve_cases, scenario_catalog

STAGES = ('initial', 'extension')
N = POLICY['seedsPerStage']
SEEDS = {stage: list(range(22_000_001 + i * N, 22_000_001 + (i + 1) * N))
         for i, stage in enumerate(STAGES)}
PROVENANCE = ('trainingCharacters', 'trainingSeedRanges', 'developmentSeeds')


class Incompatible(ValueError):
    """A frozen model, suite or runtime does not match this comparison."""


def schedule(catalog, training_cases, trained, profile):
    """Rotate seats and variants; cover every held-out learner on every seed."""
    modes = PROFILES[profile]
    raw = [{k: c[k] for k in ('scenarioId', 'learnerId')} for c in training_cases if c['mode'] in modes]
    held = set()
    for sid, spec in catalog.items():
        if spec['split'] == 'holdout':
            held.update(spec['heldOutCharacters'])
            if spec['mode'] in modes:
                raw.extend({'scenarioId': sid, 'learnerId': learner}
                           for learner, cid in spec['characters'].items() if cid in spec['heldOutCharacters'])
    if not held or held.intersection(trained):
        raise Incompatible('Require independent held-out characters')
    if len(trained) < 2:
        raise Incompatible('Two training characters are needed to fill alternating seed groups')
    groups = defaultdict(lambda: defaultdict(list))
    for case in resolve_cases(catalog, raw, unique=True):
        spec = catalog[case['scenarioId']]
        if case['mode'] == 'team':
            teams = spec['teamIds']
            if list(teams.values()).count(teams[case['learnerId']]) < 2:
                raise Incompatible('Team acceptance requires an allied seat')
        if case['split'] == 'holdout' and case['generalization'] not in ('seenMechanisms', 'novelMechanisms'):
            raise Incompatible('Missing holdout mechanism classification')
        groups[case['mode'], case['characterId']][case['seat']].append(case)
    selected, stages = {}, {s: [] for s in STAGES}
    for mode in modes:
        # Assign the same training characters to a given seed in all modes.
        # Holdouts are separate so they cannot unbalance the alternating halves.
        for index, cid in enumerate(sorted(trained, key=fingerprint) + sorted(held, key=fingerprint)):
            seats = groups[mode, cid]
            if not seats:
                raise Incompatible(f'Reference run lacks {mode} cases for {cid}')
            variants = [sorted(rows, key=lambda c: c['scenarioId']) for _, rows in sorted(seats.items())]
            for i, stage in enumerate(STAGES):
                for j, seed in enumerate(SEEDS[stage]):
                    # Alternating halves balance seed sizes. Holdouts always get all 20.
                    if cid not in held and (index + j + i) % 2:
                        continue
                    visit = (N * i + j) if cid in held else (N * i + j) // 2
                    choices = variants[(index + visit) % len(variants)]
                    case = choices[(visit // len(variants)) % len(choices)]
                    key = case['scenarioId'], case['learnerId']
                    selected[key] = case
                    stages[stage].append({'scenarioId': key[0], 'learnerId': key[1], 'seed': seed})
        if not any(c['mode'] == mode and c['generalization'] == 'seenMechanisms'
                   and c['split'] == 'holdout' for c in selected.values()):
            raise Incompatible(f'No seen-mechanism holdout in {mode}')
    return [selected[k] for k in sorted(selected)], stages


def stage_settings(suite, stage):
    return {**suite['settings'], 'acceptanceSuiteId': suite['suiteId'], 'acceptanceStage': stage,
            'episodeSchedule': suite['schedules'][stage], 'seeds': SEEDS[stage]}


def _check_independence(manifest, held):
    if set(manifest['trainingCharacters']).intersection(held):
        raise Incompatible('Held-out character used in training or an ancestor')
    forbidden = set(ACCEPTANCE_SEEDS).union(*STAGE_SEEDS.values(), manifest['developmentSeeds'])
    seeds = set().union(*SEEDS.values())
    if seeds.intersection(forbidden) or any(lo <= s <= hi for lo, hi in manifest['trainingSeedRanges'] for s in seeds):
        raise Incompatible('Acceptance seeds overlap training, development or prior evaluation seeds')


def _source(root, run):
    manifest = verify_source(root, run, allow_workflow_changes=True, for_evaluation=True)
    if manifest['config'].get('validationOnly'):
        raise Incompatible('Validation-only runs cannot be used for release')
    return manifest


def _bundle(root, path, suite, *, opponent=False):
    model, run, meta = bundle_paths(path)
    manifest = _source(root, run)
    config, assets = manifest['config'], manifest['assets']
    _check_independence(manifest, suite['heldOutCharacters'])
    if (any(meta[k] != manifest[k] for k in PROVENANCE) or meta['registry'] != assets['registry']
            or meta.get('algorithm', 'ppo') != config.get('algorithm', 'ppo')):
        raise Incompatible('Checkpoint provenance differs from frozen run')
    if fingerprint(assets['content']) != suite['contentSha256'] or fingerprint(meta['registry']) != suite['registrySha256']:
        raise Incompatible('Different content or registry')
    if opponent:
        if meta['modelSha256'] != suite['opponentSha256']:
            raise Incompatible('Frozen opponent changed')
    else:
        if config['maximumKernelDecisions'] != suite['settings']['maximumKernelDecisions']:
            raise Incompatible('Kernel decision limit differs')
        if manifest['trainingCharacters'] != suite['trainingCharacters']:
            raise Incompatible('Training roster differs from reference')
        scenarios = {doc['id']: doc for doc in assets['scenarios'].values()}
        if len(scenarios) != len(assets['scenarios']):
            raise Incompatible('Duplicate scenario IDs')
        for sid, digest in suite['scenarioSha256'].items():
            if fingerprint(scenarios.get(sid)) != digest:
                raise Incompatible(f'Scenario differs from reference: {sid}')
    return model, run, meta, config


def prepare(root, run, profile, opponent, out):
    if out.exists():
        raise FileExistsError(out)
    manifest = _source(root, run)
    assets, config = manifest['assets'], manifest['config']
    catalog = scenario_catalog(run / 'assets/scenarios', assets['content'])
    cases, schedules = schedule(catalog, manifest['resolvedCases'], manifest['trainingCharacters'], profile)
    runtime = evaluation_runtime_identity(root)
    settings = {'suiteVersion': 2, 'purpose': 'independentAcceptance', 'acceptanceProfile': profile,
                'cases': cases, 'opponents': ['rules', 'random', 'snapshot'], 'deterministic': True,
                'maximumLearnerSteps': config['evaluation']['maximumLearnerSteps'],
                'maximumKernelDecisions': config['maximumKernelDecisions'], 'decisionPolicy': DECISION_POLICY_ID,
                'acceptanceRuntimeSha256': fingerprint(runtime)}
    if 'team' in PROFILES[profile]:
        settings['teammates'] = ['shared', 'rules']
        for case in cases:
            case['hasTeammate'] = case['mode'] == 'team'
    ids = {c['scenarioId'] for c in cases}
    suite = {'acceptanceSuiteVersion': 2, 'settings': settings, 'schedules': schedules, 'stageSeeds': SEEDS,
             'policy': POLICY, 'runtime': runtime, 'trainingCharacters': manifest['trainingCharacters'],
             'heldOutCharacters': sorted({c['characterId'] for c in cases if c['split'] == 'holdout'}),
             'contentSha256': fingerprint(assets['content']), 'registrySha256': fingerprint(assets['registry']),
             'scenarioSha256': {doc['id']: fingerprint(doc) for doc in assets['scenarios'].values() if doc['id'] in ids},
             'opponentSha256': bundle_paths(opponent)[2]['modelSha256']}
    _check_independence(manifest, suite['heldOutCharacters'])
    _bundle(root, opponent, suite, opponent=True)
    suite['suiteId'] = fingerprint(suite)
    write_json(out, suite)
    return suite


def checked_rows(report, settings, identity, opponent_sha):
    """Require the exact matrix, including teammate policy, before pairing or reuse."""
    actual = dict(report['settings'])
    opponent = actual.pop('opponentModel', {})
    if (report.get('evaluationVersion') != 3 or actual != settings
            or opponent.get('sha256') != opponent_sha or report.get('modelIdentity') != identity
            or report.get('executionIdentity') != identity['executionIdentity']):
        raise ValueError('Cached evaluation identity, runtime or settings mismatch')
    expected = [task for _, task in evaluation_tasks(settings)]
    rows = report['episodes']
    if len(rows) != len(expected):
        raise ValueError('Incomplete acceptance matrix')
    for task, row in zip(expected, rows):
        if (any(row.get(k) != v for k, v in task.items())
                or row.get('teammate') != task.get('teammate') or 'seatPolicies' in row):
            raise ValueError('Unexpected or duplicate episode, seat, split or teammate')
        require_completed_episode(row)
    return rows


def evaluate_stage(root, bundle, opponent, suite, stage, cache, workers):
    model, run, meta, config = bundle
    settings = stage_settings(suite, stage)
    identity = {'modelSha256': meta['modelSha256'], 'checkpointSha256': fingerprint(meta),
                'experimentSha256': file_hash(run / 'run.json'),
                'executionIdentity': suite['runtime']}
    directory = cache / suite['suiteId'] / fingerprint(identity)
    path = directory / f'{stage}.json'
    progress = directory / f'{stage}.progress.json'
    reused = path.exists()
    if reused:
        report = read_json(path)
        if report.pop('reportSha256') != fingerprint(report):
            raise ValueError(f'Cached report changed: {path}')
    else:
        policy = MaskablePPO.load(model, device='cpu')
        report = evaluate_model(policy, root, run, config, meta, settings, model_identity=identity,
                                opponent_checkpoint=opponent, workers=workers, worker_threads=1,
                                progress_path=progress, resume=progress.exists())
        # The progress journal retains detailed traces. Keep the reusable report compact.
        episodes = [{k: v for k, v in row.items() if k not in ('decisionTrace', 'targetCounts', 'gameMetrics')}
                    for row in report['episodes']]
        report = {k: report[k] for k in ('evaluationVersion', 'settings', 'modelIdentity', 'executionIdentity')}
        report['episodes'] = episodes
    rows = checked_rows(report, settings, identity, suite['opponentSha256'])
    if not reused:
        if (_bundle(root, model, suite) != bundle or file_hash(opponent) != suite['opponentSha256']
                or file_hash(run / 'run.json') != identity['experimentSha256']):
            raise Incompatible('Experiment changed during evaluation')
        write_json(path, {**report, 'reportSha256': fingerprint(report)})
    return rows, {'path': str(path.resolve()), 'sha256': file_hash(path), 'reused': reused}


def load_suite(root, path):
    suite = read_json(path)
    if (not isinstance(suite, dict) or suite.get('acceptanceSuiteVersion') != 2 or suite.get('policy') != POLICY
            or suite.get('stageSeeds') != SEEDS
            or suite.get('suiteId') != fingerprint({k: v for k, v in suite.items() if k != 'suiteId'})):
        raise Incompatible('Unsupported or modified acceptance manifest')
    if suite['runtime'] != evaluation_runtime_identity(root):
        raise Incompatible('Runtime changed since suite preparation')
    settings = suite['settings']
    modes = PROFILES[settings['acceptanceProfile']]
    if (settings.get('purpose') != 'independentAcceptance' or settings.get('deterministic') is not True
            or settings.get('opponents') != ['rules', 'random', 'snapshot']
            or settings.get('teammates') != (['shared', 'rules'] if 'team' in modes else None)
            or {case['mode'] for case in settings['cases']} != set(modes)
            or {case['scenarioId'] for case in settings['cases']} != set(suite['scenarioSha256'])):
        raise Incompatible('Acceptance matrix differs from profile')
    for stage in STAGES:
        evaluation_tasks(stage_settings(suite, stage))
    return suite


def preflight(root, args):
    suite = load_suite(root, args.suite)
    opponent = _bundle(root, args.opponent_model, suite, opponent=True)
    bundles = {role: _bundle(root, getattr(args, role), suite) for role in ('candidate', 'baseline')}
    for _, _, meta, _ in bundles.values():
        if meta['encoder'] != opponent[2]['encoder']:
            raise Incompatible('Encoder differs from frozen opponent')
    return suite, bundles, opponent[0]


def run_comparison(root, args):
    result = {'acceptanceVersion': 3, 'liveRoomEligible': False, 'fullContentCertified': False,
              'passed': False, 'strengthCertified': False, 'stages': []}
    try:
        suite, bundles, opponent = preflight(root, args)
    except (ValueError, KeyError, TypeError, OSError) as exc:
        return {**result, 'decision': 'incompatible', 'reasons': [str(exc)]}

    profile = suite['settings']['acceptanceProfile']
    result.update(acceptanceProfile=profile, suiteId=suite['suiteId'], policy=suite['policy'],
                  opponentSha256=suite['opponentSha256'],
                  weighting='Equal modes within each seed, equal seed clusters',
                  models={role: {'path': str(path), 'sha256': meta['modelSha256'],
                                 'algorithm': config.get('algorithm', 'ppo')}
                          for role, (path, _, meta, config) in bundles.items()})
    rows = {role: [] for role in bundles}
    try:
        for look, stage in enumerate(STAGES, 1):
            evidence = {'stage': stage, 'seeds': SEEDS[stage]}
            result['stages'].append(evidence)
            for role, bundle in bundles.items():
                new, evidence[role] = evaluate_stage(root, bundle, opponent, suite, stage, args.cache, args.workers)
                rows[role].extend(new)
            stats = compare(rows['candidate'], rows['baseline'], profile, look)
            evidence.update({k: stats[k] for k in ('decision', 'failedGates', 'uncertainGates')})
            evidence['primary'] = stats['comparisons']['primary']
            if stats['decision'] != 'inconclusive' or args.initial_only:
                break
        if preflight(root, args) != (suite, bundles, opponent):
            raise Incompatible('Suite or model changed during acceptance')
    except (ValueError, KeyError, TypeError, OSError, RuntimeError) as exc:
        return {**result, 'decision': 'incompatible' if isinstance(exc, Incompatible) else 'invalid',
                'reasons': [str(exc)]}

    passed = stats['decision'] == 'accepted'
    return {**result, **stats, 'passed': passed, 'strengthCertified': passed,
            'extensionAvailable': stats['decision'] == 'inconclusive' and look == 1,
            'reasons': stats['failedGates'] + stats['uncertainGates']}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    init = commands.add_parser('prepare', help='Freeze an independent reference suite')
    init.add_argument('--run', type=Path, required=True, help='Reference curriculum experiment')
    init.add_argument('--profile', choices=PROFILES, required=True)
    run = commands.add_parser('compare', help='Evaluate both checkpoints and reuse matching cache entries')
    run.add_argument('--suite', type=Path, required=True)
    run.add_argument('--candidate', type=Path, required=True)
    run.add_argument('--baseline', type=Path, required=True)
    run.add_argument('--workers', type=int, default=1)
    run.add_argument('--initial-only', action='store_true', help='Defer extension until a later compare')
    run.add_argument('--cache', type=Path, default=Path('ai/reports/acceptance-cache'))
    for command in (init, run):
        command.add_argument('--opponent-model', type=Path, required=True)
        command.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    root = Path.cwd().resolve()
    if args.out.exists():
        parser.error('Output exists; choose a new file')
    if args.command == 'prepare':
        suite = prepare(root, args.run, args.profile, args.opponent_model, args.out)
        print({'suiteId': suite['suiteId'], 'episodesPerModelPerStage':
               len(evaluation_tasks(stage_settings(suite, 'initial')))})
        return
    if args.workers < 1:
        parser.error('--workers must be positive')
    summary = args.out.with_suffix('.md')
    if summary == args.out or summary.exists():
        parser.error('Choose a new JSON path with an unused .md companion path')
    torch.set_num_threads(1)
    result = run_comparison(root, args)
    write_json(args.out, result)
    summary.write_text(markdown(result), encoding='utf-8')
    print({k: result[k] for k in ('decision', 'reasons')})
    if not result['passed']:
        raise SystemExit(1 if result['decision'] in ('inconclusive', 'rejected') else 2)


if __name__ == '__main__':
    main()
