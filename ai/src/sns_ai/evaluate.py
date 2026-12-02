"""Independent, paired-seat evaluation using frozen assets and legal action masks."""
from __future__ import annotations

import argparse
import copy
import hashlib
import io
import json
import multiprocessing as mp
from multiprocessing.connection import wait
from pathlib import Path
import signal
import time
import traceback

import numpy as np
import psutil
import torch
from sb3_contrib import MaskablePPO

from .experiment import (DECISION_POLICY_ID, RUNTIME_MIGRATION_ID, bundle_paths, check_contract,
                         environment, evaluation_runtime_identity, read_json, verify_source, write_json)
from .tasks import evaluation_tasks, resolve_cases, scenario_catalog
from .rewards import outcome_reward


def summarize(rows, expected_seats=None):
    completed = [r for r in rows if r["terminated"] and not r["truncated"]]
    groups = {}
    for row in rows:
        groups.setdefault((row["opponent"], row["scenarioId"], row["seed"]), []).append(row)
    paired = [sum(r["reward"] for r in group) / len(group) for group in groups.values()
              if len(group) == 2 and {r['learnerId'] for r in group} == {'a', 'b'}
              and all(r["terminated"] and not r["truncated"] for r in group)]
    seat_groups = [group for (_, scenario, _), group in groups.items()
        if expected_seats and len(group) == len(expected_seats[scenario])
        and {r['learnerId'] for r in group} == set(expected_seats[scenario])
        and all(r['terminated'] and not r['truncated'] for r in group)]
    # Same seed across seats/scenarios/opponents is one resampling cluster.
    seed_groups = {}
    for row in rows:
        seed_groups.setdefault(row['seed'], []).append(row)
    clusters = [sum(r['reward'] for r in group) / len(group) for group in seed_groups.values()
                if all(r['terminated'] and not r['truncated'] for r in group)]
    interval = None
    if len(clusters) >= 2:
        rng = np.random.default_rng(5917)
        means = rng.choice(clusters, size=(2000, len(clusters)), replace=True).mean(axis=1)
        interval = list(map(float, np.quantile(means, [.025, .975])))
    return {"episodes": len(rows), "completed": len(completed),
        "truncated": sum(r["truncated"] for r in rows),
        "truncationRate": sum(r['truncated'] for r in rows) / len(rows) if rows else None,
        "aliveAtEndRate": float(np.mean([r['gameMetrics']['aliveAtEnd'] for r in rows if r.get('gameMetrics')]))
            if any(r.get('gameMetrics') for r in rows) else None,
        "meanRankCompletedFFA": float(np.mean([r['gameMetrics']['rank'] for r in completed
            if r.get('mode') == 'ffa' and (r.get('gameMetrics') or {}).get('rank') is not None]))
            if any(r.get('mode') == 'ffa' and (r.get('gameMetrics') or {}).get('rank') is not None for r in completed) else None,
        "technicalFailures": sum(r.get("reason") == "technicalFailure" for r in rows),
        "wins": sum(r["reward"] == 1 for r in completed),
        "losses": sum(r["reward"] == -1 for r in completed),
        "draws": sum(r["reward"] == 0 for r in completed),
        "winRateCompletedOnly": sum(r["reward"] == 1 for r in completed) / len(completed) if completed else None,
        "meanRewardCompletedOnly": float(np.mean([r["reward"] for r in completed])) if completed else None,
        "completeSeatPairs": len(paired), "pairedMeanReward95BootstrapInterval": interval,
        'completeSeatGroups': len(seat_groups),
        "allCompleted": len(completed) == len(rows),
        "completeSeedClusters": len(clusters),
        "intervalUnit": "seed cluster; seats/scenarios/opponents kept together; exploratory small-suite estimate"}


