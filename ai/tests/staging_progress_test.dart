import 'dart:convert';
import 'dart:io';

import 'package:sns_kernel/sns_kernel.dart';
import 'package:sns_server/development/ai/arena.dart';
import 'package:sns_server/development/ai/learner_session.dart';
import 'package:sns_server/development/ai/policies.dart';
import 'package:sns_server/development/ai/scenario.dart';
import 'package:test/test.dart';

const edits = {
  'stageHandCard',
  'keepHandCard',
  'returnStagedCard',
  'keepStagedCard',
};

void main() {
  for (final exit in ['skip', 'confirmStaging']) {
    test('Mina repeated hand edits exit via $exit and survive restore', () {
      final arena = createArena();
      final actor = arena.game.state.players.first.character;
      final originalHand = actor.hand.map((c) => c.instanceId).toList();
      // An odd prefix leaves a nonempty draft when the even budget expires.
      choose(arena, 'stageHandCard');
      for (var i = 0; i < 6; i++) {
        toggle(arena);
      }
      final restored = AiArena.restore(
        arena.scenario,
        jsonMap(arena.checkpoint()),
      );
      expect(restored.decision()!.toJson(), arena.decision()!.toJson());
      for (final current in [arena, restored]) {
        // Keep one card selected and repeatedly toggle a different card.
        final first =
            current.game.state.players.first.character.hand.first.instanceId;
        for (var i = 0; i < 100 && hasEdits(current); i++) {
          final d = current.decision()!;
          final index = d.candidates.indexWhere((c) {
            final o = option(c);
            return edits.contains(o['action']) && o['instanceId'] != first;
          });
          expect(index, isNonNegative);
          current.step(d.decisionId, index);
        }
        expect(hasEdits(current), isFalse);
        expect(current.truncatedReason, isNull);
        expect(current.game.state.round, 1);
        expect(
          current.game.state.players.first.character.hand.map(
            (c) => c.instanceId,
          ),
          originalHand,
        );
        expect(current.game.state.cardCustody.staging, isEmpty);
        // The production choice remains editable. The AI only masks edits.
        expect(
          current.game.aiDecision()!.candidates.any(
            (c) => edits.contains(option(c)['action']),
          ),
          isTrue,
        );
        final saved = current.checkpoint();
        current.decision();
        expect(current.checkpoint(), saved);
        final exhausted = AiArena.restore(current.scenario, jsonMap(saved));
        expect(exhausted.decision()!.toJson(), current.decision()!.toJson());
        choose(current, exit);
        choose(exhausted, exit);
        expect(current.checkpoint(), exhausted.checkpoint());
        expect(current.progressInterventions, 1);
        expect(current.checkpoint()['stagingEdits'], 0);
        expect(current.game.state.cardCustody.staging.isEmpty, exit == 'skip');
      }
      expect(restored.checkpoint(), arena.checkpoint());
    });
  }

  test(
    'empty draft has a skip exit; next reserve window gets a fresh budget',
    () {
      final arena = createArena();
      for (var i = 0; i < 100 && hasEdits(arena); i++) {
        toggle(arena);
      }
      expect(hasEdits(arena), isFalse);
      expect(arena.decision()!.candidates.map((c) => option(c)['action']), [
        'skip',
      ]);
      choose(arena, 'skip');
      endTurn(arena);
      endTurn(arena);
      expect(arena.game.state.round, 2);
      expect(hasEdits(arena), isTrue);
      expect(arena.checkpoint()['stagingEdits'], 0);
    },
  );

  test('return/keep reserve edits are bounded too', () {
    final arena = createArena();
    choose(arena, 'stageHandCard');
    choose(arena, 'confirmStaging');
    endTurn(arena);
    endTurn(arena);
    for (var i = 0; i < 100 && hasEdits(arena); i++) {
      choose(arena, i.isEven ? 'returnStagedCard' : 'keepStagedCard');
    }
    expect(hasEdits(arena), isFalse);
    choose(arena, 'skip');
    expect(arena.game.state.cardCustody.staging, hasLength(1));
    expect(arena.progressInterventions, 1);
  });

  test('legacy checkpoint without reserve counter remains readable', () {
    final arena = createArena();
    final saved = jsonMap(arena.checkpoint())..remove('stagingEdits');
    expect(
      AiArena.restore(arena.scenario, saved).decision()!.toJson(),
      arena.decision()!.toJson(),
    );
  });

  test('fixed opponent advance escapes deterministic reserve toggling', () {
    final session = AiLearnerSession(createArena(), 'b');
    session.opponents['a'] = ToggleReservePolicy();
    session.advance(maximumDecisions: 64);
    expect(session.arena.truncatedReason, isNull);
    expect(session.arena.decision()!.actorId, 'b');
    expect(session.opponentDecisions, lessThan(64));
    expect(session.arena.progressInterventions, 1);
  });
}

final class ToggleReservePolicy implements AiPolicy {
  @override
  String get id => 'toggle-reserve-regression';
  @override
  Map<String, Object?> checkpoint() => {};
  @override
  AiSelection select(AiDecision decision) {
    for (final matches in <bool Function(AiCandidate)>[
      (c) => edits.contains(option(c)['action']),
      (c) => option(c)['action'] == 'skip',
      (c) => c.kind == 'endTurn',
    ]) {
      final index = decision.candidates.indexWhere(matches);
      if (index >= 0) return AiSelection(index, 0, 'toggle reserve');
    }
    throw StateError('Missing reserve regression candidate');
  }
}

Map<String, dynamic> jsonMap(Object? value) =>
    jsonDecode(jsonEncode(value)) as Map<String, dynamic>;
Map<String, Object?> option(AiCandidate c) =>
    Map<String, Object?>.from(c.features['option'] as Map? ?? {});
bool hasEdits(AiArena arena) => arena.decision()!.candidates.any(
  (c) => edits.contains(option(c)['action']),
);
void choose(AiArena arena, String action) {
  final d = arena.decision()!;
  final index = d.candidates.indexWhere((c) => option(c)['action'] == action);
  expect(index, isNonNegative, reason: 'Missing $action');
  arena.step(d.decisionId, index);
}

void toggle(AiArena arena) {
  final d = arena.decision()!;
  final index = d.candidates.indexWhere(
    (c) => edits.contains(option(c)['action']),
  );
  arena.step(d.decisionId, index);
}

void endTurn(AiArena arena) {
  final d = arena.decision()!;
  final index = d.candidates.indexWhere((c) => c.kind == 'endTurn');
  expect(index, isNonNegative);
  arena.step(d.decisionId, index);
}

AiArena createArena() {
  final content = jsonMap(
    jsonDecode(File('content/content_items.json').readAsStringSync()),
  );
  return AiArena(
    AiScenario.parse({
      'scenarioVersion': 1,
      'id': 'mina-staging-loop',
      'players': [
        {'id': 'a', 'teamId': 'a', 'characterId': 'character_mina'},
        {'id': 'b', 'teamId': 'b', 'characterId': 'character_clouddamp'},
      ],
      'deck': 'default',
      'rules': {'openingCards': 3, 'openingSkills': 0, 'cardsPerTurn': 0},
    }, content),
    maximumDecisions: 200,
  );
}
