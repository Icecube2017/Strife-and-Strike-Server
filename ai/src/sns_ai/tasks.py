"""Task metadata and reproducible, episode-weighted curricula; no hidden state."""
from __future__ import annotations

import copy
import json
from pathlib import Path

import numpy as np

EXCLUDED_CHARACTERS = frozenset({'character_loveless', 'c76173c7-70d9-44be-929d-1483d22635e9'})


def specialize_config(base, mode):
    """Isolate training/development episodes and select the state hybrid reward."""
    from .rewards import hybrid_reward, reward_config

    if mode not in ('duel', 'team', 'ffa'):
        raise ValueError(f'Unknown game mode: {mode}')
    config = copy.deepcopy(base)
    for cases in (base.get('cases', []), base.get('evaluation', {}).get('cases', [])):
        if any(case.get('mode') not in ('duel', 'team', 'ffa') for case in cases):
            raise ValueError('Mode splitting requires explicit game modes on every case')
    config['cases'] = [case for case in config.get('cases', []) if case['mode'] == mode]
    if not config['cases']:
        raise ValueError(f'Base config has no {mode} cases')
    evaluation = config.setdefault('evaluation', {})
    if 'cases' in evaluation:
        evaluation['cases'] = [case for case in evaluation['cases'] if case['mode'] == mode]
        if not evaluation['cases']:
            raise ValueError(f'Base evaluation has no {mode} cases')
    reward = config.get('reward', {})
    config['reward'] = (reward_config({'discount': config.get('gamma', 0.999), **reward})
                        if reward.get('mode') == 'hybrid' and reward.get('potential', 'state') == 'state'
                        else hybrid_reward(config.get('gamma', 0.999)))
    config['taskName'] = f"{base.get('taskName', 'training')}-{mode}-hybrid"
    return config


def scenario_catalog(directory, content=None):
    aliases = {key: c.get('wikiId', c['id']) for c in (content or {}).get('characters', [])
               for key in (c['id'], c.get('wikiId', c['id']))}
    result = {}
    for path in sorted(Path(directory).glob('*.json')):
        row = json.loads(path.read_text(encoding='utf-8'))
        if row['id'] in result:
            raise ValueError(f"Duplicate scenario ID: {row['id']}")
        players = [{**p, 'characterId': aliases.get(p['characterId'], p['characterId'])} for p in row['players']]
        if any(p['characterId'] in EXCLUDED_CHARACTERS for p in players):
            raise ValueError('Excluded character (恋慕) cannot appear in any scenario role')
        teams = {p['teamId'] for p in players}
        if len(players) == 2 and len(teams) == 2:
            mode = 'duel'
        elif len(teams) == len(players):
            mode = 'ffa'
        elif len(teams) >= 2:
            mode = 'team'
        else:
            raise ValueError('Scenarios require at least two teams')
        result[row['id']] = {'mode': mode, 'learners': [p['id'] for p in players],
            'teamIds': {p['id']: p['teamId'] for p in players},
            'characters': {p['id']: p['characterId'] for p in players},
            'seats': {p['id']: i for i, p in enumerate(players)},
            'characterTraits': {aliases.get(k, k): v for k, v in row.get('characterTraits', {}).items()},
            'heldOutCharacters': [aliases.get(c, c) for c in row.get('heldOutCharacters', [])],
            'split': row.get('split', 'train'), 'generalization': row.get('generalization', 'training')}
    if not result:
        raise ValueError('Scenario set is empty')
    return result


def expand_learner_ids(cases):
    """Expand each requested learner into a normal, independently weighted case."""
    result = []
    for case in cases:
        if 'learnerIds' not in case:
            result.append(case)
            continue
        ids = case['learnerIds']
        if ('learnerId' in case or not isinstance(ids, list) or not ids
                or any(not isinstance(p, str) or not p for p in ids) or len(set(ids)) != len(ids)):
            raise ValueError('Use either learnerId or a nonempty list of distinct learnerIds')
        fields = {k: v for k, v in case.items() if k != 'learnerIds'}
        result.extend(dict(fields, learnerId=actor) for actor in ids)
    return result


def resolve_cases(catalog, cases, *, unique=False):
    result, seen = [], set()
    for raw in expand_learner_ids(cases):
        case = copy.deepcopy(raw)
        if set(case) - {'scenarioId', 'learnerId', 'mode', 'weight'}:
            raise ValueError('Unknown task case fields')
        spec = catalog.get(case.get('scenarioId'))
        if spec is None or case.get('learnerId') not in spec['learners']:
            raise ValueError(f"Unknown scenario or learner: {case}")
        if case.get('mode', spec['mode']) != spec['mode']:
            raise ValueError('Task mode differs from scenario team structure')
        case['mode'] = spec['mode']
        case.update(characterId=spec['characters'][case['learnerId']], seat=spec['seats'][case['learnerId']],
                    split=spec['split'], generalization=spec['generalization'])
        case['traits'] = spec['characterTraits'].get(case['characterId'], [])
        weight = case.get('weight', 1)
        if type(weight) is not int or not 1 <= weight <= 100:
            raise ValueError('Task weight must be an integer from 1 to 100')
        key = (case['scenarioId'], case['learnerId'])
        if unique:
            case.pop('weight', None)
            if key in seen:
                continue
        seen.add(key)
        result.append(case)
    if not result or sum(c.get('weight', 1) for c in result) > 100000:
        raise ValueError('Empty or oversized task schedule')
    return result