class EvaluationProgress:
    """Atomically persist completed episodes; retry only the interrupted episode."""
    def __init__(self, path, identity, settings, *, resume=False):
        self.path = Path(path)
        self.contract = {'evaluationProgressVersion': 1, 'identity': identity, 'settings': settings}
        expected = {self.key(row) for _, row in evaluation_tasks(settings)}
        self.expected_episodes = len(expected)
        self.rows = []
        self.active = None
        self.previous_seconds = 0.0
        self.started = time.perf_counter()
        if self.path.exists():
            if not resume:
                raise ValueError('Evaluation progress already exists; use --resume or a new output path')
            saved = read_json(self.path)
            if any(saved.get(k) != v for k, v in self.contract.items()):
                raise ValueError('Evaluation model or suite differs from saved progress')
            self.rows = saved['episodes']
            self.previous_seconds = saved.get('elapsedSeconds',0.0)
            keys = [self.key(row) for row in self.rows]
            if len(set(keys)) != len(keys) or not set(keys) <= expected:
                raise ValueError('Evaluation progress contains duplicate or unknown episodes')
        elif resume:
            raise ValueError('No evaluation progress exists at this output path')
        self.persist('running')

    @staticmethod
    def key(row):
        return row['opponent'], row['scenarioId'], row['learnerId'], row['seed']

    @property
    def elapsed_seconds(self):
        return self.previous_seconds + time.perf_counter() - self.started

    def persist(self, status, error=None):
        write_json(self.path, {**self.contract, 'status': status, 'completedEpisodes': len(self.rows),
            'expectedEpisodes': self.expected_episodes,
            'activeEpisode': self.active, 'episodes': self.rows, 'error': error,
            'elapsedSeconds': self.elapsed_seconds})


class _EvaluationRunner:
    """Reuse one environment per worker; only replace it when the opponent changes."""
    def __init__(self, model, root, run, config, metadata, settings, opponent_path, *, on_environment=None):
        self.model, self.root, self.run = model, root, run
        self.config, self.metadata, self.settings = config, metadata, settings
        self.opponent_path = opponent_path
        self.on_environment = on_environment
        self.env = None
        self.opponent = None

    def close(self):
        if self.env is not None:
            self.env.close()
            self.env = None

    def episode(self, task):
        case_index, context = task
        opponent = context['opponent']
        if self.env is None or self.opponent != opponent:
            self.close()
            config = self.config
            options = {'opponent': opponent,
                       'compact_observations': hasattr(self.model.observation_space, 'candidate_summaries')}
            if opponent == 'snapshot':
                config = {**config, 'selfPlay': {**config.get('selfPlay', {}),
                                                'deterministic': self.settings['deterministic']}}
                options['opponent_checkpoint'] = self.opponent_path
            self.env = environment(self.root, self.run, config, **options)
            if self.on_environment is not None:
                self.on_environment(self.env)
            check_contract(self.env, self.metadata)
            self.opponent = opponent
        env = self.env
        env.learner_id = context['learnerId']
        # Keep the original suite index, regardless of dispatch/completion order.
        torch.manual_seed(context['seed'] + case_index * 100003)
        obs, info = env.reset(seed=context['seed'], options={'scenario_id': context['scenarioId']})
        reward, terminated, truncated = info['reset_reward'], info['terminated'], info['truncated']
        total_return, steps = reward, 0
        while not (terminated or truncated):
            action, _ = self.model.predict(obs, deterministic=self.settings['deterministic'],
                                           action_masks=env.action_masks())
            obs, reward, terminated, truncated, info = env.step(int(action))
            total_return += reward
            steps += 1
        return {**context, 'reward': outcome_reward(env.frame, env.learner_id),
                'terminated': terminated, 'truncated': truncated, 'reason': info['reason'],
                'learnerSteps': steps, 'trainingReturn': total_return,
                'ratingPotential': env.rating_potential, 'outcome': info['outcome'],
                'gameMetrics': info['metrics'].get('evaluation'), 'decisionTrace': env.decision_trace,
                'targetCounts': {target: sum(target in d['targets'] for d in env.decision_trace)
                                 for d in env.decision_trace for target in d['targets']}}


def _serial_events(model, runner_args, tasks):
    runner = _EvaluationRunner(model, *runner_args)
    try:
        with torch.random.fork_rng(devices=[]):
            for task in tasks:
                yield 'started', task[1]
                yield 'finished', runner.episode(task)
    finally:
        runner.close()


def _evaluation_worker(connection, model_bytes, runner_args, threads):
    # The parent handles Ctrl+C, journal writes and owned-process cleanup.
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    runner = None
    try:
        torch.set_num_threads(threads)
        model = MaskablePPO.load(io.BytesIO(model_bytes), device='cpu')
        runner = _EvaluationRunner(model, *runner_args,
            on_environment=lambda env: connection.send(('backend', env.bridge.process.pid)))
        while (task := connection.recv()) is not None:
            connection.send(('finished', runner.episode(task)))
    except EOFError:
        pass
    except BaseException:
        connection.send(('error', traceback.format_exc()))
    finally:
        try:
            if runner is not None:
                runner.close()
        finally:
            connection.close()


