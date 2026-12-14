"""Prepare development suites, reuse checked baselines and compare paired reports.

Run from the repository root. Actual games use the existing sns_ai.evaluate CLI.
No game processes, training assets or release certifications are changed here.
"""
from __future__ import annotations

import argparse
from collections import Counter
import copy
import hashlib
import json
from pathlib import Path

import numpy as np

from sns_ai.experiment import (DECISION_POLICY_ID, bundle_paths, evaluation_runtime_identity,
                               read_json, verify_source, write_json)
from sns_ai.rule_semantics import RuleSemantics
from sns_ai.tasks import evaluation_tasks, resolve_cases, scenario_catalog

MODES = ('duel', 'team', 'ffa')
SEATS = {'duel': 2, 'team': 4, 'ffa': 4}
# Extension contains ONLY 20 new clusters; compare combines it with screen.
STAGE_SEEDS = {'smoke': [21_000_101], 'screen': list(range(21_000_001, 21_000_021)),
               'extension': list(range(21_000_021, 21_000_041))}
POLICY = {'minimumPracticalGain': .05, 'regressionTolerance': .05,
          'longGameStepFraction': .8, 'bootstrapSamples': 5000, 'bootstrapSeed': 73197}


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                    separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def file_hash(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def check_seeds(seeds, metadata, acceptance_seeds):
    forbidden = set(metadata['developmentSeeds']) | set(acceptance_seeds)
    if forbidden.intersection(seeds) or any(lo <= s <= hi for s in seeds
                                           for lo, hi in metadata['trainingSeedRanges']):
        raise ValueError('Screening seeds overlap training, existing development or acceptance seeds')


def select_cases(catalog, training_cases, training_characters, profiles, count=20):
    """Balanced complexity quartiles, rare semantic coverage and balanced seats."""
    cases = resolve_cases(catalog, training_cases, unique=True)
    eligible = {}
    trained = set(training_characters)
    for case in cases:
        spec = catalog[case['scenarioId']]
        if case['split'] == 'train' and set(spec['characters'].values()) <= trained:
            eligible.setdefault(case['characterId'], []).append(case)
    eligible = {cid: rows for cid, rows in eligible.items()
                if all({r['seat'] for r in rows if r['mode'] == mode} == set(range(seats))
                       for mode, seats in SEATS.items())}
    if type(count) is not int or count < 1:
        raise ValueError('Character count must be a positive integer')
    if len(eligible) < count:
        raise ValueError(f'Insufficient eligible characters: requested {count}, found {len(eligible)}')
    ordered = sorted(eligible, key=lambda cid: (profiles[cid]['score'], cid))
    strata = [ordered[len(ordered) * i // 4:len(ordered) * (i + 1) // 4] for i in range(4)]
    frequency = Counter(c for cid in ordered for c in profiles[cid]['concepts'])
    covered, selected = set(), []
    while len(selected) < count:
        for stratum in strata:
            pool = [cid for cid in stratum if cid not in selected]
            if not pool:
                continue
            chosen = min(pool, key=lambda cid: (
                -sum(1 / frequency[c] for c in sorted(set(profiles[cid]['concepts']) - covered)), cid))
            selected.append(chosen)
            covered.update(profiles[chosen]['concepts'])
            if len(selected) == count:
                break
    result = []
    for mode in MODES:
        # Break the association between complexity quartile and seat number.
        for index, cid in enumerate(sorted(selected, key=lambda cid: fingerprint([mode, cid]))):
            choices = [r for r in eligible[cid] if r['mode'] == mode and r['seat'] == index % SEATS[mode]]
            result.append(min(choices, key=lambda r: fingerprint([r['scenarioId'], r['learnerId']])))
    return result, {'characters': selected, 'complexityQuartiles': strata,
                    'selectedProfiles': {cid: profiles[cid] for cid in selected},
                    'coveredConcepts': sorted(covered),
                    'uncoveredConcepts': sorted(set(frequency) - covered),
                    'selection': 'balanced complexity quartiles; inverse-frequency semantic coverage; balanced seats'}


def stage_settings(suite, stage):
    settings = {**copy.deepcopy(suite['settings']), 'seeds': suite['stageSeeds'][stage],
                'screeningSuiteId': suite['suiteId'], 'screeningStage': stage}
    if suite.get('screeningSuiteVersion') == 2:
        settings['episodeSchedule'] = copy.deepcopy(suite['stageSchedules'][stage])
    return settings


def broad_schedule(catalog, training_cases, training_characters, profiles):
    """Cover every trained character five times per mode over up to twenty seed clusters."""
    trained = set(training_characters)
    if not trained:
        raise ValueError('Screening requires at least one training character')
    eligible = [c for c in resolve_cases(catalog, training_cases, unique=True)
                if c['split'] == 'train' and c['characterId'] in trained
                and set(catalog[c['scenarioId']]['characters'].values()) <= trained]
    choices = {}
    for case in eligible:
        choices.setdefault((case['characterId'], case['mode'], case['seat']), []).append(case)
    for cid in sorted(trained):
        for mode, seats in SEATS.items():
            for seat in range(seats):
                group = choices.get((cid, mode, seat), [])
                # Five visits require three duel variants at most; with two
                # variants the third visit intentionally reuses one at a new seed.
                if len(group) < 2:
                    raise ValueError(f'Need two training-only variants for every seat: {cid}/{mode}/{seat}')
                group.sort(key=lambda c: c['scenarioId'])
    schedule = []
    for mode, seats in SEATS.items():
        ordered = sorted(trained, key=lambda cid: fingerprint([mode, cid]))
        for index, cid in enumerate(ordered):
            for visit in range(5):
                seat = (index + visit) % seats
                group = choices[cid, mode, seat]
                case = group[(visit // seats) % len(group)]
                # Five offsets cover every seed once per four characters;
                # remaining characters add at most one visit per seed/mode.
                schedule.append({'scenarioId': case['scenarioId'], 'learnerId': case['learnerId'],
                                 'seed': STAGE_SEEDS['screen'][(index + 4 * visit) % 20]})
    # Keep the startup probe bounded to twenty characters.
    smoke_cases, _ = select_cases(catalog, training_cases, training_characters, profiles,
                                 count=min(20, len(trained)))
    smoke = [{'scenarioId': c['scenarioId'], 'learnerId': c['learnerId'],
              'seed': STAGE_SEEDS['smoke'][0]} for c in smoke_cases]
    extension = [{**row, 'seed': STAGE_SEEDS['extension'][STAGE_SEEDS['screen'].index(row['seed'])]}
                 for row in schedule]
    schedules = {'smoke': smoke, 'screen': schedule, 'extension': extension}
    used = {(r['scenarioId'], r['learnerId']) for rows in schedules.values() for r in rows}
    cases = sorted((c for c in eligible if (c['scenarioId'], c['learnerId']) in used),
                   key=lambda c: (c['scenarioId'], c['learnerId']))
    concepts = sorted({concept for cid in trained for concept in profiles[cid]['concepts']})
    seed_counts = Counter(row['seed'] for row in schedule)
    selection = {'characters': sorted(trained), 'smokeCharacters': sorted({c['characterId'] for c in smoke_cases}),
                 'selectedProfiles': {cid: profiles[cid] for cid in sorted(trained)},
                 'coveredConcepts': concepts, 'uncoveredConcepts': [],
                 'visitsPerCharacterMode': 5, 'charactersPerSeedMode': len(trained) * 5 / len(seed_counts),
                 'charactersPerSeedModeRange': [min(seed_counts.values()) // len(MODES),
                                               max(seed_counts.values()) // len(MODES)],
                 'selection': 'all training characters; balanced sparse seed assignment; rotating seats and variants'}
    return cases, selection, schedules


def load_suite(directory, root):
    suite = read_json(directory / 'manifest.json')
    if suite.get('screeningSuiteVersion') not in (1, 2):
        raise ValueError('Not a development screening suite')
    if suite.get('suiteId') != fingerprint({k: v for k, v in suite.items() if k != 'suiteId'}):
        raise ValueError('Screening manifest was edited; create a new suite version')
    if suite['runtime'] != evaluation_runtime_identity(root):
        raise ValueError('Runtime/dependencies changed; prepare a new suite and reevaluate the baseline')
    for stage in suite['stageSeeds']:
        if read_json(directory / f'{stage}.json') != stage_settings(suite, stage):
            raise ValueError(f'Stage suite was edited: {stage}')
    return suite


def prepare(root, run, out):
    if out.exists():
        raise ValueError('Suite directory already exists; reuse it or choose a new path')
    manifest = verify_source(root, run, allow_workflow_changes=True, for_evaluation=True)
    content = read_json(run / 'assets/content.json')
    catalog = scenario_catalog(run / 'assets/scenarios', content)
    semantics = RuleSemantics(content)
    profiles = {}
    for character in content['characters']:
        profile = semantics.character(character)
        profiles[character.get('wikiId', character['id'])] = {
            'score': profile.score, 'concepts': sorted(profile.concepts)}
    config = manifest['config']
    cases, selection, schedules = broad_schedule(catalog, config['cases'], manifest['trainingCharacters'], profiles)
    acceptance = read_json(run / 'assets/acceptance-suite.json')['settings']
    check_seeds({s for seeds in STAGE_SEEDS.values() for s in seeds}, manifest, acceptance['seeds'])
    runtime = evaluation_runtime_identity(root)
    settings = {'suiteVersion': 1, 'purpose': 'developmentScreening',
                'cases': [{k: c[k] for k in ('scenarioId', 'learnerId', 'mode')} for c in cases],
                'opponents': ['rules', 'snapshot'], 'deterministic': True,
                'maximumLearnerSteps': config['evaluation']['maximumLearnerSteps'],
                'maximumKernelDecisions': config['maximumKernelDecisions'], 'decisionPolicy': DECISION_POLICY_ID,
                'screeningRuntimeSha256': fingerprint(runtime)}
    # Fewer than four characters cannot fill all twenty seeds in five visits.
    stage_seeds = {}
    for stage, seeds in STAGE_SEEDS.items():
        used_seeds = {row['seed'] for row in schedules[stage]}
        stage_seeds[stage] = [seed for seed in seeds if seed in used_seeds]
    suite = {'screeningSuiteVersion': 2, 'settings': settings, 'stageSchedules': schedules,
             'stageSeeds': stage_seeds, 'selection': selection, 'policy': POLICY,
             'sourceRun': str(run), 'contentSha256': fingerprint(content), 'runtime': runtime,
             'scenarioSha256': {sid: fingerprint(read_json(run / 'assets/scenarios' / (sid + '.json')))
                                for sid in sorted({c['scenarioId'] for c in cases})}}
    suite['suiteId'] = fingerprint(suite)
    out.mkdir(parents=True, exist_ok=False)
    write_json(out / 'manifest.json', suite)
    for stage in STAGE_SEEDS:
        write_json(out / f'{stage}.json', stage_settings(suite, stage))
    return suite


def validate_bundle(root, model, suite):
    model, run, metadata = bundle_paths(model)
    manifest = verify_source(root, run, allow_workflow_changes=True, for_evaluation=True)
    content = read_json(run / 'assets/content.json')
    if fingerprint(content) != suite['contentSha256']:
        raise ValueError('Model content differs from screening suite')
    for sid, expected in suite['scenarioSha256'].items():
        if fingerprint(read_json(run / 'assets/scenarios' / (sid + '.json'))) != expected:
            raise ValueError(f'Screening scenario changed: {sid}')
    if manifest['config']['maximumKernelDecisions'] != suite['settings']['maximumKernelDecisions']:
        raise ValueError('Kernel decision limit differs from screening suite')
    acceptance = read_json(run / 'assets/acceptance-suite.json')['settings']
    check_seeds({s for seeds in suite['stageSeeds'].values() for s in seeds}, metadata, acceptance['seeds'])
    catalog = scenario_catalog(run / 'assets/scenarios', content)
    cases = resolve_cases(catalog, suite['settings']['cases'], unique=True)
    trained = set(metadata['trainingCharacters'])
    if any(c['split'] != 'train' or not set(catalog[c['scenarioId']]['characters'].values()) <= trained
           for c in cases):
        raise ValueError('Screening must use training characters only, in every role')
    return model, metadata, cases


def episode_key(row):
    return row['scenarioId'], row['learnerId'], row['seed'], row['opponent']


def validate_report(report, settings, model_sha, opponent_sha, runtime):
    if report.get('evaluationVersion') != 3 or report.get('modelIdentity', {}).get('modelSha256') != model_sha:
        raise ValueError('Screening report model identity/version mismatch')
    # These are written by evaluate_model, NOT inferred from current source files.
    if (report.get('executionIdentity') != runtime
            or report['modelIdentity'].get('executionIdentity') != runtime
            or fingerprint(runtime) != settings['screeningRuntimeSha256']):
        raise ValueError('Report lacks matching execution provenance; legacy reports cannot be cached')
    actual = report.get('settings', {})
    if any(actual.get(k) != v for k, v in settings.items()):
        raise ValueError('Screening report settings mismatch')
    if actual.get('opponentModel', {}).get('sha256') != opponent_sha:
        raise ValueError('Screening report opponent mismatch')
    expected = {episode_key(row) for _, row in evaluation_tasks(settings)}
    rows = report.get('episodes', [])
    if len(rows) != len(expected) or {episode_key(r) for r in rows} != expected:
        raise ValueError('Screening report has missing, duplicate or unexpected episodes')
    cases = {(c['scenarioId'], c['learnerId']): c for c in settings['cases']}
    for row in rows:
        case = cases[row['scenarioId'], row['learnerId']]
        if any(row.get(k) != case[k] for k in ('mode', 'seat', 'characterId', 'split', 'generalization')):
            raise ValueError('Screening episode role metadata mismatch')
        if row.get('reward') not in (-1, 0, 1):
            raise ValueError('Invalid outcome reward')


def quality(report, policy):
    rows = report['episodes']
    failures = sum(r.get('reason') == 'technicalFailure' for r in rows)
    truncated = sum(bool(r['truncated']) for r in rows)
    unfinished = sum(not r['terminated'] for r in rows)
    return {'episodes': len(rows), 'technicalFailures': failures, 'truncated': truncated,
            'truncationRate': truncated / len(rows), 'unfinished': unfinished,
            'longGameRate': sum(r['learnerSteps'] >= policy['longGameStepFraction'] *
                               report['settings']['maximumLearnerSteps'] for r in rows) / len(rows),
            'valid': not (failures or truncated or unfinished)}


def paired_metric(candidate, baseline, seeds, modes, opponent, policy):
    left = {episode_key(r): r for r in candidate if r['mode'] in modes and r['opponent'] == opponent}
    right = {episode_key(r): r for r in baseline if r['mode'] in modes and r['opponent'] == opponent}
    if not left or left.keys() != right.keys():
        raise ValueError('Paired comparison requires identical nonempty episodes')
    values, candidate_means, baseline_means = [], [], []
    for seed in seeds:
        a, b = [], []
        for mode in modes:
            keys = [key for key, row in left.items() if row['seed'] == seed and row['mode'] == mode]
            if not keys:
                raise ValueError('Missing seed/mode stratum')
            a.append(np.mean([left[k]['reward'] for k in keys]))
            b.append(np.mean([right[k]['reward'] for k in keys]))
        candidate_means.append(float(np.mean(a)))
        baseline_means.append(float(np.mean(b)))
        values.append(candidate_means[-1] - baseline_means[-1])
    rng = np.random.default_rng(policy['bootstrapSeed'])
    samples = rng.choice(values, size=(policy['bootstrapSamples'], len(values)), replace=True).mean(axis=1)
    return {'pairedMeanDifference': float(np.mean(values)),
            'candidateMeanReward': float(np.mean(candidate_means)),
            'baselineMeanReward': float(np.mean(baseline_means)),
            'bootstrap95CI': list(map(float, np.quantile(samples, [.025, .975]))),
            'seedClusters': len(seeds), 'episodesPaired': len(left),
            'weighting': 'equal modes within each seed; equal seed clusters'}


def combine_reports(first, extension):
    a, b = copy.deepcopy(first['settings']), copy.deepcopy(extension['settings'])
    for settings in (a, b):
        settings.pop('seeds')
        settings.pop('screeningStage')
        settings.pop('episodeSchedule', None)
        settings['opponentModel'].pop('path', None)
    if (a != b or first['modelIdentity'] != extension['modelIdentity']
            or first['executionIdentity'] != extension['executionIdentity']):
        raise ValueError('Extension changes model, runtime or paired conditions')
    if set(first['settings']['seeds']) & set(extension['settings']['seeds']):
        raise ValueError('Extension must contain only NEW seed clusters')
    result = copy.deepcopy(first)
    result['settings']['seeds'] += extension['settings']['seeds']
    result['settings']['screeningStage'] = 'combined'
    if 'episodeSchedule' in result['settings']:
        result['settings']['episodeSchedule'] += extension['settings']['episodeSchedule']
    result['episodes'] += extension['episodes']
    return result


def compare(candidate, baseline, suite, stage):
    # CLI validates reports against actual bundles, runtime and frozen stage coverage.
    a, b = copy.deepcopy(candidate['settings']), copy.deepcopy(baseline['settings'])
    for settings in (a, b):
        settings['opponentModel'].pop('path', None)
    if a != b:
        raise ValueError('Candidate and baseline settings differ')
    policy = suite['policy']
    checks = {name: quality(report, policy) for name, report in [('candidate', candidate), ('baseline', baseline)]}
    result = {'purpose': 'developmentScreening', 'strengthCertified': False, 'stage': stage,
              'suiteId': suite['suiteId'], 'quality': checks, 'comparisons': {}, 'policy': policy,
              'intervalInterpretation': 'exploratory; reused development set; not independent acceptance'}
    if not all(q['valid'] for q in checks.values()):
        return {**result, 'decision': 'investigate', 'reason': 'technical failure, truncation or unfinished game'}
    if stage == 'smoke':
        return {**result, 'decision': 'smokePassed', 'reason': 'execution checked; no strength conclusion'}
    metrics = result['comparisons']
    for opponent in ('snapshot', 'rules'):
        for name, modes in [('macro', MODES), *((mode, (mode,)) for mode in MODES)]:
            metrics[f'{opponent}/{name}'] = paired_metric(candidate['episodes'], baseline['episodes'],
                candidate['settings']['seeds'], modes, opponent, policy)
    primary = metrics['snapshot/macro']
    tolerance = policy['regressionTolerance']
    regression = any(m['bootstrap95CI'][1] < -tolerance for m in metrics.values())
    no_observed_regression = all(m['pairedMeanDifference'] >= -tolerance for m in metrics.values())
    if regression:
        decision, reason = 'reject', 'clear regression beyond the predeclared tolerance'
    elif (primary['pairedMeanDifference'] >= policy['minimumPracticalGain']
          and primary['bootstrap95CI'][0] > 0 and no_observed_regression):
        decision, reason = 'advanceToAcceptance', 'practical snapshot gain; no observed material regression'
    else:
        decision, reason = 'inconclusive', 'insufficient gain or uncertain regression; do not claim improvement'
    return {**result, 'decision': decision, 'reason': reason}


def checked_report(root, suite, stage, path, model, opponent):
    model, metadata, cases = validate_bundle(root, model, suite)
    opponent, opponent_meta, _ = validate_bundle(root, opponent, suite)
    if any(metadata[k] != opponent_meta[k] for k in ('encoder', 'registry')):
        raise ValueError('Model and opponent encoder/registry differ')
    report = read_json(path)
    settings = stage_settings(suite, stage)
    settings['cases'] = cases
    validate_report(report, settings, file_hash(model), file_hash(opponent), suite['runtime'])
    if report.get('encoder') != metadata['encoder']:
        raise ValueError('Report encoder differs from checkpoint')
    return report


def reuse_baseline(root, suite, stage, source, model, opponent, out):
    if out.exists():
        raise ValueError('Reuse destination already exists; use a new output path')
    report = checked_report(root, suite, stage, source, model, opponent)
    if not quality(report, suite['policy'])['valid']:
        raise ValueError('Baseline contains failures or unfinished games; investigate first')
    report['cacheReuse'] = {'source': str(source.resolve()), 'sourceSha256': file_hash(source)}
    write_json(out, report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    init = commands.add_parser('prepare', help='Freeze smoke, screen and NEW-seed extension suites')
    init.add_argument('--run', type=Path, required=True)
    init.add_argument('--out', type=Path, required=True)
    for command in ('check-model', 'reuse-baseline', 'compare'):
        sub = commands.add_parser(command)
        sub.add_argument('--suite', type=Path, required=True, help='Prepared suite directory')
        sub.add_argument('--stage', choices=STAGE_SEEDS, default='screen')
        if command in ('check-model', 'reuse-baseline'):
            sub.add_argument('--model', type=Path, required=True)
        else:
            sub.add_argument('--candidate', type=Path, required=True)
            sub.add_argument('--baseline', type=Path, required=True)
            sub.add_argument('--additional-candidate', type=Path)
            sub.add_argument('--additional-baseline', type=Path)
        if command == 'reuse-baseline':
            sub.add_argument('--cached', type=Path, required=True)
        if command != 'check-model':
            sub.add_argument('--opponent', type=Path, required=True)
            sub.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    root = Path.cwd().resolve()
    if args.command == 'prepare':
        suite = prepare(root, args.run.resolve(), args.out)
        print(json.dumps({'suite': str(args.out), 'characters': len(suite['selection']['characters']),
                          'cases': len(suite['settings']['cases']), 'gamesPerModel': {
                              stage: len(evaluation_tasks(stage_settings(suite, stage)))
                              for stage in suite['stageSeeds']}}, ensure_ascii=False))
        return
    suite = load_suite(args.suite, root)
    if args.command == 'check-model':
        model, _, cases = validate_bundle(root, args.model, suite)
        print(json.dumps({'model': str(model), 'suiteId': suite['suiteId'],
                          'games': len(evaluation_tasks(stage_settings(suite, args.stage)))}))
    elif args.command == 'reuse-baseline':
        reuse_baseline(root, suite, args.stage, args.cached, args.model, args.opponent, args.out)
        print(f'Reused validated baseline without running games: {args.out}')
    else:
        if args.stage == 'extension':
            parser.error('Compare extension together with screen using --additional-candidate/--additional-baseline')
        if bool(args.additional_candidate) != bool(args.additional_baseline):
            parser.error('Both additional reports are required')
        if args.additional_candidate and args.stage != 'screen':
            parser.error('Only the screen stage accepts an extension')
        if args.out.exists():
            raise ValueError('Comparison output already exists')
        reports, sources = [], {}
        for name in ('candidate', 'baseline'):
            path = getattr(args, name)
            model = Path(read_json(path)['modelIdentity']['model'])
            report = checked_report(root, suite, args.stage, path, model, args.opponent)
            sources[name] = file_hash(path)
            extra = getattr(args, 'additional_' + name)
            if extra:
                report = combine_reports(report, checked_report(root, suite, 'extension', extra, model, args.opponent))
                sources['additional_' + name] = file_hash(extra)
            reports.append(report)
        result = compare(*reports, suite, 'combined' if args.additional_candidate else args.stage)
        result.update(sourceReportSha256=sources, candidateModel=reports[0]['modelIdentity'],
                      baselineModel=reports[1]['modelIdentity'])
        write_json(args.out, result)
        print(json.dumps({'decision': result['decision'], 'reason': result['reason']}, ensure_ascii=False))


if __name__ == '__main__':
    main()
