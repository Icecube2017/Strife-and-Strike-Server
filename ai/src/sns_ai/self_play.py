"""Episode-stable historical opponents for single-seat, on-policy PPO."""
from __future__ import annotations

import copy
import hashlib
import math
from pathlib import Path
import shutil

import numpy as np
import torch
from sb3_contrib import MaskablePPO
from sb3_contrib.common.maskable.policies import MaskableActorCriticPolicy

from .env import StrifeEnv
from .experiment import read_json, write_json


DEFAULTS = {
    'snapshotEveryUpdates': 10,
    'maxSnapshots': 8,
    'rulesProbability': 0.2,
    'latestProbability': 0.5,
    'deterministic': False,
}


def validate_self_play(value):
    if not isinstance(value, dict) or set(value) - set(DEFAULTS):
        raise ValueError('Unknown selfPlay configuration')
    result = {**DEFAULTS, **value}
    for key in ('snapshotEveryUpdates', 'maxSnapshots'):
        if type(result[key]) is not int or result[key] < 1:
            raise ValueError(f'selfPlay.{key} must be a positive integer')
    if result['maxSnapshots'] < 2:
        raise ValueError('selfPlay.maxSnapshots must preserve at least two versions')
    for key in ('rulesProbability', 'latestProbability'):
        v = result[key]
        if type(v) not in (int, float) or not math.isfinite(v) or not 0 <= v <= 1:
            raise ValueError(f'selfPlay.{key} must be in [0, 1]')
    if result['rulesProbability'] == 1:
        raise ValueError('Self-play requires a nonzero probability of neural opponents')
    if type(result['deterministic']) is not bool:
        raise ValueError('selfPlay.deterministic must be boolean')
    return result


def file_digest(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def snapshot_path(run, entry):
    path = (Path(run) / entry['path']).resolve()
    if not path.is_relative_to(Path(run).resolve() / 'self-play'):
        raise ValueError('Opponent snapshot must be inside the run self-play directory')
    if not path.is_file() or file_digest(path) != entry['sha256']:
        raise ValueError(f'Missing or modified opponent snapshot: {path}')
    return path


class OpponentPool:
    """Publish atomically; retain archived files for older checkpoint resumes."""

    def __init__(self, run, settings):
        self.run = Path(run)
        self.settings = validate_self_play(settings)
        self.path = self.run / 'self-play/pool.json'
        self.entries = []

    def initialize(self, model, *, parent=None, checkpoint=None):
        if parent is not None:
            saved = (checkpoint or {}).get('selfPlayPool')
            if not saved or saved.get('poolVersion') != 1 or not saved.get('entries'):
                raise ValueError('Self-play resume requires the checkpoint opponent pool')
            for entry in saved['entries']:
                source = snapshot_path(parent, entry)
                target = self.run / entry['path']
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, target)
                self.entries.append(copy.deepcopy(entry))
            self.publish()
        else:
            self.snapshot(model)

    def document(self):
        return {'poolVersion': 1, 'entries': copy.deepcopy(self.entries)}

    def publish(self):
        write_json(self.path, self.document())

    def snapshot(self, model):
        relative = f'self-play/policy-{model.num_timesteps:09d}.pt'
        target = self.run / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            raise ValueError(f'Opponent snapshot already exists: {target}')
        pending = target.with_suffix('.pending')
        model.policy.save(pending)
        pending.replace(target)
        self.entries.append({'path': relative, 'sha256': file_digest(target),
                             'numTimesteps': model.num_timesteps})
        # Keep the starting policy as an anchor and a sliding recent history.
        self.entries = [self.entries[0], *self.entries[1:][-(self.settings['maxSnapshots'] - 1):]]
        self.publish()


def choose_opponent(entries, settings, rng):
    if not entries:
        raise ValueError('Self-play opponent pool is empty')
    if rng.random() < settings['rulesProbability']:
        return None
    if len(entries) == 1 or rng.random() < settings['latestProbability']:
        return entries[-1]
    return entries[int(rng.integers(len(entries) - 1))]


