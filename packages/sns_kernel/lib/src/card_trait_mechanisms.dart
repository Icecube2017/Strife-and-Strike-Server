part of 'engine.dart';

extension _CardTraitMechanisms on GameKernel {
  RepeatCardReplacementRule? _repeatCardRule(CharacterInstance actor) => actor
      .traits
      .map((t) => t.definition.mechanisms.get<RepeatCardReplacementRule>())
      .whereType<RepeatCardReplacementRule>()
      .firstOrNull;

  Map<String, CardInstance> _repeatCardReplacements(
    CharacterInstance actor,
    List<CardInstance> cards,
  ) {
    final rule = _repeatCardRule(actor);
    if (rule == null || cards.isEmpty) return const {};
    final counts = Map<String, num>.of(
      (_variableCell(rule.variable, actor).value as Map).cast<String, num>(),
    );
    final replacements = <String, CardInstance>{};
    for (final card in cards) {
      final d = card.definition;
      final count = counts.update(
        d.id,
        (value) => value + 1,
        ifAbsent: () => 1,
      );
      if (count <= rule.plays) continue;
      replacements[card.instanceId] = CardInstance(
        card.instanceId,
        CardDefinition(
          id: d.id,
          mpCost: 0,
          attacks: d.attacks,
          isLimited: d.isLimited,
          attacksWithCardIds: d.attacksWithCardIds,
          tags: d.tags,
        ),
        effectsReplaced: true,
      );
    }
    return replacements;
  }

  void _countRepeatedCardPlays(
    CharacterInstance actor,
    List<CardInstance> cards,
  ) {
    final rule = _repeatCardRule(actor);
    if (rule == null) return;
    final cell = _variableCell(rule.variable, actor);
    for (final card in cards) {
      final id = card.definition.id;
      if (((cell.value as Map)[id] as num? ?? 0) >= rule.plays) continue;
      _modifyVariable(
        actor,
        actor,
        ModifyVariable(
          rule.variable,
          operation: VariableOperation.mapAdd,
          key: VariableInput(literal: id),
          input: const VariableInput(literal: 1),
        ),
      );
    }
  }

  void _offerPlayedCardRecovery(
    PlayerInstance player,
    TraitInstance trait,
    List<CardInstance> played,
    PlayedCardRecoveryRule rule,
  ) {
    final actor = player.character;
    final count = played.length ~/ rule.divisor;
    if (count == 0 ||
        state.finished ||
        !actor.alive ||
        _blocked(actor, (s) => s.blockTraits) ||
        _skipHandChoicesForPendingPreview) {
      return;
    }
    final playedIds = played.map((card) => card.instanceId).toSet();
    final available = {
      for (final card in state.discardPile)
        if (card.canBeAcquired && playedIds.contains(card.instanceId))
          card.instanceId: card,
    };
    if (available.length < count) return;

    void take(List<CardInstance> cards) {
      if (cards.any(
        (card) => !card.canBeAcquired || !state.discardPile.contains(card),
      )) {
        return;
      }
      final before = actor.hand.length;
      _event('traitTriggered', {
        'actorId': actor.instanceId,
        'traitId': trait.definition.id,
      });
      for (final card in cards) {
        state.discardPile.remove(card);
        actor.hand.add(card);
        _event('cardRetrieved', {
          'actorId': actor.instanceId,
          'instanceId': card.instanceId,
          'definitionId': card.definition.id,
        });
      }
      _performance.resourceChange(
        actor,
        actor,
        cards.length,
        resource: StatisticsResource.hand,
      );
      _handCountIncreased(actor, before, cards: cards);
    }

    void open(
      ChoiceKind kind,
      List<Map<String, Object?>> options,
      void Function(String) choose, {
      int? exact,
      void Function(List<String>)? chooseMultiple,
      Map<String, Object?> details = const {},
    }) {
      state.choice = PendingChoice(
        id: state.id('choice'),
        playerId: player.id,
        kind: kind,
        options: options,
        minOptions: exact ?? 1,
        maxOptions: exact ?? 1,
        selectMultiple: chooseMultiple,
        details: {
          'source': {'kind': 'trait', 'definitionId': trait.definition.id},
          ...details,
        },
      );
      _choiceContinuation = choose;
      _event('choiceOpened', {
        'choiceId': state.choice!.id,
        'playerId': player.id,
        'kind': kind.name,
      });
    }

    final skip = {'optionId': state.id('option'), 'skip': true};
    void select(List<CardInstance> chosen, {bool optional = false}) {
      final remaining = count - chosen.length;
      final candidates = {
        for (final card in available.values)
          if (!chosen.contains(card)) state.id('option'): card,
      };
      final multiple = _interactionRulesVersion >= 31 && remaining > 1;
      open(
        ChoiceKind.discardPileCard,
        [
          for (final entry in candidates.entries)
            {
              'optionId': entry.key,
              'instanceId': entry.value.instanceId,
              'definitionId': entry.value.definition.id,
            },
          if (optional) skip,
        ],
        (id) {
          if (id == skip['optionId']) return;
          final selected = [...chosen, candidates[id]!];
          if (selected.length == count) {
            take(selected);
          } else {
            select(selected);
          }
        },
        exact: remaining,
        chooseMultiple: multiple
            ? (ids) => take([...chosen, for (final id in ids) candidates[id]!])
            : null,
        details: count > 1 && !multiple
            ? {'selectionIndex': chosen.length + 1, 'selectionCount': count}
            : const {},
      );
    }

    if (_interactionRulesVersion >= 31 && count > 1) {
      final accept = state.id('option');
      open(
        ChoiceKind.abilityOption,
        [
          {'optionId': accept, 'action': 'accept'},
          skip,
        ],
        (id) {
          if (id == accept) select(const []);
        },
      );
    } else {
      select(const [], optional: true);
    }
  }

