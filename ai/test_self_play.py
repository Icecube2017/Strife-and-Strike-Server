"""Run from repository root: python -m unittest discover -s ai -p test_self_play.py -v."""
from __future__ import annotations

import copy
from pathlib import Path
import tempfile
import unittest

import numpy as np
import torch
from sb3_contrib import MaskablePPO

from sns_ai.env import StrifeEnv
from sns_ai.experiment import read_json, validate_config
from sns_ai.self_play import OpponentPool, SelfPlayEnv, choose_opponent, snapshot_path, validate_self_play


ROOT = Path(__file__).resolve().parents[1]


class PoolTests(unittest.TestCase):
    def test_config_and_sampling(self):
        config = read_json(ROOT / 'ai/configs/full-match-self-play.json')
        self.assertEqual(validate_config(config)['opponent'], 'selfPlay')
        for override in ({'rulesProbability': 1}, {'latestProbability': float('nan')},
                         {'maxSnapshots': 1}, {'snapshotEveryUpdates': False}, {'unknown': 1}):
            with self.subTest(override=override), self.assertRaises(ValueError):
                validate_self_play(override)
        entries = [{'id': 'anchor'}, {'id': 'old'}, {'id': 'latest'}]
        settings = validate_self_play({})
        rng = np.random.default_rng(17)
        choices = [choose_opponent(entries, settings, rng) for _ in range(200)]
        self.assertIn(None, choices)
        for entry in entries:
            self.assertIn(entry, choices)
        rng = np.random.default_rng(17)
        self.assertEqual(choices, [choose_opponent(entries, settings, rng) for _ in range(200)])

    def test_retention_resume_and_tamper_detection(self):
        class FakePolicy:
            def save(self, path):
                Path(path).write_bytes(b'frozen policy')

        class FakeModel:
            policy = FakePolicy()
            num_timesteps = 0

        with tempfile.TemporaryDirectory() as directory:
            parent, child = Path(directory) / 'parent', Path(directory) / 'child'
            model = FakeModel()
            pool = OpponentPool(parent, {'maxSnapshots': 3})
            pool.initialize(model)
            saved = {'selfPlayPool': pool.document()}
            for step in range(1, 5):
                model.num_timesteps = step
                pool.snapshot(model)
            self.assertEqual([e['numTimesteps'] for e in pool.entries], [0, 3, 4])
            restored = OpponentPool(child, {'maxSnapshots': 3})
            restored.initialize(model, parent=parent, checkpoint=saved)
            self.assertEqual(restored.document(), saved['selfPlayPool'])
            # Resume uses the checkpoint's pool, never the parent's newer pool.json.
            self.assertEqual(len(restored.entries), 1)
            snapshot_path(child, restored.entries[0]).write_bytes(b'modified')
            with self.assertRaisesRegex(ValueError, 'modified'):
                snapshot_path(child, restored.entries[0])
            with self.assertRaisesRegex(ValueError, 'inside'):
                snapshot_path(child, {'path': '../escape.pt'})


class RealKernelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        torch.set_num_threads(1)
        cls.temporary = tempfile.TemporaryDirectory()
        cls.pool_run = Path(cls.temporary.name)
        cls.base = StrifeEnv(project_root=ROOT)
        cls.model = MaskablePPO('MultiInputPolicy', cls.base, n_steps=2, batch_size=2,
                               policy_kwargs={'net_arch': {'pi': [8], 'vf': [8]}}, seed=19)
        cls.settings = validate_self_play({'rulesProbability': 0, 'latestProbability': 1})
        cls.pool = OpponentPool(cls.pool_run, cls.settings)
        cls.pool.initialize(cls.model)

    @classmethod
    def tearDownClass(cls):
        cls.base.close()
        cls.temporary.cleanup()

    def make_env(self, **kwargs):
        return SelfPlayEnv(project_root=ROOT, pool_run=self.pool_run, self_play=self.settings,
                           maximum_kernel_decisions=80, **kwargs)

    def test_actor_privacy_and_learner_only_transitions_all_modes(self):
        for scenario, learner in [('rondo-encouragement-1v1', 'b'),
                                  ('mixed-team-2v2-1', 'c'), ('mixed-ffa-4-1', 'd')]:
            with self.subTest(scenario=scenario):
                env = self.make_env(scenario_id=scenario, learner_id=learner,
                                    reward={'mode': 'hybrid'})
                try:
                    torch_before = torch.random.get_rng_state().clone()
                    obs, info = env.reset(seed=2007)
                    while not (info['terminated'] or info['truncated']):
                        self.assertEqual(env.frame['decision']['actorId'], learner)
                        self.assertEqual(env.frame['learnerObservation']['private']['playerId'], learner)
                        # Real actions avoid making this test about learner navigation.
                        action = int(np.flatnonzero(env.action_masks()[2:])[0] + 2)
                        obs, reward, terminated, truncated, info = env.step(action)
                        self.assertTrue(np.isfinite(reward))
                    self.assertNotEqual(info['reason'], 'technicalFailure')
                    self.assertEqual(env.frame['learnerObservation']['private']['playerId'], learner)
                    self.assertGreater(info['opponentSteps'], 0)
                    self.assertTrue(torch.equal(torch_before, torch.random.get_rng_state()))
                    self.assertTrue(env.observation_space.contains(obs))
                finally:
                    env.close()

    def test_seed_replay_and_episode_stable_opponent(self):
        env = self.make_env(learner_id='b')
        try:
            first, _ = env.reset(seed=7003)
            initial_identity = env.selected_identity
            trace = []
            for _ in range(3):
                action = int(np.flatnonzero(env.action_masks()[2:])[0] + 2)
                obs, reward, terminated, truncated, info = env.step(action)
                trace.append((action, copy.deepcopy(obs), reward, terminated, truncated))
                if terminated or truncated:
                    break
            second, _ = env.reset(seed=7003)
            for key in first:
                np.testing.assert_array_equal(first[key], second[key])
            for action, expected, expected_reward, expected_term, expected_trunc in trace:
                obs, reward, terminated, truncated, _ = env.step(action)
                self.assertEqual((reward, terminated, truncated), (expected_reward, expected_term, expected_trunc))
                for key in obs:
                    np.testing.assert_array_equal(expected[key], obs[key])
            env.reset(seed=7003)
            with torch.no_grad():
                next(self.model.policy.parameters()).add_(0.01)
            self.model.num_timesteps += 2
            self.pool.snapshot(self.model)
            env.step(int(np.flatnonzero(env.action_masks()[2:])[0] + 2))
            self.assertEqual(env.selected_identity, initial_identity)
            env.reset(seed=7003)
            self.assertNotEqual(env.selected_identity, initial_identity)
        finally:
            env.close()

    def test_rules_mixture_uses_original_session(self):
        env = self.make_env()
        fixed = StrifeEnv(project_root=ROOT, maximum_kernel_decisions=80)
        try:
            # A forced draw from the mixture tests the legacy path exactly.
            env.settings['rulesProbability'] = 1
            actual, info = env.reset(seed=2007)
            expected, _ = fixed.reset(seed=2007)
            self.assertEqual(info['opponentType'], 'rules')
            for _ in range(8):
                for key in actual:
                    np.testing.assert_array_equal(actual[key], expected[key])
                if env.done:
                    break
                action = int(np.flatnonzero(env.action_masks()[2:])[0] + 2)
                actual, reward, term, trunc, _ = env.step(action)
                expected, fixed_reward, fixed_term, fixed_trunc, _ = fixed.step(action)
                self.assertEqual((reward, term, trunc), (fixed_reward, fixed_term, fixed_trunc))
        finally:
            env.close()
            fixed.close()


if __name__ == '__main__':
    unittest.main()
