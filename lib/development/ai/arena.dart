import 'dart:convert';

import 'package:sns_kernel/sns_kernel.dart';

import 'package:sns_server/development/ai/policies.dart';
import 'package:sns_server/development/ai/scenario.dart';

final class AiArena {
  AiArena(this.scenario, {int seed = 1, this.maximumDecisions = 10000})
    : game = scenario.create(seed: seed) {
    _baseKernel = game.recoveryCheckpoint();
    _nextProgressCheckRound = game.state.round + _maximumInactiveRounds;
  }
  AiArena.restore(
    this.scenario,
    Map<String, dynamic> saved, {
    int? maximumDecisions,
  }) : maximumDecisions =
           maximumDecisions ?? saved['maximumDecisions'] as int? ?? 10000,
       game = GameKernel.restore(
         scenario.catalog,
         saved['arenaVersion'] == 1
             ? Map<String, dynamic>.from(saved['kernel'] as Map)
             : saved,
       ) {
    _baseKernel = saved['baseKernel'] is Map
        ? Map<String, Object?>.from(saved['baseKernel'] as Map)
        : game.recoveryCheckpoint();
    _nextProgressCheckRound = game.state.round + _maximumInactiveRounds;
    if (saved['arenaVersion'] == 1) {
      decisionCount = saved['decisionCount']! as int;
      commandCount = saved['commandCount']! as int;
      _epoch = saved['epoch']! as int;
      _idleVersion = saved['idleVersion']! as int;
      _idleIndex = saved['idleIndex']! as int;
      _idlePlayers = (saved['idlePlayers']! as List).cast<String>();
      _cardPrefix.addAll((saved['cardPrefix'] as List? ?? []).cast<String>());
      if (saved['traitSelection'] is Map) {
        _traitSelection =
            KernelRecoveryCodec.readCommand(
                  Map<String, dynamic>.from(saved['traitSelection'] as Map),
                )
                as ActivateTraitCommand;
      }
      _cardEditVersion = saved['cardEditVersion'] as int? ?? game.state.version;
      _cardEdits = saved['cardEdits'] as int? ?? 0;
      _cardNavigationStates.addAll(
        (saved['cardNavigationStates'] as List? ?? []).cast<String>(),
      );
      _cardNavigationRepeated =
          saved['cardNavigationRepeated'] as bool? ?? false;
      if (saved['abilityDecision'] is Map) {
        _abilityDecision = Map<String, Object?>.from(
          saved['abilityDecision'] as Map,
        );
      }
      _stagingEdits = saved['stagingEdits'] as int? ?? 0;
      _nextProgressCheckRound =
          saved['nextProgressCheckRound'] as int? ??
          game.state.round + _maximumInactiveRounds;
      _progressActors.addAll(
        (saved['progressActors'] as List? ?? []).cast<String>(),
      );
      progressInterventions = saved['progressInterventions'] as int? ?? 0;
      commandKinds.addAll(Map<String, int>.from(saved['commandKinds'] as Map));
      truncatedReason = saved['truncatedReason'] as String?;
      _committed.addAll([
        for (final row in saved['committedCommands'] as List? ?? [])
          Map<String, dynamic>.from(row as Map),
      ]);
    }
  }
  final AiScenario scenario;
  final GameKernel game;
  final int maximumDecisions;
  int decisionCount = 0;
  int commandCount = 0;
  int _epoch = 0;
  int _idleVersion = -1;
  int _idleIndex = 0;
  List<String> _idlePlayers = [];
  final List<String> _cardPrefix = [];
  ActivateTraitCommand? _traitSelection;
  int _cardEditVersion = -1;
  int _cardEdits = 0;
  final Set<String> _cardNavigationStates = {};
  bool _cardNavigationRepeated = false;

  String _cardNavigationState(AiDecision decision) => jsonEncode([
    decision.actorId,
    decision.phase,
    if (_traitSelection == null)
      null
    else
      KernelRecoveryCodec.command(_traitSelection!),
    _cardPrefix,
  ]);
  // Parameter choices share the initiating intent, even across kernel versions
  // and checkpoints. They are conditional parts of one ability decision.
  Map<String, Object?>? _abilityDecision;
  // Reserve edits reopen PendingChoice without committing the draft. Their
  // budget must survive both new choice IDs and new kernel versions.
  static const _stagingEditActions = {
    'stageHandCard',
    'keepHandCard',
    'returnStagedCard',
    'keepStagedCard',
  };
  int _stagingEdits = 0;