def evaluation_tasks(settings):
    """Expand a Cartesian suite or a fixed sparse evaluation schedule.

    Retain the original case index for policy RNG seeding, regardless of dispatch.
    A schedule entry selects a case/seed pair for every configured opponent.
    """
    cases, seeds = settings['cases'], settings['seeds']
    if 'episodeSchedule' not in settings:
        pairs = [(i, seed) for i in range(len(cases)) for seed in seeds]
    else:
        if settings.get('purpose') not in ('developmentScreening', 'independentAcceptance'):
            raise ValueError('Sparse schedules require development screening or independent acceptance')
        schedule = settings['episodeSchedule']
        if not isinstance(schedule, list) or not schedule:
            raise ValueError('Sparse episode schedule must be a nonempty list')
        indices = {(c['scenarioId'], c['learnerId']): i for i, c in enumerate(cases)}
        if len(indices) != len(cases):
            raise ValueError('Sparse schedule requires unique cases')
        allowed_seeds, seen, pairs = set(seeds), set(), []
        for row in schedule:
            if not isinstance(row, dict) or set(row) != {'scenarioId', 'learnerId', 'seed'}:
                raise ValueError('Invalid sparse schedule entry fields')
            if (not isinstance(row['scenarioId'], str) or not isinstance(row['learnerId'], str)
                    or type(row['seed']) is not int):
                raise ValueError('Invalid sparse schedule entry types')
            case_key = row['scenarioId'], row['learnerId']
            if case_key not in indices or row['seed'] not in allowed_seeds:
                raise ValueError('Sparse schedule contains an unknown case or seed')
            pair = indices[case_key], row['seed']
            if pair in seen:
                raise ValueError('Sparse schedule contains duplicate case/seed pairs')
            seen.add(pair)
            pairs.append(pair)
        if {seed for _, seed in pairs} != allowed_seeds:
            raise ValueError('Sparse schedule must use every declared seed')
    teammates = settings.get('teammates')
    if teammates is not None and (not isinstance(teammates, list) or not teammates
            or any(t not in ('rules', 'random', 'snapshot', 'shared') for t in teammates)
            or len(set(teammates)) != len(teammates)):
        raise ValueError('teammates must be distinct rules, random, snapshot or shared policies')
    if settings.get('sampleSeats'):
        if settings.get('purpose') in ('developmentScreening', 'independentAcceptance'):
            raise ValueError('Seat sampling requires a separate diagnostic suite')
        return [(i, {**cases[i], 'seed': seed, 'opponent': 'pool'}) for i, seed in pairs]
    tasks = []
    for opponent in settings['opponents']:
        for i, seed in pairs:
            case = cases[i]
            context = {**case, 'seed': seed, 'opponent': opponent}
            if teammates and case.get('mode') == 'team' and case.get('hasTeammate', True):
                tasks.extend((i, {**context, 'teammate': t}) for t in teammates)
            else:
                tasks.append((i, context))
    return tasks


class CaseSchedule:
    """Every complete shuffled cycle has the exact configured episode mix."""
    def __init__(self, cases, seed, worker, low, high, *, balance_traits=False):
        self.cases, self.low, self.high = cases, low, high
        self.rng = np.random.default_rng(np.random.SeedSequence([seed, worker]))
        characters = {c.get('characterId'): set(c.get('traits', [])) for c in cases}
        frequency = {t: sum(t in traits for traits in characters.values()) for traits in characters.values() for t in traits}
        # A bounded mixture of character balance and inverse trait frequency.
        # Character exposure differs by at most 2x; seat/mode ratios are retained.
        def multiplicity(case):
            traits = case.get('traits', [])
            bonus = sum(1 / frequency[t] for t in traits) / len(traits) if traits else 0
            return round(10 * (1 + bonus)) if balance_traits else 1
        self.bag = [i for i, c in enumerate(cases) for _ in range(c.get('weight', 1) * multiplicity(c))]
        self.order = []
        self.position = 0

    def sample(self):
        if self.position == len(self.order):
            self.order = list(self.rng.permutation(self.bag))
            self.position = 0
        case = self.cases[self.order[self.position]]
        self.position += 1
        return case, int(self.rng.integers(self.low, self.high + 1))
