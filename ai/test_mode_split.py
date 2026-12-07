"""Unit tests for the mode-specialised curriculum builder (no games are run)."""
from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from pathlib import Path
import shutil
import sys
import unittest
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))

import mode_split  # noqa: E402

# The test sandbox cannot create nested directories under the system temp root,
# and mkdtemp's owner-only mode is not writable by the sandbox token.
TEST_ROOT = Path(__file__).resolve().parent.parent


@contextmanager
def workspace_tmp():
    path = TEST_ROOT / f'.tmp-mode-split-{uuid.uuid4().hex}'
    path.mkdir()
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')


def base_config():
    return {
        'configVersion': 1,
        'totalDecisionSteps': 100000,
        'scenarioSet': 'scenarios',
        'taskName': 'shared-mixed',
        'cases': [
            {'scenarioId': 't-1', 'learnerId': 'a', 'mode': 'team', 'weight': 3},
            {'scenarioId': 't-1', 'learnerId': 'b', 'mode': 'team', 'weight': 3},
            {'scenarioId': 't-2', 'learnerId': 'a', 'mode': 'team', 'weight': 3},
            {'scenarioId': 'f-1', 'learnerId': 'a', 'mode': 'ffa', 'weight': 3},
            {'scenarioId': 'f-1', 'learnerId': 'b', 'mode': 'ffa', 'weight': 3},
            {'scenarioId': 'd-1', 'learnerId': 'a', 'mode': 'duel', 'weight': 6},
        ],
        'evaluation': {
            'seeds': [11000001],
            'opponents': ['rules'],
            'deterministic': False,
            'maximumLearnerSteps': 10000,
            'cases': [
                {'scenarioId': 't-1', 'learnerId': 'a', 'mode': 'team'},
                {'scenarioId': 'f-1', 'learnerId': 'a', 'mode': 'ffa'},
                {'scenarioId': 'd-1', 'learnerId': 'a', 'mode': 'duel'},
            ],
        },
    }


class FilteredConfigTests(unittest.TestCase):
    def test_keeps_only_the_requested_mode_and_its_development_cases(self):
        config = mode_split.filtered(base_config(), 'team', 30000, 'mode-team')
        self.assertEqual(config['taskName'], 'shared-mixed-mode-team')
        self.assertEqual(config['totalDecisionSteps'], 30000)
        self.assertEqual(len(config['cases']), 3)
        self.assertEqual({case['mode'] for case in config['cases']}, {'team'})
        self.assertEqual([case['scenarioId'] for case in config['evaluation']['cases']], ['t-1'])
        self.assertEqual(sum(case['weight'] for case in config['cases']), 9)

    def test_does_not_mutate_the_shared_base_config(self):
        base = base_config()
        mode_split.filtered(base, 'ffa', 1000, 'mode-ffa')
        self.assertEqual(len(base['cases']), 6)
        self.assertEqual(len(base['evaluation']['cases']), 3)

    def test_mixed_control_keeps_every_mode(self):
        control = mode_split.balanced_control(base_config(), 30000, 'mixed-control')
        self.assertEqual(len(control['cases']), 6)
        self.assertEqual({case['mode'] for case in control['cases']}, {'duel', 'team', 'ffa'})
        self.assertEqual(control['totalDecisionSteps'], 30000)
        self.assertEqual(control['taskName'], 'shared-mixed-mixed-control')

    def test_rejects_unknown_mode_and_empty_evaluation(self):
        with self.assertRaises(ValueError):
            mode_split.filtered(base_config(), 'brawl', 1000, 'bad')
        broken = base_config()
        broken['evaluation']['cases'] = [
            {'scenarioId': 'd-1', 'learnerId': 'a', 'mode': 'duel'}]
        with self.assertRaises(ValueError):
            mode_split.filtered(broken, 'team', 1000, 'mode-team')


class PrepareTests(unittest.TestCase):
    def test_writes_configs_and_a_manifest_with_hashes(self):
        with workspace_tmp() as root:
            run = root / 'run'
            checkpoint = run / 'checkpoints' / 'step-000000001' / 'model.zip'
            checkpoint.parent.mkdir(parents=True)
            checkpoint.write_bytes(b'model-bytes')
            write(checkpoint.parent / 'checkpoint.json', {'checkpointVersion': 1, 'numTimesteps': 1})
            write(run / 'latest.json', {'model': 'checkpoints/step-000000001/model.zip'})
            scenario_dir = root / 'scenarios'
            scenario_dir.mkdir()
            (scenario_dir / 'one.json').write_text('{}', encoding='utf-8')
            base_path = root / 'base.json'
            base = base_config()
            base['scenarioSet'] = str(scenario_dir)
            write(base_path, base)

            out = root / 'configs'
            manifest = mode_split.prepare(base_path, run, out, 30000, ['team', 'ffa'])

            self.assertEqual(manifest['baseCheckpoint'], str(checkpoint.resolve()))
            self.assertEqual(manifest['baseCheckpointSha256'],
                             hashlib.sha256(b'model-bytes').hexdigest())
            self.assertEqual(manifest['scenarioCount'], 1)
            self.assertEqual(manifest['baseNumTimesteps'], 1)
            self.assertEqual(set(manifest['variants']), {'mode-team', 'mode-ffa', 'mixed-control'})
            self.assertEqual(manifest['variants']['mode-team']['trainingCases'], 3)
            self.assertEqual(manifest['variants']['mode-ffa']['trainingCases'], 2)
            self.assertEqual(manifest['variants']['mixed-control']['trainingCases'], 6)
            self.assertTrue((out / 'mode-team.json').is_file())
            self.assertTrue((out / 'mode-ffa.json').is_file())
            self.assertTrue((out / 'mixed-control.json').is_file())
            stored = json.loads((out / 'mode-team.json').read_text(encoding='utf-8'))
            self.assertEqual(stored['taskName'], 'shared-mixed-mode-team')
            self.assertEqual(stored['totalDecisionSteps'], 30000)


class ReportTests(unittest.TestCase):
    def test_flattens_each_opponent_and_mode_into_one_row(self):
        with workspace_tmp() as root:
            path = root / 'team-vs-baseline.json'
            write(path, {
                'decision': 'inconclusive',
                'reason': 'insufficient gain',
                'comparisons': {
                    'snapshot/macro': {'pairedMeanDifference': 0.02, 'bootstrap95CI': [-0.01, 0.05],
                                      'candidateMeanReward': 0.1, 'baselineMeanReward': 0.08,
                                      'seedClusters': 20, 'episodesPaired': 2520},
                    'snapshot/team': {'pairedMeanDifference': 0.08, 'bootstrap95CI': [0.02, 0.14],
                                      'candidateMeanReward': 0.2, 'baselineMeanReward': 0.12,
                                      'seedClusters': 20, 'episodesPaired': 840},
                },
            })
            rows = mode_split.report_rows([path])
            self.assertEqual(len(rows), 2)
            team = next(row for row in rows if row['mode'] == 'team')
            self.assertEqual(team['comparison'], 'team-vs-baseline')
            self.assertEqual(team['opponent'], 'snapshot')
            self.assertAlmostEqual(team['pairedMeanDifference'], 0.08)
            self.assertAlmostEqual(team['ciLow'], 0.02)
            self.assertEqual(team['decision'], 'inconclusive')


if __name__ == '__main__':
    unittest.main()