class SelfPlayEnv(StrifeEnv):
    """Train one seat; all other seats (including allies) use one frozen policy.

    Only learner decisions enter the PPO rollout. Opponent actions are internal
    environment transitions, including after learner elimination until outcome.
    """

    def __init__(self, *, pool_run=None, self_play=None, opponent_checkpoint=None, **kwargs):
        super().__init__(**kwargs)
        self.pool_run = Path(pool_run) if pool_run is not None else None
        self.settings = validate_self_play(self_play or {})
        self.opponent_checkpoint = Path(opponent_checkpoint) if opponent_checkpoint else None
        self.opponent_policy = None
        self.loaded_identity = None
        self.selected_identity = None
        self.neural_episode = False
        self.opponent_steps = 0

    def reset(self, *, seed=None, options=None):
        # Separate random stream: opponent inference never consumes learner Torch RNG.
        if seed is None:
            seed = int(self.np_random.integers(1, 2147483646))
        self.opponent_rng = np.random.default_rng(np.random.SeedSequence([int(seed), 0x5E1F]))
        self.opponent_steps = 0
        if self.opponent_checkpoint:
            path = self.opponent_checkpoint
            identity = str(path.resolve())
            self.neural_episode = True
        else:
            pool = read_json(self.pool_run / 'self-play/pool.json')
            if pool.get('poolVersion') != 1:
                raise ValueError('Unsupported opponent pool')
            entry = choose_opponent(pool['entries'], self.settings, self.opponent_rng)
            self.neural_episode = entry is not None
            identity = entry['sha256'] if entry else 'rules'
            path = snapshot_path(self.pool_run, entry) if entry else None
        self.selected_identity = identity
        if self.neural_episode and identity != self.loaded_identity:
            # Policy constructors initialize parameters before loading their weights.
            # Protect learner RNG even when DummyVecEnv shares this Python process.
            with torch.random.fork_rng(devices=[]):
                if self.opponent_checkpoint:
                    self.opponent_policy = MaskablePPO.load(path, device='cpu').policy
                else:
                    self.opponent_policy = MaskableActorCriticPolicy.load(path, device='cpu')
            if (self.opponent_policy.observation_space != self.observation_space
                    or self.opponent_policy.action_space != self.action_space):
                raise ValueError('Opponent observation/action spaces differ')
            self.opponent_policy.set_training_mode(False)
            self.opponent_policy.requires_grad_(False)
            self.loaded_identity = identity
        # Fixed-policy episodes use the original bridge/session without changes.
        self.opponent = 'rules'
        return super().reset(seed=seed, options=options)

    def _request_frame(self, method, **payload):
        if not self.neural_episode:
            return super()._request_frame(method, **payload)
        methods = {'reset': 'selfPlayReset', 'step': 'selfPlayStep'}
        if method not in methods:
            raise ValueError(f'Unsupported self-play transition: {method}')
        try:
            frame = self.bridge.request(methods[method], **payload)
            while not (frame['terminated'] or frame['truncated']):
                decision = frame.get('decision')
                if decision is None:
                    raise ValueError('Live self-play frame has no decision')
                if decision['actorId'] == self.learner_id:
                    break
                frame = self._opponent_turn(frame)
            return frame
        except Exception as error:
            self._save_failure('selfPlayFailure', error)
            raise

    def _opponent_turn(self, frame):
        offset, navigation_steps = 0, 0
        while True:
            decision = frame['decision']
            actor = decision['actorId']
            if frame['learnerObservation']['private']['playerId'] != actor:
                raise ValueError('Opponent received another player observation')
            observation = self.encoder.encode(frame, offset=offset)
            pages = (decision['candidateCount'] + self.payload_capacity - 1) // self.payload_capacity
            # Same paging guard as the learner environment.
            if navigation_steps >= 2 * pages + 4:
                observation['action_mask'][1] = 0
            mask = observation['action_mask'].astype(bool)
            with torch.no_grad():
                tensor, _ = self.opponent_policy.obs_to_tensor(observation)
                distribution = self.opponent_policy.get_distribution(tensor, action_masks=mask)
                probabilities = distribution.distribution.probs[0].cpu().numpy().astype(np.float64)
            probabilities[~mask] = 0
            probabilities /= probabilities.sum()
            action = (int(np.argmax(probabilities)) if self.settings['deterministic']
                      else int(self.opponent_rng.choice(len(probabilities), p=probabilities)))
            self.opponent_steps += 1
            if action >= 2:
                return self.bridge.request('selfPlayStep', decisionId=decision['decisionId'],
                    candidateIndex=offset + action - 2, capacity=self.payload_capacity)
            navigation_steps += 1
            offset += self.payload_capacity * (-1 if action == 0 else 1)
            frame = self.bridge.request('selfPlayDecision', offset=offset, capacity=self.payload_capacity)

    def _page(self):
        if not self.neural_episode:
            return super()._page()
        decision = self.frame.get('decision')
        if decision is not None:
            expected = min(self.payload_capacity, decision['candidateCount'] - self.offset)
            if decision['candidateOffset'] != self.offset or len(decision['candidates']) != expected:
                self.frame = self.bridge.request('selfPlayDecision', offset=self.offset,
                                                 capacity=self.payload_capacity)

    def _info(self, **extra):
        return {**super()._info(**extra), 'opponentPolicy': self.selected_identity,
                'opponentSteps': self.opponent_steps,
                'opponentType': 'snapshot' if self.neural_episode else 'rules'}

    def checkpoint(self):
        raise NotImplementedError('Self-play training checkpoints resume with fresh episodes')

    def restore(self, saved):
        raise NotImplementedError('Self-play training checkpoints resume with fresh episodes')