def _close_evaluation_workers(workers, owned):
    for backend in list(owned):
        try:
            owned.extend(backend.children(recursive=True))
        except psutil.Error:
            pass
    for process, connection in workers:
        if process.pid is not None:
            try:
                owned.extend(psutil.Process(process.pid).children(recursive=True))
            except psutil.Error:
                pass
        try:
            connection.send(None)
        except (OSError, EOFError):
            pass
    deadline = time.monotonic() + 5
    for process, connection in workers:
        if process.pid is not None:
            process.join(timeout=max(0, deadline - time.monotonic()))
            if process.is_alive():
                process.terminate()
                process.join(timeout=2)
            if process.is_alive():
                process.kill()
                process.join(timeout=2)
        connection.close()
    # Dart is a descendant of the Python worker and must not outlive it.
    _, alive = psutil.wait_procs(owned, timeout=1)
    for child in alive:
        try:
            child.terminate()
        except psutil.Error:
            pass
    _, alive = psutil.wait_procs(alive, timeout=2)
    for child in alive:
        try:
            child.kill()
        except psutil.Error:
            pass
    psutil.wait_procs(alive, timeout=2)


def _parallel_events(model, runner_args, tasks, workers, threads):
    """Bound outstanding work to one episode per spawn-isolated worker."""
    if not tasks:
        return
    model_buffer = io.BytesIO()
    model.save(model_buffer)
    model_bytes = model_buffer.getvalue()
    context = mp.get_context('spawn')
    processes, active, owned = [], {}, []
    pending = iter(tasks)
    try:
        for _ in range(min(workers, len(tasks))):
            parent, child = context.Pipe()
            process = context.Process(target=_evaluation_worker,
                args=(child, model_bytes, runner_args, threads))
            processes.append((process, parent))
            try:
                process.start()
            finally:
                child.close()
            task = next(pending)
            parent.send(task)
            active[parent] = task[1]
            yield 'started', task[1]
        while active:
            for connection in wait(list(active), timeout=.2):
                try:
                    event, value = connection.recv()
                except (EOFError, OSError) as error:
                    raise RuntimeError(f'Evaluation worker exited during {active[connection]}') from error
                if event == 'backend':
                    try:
                        owned.append(psutil.Process(value))
                    except psutil.NoSuchProcess:
                        pass
                    continue
                if event == 'error':
                    raise RuntimeError(f'Evaluation worker failed during {active[connection]}:\n{value}')
                if event != 'finished' or EvaluationProgress.key(value) != EvaluationProgress.key(active[connection]):
                    raise RuntimeError('Evaluation worker returned an unexpected episode')
                del active[connection]
                yield event, value
                task = next(pending, None)
                if task is not None:
                    connection.send(task)
                    active[connection] = task[1]
                    yield 'started', task[1]
            for process, connection in processes:
                if connection in active and process.exitcode is not None and not connection.poll():
                    raise RuntimeError(f'Evaluation worker exited ({process.exitcode}) during {active[connection]}')
    finally:
        _close_evaluation_workers(processes, owned)


