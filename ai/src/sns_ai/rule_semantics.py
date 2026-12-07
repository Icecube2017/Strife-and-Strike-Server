"""Static, ID-independent semantics of executable rules (not a difficulty oracle).

We retain relations between triggers, guards, branches and ordered effects, walk
the definition graph, and measure seven explainable dimensions. Scores are a
versioned heuristic; damage magnitude is deliberately not cognitive complexity.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
import math


IGNORED = {'id', 'wikiId', 'wikiUuid', 'name', 'description', 'aliases',
           'runtimeDisplay', 'comment', 'wikiCooldownCode', 'label'}
GROUPS = ('traits', 'cards', 'skills', 'statuses', 'marks', 'races', 'templates', 'variables')
PREDICATES = {'eq', 'ne', 'gt', 'gte', 'lt', 'lte', 'all', 'any', 'not', 'contains',
              'intersects', 'relation', 'hasStatus', 'hasMark', 'hasShield',
              'hasStatusQuery', 'hpBelowFraction', 'counterEquals', 'isLowest', 'playedCard', 'variable'}
ARITHMETIC = {'add', 'subtract', 'multiply', 'divide', 'modulo', 'min', 'max',
              'floor', 'ceil', 'livingCount'}
CHOICES = {'choose', 'chooseCards', 'chooseTargets', 'chooseObjects', 'selectOption',
           'selectCharacters', 'generateChosenCard'}
CONTROL = {'conditional', 'roll', 'schedule', 'withTargets', 'resolve', 'armTrigger'}
MULTI_TARGETS = {'all', 'allies', 'enemies', 'others'}
MEMORY_QUERIES = {'counter', 'variableNumber', 'variableMapValue', 'variableNewTagCount'}
HISTORY_QUERIES = {'damageReceivedThisGlobalRound', 'damageDealtThisGlobalRound',
                   'discardedCount', 'eventTagCount', 'eventTotalTagCount'}
RESOURCES = {
    'damage': 'life', 'heal': 'life', 'payLife': 'life', 'restoreLife': 'life',
    'healToFraction': 'life', 'stealLife': 'life', 'shield': 'shield',
    'transferShield': 'shield', 'modifyMp': 'mp', 'transferMp': 'mp',
    'draw': 'hand', 'randomDiscard': 'hand', 'discardHand': 'hand',
    'moveCards': 'hand', 'swapHands': 'hand', 'chooseCards': 'hand',
    'modifyMark': 'mark', 'transferMarks': 'mark', 'flipMarks': 'mark',
    'applyStatus': 'status', 'addStatus': 'status', 'editStatus': 'status',
    'removeStatuses': 'status', 'modifyOwnStatus': 'status', 'convertStatus': 'status',
    'swapStatuses': 'status', 'settleStatus': 'status',
    'modifyStat': 'stat', 'modifyCooldown': 'cooldown', 'drawSkill': 'skill',
    'borrowSkill': 'skill', 'copySkillFromPool': 'skill',
}
STATE_WRITES = {'modifyMark', 'transferMarks', 'flipMarks', 'applyStatus', 'addStatus',
                'editStatus', 'removeStatuses', 'modifyOwnStatus', 'convertStatus',
                'swapStatuses', 'settleStatus'}
# Potential causal edges, not a simulation: guards/targets may prevent firing.
EMITS = {
    'damage': {'hpLost', 'damageReceived', 'damageDealt'},
    'payLife': {'hpLost'}, 'stealLife': {'hpLost', 'healed'}, 'heal': {'healed'},
    'applyStatus': {'statusApplied'}, 'addStatus': {'statusApplied'},
    'draw': {'cardsGained'}, 'discardHand': {'cardsLost'}, 'randomDiscard': {'cardsLost'},
    'prepareAttack': {'attackPreparing'},
}
# Kernel module contracts. These add semantic capabilities hidden behind native
# dispatch. Unknown modules remain explicit opaque nodes, never silently "simple".
MODULES = {
    'turn_save': ('state:snapshot', 'temporal:restore', 'decision:optional'),
    'action_recording': ('state:action-history', 'temporal:replay'),
    'damage_resource': ('state:accumulator', 'interaction:resource-conversion'),
    'decree': ('state:per-target', 'temporal:round', 'decision:option'),
    'choose_damage_roll': ('decision:option', 'stochastic:roll'),
    'dream_craft': ('interaction:status-conversion', 'decision:optional'),
    'fruit_attack': ('interaction:resource-conversion',),
    'nightmare': ('state:accumulator', 'temporal:threshold', 'interaction:settlement'),
    'summon_defense': ('state:summons', 'stochastic:roll', 'interaction:redirect'),
    'negative_mp_aura': ('scope:enemies', 'stochastic:roll'),
    'life_threshold': ('control:threshold', 'state:once'),
    'card_life_rule': ('control:branch', 'decision:optional'),
    'prey': ('state:per-target', 'interaction:damage-modifier'),
    'tag_rewards': ('state:accumulator', 'control:branch'),
    'rotating_card_effects': ('state:sequence', 'control:branch'),
    'time_reserve': ('state:reserve', 'temporal:round', 'decision:optional'),
    'discard_reserve': ('state:reserve', 'interaction:resource-conversion'),
    'skill_refund_divisor': ('interaction:resource-conversion',),
    'buddy_block': ('scope:allies', 'interaction:redirect', 'decision:optional'),
    'support_stance': ('state:history', 'temporal:round', 'stochastic:roll'),
    'damage_share': ('scope:allies', 'interaction:redirect'),
    'played_card_recovery': ('interaction:resource-conversion',),
    'repeat_card_replacement': ('state:per-card', 'control:threshold'),
    'copyPublicSkill': ('decision:option', 'interaction:copy'),
    'replayRecord': ('state:action-history', 'temporal:replay', 'decision:option'),
}

# Each dimension is sum(weight * log2(1 + metric)). Fixed scales make profiles
# comparable across catalogs; no roster-dependent min/max normalization.
DIMENSIONS = {
    'control': {'predicates': 1, 'condition_depth': 2, 'branches': 2, 'control_depth': 2,
                'thresholds': 1},
    'decision': {'choices': 2, 'choice_options': 1, 'active_modes': 1, 'cost_resources': 1},
    'temporal': {'triggers': 1, 'schedules': 2, 'history_reads': 2, 'rate_limits': 1,
                 'temporal_contracts': 2},
    'state': {'state_slots': 2, 'state_reads': 1, 'state_writes': 1,
              'structured_slots': 2, 'persistent_slots': 1, 'state_contracts': 2},
    'interaction': {'reference_edges': 1, 'reference_depth': 2, 'reference_cycles': 2,
                    'potential_trigger_links': 1, 'shared_state_links': 2,
                    'resource_kinds': 1, 'interaction_contracts': 1},
    'computation': {'expressions': 1, 'expression_depth': 2, 'dynamic_values': 1,
                    'random_nodes': 1},
    'breadth': {'effects': 1, 'effect_kinds': 1, 'passive_rules': 1, 'target_kinds': 1,
                'group_targets': 1, 'native_modules': 1, 'opaque_modules': 2},
}
METRICS = tuple(sorted({key for weights in DIMENSIONS.values() for key in weights}
                       | {'reference_nodes', 'unresolved_references', 'trait_count'}))


@dataclass
class SemanticProfile:
    metrics: dict[str, int]
    concepts: frozenset[str]
    dimensions: dict[str, float]
    score: float

    def document(self):
        return {'metrics': dict(self.metrics), 'dimensions': dict(self.dimensions),
                'score': self.score, 'concepts': sorted(self.concepts)}


class RuleSemantics:
    version = 1

    def __init__(self, content):
        self.rows = {g: {r['id']: r for r in content.get(g, [])} for g in GROUPS}
        self.lookup = {}
        for group, rows in self.rows.items():
            for did, row in rows.items():
                for name in (did, row.get('wikiId')):
                    if name:
                        self.lookup[name] = (group, did)
        self.cache = {}

    @staticmethod
    def contract():
        return {'version': RuleSemantics.version, 'dimensions': DIMENSIONS,
                'score': 'sum of dimension scores; each metric uses log2(1+x)',
                'metricEncoding': 'x/(1+x)', 'relationEncoding': 'presence',
                'references': 'transitive, unique definitions; SCC-condensed depth',
                'nativeModules': {k: list(v) for k, v in sorted(MODULES.items())},
                'interpretation': 'static structural estimate, not measured learning difficulty'}

    def definition(self, group, did):
        key = self.lookup.get(did, (group, did))
        if key[0] != group or key[1] not in self.rows.get(group, {}):
            return self.analyze({})
        if key not in self.cache:
            self.cache[key] = self._analyze([key])
        return self.cache[key]

    def character(self, character):
        # Traits are analyzed jointly, so cross-trait state/event links survive.
        return self.definitions([('traits', t) for t in character.get('traits', [])])

    def definitions(self, definitions):
        roots = list(dict.fromkeys(self.lookup.get(did, (group, did)) for group, did in definitions))
        return self._analyze(roots, trait_count=sum(g == 'traits' for g, _ in roots))

    def analyze(self, value):
        return self._analyze([], inline=value)

    def _analyze(self, roots, *, inline=None, trait_count=0):
        metrics = Counter({name: 0 for name in METRICS})
        metrics['trait_count'] = trait_count
        concepts = Counter()
        graph = defaultdict(set)
        effects, targets, resources, cost_resources, slots = set(), set(), set(), set(), set()
        reads, writes = defaultdict(set), defaultdict(set)
        handlers = []
        visited = set()

        def concept(name):
            concepts[name] += 1

        def slot(name, owner, kind='variable'):
            key = self.lookup.get(name)
            if kind == 'counter':
                return (owner, name)
            return key if key and key[0] == 'variables' else ('variable', name)

        def walk(value, owner, *, trigger=None, handler=None, guard=(), branch='body',
                 parent=None, condition_depth=0, expression_depth=0, control_depth=0,
                 field=None):
            if isinstance(value, str):
                linked = self.lookup.get(value)
                if linked:
                    graph[owner].add(linked)
                    concept(f'link:{linked[0]}')
                    if linked[0] in ('statuses', 'marks'):
                        slots.add(linked)
                        writing = parent in STATE_WRITES
                        (writes if writing else reads)[linked].add(owner)
                        metrics['state_writes' if writing else 'state_reads'] += 1
                elif field and any(field.lower().endswith(kind + suffix)
                                   for kind in ('status', 'mark', 'trait', 'skill', 'card')
                                   for suffix in ('id', 'ids')):
                    metrics['unresolved_references'] += 1
                return
            if isinstance(value, list):
                previous = None
                for child in value:
                    if isinstance(child, dict) and isinstance(child.get('op'), str):
                        op = child['op']
                        if previous and field in (None, 'effects', 'otherwise', 'onHit', 'turnStart', 'turnEnd'):
                            concept(f'sequence:{previous}->{op}')
                        previous = op
                    walk(child, owner, trigger=trigger, handler=handler, guard=guard,
                         branch=branch, parent=parent, condition_depth=condition_depth,
                         expression_depth=expression_depth, control_depth=control_depth, field=field)
                return
            if not isinstance(value, dict):
                return

            if field is None and owner[0] != 'variables' and 'op' not in value:
                for key, child in value.items():
                    if key not in IGNORED | {'triggers', 'effects', 'active', 'counters', 'mechanisms'} and child is not False and child is not None:
                        metrics['passive_rules'] += 1
                        concept(f'passive:{key}')

            op = value.get('op')
            if not isinstance(op, str):
                op = None
            on = value.get('on')
            if isinstance(on, str):
                trigger = on
                metrics['triggers'] += 1
                concept(f'trigger:{on}')
                handler = len(handlers)
                handlers.append({'on': on, 'emits': set()})
            for key in ('phase', 'decayPhase', 'reset', 'limitWindow', 'per'):
                if isinstance(value.get(key), str):
                    concept(f'clock:{key}:{value[key]}')
            for key in ('kind', 'operation', 'comparison'):
                if isinstance(value.get(key), str):
                    concept(f'{key}:{value[key]}')
            if value.get('threshold') is not None:
                metrics['thresholds'] += 1
                concept('control:threshold')
            if value.get('limit') or any(key.startswith('maxUses') for key in value):
                metrics['rate_limits'] += 1
                concept('temporal:usage-limit')
            if op in PREDICATES:
                condition_depth += 1
                metrics['predicates'] += 1
                metrics['condition_depth'] = max(metrics['condition_depth'], condition_depth)
                concept(f'predicate:{op}')
            elif op in ARITHMETIC:
                expression_depth += 1
                metrics['expressions'] += 1
                metrics['expression_depth'] = max(metrics['expression_depth'], expression_depth)
            elif op:
                metrics['effects'] += 1
                effects.add(op)
                concept(f'effect:{op}')
                if trigger:
                    concept(f'trigger:{trigger}->effect:{op}')
                for predicate in guard:
                    concept(f'guard:{predicate}->effect:{op}')
                concept(f'branch:{branch}->effect:{op}')
                if handler is not None:
                    handlers[handler]['emits'].update(EMITS.get(op, ()))
                if op in RESOURCES:
                    resources.add(RESOURCES[op])
            if op and parent:
                concept(f'ast:{parent}->{op}')
            if op in CONTROL or op in CHOICES:
                control_depth += 1
                metrics['control_depth'] = max(metrics['control_depth'], control_depth)
            if op == 'conditional':
                metrics['branches'] += 1 + bool(value.get('otherwise'))
            if op in CHOICES:
                metrics['choices'] += 1
                options = value.get('options', [])
                metrics['choice_options'] += len(options) if isinstance(options, (list, dict)) else 0
                concept(f'decision:{op}')
            if op in ('roll', 'randomDiscard', 'generateRandomAction', 'diceContest'):
                metrics['random_nodes'] += 1
                concept('stochastic:roll' if op == 'roll' else 'stochastic:selection')
            if op in ('schedule', 'armTrigger', 'grantExtraTurns'):
                metrics['schedules'] += 1
                concept(f'temporal:{op}')

            ref = value.get('ref')
            query = value.get('query')
            if isinstance(ref, str):
                metrics['dynamic_values'] += 1
                # Arbitrary variable/local names never become semantic terms.
                prefix, _, tail = ref.partition('.')
                concept(f'read:{prefix}' if prefix in ('variables', 'local', 'item') else f'read:{ref}')
                if prefix == 'variables':
                    key = slot(tail, owner)
                    slots.add(key)
                    reads[key].add(owner)
                    metrics['state_reads'] += 1
                    if key[0] == 'variables':
                        graph[owner].add(key)
                        concept('link:variables')
                if 'ThisRound' in ref or 'ThisTurn' in ref or ref.startswith('game.'):
                    metrics['history_reads'] += 1
            if isinstance(query, str):
                metrics['dynamic_values'] += 1
                concept(f'query:{query}')
                if query in MEMORY_QUERIES:
                    metrics['state_reads'] += 1
                if query in HISTORY_QUERIES:
                    metrics['history_reads'] += 1
            for key in ('counter', 'variable'):
                name = value.get(key)
                if isinstance(name, str):
                    state = slot(name, owner, key)
                    slots.add(state)
                    writing = op in ('modifyVariable', 'setCounter') or field in ('accumulate', 'counterUpdates')
                    (writes if writing else reads)[state].add(owner)
                    if writing:
                        metrics['state_writes'] += 1
                    elif query not in MEMORY_QUERIES:
                        metrics['state_reads'] += 1
            counters = value.get('counters')
            if isinstance(counters, list):
                for counter in counters:
                    if isinstance(counter, dict) and 'id' in counter:
                        slots.add((owner, counter['id']))
                        if counter.get('reset', 'never') == 'never':
                            metrics['persistent_slots'] += 1
            if owner[0] == 'variables' and field is None:
                slots.add(owner)
                if value.get('type') in ('map', 'set', 'list'):
                    metrics['structured_slots'] += 1
                if value.get('reset') == 'never':
                    metrics['persistent_slots'] += 1
                concept(f'state:{value.get("type", "number")}')
                concept(f'state-reset:{value.get("reset", "never")}')
            for name in ('target', 'to', 'scope', 'subject'):
                target = value.get(name)
                if isinstance(target, str):
                    targets.add(target)
                    concept(f'{name}:{target}')
                    if op:
                        concept(f'effect-target:{op}:{target}')
                    if target in MULTI_TARGETS:
                        metrics['group_targets'] += 1
            costs = value.get('costs')
            if isinstance(costs, list):
                for cost in costs:
                    if isinstance(cost, dict) and isinstance(cost.get('resource'), str):
                        resources.add(cost['resource'])
                        cost_resources.add(cost['resource'])
            for key, resource in (('mpCost', 'mp'), ('discardCount', 'handCard'), ('markCosts', 'mark')):
                if value.get(key):
                    cost_resources.add(resource)
            active = value.get('active')
            if isinstance(active, dict):
                options = active.get('options')
                metrics['active_modes'] += len(options) if isinstance(options, dict) else 1
                concept('decision:active')
                if isinstance(options, dict):
                    metrics['choice_options'] += len(options)
            modules = dict(value.get('mechanisms') or {})
            if isinstance(value.get('mechanism'), str):
                modules[value['mechanism']] = {}
            for name in modules:
                metrics['native_modules'] += 1
                concept(f'native:{name}')
                capabilities = MODULES.get(name)
                if capabilities is None:
                    metrics['opaque_modules'] += 1
                    concept('native:opaque')
                for capability in capabilities or ():
                    concept(capability)
                    prefix = capability.split(':')[0]
                    metric = {'state': 'state_contracts', 'temporal': 'temporal_contracts',
                              'interaction': 'interaction_contracts', 'decision': 'choices',
                              'control': 'branches', 'stochastic': 'random_nodes',
                              'scope': 'group_targets'}[prefix]
                    metrics[metric] += 1

            predicates = tuple(predicate_ops(value.get('when'))) + tuple(predicate_ops(value.get('guard')))
            for key, child in sorted(value.items()):
                if key in IGNORED:
                    continue
                next_branch = branch
                if key == 'otherwise':
                    next_branch = 'else'
                elif key == 'effects' and op == 'conditional':
                    next_branch = 'then'
                walk(child, owner, trigger=trigger, handler=handler,
                     guard=guard + predicates if key not in ('when', 'guard') else guard,
                     branch=next_branch, parent=op or parent,
                     condition_depth=condition_depth, expression_depth=expression_depth,
                     control_depth=control_depth, field=key)

        def predicate_ops(value):
            if isinstance(value, dict):
                if value.get('op') in PREDICATES:
                    yield value['op']
                for key, child in value.items():
                    if key not in IGNORED:
                        yield from predicate_ops(child)
            elif isinstance(value, list):
                for child in value:
                    yield from predicate_ops(child)

        pending = list(roots)
        if inline is not None:
            walk(inline, ('inline', 'root'))
            pending.extend(sorted(graph[('inline', 'root')]))
        while pending:
            key = pending.pop()
            if key in visited:
                continue
            visited.add(key)
            row = self.rows.get(key[0], {}).get(key[1])
            if row is None:
                metrics['unresolved_references'] += 1
                continue
            walk(row, key)
            pending.extend(sorted(graph[key]))
        metrics['reference_nodes'] = len(visited)
        metrics['reference_edges'] = sum(len(v) for v in graph.values())
        metrics['reference_depth'], metrics['reference_cycles'] = graph_shape(graph)
        metrics['state_slots'] = len(slots)
        metrics['shared_state_links'] = sum(len({(a, b) for a in reads[s] for b in writes[s] if a != b})
                                            for s in slots)
        metrics['potential_trigger_links'] = sum(b['on'] in a['emits']
                                                  for a in handlers for b in handlers)
        metrics['effect_kinds'] = len(effects)
        metrics['target_kinds'] = len(targets)
        metrics['resource_kinds'] = len(resources)
        metrics['cost_resources'] = len(cost_resources)
        for resource in resources:
            concept(f'resource:{resource}')
        if metrics['shared_state_links']:
            concept('interaction:shared-state')
        if metrics['potential_trigger_links']:
            concept('interaction:potential-trigger-chain')
        if metrics['reference_cycles']:
            concept('interaction:reference-cycle')
        dimensions = {name: sum(weight * math.log2(1 + metrics[key]) for key, weight in weights.items())
                      for name, weights in DIMENSIONS.items()}
        return SemanticProfile(dict(metrics), frozenset(concepts), dimensions, sum(dimensions.values()))


def graph_shape(graph):
    """Longest edge depth after condensing strongly connected components."""
    indices, low, stack, active, components = {}, {}, [], set(), []

    def visit(node):
        indices[node] = low[node] = len(indices)
        stack.append(node)
        active.add(node)
        for child in sorted(graph.get(node, ())):
            if child not in indices:
                visit(child)
                low[node] = min(low[node], low[child])
            elif child in active:
                low[node] = min(low[node], indices[child])
        if low[node] == indices[node]:
            component = []
            while True:
                child = stack.pop()
                active.remove(child)
                component.append(child)
                if child == node:
                    break
            components.append(component)

    nodes = set(graph) | {c for children in graph.values() for c in children}
    for node in sorted(nodes):
        if node not in indices:
            visit(node)
    membership = {node: i for i, members in enumerate(components) for node in members}
    edges = defaultdict(set)
    for node, children in graph.items():
        for child in children:
            a, b = membership[node], membership[child]
            if a != b:
                edges[a].add(b)
    cache = {}

    def depth(node):
        if node not in cache:
            cache[node] = max((1 + depth(child) for child in edges[node]), default=0)
        return cache[node]

    cycles = sum(len(members) > 1 or members[0] in graph.get(members[0], ()) for members in components)
    return max((depth(i) for i in range(len(components))), default=0), cycles
