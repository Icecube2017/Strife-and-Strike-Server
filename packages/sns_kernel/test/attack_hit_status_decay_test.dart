import 'package:sns_kernel/sns_kernel.dart';
import 'package:test/test.dart';

GameKernel _game({
  bool dodges = false,
  StatusDecay decay = StatusDecay.onAttackContact,
}) {
  final catalog = ContentCatalog(
    version: 'attack-hit-status-decay',
    templates: const [
      TemplateDefinition(id: 'base', hp: 1000, attack: 100, defense: 0),
    ],
    races: const [
      RaceDefinition(id: 'base', initialMp: 5, maxMp: 5, regenMp: 0),
    ],
    characters: [
      CharacterDefinition(id: 'attacker', templateId: 'base', raceId: 'base'),
      CharacterDefinition(id: 'target', templateId: 'base', raceId: 'base'),
    ],
    statuses: [
      StatusDefinition(
        id: 'shelter',
        decay: decay,
        incomingAttackBonusPerIntensity: -0.1,
      ),
      if (dodges)
        StatusDefinition(id: 'dodge', hasIntensity: false, dodge: true),
    ],
  );
  return GameKernel(
    catalog,
    GameSetup(
      gameId: 'attack-hit-status-decay',
      players: const [
        PlayerSetup(id: 'a', characterId: 'attacker', teamId: 'a'),
        PlayerSetup(id: 'b', characterId: 'target', teamId: 'b'),
      ],
      deck: const [],
      skillPool: const [],
      rules: const GameRules(
        openingCards: 0,
        openingSkills: 0,
        cardsPerTurn: 0,
      ),
    ),
    randomInt: (_) => 0,
    scenario: ScenarioSetup({
      'b': {
        'statuses': [
          {'definitionId': 'shelter', 'stacks': 2, 'intensity': 14},
          if (dodges) {'definitionId': 'dodge'},
        ],
      },
    }),
  )..start();
}

void _resolvePending(GameKernel game) {
  for (var i = 0; game.state.pending != null; i++) {
    expect(i, lessThan(30));
    final pending = game.state.pending!;
    game.submit(PassCommand(pending.waitingPlayerIds.first, pending.windowId));
  }
}

void main() {
  test('rules 37 keeps damage-based on-hit decay distinct from contact', () {
    final game = _game(decay: StatusDecay.onAttackHit);
    final target = game.state.players[1].character;
    final hp = target.hp;
    game.submit(AttackCommand('a', target.instanceId));
    _resolvePending(game);
    expect(target.hp, hp);
    expect(target.statuses.single.stacks, 2);
    expect(
      game.state.events
          .where((event) => event.type == 'attackPacketResolved')
          .last
          .data['outcome'],
      'negated',
    );
  });

  test('a landed zero-damage attack consumes on-contact status', () {
    final game = _game();
    final target = game.state.players[1].character;
    final hp = target.hp;

    game.submit(AttackCommand('a', target.instanceId));
    _resolvePending(game);

    expect(target.hp, hp);
    expect(target.statuses.single.stacks, 1);
    expect(
      game.state.events
          .where((event) => event.type == 'attackPacketResolved')
          .last
          .data['outcome'],
      'negated',
    );
  });

  test('a dodged attack does not consume on-contact status', () {
    final game = _game(dodges: true);
    final target = game.state.players[1].character;

    game.submit(AttackCommand('a', target.instanceId));
    _resolvePending(game);

    expect(
      target.statuses.singleWhere((s) => s.definition.id == 'shelter').stacks,
      2,
    );
    expect(
      game.state.events
          .where((event) => event.type == 'attackPacketResolved')
          .last
          .data['outcome'],
      'dodged',
    );
  });
}
