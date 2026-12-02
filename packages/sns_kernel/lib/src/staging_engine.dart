part of 'engine.dart';

extension _StagingEngine on GameKernel {
  Iterable<StagedCard> _ownedStaging(CharacterInstance actor) =>
      state.cardCustody.staging.where((card) => card.held.owner == actor);

  bool _canDiscardStagedCard(StagedCard staged) =>
      _interactionRulesVersion < 33 || staged.held.card.canDiscard;

  Map<String, Object?> _stagingRow(StagedCard staged, bool revealed) => {
    'id': staged.held.id,
    'holderId': staged.holderId,
    'ownerId': staged.held.owner.instanceId,
    'tags': staged.tags.toList(),
    'revealed': revealed,
    if (revealed) 'definitionId': staged.held.card.definition.id,
  };

  List<Map<String, Object?>> _publicStaging(CharacterInstance holder) => [
    for (final staged in state.cardCustody.staging)
      if (staged.holderId == holder.instanceId)
        _stagingRow(staged, staged.public),
  ];

  List<Map<String, Object?>> _privateStaging(CharacterInstance viewer) => [
    for (final staged in state.cardCustody.staging)
      if (!staged.public && staged.visibleTo(viewer.instanceId))
        _stagingRow(staged, true),
  ];

  TraitDefinition? _handReserveTrait(CharacterInstance actor) => actor.traits
      .map((trait) => trait.definition)
      .where((trait) => trait.handReserve != null)
      .firstOrNull;

  void _refillReserveHands() {
    for (final player in state.players) {
      _refillReserveHand(player.character);
    }
  }

  void _refillReserveHand(CharacterInstance actor) {
    if (_interactionRulesVersion < 28 ||
        state.round == 0 ||
        state.finished ||
        !actor.alive) {
      return;
    }
    final rule = _handReserveTrait(actor)?.handReserve;
    if (rule == null) return;
    final missing = rule.minimumHand - _projectedHandCount(actor);
    if (missing > 0 && _scoreAvailableDraw(1) > 0) {
      _draw(actor, missing, source: actor, mandatory: true);
    }
  }

  void _offerHandReserve(CharacterInstance actor) {
    final trait = _handReserveTrait(actor);
    if (_interactionRulesVersion < 28 ||
        trait == null ||
        !actor.alive ||
        _blocked(actor, (status) => status.blockTraits)) {
      return;
    }
    final rule = trait.handReserve!;
    final current = _ownedStaging(
      actor,
    ).where((card) => card.tags.contains(rule.tag)).toList();
    final hand = actor.hand
        .where((card) => _interactionRulesVersion < 33 || card.canBeAcquired)
        .toList();
    if (current.isEmpty && hand.isEmpty) return;
    if (_previewMode) throw const PreviewBoundary('stagingAdjustment');
    final added = <CardInstance>{};
    final returned = <StagedCard>{};

    void offer() {
      final size = current.length - returned.length + added.length;
      final options = <Map<String, Object?>>[
        for (final staged in current)
          if (!returned.contains(staged) || size < rule.capacity)
            {
              'action': returned.contains(staged)
                  ? 'keepStagedCard'
                  : 'returnStagedCard',
              'stagingId': staged.held.id,
              'definitionId': staged.held.card.definition.id,
            },
        for (final card in hand)
          if (added.contains(card) || size < rule.capacity)
            {
              'action': added.contains(card) ? 'keepHandCard' : 'stageHandCard',
              'instanceId': card.instanceId,
              'definitionId': card.definition.id,
            },
      ];
      if (options.isEmpty) return;
      _mechanismChoice(
        actor,
        [
          {'action': 'skip', 'traitId': trait.id},
          if (added.isNotEmpty || returned.isNotEmpty)
            {'action': 'confirmStaging', 'traitId': trait.id},
          for (final option in options) {...option, 'traitId': trait.id},
        ],
        (option) {
          switch (option['action']) {
            case 'skip':
              return;
            case 'confirmStaging':
              final before = actor.hand.length;
              for (final card in added) {
                final id = state.id('staged');
                final held = state.cardCustody.hold(
                  id: id,
                  actionId: id,
                  owner: actor,
                  card: card,
                  ignoreAcquisitionRestriction: _interactionRulesVersion < 33,
                );
                state.cardCustody.stage(held, actor.instanceId, [rule.tag]);
              }
              final retrieved = [
                for (final staged in returned)
                  state.cardCustody.take(staged.held),
              ];
              actor.hand.addAll(retrieved);
              _handCountIncreased(actor, before, cards: retrieved);
              if (actor.hand.length < before) {
                _event('cardsLost', {
                  'actorId': actor.instanceId,
                  'count': before - actor.hand.length,
                  'reason': 'staging',
                });
              }
              return;
            case 'stageHandCard':
              added.add(
                hand.singleWhere((c) => c.instanceId == option['instanceId']),
              );
            case 'keepHandCard':
              added.removeWhere((c) => c.instanceId == option['instanceId']);
            case 'returnStagedCard':
              returned.add(
                current.singleWhere((c) => c.held.id == option['stagingId']),
              );
            case 'keepStagedCard':
              returned.removeWhere((c) => c.held.id == option['stagingId']);
          }
          offer();
        },
      );
    }

    offer();
  }

