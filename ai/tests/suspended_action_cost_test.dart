import 'dart:convert';

import 'package:sns_kernel/sns_kernel.dart';
import 'package:test/test.dart';

void main() {
  for (final cards in [true, false]) {
    final kind = cards ? 'cards' : 'normal attack';
    test('$kind reserves its cost in UI, AI and command validation', () {
      final game = _game();
      _startAction(game, cards: cards);
      expect(game.state.pending!.kind, PendingKind.dice);
      game.submit(PassCommand('b', game.state.pending!.windowId));
      expect(_option(game, 'paid')['enabled'], isFalse);
      expect(_option(game, 'paid')['disabledReason'], 'insufficientMp');
      expect(_option(game, 'free')['enabled'], isTrue);
      final before = _json(game.recoveryCheckpoint());
      final command = _response(game, 'paid');
      expect(game.aiCommandProblem(command), isNotNull);
      expect(
        game
            .aiDecision(playerId: 'a')!
            .candidates
            .any(
              (c) => c.features['definitionId'] == 'paid',
            ),
        isFalse,
      );
      expect(() => game.submit(command), throwsStateError);
      expect(
        () => game.submit(
          BeginResponseCommand(
            'a',
            game.state.pending!.windowId,
            'skill:${_skill(game, 'a', 'paid').instanceId}',
          ),
        ),
        throwsStateError,
      );
      expect(game.recoveryCheckpoint(), before);
      _passAll(game);
      expect(_actor(game).mp, 1);
      expect(_actor(game).actionsRemaining, 0);
      _expectRecoverable(game);
    });

    test('$kind permits exactly enough MP and survives suspended recovery', () {
      final game = _game(mp: 4);
      _startAction(game, cards: cards);
      final saved = _json(game.recoveryCheckpoint());
      final restored = GameKernel.restore(game.catalog, saved);
      expect(restored.recoveryCheckpoint(), saved);
      for (final current in [game, restored]) {
        expect(_option(current, 'paid')['enabled'], isTrue);
        current.submit(_response(current, 'paid'));
        _passAll(current);
        expect(_actor(current).mp, 0);
        expect(_actor(current).actionsRemaining, 0);
        expect(_actor(current).hand, cards ? isEmpty : hasLength(1));
        _expectRecoverable(current);
      }
      expect(restored.recoveryCheckpoint(), game.recoveryCheckpoint());
    });
  }

  test('reservation is reconstructed while an unaffordable response waits', () {
    final game = _game();
    _startAction(game);
    final restored = GameKernel.restore(
      game.catalog,
      _json(game.recoveryCheckpoint()),
    );
    expect(_option(restored, 'paid')['enabled'], isFalse);
    expect(
      () => restored.submit(_response(restored, 'paid')),
      throwsStateError,
    );
    _passAll(restored);
    expect(_actor(restored).mp, 1);
    _expectRecoverable(restored);
  });

  test('rules 37 revalidates zero-cost actions after a borrowing response', () {
    final game = _game(mp: 1, cardCost: 0);
    _startAction(game);
    // Rules 37 reserves only positive costs. The response may borrow MP,
    // but resuming the uncommitted card action must still pass validation.
    expect(_option(game, 'paid')['enabled'], isTrue);
    game.submit(_response(game, 'paid'));
    _passAll(game);
    expect(_actor(game).mp, -1);
    expect(_actor(game).actionsRemaining, 1);
    expect(_actor(game).hand, hasLength(1));
    expect(
      game.state.events.where(
        (e) =>
            e.type == 'actionCancelled' &&
            e.data['reason'] == 'actionUnavailable',
      ),
      hasLength(1),
    );
    _expectRecoverable(game);
  });

  test('zero-cost cards allow a response that spends the entire balance', () {
    final game = _game(mp: 2, cardCost: 0);
    _startAction(game);
    expect(_option(game, 'paid')['enabled'], isTrue);
    game.submit(_response(game, 'paid'));
    _passAll(game);
    expect(_actor(game).mp, 0);
    expect(_actor(game).hand, isEmpty);
  });

  test("another responder does not reserve the acting player's MP", () {
    final game = _game();
    _startAction(game);
    expect(_option(game, 'other', playerId: 'b')['enabled'], isTrue);
    game.submit(_response(game, 'other', playerId: 'b'));
    _passAll(game);
    expect(_actor(game).mp, 1);
    expect(_actor(game, 'b').mp, 1);
    _expectRecoverable(game);
  });

  test('paid attack dice do not retain the pre-action reservation', () {
    final game = _game(attackCard: true);
    _startAction(game);
    final gate = game.state.pending!.windowId;
    while (game.state.pending?.windowId == gate) {
      final pending = game.state.pending!;
      game.submit(PassCommand(pending.waitingPlayerIds.first, gate));
    }
    expect(_actor(game).mp, 1);
    expect(game.state.pending!.kind, PendingKind.attack);
    // Attack-roll responses may use the aura's -2 floor after payment.
    expect(_option(game, 'paid')['enabled'], isTrue);
    game.submit(_response(game, 'paid'));
    _passAll(game);
    expect(_actor(game).mp, -1);
    _expectRecoverable(game);
  });

  test('failed mental checks release the unpaid action reservation', () {
    final game = _game();
    _startAction(game);
    game.submit(_response(game, 'free', diceResult: 3));
    _passAll(game);
    expect(_actor(game).mp, 2);
    expect(_actor(game).hand, hasLength(1));
    game
      ..submit(const EndTurnCommand('a'))
      ..submit(AttackCommand('b', _actor(game).instanceId));
    expect(game.state.pending!.kind, PendingKind.attack);
    expect(_option(game, 'paid')['enabled'], isTrue);
    game.submit(_response(game, 'paid'));
    _passAll(game);
    expect(_actor(game).mp, 0);
    _expectRecoverable(game);
  });

  for (final version in [38, 39, 40]) {
    test('rules 37 rejects abandoned local rules version $version', () {
      final game = _game();
      final saved = _json(game.recoveryCheckpoint());
      expect(saved['interactionRulesVersion'], 37);
      saved['interactionRulesVersion'] = version;
      expect(
        () => GameKernel.restore(game.catalog, saved),
        throwsA(
          isA<StateError>().having(
            (e) => e.message,
            'message',
            'Unsupported interaction rules',
          ),
        ),
      );
    });
  }
}