  int? _skillRefundDivisor(CharacterInstance actor) =>
      _blocked(actor, (s) => s.blockTraits)
      ? null
      : actor.traits
            .map((t) => t.definition.mechanisms.get<SkillRefundRule>()?.divisor)
            .whereType<int>()
            .firstOrNull;
  bool _negateSkills(CharacterInstance actor) =>
      _skillRefundDivisor(actor) != null;

  void _checkCardTraitRules(TraitDefinition trait) =>
      _mechanismValidator.validate(trait);

  bool _companionCard(CharacterInstance actor, CardInstance card) =>
      !_blocked(actor, (s) => s.blockTraits) &&
      card.definition.isLimited &&
      actor.traits.any(
        (t) =>
            card.definition.tags.any(t.definition.attackCompanionTags.contains),
      );

  bool _tagNeedsTarget(CharacterInstance actor, List<CardInstance> cards) =>
      !_blocked(actor, (s) => s.blockTraits) &&
      actor.traits.any((t) {
        final r = t.definition.mechanisms.get<TagRewards>();
        if (r == null) return false;
        return cards.any(
          (c) => c.definition.tags.any(
            (tag) => [
              ...?r.effects[tag],
              ...?r.boostedEffects[tag],
            ].any((e) => e.target == EffectTarget.selected),
          ),
        );
      });

  bool _enemy(CharacterInstance a, CharacterInstance b) =>
      state.players.firstWhere((p) => p.character == a).teamId !=
      state.players.firstWhere((p) => p.character == b).teamId;

  void _trackMpChange(
    CharacterInstance source,
    CharacterInstance target,
    int previous, {
    bool legacy = false,
  }) {
    if (!_updatedMpRules && !legacy) return;
    final enteredNegative = previous >= 0 && target.mp < 0;
    final exhausted = _updatedMpRules
        ? (previous > 0 && target.mp <= 0) ||
              enteredNegative ||
              (previous < 0 && target.mp == 0)
        : previous > 0 && target.mp == 0;
    if (exhausted &&
        target.race.regenMode == MpRegenMode.refillAfterExhaustion) {
      target.refillAfterExhaustionPending = true;
    }
    if (enteredNegative) {
      _event('negativeMpEntered', {
        'sourceId': source.instanceId,
        'targetId': target.instanceId,
      });
    }
  }

  void _clearProtection(
    CharacterInstance actor,
    CharacterInstance target,
    ClearProtection rule,
  ) {
    if (rule.shield) {
      final amount = target.shield;
      _performance.shieldRemoved(actor, target, amount);
      target.shield = 0;
      if (amount > 0) {
        _performance.otherEffect(
          actor,
          target,
          positive: false,
          kind: 'shield',
        );
        _event('shieldCleared', {
          'actorId': actor.instanceId,
          'targetId': target.instanceId,
          'amount': amount,
        });
      }
    }
    for (final status in target.statuses.toList()) {
      if ((rule.dodge && status.definition.dodge) ||
          (rule.positive && !status.definition.negative)) {
        _consumeStatus(
          target,
          status,
          amount: status.stacks,
          statisticsSource: actor,
        );
      }
    }
  }
}
