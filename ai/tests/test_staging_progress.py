"""Reserve draft encoding and real bridge regressions for Mina's choice loop."""
import copy
import json
from pathlib import Path
import tempfile
import unittest

import numpy as np

from sns_ai.definitions import DefinitionRegistry
from sns_ai.encoding import EncoderConfig, ObservationEncoder, STAGING_EDITS
from sns_ai.env import StrifeEnv


ROOT = Path(__file__).resolve().parents[2]


class StagingEncodingTests(unittest.TestCase):
    def setUp(self):
        content = {'cards': [{'id': 'card'}], 'characters': [{'id': 'hero'}],
                   'traits': [{'id': 'reserve', 'handReserve': {'stagingTag': 'grain', 'capacity': 3}}]}
        self.encoder = ObservationEncoder(DefinitionRegistry.from_content(content), content,
                                          EncoderConfig(hand=4, candidate_capacity=16))
        self.frame = {'learnerObservation': {
            'public': {'players': [{'playerId': 'a', 'characterId': 'actor', 'definitionId': 'hero', 'teamId': 'a'}]},
            'private': {'playerId': 'a', 'characterId': 'actor',
                        'cards': [{'instanceId': 'c1', 'definitionId': 'card'},
                                  {'instanceId': 'c2', 'definitionId': 'card'}],
                        'staging': [{'id': 's1', 'ownerId': 'actor', 'tags': ['grain'], 'definitionId': 'card'}]}},
            'decision': {'phase': 'choice', 'candidateOffset': 0}}
        self.tail = 25 + self.encoder.config.hand

    def encode(self, options, *, compact=False, exits_only=False):
        self.frame['learnerObservation']['private']['choice'] = {'options': options}
        candidates = [{'kind': 'choose', 'command': {}, 'features': {'option': o}}
                      for o in options if not exits_only or o['action'] not in STAGING_EDITS]
        self.frame['decision'].update(candidates=candidates, candidateCount=len(candidates))
        return self.encoder.encode(self.frame, compact=compact)['candidates'][:len(candidates)]

    @staticmethod
    def option(action, **fields):
        return {'action': action, 'traitId': 'reserve', 'optionId': 'ephemeral-choice-id', **fields}

    def test_edit_directions_and_card_instances_are_distinct(self):
        options = [self.option(a, definitionId='card', **key)
                   for a, key in [('stageHandCard', {'instanceId': 'c1'}),
                                  ('keepHandCard', {'instanceId': 'c1'}),
                                  ('returnStagedCard', {'stagingId': 's1'}),
                                  ('keepStagedCard', {'stagingId': 's1'}),
                                  ('stageHandCard', {'instanceId': 'c2'})]]
        for compact in (False, True):
            rows = self.encode(options, compact=compact)
            for i, row in enumerate(rows):
                self.assertEqual(row[self.tail + 23], 0)  # Unregistered IDs are irrelevant.
                for other in rows[i + 1:]:
                    self.assertFalse(np.array_equal(row, other))

    def test_confirm_skip_and_draft_remain_visible_after_edit_masking(self):
        options = [self.option('skip'), self.option('confirmStaging'),
                   self.option('keepHandCard', instanceId='c1', definitionId='card'),
                   self.option('keepStagedCard', stagingId='s1', definitionId='card')]
        for compact in (False, True):
            rows = self.encode(options, compact=compact, exits_only=True)
            self.assertTrue(np.all(rows[:, self.tail + 19] == 1))
            self.assertFalse(np.array_equal(rows[0], rows[1]))
            self.assertEqual(rows[1, self.tail + 34], 1)
            self.assertEqual(rows[1, 25], 1)
            self.assertEqual(rows[1, self.tail + 35], 1 / 256)
            self.assertEqual(rows[1, self.tail + 36], 1 / 256)
            changed = copy.deepcopy(options)
            changed[2]['instanceId'] = 'c2'
            self.assertFalse(np.array_equal(rows[1], self.encode(changed, compact=compact, exits_only=True)[1]))

    def test_returned_card_stays_in_draft_when_capacity_hides_restore_option(self):
        options = [self.option('confirmStaging'),
                   self.option('keepHandCard', instanceId='c1', definitionId='card')]
        rows = self.encode(options)
        self.assertEqual(rows[0, self.tail + 36], 1 / 256)
        compact = self.encode(options, compact=True)
        np.testing.assert_array_equal(rows[:, :self.encoder.space.candidate_dynamic_width], compact)


class StagingBridgeTests(unittest.TestCase):
    def test_deterministic_first_card_policy_exits_before_decision_limit(self):
        scenario = {'scenarioVersion': 1, 'id': 'mina-loop', 'players': [
            {'id': 'a', 'teamId': 'a', 'characterId': 'character_mina'},
            {'id': 'b', 'teamId': 'b', 'characterId': 'character_clouddamp'}],
            'deck': 'default', 'rules': {'openingCards': 3, 'openingSkills': 0, 'cardsPerTurn': 0}}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'scenario.json'
            path.write_text(json.dumps(scenario), encoding='utf-8')
            env = StrifeEnv(project_root=ROOT, scenarios=path, scenario_id='mina-loop',
                            maximum_kernel_decisions=100)
            try:
                env.reset(seed=1)
                count = 0
                while True:
                    candidates = env.frame['decision']['candidates']
                    edits = [i for i, c in enumerate(candidates)
                             if c.get('features', {}).get('option', {}).get('action') in STAGING_EDITS]
                    if not edits:
                        break
                    _, _, terminated, truncated, _ = env.step(edits[0])
                    count += 1
                    self.assertFalse(terminated or truncated)
                    self.assertLess(count, 64)
                self.assertGreater(count, 0)
                self.assertEqual(env.frame['decision']['phase'], 'choice')
                index = next(i for i, c in enumerate(candidates) if c['features']['option']['action'] == 'skip')
                _, _, terminated, truncated, _ = env.step(index)
                self.assertFalse(terminated or truncated)
                self.assertEqual(env.frame['decision']['phase'], 'action')
            finally:
                env.close()


if __name__ == '__main__':
    unittest.main()
