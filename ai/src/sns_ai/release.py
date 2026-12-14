"""Fail-closed model acceptance using paired independent evaluation reports."""
from __future__ import annotations

import argparse
import hashlib
from pathlib import Path

import numpy as np

from .experiment import bundle_paths, read_json, write_json, verify_source
from .tasks import scenario_catalog, resolve_cases


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def paired_difference(candidate, baseline, *, minimum_clusters=20):
    key = lambda r: (r['scenarioId'], r['learnerId'], r['seed'], r['opponent'])
    def index(rows):
        result = {key(r): r for r in rows}
        if len(result) != len(rows):
            raise ValueError('Duplicate paired evaluation episode')
        return result
    left, right = index(candidate), index(baseline)
    if not left or left.keys() != right.keys():
        return {'passed': False, 'reason': 'missing or unmatched paired episodes'}
    if any(not r['terminated'] or r['truncated'] for r in [*left.values(), *right.values()]):
        return {'passed': False, 'reason': 'paired group includes truncation or unfinished games'}
    clusters = {}
    for k, row in left.items():
        clusters.setdefault(row['seed'], []).append(row['reward'] - right[k]['reward'])
    values = [float(np.mean(v)) for v in clusters.values()]
    if len(values) < minimum_clusters:
        return {'passed': False, 'reason': 'insufficient independent seed clusters', 'clusters': len(values)}
    rng = np.random.default_rng(73197)
    means = rng.choice(values, size=(5000, len(values)), replace=True).mean(axis=1)
    return {'passed': True, 'clusters': len(values), 'pairedMeanDifference': float(np.mean(values)),
            'bootstrap95CI': list(map(float, np.quantile(means, [.025, .975])))}


def _role_diagnostic(report):
    settings = report.get('settings', {})
    return (settings.get('sampleSeats') or 'teammates' in settings
            or any('teammate' in row or 'seatPolicies' in row for row in report.get('episodes', [])))


