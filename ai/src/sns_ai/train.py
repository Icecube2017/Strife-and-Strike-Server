"""Masked PPO and turn-based MAPPO. Publish only complete optimizer updates."""
from __future__ import annotations

import argparse
import copy
from datetime import datetime
from pathlib import Path
import signal
import time

import torch
from .compact_training import CompactMaskablePPO as MaskablePPO
from stable_baselines3.common.callbacks import BaseCallback
from stable_baselines3.common.logger import configure

from .evaluate import evaluate_model
from .policy import SharedCandidatePolicy
from .tasks import specialize_config
from .experiment import (TrainingFailure, bundle_paths, check_contract, environment, make_vector,
                         prepare_run, read_json, save_checkpoint, validate_config, verify_source, write_json)


class EpisodeGuard(BaseCallback):
    def __init__(self, run):
        super().__init__()
        self.run = run
        self.episodes = []

    def _on_step(self):
        for info in self.locals['infos']:
            if info.get('reason') in ('technicalFailure', 'encodingFailure'):
                raise TrainingFailure(f"Environment failed; rollout rejected. See {self.run / 'failures'}")
            if 'episode' in info:
                self.episodes.append({**info['episode'], 'reason': info.get('reason'), 'outcome': info.get('outcome'),
                    'gameMetrics': info.get('metrics', {}).get('evaluation'),
                    'outcomeReward': info.get('outcome_reward'),
                    **{k: info.get(k) for k in ('mode', 'scenarioId', 'learnerId', 'characterId', 'seat', 'split',
                                              'generalization', 'traits', 'opponentType', 'opponentPolicy', 'opponentSteps')},
                    **{k: info[k] for k in ('seatPolicies', 'roleSteps', 'roleFastPath', 'learningStepsBySeat') if k in info}})
        return True


