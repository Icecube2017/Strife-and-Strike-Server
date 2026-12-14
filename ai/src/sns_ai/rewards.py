"""Versioned, bounded reward policy, separate from observations and win metrics."""
from __future__ import annotations

import math


DEFENSE_LIFE_DAMAGE_FACTOR = 0.01 * 2.25


POTENTIAL_WEIGHTS = {
    'duel': {'w_hp': 0.5, 'w_alive': 0.5, 'w_rank': 0.0, 'k': 2.0},
    'team': {'w_hp': 0.5, 'w_alive': 0.5, 'w_rank': 0.0, 'k': 2.0},
    'ffa': {'w_hp': 0.25, 'w_alive': 0.25, 'w_rank': 0.5, 'k': 2.0},
}


def defense_life_initial_defenses(content):
    """Read fixed starting defense from the experiment's frozen definitions."""
    templates = {row['id']: row for row in content.get('templates', [])}
    traits = {row['id']: row for row in content.get('traits', [])}
    result = {}
    for character in content.get('characters', []):
        owned = [traits[key] for key in character.get('traits', [])]
        if any(trait.get('resourcePolicy') == 'defenseLife' for trait in owned):
            result[character['id']] = (templates[character['templateId']]['defense']
                + sum(trait.get('modifiers', {}).get('defense', 0) for trait in owned))
    return result


def _effective_health(player, initial_defenses):
    defense_life = player.get('resourcePolicy') == 'defenseLife'
    if defense_life:
        if initial_defenses is None or player['definitionId'] not in initial_defenses:
            raise ValueError(f"Missing initial defense for player {player['playerId']}")
        current, maximum = player['defense'], initial_defenses[player['definitionId']]
    else:
        current, maximum = player['hp'], player['maxHp']
    for value in (current, maximum):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ValueError('Invalid effective HP')
    if maximum <= 0:
        raise ValueError('Effective maxHp must be positive')
    if defense_life:
        current /= DEFENSE_LIFE_DAMAGE_FACTOR
        maximum /= DEFENSE_LIFE_DAMAGE_FACTOR
    return current, maximum


def hybrid_reward(discount=0.999):
    """New experiments use state potentials, never inherit win/loss-only bounds."""
    return reward_config({'mode': 'hybrid', 'potential': 'state', 'discount': discount})


def reward_config(value=None):
    value = dict(value or {})
    if set(value) - {'mode', 'win', 'loss', 'draw', 'scoreWeight', 'scoreScale', 'discount',
                     'potential', 'potentialWeights'}:
        raise ValueError('Unknown reward configuration')
    mode = value.get('mode', 'winLoss')
    if mode not in ('winLoss', 'hybrid'):
        raise ValueError('Unknown reward mode')
    result = {'mode': mode, 'win': 1.5 if mode == 'hybrid' else 1.0,
              'loss': -2.0 if mode == 'hybrid' else -1.0, 'draw': 0.0,
              'scoreWeight': 1.0, 'scoreScale': 10.0, 'discount': 0.999, **value}
    if mode == 'hybrid':
        result.setdefault('potential', 'state')
        if result['potential'] not in ('state', 'rating'):
            raise ValueError('Unknown hybrid potential')
        if result['potential'] == 'state':
            overrides = result.get('potentialWeights', {})
            if not isinstance(overrides, dict) or set(overrides) - set(POTENTIAL_WEIGHTS):
                raise ValueError('Unknown potential game mode')
            weights = {}
            for game_mode, defaults in POTENTIAL_WEIGHTS.items():
                override = overrides.get(game_mode, {})
                if not isinstance(override, dict) or set(override) - set(defaults):
                    raise ValueError('Unknown potential weight')
                row = {**defaults, **override}
                if any(isinstance(v, bool) or not isinstance(v, (int, float))
                       or not math.isfinite(v) for v in row.values()):
                    raise ValueError('Potential weights must be finite numbers')
                if row['k'] <= 0 or any(row[key] < 0 for key in ('w_hp', 'w_alive', 'w_rank')):
                    raise ValueError('Potential weights must be nonnegative and k positive')
                if game_mode != 'ffa' and row['w_rank'] != 0:
                    raise ValueError('Rank potential is only defined for FFA')
                weights[game_mode] = row
            result['potentialWeights'] = weights
    for key in ('win', 'loss', 'draw', 'scoreWeight', 'scoreScale', 'discount'):
        if isinstance(result[key], bool) or not isinstance(result[key], (int, float)) or not math.isfinite(result[key]):
            raise ValueError('Reward values must be finite numbers')
    if not result['loss'] < result['draw'] < result['win'] or result['scoreScale'] <= 0 or result['scoreWeight'] < 0:
        raise ValueError('Invalid reward bounds')
    if not 0 < result['discount'] <= 1:
        raise ValueError('Reward discount must be in (0, 1]')
    bound = (max(sum(row[key] for key in ('w_hp', 'w_alive', 'w_rank'))
                 for row in result['potentialWeights'].values())
             if mode == 'hybrid' and result['potential'] == 'state' else result['scoreWeight'])
    if mode == 'hybrid' and min(result['win']-result['draw'], result['draw']-result['loss']) <= bound:
        raise ValueError('Outcome bonuses must dominate the bounded score contribution')
    return result


