"""Ragged vector transport and MaskablePPO storage for shared candidate policies.

Only inference batches/minibatches are padded. Action numbers, GAE, timeout
bootstrap, PPO loss, optimizer, and checkpoint format use SB3's conventions.
"""
from __future__ import annotations

import numpy as np
import torch
from gymnasium import spaces
from sb3_contrib import MaskablePPO
from sb3_contrib.common.maskable.buffers import MaskableDictRolloutBuffer
from sb3_contrib.common.maskable.buffers import MaskableDictRolloutBufferSamples
from sb3_contrib.common.maskable.utils import get_action_masks, is_masking_supported
from stable_baselines3.common.buffers import BaseBuffer
from stable_baselines3.common.monitor import Monitor
from stable_baselines3.common.vec_env import DummyVecEnv, SubprocVecEnv, VecEnv
from stable_baselines3.common.vec_env.patch_gym import _patch_env
from stable_baselines3.common.env_util import is_wrapped

from .compact import INDEX, collate_observations, compact_observation, observation_rows


class CompactDummyVecEnv(DummyVecEnv):
    """Keep DummyVecEnv auto-reset/infos/seeding without its dense observation buffer."""

    def __init__(self, env_fns):
        self.envs = [_patch_env(fn()) for fn in env_fns]
        if len({id(env.unwrapped) for env in self.envs}) != len(self.envs):
            raise ValueError('Each vector worker needs a distinct environment')
        env = self.envs[0]
        VecEnv.__init__(self, len(self.envs), env.observation_space, env.action_space)
        self.buf_obs = [None] * self.num_envs
        self.buf_dones = np.zeros(self.num_envs, dtype=bool)
        self.buf_rews = np.zeros(self.num_envs, dtype=np.float32)
        self.buf_infos = [{} for _ in self.envs]
        self.metadata = env.metadata

    def _save_obs(self, env_idx, obs):
        self.buf_obs[env_idx] = compact_observation(obs)

    def _obs_from_buf(self):
        # _save_obs replaces an entry, never mutating a previously returned row.
        return list(self.buf_obs)


class CompactSubprocVecEnv(SubprocVecEnv):
    """Workers send compact rows; the parent never stacks them to global capacity."""

    def step_wait(self):
        results = [remote.recv() for remote in self.remotes]
        self.waiting = False
        obs, rews, dones, infos, self.reset_infos = zip(*results, strict=True)
        return list(obs), np.stack(rews), np.stack(dones), infos

    def reset(self):
        for i, remote in enumerate(self.remotes):
            remote.send(('reset', (self._seeds[i], self._options[i])))
        results = [remote.recv() for remote in self.remotes]
        obs, self.reset_infos = zip(*results, strict=True)
        self._reset_seeds()
        self._reset_options()
        return list(obs)


class CompactRolloutBuffer(MaskableDictRolloutBuffer):
    """Own each ragged row; do not allocate dense observations or dense masks."""

    def reset(self):
        if not isinstance(self.action_space, spaces.Discrete):
            raise ValueError('Compact rollout supports a discrete candidate action space only')
        self.observations = np.empty((self.buffer_size, self.n_envs), dtype=object)
        self.actions = np.zeros((self.buffer_size, self.n_envs, self.action_dim), dtype=self.action_space.dtype)
        for name in ('rewards', 'returns', 'episode_starts', 'values', 'log_probs', 'advantages'):
            setattr(self, name, np.zeros((self.buffer_size, self.n_envs), dtype=np.float32))
        self.generator_ready = False
        BaseBuffer.reset(self)

    def add(self, obs, action, reward, episode_start, value, log_prob, action_masks=None):
        rows = observation_rows(obs)
        if len(rows) != self.n_envs:
            raise ValueError('Rollout observation worker count differs')
        actions = np.asarray(action).reshape(self.n_envs, self.action_dim)
        masks = None if action_masks is None else np.asarray(action_masks).reshape(self.n_envs, -1)
        for i, row in enumerate(rows):
            stored = compact_observation(row, None if masks is None else masks[i])
            if np.any(stored[INDEX] >= self.action_space.n):
                raise ValueError('Rollout action index exceeds capacity')
            if int(actions[i, 0]) not in stored[INDEX]:
                raise ValueError('Rollout action is not a legal original candidate index')
            self.observations[self.pos, i] = stored
        self.actions[self.pos] = actions
        self.rewards[self.pos] = reward
        self.episode_starts[self.pos] = episode_start
        self.values[self.pos] = value.detach().cpu().numpy().reshape(self.n_envs)
        self.log_probs[self.pos] = log_prob.detach().cpu().numpy().reshape(self.n_envs)
        self.pos += 1
        self.full = self.pos == self.buffer_size

    def get(self, batch_size=None):
        if not self.full:
            raise ValueError('Cannot optimize an incomplete rollout')
        total = self.buffer_size * self.n_envs
        indices = np.random.permutation(total)
        if not self.generator_ready:
            # Same env-major ordering as SB3.swap_and_flatten for every field.
            self.observations = self.observations.swapaxes(0, 1).reshape(-1)
            for name in ('actions', 'values', 'log_probs', 'advantages', 'returns'):
                setattr(self, name, self.swap_and_flatten(getattr(self, name)))
            self.generator_ready = True
        batch_size = total if batch_size is None else batch_size
        if batch_size < 1:
            raise ValueError('Batch size must be positive')
        for start in range(0, total, batch_size):
            yield self._get_samples(indices[start:start + batch_size])

    def _get_samples(self, batch_inds, env=None):
        batch = collate_observations(self.observations[batch_inds].tolist())
        return MaskableDictRolloutBufferSamples(
            observations={key: self.to_torch(value) for key, value in batch.items()},
            actions=self.to_torch(self.actions[batch_inds]),
            old_values=self.to_torch(self.values[batch_inds].flatten()),
            old_log_prob=self.to_torch(self.log_probs[batch_inds].flatten()),
            advantages=self.to_torch(self.advantages[batch_inds].flatten()),
            returns=self.to_torch(self.returns[batch_inds].flatten()),
            # The saved mask intersection is encoded by the stored candidate rows.
            action_masks=None,
        )

    @property
    def observation_bytes(self):
        return sum(value.nbytes for row in self.observations.flat if row is not None
                   for value in row.values())


