"""Frozen opponents, per-seat inference and evaluation for PPO and MAPPO."""
from __future__ import annotations

import copy
import hashlib
import math
from pathlib import Path
import shutil

import numpy as np
import torch
from sb3_contrib import MaskablePPO
from .policy import SharedCandidatePolicy

from .env import StrifeEnv
from .tasks import scenario_catalog
from .experiment import read_json, write_json, bundle_paths, check_contract


DEFAULTS = {
    'snapshotEveryUpdates': 10,
    'maxSnapshots': 8,
    'rulesProbability': 0.2,
    'latestProbability': 0.5,
    'deterministic': False,
}


ROLES = ('teammate', 'opponent')
POOL_KEYS = {role + 'Pool' for role in ROLES}


def _validate_pool(result):
    for key in ('snapshotEveryUpdates', 'maxSnapshots'):
        if type(result[key]) is not int or result[key] < 1:
            raise ValueError(f'selfPlay.{key} must be a positive integer')
    if result['maxSnapshots'] < 2:
        raise ValueError('selfPlay.maxSnapshots must preserve at least two versions')
    for key in ('rulesProbability', 'latestProbability', 'randomProbability'):
        v = result.get(key, 0)
        if type(v) not in (int, float) or not math.isfinite(v) or not 0 <= v <= 1:
            raise ValueError(f'selfPlay.{key} must be in [0, 1]')
    if result['rulesProbability'] + result.get('randomProbability', 0) > 1:
        raise ValueError('Fixed policy probabilities must sum to at most one')


def validate_self_play(value):
    if not isinstance(value, dict) or set(value) - set(DEFAULTS) - POOL_KEYS:
        raise ValueError('Unknown selfPlay configuration')
    result = {**DEFAULTS, **value}
    _validate_pool(result)
    if POOL_KEYS.intersection(value):
        defaults = {k: result[k] for k in DEFAULTS if k != 'deterministic'}
        defaults['randomProbability'] = 0
        for key in POOL_KEYS:
            overrides = value.get(key, {})
            if not isinstance(overrides, dict) or set(overrides) - set(defaults):
                raise ValueError(f'Unknown selfPlay.{key} configuration')
            result[key] = {**defaults, **overrides}
            _validate_pool(result[key])
    elif result['rulesProbability'] == 1:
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

    def __init__(self, run, settings, *, shared_team=False):
        self.run = Path(run)
        self.settings = validate_self_play(settings)
        self.path = self.run / 'self-play/pool.json'
        self.independent = 'opponentPool' in self.settings
        self.configs = ({role: self.settings[role + 'Pool'] for role in ROLES}
                        if self.independent else {'opponent': self.settings})
        if shared_team:
            self.configs.pop('teammate', None)
        self.pools = {role: [] for role in self.configs}

    @property
    def entries(self):
        return self.pools['opponent']

    def initialize(self, model, *, parent=None, checkpoint=None):
        if parent is not None:
            saved = (checkpoint or {}).get('selfPlayPool')
            if not saved or saved.get('poolVersion') != (2 if self.independent else 1):
                raise ValueError('Self-play resume requires matching checkpoint pools')
            pools = saved.get('pools') if self.independent else {'opponent': saved.get('entries')}
            if not isinstance(pools, dict) or pools.keys() != self.pools.keys() or not all(pools.values()):
                raise ValueError('Missing checkpoint pool entries')
            copied = set()
            for entries in pools.values():
                for entry in entries:
                    key = entry['path'], entry['sha256']
                    if key in copied:
                        continue
                    source = snapshot_path(parent, entry)
                    target = self.run / entry['path']
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(source, target)
                    copied.add(key)
            self.pools = copy.deepcopy(pools)
            self.publish()
        else:
            self.snapshot(model)

    def document(self):
        if self.independent:
            return {'poolVersion': 2, 'pools': copy.deepcopy(self.pools)}
        return {'poolVersion': 1, 'entries': copy.deepcopy(self.entries)}

    def publish(self):
        write_json(self.path, self.document())

    def snapshot(self, model, *, steps_per_update=None):
        due = [role for role, entries in self.pools.items()
               if not entries or steps_per_update is None or
               model.num_timesteps - entries[-1]['numTimesteps'] >=
               steps_per_update * self.configs[role]['snapshotEveryUpdates']]
        if not due:
            return
        relative = f'self-play/policy-{model.num_timesteps:09d}.pt'
        target = self.run / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            raise ValueError(f'Opponent snapshot already exists: {target}')
        pending = target.with_suffix('.pending')
        model.policy.save(pending)
        pending.replace(target)
        entry = {'path': relative, 'sha256': file_digest(target), 'numTimesteps': model.num_timesteps}
        for role in due:
            entries = self.pools[role]
            entries.append(entry.copy())
            limit = self.configs[role]['maxSnapshots']
            self.pools[role] = [entries[0], *entries[1:][-(limit - 1):]]
        self.publish()


