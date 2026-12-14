import 'dart:convert';
import 'dart:io';

import 'package:sns_kernel/sns_kernel.dart';
import 'package:sns_server/development/ai/ai.dart';
import 'package:sns_server/development/ai/io.dart';
import 'package:sns_server/development/ai/rating_feedback.dart';

/// Persistent development protocol; stdout contains JSONL only.
Future<void> main(List<String> arguments) async {
  String option(String key, String fallback) {
    final i = arguments.indexOf('--$key');
    return i >= 0 && i + 1 < arguments.length ? arguments[i + 1] : fallback;
  }

  try {
    final scenarios = loadAiScenarios(
      option('scenario-set', 'ai/scenarios/full-match'),
      option('content', 'content/content_items.json'),
    );
    AiArena? arena;
    AiLearnerSession? session;
    String? selfPlayLearner;
    final fixedSeats = <String, AiPolicy>{};
    var selfPlayRating = false;
    var centralTraining = false;
    var serializationMicroseconds = 0;
    var dispatchMicroseconds = 0;
    await for (final line
        in stdin.transform(utf8.decoder).transform(const LineSplitter())) {
      if (line.trim().isEmpty) continue;
      Object? requestId;
      try {
        final request = jsonDecode(line) as Map<String, dynamic>;
        requestId = request['requestId'];
        final capacity = request['capacity'] as int? ?? 64;
        final offset = request['offset'] as int? ?? 0;
        final advanceBudget = request['advanceBudget'] as int?;
        if (advanceBudget != null &&
            (advanceBudget < 1 || advanceBudget > 4096)) {
          throw RangeError('Invalid automatic advance budget');
        }
        // Budgeted callers already drain `advancing` frames. Bound their work
        // by time as well as decision count, well below Python's 30s timeout.
        final advanceDuration = advanceBudget == null
            ? null
            : const Duration(milliseconds: 250);
        if (capacity < 1 || capacity > 4096 || offset < 0) {
          throw RangeError('Invalid candidate page');
        }
        final dispatch = Stopwatch()..start();
        Map<String, Object?> response;
        switch (request['method']) {
          case 'selfPlayReset':
            final scenario = scenarios.singleWhere(
              (s) => s.id == request['scenarioId'],
            );
            arena = AiArena(
              scenario,
              seed: request['seed'] as int? ?? 1,
              maximumDecisions: request['maximumDecisions'] as int? ?? 10000,
            );
            session = null;
            selfPlayLearner = request['learnerId']! as String;
            fixedSeats.clear();
            final players = arena.game.state.players;
            final learner = players.singleWhere((p) => p.id == selfPlayLearner);
            final roles = request['rolePolicies'] as Map<String, dynamic>?;
            final seats = request['seatPolicies'] as Map<String, dynamic>?;
            if (seats != null &&
                (roles != null || seats.length != players.length - 1)) {
              throw const FormatException('Invalid seat policy assignment');
            }
            if (roles != null || seats != null) {
              for (final player in players.where((p) => p != learner)) {
                final role = player.teamId == learner.teamId
                    ? 'teammate'
                    : 'opponent';
                final policySeed = request['policySeed']! as int;
                final seed = seats == null
                    ? policySeed +
                          player.id.codeUnits.fold<int>(0, (a, b) => a + b)
                    : player.id.codeUnits.fold<int>(
                        policySeed,
                        (a, b) => (a * 16777619 ^ b) & 0x7fffffff,
                      );
                final kind = seats == null ? roles![role] : seats[player.id];
                if (kind == 'shared' && role == 'teammate') continue;
                if (kind == 'snapshot') continue;
                fixedSeats[player.id] = switch (kind) {
                  'rules' => AiRulePolicy(seed),
                  'random' => AiRandomPolicy(seed),
                  _ => throw const FormatException('Unknown fixed seat policy'),
                };
              }
            }
            selfPlayRating = request['ratingFeedback'] as bool? ?? false;
            centralTraining = request['centralTraining'] as bool? ?? false;
            response = _selfPlayState(
              arena,
              selfPlayLearner,
              rating: selfPlayRating,
              centralTraining: centralTraining,
              capacity: capacity,
            );
          case 'selfPlayFixedStep':
          case 'selfPlayStep':
            if (arena == null || selfPlayLearner == null) {
              throw StateError('Call selfPlayReset first');
            }
            try {
              final id = request['decisionId']! as String;
              if (request['method'] == 'selfPlayFixedStep') {
                final d = arena.decision()!;
                if (d.decisionId != id || !fixedSeats.containsKey(d.actorId)) {
                  throw StateError('Invalid fixed seat decision');
                }
                arena.step(id, fixedSeats[d.actorId]!.select(d).index);
              } else {
                arena.step(id, request['candidateIndex']! as int);
              }
            } catch (error, stack) {
              arena
                ..truncatedReason = 'technicalFailure'
                ..failure = error
                ..failureStack = '$stack';
            }
            response = _selfPlayState(
              arena,
              selfPlayLearner,
              rating: selfPlayRating,
              centralTraining: centralTraining,
              capacity: capacity,
            );
          case 'selfPlayDecision':
            if (arena == null || selfPlayLearner == null) {
              throw StateError('Call selfPlayReset first');
            }
            response = _selfPlayState(
              arena,
              selfPlayLearner,
              rating: selfPlayRating,
              offset: offset,
              capacity: capacity,
            );
          case 'listScenarios':
            response = {'scenarios': scenarios.map((s) => s.id).toList()};
          case 'reset':
            selfPlayLearner = null;
            final scenario = scenarios.singleWhere(
              (s) => s.id == request['scenarioId'],
            );
            arena = AiArena(
              scenario,
              seed: request['seed'] as int? ?? 1,
              maximumDecisions: request['maximumDecisions'] as int? ?? 10000,
            );
            session = request['learnerId'] is String
                ? AiLearnerSession(
                    arena,
                    request['learnerId']! as String,
                    opponent: request['opponent'] as String? ?? 'rules',
                    policySeed: request['policySeed'] as int? ?? 1,
                    ratingFeedback: request['ratingFeedback'] as bool? ?? false,
                  )
                : null;
            session?.advance(
              maximumDecisions: advanceBudget,
              maximumDuration: advanceDuration,
            );
            response =
                session?.frame(capacity: capacity) ??
                _state(arena, capacity: capacity);
          case 'step':
            if (arena == null) throw StateError('Call reset first');
            if (session != null) {
              session.step(
                request['decisionId']! as String,
                request['candidateIndex']! as int,
                maximumOpponentDecisions: advanceBudget,
                maximumOpponentDuration: advanceDuration,
              );
            } else {
              arena.step(
                request['decisionId']! as String,
                request['candidateIndex']! as int,
              );
            }
            response =
                session?.frame(capacity: capacity) ??
                _state(arena, capacity: capacity);
          case 'advance':
            if (session == null) {
              throw StateError('Call reset with a learner first');
            }
            session.advance(
              maximumDecisions: advanceBudget,
              maximumDuration: advanceDuration,
            );
            response = session.frame(capacity: capacity);
          case 'decision':
            if (arena == null) throw StateError('Call reset first');
            response =
                session?.frame(offset: offset, capacity: capacity) ??
                _state(arena, offset: offset, capacity: capacity);
          case 'checkpoint':
            if (arena == null) throw StateError('Call reset first');
            response = {
              'scenarioId': arena.scenario.id,
              'checkpoint': arena.checkpoint(),
              if (session != null) 'session': session.checkpoint(),
            };
          case 'restore':
            selfPlayLearner = null;
            final scenario = scenarios.singleWhere(
              (s) => s.id == request['scenarioId'],
            );
            arena = AiArena.restore(
              scenario,
              Map<String, dynamic>.from(request['checkpoint'] as Map),
            );
            session = request['session'] is Map
                ? AiLearnerSession.restore(
                    arena,
                    Map<String, dynamic>.from(request['session'] as Map),
                  )
                : null;
            response =
                session?.frame(offset: offset, capacity: capacity) ??
                _state(arena, offset: offset, capacity: capacity);
          case 'failureCase':
            if (arena == null) throw StateError('Call reset first');
            response = arena.failureCase();
          case 'evaluationMetrics':
            if (arena == null) throw StateError('Reset an arena first');
            response = arena.evaluationMetrics(request['learnerId']! as String);
          case 'metrics':
            response = {
              'currentRss': ProcessInfo.currentRss,
              'maxRss': ProcessInfo.maxRss,
              'dartVersion': Platform.version,
              if (arena != null)
                'candidateGenerationMicroseconds': arena.decisionMicroseconds,
              'serializationMicroseconds': serializationMicroseconds,
              'dispatchMicroseconds': dispatchMicroseconds,
            };
          default:
            throw const FormatException('Unknown method');
        }
        dispatchMicroseconds += dispatch.elapsedMicroseconds;
        final encoding = Stopwatch()..start();
        final output = jsonEncode({
          'requestId': requestId,
          'ok': true,
          'backendPid': pid,
          ...response,
        });
        serializationMicroseconds += encoding.elapsedMicroseconds;
        stdout.writeln(output);
      } catch (error) {
        stdout.writeln(
          jsonEncode({'requestId': requestId, 'ok': false, 'error': '$error'}),
        );
      }
    }
  } catch (error, stack) {
    stderr.writeln('$error\n$stack');
    exitCode = 1;
  }
}