  void _spendStagedCards(
    CharacterInstance actor,
    SpendStagedCards effect,
    void Function() complete, {
    int? number,
  }) {
    if (_previewMode) throw const PreviewBoundary('stagingChoice');
    final count = _amount(0, effect.count, actor, actor);
    final available = _ownedStaging(actor)
        .where(
          (staged) =>
              staged.tags.contains(effect.tag) && _canDiscardStagedCard(staged),
        )
        .toList();
    if (count <= 0 || count > available.length) {
      complete();
      return;
    }
    final selected = <StagedCard>[];

    void finish() {
      if (selected.any(
        (staged) =>
            !_canDiscardStagedCard(staged) ||
            !state.cardCustody.isStaged(staged.held),
      )) {
        throw StateError('Selected staging card cannot be discarded');
      }
      final cards = [
        for (final staged in selected) state.cardCustody.take(staged.held),
      ];
      state.discardPile.addAll(cards);
      _event('stagedCardsSpent', {
        'actorId': actor.instanceId,
        'count': cards.length,
      });
      _runAbility(actor, const [], effect.after, () {
        if (!effect.activateLimited) {
          complete();
          return;
        }
        void runCard(int index) {
          if (!actor.alive || index == cards.length) {
            complete();
            return;
          }
          final card = cards[index];
          void next() => runCard(index + 1);
          if (card.disabled || !card.definition.isLimited) {
            next();
            return;
          }
          final effective = _effectiveCard(actor, card);
          final effects = _cardEffectsFor(
            actor,
            effective,
            includeNonAttackOnHit: true,
          );
          if (_tagNeedsTarget(actor, [effective]) ||
              _needsStagingSelection(effects)) {
            next();
            return;
          }
          void activate() => _runCardEffects(
            actor,
            const [],
            [effective],
            next,
            includeNonAttackOnHit: true,
          );
          if (effects.isNotEmpty && _handCardsUsed(actor, 1)) {
            _flowSteps([_drainTriggers, activate]);
          } else {
            activate();
          }
        }

        runCard(0);
      }, number: number);
    }

    void choose() {
      final remaining = count - selected.length;
      if (remaining == available.length) {
        selected.addAll(available);
        finish();
        return;
      }
      if (remaining == 0) {
        finish();
        return;
      }
      _mechanismChoice(
        actor,
        [
          for (final staged in available)
            {
              'action': 'spendStagedCard',
              'stagingId': staged.held.id,
              'definitionId': staged.held.card.definition.id,
            },
        ],
        (option) {
          final staged = available.singleWhere(
            (c) => c.held.id == option['stagingId'],
          );
          available.remove(staged);
          selected.add(staged);
          choose();
        },
      );
    }

    choose();
  }

  bool _needsStagingSelection(
    List<EffectDefinition> effects, {
    bool hasTarget = false,
  }) => effects.any((effect) {
    if (effect.target == EffectTarget.selected && !hasTarget) return true;
    return switch (effect) {
      ChooseEffect() ||
      ChooseCards() ||
      ChooseTargets() ||
      ChooseObjects() ||
      SelectOptionEffect() ||
      DisableHandCards() ||
      RestrictCardTag() ||
      GenerateChosenCard() ||
      GenerateRandomAction() ||
      SpendStagedCards() ||
      BorrowSkillEffect() => true,
      RollEffect() => _needsStagingSelection([
        ...effect.effects,
        ...effect.otherwise,
      ], hasTarget: hasTarget || effect.eachTarget),
      ConditionalEffect() => _needsStagingSelection([
        ...effect.effects,
        ...effect.otherwise,
      ], hasTarget: hasTarget || effect.eachTarget),
      ResolveEffect() => _needsStagingSelection([
        effect.effect,
      ], hasTarget: hasTarget),
      _ => false,
    };
  });

  void _releaseDeadStaging(CharacterInstance dead) {
    final zone = state.cardCustody;
    for (final staged
        in zone.staging
            .where(
              (card) =>
                  card.held.owner == dead || card.holderId == dead.instanceId,
            )
            .toList()) {
      final owner = staged.held.owner;
      final card = zone.take(staged.held);
      final protected = !_canDiscardStagedCard(staged);
      if (owner.alive &&
          (protected || owner.hand.length < owner.value(Stat.maxHand))) {
        final before = owner.hand.length;
        owner.hand.add(card);
        _handCountIncreased(owner, before, cards: [card]);
      } else if (!protected) {
        state.discardPile.add(card);
      }
    }
  }
}