def train(root, run, config, resume=None, evaluate=True, *, warm_start=None):
    config = validate_config(copy.deepcopy(config))
    mappo = config.get('algorithm') == 'mappo'
    if resume and warm_start:
        raise ValueError('Choose resume or warm-start, not both')
    parent = metadata = None
    model_path = None
    if resume or warm_start:
        model_path, parent, metadata = bundle_paths(resume or warm_start)
        old = verify_source(root, parent, allow_workflow_changes=True)['config']
        allowed = {'totalDecisionSteps', 'checkpointEveryUpdates', 'evaluateEveryUpdates'}
        if resume and {k:v for k,v in old.items() if k not in allowed} != {k:v for k,v in config.items() if k not in allowed}:
            raise ValueError('Resume requires the same training contract; only step budget and save/evaluation intervals may change')
        if warm_start and (old['policyHiddenSizes'] != config['policyHiddenSizes']
                           or old.get('algorithm', 'ppo') != config.get('algorithm', 'ppo')):
            raise ValueError('Warm-start requires the same network architecture')
    lineage = {'model': str(model_path), 'sourceTimesteps': metadata['numTimesteps'],
        'semantics': 'policy+critic weights only; fresh optimizer, rollout and task step count'} if warm_start else None
    prepare_run(root, run, config, parent, warm_start=lineage)
    torch.set_num_threads(config['torchThreads'])
    vec = None
    stop = False
    previous_handler = signal.getsignal(signal.SIGINT)

    def request_stop(signum, frame):
        nonlocal stop
        if stop:
            raise KeyboardInterrupt()
        stop = True
        print('Stop requested. Finishing this PPO update, then saving; press Ctrl+C again to abort immediately.', flush=True)

    signal.signal(signal.SIGINT, request_stop)
    started = time.perf_counter()
    latest = None
    guard = EpisodeGuard(run)
    pool = None
    logger = None
    updates = 0
    best = float('-inf')
    status = 'failed'
    try:
        probe = environment(root, run, config)
        try:
            encoder, registry = probe.encoder.manifest(), probe.encoder.registry.document
            policy_kwargs = {'net_arch': dict(pi=config['policyHiddenSizes'], vf=config['policyHiddenSizes'])}
            if mappo:
                policy_kwargs['critic_card_count'] = len(registry['groups']['cards'])
            if metadata:
                check_contract(probe, metadata)
        finally:
            probe.close()
        vec = make_vector(root, run, config)
        if resume:
            model = MaskablePPO.load(model_path, env=vec, device='cpu', force_reset=True)
            # Begin fresh episodes with a fresh deterministic stream, not repeated parent games.
            model.set_random_seed(config['seed'] + model.num_timesteps)
        else:
            model = MaskablePPO(SharedCandidatePolicy, vec, seed=config['seed'], device='cpu',
                learning_rate=config['learningRate'], n_steps=config['rolloutSteps'], batch_size=config['batchSize'],
                n_epochs=config['optimizationEpochs'], gamma=config['gamma'], gae_lambda=config['gaeLambda'],
                ent_coef=config['entropyCoefficient'], policy_kwargs=policy_kwargs, verbose=1)
            if warm_start:
                source_model = MaskablePPO.load(model_path, device='cpu')
                if source_model.observation_space != vec.observation_space or source_model.action_space != vec.action_space:
                    raise ValueError('Warm-start observation/action spaces differ')
                model.policy.load_state_dict(source_model.policy.state_dict(), strict=True)
                del source_model
                model.set_random_seed(config['seed'])
        logger = configure(str(run / 'metrics'), ['stdout', 'csv'])
        model.set_logger(logger)
        if config['opponent'] == 'selfPlay':
            from .self_play import OpponentPool
            pool = OpponentPool(run, config['selfPlay'], shared_team=mappo)
            pool.initialize(model, parent=parent if resume else None, checkpoint=metadata)
        initial_steps = model.num_timesteps
        target = initial_steps + config['totalDecisionSteps']
        chunk = config['rolloutSteps'] * config['workers']
        latest = save_checkpoint(model, root, run, encoder, registry, self_play_pool=pool)
        while model.num_timesteps < target and not stop:
            # One complete rollout and optimizer update; partial rollouts are never published.
            model.learn(total_timesteps=chunk, reset_num_timesteps=False, callback=guard, log_interval=1)
            model.logger.dump(step=model.num_timesteps)
            updates += 1
            verify_source(root, run)
            # Keep the cadence across resumes, including short interrupted runs.
            if pool:
                pool.snapshot(model, steps_per_update=chunk)
            need_eval = evaluate and (updates % config['evaluateEveryUpdates'] == 0 or model.num_timesteps >= target)
            if updates % config['checkpointEveryUpdates'] == 0 or need_eval or stop or model.num_timesteps >= target:
                latest = save_checkpoint(model, root, run, encoder, registry, self_play_pool=pool)
            if need_eval:
                checkpoint_meta = read_json(latest.parent / 'checkpoint.json')
                result = evaluate_model(model, root, run, config, checkpoint_meta,
                    workers=config['workers'], worker_threads=config['torchThreads'])
                write_json(run / 'evaluations' / f'step-{model.num_timesteps:09d}.json', result)
                summary = result['summary']
                if summary['allCompleted'] and result['selectionScore'] > best:
                    best = result['selectionScore']
                    write_json(run / 'best.json', {'model': str(latest.relative_to(run)), 'selectionMeanReward': best,
                        'selectionMetric': result['selectionMetric'],
                        'note': 'selected on development evaluation seeds, not an independent final test'})
                if summary['technicalFailures']:
                    raise TrainingFailure('Evaluation encountered a technical failure; see failures/')
            write_json(run / 'progress.json', {'numTimesteps': model.num_timesteps, 'requestedAdditionalSteps': config['totalDecisionSteps'],
                'actualAdditionalSteps': model.num_timesteps - initial_steps, 'updatesThisRun': updates,
                'episodes': len(guard.episodes), 'episodesByMode': {mode: sum(e['mode'] == mode for e in guard.episodes)
                    for mode in sorted({e['mode'] for e in guard.episodes})},
                'episodesByOpponent': {kind: sum(e.get('opponentType') == kind for e in guard.episodes)
                    for kind in ('snapshot', 'rules', 'random', 'mixed')},
                'opponentPoolSize': len(pool.entries) if pool else 0,
                'teammatePoolSize': len(pool.pools.get('teammate', [])) if pool else 0,
                'wallSeconds': time.perf_counter() - started})
        status = 'stopped' if stop else 'completed'
        return latest
    except BaseException as error:
        write_json(run / 'failure.json', {'error': str(error), 'type': type(error).__name__,
            'latestCompleteCheckpoint': str(latest) if latest else None})
        raise
    finally:
        if logger is not None:
            logger.close()
        if vec:
            vec.close()
        signal.signal(signal.SIGINT, previous_handler)
        write_json(run / 'summary.json', {'status': status, 'updatesThisRun': updates,
            'wallSeconds': time.perf_counter() - started, 'latestCompleteCheckpoint': str(latest) if latest else None,
            'episodes': guard.episodes, 'modelTrained': updates > 0})
        def group(key):
            return {str(value): {'episodes': len(items),
                    'truncated': sum(e.get('reason') in ('decisionLimit', 'learnerDecisionLimit') for e in items),
                    'wins': sum(e.get('outcomeReward') == 1 for e in items),
                    'losses': sum(e.get('outcomeReward') == -1 for e in items),
                    'meanReturn': sum(e['r'] for e in items) / len(items)}
                    for value in sorted({e.get(key) for e in guard.episodes}, key=str)
                    if (items := [e for e in guard.episodes if e.get(key) == value])}
        write_json(run / 'training-report.json', {'reportVersion': 1, 'status': status,
            'byCharacter': group('characterId'), 'byMode': group('mode'), 'bySeat': group('seat'),
            'episodesByTrait': {trait: sum(trait in e.get('traits', []) for e in guard.episodes)
                for e in guard.episodes for trait in e.get('traits', [])},
            'byOpponent': group('opponentType'), 'episodes': guard.episodes,
            'strengthCertified': False, 'reason': 'Training/development data are not independent acceptance'})
        from .release import record_training
        if latest:
            reports = sorted((run / 'evaluations').glob('*.json'))
            record_training(root, run, latest, trained=updates > 0,
                            validation_only=config.get('validationOnly', False),
                            report=reports[-1] if reports else run / 'training-report.json')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', type=Path, default=Path('ai/configs/pilot.json'))
    parser.add_argument('--out', type=Path)
    parser.add_argument('--steps', type=int, help='Additional learner decisions; rounded up to a complete rollout')
    parser.add_argument('--seed', type=int)
    parser.add_argument('--algorithm', choices=('ppo', 'mappo'),
                        help='Single learner PPO or shared-team MAPPO with a centralized critic')
    parser.add_argument('--mode', choices=('team', 'ffa', 'duel'),
                        help='Train only this game mode with state hybrid rewards and a separate model/pool')
    loading = parser.add_mutually_exclusive_group()
    loading.add_argument('--resume', type=Path, help='Same task: restore optimizer and cumulative steps')
    loading.add_argument('--warm-start', type=Path, help='New task: inherit weights; reset optimizer and step count')
    parser.add_argument('--skip-evaluation', action='store_true', help='Plumbing tests only; does not certify the model')
    args = parser.parse_args()
    root = Path.cwd().resolve()
    config = read_json(args.config)
    if args.mode:
        config = specialize_config(config, args.mode)
        if args.mode == 'team':
            config.setdefault('algorithm', 'mappo')
    if args.algorithm:
        config['algorithm'] = args.algorithm
    if args.steps is not None:
        config['totalDecisionSteps'] = args.steps
    if args.seed is not None:
        config['seed'] = args.seed
    prefix = f'{args.mode}-hybrid' if args.mode else 'pilot'
    run = (args.out or Path('ai/runs') / datetime.now().strftime(f'{prefix}-%Y%m%d-%H%M%S')).resolve()
    latest = train(root, run, config, args.resume, not args.skip_evaluation, warm_start=args.warm_start)
    print(f'Latest complete model: {latest}', flush=True)


if __name__ == '__main__':
    main()