def outcome_reward(frame, learner_id):
    if not frame or not frame.get('terminated'):
        return 0.0
    outcome = frame.get('outcome') or {}
    if outcome.get('draw'):
        return 0.0
    won = (outcome.get('winnerTeamId') == frame['learnerTeamId']
           or outcome.get('winnerPlayerId') == learner_id)
    return 1.0 if won else -1.0


def state_potential(frame, config, learner_id=None, initial_defenses=None):
    """Public state only. N is the full starting roster, including dead players.

    Each side's HP% is sum(live HP) / sum(roster max HP). In FFA the
    learner is one side and all other players form the comparison side.
    Defense-life HP is defense / 0.0225, with fixed initial defense / 0.0225
    as maximum HP. Baselines come from frozen public character definitions.
    Rank uses (alive, HP%) with averaged ties; for four players its linear
    scale is +1, +1/3, -1/3, -1. No evaluation-only death history is used.
    """
    try:
        players = frame['learnerObservation']['public']['players']
        learner_id = learner_id or frame['learnerId']
        learner = next(p for p in players if p['playerId'] == learner_id)
        if len(players) < 2 or len({p['playerId'] for p in players}) != len(players):
            raise ValueError('Invalid player roster')
        health = {}
        for player in players:
            if type(player['alive']) is not bool:
                raise ValueError('Invalid alive flag')
            health[player['playerId']] = _effective_health(player, initial_defenses)
        teams = {p['teamId'] for p in players}
        allies = [p for p in players if p['teamId'] == learner['teamId']]
        enemies = [p for p in players if p['teamId'] != learner['teamId']]
        if not enemies:
            raise ValueError('Missing opposing team')
    except (KeyError, TypeError, StopIteration, ValueError) as error:
        raise ValueError('State potential requires a valid public player roster and learner') from error
    mode = 'duel' if len(players) == 2 else 'ffa' if len(teams) == len(players) else 'team'
    weights = config['potentialWeights'][mode]

    def hp(player):
        current, maximum = health[player['playerId']]
        return min(maximum, max(0.0, current)) if player['alive'] else 0.0

    def max_hp(player):
        return health[player['playerId']][1]

    def hp_fraction(side):
        return sum(hp(p) for p in side) / sum(max_hp(p) for p in side)

    hp_difference = hp_fraction(allies) - hp_fraction(enemies)
    alive_difference = (sum(p['alive'] for p in allies) - sum(p['alive'] for p in enemies)) / len(players)
    rank_potential = 0.0
    if mode == 'ffa':
        keys = [(p['alive'], hp(p) / max_hp(p)) for p in players]
        own = (learner['alive'], hp(learner) / max_hp(learner))
        rank = 1 + sum(key > own for key in keys) + (sum(key == own for key in keys) - 1) / 2
        rank_potential = 1 - 2 * (rank - 1) / (len(players) - 1)
    return (weights['w_hp'] * math.tanh(weights['k'] * hp_difference)
            + weights['w_alive'] * alive_difference + weights['w_rank'] * rank_potential)


def score_potential(frame, config, learner_id=None, initial_defenses=None):
    if config['mode'] != 'hybrid':
        return 0.0
    if frame.get('terminated'):
        return 0.0
    if config['potential'] == 'state':
        return state_potential(frame, config, learner_id, initial_defenses)
    rating = (frame.get('trainingFeedback') or {}).get('rating')
    if not isinstance(rating, (float, int)) or not math.isfinite(rating) or rating < 0:
        raise ValueError('Hybrid reward requires finite committed rating feedback')
    return config['scoreWeight'] * rating / (rating + config['scoreScale'])


def transition_reward(frame, learner_id, config, previous_potential, initial_defenses=None):
    potential = score_potential(frame, config, learner_id, initial_defenses)
    score = config['discount'] * potential - previous_potential
    outcome = outcome_reward(frame, learner_id)
    terminal = (config['win'] if outcome > 0 else config['loss'] if outcome < 0 else config['draw']) if frame.get('terminated') else 0.0
    return terminal + score, potential, {'outcome': terminal, 'score': score, 'ratingPotential': potential}
