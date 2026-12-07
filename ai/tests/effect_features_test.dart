import 'dart:convert';
import 'dart:io';

import 'package:sns_kernel/sns_kernel.dart';
import 'package:test/test.dart';

const _ragePilot = '45a88b7c-9ef7-4ef7-bf13-0832361d6c91';

void main() {
  final official = ExecutableContent.decode(
    File('content/content_items.json').readAsStringSync(),
  ).catalog.skills[_ragePilot]!;

  for (final attack in [80, 90]) {
    for (final targetPlayer in ['a', 'b']) {
      test('official Rage Pilot: attack $attack, target $targetPlayer', () {
        final game = _game(official, attack: attack);
        final effect = official.effects.single as HealEffect;
        expect(effect.amount, 0); // The content loader stores the expression.
        expect(effect.value, isNotNull);
        final target = _actor(game, targetPlayer);
        final candidate = _skillCandidates(game).singleWhere(
          (c) =>
              (c.command! as UseSkillCommand).targetIds.single ==
              target.instanceId,
        );
        final expected = (attack * 1.25).floor();
        expect(candidate.features['healing'], expected);
        expect(candidate.features['unresolvedEffectValues'], isNull);
        final before = target.hp;
        game.submit(candidate.command!);
        _passAll(game);
        expect(target.hp - before, expected);
      });
    }
  }

  test(
    'target references use the effect recipient and candidate input number',
    () {
      final game = _game(
        SkillDefinition(
          id: 'numeric',
          minTargets: 1,
          numberParameter: const NumberParameter(maximum: 3),
          effects: const [
            HealEffect(
              0,
              target: EffectTarget.selected,
              value: EffectValue(
                operation: ValueOperation.multiply,
                arguments: [
                  EffectValue(reference: 'target.missingHp'),
                  EffectValue(constant: 0.1),
                  EffectValue(reference: 'input.number'),
                ],
              ),
            ),
            ShieldEffect(0, value: EffectValue(reference: 'target.missingHp')),
            DamageEffect(
              0,
              target: EffectTarget.enemies,
              value: EffectValue(
                operation: ValueOperation.add,
                arguments: [
                  EffectValue(field: ValueField.attack),
                  EffectValue(field: ValueField.inputNumber),
                ],
              ),
            ),
            DrawEffect(0, value: EffectValue(reference: 'input.number')),
          ],
        ),
      );
      final saved = jsonEncode(game.recoveryCheckpoint());
      final candidates = _skillCandidates(game);
      expect(candidates, hasLength(6));
      for (final candidate in candidates) {
        final command = candidate.command! as UseSkillCommand;
        final target = game.state.players
            .map((p) => p.character)
            .singleWhere(
              (c) => c.instanceId == command.targetIds.single,
            );
        expect(
          candidate.features['healing'],
          ((1000 - target.hp) * 0.1 * command.number!).floor(),
        );
        expect(
          candidate.features['shield'],
          500,
        ); // Self effect, not selected enemy.
        expect(candidate.features['damage'], 90 + command.number!);
        expect(candidate.features['draw'], command.number);
      }
      expect(jsonEncode(game.recoveryCheckpoint()), saved);
      expect(
        _skillCandidates(game).map((c) => c.toJson()).toList(),
        candidates.map((c) => c.toJson()).toList(),
      );
      expect(jsonEncode(game.recoveryCheckpoint()), saved);
    },
  );

  test(
    'nested arithmetic and public conditional expressions use runtime rounding',
    () {
      final game = _game(
        SkillDefinition(
          id: 'conditional',
          minTargets: 1,
          effects: const [
            HealEffect(
              0,
              target: EffectTarget.selected,
              value: EffectValue(
                operation: ValueOperation.ifElse,
                when: PredicateCondition('gt', [
                  RuleOperand(reference: 'target.hp'),
                  RuleOperand(literal: 600),
                ]),
                arguments: [
                  EffectValue(
                    operation: ValueOperation.divide,
                    arguments: [
                      EffectValue(reference: 'self.attack'),
                      EffectValue(constant: 4),
                    ],
                  ),
                  EffectValue(
                    operation: ValueOperation.clamp,
                    arguments: [
                      EffectValue(reference: 'target.missingHp'),
                      EffectValue(),
                      EffectValue(constant: 100),
                    ],
                  ),
                ],
              ),
            ),
          ],
        ),
      );
      for (final candidate in _skillCandidates(game)) {
        final command = candidate.command! as UseSkillCommand;
        expect(
          candidate.features['healing'],
          command.targetIds.single == _actor(game, 'a').instanceId ? 100 : 22,
        );
      }
    },
  );

  test(
    'static features retain their per-effect scale for multiple targets',
    () {
      final game = _game(
        SkillDefinition(
          id: 'static',
          effects: const [
            HealEffect(30, target: EffectTarget.all),
            DamageEffect(20),
            ShieldEffect(10),
            DrawEffect(2),
          ],
        ),
      );
      for (final candidate in _skillCandidates(game)) {
        expect(candidate.features, containsPair('healing', 30));
        expect(candidate.features, containsPair('damage', 20));
        expect(candidate.features, containsPair('shield', 10));
        expect(candidate.features, containsPair('draw', 2));
      }
    },
  );

  test(
    'future local and random operands do not break legal candidates',
    () {
      final game = _game(
        SkillDefinition(
          id: 'unknown',
          effects: [
            RollEffect(
              sides: 6,
              bind: 'roll',
              effects: const [
                HealEffect(
                  0,
                  value: EffectValue(reference: 'local.roll.total'),
                ),
                ShieldEffect(0, value: EffectValue(field: ValueField.rolled)),
              ],
            ),
          ],
        ),
      );
      final saved = jsonEncode(game.recoveryCheckpoint());
      final candidates = _skillCandidates(game);
      expect(candidates, isNotEmpty);
      for (final candidate in candidates) {
        expect(candidate.features['unresolvedEffectValues'], 2);
      }
      expect(jsonEncode(game.recoveryCheckpoint()), saved);
    },
  );

  test('card selection resolves self expressions before choosing a target', () {
    final game = _game(
      SkillDefinition(id: 'unused'),
      cards: [
        CardDefinition(
          id: 'heal',
          attacks: false,
          effects: const [
            HealEffect(
              0,
              value: EffectValue(
                operation: ValueOperation.multiply,
                arguments: [
                  EffectValue(reference: 'self.attack'),
                  EffectValue(constant: 1.25),
                ],
              ),
            ),
          ],
        ),
      ],
    );
    final selection = game.aiDecision()!.candidates.singleWhere(
      (c) => c.adapterAction == 'selectCard',
    );
    expect(selection.features['healing'], 112);
    final commits = game
        .aiDecision(cardPrefix: [_actor(game, 'a').hand.single.instanceId])!
        .candidates
        .where((c) => c.command is PlayCardsCommand);
    expect(commits, isNotEmpty);
    for (final candidate in commits) {
      expect(candidate.features['healing'], 112);
    }
  });
}