def evaluate_model(model, root, run, config, metadata, suite=None, *, progress_path=None, resume=False, model_identity=None,
                   opponent_checkpoint=None, workers=1, worker_threads=1):
    if type(workers) is not int or workers < 1 or type(worker_threads) is not int or worker_threads < 1:
        raise ValueError('Evaluation workers and worker_threads must be positive integers')
    settings = copy.deepcopy(suite or config["evaluation"])
    execution_identity = None
    if settings.get('purpose') == 'developmentScreening':
        execution_identity = evaluation_runtime_identity(root)
        runtime_hash = hashlib.sha256(json.dumps(execution_identity, sort_keys=True,
            ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
        if settings.get('screeningRuntimeSha256') != runtime_hash:
            raise ValueError('Screening runtime differs from the prepared suite')
        model_identity = {**(model_identity or {'metadata': metadata}),
                          'executionIdentity': execution_identity}
    opponent_path = None
    if opponent_checkpoint is not None:
        opponent_path, opponent_run, opponent_meta = bundle_paths(opponent_checkpoint)
        verify_source(root, opponent_run, allow_workflow_changes=True)
        if any(opponent_meta[k] != metadata[k] for k in ('encoder', 'registry')):
            raise ValueError('Opponent model encoder or registry differs')
        if read_json(opponent_run / 'assets/content.json') != read_json(run / 'assets/content.json'):
            raise ValueError('Opponent model content differs')
        if 'snapshot' not in settings['opponents']:
            settings['opponents'] = [*settings['opponents'], 'snapshot']
        settings['opponentModel'] = {'path': str(opponent_path),
            'sha256': hashlib.sha256(opponent_path.read_bytes()).hexdigest()}
    # Old partial evaluations must never be resumed under different decisions/rules.
    settings['decisionPolicy'] = DECISION_POLICY_ID
    settings['maximumKernelDecisions'] = config['maximumKernelDecisions']
    catalog = scenario_catalog(run / 'assets/scenarios', read_json(run / 'assets/content.json'))
    raw_cases = [{key: value for key, value in case.items()
                  if key in ('scenarioId', 'learnerId', 'mode')}
                 for case in settings.get("cases", config["cases"])]
    cases = resolve_cases(catalog, raw_cases, unique=True)
    settings['cases'] = cases
    expected_seats = {key: row['learners'] for key, row in catalog.items()}
    if (not cases or not settings.get('seeds') or not settings.get('opponents')
            or any(x not in ('rules', 'random', 'snapshot') for x in settings['opponents'])
            or ('snapshot' in settings['opponents'] and opponent_checkpoint is None)
            or len(set(settings['opponents'])) != len(settings['opponents'])
            or type(settings.get('maximumLearnerSteps')) is not int or settings['maximumLearnerSteps'] < 1
            or type(settings.get('deterministic')) is not bool
            or len(set(settings['seeds'])) != len(settings['seeds'])
            or any(type(seed) is not int or seed < 0 for seed in settings['seeds'])):
        raise ValueError('Evaluation requires nonempty cases/seeds/opponents, a positive limit and boolean deterministic')
    if any(lo <= seed <= hi for lo, hi in metadata['trainingSeedRanges'] for seed in settings['seeds']):
        raise ValueError("Evaluation seeds overlap the training seed range")
    cfg = {**config, "maximumLearnerSteps": settings["maximumLearnerSteps"]}
    all_tasks = evaluation_tasks(settings)
    journal = EvaluationProgress(progress_path, model_identity or {'metadata': metadata}, settings,
                                 resume=resume) if progress_path else None
    rows = journal.rows if journal else []
    completed_keys = {EvaluationProgress.key(row) for row in rows}
    if journal and rows:
        print(f'Resuming evaluation: {len(rows)} episodes already saved', flush=True)
    started = time.perf_counter()
    tasks = [task for task in all_tasks if EvaluationProgress.key(task[1]) not in completed_keys]
    runner_args = (root, run, cfg, metadata, settings, opponent_path)
    events = (_serial_events(model, runner_args, tasks) if workers == 1 else
              _parallel_events(model, runner_args, tasks, workers, worker_threads))
    active = {}
    try:
        for event, value in events:
            key = EvaluationProgress.key(value)
            if event == 'started':
                active[key] = value
                print(f"eval start {value['opponent']} {value['scenarioId']} seat={value['learnerId']} seed={value['seed']}", flush=True)
            else:
                if key in completed_keys:
                    raise RuntimeError('Evaluation returned a duplicate episode')
                rows.append(value)
                completed_keys.add(key)
                active.pop(key, None)
                print(f"eval {value['opponent']} {value['scenarioId']} seat={value['learnerId']} seed={value['seed']}: reward={value['reward']:+.0f} steps={value['learnerSteps']} reason={value['reason']}", flush=True)
            if journal:
                journal.active = (next(iter(active.values()), None) if workers == 1 else list(active.values()))
                journal.persist('running')
    except BaseException as error:
        if journal:
            journal.persist('interrupted', f'{type(error).__name__}: {error}')
        raise
    finally:
        events.close()
    if execution_identity is not None and evaluation_runtime_identity(root) != execution_identity:
        raise ValueError('Screening runtime changed during evaluation; report cannot be reused')
    # Stable suite order also stabilizes floating-point aggregation/bootstrap input.
    order = {EvaluationProgress.key(task[1]): index for index, task in enumerate(all_tasks)}
    rows.sort(key=lambda row: order[EvaluationProgress.key(row)])
    modes = sorted({r['mode'] for r in rows})
    by_mode = {mode: summarize([r for r in rows if r['mode'] == mode], expected_seats) for mode in modes}
    summary = summarize(rows, expected_seats)
    grouped = {}
    for row in rows:
        key = '/'.join(str(row[k]) for k in ('characterId', 'mode', 'opponent', 'seat'))
        grouped.setdefault(key, []).append(row)
    if journal:
        journal.active = None
        journal.persist('finished')
    training_characters = metadata['trainingCharacters']
    return {"evaluationVersion": 3, "settings": settings, "wallSeconds": journal.elapsed_seconds if journal else time.perf_counter() - started,
        'modelIdentity': model_identity, 'encoder': metadata['encoder'],
        'trainingCharacters': training_characters,
        'trainingSeedRange': [config['trainingSeedStart'], config['trainingSeedStop']],
        'trainingSeedRanges': metadata['trainingSeedRanges'],
        'developmentSeeds': metadata['developmentSeeds'],
        'byCharacter': {name: summarize([r for r in rows if r['characterId'] == name]) for name in sorted({r['characterId'] for r in rows})},
        'bySeat': {str(seat): summarize([r for r in rows if r['seat'] == seat]) for seat in sorted({r['seat'] for r in rows})},
        'byGeneralization': {name: summarize([r for r in rows if r['generalization'] == name]) for name in sorted({r['generalization'] for r in rows})},
        'byCharacterModeOpponentSeat': {key: summarize(group) for key, group in sorted(grouped.items())},
        "summary": summary, 'byMode': by_mode,
        "byOpponent": {name: summarize([r for r in rows if r['opponent'] == name], expected_seats) for name in settings['opponents']},
        'byOpponentAndMode': {name: {mode: summarize([r for r in rows if r['opponent'] == name and r['mode'] == mode], expected_seats)
            for mode in modes} for name in settings['opponents']},
        'selectionScore': float(np.mean([r['meanRewardCompletedOnly'] for r in by_mode.values()])) if summary['allCompleted'] else None,
        'selectionMetric': 'macroMeanRewardAcrossModes', 'caseCoverage': expected_seats,
        "episodes": rows,
        **({'executionIdentity': execution_identity} if execution_identity is not None else {})}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", type=Path, required=True)
    parser.add_argument("--suite", type=Path, default=Path('ai/configs/evaluation.json'))
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--deterministic", action="store_true")
    parser.add_argument("--resume", action="store_true", help="Continue this output file's saved evaluation episodes")
    parser.add_argument('--workers', type=int, default=1, help='Parallel evaluation processes (default: 1)')
    parser.add_argument('--worker-threads', type=int, default=1,
                        help='Torch CPU threads per parallel worker (default: 1)')
    parser.add_argument('--opponent-model', type=Path,
                        help='Also evaluate all seats against this frozen model checkpoint')
    args = parser.parse_args()
    if args.workers < 1 or args.worker_threads < 1:
        parser.error('--workers and --worker-threads must be positive')
    root = Path.cwd().resolve()
    model_path, run, metadata = bundle_paths(args.model)
    manifest = verify_source(root, run, allow_workflow_changes=True)
    config = manifest['config']
    torch.set_num_threads(config['torchThreads'])
    model = MaskablePPO.load(model_path, device='cpu')
    suite_document = read_json(args.suite) if args.suite else copy.deepcopy(config['evaluation'])
    suite = suite_document.get('settings', suite_document)
    if args.deterministic:
        suite['deterministic'] = True
    if args.out.exists() and not args.resume:
        raise ValueError('Evaluation output already exists; use --resume or a new output path')
    identity = {'model': str(model_path), 'modelSha256': hashlib.sha256(model_path.read_bytes()).hexdigest(),
                'numTimesteps': metadata['numTimesteps']}
    result = evaluate_model(model, root, run, config, metadata, suite,
        progress_path=args.out.with_suffix('.progress.json'), resume=args.resume, model_identity=identity,
        opponent_checkpoint=args.opponent_model, workers=args.workers, worker_threads=args.worker_threads)
    verify_source(root, run, allow_workflow_changes=True)
    result['importedWorkflowChanges'] = manifest['importedWorkflowChanges']
    result['importedRuntimeChanges'] = manifest['importedRuntimeChanges']
    result['runtimeImplementation'] = manifest.get('runtimeImplementation', RUNTIME_MIGRATION_ID)
    result['runtimeMigrationId'] = (manifest['importedRuntimeMigration']['migrationId']
                                    if manifest['importedRuntimeMigration'] else None)
    result['model'] = str(model_path)
    result['numTimesteps'] = metadata['numTimesteps']
    result['overlapsDevelopmentSeeds'] = bool(set(suite['seeds']) & set(config['evaluation']['seeds']))
    write_json(args.out, result)
    print(result['summary'], flush=True)
    if not result['summary']['allCompleted']:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