def acceptance(candidate, baseline, thresholds, acceptance_suite=None):
    reasons, comparisons = [], {}
    rows, old = candidate.get('episodes', []), baseline.get('episodes', [])
    if _role_diagnostic(candidate) or _role_diagnostic(baseline):
        return {'acceptanceVersion': 2, 'passed': False, 'reasons': ['independent role matrix is diagnostic only'],
                'comparisons': {}, 'thresholds': thresholds, 'liveRoomEligible': False}
    minimum = thresholds['minimumSeedClusters']
    if candidate.get('evaluationVersion') != 3 or baseline.get('evaluationVersion') != 3:
        reasons.append('evaluation v3 reports required')
    for name in ('deterministic', 'seeds', 'opponents', 'opponentModel', 'maximumKernelDecisions', 'maximumLearnerSteps', 'cases', 'decisionPolicy'):
        if candidate.get('settings', {}).get(name) != baseline.get('settings', {}).get(name):
            reasons.append(f'paired settings differ: {name}')

    frozen_settings = acceptance_suite.get('settings', {}) if acceptance_suite else {}
    suite_fields = ('suiteVersion', 'cases', 'seeds', 'opponents', 'deterministic',
                    'maximumLearnerSteps', 'maximumKernelDecisions', 'decisionPolicy')
    if not acceptance_suite or acceptance_suite.get('acceptanceSuiteVersion') != 1:
        reasons.append('frozen acceptance suite is missing or unsupported')
    else:
        for report_name, report in (('candidate', candidate), ('baseline', baseline)):
            settings = report.get('settings', {})
            if any(settings.get(name) != frozen_settings.get(name) for name in suite_fields):
                reasons.append(f'{report_name} settings differ from the frozen acceptance suite')
        try:
            expected_keys = {(case['scenarioId'], case['learnerId'], seed, opponent)
                             for case in frozen_settings['cases']
                             for seed in frozen_settings['seeds']
                             for opponent in frozen_settings['opponents']}
            for report_name, report in (('candidate', candidate), ('baseline', baseline)):
                episodes = report.get('episodes', [])
                actual_keys = {(r['scenarioId'], r['learnerId'], r['seed'], r['opponent']) for r in episodes}
                if len(actual_keys) != len(episodes) or actual_keys != expected_keys:
                    reasons.append(f'{report_name} episodes do not match the frozen acceptance suite')
        except (KeyError, TypeError):
            reasons.append('frozen acceptance suite is malformed')

    opponents = set(candidate.get('settings', {}).get('opponents', []))
    if opponents != {'rules', 'random', 'snapshot'}:
        reasons.append('rules, random and a fixed snapshot opponent are required')
    if not candidate.get('settings', {}).get('opponentModel', {}).get('sha256'):
        reasons.append('frozen opponent identity is missing')
    for report in (candidate, baseline):
        ranges = report.get('trainingSeedRanges', [report.get('trainingSeedRange', [0, 2147483647])])
        dev = set(report.get('developmentSeeds', []))
        if any(any(lo <= r['seed'] <= hi for lo, hi in ranges) or r['seed'] in dev for r in report.get('episodes', [])):
            reasons.append('evaluation is not independent of training/development seeds')
        if not report.get('modelIdentity', {}).get('modelSha256'):
            reasons.append('report lacks model identity')
        trained = set(report.get('trainingCharacters', []))
        if any(r.get('split') == 'holdout' and r.get('characterId') in trained for r in report.get('episodes', [])):
            reasons.append('character holdout leaked into training')
    expected = len(candidate.get('settings', {}).get('cases', [])) * len(candidate.get('settings', {}).get('seeds', [])) * len(opponents)
    if not rows or len(rows) != expected or any(not r['terminated'] or r['truncated'] for r in rows):
        reasons.append('acceptance suite is incomplete, truncated or failed')
    tests = {
        'overall': (lambda r: True, thresholds['overallLowerBound']),
        'ffaVsSnapshot': (lambda r: r['mode'] == 'ffa' and r['opponent'] == 'snapshot', thresholds['ffaSnapshotLowerBound']),
        'heldOutSeenMechanisms': (lambda r: r.get('split') == 'holdout' and r.get('generalization') == 'seenMechanisms',
                                 thresholds['holdoutLowerBound']),
    }
    required_seen_characters = (acceptance_suite or {}).get('requiredSeenMechanismCharacters', [])
    for character in sorted(required_seen_characters):
        tests[f'heldOutCharacter/{character}'] = (
            lambda r, character=character: r.get('characterId') == character and r.get('split') == 'holdout'
                and r.get('generalization') == 'seenMechanisms',
            thresholds['holdoutLowerBound'])
    for name, (select, lower) in tests.items():
        result = paired_difference([r for r in rows if select(r)], [r for r in old if select(r)], minimum_clusters=minimum)
        result['requiredLowerBound'] = lower
        if not result['passed'] or result['bootstrap95CI'][0] <= lower:
            reasons.append(f'{name} fails paired confidence threshold')
        comparisons[name] = result
    # Fully new mechanisms are reported separately, never relabeled as transfer.
    select = lambda r: r.get('generalization') == 'novelMechanisms'
    comparisons['novelMechanisms'] = paired_difference([r for r in rows if select(r)], [r for r in old if select(r)], minimum_clusters=minimum)
    for opponent in sorted(opponents):
        comparisons[f'vs/{opponent}'] = paired_difference([r for r in rows if r['opponent'] == opponent],
            [r for r in old if r['opponent'] == opponent], minimum_clusters=minimum)
    return {'acceptanceVersion': 2, 'passed': not reasons, 'reasons': reasons,
            'thresholds': thresholds, 'comparisons': comparisons,
            'liveRoomEligible': False, 'liveRoomNote': 'Offline acceptance only; live integration is a separate change'}


