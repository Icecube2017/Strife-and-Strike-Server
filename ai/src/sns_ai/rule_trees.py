"""Ordered executable rule trees and their frozen, shared model dictionary.

Only visible entities supply dictionary references. The dictionary contains
public definitions, never hidden instances or runtime state.
"""
from __future__ import annotations

import json
import math

from gymnasium import spaces

from .rule_semantics import GROUPS, IGNORED


class RuleTrees:
    version = 1
    groups = (*GROUPS, 'characters')
    columns = ('parent', 'ordinal', 'type', 'field', 'literal', 'magnitude', 'reference')
    types = ('padding', 'object', 'array', 'null', 'boolean', 'integer', 'float', 'string')

    def __init__(self, content):
        definitions = []
        self.lookup = {}
        self.modes = {}
        for group in self.groups:
            for row in sorted(content.get(group, []), key=lambda r: r['id']):
                index = len(definitions) + 1
                definitions.append((group, row['id'], None, row))
                for alias in (row['id'], row.get('wikiId')):
                    if alias:
                        key = group, alias
                        if key in self.lookup and self.lookup[key] != index:
                            raise ValueError(f'Ambiguous rule reference: {group}:{alias}')
                        self.lookup[key] = index
        # Active mode rules get their own root rather than a mixture of modes.
        for group, did, _, row in list(definitions):
            if group == 'traits' and row.get('active'):
                for mode, value in sorted((row['active'].get('options') or {}).items()):
                    self.modes[did, mode] = len(definitions) + 1
                    selected = {**row, 'active': {**row['active'], 'options': {mode: value}}}
                    definitions.append(('traitModes', did, mode, selected))

        fields, literals = set(), set()

        def resolve(value, field):
            if field == 'ref' and value.startswith('variables.'):
                name, _, tail = value[len('variables.'):].partition('.')
                return self.lookup.get(('variables', name), 0), 'variables' + ('.' + tail if tail else '')
            if field:
                for group in self.groups:
                    singular = 'status' if group == 'statuses' else group[:-1]
                    lowered = field.lower()
                    if (lowered in (singular, group, 'definitionid') or
                            lowered.endswith((singular + 'id', singular + 'ids'))):
                        linked = self.lookup.get((group, value))
                        if linked:
                            return linked, None
            return 0, value

        def nodes(value, group, *, parent=0, ordinal=1, field=None,
                  binding=None, root=True, result=None):
            if result is None:
                result = []
            field = f'@{group}' if root else field
            if field is not None:
                fields.add(field)
            literal, magnitude, reference = None, 0.0, 0
            if isinstance(value, dict):
                kind = 'object'
            elif isinstance(value, list):
                kind = 'array'
            elif value is None:
                kind = 'null'
            elif isinstance(value, bool):
                kind, literal = 'boolean', 'true' if value else 'false'
                magnitude = float(value)
            elif isinstance(value, (int, float)):
                if not math.isfinite(value):
                    raise ValueError('Nonfinite rule parameter')
                kind = 'integer' if isinstance(value, int) else 'float'
                # The literal retains the exact JSON number even if the float
                # magnitude rounds. Parameters are never summed across nodes.
                literal = json.dumps(value, allow_nan=False)
                magnitude = math.tanh(math.asinh(value) / 16)
            elif isinstance(value, str):
                kind = 'string'
                reference, literal = resolve(value, binding)
                if not reference:
                    literal = value
            else:
                raise ValueError(f'Unsupported rule value: {type(value).__name__}')
            if literal is not None:
                literals.add(literal)
            result.append([parent, ordinal, self.types.index(kind), field, literal, magnitude, reference])
            index = len(result)
            if isinstance(value, dict):
                children = [(k, v) for k, v in sorted(value.items())
                            if k not in (IGNORED - {'id'}) and not (root and k == 'id')]
                for position, (key, child) in enumerate(children, 1):
                    nodes(child, group, parent=index, ordinal=position, field=key,
                          binding=key, root=False, result=result)
            elif isinstance(value, list):
                for position, child in enumerate(value, 1):
                    nodes(child, group, parent=index, ordinal=position, binding=binding,
                          root=False, result=result)
            return result

        trees = [nodes(row, group) for group, _, _, row in definitions]
        self.fields, self.literals = [None, *sorted(fields)], [None, *sorted(literals)]
        field_ids = {v: i for i, v in enumerate(self.fields)}
        literal_ids = {v: i for i, v in enumerate(self.literals)}
        self.trees = [[]]
        for tree in trees:
            self.trees.append([[p, o, t, field_ids[f], literal_ids[v], n, r]
                               for p, o, t, f, v, n, r in tree])
        self.definitions = [None, *[[g, did, mode] for g, did, mode, _ in definitions]]
        self.capacity = max(1, *(len(t) for t in self.trees))
        if self.scale > 2**24 or max(len(self.fields), len(self.literals), self.capacity) > 2**24:
            raise ValueError('Rule dictionary exceeds exact float32 index capacity')

    def reference(self, group, did, mode=None):
        if not did:
            return 0
        index = self.lookup.get((group, did))
        if index is None:
            raise ValueError(f'Missing structured rule definition: {group}:{did}')
        if mode is not None and group == 'traits':
            canonical = self.definitions[index][1]
            return self.modes.get((canonical, mode), index)
        return index

    @property
    def scale(self):
        return len(self.trees)

    def token(self, group, did, mode=None):
        return self.reference(group, did, mode) / self.scale

    def manifest(self):
        return {'version': self.version, 'columns': list(self.columns), 'types': list(self.types),
                'fields': self.fields, 'literals': self.literals, 'definitions': self.definitions,
                'trees': self.trees, 'nodeCapacity': self.capacity, 'referenceScale': self.scale,
                'ordering': 'preorder; sorted object fields; ordered arrays; 1-based parent and ordinal',
                'numbers': 'exact typed JSON literal plus tanh(asinh(x)/16); no sum or clipping',
                'references': 'typed ID fields and variables refs; aliases resolved; cycles retained',
                'ignored': sorted(IGNORED - {'id'}), 'rootId': 'ignored; nested binding IDs retained'}


class RuleObservationSpace(spaces.Dict):
    """Save the static public dictionary with SB3 policies, outside rollouts.

    Standalone self-play policies and full checkpoints both save the Gym space.
    Equality checks the dictionary contents as well as observation tensor shapes.
    """

    def __init__(self, mapping, rule_trees):
        super().__init__(mapping)
        self.rule_trees = rule_trees

    def __eq__(self, other):
        return (isinstance(other, RuleObservationSpace) and super().__eq__(other)
                and self.rule_trees == other.rule_trees)