class CompactMaskablePPO(MaskablePPO):
    """SB3 MaskablePPO with ragged collection; its optimizer/train loop is unchanged."""

    def _excluded_save_params(self):
        # Runs always resume with fresh episodes. Do not ship a worker's
        # privileged MAPPO observation in the model or evaluation payload.
        excluded = super()._excluded_save_params()
        if getattr(self.policy, 'critic_card_count', 0):
            excluded.extend(('_last_obs', '_last_original_obs', '_last_episode_starts'))
        return excluded

    @staticmethod
    def _wrap_env(env, verbose=0, monitor_wrapper=True):
        if not isinstance(env, VecEnv):
            env = _patch_env(env)
            if monitor_wrapper and not is_wrapped(env, Monitor):
                env = Monitor(env)
            env = CompactDummyVecEnv([lambda: env])
        return env

    def _setup_model(self):
        # Old v5 checkpoints have the same learned tensors but no transport
        # dictionary. An attached, contract-checked environment supplies it.
        if self.env is not None and hasattr(self.env.observation_space, 'candidate_summaries'):
            self.observation_space = self.env.observation_space
        self.rollout_buffer_class = CompactRolloutBuffer
        super()._setup_model()

    def collect_rollouts(self, env, callback, rollout_buffer, n_rollout_steps, use_masking=True):
        # SB3 2.9.2 collection semantics, with policy.obs_to_tensor as the single
        # collation boundary instead of obs_as_tensor on capacity-sized arrays.
        assert self._last_obs is not None
        self.policy.set_training_mode(False)
        rollout_buffer.reset()
        n_steps = 0
        action_masks = None
        if use_masking and not is_masking_supported(env):
            raise ValueError('Environment does not support action masking')
        callback.on_rollout_start()
        while n_steps < n_rollout_steps:
            with torch.no_grad():
                rows = observation_rows(self._last_obs)
                obs_tensor, _ = self.policy.obs_to_tensor(rows)
                if use_masking:
                    action_masks = get_action_masks(env)
                actions, values, log_probs = self.policy(obs_tensor, action_masks=action_masks)
            actions = actions.cpu().numpy()
            new_obs, rewards, dones, infos = env.step(actions)
            self.num_timesteps += env.num_envs
            callback.update_locals(locals())
            if not callback.on_step():
                return False
            self._update_info_buffer(infos, dones)
            n_steps += 1
            actions = actions.reshape(-1, 1)
            for i, done in enumerate(dones):
                if (done and infos[i].get('terminal_observation') is not None
                        and infos[i].get('TimeLimit.truncated', False)):
                    terminal_obs, _ = self.policy.obs_to_tensor(infos[i]['terminal_observation'])
                    with torch.no_grad():
                        terminal_value = self.policy.predict_values(terminal_obs)[0].item()
                    rewards[i] += self.gamma * terminal_value
            rollout_buffer.add(self._last_obs, actions, rewards, self._last_episode_starts,
                               values, log_probs, action_masks=action_masks)
            self._last_obs = new_obs
            self._last_episode_starts = dones
        with torch.no_grad():
            final_obs, _ = self.policy.obs_to_tensor(observation_rows(new_obs))
            values = self.policy.predict_values(final_obs)
        rollout_buffer.compute_returns_and_advantage(last_values=values, dones=dones)
        callback.on_rollout_end()
        return True