def record_training(root, run, model, *, trained, report=None, validation_only=False):
    """Publish availability separately from certification, even without evaluation."""
    import json
    encoder = read_json(Path(model).parent / 'checkpoint.json')['encoder']
    compatibility = {k: encoder[k] for k in ('numericObservationSchema', 'encoderVersion', 'actionSchema',
                                             'candidateFeatureSchema', 'policyArchitecture', 'candidateCapacity')}
    compatibility['encoderManifestSha256'] = hashlib.sha256(json.dumps(encoder, sort_keys=True).encode()).hexdigest()
    status = {'model': str(model), 'modelSha256': digest(model), 'trainedModelAvailable': bool(trained and not validation_only),
              'validationOnly': validation_only,
              'strengthCertified': False, 'modelStatus': ('validationOnly' if validation_only else
                  'trainedAwaitingIndependentAcceptance' if trained else 'untrained'),
              'compatibility': compatibility,
              'report': str(report) if report else None,
              'reportSha256': digest(report) if report and Path(report).is_file() else None}
    write_json(run / 'model-status.json', status)
    if trained and not validation_only:
        coverage_path = root / 'ai/coverage.json'
        coverage = read_json(coverage_path)
        coverage.update(trainedModelAvailable=True, modelStatus=status['modelStatus'], fullContentCertified=False,
                        strengthCertified=False, currentModel=status)
        coverage.setdefault('selfPlay', {})['strengthCertified'] = False
        write_json(coverage_path, coverage)
    return status


