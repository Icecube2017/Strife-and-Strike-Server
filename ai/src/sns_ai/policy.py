"""Shared masked actor with a local PPO critic or an independent MAPPO critic."""
from __future__ import annotations

import numpy as np
import torch
from torch import nn
from stable_baselines3.common.torch_layers import BaseFeaturesExtractor, create_mlp
from sb3_contrib.common.maskable.policies import MaskableActorCriticPolicy

from .compact import INDEX, SEMANTICS, collate_observations, compact_observation


CRITIC_HANDS = '_critic_hands'


class TreeEncoder(nn.Module):
    """Learn from complete ordered definition graphs, not a bag of rule leaves."""
    width = 32

    def __init__(self, catalog):
        super().__init__()
        self.scale = catalog['referenceScale']
        source = catalog['trees']
        forests = []
        for root in range(len(source)):
            forest, seen = [], {}

            def append_tree(did, parent=0):
                seen[did] = len(forest) + 1
                remap = {}
                for old, node in enumerate(source[did], 1):
                    p, ordinal, kind, field, literal, magnitude, ref = node
                    index = len(forest) + 1
                    remap[old] = index
                    forest.append([remap[p] if p else parent, ordinal, kind, field, literal, magnitude, 0])
                    if ref:
                        if ref not in seen:
                            append_tree(ref, index)
                        forest[index - 1][6] = seen[ref]

            if root:
                append_tree(root)
            forests.append(forest)
        # No depth limit: a shared reference is expanded once per root, and
        # further/cyclic edges point back to its node. Definition boundaries,
        # every edge and every ordered rule node remain available to the model.
        self.capacity = max(1, *(len(f) for f in forests))
        data = torch.zeros(len(forests), self.capacity, 7)
        for i, forest in enumerate(forests):
            if forest:
                data[i, :len(forest)] = torch.tensor(forest)
        self.register_buffer('nodes', data)
        self.fields = nn.Embedding(len(catalog['fields']), 8, padding_idx=0)
        self.literals = nn.Embedding(len(catalog['literals']), 8, padding_idx=0)
        self.kinds = nn.Embedding(len(catalog['types']), 4, padding_idx=0)
        self.projection = nn.Sequential(nn.Linear(self.capacity * 24, self.width), nn.Tanh())

    def ids(self, tokens):
        return (tokens * self.scale).round().long()

    def forward(self, ids):
        unique, inverse = torch.unique(ids, sorted=True, return_inverse=True)
        nodes = self.nodes[unique]
        mask = (nodes[..., 2:3] != 0).float()
        coordinates = torch.stack((nodes[..., 0] / self.capacity,
                                   nodes[..., 1] / self.capacity,
                                   nodes[..., 5], nodes[..., 6] / self.capacity), dim=-1)
        features = torch.cat((self.fields(nodes[..., 3].long()),
                              self.literals(nodes[..., 4].long()),
                              self.kinds(nodes[..., 2].long()), coordinates), dim=-1) * mask
        encoded = self.projection(features.flatten(1)) * (unique != 0)[:, None]
        return encoded[inverse].reshape(*ids.shape, self.width)