/// Each policy receives only the current actor's normal player-visible view.
/// Rating and outcome are always attributed to the training seat.
Map<String, Object?> _selfPlayState(
  AiArena arena,
  String learnerId, {
  required bool rating,
  bool centralTraining = false,
  int offset = 0,
  int capacity = 64,
}) {
  final d = arena.decision();
  final players = arena.game.state.players;
  final team = players.singleWhere((p) => p.id == learnerId).teamId;
  final teamTurn = d == null ||
      players.singleWhere((p) => p.id == d.actorId).teamId == team;
  final terminated = arena.game.state.finished && arena.truncatedReason == null;
  final decision = d?.toJson(offset: offset, capacity: capacity);
  decision?.remove('observation');
  return {
    'terminated': terminated,
    'truncated': arena.truncatedReason != null,
    'reason': arena.truncatedReason,
    'outcome': terminated
        ? arena.game.publicView(includeStatistics: false)['outcome']
        : null,
    'learnerId': learnerId,
    'learnerTeamId': team,
    'learnerObservation': d?.observation ?? arena.game.aiObservation(learnerId),
    'decision': decision,
    // Privileged data stays outside the actor observation, including on
    // paginated decisions. Frozen opponents never receive this field.
    if (centralTraining && teamTurn)
      'criticHands': {
        for (final player in players)
          player.id: [
            for (final card in player.character.hand) card.definition.id,
          ],
      },
    if (rating && teamTurn)
      'trainingFeedback': aiRatingFeedback(arena.game, learnerId),
    'metrics': {
      'kernelCommands': arena.commandCount,
      'decisions': arena.decisionCount,
      if (terminated || arena.truncatedReason != null)
        'evaluation': arena.evaluationMetrics(learnerId),
    },
  };
}

Map<String, Object?> _state(
  AiArena arena, {
  int offset = 0,
  int capacity = 64,
}) {
  final decision = arena.decision();
  return {
    'terminated': arena.game.state.finished,
    'truncated': arena.truncatedReason != null,
    'reason': arena.truncatedReason,
    'outcome': arena.game.publicView(includeStatistics: false)['outcome'],
    'decision': decision?.toJson(offset: offset, capacity: capacity),
  };
}