  int _stagingEditLimit(String playerId) {
    final actor = game.state.players
        .singleWhere((p) => p.id == playerId)
        .character;
    return 32 +
        2 *
            (actor.hand.length +
                game.state.cardCustody.staging
                    .where((c) => c.held.owner == actor)
                    .length);
  }

  String? _choiceAction(AiCandidate candidate) =>
      (candidate.features['option'] as Map?)?['action'] as String?;
  // Only intervene after the WHOLE match stops progressing. Ordinary support
  // play stays available while any seat commits actions or loses durability.
  static const _maximumInactiveRounds = 8;
  late int _nextProgressCheckRound;
  // Arm all living seats together: the first forced attack must not let the
  // other seats resume healing/passing forever without ever acting themselves.
  final Set<String> _progressActors = {};
  int progressInterventions = 0;
  AiDecision? _current;
  final List<int> decisionMicroseconds = [];
  final Map<String, int> commandKinds = {};
  String? truncatedReason;
  Object? failure;
  String? failureStack;
  late final Map<String, Object?> _baseKernel;
  final List<Map<String, dynamic>> _committed = [];
  Map<String, Object?>? _failedCommand;

  AiDecision? decision() {
    if (game.state.finished || truncatedReason != null) return null;
    // Also completes old checkpoints saved at the human confirmation screen.
    _commitReadyAbility();
    if (game.state.finished) return null;
    if (decisionCount >= maximumDecisions) {
      truncatedReason = 'decisionLimit';
      return null;
    }
    if (_current != null && _current!.gameVersion == game.state.version) {
      return _current;
    }
    if (_cardEditVersion != game.state.version) {
      _cardEditVersion = game.state.version;
      _cardEdits = 0;
      _cardNavigationStates.clear();
      _cardNavigationRepeated = false;
      _cardPrefix.clear();
      _traitSelection = null;
    }
    final timer = Stopwatch()..start();
    AiDecision? value;
    final forced =
        game.state.choice != null ||
        game.state.preparation != null ||
        game.state.pending != null ||
        game.state.phase != GamePhase.action;
    final allowCardEdits =
        _cardEdits < 32 + 2 * game.state.activePlayer.character.hand.length;
    if (_traitSelection != null) {
      value = game.aiDecision(
        playerId: _traitSelection!.playerId,
        cardPrefix: _cardPrefix,
        traitSelection: _traitSelection,
        allowCardEdits: allowCardEdits,
        allowCardBacktracking: !_cardNavigationRepeated,
      );
    } else if (forced) {
      value = game.aiDecision(
        cardPrefix: _cardPrefix,
        allowCardEdits: allowCardEdits,
        allowCardBacktracking: !_cardNavigationRepeated,
      );
    } else {
      if (_idleVersion != game.state.version) {
        _idleVersion = game.state.version;
        _idleIndex = 0;
        _idlePlayers = [
          for (final p in game.state.players)
            if (p.character.alive &&
                p != game.state.activePlayer &&
                (p.character.skills.any((s) => s.definition.anytime) ||
                    p.character.traits.any(
                      (t) => t.definition.active?.anytime ?? false,
                    )))
              p.id,
        ];
      }
      while (_idleIndex < _idlePlayers.length) {
        value = game.aiDecision(
          playerId: _idlePlayers[_idleIndex],
          allowCardEdits: allowCardEdits,
          allowCardBacktracking: !_cardNavigationRepeated,
        );
        if (value!.candidates.any(
          (c) => c.command != null || c.adapterAction != null,
        )) {
          break;
        }
        _idleIndex++;
        value = null;
      }
      value ??= game.aiDecision(
        cardPrefix: _cardPrefix,
        allowCardEdits: allowCardEdits,
        allowCardBacktracking: !_cardNavigationRepeated,
      );
    }
    timer.stop();
    decisionMicroseconds.add(timer.elapsedMicroseconds);
    if (value == null) return null;
    if (_stagingEdits > 0 &&
        _stagingEdits >= _stagingEditLimit(value.actorId) &&
        value.candidates.any(
          (c) => _stagingEditActions.contains(_choiceAction(c)),
        )) {
      final exits = value.candidates
          .where(
            (c) =>
                c.command is ChooseCommand &&
                const {'skip', 'confirmStaging'}.contains(_choiceAction(c)),
          )
          .toList();
      if (exits.isEmpty) {
        throw const AiCoverageError('stagingHasNoProgressCandidate');
      }
      value = AiDecision(
        decisionId: value.decisionId,
        gameVersion: value.gameVersion,
        actorId: value.actorId,
        phase: value.phase,
        observation: value.observation,
        candidates: exits,
      );
    }
    if (!forced &&
        value.phase == 'action' &&
        _cardPrefix.isEmpty &&
        _traitSelection == null) {
      final attacks = value.candidates
          .where((c) => c.command is AttackCommand)
          .toList();
      if (attacks.isNotEmpty) {
        final actor = game.state.activePlayer;
        if (game.state.round >= _nextProgressCheckRound) {
          _progressActors.addAll([
            for (final player in game.state.players)
              if (player.character.alive) player.id,
          ]);
          _nextProgressCheckRound = game.state.round + _maximumInactiveRounds;
        }
        if (_progressActors.contains(actor.id)) {
          value = AiDecision(
            decisionId: value.decisionId,
            gameVersion: value.gameVersion,
            actorId: value.actorId,
            phase: value.phase,
            observation: value.observation,
            candidates: attacks,
          );
        }
      }
    }
    if (_abilityDecision?['actorId'] == value.actorId) {
      value = AiDecision(
        decisionId: value.decisionId,
        gameVersion: value.gameVersion,
        actorId: value.actorId,
        phase: value.phase,
        observation: {
          ...value.observation,
          'private': {
            ...value.observation['private']! as Map,
            'abilityDecision': {
              ..._abilityDecision!,
              'stage': 'parameters',
              'commitWhenReady': true,
            },
          },
        },
        candidates: value.candidates,
      );
    }
    return _current = AiDecision.reidentified(
      value,
      '${value.decisionId}:$_epoch',
    );
  }