class StateFeatures(BaseFeaturesExtractor):
    # Tree references stay bound to their runtime entity before any projection.
    tree_columns = {'players': (-2, -1), 'skills': (-1,), 'public_skills': (-1,),
                    'owned_traits': (-1,), 'hand': (-1,), 'pending_cards': (-1,),
                    'statuses': (-1,), 'marks': (-1,), 'revealed_history': (-1,)}

    def __init__(self, observation_space):
        self.keys = sorted(set(observation_space.spaces) -
                           {'candidates', 'candidate_resources', 'candidate_rule_refs', 'action_mask'})
        super().__init__(observation_space, 32 * len(self.keys))
        if not hasattr(observation_space, 'rule_trees'):
            raise ValueError('Structured rule dictionary is required; old policies need fresh training')
        self.trees = TreeEncoder(observation_space.rule_trees)
        self.projections = nn.ModuleDict()
        self.entities = nn.ModuleDict()
        self.pooled = set()
        for key in self.keys:
            shape = observation_space[key].shape
            if key in self.tree_columns:
                width = shape[-1] + 32 * len(self.tree_columns[key])
                self.entities[key] = nn.Sequential(nn.Linear(width, 16), nn.Tanh())
                size = int(np.prod(shape[:-1])) * 16
            elif key in {'global', 'relations', 'history', 'player_rules', 'visible_memory'}:
                size = int(np.prod(shape))
            else:
                self.pooled.add(key)
                size = shape[-1] * 2
            self.projections[key] = nn.Sequential(nn.Linear(size, 32), nn.Tanh())

    def rule_table(self, observations, candidate_mask=None):
        tokens = [observations[key][..., list(columns)].flatten()
                  for key, columns in self.tree_columns.items()]
        candidate_refs = observations['candidate_rule_refs']
        if candidate_mask is None:
            candidate_mask = observations['action_mask'].bool()
        candidate_refs = candidate_refs[candidate_mask]
        tokens.append(candidate_refs.flatten())
        ids = self.trees.ids(torch.cat(tokens))
        unique = torch.unique(ids, sorted=True)
        table = self.trees.nodes.new_zeros(self.trees.scale, self.trees.width)
        return table.index_copy(0, unique, self.trees(unique))

    def forward(self, observations, rule_table=None):
        table = self.rule_table(observations) if rule_table is None else rule_table
        groups = []
        for key in self.keys:
            value = observations[key].float()
            if key in self.tree_columns:
                rules = table[self.trees.ids(value[..., list(self.tree_columns[key])])].flatten(-2)
                value = self.entities[key](torch.cat((value, rules), dim=-1))
                # Preserve slots and owners. Pooling raw columns had discarded
                # which cooldown/target/owner belonged to which rule definition.
                value = value * (observations[key][..., :1] != 0)
                value = value.flatten(1)
            elif key in self.pooled:
                value = value.reshape(value.shape[0], -1, value.shape[-1])
                value = torch.cat((value.mean(1), value.amax(1)), dim=-1)
            else:
                value = value.flatten(1)
            groups.append(self.projections[key](value))
        return torch.cat(groups, dim=-1)


