"""Numeric schema v5: composable rules and a complete set of scored candidates."""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass

import numpy as np
from gymnasium import spaces

from .compact import INDEX, SEMANTICS, StaticRuleSummaries, compact_observation, validate_compact
from .definitions import DefinitionRegistry
from .rule_features import RuleFeatures
from .rule_trees import RuleObservationSpace

ACTION_KINDS = ("yield", "attack", "playCards", "useSkill", "activateTrait", "activateStatus", "confirmAbility", "cancelAbility", "choose", "beginResponse", "respondCard", "pass", "recordAction", "discard", "endTurn")
PHASES = ("created", "opening", "start", "draw", "action", "discard", "end", "finished", "choice", "preparation", "response", "opportunity")
STAGING_EDITS = ('stageHandCard', 'keepHandCard', 'returnStagedCard', 'keepStagedCard')


class EncodingOverflow(ValueError):
    pass


@dataclass(frozen=True)
class EncoderConfig:
    players: int = 8
    statuses: int = 32
    marks: int = 16
    hand: int = 256
    skills: int = 16
    variables: int = 128
    records: int = 8
    candidate_capacity: int = 256

    def __post_init__(self):
        if self.candidate_capacity < 4 or self.candidate_capacity > 100000 or any(type(value) is not int or value < 1 for value in asdict(self).values()):
            raise ValueError("Invalid encoder capacities")
        if self.players > 8 or self.hand > 256 or self.skills > 16 or self.records > 8:
            raise ValueError("Entity capacities exceed numeric schema v5; upgrade the schema first")