  void step(String decisionId, int candidateIndex) {
    final current = decision();
    if (current == null ||
        current.decisionId != decisionId ||
        current.gameVersion != game.state.version) {
      throw StateError('Stale or closed AI decision');
    }
    if (candidateIndex < 0 || candidateIndex >= current.candidates.length) {
      throw RangeError.index(candidateIndex, current.candidates);
    }
    final candidate = current.candidates[candidateIndex];
    if (_abilityDecision == null &&
        (candidate.command is UseSkillCommand ||
            candidate.command is ActivateTraitCommand ||
            candidate.adapterAction == 'beginCardSelection')) {
      _abilityDecision = {
        'id': current.decisionId,
        'actorId': current.actorId,
        'intent': candidate.toJson(),
      };
    }
    if (candidate.adapterAction != null) {
      _cardNavigationStates.add(_cardNavigationState(current));
      _cardEdits++;
      switch (candidate.adapterAction) {
        case 'beginCardSelection':
          _cardPrefix.clear();
          _traitSelection = ActivateTraitCommand(
            current.actorId,
            candidate.features['traitInstanceId']! as String,
            mode: candidate.features['mode']! as String,
          );
        case 'selectCard':
          _cardPrefix.add(candidate.features['cardInstanceId']! as String);
        case 'unselectCard':
          _cardPrefix.removeLast();
        case 'cancelCardSelection':
          _cardPrefix.clear();
          _traitSelection = null;
        default:
          throw StateError('Unknown adapter action');
      }
      // A deterministic policy sees the same prefix after undo/cancel and
      // repeats its previous choice. Once that happens, allow only forward
      // selection/commit until actual kernel progress resets the window.
      if (!_cardNavigationStates.add(_cardNavigationState(current))) {
        _cardNavigationRepeated = true;
      }
    } else if (candidate.command == null) {
      if (current.phase != 'opportunity') {
        throw StateError('Invalid idle yield');
      }
      _idleIndex++;
    } else {
      _submitCandidate(candidate, current.actorId, current.gameVersion);
    }
    _commitReadyAbility();
    decisionCount++;
    _epoch++;
    _current = null;
  }

  void _commitReadyAbility() {
    final selection = _traitSelection;
    if (selection != null) {
      final actor = game.state.players
          .singleWhere((p) => p.id == selection.playerId)
          .character;
      final base = actor.traits
          .singleWhere((t) => t.instanceId == selection.traitInstanceId)
          .definition
          .active!;
      final action = base.options.isEmpty
          ? base
          : base.options[selection.mode]!;
      if (_cardPrefix.length == action.discardCount) {
        _submitCandidate(
          AiCandidate(
            ActivateTraitCommand(
              selection.playerId,
              selection.traitInstanceId,
              cardInstanceIds: _cardPrefix,
              mode: selection.mode,
            ),
          ),
          selection.playerId,
          game.state.version,
        );
        _current = null;
      }
    }
    while (!game.state.finished) {
      final command = game.aiAbilityCommit();
      if (command == null) break;
      _submitCandidate(
        AiCandidate(command),
        command.playerId,
        game.state.version,
      );
      _current = null;
    }
    if (_traitSelection == null && !game.aiSelectingAbility) {
      _abilityDecision = null;
    }
  }

