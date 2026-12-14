"""Generate semantic-coverage curricula with explainable complexity and holdouts."""
from __future__ import annotations

import argparse
import copy
import json
from pathlib import Path

import numpy as np

from .rule_features import RuleFeatures
from .tasks import EXCLUDED_CHARACTERS, specialize_config
from .rewards import hybrid_reward


def generate(content, *, seed=317, pilot_size=12, holdout_count=6, variants=2):
    rules = RuleFeatures(content)
    characters = [c for c in content['characters']
                  if c['id'] not in EXCLUDED_CHARACTERS and c.get('wikiId') not in EXCLUDED_CHARACTERS]
    profiles = {c['id']: rules.character_profile(c) for c in characters}
    signatures = {cid: profile.concepts for cid, profile in profiles.items()}
    if len(characters) <= pilot_size + holdout_count or pilot_size < 4 or variants < 1 or holdout_count < 2:
        raise ValueError('Need a pilot of at least four, an expansion and at least two held-out characters')
    frequency = {term: sum(term in s for s in signatures.values()) for terms in signatures.values() for term in terms}
    # Reserve a rare-mechanism character, then characters with common mechanisms.
    rare = max(characters, key=lambda c: (sum(1 / frequency[t] for t in signatures[c['id']]), c['id']))
    held = [rare]
    while len(held) < holdout_count:
        remaining = [c for c in characters if c not in held]
        def common_key(character):
            others = set().union(*(signatures[c['id']] for c in remaining if c != character))
            signature = signatures[character['id']]
            return (len(signature - others), -len(signature), profiles[character['id']].score, character['id'])
        held.append(min(remaining, key=common_key))
    training = [c for c in characters if c not in held]
    pilot, covered = [], set()
    complexity_scale = max(1.0, float(np.median([profiles[c['id']].score for c in training])))
    while len(pilot) < pilot_size:
        chosen = max((c for c in training if c not in pilot),
                     key=lambda c: (len(signatures[c['id']] - covered) /
                                    (1 + profiles[c['id']].score / complexity_scale),
                                    -profiles[c['id']].score, c['id']))
        pilot.append(chosen)
        covered |= signatures[chosen['id']]
    pilot.sort(key=lambda c: (profiles[c['id']].score, c['id']))
    training.sort(key=lambda c: (profiles[c['id']].score, c['id']))
    rng = np.random.default_rng(seed)
    stages = {}
    for stage, roster in [('mechanisms', pilot), ('official', training)]:
        seen = set().union(*(signatures[c['id']] for c in roster))
        scenarios, cases, holdout_cases = [], [], []
        for split, learners in [('train', roster), ('holdout', held)]:
            for character in learners:
                for mode, seats in [('duel', 2), ('team', 4), ('ffa', 4)]:
                    for seat in range(seats):
                        for variant in range(variants):
                            pool = [c for c in roster if c != character]
                            opponents = [pool[i] for i in rng.choice(len(pool), seats - 1, replace=False)]
                            lineup = opponents[:seat] + [character] + opponents[seat:]
                            # Randomize ally assignment independently of the learner seat.
                            labels = list(rng.permutation([0, 0, 1, 1])) if mode == 'team' else list(range(seats))
                            sid = f'{stage}-{split}-{character.get("wikiId", character["id"])}-{mode}-{seat}-{variant}'
                            players = [{'id': chr(97 + i), 'characterId': c.get('wikiId', c['id']),
                                        'teamId': f'team-{labels[i]}'} for i, c in enumerate(lineup)]
                            scenarios.append({'scenarioVersion': 1, 'id': sid, 'trainingMode': 'fullMatch',
                                'characterTraits': {c.get('wikiId', c['id']): c.get('traits', []) for c in lineup},
                                'split': split, 'heldOutCharacters': [c.get('wikiId', c['id']) for c in held],
                                'generalization': ('training' if split == 'train' else
                                    'seenMechanisms' if signatures[character['id']] <= seen else 'novelMechanisms'),
                                'players': players, 'deck': 'default', 'skillPool': 'default'})
                            case = {'scenarioId': sid, 'learnerId': chr(97 + seat), 'mode': mode,
                                    'weight': 6 if mode == 'duel' else 3}
                            (cases if split == 'train' else holdout_cases).append(case)
        stages[stage] = {'scenarios': scenarios, 'cases': cases, 'holdoutCases': holdout_cases,
                         'trainingCharacters': [c.get('wikiId', c['id']) for c in roster],
                         'heldOutCharacters': [c.get('wikiId', c['id']) for c in held],
                         'semanticModel': rules.semantics.contract(),
                         'selection': 'semantic coverage / (1 + score / training median); ascending score roster',
                         'characterProfiles': {c.get('wikiId', c['id']): profiles[c['id']].document()
                                               for c in [*roster, *held]}}
    return stages


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', type=Path, default=Path.cwd())
    parser.add_argument('--seed', type=int, default=317)
    parser.add_argument('--pilot-size', type=int, default=12)
    parser.add_argument('--holdout-count', type=int, default=6)
    parser.add_argument('--variants', type=int, default=2)
    parser.add_argument('--out', type=Path, default=Path('ai/generated/curricula'))
    args = parser.parse_args()
    root = args.root.resolve()
    content = json.loads((root / 'content/content_items.json').read_text(encoding='utf-8'))
    base = json.loads((root / 'ai/configs/full-match-self-play.json').read_text(encoding='utf-8'))
    for stage, spec in generate(content, seed=args.seed, pilot_size=args.pilot_size,
                                holdout_count=args.holdout_count, variants=args.variants).items():
        directory = root / args.out / f'composable-{stage}'
        if directory.exists():
            raise ValueError(f'Curriculum already exists: {directory}')
        directory.mkdir(parents=True)
        for scenario in spec['scenarios']:
            (directory / f'{scenario["id"]}.json').write_text(json.dumps(scenario, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        config = copy.deepcopy(base)
        config.update(cases=spec['cases'], scenarioSet=directory.relative_to(root).as_posix(),
                      taskName=f'composable-{stage}-v4', rolloutSteps=256, batchSize=64,
                      maximumLearnerSteps=100000, maximumKernelDecisions=100000, encoder={'candidate_capacity': 1024})
        config['evaluation']['maximumLearnerSteps'] = 100000
        config['heldOutCharacters'] = spec['heldOutCharacters']
        config['balanceTraits'] = True
        config['reward'] = hybrid_reward(config['gamma'])
        config['evaluation']['cases'] = [c for c in spec['cases'] if c['scenarioId'].endswith('-0')]
        def write(path, value):
            path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        write(directory.parent / f'composable-{stage}.json', config)
        baseline = copy.deepcopy(config)
        baseline['taskName'] = f'{config["taskName"]}-baseline-hybrid'
        write(directory.parent / f'composable-{stage}-baseline.json', baseline)
        for mode in ('team', 'ffa'):
            specialist = specialize_config(config, mode)
            if mode == 'team':
                specialist['algorithm'] = 'mappo'
            write(directory.parent / f'composable-{stage}-{mode}.json', specialist)
        suite = {'cases': [{k: v for k, v in c.items() if k != 'weight'} for c in spec['holdoutCases']],
                 'seeds': list(range(19000001, 19000021)), 'opponents': ['rules', 'random'],
                 'deterministic': True, 'maximumLearnerSteps': 100000}
        write(directory.parent / f'composable-{stage}-holdout.json', suite)
        acceptance = {**suite, 'cases': [*suite['cases'],
            *[{k: v for k, v in c.items() if k != 'weight'} for c in spec['cases'] if c['scenarioId'].endswith('-0')]]}
        write(directory.parent / f'composable-{stage}-acceptance.json', acceptance)
        write(directory / 'roster.manifest', {k: v for k, v in spec.items() if k not in ('scenarios', 'cases', 'holdoutCases')})


if __name__ == '__main__':
    main()