GameKernel _game({
  int mp = 3,
  int cardCost = 2,
  bool attackCard = false,
}) {
  final catalog = ContentCatalog(
    version: 'suspended-cost-test',
    templates: [
      const TemplateDefinition(id: 'base', hp: 1000, attack: 10, defense: 0),
    ],
    races: [
      const RaceDefinition(id: 'base', initialMp: 3, maxMp: 5, regenMp: 0),
    ],
    characters: [
      CharacterDefinition(
        id: 'actor',
        templateId: 'base',
        raceId: 'base',
        skills: ['paid', 'free'],
      ),
      CharacterDefinition(
        id: 'target',
        templateId: 'base',
        raceId: 'base',
        traits: ['mental'],
        skills: ['other'],
      ),
    ],
    traits: [
      TraitDefinition(
        id: 'mental',
        mechanisms: MechanismBindings([const NegativeMpAura()]),
      ),
    ],
    cards: [
      CardDefinition(
        id: 'card',
        mpCost: cardCost,
        attacks: attackCard,
        effects: attackCard
            ? const []
            : const [DamageEffect(10, kind: DamageKind.magical)],
      ),
    ],
    skills: [
      for (final id in ['paid', 'free', 'other'])
        SkillDefinition(
          id: id,
          timing: SkillTiming.diceResponse,
          allowOwnDiceResponse: true,
          mpCost: id == 'free' ? 0 : 2,
          cooldown: 1,
          maxTargets: 0,
          effects: const [SetDiceResult()],
        ),
    ],
  );
  final initial = GameKernel(
    catalog,
    GameSetup(
      gameId: 'suspended-cost',
      seed: 5,
      players: const [
        PlayerSetup(id: 'a', characterId: 'actor', teamId: 'a'),
        PlayerSetup(id: 'b', characterId: 'target', teamId: 'b'),
      ],
      deck: const ['card'],
      skillPool: const [],
      rules: const GameRules(
        openingCards: 0,
        openingSkills: 0,
        cardsPerTurn: 0,
        normalAttackCost: 2,
        shuffleDeck: false,
      ),
    ),
    scenario: ScenarioSetup({
      'a': {
        'mp': mp,
        'hand': ['card'],
      },
    }),
  );
  return initial..start();
}

CharacterInstance _actor(GameKernel game, [String id = 'a']) =>
    game.state.players.singleWhere((p) => p.id == id).character;
SkillInstance _skill(GameKernel game, String player, String id) =>
    _actor(game, player).skills.singleWhere((s) => s.definition.id == id);

void _startAction(GameKernel game, {bool cards = true}) => game.submit(
  cards
      ? PlayCardsCommand('a', [
          _actor(game).hand.single.instanceId,
        ], targetId: _actor(game, 'b').instanceId)
      : AttackCommand('a', _actor(game, 'b').instanceId),
);

UseSkillCommand _response(
  GameKernel game,
  String skill, {
  String playerId = 'a',
  int diceResult = 1,
}) => UseSkillCommand(
  playerId,
  _skill(game, playerId, skill).instanceId,
  diceResult: diceResult,
  pendingActionId: game.state.pending!.windowId,
);

Map<String, Object?> _option(
  GameKernel game,
  String skill, {
  String playerId = 'a',
}) =>
    ((game.privateView(playerId)['responseWindow']!
                as Map<String, Object?>)['options']!
            as List)
        .cast<Map<String, Object?>>()
        .singleWhere((o) => o['definitionId'] == skill);

void _passAll(GameKernel game) {
  for (var i = 0; game.state.pending != null; i++) {
    expect(i, lessThan(30));
    final pending = game.state.pending!;
    game.submit(PassCommand(pending.waitingPlayerIds.first, pending.windowId));
  }
}

Map<String, dynamic> _json(Object? value) =>
    jsonDecode(jsonEncode(value)) as Map<String, dynamic>;
void _expectRecoverable(GameKernel game) {
  final saved = _json(game.recoveryCheckpoint());
  expect(GameKernel.restore(game.catalog, saved).recoveryCheckpoint(), saved);
}