def choose_opponent(entries, settings, rng):
    if not entries:
        raise ValueError('Self-play opponent pool is empty')
    draw = rng.random()
    if draw < settings['rulesProbability']:
        return None
    if draw < settings['rulesProbability'] + settings.get('randomProbability', 0):
        return 'random'
    if len(entries) == 1 or rng.random() < settings['latestProbability']:
        return entries[-1]
    return entries[int(rng.integers(len(entries) - 1))]


def sample_seats(teams, learner, seed, draw):
    """One draw per actor, independent of seat ordering and action sampling."""
    seats = {}
    for actor, team in teams.items():
        if actor == learner:
            continue
        role = 'teammate' if team == teams[learner] else 'opponent'
        rng = np.random.default_rng([seed, 0x504F4F4C, ROLES.index(role), *actor.encode('utf-8')])
        seats[actor] = {'role': role, **draw(role, rng)}
    return seats


class SelfPlayEnv(StrifeEnv):
    """Only learner decisions enter PPO. Other seats stay frozen until reset."""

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
        self.policies = {}
        self.seats = None
        self.catalog = None

    def _load_policy(self, path, *, checkpoint):
        # Constructors initialize parameters before loading the weights.
        # In a shared process that must not advance the learner's random stream.
        with torch.random.fork_rng(devices=[]):
            if checkpoint:
                _, _, metadata = bundle_paths(path)
                check_contract(self, metadata)
                policy = MaskablePPO.load(path, device='cpu').policy
            else:
                policy = SharedCandidatePolicy.load(path, device='cpu')
        if not isinstance(policy, SharedCandidatePolicy):
            raise ValueError('Incompatible opponent policy: shared candidate scorer required')
        if policy.observation_space != self.observation_space or policy.action_space != self.action_space:
            raise ValueError('Opponent observation/action spaces differ')
        policy.set_training_mode(False)
        return policy.requires_grad_(False)

    def reset(self, *, seed=None, options=None):
        self.opponent_histories = {}
        # Separate random stream: opponent inference never consumes learner Torch RNG.
        if seed is None:
            seed = int(self.np_random.integers(1, 2147483646))
        if not self.opponent_checkpoint and 'opponentPool' in self.settings:
            pool = read_json(self.pool_run / 'self-play/pool.json')
            if pool.get('poolVersion') != 2:
                raise ValueError('Independent seat sampling requires a v2 pool')

            def draw(role, rng):
                entry = choose_opponent(pool['pools'][role], self.settings[role + 'Pool'], rng)
                if not isinstance(entry, dict):
                    return {'policy': entry or 'rules'}
                return {'policy': 'snapshot', **entry}

            options = options or {}
            teams = options.get('teamIds')
            if teams is None:
                if self.catalog is None:
                    self.catalog = scenario_catalog(self.scenario_path)
                teams = self.catalog[options.get('scenario_id', self.scenario_id)]['teamIds']
            seats = sample_seats(teams, self.learner_id, seed, draw)
            return self._reset_seats(seed, options, seats)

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
            self.opponent_policy = self._load_policy(path, checkpoint=self.opponent_checkpoint is not None)
            self.loaded_identity = identity
        # Fixed-policy episodes use the original bridge/session without changes.
        self.opponent = 'rules'
        return super().reset(seed=seed, options=options)

    def _reset_seats(self, seed, options, seats, *, checkpoints=False):
        self.neural_episode = True  # Use the actor-driven bridge even for all-fixed lineups.
        self.seats = seats
        self.seat_checkpoints = checkpoints
        self.seat_seed = int(seed)
        self.seat_rng = {}
        self.opponent_histories = {}
        self.role_steps = dict.fromkeys(ROLES, 0)
        self.role_fast = dict.fromkeys(ROLES, 0)
        self.seat_steps = {}
        if seats is not None:
            # Pin this episode's selection. Never reread the live pool mid-game.
            self.seat_paths = {}
            verified = {}
            for actor, seat in seats.items():
                if seat['policy'] != 'snapshot':
                    continue
                key = seat['path'], seat['sha256']
                if key not in verified:
                    verified[key] = Path(seat['path']) if checkpoints else snapshot_path(self.pool_run, seat)
                self.seat_paths[actor] = verified[key]
            keep = set(self.seat_paths.values())
            self.policies = {p: policy for p, policy in self.policies.items() if p in keep}
        return StrifeEnv.reset(self, seed=seed, options=options)

    def _request_frame(self, method, **payload):
        if method == 'reset' and self.seats is not None:
            payload['seatPolicies'] = {actor: seat['policy'] for actor, seat in self.seats.items()}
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
                if self._learning_turn(decision['actorId']):
                    break
                frame = self._opponent_turn(frame)
            return frame
        except Exception as error:
            self._save_failure('selfPlayFailure', error)
            raise

    def _learning_turn(self, actor):
        return actor == self.learner_id

    def _opponent_turn(self, frame):
        if self.seats is not None:
            return self._seat_turn(frame)
        self.opponent_steps += 1
        return self._neural_turn(frame, self.opponent_policy, self.opponent_rng)

    def _neural_turn(self, frame, policy, rng):
        frame, indices = self._collect_candidates(frame, 'selfPlayDecision')
        decision = frame['decision']
        actor = decision['actorId']
        if frame['learnerObservation']['private']['playerId'] != actor:
            raise ValueError('Opponent received another player observation')
        observation = self.encoder.encode(frame, compact=self.compact_observations
            and hasattr(policy.observation_space, 'candidate_summaries'))
        self._fill_history(observation, self.opponent_histories.setdefault(actor, []))
        mask = np.zeros(self.action_space.n, dtype=bool)
        mask[:len(decision['candidates'])] = True
        if hasattr(policy, 'infer_action'):
            action = policy.infer_action(observation, mask, deterministic=self.settings['deterministic'], rng=rng)
        else:
            # Distribution-only adapters used by scripted evaluation policies.
            with torch.no_grad():
                tensor, _ = policy.obs_to_tensor(observation)
                dist = policy.get_distribution(tensor, action_masks=mask)
                probs = dist.distribution.probs[0].cpu().numpy().astype(np.float64)
            probs[~mask] = 0
            action = int(probs.argmax() if self.settings['deterministic'] else rng.choice(len(probs), p=probs/probs.sum()))
        return self.bridge.request('selfPlayStep', decisionId=decision['decisionId'],
            candidateIndex=indices[action], capacity=self.payload_capacity)

    def _page(self):
        if not self.neural_episode:
            return super()._page()
        self.frame, self.candidate_indices = self._collect_candidates(self.frame, 'selfPlayDecision')

    def _info(self, **extra):
        if self.seats is not None:
            enemies = [s for s in self.seats.values() if s['role'] == 'opponent']
            kinds = {s['policy'] for s in enemies}
            identities = {s.get('sha256', s['policy']) for s in enemies}
            return self._seat_info(opponentType=next(iter(kinds)) if len(kinds) == 1 else 'mixed',
                                   opponentPolicy=next(iter(identities)) if len(identities) == 1 else 'mixed',
                                   opponentSteps=self.role_steps['opponent'], **extra)
        return {**super()._info(**extra), 'opponentPolicy': self.selected_identity,
                'opponentSteps': self.opponent_steps,
                'opponentType': 'snapshot' if self.neural_episode else 'rules'}

    def checkpoint(self):
        raise NotImplementedError('Self-play training checkpoints resume with fresh episodes')

    def restore(self, saved):
        raise NotImplementedError('Self-play training checkpoints resume with fresh episodes')

    def _seat_info(self, **extra):
        if self.seats is not None:
            extra['seatPolicies'] = {actor: {'role': s['role'], 'policy': s['policy'],
                'steps': self.seat_steps.get(actor, 0),
                **({'sha256': s['sha256']} if 'sha256' in s else {})}
                for actor, s in self.seats.items()}
        return StrifeEnv._info(self, roleSteps=dict(self.role_steps), roleFastPath=dict(self.role_fast), **extra)

    def _seat_turn(self, frame):
        actor = frame['decision']['actorId']
        visible = frame['learnerObservation']
        if visible['private']['playerId'] != actor:
            raise ValueError('Wrong seat observation')
        team = next(p['teamId'] for p in visible['public']['players'] if p['playerId'] == actor)
        role = 'teammate' if team == frame['learnerTeamId'] else 'opponent'
        seat = self.seats[actor] if self.seats is not None else None
        if seat is not None:
            if seat['role'] != role:
                raise ValueError('Sampled seat team differs from arena')
            kind = seat['policy']
        else:
            kind = self.roles[role]
        self.role_steps[role] += 1
        self.seat_steps[actor] = self.seat_steps.get(actor, 0) + 1
        if kind not in ('snapshot', 'shared'):
            return self.bridge.request('selfPlayFixedStep', decisionId=frame['decision']['decisionId'],
                                       capacity=self.payload_capacity)
        if kind == 'shared':
            policy = self.shared_policy
        else:
            path = self.seat_paths[actor] if seat is not None else Path(self.role_checkpoints[role])
            if path not in self.policies:
                self.policies[path] = self._load_policy(path, checkpoint=self.seat_checkpoints)
            policy = self.policies[path]
        if actor not in self.seat_rng:
            self.seat_rng[actor] = np.random.default_rng([self.seat_seed, 0x5E1F, *actor.encode('utf-8')])
        self.role_fast[role] += frame['decision']['candidateCount'] == 1
        return self._neural_turn(frame, policy, self.seat_rng[actor])


class RoleEvaluationEnv(SelfPlayEnv):
    """Run a fixed role matrix or sample independently from frozen evaluation pools."""

    def __init__(self, *, role_checkpoints, shared_policy=None, **kwargs):
        super().__init__(**kwargs)
        self.role_checkpoints = role_checkpoints
        self.shared_policy = shared_policy

    def reset(self, *, seed, options):
        self.roles = options.get('rolePolicies')
        seats = None
        if 'seatPools' in options:
            def draw(role, rng):
                choices = options['seatPools'][role]
                return choices[int(rng.integers(len(choices)))]

            seats = sample_seats(options['teamIds'], self.learner_id, seed, draw)
        return self._reset_seats(seed, options, seats, checkpoints=True)

    def _request_frame(self, method, **payload):
        if method == 'reset' and self.roles is not None:
            payload['rolePolicies'] = self.roles
        return super()._request_frame(method, **payload)

    def _opponent_turn(self, frame):
        return self._seat_turn(frame)

    def _info(self, **extra):
        return self._seat_info(**extra)