  void _submitCandidate(AiCandidate candidate, String actorId, int version) {
    final wasPreparing = game.state.preparation != null;
    final eventStart = game.state.events.length;
    final durability = {
      for (final player in game.state.players)
        player.id: (
          player.character.hp,
          player.character.shield,
          player.character.alive,
          player.character.defenseLife
              ? player.character.value(Stat.defense)
              : null,
        ),
    };
    final progressAttack =
        candidate.command is AttackCommand && _progressActors.contains(actorId);
    final stagingEdit =
        candidate.command is ChooseCommand &&
        _stagingEditActions.contains(_choiceAction(candidate));
    final stagingExit =
        candidate.command is ChooseCommand &&
        const {'skip', 'confirmStaging'}.contains(_choiceAction(candidate)) &&
        _stagingEdits >= _stagingEditLimit(actorId);
    _failedCommand = KernelRecoveryCodec.command(candidate.command!);
    game.submit(candidate.command!, expectedVersion: version);
    if (progressAttack) progressInterventions++;
    if (stagingExit) progressInterventions++;
    _stagingEdits = stagingEdit ? _stagingEdits + 1 : 0;
    // Payment of a normal action is progress even if its attack is later
    // blocked. Preparations, cancellations and MP-only healing are not.
    // Inspect only this command's new events, never the entire match log.
    for (var i = eventStart; i < game.state.events.length; i++) {
      final event = game.state.events[i];
      if (event.type == 'actionCommitted') {
        _nextProgressCheckRound = game.state.round + _maximumInactiveRounds;
        for (final player in game.state.players) {
          if (player.character.instanceId == event.data['actorId']) {
            _progressActors.remove(player.id);
          }
        }
      }
    }
    // Skills, delayed effects and defense-life damage also advance combat,
    // even when they do not spend a normal action. Healing alone cannot keep
    // resetting this deadline. Use only publicly visible durability changes.
    for (final player in game.state.players) {
      final before = durability[player.id]!;
      final actor = player.character;
      if (actor.hp < before.$1 ||
          actor.shield < before.$2 ||
          actor.alive != before.$3 ||
          (before.$4 != null && actor.value(Stat.defense) < before.$4!)) {
        _nextProgressCheckRound = game.state.round + _maximumInactiveRounds;
      }
      if (!actor.alive) _progressActors.remove(player.id);
    }
    if (candidate.command is! ConfirmAbilityCommand &&
        (wasPreparing || game.state.preparation != null)) {
      // Parameter collection is navigation, not progress. Preserve the card
      // edit budget until the ability actually commits.
      _cardEditVersion = game.state.version;
    }
    _committed.add(Map<String, dynamic>.from(_failedCommand!));
    _failedCommand = null;
    _cardPrefix.clear();
    _traitSelection = null;
    commandCount++;
    commandKinds.update(candidate.kind, (v) => v + 1, ifAbsent: () => 1);
  }

  Map<String, Object?> run(
    Map<String, AiPolicy> policies, {
    bool trace = false,
  }) {
    final timer = Stopwatch()..start();
    final actions = <Map<String, Object?>>[];
    try {
      while (!game.state.finished) {
        final d = decision();
        if (d == null) break;
        final policy = policies[d.actorId];
        if (policy == null) throw StateError('No policy for ${d.actorId}');
        final selected = policy.select(d);
        if (trace) {
          actions.add({
            'decisionId': d.decisionId,
            'actorId': d.actorId,
            'candidateIndex': selected.index,
            'score': selected.score,
            'reason': selected.reason,
            'candidate': d.candidates[selected.index].toJson(),
          });
        }
        step(d.decisionId, selected.index);
      }
    } catch (error, stack) {
      truncatedReason = 'technicalFailure';
      failure = error;
      failureStack = '$stack';
    }
    timer.stop();
    final terminated = game.state.finished && truncatedReason == null;
    return {
      'scenarioId': scenario.id,
      'terminated': terminated,
      'truncated': !terminated,
      'reason': truncatedReason,
      'outcome': terminated ? game.publicView()['outcome'] : null,
      'decisions': decisionCount,
      'kernelCommands': commandCount,
      'elapsedMicroseconds': timer.elapsedMicroseconds,
      'commandKinds': commandKinds,
      'progressInterventions': progressInterventions,
      if (failure != null) 'error': '$failure',
      if (trace) 'trace': actions,
    };
  }

