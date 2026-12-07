import 'package:sns_kernel/sns_kernel.dart';
import 'package:test/test.dart';

GameKernel _game() {
  final catalog = ContentCatalog(
    version: 'ai-rules37-compatibility',
    templates: const [
      TemplateDefinition(id: 'base', hp: 1000, attack: 10, defense: 0),
    ],
    races: const [
      RaceDefinition(id: 'base', initialMp: 5, maxMp: 5, regenMp: 0),
    ],
    characters: [
      CharacterDefinition(
        id: 'actor',
        templateId: 'base',
        raceId: 'base',
        traits: ['discard-trait'],
      ),
      CharacterDefinition(id: 'target', templateId: 'base', raceId: 'base'),
    ],
    traits: [
      TraitDefinition(
        id: 'discard-trait',
        active: const TraitAction(
          discardCount: 1,
          maxUsesPerRound: 1,
          effects: [HealEffect(20)],
        ),
      ),
    ],
    cards: [
      CardDefinition(id: 'discardable'),
      CardDefinition(id: 'pawn', discardable: false),
    ],
  );
  final game = GameKernel(
    catalog,
    GameSetup(
      gameId: 'ai-rules37-compatibility',
      players: const [
        PlayerSetup(id: 'a', characterId: 'actor', teamId: 'a'),
        PlayerSetup(id: 'b', characterId: 'target', teamId: 'b'),
      ],
      deck: ['discardable', for (var i = 0; i < 8; i++) 'pawn'],
      skillPool: const [],
      rules: const GameRules(
        openingCards: 0,
        openingSkills: 0,
        cardsPerTurn: 0,
      ),
    ),
    scenario: ScenarioSetup({
      'a': {
        'hp': 900,
        'hand': ['discardable', for (var i = 0; i < 8; i++) 'pawn'],
      },
    }),
  )..start();
  final actor = game.state.players.first.character;
  actor.hand.first.restrictions.add(
    ContentRestriction(
      'use-only',
      actor.instanceId,
      operations: {CardOperation.use},
    ),
  );
  return game;
}

void main() {
  test('AI trait selection follows discard permission rather than use', () {
    final game = _game();
    final actor = game.state.players.first.character;
    final card = actor.hand.first;
    expect(card.canUse, isFalse);
    expect(card.canDiscard, isTrue);
    final decision = game.aiDecision()!;
    expect(
      decision.candidates.any((c) => c.adapterAction == 'beginCardSelection'),
      isTrue,
    );
    final trait = ActivateTraitCommand('a', actor.traits.single.instanceId);
    final selection = game.aiDecision(traitSelection: trait)!;
    expect(
      selection.candidates
          .where((c) => c.adapterAction == 'selectCard')
          .map((c) => c.features['cardInstanceId']),
      [card.instanceId],
    );
    final ready = game.aiDecision(
      traitSelection: trait,
      cardPrefix: [card.instanceId],
      allowCardBacktracking: false,
    )!;
    expect(ready.candidates.any((c) => c.adapterAction != null), isFalse);
    game.submit(
      ready.candidates
          .singleWhere((c) => c.command is ActivateTraitCommand)
          .command!,
    );
    expect(actor.hand, hasLength(8));
    expect(actor.hand.every((c) => c.definition.id == 'pawn'), isTrue);
    expect(actor.hp, 920);
  });

  test('AI end-turn discard preserves cards that cannot be discarded', () {
    final game = _game();
    final actor = game.state.players.first.character;
    final card = actor.hand.first;
    game.submit(const EndTurnCommand('a'));
    expect(game.state.phase, GamePhase.discard);
    final decision = game.aiDecision()!;
    expect(
      decision.candidates
          .where((c) => c.adapterAction == 'selectCard')
          .map((c) => c.features['cardInstanceId']),
      [card.instanceId],
    );
    final ready = game.aiDecision(cardPrefix: [card.instanceId])!;
    game.submit(
      ready.candidates.singleWhere((c) => c.command is DiscardCommand).command!,
    );
    expect(actor.hand, hasLength(8));
    expect(actor.hand.every((c) => c.definition.id == 'pawn'), isTrue);
  });

  test('AI observation and decision schemas remain available on rules 37', () {
    final game = _game();
    expect(game.recoveryCheckpoint()['interactionRulesVersion'], 37);
    final decision = game.aiDecision()!;
    final encoded = decision.toJson();
    expect(encoded['actionSchema'], 2);
    expect(encoded['candidateFeatureSchema'], 3);
    expect(decision.observation['public'], contains('ownedTraits'));
    expect(decision.observation['private'], contains('aiMemory'));
    expect(game.publicView(), contains('statistics'));
    expect(
      game.publicView(includeStatistics: false),
      isNot(contains('statistics')),
    );
  });
}