class ObservationEncoder:
    schema = 5
    # Fixed divisors never change when a vocabulary gains entries.
    scales = {"hp": 4000, "mp": 32, "stat": 1000, "count": 64, "round": 64, "id": 65535}

    def __init__(self, registry: DefinitionRegistry, content: dict, config: EncoderConfig | None = None):
        self.registry, self.config = registry, config or EncoderConfig()
        self.rules = RuleFeatures(content)
        self.metadata = {group: {row["id"]: row for row in content.get(group, [])}
                         for group in ("cards", "skills", "statuses", "characters", "traits")}
        c = self.config
        self.trees = self.rules.trees
        self.shapes = {"global": (32,), "players": (c.players, 26),
                       "statuses": (c.players, c.statuses, 17), "marks": (c.players, c.marks, 9),
                       "hand": (c.hand, 33), "skills": (c.skills, 21),
                       "public_skills": (c.players, c.skills, 9), "pending_cards": (c.hand, 9),
                       "revealed_history": (c.players, c.hand, 4),
                       "variables": (c.variables, 14), "records": (c.records, 4 + c.hand),
                       "player_rules": (c.players, self.rules.width),
                       "relations": (c.players, c.players, 8),
                       "visible_memory": (self.rules.width,),
                       "hand_rules": (self.rules.width,),
                       "history": (16, 20 + c.players * 14),
                       "owned_traits": (c.players, 16, 4),
                       "candidate_resources": (c.candidate_capacity, 16, 3),
                       "trait_memory": (16, 68),
                       "own_schedules": (32, 7),
                       "candidates": (c.candidate_capacity, 64 + c.hand + len(self.rules.modes) + self.rules.width),
                       "candidate_rule_refs": (c.candidate_capacity, 2 + c.hand),
                       "action_mask": (c.candidate_capacity,)}
        self.space = RuleObservationSpace({key: spaces.Box(-1.0, 1.0, shape, dtype=np.float32)
                                  for key, shape in self.shapes.items()}, self.trees.manifest())
        self.summaries = StaticRuleSummaries(self.rules)
        self.space.candidate_summaries = self.summaries.values
        self.space.candidate_dynamic_width = 64 + c.hand + len(self.rules.modes)

    @staticmethod
    def number(value, scale=1):
        if not isinstance(value, (int, float, bool)) or not math.isfinite(value):
            return 0.0
        normalized = value / scale
        return -1.0 if normalized < -1 else 1.0 if normalized > 1 else float(normalized)

    @staticmethod
    def card_position(index):
        # Keep all v2 values (positions 1..16) identical for weight migration.
        # Later positions remain distinct and bounded, without touching tail fields.
        position = index + 1
        return position / 17 if position <= 16 else position / (position + 1)

    @staticmethod
    def bounded(values, maximum, name):
        if len(values) > maximum:
            raise EncodingOverflow(f"{name}: {len(values)} > {maximum}; no entities were silently dropped")
        return values

    def encode(self, frame: dict, *, offset: int = 0, terminal: bool = False, compact: bool = False):
        c, reg = self.config, self.registry
        decision = frame.get("decision") or {}
        observed = frame.get("learnerObservation") or decision.get("observation")
        if not isinstance(observed, dict):
            raise ValueError("Missing learner-visible observation")
        public, private = observed["public"], observed["private"]
        learner = private["playerId"]
        players = self.bounded(public["players"], c.players, "players")
        pivot = next(i for i, p in enumerate(players) if p["playerId"] == learner)
        players = players[pivot:] + players[:pivot]
        slots = {p["characterId"]: i for i, p in enumerate(players)}
        slots.update({p["playerId"]: i for i, p in enumerate(players)})
        rel = lambda key: (slots[key] + 1) / (c.players + 1) if key in slots else 0.0
        shapes = self.shapes.copy()
        if compact:
            active = not (terminal or frame.get('terminated') or frame.get('truncated'))
            count = len(self.bounded(decision.get('candidates', []), c.candidate_capacity, 'complete candidate set')) if active else 0
            for key in ('candidates', 'candidate_resources', 'candidate_rule_refs', 'action_mask'):
                shapes[key] = (count, *shapes[key][1:])
            shapes['candidates'] = (count, self.space.candidate_dynamic_width)
        out = {key: np.zeros(shape, dtype=np.float32) for key, shape in shapes.items()}
        if compact:
            out[INDEX] = np.arange(count, dtype=np.int32)
            out[SEMANTICS] = np.zeros((count, c.hand + 1), dtype=np.int32)
        g = out["global"]
        phase = decision.get("phase", public.get("phase"))
        if phase in PHASES:
            g[PHASES.index(phase)] = 1
        g[12:24] = [self.number(public.get("round"), 64), self.number(public.get("turn"), 64),
                    rel(public.get("activePlayerId")), bool(public.get("extraTurn")), bool(public.get("duel")),
                    self.number(public.get("drawPileCount"), 256), self.number(public.get("discardCount"), 32),
                    self.number((public.get("responseWindow") or {}).get("depth"), 16),
                    self.number(public.get("turnDirection", 1)), self.number(public.get("nextRoundDirection", 1)),
                    self.number(decision.get("candidateCount"), 100000), 0]
        g[24] = frame.get("terminated", False)
        g[25] = frame.get("truncated", False) or (terminal and not frame.get("terminated"))
        g[26] = self.number(private.get("mpFloor"), 32)
        g[27] = bool((private.get("preparation") or {}).get("canConfirm"))
        g[28] = bool((private.get("responseWindow") or {}).get("canSubmit"))
        selection = private.get('cardSelection') or {}
        selection_kinds = ('playCards', 'discard', 'activateTrait')
        if selection.get('selectionKind') in selection_kinds:
            g[23] = (selection_kinds.index(selection['selectionKind']) + 1) / 3
        unknown = 0
        for i, p in enumerate(players):
            definition = p.get("definitionId")
            meta = self.metadata["characters"].get(definition, {})
            traits = public.get('ownedTraits', {}).get(p['playerId'])
            trait_ids = ([t['definitionId'] for t in traits] if traits is not None else meta.get('traits', []))
            for j, tid in enumerate(self.bounded(trait_ids, 16, 'owned traits')):
                out['owned_traits'][i, j] = [1, reg.token('traits', tid), reg.known('traits', tid), self.trees.token('traits', tid)]
            definitions = [('traits', tid) for tid in trait_ids]
            definitions += [('races', meta.get('raceId')), ('templates', meta.get('templateId'))]
            definitions += [('statuses', s.get('definitionId')) for s in p.get('statuses', [])]
            definitions += [('skills', s.get('definitionId')) for s in p.get('skills', [])]
            if i == 0:
                definitions += [('skills', s.get('definitionId')) for s in private.get('skills', [])]
            out['player_rules'][i] = self.rules.combined(definitions)
            for j, other in enumerate(players):
                ally = p['teamId'] == other['teamId']
                out['relations'][i, j] = [1, i == j, ally, not ally,
                    bool(other.get('alive')), self.number(other.get('hp', 0) - p.get('hp', 0), 4000),
                    self.number(other.get('attack', 0) - p.get('defense', 0), 1000),
                    self.number(other.get('handCount', 0) + other.get('actionsRemaining', 0), 64)]
            out["players"][i] = [1, reg.token("characters", definition), reg.known("characters", definition),
                p["teamId"] == players[0]["teamId"], i == 0, bool(p.get("alive")),
                p.get("resourcePolicy") == "healthActions", p.get("resourcePolicy") == "defenseLife",
                self.number(p.get("hp"), 4000), self.number(p.get("maxHp"), 4000),
                self.number(p.get("mp"), 32), self.number(p.get("maxMp"), 32), self.number(p.get("shield"), 4000),
                self.number(p.get("attack"), 1000), self.number(p.get("defense"), 1000),
                self.number(p.get("actionsRemaining"), 16), self.number(p.get("handCount"), 32),
                self.number(p.get("hiddenSkillCount"), 16),
                self.number(sum(x.get("amount", 0) for x in p.get("temporaryDefense", [])), 1000),
                reg.token("races", meta.get("raceId")), reg.token("templates", meta.get("templateId")),
                p.get("playerId") == public.get("activePlayerId"), bool(p.get("lastRevealedHand") is not None),
                self.number(len(p.get("skills", [])), 16),
                self.trees.token("races", meta.get("raceId")), self.trees.token("templates", meta.get("templateId"))]
            for j, status in enumerate(self.bounded(p.get("statuses", []), c.statuses, "statuses")):
                did = status.get("definitionId")
                static = self.metadata["statuses"].get(did, {})
                temporary = status.get("isStatusEffect", static.get("isStatusEffect", True)) is False
                anomaly = status.get("category", static.get("category")) == "anomaly"
                negative = not temporary and not anomaly and bool(static.get("negative"))
                positive = bool(static) and not temporary and not anomaly and not negative and not static.get("neutral", False)
                out["statuses"][i, j] = [1, reg.token("statuses", did), reg.known("statuses", did),
                    positive, negative, anomaly and not temporary, temporary,
                    self.number(status.get("stacks"), 32), self.number(status.get("intensity"), 32),
                    rel(status.get("sourceId")), rel(status.get("anchorPlayerId")),
                    status.get("decayPhase") == "turnStart", status.get("decayPhase") == "turnEnd",
                    status.get("decayPhase") == "afterMpRecovery", self.number(status.get("damageLimit"), 4000),
                    self.number(status.get("damageTaken"), 4000), self.trees.token("statuses", did)]
            for j, mark in enumerate(self.bounded(private.get("marks", []) if i == 0 else p.get("marks", []), c.marks, "marks")):
                did = mark.get("definitionId", mark.get("markId"))
                out["marks"][i, j] = [1, reg.token("marks", did), reg.known("marks", did),
                    self.number(mark.get("count"), 64), rel(mark.get("sourceId")),
                    bool(mark.get("sourceId")), 0, 0, self.trees.token("marks", did)]
            for j, skill in enumerate(self.bounded(p.get("skills", []), c.skills, "public skills")):
                did = skill.get("definitionId")
                out["public_skills"][i, j] = [1, reg.token("skills", did), reg.known("skills", did),
                    self.number(skill.get("cooldown"), 64), bool(skill.get("passive")), bool(skill.get("borrowed")),
                    bool(skill.get("leasedOut")), self.number(skill.get("remainingUses"), 64), self.trees.token("skills", did)]
            for j, card in enumerate(self.bounded(p.get("lastRevealedHand") or [], c.hand, "last revealed hand")):
                did = card.get("definitionId") if isinstance(card, dict) else card
                out["revealed_history"][i, j] = [1, reg.token("cards", did), reg.known("cards", did), self.trees.token("cards", did)]

        hand = self.bounded(private.get("cards", []), c.hand, "hand")
        hand_slots = {card["instanceId"]: i for i, card in enumerate(hand)}
        for i, card in enumerate(hand):
            did = card.get("definitionId")
            meta = self.metadata["cards"].get(did, {})
            out['hand_rules'] += self.rules.definition('cards', did) / max(1, len(hand))
            row = out["hand"][i]
            base_cost = meta.get("mpCost", next((x["amount"] for x in meta.get("costs", []) if x.get("resource") == "mp"), 1))
            if not meta:
                base_cost = None
            row[:15] = [1, reg.token("cards", did), reg.known("cards", did), card.get("disabled", False),
                card.get("reinforced", False), self.number(base_cost, 32), self.number(meta.get("attackBonus"), 1000),
                self.number(meta.get("defenseBonus"), 1000), self.number(meta.get("diceBonus"), 32),
                self.number(meta.get("diceSides"), 32), meta.get("attacks", True) if meta else False, bool(meta.get("isLimited")),
                self.number(len(meta.get("tags", [])), 16), bool(card.get("attackCompanion")), bool(card.get("requiresTarget"))]
            for tag in meta.get("tags", []):
                token = reg.indices["tags"].get(tag, 0)
                if token >= 17:
                    raise EncodingOverflow("More than 16 registered tag slots; upgrade numeric schema")
                if token:
                    row[15 + token - 1] = 1
            row[31] = isinstance(base_cost, (int, float))
            row[32] = self.trees.token("cards", did)
        np.clip(out['hand_rules'], -1, 1, out=out['hand_rules'])

        carried = self.bounded((public.get("pending") or {}).get("cards", []), c.hand, "carried cards")
        carried_slots = {card["instanceId"]: i for i, card in enumerate(carried)}
        for i, card in enumerate(carried):
            did = card.get("definitionId")
            meta = self.metadata["cards"].get(did, {})
            out["pending_cards"][i] = [1, reg.token("cards", did), reg.known("cards", did),
                self.number(meta.get("attackBonus"), 1000), self.number(meta.get("defenseBonus"), 1000),
                self.number(meta.get("diceBonus"), 32), self.number(meta.get("diceSides"), 32), bool(card.get("reinforced")), self.trees.token("cards", did)]

        skills = self.bounded(private.get("skills", []), c.skills, "skills")
        skill_slots = {skill["instanceId"]: i for i, skill in enumerate(skills)}
        for i, skill in enumerate(skills):
            anchor = skill.get("cooldownAnchor") or {}
            did = skill.get("definitionId")
            out["skills"][i] = [1, reg.token("skills", did), reg.known("skills", did),
                self.number(skill.get("cooldown"), 64), self.number(skill.get("mpCost"), 32),
                self.number(skill.get("lifeCost"), 4000), bool(skill.get("anytime")), bool(skill.get("passive")),
                bool(skill.get("requirementsMet")), bool(skill.get("costsPayable")), bool(skill.get("revealed")),
                bool(skill.get("borrowed")), bool(skill.get("leasedOut")), bool(skill.get("beforeAttack")),
                bool(skill.get("beforeCards")), self.number(skill.get("remainingUses"), 64), skill.get("remainingUses") is None,
                rel(anchor.get("anchorPlayerId")), self.number(anchor.get("turn"), 64), anchor.get("phase") == "turnEnd", self.trees.token("skills", did)]

        # Variable tokens retain every primitive/list/map leaf, with explicit bounds.
        leaves = []
        def leaf(value, key=None, position=0, depth=0):
            if isinstance(value, dict) and value:
                for n, (k, v) in enumerate(sorted(value.items())):
                    yield from leaf(v, k, n, depth + 1)
            elif isinstance(value, list) and value:
                for n, v in enumerate(value):
                    yield from leaf(v, key, n, depth + 1)
            else:
                yield value, key, position, depth
        for var in sorted(private.get("variables", []), key=lambda v: (reg.indices["variables"].get(f"{v.get('namespace', '')}:{v['id']}", 0), v['id'], rel(v.get('holderId')))):
            vid = f"{var.get('namespace', '')}:{var['id']}"
            unknown += not reg.known("variables", vid)
            for value, key, position, depth in leaf(var.get("value")):
                leaves.append([1, reg.token("variables", vid), reg.known("variables", vid), rel(var.get("holderId")),
                    self.number(value, 1000), self.number(len(value) if isinstance(value, (list, dict, str)) else 0, 64),
                    reg.token("tags", value) if isinstance(value, str) else 0, rel(key), self.number(position, 128),
                    self.number(depth, 8), isinstance(value, (list, dict)), self.number(int(key) if isinstance(key, str) and key.isdecimal() else 0, 128),
                    rel(value) if isinstance(value, str) else 0,
                    reg.token('cards', value) if isinstance(value, str) else 0])
        for i, row in enumerate(self.bounded(leaves, c.variables, "variable leaves")):
            out["variables"][i] = row
        records = self.bounded(private.get("actionRecords", []), c.records, "records")
        out['visible_memory'] = self.rules.encode(private.get('triggerState') or {})
        memory = private.get('aiMemory') or {}
        for i, job in enumerate(self.bounded(memory.get('schedules', []), 32, 'own delayed effects')):
            out['own_schedules'][i] = [1, rel(job.get('anchorId')), self.number(job.get('due'), 1000),
                *[job.get('phase') == phase for phase in ('turnStart', 'turnEnd', 'roundStart', 'roundEnd')]]
        g[30:32] = [self.number(memory.get('regenProgress'), 64), bool(memory.get('continuationEntered'))]
        for i, trait in enumerate(self.bounded(memory.get('traits', []), 16, 'trait memory')):
            did = trait.get('definitionId')
            row = out['trait_memory'][i]
            row[:4] = [1, reg.token('traits', did), self.number(trait.get('activeRound'), 64),
                       self.number(trait.get('activeUses'), 64)]
            definition = self.metadata['traits'].get(did, {})
            counter_keys = [x['id'] for x in definition.get('counters', [])]
            for j, key in enumerate(self.bounded(counter_keys, 32, 'trait counters')):
                row[4 + j] = self.number(trait.get('counters', {}).get(key), 1000)
            for key, value in trait.get('uses', {}).items():
                if not key.isdecimal() or int(key) >= 32:
                    raise EncodingOverflow('Trigger use index exceeds trait memory schema')
                row[36 + int(key)] = self.number(value, 64)
        record_slots = {record["id"]: i for i, record in enumerate(records)}
        for i, record in enumerate(records):
            out["records"][i, :4] = [1, self.number(record.get("damage"), 4000),
                                               self.number(len(record.get("cards", [])), 16), rel(record.get("actorId"))]
            for j, card in enumerate(self.bounded(record.get("cards", []), c.hand, "record cards")):
                out["records"][i, 4 + j] = reg.token("cards", card)

        if not terminal and not frame.get("terminated") and not frame.get("truncated"):
            total = decision["candidateCount"]
            page = self.bounded(decision["candidates"], c.candidate_capacity, "complete candidate set")
            if decision["candidateOffset"] != offset:
                raise ValueError("Mismatched candidate page")
            if offset or len(page) != total:
                raise ValueError('Adapter must collect every candidate page before encoding')
            # Read the full private draft, even when the arena has masked edits
            # after exhausting its budget. Runtime option IDs are not semantics.
            choice_options = (private.get('choice') or {}).get('options', [])
            staging_options = [o for o in choice_options if o.get('action') in STAGING_EDITS]
            staged_hand = [o.get('instanceId') for o in staging_options if o['action'] == 'keepHandCard']
            returned_staging = [o.get('stagingId') for o in staging_options if o['action'] == 'keepStagedCard']
            staging_ids = list(dict.fromkeys(o['stagingId'] for o in staging_options if 'stagingId' in o))
            if staging_options:
                trait = self.metadata['traits'].get(staging_options[0].get('traitId'), {})
                tag = (trait.get('handReserve') or {}).get('stagingTag')
                visible_staging = list(private.get('staging', []))
                visible_staging.extend(card for player in players for card in player.get('staging', []))
                owned = list(dict.fromkeys(card['id'] for card in visible_staging
                    if card.get('ownerId') == private.get('characterId') and tag in card.get('tags', [])))
                if owned:
                    staging_ids = owned
                    # At capacity, restoring a returned card is not legal, so
                    # its keepStagedCard option disappears. It is still in the draft.
                    retained = {o.get('stagingId') for o in staging_options if o['action'] == 'returnStagedCard'}
                    returned_staging = [sid for sid in owned if sid not in retained]
            for slot, candidate in enumerate(page):
                row = out["candidates"][slot]
                tail = row[25 + c.hand:64 + c.hand]
                kind, command, features = candidate["kind"], candidate.get("command", {}), candidate.get("features", {})
                adapter_kind = kind if kind in ('selectCard', 'unselectCard', 'cancelCardSelection', 'beginCardSelection') else None
                if adapter_kind:
                    kind = features.get('selectionKind', 'playCards')
                    operation = 'selectCard' if adapter_kind == 'beginCardSelection' else adapter_kind
                    tail[30 + ('selectCard', 'unselectCard', 'cancelCardSelection').index(operation)] = 1
                    for position, iid in enumerate(candidate.get('features', {}).get('selectedCardIds', [])):
                        if iid in hand_slots:
                            row[25 + hand_slots[iid]] = self.card_position(position)
                    tail[34] = features.get('canCommit', False)
                    if kind == 'discard':
                        tail[35] = self.number(features.get('requiredCardCount'), 64)
                    iid = candidate.get('features', {}).get('cardInstanceId')
                    if iid in hand_slots:
                        tail[33] = self.card_position(hand_slots[iid])
                if kind not in ACTION_KINDS:
                    raise ValueError(f"Unsupported candidate kind: {kind}")
                row[ACTION_KINDS.index(kind)] = 1
                targets = command.get("targetIds", features.get("targets", [command.get("targetId")]))
                for target in targets:
                    if target in slots:
                        row[17 + slots[target]] = 1
                for position, iid in enumerate(command.get("cardInstanceIds", [])):
                    if iid in hand_slots:
                        row[25 + hand_slots[iid]] = self.card_position(position)
                option = features.get("option", {})
                did = features.get("definitionId") or option.get("definitionId") or option.get("statusId") or option.get("markId")
                # The frozen ID vocabulary can predate content definitions (or
                # omit their aliases). Resolve rule types from the rule catalog.
                group = next((group for group in ("traits", "skills", "cards", "statuses", "marks", "characters")
                              if (group, did) in self.trees.lookup), "cards")
                semantic_start = 64 + c.hand
                if kind == 'activateTrait':
                    mode = command.get('mode', features.get('mode'))
                    if mode not in self.rules.modes:
                        raise EncodingOverflow(f'Unknown trait mode {mode!r}; upgrade rule vocabulary')
                    row[semantic_start + self.rules.modes.index(mode)] = 1
                    tail[35:39] = [self.number(features.get('discardCount'), 64),
                        self.number(sum(x.get('amount', 0) for x in features.get('markCosts', [])), 64),
                        self.number(features.get('maxUses'), 64), self.number(features.get('uses'), 64)]
                    for j, cost in enumerate(self.bounded(features.get('markCosts', []), 16, 'trait mark costs')):
                        out['candidate_resources'][slot, j] = [1, reg.token('marks', cost.get('markId')),
                                                               self.number(cost.get('amount'), 64)]
                refs = out['candidate_rule_refs'][slot]
                mode = command.get('mode', features.get('mode')) if kind == 'activateTrait' else None
                refs[0] = self.trees.token(group, did, mode)
                refs[1] = self.trees.token('skills', command.get('copiedSkillId'))
                ordered_cards = list(command.get('cardInstanceIds', features.get('selectedCardIds', [])))
                selected_card = features.get('cardInstanceId') or command.get('cardInstanceId')
                if selected_card and selected_card not in ordered_cards:
                    ordered_cards.append(selected_card)
                for position, iid in enumerate(self.bounded(ordered_cards, c.hand, 'candidate rule cards')):
                    card = hand[hand_slots[iid]] if iid in hand_slots else carried[carried_slots[iid]] if iid in carried_slots else None
                    if card is not None:
                        refs[2 + position] = self.trees.token('cards', card.get('definitionId'))
                if compact:
                    semantic_refs = [self.summaries.reference(group, did, mode)]
                else:
                    semantic = self.rules.definition(group, did).copy()
                    if kind == 'activateTrait':
                        static = self.metadata['traits'].get(did, {}).get('active') or {}
                        selected_mode = command.get('mode', features.get('mode'))
                        semantic = self.rules.encode((static.get('options') or {}).get(selected_mode, static))
                semantic_cards = set(command.get('cardInstanceIds', []))
                semantic_cards.update(features.get('selectedCardIds', []))
                if features.get('cardInstanceId'):
                    semantic_cards.add(features['cardInstanceId'])
                for iid in semantic_cards:
                    if iid in hand_slots:
                        card_did = hand[hand_slots[iid]].get('definitionId')
                        if compact:
                            semantic_refs.append(self.summaries.reference('cards', card_did))
                        else:
                            semantic += self.rules.definition('cards', card_did)
                if compact:
                    # Deduplicate instances, not definitions: two identical cards
                    # must still contribute twice, in the original addition order.
                    out[SEMANTICS][slot, :len(semantic_refs)] = semantic_refs
                else:
                    row[semantic_start + len(self.rules.modes):] = np.clip(semantic, -1, 1)
                tail[:23] = [reg.token(group, did), reg.known(group, did), reg.token("skills", command.get("copiedSkillId")),
                    self.number(command.get("number"), 128), self.number(command.get("diceResult"), 256), bool(command.get("reverse")),
                    (record_slots[command["recordId"]] + 1) / 9 if command.get("recordId") in record_slots else 0,
                    (skill_slots[command["skillInstanceId"]] + 1) / 17 if command.get("skillInstanceId") in skill_slots else 0,
                    self.number(features.get("quotedMpCost", features.get("mpCost")), 32), "quotedMpCost" in features or "mpCost" in features, bool(features.get("attack")),
                    self.number(features.get("attackPower"), 1000), self.number(features.get("damage"), 4000),
                    self.number(features.get("healing"), 4000), self.number(features.get("shield"), 4000),
                    self.number(features.get("draw"), 16), self.number(features.get("targetStatusBenefit"), 64),
                    bool(features.get("cancel")), option.get("hidden", "definitionId" not in option and "targetId" in option),
                    bool(option.get("skip") or option.get("done") or option.get("action") in ("skip", "pass", "done", "confirmStaging")),
                    rel(option.get("targetId")), self.number(option.get("stacks"), 32), self.number(option.get("intensity"), 32)]
                tail[23] = reg.token("options", option.get("optionId"))
                tail[24] = self.number(option.get("value", option.get("count")), 64)
                tail[25] = bool(command.get("cardInstanceId"))
                tail[26] = self.number(features.get("selfStatusBenefit"), 64)
                tail[27] = self.number(features.get("cardCount"), 16)
                tail[28] = self.card_position(carried_slots[command["cardInstanceId"]]) if command.get("cardInstanceId") in carried_slots else 0
                if command.get("cardInstanceId") in carried_slots:
                    tail[29] = reg.token("cards", carried[carried_slots[command["cardInstanceId"]]].get("definitionId"))
                action = option.get('action')
                if kind == 'choose' and (action in STAGING_EDITS or action == 'confirmStaging'
                                         or (action == 'skip' and staging_options)):
                    # Reuse the selection tail only for reserve choices, keeping
                    # tensor widths and every other action's encoding unchanged.
                    tail[30:33] = [action in ('stageHandCard', 'returnStagedCard'),
                                   action in ('keepHandCard', 'keepStagedCard'), action == 'skip']
                    iid, sid = option.get('instanceId'), option.get('stagingId')
                    if iid in hand_slots:
                        tail[33] = self.card_position(hand_slots[iid])
                    elif sid in staging_ids:
                        tail[33] = self.card_position(staging_ids.index(sid))
                    tail[34:39] = [action == 'confirmStaging', self.number(len(staged_hand), 256),
                                   self.number(len(returned_staging), 256), sid is not None, 1]
                    for iid in staged_hand:
                        if iid in hand_slots:
                            row[25 + hand_slots[iid]] = 1
                out["action_mask"][slot] = 1
            if not np.any(out["action_mask"]):
                raise ValueError("Nonterminal observation has no legal actions")
        g[29] = self.number(unknown, 128)
        if compact:
            out = compact_observation(out)
            validate_compact(out, self.space)
        elif not self.space.contains(out):
            raise ValueError("Encoded observation does not match its declared space")
        return out

    def manifest(self):
        return {"numericObservationSchema": self.schema, "encoderVersion": 6, 'actionKinds': list(ACTION_KINDS),
                "actionSchema": 3, "candidateFeatureSchema": 4, "policyArchitecture": "shared-candidate-scorer-v2",
                "ruleFeatures": self.rules.manifest(), "candidateCapacity": self.config.candidate_capacity,
                "config": asdict(self.config), "shapes": {k: list(v) for k, v in self.shapes.items()},
                "scales": self.scales, "definitionRegistryRevision": self.registry.document["revision"],
                "paging": {"owner": "adapter", "firstCandidate": 0, "overflow": "explicit-error-no-truncation"}}