  /// Evaluation-only facts. Never inserted into a model observation or reward.
  Map<String, Object?> evaluationMetrics(String learnerId) {
    final players = game.state.players;
    final learner = players.singleWhere((p) => p.id == learnerId);
    final deaths = <String, int>{};
    final deathRounds = <String, int>{};
    final mechanisms = <String, int>{};
    final mechanismLog = <Map<String, Object?>>[];
    for (final event in game.state.events) {
      if (event.type == 'characterDied') {
        deaths[event.data['instanceId']! as String] = event.sequence;
        deathRounds[event.data['instanceId']! as String] = event.round;
      }
      if (const {
        'traitTriggered',
        'skillTriggered',
        'attackDiceGrowth',
        'continuationFailed',
        'continuationExpired',
        'scheduledEffectResolved',
      }.contains(event.type)) {
        final key =
            '${event.type}:${event.data['traitId'] ?? event.data['definitionId'] ?? ''}';
        mechanisms.update(key, (v) => v + 1, ifAbsent: () => 1);
        mechanismLog.add({
          'type': event.type,
          'round': event.round,
          'turn': event.turn,
          'data': event.data,
        });
      }
    }
    final winner = game.state.outcome?.winnerPlayerId;
    final death = deaths[learner.character.instanceId];
    return {
      'rounds': game.state.round,
      'aliveAtEnd': learner.character.alive,
      'survivalRounds': learner.character.alive
          ? game.state.round
          : deathRounds[learner.character.instanceId],
      'rank': winner == learnerId
          ? 1
          : !learner.character.alive && death != null
          ? 1 +
                players
                    .where(
                      (p) =>
                          p.id != learnerId &&
                          (p.character.alive ||
                              (deaths[p.character.instanceId] ?? -1) > death),
                    )
                    .length
          : null,
      'mechanismCounts': mechanisms,
      'mechanismLog': mechanismLog,
      'commandKinds': commandKinds,
      'progressInterventions': progressInterventions,
    };
  }

  Map<String, Object?> failureCase() {
    // A faulty effect may throw after mutating state but before submit records
    // its input. Preserve the last committed node, plus the failing command.
    var consistent = game;
    if (failure != null) {
      consistent = GameKernel.restore(
        scenario.catalog,
        jsonDecode(jsonEncode(_baseKernel)) as Map<String, dynamic>,
      );
      for (final command in _committed) {
        consistent.submit(KernelRecoveryCodec.readCommand(command));
      }
    }
    final saved = consistent.recoveryCheckpoint();
    return {
      'caseVersion': 1,
      'scenario': scenario.definition,
      'reason': truncatedReason,
      'error': '$failure',
      'stack': failureStack,
      'kernel': saved,
      'arena': {...checkpoint(), 'kernel': saved, 'truncatedReason': null},
      if (_failedCommand != null) 'failedCommand': _failedCommand,
      if (_current != null) 'decision': _current!.toJson(),
      'reproduction': 'Restore with frozen content and this kernel checkpoint.',
    };
  }

  Map<String, Object?> checkpoint() =>
      jsonDecode(
            jsonEncode({
              'arenaVersion': 1,
              'kernel': game.recoveryCheckpoint(),
              'baseKernel': _baseKernel,
              'committedCommands': _committed,
              'maximumDecisions': maximumDecisions,
              'decisionCount': decisionCount,
              'commandCount': commandCount,
              'epoch': _epoch,
              'idleVersion': _idleVersion,
              'idleIndex': _idleIndex,
              'idlePlayers': _idlePlayers,
              'cardPrefix': _cardPrefix,
              if (_traitSelection != null)
                'traitSelection': KernelRecoveryCodec.command(_traitSelection!),
              'cardEditVersion': _cardEditVersion,
              'cardEdits': _cardEdits,
              'cardNavigationStates': _cardNavigationStates.toList()..sort(),
              'cardNavigationRepeated': _cardNavigationRepeated,
              if (_abilityDecision != null) 'abilityDecision': _abilityDecision,
              'stagingEdits': _stagingEdits,
              'nextProgressCheckRound': _nextProgressCheckRound,
              'progressActors': _progressActors.toList()..sort(),
              'progressInterventions': progressInterventions,
              'commandKinds': commandKinds,
              'truncatedReason': truncatedReason,
            }),
          )
          as Map<String, Object?>;
}
