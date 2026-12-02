"""Lossless candidate transport; the public dense model contract stays unchanged.

A compact observation carries original action indices and only actual candidates.
Static summaries live once in the observation space, never in a rollout sample.
This module deliberately has no torch/SB3 dependency (environment workers use it).
"""
from __future__ import annotations

import numpy as np

INDEX = '_candidate_indices'
SEMANTICS = '_candidate_semantic_refs'
CANDIDATE_KEYS = frozenset(('candidates', 'candidate_resources', 'candidate_rule_refs',
                            'action_mask', INDEX, SEMANTICS))


class StaticRuleSummaries:
    """Frozen lookup for precisely the summaries produced by numeric schema v5."""

    def __init__(self, rules):
        self.lookup = {}
        rows = [np.zeros(rules.width, dtype=np.float32)]
        interned = {rows[0].tobytes(): 0}

        def add(key, value):
            signature = value.tobytes()
            if signature not in interned:
                interned[signature] = len(rows)
                rows.append(value.copy())
            self.lookup[key] = interned[signature]

        for group in rules.trees.groups:
            add((group, None, None), rules.definition(group, None))
        for group, did in sorted(rules.trees.lookup):
            add((group, did, None), rules.definition(group, did))
            if group == 'traits':
                # Match the existing encoder, including alias handling.
                active = rules.rows['traits'].get(did, {}).get('active') or {}
                for mode in rules.modes:
                    add((group, did, mode), rules.encode((active.get('options') or {}).get(mode, active)))
        for mode in rules.modes:
            add(('traits', None, mode), rules.encode({}))
        self.values = np.stack(rows)

    def reference(self, group, did, mode=None):
        if mode is not None:
            return self.lookup.get((group, did, mode), self.lookup[('traits', None, mode)])
        return self.lookup.get((group, did, None), self.lookup[(group, None, None)])


def compact_observation(observation, action_mask=None):
    """Copy actual candidates, optionally intersecting a mask in ORIGINAL indices.

    Dense inputs are supported for legacy callers. They retain their full feature
    width: static summaries cannot be inferred from an arbitrary dense vector.
    """
    mask = np.asarray(observation['action_mask'], dtype=bool)
    indices = np.asarray(observation.get(INDEX, np.arange(len(mask))), dtype=np.int32)
    if indices.ndim != 1 or len(indices) != len(mask) or len(np.unique(indices)) != len(indices):
        raise ValueError('Candidate indices must be a unique one-dimensional map')
    if np.any(indices < 0):
        raise ValueError('Negative candidate index in unpadded observation')
    if action_mask is not None:
        external = np.asarray(action_mask, dtype=bool).reshape(-1)
        mask = mask & external[indices]
    selected = np.flatnonzero(mask)
    result = {}
    for key, value in observation.items():
        if key in CANDIDATE_KEYS:
            result[key] = np.asarray(value)[selected].copy()
        else:
            result[key] = np.asarray(value).copy()
    result[INDEX] = indices[selected].copy()
    result['action_mask'] = np.ones(len(selected), dtype=bool)
    # Ordered rule slots are retained, including holes, but zero tails cost nothing.
    for key in ('candidate_rule_refs', SEMANTICS):
        if key in result:
            active = np.nonzero(result[key])[1]
            width = int(active.max()) + 1 if len(active) else 0
            result[key] = result[key][:, :width].copy()
    return result


def observation_rows(observations):
    """Vec environments return a list; also accept SB3's legacy dense dict batch."""
    if isinstance(observations, (list, tuple)):
        return list(observations)
    return [{key: value[i] for key, value in observations.items()}
            for i in range(len(observations['action_mask']))]


def collate_observations(rows):
    """Pad only the selected batch, leaving static summaries as integer references."""
    if not rows:
        raise ValueError('Cannot collate an empty observation batch')
    if any(set(row) != set(rows[0]) for row in rows):
        raise ValueError('Cannot mix observation storage formats within a batch')
    count = max(1, max(len(row[INDEX]) for row in rows))
    result = {}
    for key in rows[0]:
        if key not in CANDIDATE_KEYS:
            result[key] = np.stack([row[key] for row in rows])
            continue
        shape = list(rows[0][key].shape[1:])
        if key in ('candidate_rule_refs', SEMANTICS):
            shape[0] = max(row[key].shape[1] for row in rows)
        result[key] = np.full((len(rows), count, *shape), -1 if key == INDEX else 0,
                              dtype=rows[0][key].dtype)
        for i, row in enumerate(rows):
            value = row[key]
            slices = (i, slice(0, len(value)), *(slice(0, n) for n in value.shape[1:]))
            result[key][slices] = value
    return result


def validate_compact(observation, space):
    """Validate without ever expanding to the capacity-sized dense observation."""
    indices = observation[INDEX]
    count = len(indices)
    if (indices.dtype != np.int32 or indices.ndim != 1 or np.any(indices < 0)
            or np.any(indices >= space['action_mask'].shape[0])
            or len(np.unique(indices)) != count):
        raise ValueError('Invalid compact action index map')
    expected = set(space.spaces) | {INDEX, SEMANTICS}
    if set(observation) != expected:
        raise ValueError('Invalid compact observation keys')
    width = space.candidate_dynamic_width
    for key in space.spaces:
        value = observation[key]
        if key not in CANDIDATE_KEYS:
            valid = space[key].contains(value)
        else:
            shape = (count, *space[key].shape[1:])
            if key == 'candidates':
                shape = (count, width)
            if key == 'candidate_rule_refs':
                shape = value.shape
                if value.ndim != 2 or value.shape[0] != count or value.shape[1] > space[key].shape[1]:
                    raise ValueError('Invalid compact ordered rule slots')
            valid = value.shape == shape and np.isfinite(value).all() and (np.abs(value) <= 1).all()
        if not valid:
            raise ValueError(f'Invalid compact observation: {key}')
    refs = observation[SEMANTICS]
    if (refs.dtype != np.int32 or refs.ndim != 2 or refs.shape[0] != count
            or np.any(refs < 0) or np.any(refs >= len(space.candidate_summaries))):
        raise ValueError('Invalid static rule summary references')