def verify_report(root, report):
    if _role_diagnostic(report):
        raise ValueError('Independent role matrix cannot replace the frozen acceptance suite')
    model, run, metadata = bundle_paths(report['modelIdentity']['model'])
    manifest = verify_source(root, run, allow_workflow_changes=True, for_evaluation=True)
    if report.get('importedRuntimeChanges', []) != manifest['importedRuntimeChanges']:
        raise ValueError('Evaluation runtime differs from the report; reevaluate both models')
    if report['modelIdentity']['modelSha256'] != digest(model) or report['encoder'] != metadata['encoder']:
        raise ValueError('Report, model bytes and compatibility metadata disagree')
    config = manifest['config']
    catalog = scenario_catalog(run / 'assets/scenarios', read_json(run / 'assets/content.json'))
    suite_path = run / 'assets/acceptance-suite.json'
    if not suite_path.is_file():
        raise ValueError('Experiment has no pre-frozen acceptance suite; retrain before release evaluation')
    acceptance_suite = read_json(suite_path)
    if acceptance_suite.get('acceptanceSuiteVersion') != 1:
        raise ValueError('Unsupported frozen acceptance suite')
    suite_settings = acceptance_suite.get('settings', {})
    for name in ('suiteVersion', 'seeds', 'opponents', 'deterministic', 'maximumLearnerSteps',
                 'maximumKernelDecisions', 'decisionPolicy'):
        if report.get('settings', {}).get(name) != suite_settings.get(name):
            raise ValueError(f'Report setting differs from frozen acceptance suite: {name}')
    characters = manifest['trainingCharacters']
    if (report.get('trainingCharacters') != characters
            or metadata.get('trainingCharacters') != characters
            or report.get('trainingSeedRanges') != manifest['trainingSeedRanges']
            or report.get('trainingSeedRange') != [config['trainingSeedStart'], config['trainingSeedStop']]
            or report.get('developmentSeeds') != manifest['developmentSeeds']):
        raise ValueError('Report training/holdout provenance differs from frozen experiment')
    raw_cases = [{k: v for k, v in case.items() if k in ('scenarioId', 'learnerId', 'mode')}
                 for case in report['settings']['cases']]
    resolved = resolve_cases(catalog, raw_cases, unique=True)
    if resolved != report['settings']['cases']:
        raise ValueError('Report case coverage differs from frozen scenario metadata')
    if resolved != suite_settings.get('cases'):
        raise ValueError('Report case coverage differs from the pre-frozen acceptance suite')

    required_holdout_cases, required_held_out, required_seen = set(), set(), set()
    for scenario_id, spec in catalog.items():
        if spec['split'] != 'holdout':
            continue
        held_out = set(spec['heldOutCharacters'])
        for learner_id, character_id in spec['characters'].items():
            if character_id not in held_out:
                continue
            required_holdout_cases.add((scenario_id, learner_id))
            required_held_out.add(character_id)
            if spec['generalization'] == 'seenMechanisms':
                required_seen.add(character_id)
    if (acceptance_suite.get('requiredHeldOutCases') != [list(key) for key in sorted(required_holdout_cases)]
            or acceptance_suite.get('requiredHeldOutCharacters') != sorted(required_held_out)
            or acceptance_suite.get('requiredSeenMechanismCharacters') != sorted(required_seen)):
        raise ValueError('Frozen acceptance suite does not describe all held-out roles')
    suite_case_keys = {(case['scenarioId'], case['learnerId']) for case in suite_settings.get('cases', [])}
    if not required_holdout_cases <= suite_case_keys:
        raise ValueError('Frozen acceptance suite omits held-out learner roles')
    cases = {(c['scenarioId'], c['learnerId']): c for c in resolved}
    expected = {(c['scenarioId'], c['learnerId'], seed, opponent) for c in resolved
                for seed in suite_settings['seeds'] for opponent in suite_settings['opponents']}
    actual = {(r['scenarioId'], r['learnerId'], r['seed'], r['opponent']) for r in report['episodes']}
    if actual != expected or len(actual) != len(report['episodes']):
        raise ValueError('Evaluation episodes are missing, duplicated or outside the frozen suite')
    opponent = report['settings'].get('opponentModel')
    if opponent and (not Path(opponent['path']).is_file() or digest(opponent['path']) != opponent['sha256']):
        raise ValueError('Frozen opponent bytes differ from report identity')
    for row in report['episodes']:
        case = cases.get((row['scenarioId'], row['learnerId']))
        if case is None or any(row.get(k) != case[k] for k in ('characterId', 'mode', 'seat', 'split', 'generalization')):
            raise ValueError('Episode role/split metadata differs from its frozen scenario')
    return model, run, metadata, acceptance_suite


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--candidate', type=Path, required=True)
    parser.add_argument('--baseline', type=Path, required=True)
    parser.add_argument('--thresholds', type=Path, help='Must equal the gates frozen before training')
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    candidate, baseline = read_json(args.candidate), read_json(args.baseline)
    model, run, metadata, candidate_suite = verify_report(Path.cwd(), candidate)
    if read_json(run / 'run.json')['config'].get('validationOnly', False):
        raise ValueError('Validation-only checkpoints cannot be published as available models')
    _, _, _, baseline_suite = verify_report(Path.cwd(), baseline)
    if candidate_suite != baseline_suite:
        raise ValueError('Candidate and baseline use different frozen acceptance suites')
    thresholds = read_json(run / 'assets/release-gates.json')
    if args.thresholds and read_json(args.thresholds) != thresholds:
        raise ValueError('Release gates differ from the thresholds frozen before training')
    result = acceptance(candidate, baseline, thresholds, candidate_suite)
    result.update(model=str(model), modelSha256=digest(model), encoder=metadata['encoder'],
                  candidateReportSha256=digest(args.candidate), baselineReportSha256=digest(args.baseline))
    result['acceptanceSuiteSha256'] = digest(run / 'assets/acceptance-suite.json')
    write_json(args.out, result)
    status = record_training(Path.cwd(), run, model, trained=True, report=args.out.resolve())
    status.update(strengthCertified=result['passed'],
                  modelStatus='offlineAccepted' if result['passed'] else 'acceptanceFailed')
    write_json(run / 'model-status.json', status)
    path = Path('ai/coverage.json')
    coverage = read_json(path)
    coverage.update(currentModel=status, modelStatus=status['modelStatus'],
                    strengthCertified=result['passed'],
                    fullContentCertified=False, releaseAcceptance=str(args.out),
                    characters=[{'wikiId': c, 'coverage': 'evaluatedOffline',
                                 'strengthCertified': result['passed']} for c in sorted(candidate.get('byCharacter', {}))])
    coverage.setdefault('selfPlay', {})['strengthCertified'] = result['passed']
    write_json(path, coverage)
    print({'passed': result['passed'], 'reasons': result['reasons']})
    if not result['passed']:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
