"""Public rule vocabulary plus relational semantics and explainable complexity.

The versioned model contract includes a static semantic graph, not prose or an
empirically validated estimate of how hard a character is to learn.
"""
from __future__ import annotations

import math
from collections import OrderedDict
import numpy as np

from .rule_semantics import DIMENSIONS, IGNORED, METRICS, RuleSemantics
from .rule_trees import RuleTrees

ENUMS = {'op', 'on', 'target', 'to', 'resource', 'stat', 'ref', 'query',
         'limitWindow', 'reset', 'phase', 'decayPhase', 'resourcePolicy', 'mechanism'}


class RuleFeatures:
    version = 3

    def __init__(self, content):
        self.rows = {g: {r['id']: r for r in content.get(g, [])}
                     for g in ('traits', 'cards', 'skills', 'statuses', 'marks', 'races', 'templates')}
        self.semantics = RuleSemantics(content)
        self.trees = RuleTrees(content)
        terms = set()
        self.modes = {'self', 'attack'}
        for group, rows in self.rows.items():
            for row in rows.values():
                terms.update(k for k, _ in self.leaves(row))
                profile = self.semantics.definition(group, row['id'])
                terms.update(f'semantic:{term}' for term in profile.concepts)
                active = row.get('active') or {}
                self.modes.update((active.get('options') or {}).keys())
        for character in content.get('characters', []):
            terms.update(f'semantic:{term}' for term in self.semantics.character(character).concepts)
        terms.update(f'semantic:{term}' for term in
                     ('interaction:shared-state', 'interaction:potential-trigger-chain', 'interaction:reference-cycle'))
        terms.update(f'complexity:metric:{name}' for name in METRICS)
        terms.update(f'complexity:dimension:{name}' for name in DIMENSIONS)
        terms.add('complexity:score')
        self.terms = ['unknown', *sorted(terms)]
        self.indices = {k: i for i, k in enumerate(self.terms)}
        self.modes = sorted(self.modes)
        self.cache = {}
        self.combined_cache = OrderedDict()

    def leaves(self, value, context='rule'):
        if isinstance(value, dict):
            operation = value.get('op') if isinstance(value.get('op'), str) else context
            for key, child in sorted(value.items()):
                if key in IGNORED:
                    continue
                if context == 'rule':
                    yield f'mechanism:{key}', 1
                if key in ENUMS and isinstance(child, str):
                    yield f'{key}:{child}', 1
                elif isinstance(child, (bool, int, float)):
                    yield f'parameter:{operation}:{key}:present', 1
                    yield f'parameter:{operation}:{key}:value', math.copysign(math.log1p(abs(child)) / 16, child)
                yield from self.leaves(child, str(operation))
        elif isinstance(value, list):
            for child in value:
                yield from self.leaves(child, context)

    @property
    def width(self):
        return len(self.terms)

    def encode(self, value):
        return self._encode(value, self.semantics.analyze(value))

    def _encode(self, value, profile):
        result = np.zeros(self.width, dtype=np.float32)
        for key, number in self.leaves(value):
            result[self.indices.get(key, 0)] += number
        self._write_profile(result, profile)
        return np.clip(result, -1, 1)

    def _write_profile(self, result, profile):
        for term in profile.concepts:
            result[self.indices.get(f'semantic:{term}', 0)] = 1
        for name, number in profile.metrics.items():
            result[self.indices[f'complexity:metric:{name}']] = number / (1 + number)
        for name, number in profile.dimensions.items():
            result[self.indices[f'complexity:dimension:{name}']] = number / (16 + number)
        result[self.indices['complexity:score']] = profile.score / (64 + profile.score)

    def definition(self, group, did):
        key = group, did
        if key not in self.cache:
            resolved = self.semantics.lookup.get(did, key)
            row = self.rows.get(group, {}).get(resolved[1], {}) if resolved[0] == group else {}
            result = self._encode(row, self.semantics.definition(group, did))
            # Keep the lexical summary separate from transitive semantic metrics.
            def linked(value):
                if isinstance(value, dict):
                    for field, child in value.items():
                        if field in ('statusId', 'markId') and isinstance(child, str):
                            yield ('statuses' if field == 'statusId' else 'marks'), child
                        yield from linked(child)
                elif isinstance(value, list):
                    for child in value:
                        yield from linked(child)
            for g, ref in set(linked(row)):
                resolved = self.semantics.lookup.get(ref, (g, ref))
                for term, number in self.leaves(self.rows[g].get(resolved[1], {})):
                    result[self.indices.get(term, 0)] += number
            self.cache[key] = np.clip(result, -1, 1)
        return self.cache[key]

    def profile(self, group, did):
        return self.semantics.definition(group, did)

    def character_profile(self, character):
        return self.semantics.character(character)

    def combined(self, definitions):
        """Merge lexical summaries, then compute joint complexity before scaling.

        Summing normalized per-trait complexities would saturate and miss shared
        state. The bounded cache also handles changing public skill/status sets.
        """
        key = tuple(sorted(set((group, did) for group, did in definitions if did)))
        if key not in self.combined_cache:
            result = np.zeros(self.width, dtype=np.float32)
            for group, did in key:
                result += self.definition(group, did)
            self._write_profile(result, self.semantics.definitions(key))
            self.combined_cache[key] = np.clip(result, -1, 1)
            if len(self.combined_cache) > 256:
                self.combined_cache.popitem(last=False)
        self.combined_cache.move_to_end(key)
        return self.combined_cache[key]

    def manifest(self):
        return {'version': self.version, 'terms': self.terms, 'traitModes': self.modes,
                'structuredTrees': self.trees.manifest(),
                'aggregation': 'lexical sum-clipped; numeric signed-log1p/16; lexical status-mark-depth-1',
                'semantics': {**self.semantics.contract(),
                              'dimensionEncoding': 'x/(16+x)', 'scoreEncoding': 'x/(64+x)'}}


def main():
    """Export a reviewable ranking without starting training or a game kernel."""
    import argparse
    import json
    from pathlib import Path

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=Path.cwd())
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    root = args.root.resolve()
    content = json.loads((root / 'content/content_items.json').read_text(encoding='utf-8'))
    rules = RuleFeatures(content)

    def entry(row, profile):
        return {key: row[key] for key in ('id', 'wikiId', 'name') if key in row} | profile.document()

    report = {'ruleFeatureVersion': rules.version, 'semanticModel': rules.semantics.contract(),
              'characters': sorted((entry(c, rules.character_profile(c)) for c in content['characters']),
                                   key=lambda row: (row['score'], row['id'])),
              'traits': sorted((entry(t, rules.profile('traits', t['id'])) for t in content['traits']),
                               key=lambda row: (row['score'], row['id']))}
    target = root / args.out
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(f'Exported {len(report["characters"])} characters and {len(report["traits"])} traits to {target}')


if __name__ == '__main__':
    main()