List<AiCandidate> _skillCandidates(GameKernel game) => game
    .aiDecision()!
    .candidates
    .where((c) => c.command is UseSkillCommand)
    .toList();

CharacterInstance _actor(GameKernel game, String id) =>
    game.state.players.singleWhere((p) => p.id == id).character;

void _passAll(GameKernel game) {
  for (var i = 0; game.state.pending != null; i++) {
    expect(i, lessThan(30));
    final pending = game.state.pending!;
    game.submit(PassCommand(pending.waitingPlayerIds.first, pending.windowId));
  }
}

GameKernel _game(
  SkillDefinition skill, {
  int attack = 90,
  List<CardDefinition> cards = const [],
}) {
  final catalog = ContentCatalog(
    version: 'effect-features-test',
    templates: [
      TemplateDefinition(id: 'base', hp: 1000, attack: attack, defense: 0),
    ],
    races: [
      const RaceDefinition(id: 'base', initialMp: 5, maxMp: 5, regenMp: 0),
    ],
    characters: [
      CharacterDefinition(
        id: 'actor',
        templateId: 'base',
        raceId: 'base',
        skills: [skill.id],
      ),
      CharacterDefinition(id: 'target', templateId: 'base', raceId: 'base'),
    ],
    skills: [skill],
    cards: cards,
  );
  return GameKernel(
    catalog,
    GameSetup(
      gameId: 'effect-features',
      seed: 5,
      players: const [
        PlayerSetup(id: 'a', characterId: 'actor', teamId: 'a'),
        PlayerSetup(id: 'b', characterId: 'target', teamId: 'b'),
      ],
      deck: cards.map((c) => c.id).toList(),
      skillPool: const [],
      rules: const GameRules(
        openingCards: 0,
        openingSkills: 0,
        cardsPerTurn: 0,
      ),
    ),
    scenario: ScenarioSetup({
      'a': {'hp': 500, 'hand': cards.map((c) => c.id).toList()},
      'b': {'hp': 700},
    }),
  )..start();
}
