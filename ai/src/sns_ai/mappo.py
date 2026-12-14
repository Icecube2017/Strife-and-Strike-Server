"""Turn-based MAPPO with centralized training and decentralized execution.

Each worker owns one team's timeline. Exactly one agent acts per decision,
so the joint policy ratio is the active agent's masked PPO ratio. The next
value in team GAE can belong to a different agent. Only episode boundaries
cut that trace. CompactMaskablePPO handles clipping, GAE and timeouts.
"""
from __future__ import annotations

import numpy as np

from .experiment import read_json
from .policy import CRITIC_HANDS
from .self_play import SelfPlayEnv, choose_opponent, sample_seats
from .tasks import scenario_catalog


def critic_hands(encoder, visible, hands):
    """Align all hands with the actor-relative rows of ObservationEncoder."""
    order = [p['playerId'] for p in visible['public']['players']]
    if set(order) != set(hands) or len(order) != len(hands):
        raise ValueError('Critic roster differs from the acting seat roster')
    pivot = order.index(visible['private']['playerId'])
    indices = encoder.registry.indices['cards']
    counts = np.zeros((encoder.config.players, len(indices) + 1), dtype=np.float32)
    for row, actor in enumerate(order[pivot:] + order[:pivot]):
        for card in hands[actor]:
            counts[row, indices.get(card, 0)] += 1
    return np.log1p(counts)


class MAPPOEnv(SelfPlayEnv):
    """Return every allied decision to the parent process's current actor."""

    def __init__(self, **kwargs):
        kwargs['compact_observations'] = True
        super().__init__(**kwargs)

    def reset(self, *, seed=None, options=None):
        if seed is None:
            seed = int(self.np_random.integers(1, 2147483646))
        options = options or {}
        teams = options.get('teamIds')
        if teams is None:
            if self.catalog is None:
                self.catalog = scenario_catalog(self.scenario_path)
            teams = self.catalog[options.get('scenario_id', self.scenario_id)]['teamIds']
        self.histories = {p: [] for p, team in teams.items() if team == teams[self.learner_id]}
        self.learning_steps = dict.fromkeys(self.histories, 0)
        if self.opponent == 'selfPlay':
            pool = read_json(self.pool_run / 'self-play/pool.json')
            entries = (pool['pools']['opponent'] if 'opponentPool' in self.settings
                       else pool['entries'])

        def draw(role, rng):
            if role == 'teammate':
                return {'policy': 'shared'}
            if self.opponent != 'selfPlay':
                return {'policy': self.opponent}
            entry = choose_opponent(entries, self.settings.get('opponentPool', self.settings), rng)
            if isinstance(entry, dict):
                return {'policy': 'snapshot', **entry}
            return {'policy': entry or 'rules'}

        seats = sample_seats(teams, self.learner_id, seed, draw)
        return self._reset_seats(seed, options, seats)

    def _learning_turn(self, actor):
        return actor in self.histories

    def _request_frame(self, method, **payload):
        if method == 'reset':
            payload['centralTraining'] = True
        elif method == 'step':
            # StrifeEnv has validated the action and recorded this decision.
            actor = self.frame['decision']['actorId']
            self.decision_trace[-1]['actorId'] = actor
            self.learning_steps[actor] += 1
            if actor != self.learner_id:
                self.role_steps['teammate'] += 1
                self.seat_steps[actor] = self.learning_steps[actor]
        return super()._request_frame(method, **payload)

    def _encode(self):
        visible = self.frame['learnerObservation']
        actor = visible['private']['playerId']
        decision = self.frame.get('decision')
        if actor not in self.histories or (decision and decision['actorId'] != actor):
            raise ValueError('MAPPO received the wrong acting seat')
        self.history = self.histories[actor]
        super()._encode()
        # Extra transport key, never part of the Gym/actor observation schema.
        self.observation[CRITIC_HANDS] = critic_hands(self.encoder, visible, self.frame.pop('criticHands'))

    def _info(self, **extra):
        return super()._info(learningStepsBySeat=dict(self.learning_steps), **extra)