class SharedCandidatePolicy(MaskableActorCriticPolicy):
    architecture = 'shared-candidate-scorer-v2'

    def __init__(self, *args, critic_card_count=0, **kwargs):
        self.critic_card_count = critic_card_count
        kwargs['features_extractor_class'] = StateFeatures
        super().__init__(*args, **kwargs)
        self._inference_cache = None
        self.inference_counts = dict(fastPath=0, cacheHits=0, cacheMisses=0)

    def _get_constructor_parameters(self):
        # Standalone opponent snapshots must rebuild the same value network.
        return {**super()._get_constructor_parameters(), 'critic_card_count': self.critic_card_count}

    def train(self, mode=True):
        if mode:
            self._inference_cache = None
        return super().train(mode)

    @torch.no_grad()
    def _static_tables(self):
        # Only infer_action uses these detached tables. Never retain decisions,
        # player observations or autograd graphs across calls.
        trees = self.features_extractor.trees
        layer = self.candidate_trees[0]
        signature = tuple((id(t), t._version, t.device, t.dtype)
                          for t in (*trees.parameters(), trees.nodes, layer.weight))
        cached = self._inference_cache
        if cached is not None and cached[0] == signature:
            self.inference_counts['cacheHits'] += 1
            return cached[1:]
        self.inference_counts['cacheMisses'] += 1
        ids = torch.arange(trees.scale, device=trees.nodes.device)
        table = torch.cat([trees(chunk) for chunk in ids.split(64)])
        # Bound persistent projection storage to 8 MiB even with a large catalog.
        slots = (8 << 20) // (table.numel() * table.element_size())
        weights = layer.weight.reshape(layer.out_features, -1, 32).permute(1, 2, 0)
        projected = torch.einsum('rd,sdo->sro', table, weights[:slots]).contiguous()
        self._inference_cache = (signature, table, projected)
        return table, projected

    def predict(self, observation, state=None, episode_start=None, deterministic=False, action_masks=None):
        if isinstance(observation, dict) and np.ndim(observation['action_mask']) == 1:
            action = self.infer_action(observation, action_masks, deterministic=deterministic)
            return np.asarray(action, dtype=np.int64), state
        return super().predict(observation, state, episode_start, deterministic, action_masks=action_masks)

    @torch.no_grad()
    def infer_action(self, observation, mask, *, deterministic, rng=None):
        """One seat, full action indices. NumPy streams belong to non-learner seats."""
        if self.training:
            self.set_training_mode(False)
        legal = (np.ones(self.action_space.n, dtype=bool) if mask is None else
                 np.asarray(mask, dtype=bool).reshape(self.action_space.n).copy())
        local = np.asarray(observation['action_mask'], dtype=bool)
        if INDEX in observation:
            indices = np.asarray(observation[INDEX])
            if (indices.shape != local.shape or not np.issubdtype(indices.dtype, np.integer) or np.any(indices < 0)
                    or np.any(indices >= legal.size) or np.unique(indices).size != indices.size):
                raise ValueError('Invalid compact action indices')
            full = np.zeros_like(legal)
            full[indices] = local
            local = full
        if local.shape != legal.shape:
            raise ValueError('Invalid inference mask shape')
        legal &= local
        choices = np.flatnonzero(legal)
        if not len(choices):
            raise ValueError('No legal action for inference')
        if len(choices) == 1:
            self.inference_counts['fastPath'] += 1
            # Preserve the next stochastic decision, including Torch's full-width draw.
            if not deterministic:
                if rng is None:
                    torch.multinomial(torch.as_tensor(legal[None], device=self.device, dtype=torch.float32), 1)
                else:
                    rng.random()
            return int(choices[0])
        # A single compact row needs no copying, trimming or batch padding.
        if INDEX in observation:
            obs = {k: torch.as_tensor(v, device=self.device).unsqueeze(0) for k, v in observation.items()}
        else:
            obs, _ = self.obs_to_tensor(observation)
        scores, _ = self._candidate_scores_and_features(obs, legal, self._static_tables())
        dist = self.action_dist.proba_distribution(action_logits=scores)
        dist.apply_masking(legal[None])
        if rng is None or deterministic:
            return int(dist.get_actions(deterministic=deterministic).item())
        probabilities = dist.distribution.probs[0].cpu().numpy().astype(np.float64)
        probabilities[~legal] = 0
        return int(rng.choice(legal.size, p=probabilities / probabilities.sum()))

    def obs_to_tensor(self, observation):
        if isinstance(observation, list) or (isinstance(observation, dict) and INDEX in observation):
            vectorized = isinstance(observation, list)
            rows = observation if vectorized else [observation]
            rows = [compact_observation(row) for row in rows]
            if any(np.any(row[INDEX] >= self.action_space.n) for row in rows):
                raise ValueError('Compact candidate index exceeds action space')
            batch = collate_observations(rows)
            return {key: torch.as_tensor(value, device=self.device) for key, value in batch.items()}, vectorized
        return super().obs_to_tensor(observation)

    def predict_values(self, obs):
        return self._values(obs)

    def _values(self, obs, features=None):
        if self.critic_card_count:
            if CRITIC_HANDS not in obs:
                raise ValueError('MAPPO value estimation requires training-only hand counts')
            state = torch.cat((obs['global'], obs['players'].flatten(1),
                               obs[CRITIC_HANDS].flatten(1)), dim=1)
            return self.value_net(state.float())
        # Extra transport keys and variable candidate shapes are intentionally
        # outside the dense Gym space; the state encoder reads only state keys.
        if features is None:
            features = self.features_extractor(obs)
        return self.value_net(self.mlp_extractor.forward_critic(features))

    def _local_mask(self, obs, action_masks=None):
        mask = obs['action_mask'].bool()
        if action_masks is not None:
            external = torch.as_tensor(action_masks, device=mask.device, dtype=torch.bool)
            external = external.reshape(-1, self.action_space.n).expand(mask.shape[0], -1)
            if INDEX in obs:
                external = external.gather(1, obs[INDEX].long().clamp_min(0))
            mask = mask & external
        return mask

    def _full_mask(self, obs, mask):
        if INDEX not in obs:
            return mask
        batch, local = mask.nonzero(as_tuple=True)
        full = mask.new_zeros((mask.shape[0], self.action_space.n))
        full[batch, obs[INDEX][batch, local].long()] = True
        return full

    def _build(self, lr_schedule):
        super()._build(lr_schedule)
        # Serialized once with observation_space, and resident once per policy
        # device. Not a learned parameter or a new state_dict key.
        summaries = getattr(self.observation_space, 'candidate_summaries', np.zeros((0, 0), np.float32))
        self.register_buffer('_candidate_summaries', torch.as_tensor(summaries.copy()), persistent=False)
        width = self.observation_space['candidates'].shape[-1] + int(np.prod(self.observation_space['candidate_resources'].shape[1:]))
        self.candidate_trees = nn.Sequential(
            nn.Linear(self.observation_space['candidate_rule_refs'].shape[-1] * 32, 32), nn.Tanh())
        width += 32
        self.action_net = nn.Sequential(
            nn.Linear(self.mlp_extractor.latent_dim_pi + width, 128), nn.Tanh(), nn.Linear(128, 1))
        if self.critic_card_count:
            players, fields = self.observation_space['players'].shape
            width = self.observation_space['global'].shape[0] + players * (fields + self.critic_card_count)
            layers = self.net_arch['vf'] if isinstance(self.net_arch, dict) else self.net_arch
            self.mlp_extractor.value_net = nn.Identity()
            self.value_net = nn.Sequential(*create_mlp(width, 1, layers, self.activation_fn))
        self.optimizer = self.optimizer_class(self.parameters(), lr=lr_schedule(1), **self.optimizer_kwargs)

    def candidate_scores(self, obs, action_masks=None):
        scores, _ = self._candidate_scores_and_features(obs, action_masks)
        return scores

    def _candidate_scores_and_features(self, obs, action_masks=None, tables=None):
        if CRITIC_HANDS in obs:
            obs = {key: value for key, value in obs.items() if key != CRITIC_HANDS}
        mask = self._local_mask(obs, action_masks)
        batch, index = mask.nonzero(as_tuple=True)
        table, projected = (self.features_extractor.rule_table(obs, candidate_mask=mask), None) if tables is None else tables
        features = self.features_extractor(obs, rule_table=table)
        state = self.mlp_extractor.forward_actor(features)
        # Gather before feature construction: capacity remains unchanged, but
        # padded/masked slots never enter the candidate networks.
        dynamic = obs['candidates'][batch, index].float()
        if SEMANTICS in obs:
            if self._candidate_summaries.numel() == 0:
                raise ValueError('This legacy policy has no compact summary dictionary; use dense observations')
            refs = obs[SEMANTICS][batch, index].long()
            semantic = dynamic.new_zeros((len(batch), self._candidate_summaries.shape[1]))
            # Preserve schema-v5 ordered float32 additions and clip only at end.
            # Never materialize candidates x card slots x rule vocabulary.
            for ref in refs.unbind(1):
                semantic.add_(self._candidate_summaries[ref])
            dynamic = torch.cat((dynamic, semantic.clamp(-1, 1)), dim=-1)
        candidates = torch.cat((dynamic, obs['candidate_resources'][batch, index].float().flatten(1)), dim=-1)
        rules = self.candidate_rule_features(
            obs['candidate_rule_refs'][batch, index].unsqueeze(0), table, projected).squeeze(0)
        candidates = torch.cat((candidates, rules), dim=-1)
        scores = self.action_net(torch.cat((state[batch], candidates), dim=-1)).squeeze(-1)
        # Scatter is differentiable and preserves engine action indices, even
        # with noncontiguous masks and different candidate counts per batch row.
        # These placeholders must be masked before constructing probabilities.
        actions = obs[INDEX][batch, index].long() if INDEX in obs else index
        scores = scores.new_zeros((mask.shape[0], self.action_space.n)).index_put((batch, actions), scores)
        return scores, features

    def candidate_rule_features(self, tokens, table, projected=None):
        # Equivalent to Linear(flatten(ordered rule embeddings)), with the
        # projection moved before lookup. A batch of 128 x 1024 candidates with
        # 258 rule slots would otherwise materialize >4 GiB of embeddings.
        ids = self.features_extractor.trees.ids(tokens)
        batch, count, slots = ids.shape
        layer = self.candidate_trees[0]
        weights = layer.weight.reshape(layer.out_features, -1, 32).permute(1, 2, 0)[:slots]
        if projected is None or projected.shape[0] < slots:
            projected = torch.einsum('rd,sdo->sro', table, weights)
        active = ids.nonzero(as_tuple=False)
        values = projected[active[:, 2], ids[active[:, 0], active[:, 1], active[:, 2]]]
        result = table.new_zeros(batch * count, layer.out_features)
        result = result.index_add(0, active[:, 0] * count + active[:, 1], values)
        return self.candidate_trees[1](result.reshape(batch, count, layer.out_features) + layer.bias)

    def get_distribution(self, obs, action_masks=None):
        distribution, _ = self._get_distribution_and_features(obs, action_masks)
        return distribution

    def _get_distribution_and_features(self, obs, action_masks=None):
        mask = self._local_mask(obs, action_masks)
        scores, features = self._candidate_scores_and_features(obs, action_masks)
        distribution = self.action_dist.proba_distribution(action_logits=scores)
        distribution.apply_masking(self._full_mask(obs, mask))
        return distribution, features

    def forward(self, obs, deterministic=False, action_masks=None):
        distribution, features = self._get_distribution_and_features(obs, action_masks)
        actions = distribution.get_actions(deterministic=deterministic)
        values = self._values(obs, features)
        return actions, values, distribution.log_prob(actions)

    def evaluate_actions(self, obs, actions, action_masks=None):
        distribution, features = self._get_distribution_and_features(obs, action_masks)
        values = self._values(obs, features)
        return values, distribution.log_prob(actions), distribution.entropy()
