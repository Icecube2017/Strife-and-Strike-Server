part of 'engine.dart';

extension _ChessCardRules on GameKernel {
  TraitDefinition? _promotionTrait(CharacterInstance actor) => actor.traits
      .map((trait) => trait.definition)
      .where((trait) => trait.handCardPromotion != null)
      .firstOrNull;

  void _grantTurnStartCard(CharacterInstance actor) {
    final trait = _promotionTrait(actor);
    if (trait == null ||
        !actor.alive ||
        _blocked(actor, (status) => status.blockTraits)) {
      return;
    }
    final before = actor.hand.length;
    final card = catalog.cards[trait.handCardPromotion!.cardId]!;
    actor.hand.add(CardInstance(state.id('card'), card));
    _event('traitTriggered', {
      'actorId': actor.instanceId,
      'traitId': trait.id,
    });
    _handCountIncreased(actor, before);
    _drainTriggers();
  }

  void _passTurnEndCards(CharacterInstance holder) {
    final cards = holder.hand
        .where((card) => card.definition.passAtTurnEnd)
        .toList();
    if (cards.isEmpty) return;
    final next = _seatedAfter(holder, SeatDirection.next).firstOrNull;
    if (next == null) return;
    final before = next.hand.length;
    holder.hand.removeWhere(cards.contains);
    next.hand.addAll(cards);
    _event('cardsLost', {
      'actorId': holder.instanceId,
      'count': cards.length,
      'reason': 'turnEndTransfer',
    });
    _handCountIncreased(next, before, source: holder, cards: cards);
    _drainTriggers();
  }

  void _queueCardPromotions(
    CharacterInstance owner,
    Iterable<CardInstance> cards,
  ) {
    if (cards.isEmpty || !owner.alive) return;
    final trait = _promotionTrait(owner);
    if (trait == null || _blocked(owner, (status) => status.blockTraits)) {
      return;
    }
    final pawn = trait.handCardPromotion!.cardId;
    for (final card in cards.where((card) => card.definition.id == pawn)) {
      _cardPromotions.add((owner, card, trait));
    }
  }

  bool _openQueuedCardPromotion() {
    while (_cardPromotions.isNotEmpty) {
      final (owner, card, trait) = _cardPromotions.removeFirst();
      if (!owner.alive || !owner.hand.contains(card)) continue;
      if (_previewMode) throw const PreviewBoundary('cardPromotionRequired');
      _mechanismChoice(
        owner,
        [
          for (final id in trait.handCardPromotion!.choices)
            {'action': 'promoteCard', 'definitionId': id},
        ],
        (option) {
          final index = owner.hand.indexOf(card);
          if (index < 0) return;
          // A new face gets a new identity, so a previously revealed pawn
          // does not reveal the choice. Instance restrictions survive.
          owner.hand[index] =
              CardInstance(
                  state.id('card'),
                  catalog.cards[option['definitionId']]!,
                )
                ..legacyDisabled = card.legacyDisabled
                ..disabledUntilRound = card.disabledUntilRound
                ..disabledUntilAnchor = card.disabledUntilAnchor
                ..restrictions.addAll(card.restrictions);
          _event('traitTriggered', {
            'actorId': owner.instanceId,
            'traitId': trait.id,
          });
        },
        source: {'kind': 'trait', 'definitionId': trait.id},
      );
      return true;
    }
    return false;
  }

  void _copyRecentCardStatus(
    CharacterInstance actor,
    String targetId,
    CardInstance card,
    void Function() complete,
  ) {
    final target = _character(targetId);
    final eligible = {
      for (final status in target.statuses.reversed)
        if (_isStatusEffect(status.definition) &&
            status.definition.category == StatusCategory.normal &&
            !status.definition.negative &&
            !status.definition.neutral)
          status.instanceId: status,
    };
    final limit = card.reinforced ? 2 : 1;
    final recent = <StatusInstance>[];
    for (final event in state.events.reversed) {
      if (eligible.isEmpty || recent.length == limit) break;
      if (event.type == 'statusApplied' &&
          event.data['targetId'] == target.instanceId) {
        final status = eligible.remove(event.data['instanceId']);
        if (status != null) recent.add(status);
      }
    }
    final statuses = [...recent, ...eligible.values].take(limit).toList();

    void copy(StatusInstance status) {
      _applyStatus(
        actor,
        actor,
        ApplyStatus(
          status.definition.id,
          stacks: status.stacks,
          intensity: status.intensity,
          damageLimit: status.damageLimit,
        ),
        1,
        anchorPlayerId: status.anchorPlayerId,
        decayAtAnchorEnd: status.decayAtAnchorEnd,
      );
      complete();
    }

    if (!target.alive || statuses.isEmpty) {
      complete();
    } else if (statuses.length == 1) {
      copy(statuses.single);
    } else {
      _mechanismChoice(
        actor,
        [
          for (final status in statuses)
            {
              'action': 'copyRecentStatus',
              'instanceId': status.instanceId,
              'definitionId': status.definition.id,
              'stacks': status.stacks,
              'intensity': status.intensity,
            },
        ],
        (option) => copy(
          statuses.singleWhere((s) => s.instanceId == option['instanceId']),
        ),
        source: {'kind': 'card', 'definitionId': card.definition.id},
      );
    }
  }

  int _extraCardAttackTargets(List<CardInstance> cards) => cards.fold(
    0,
    (count, card) => count + card.definition.extraAttackTargets,
  );

  bool _offerCardAttackTargets(
    PlayerInstance player,
    PlayCardsCommand command,
    List<CardInstance> cards,
  ) => _offerExtraAttackTargets(
    player,
    [_target(command.targetId!).instanceId],
    cards,
    (extra) =>
        _playCards(player, command, validateOnly: true, extraTargets: extra),
    (extra) => _playCards(player, command, extraTargets: extra),
  );

  bool _offerExtraAttackTargets(
    PlayerInstance player,
    List<String> targets,
    List<CardInstance> cards,
    void Function(List<String>) validate,
    void Function(List<String>) complete,
  ) {
    final limit = _extraCardAttackTargets(cards);
    if (limit == 0 ||
        targets.any((id) => _blocksGroupEffects(_character(id)))) {
      return false;
    }
    final chosen = <String>[];
    bool offer() {
      if (chosen.length >= limit) return false;
      final candidates = <String>[];
      for (final other in state.players) {
        final target = other.character;
        if (!target.alive ||
            other.teamId == player.teamId ||
            _blocksGroupEffects(target) ||
            targets.contains(target.instanceId) ||
            chosen.contains(target.instanceId)) {
          continue;
        }
        // Use the same validation as submission, including extra-target fees
        // and any armed trait that confines the attack to one opponent.
        try {
          validate([...chosen, target.instanceId]);
        } on StateError {
          continue;
        }
        candidates.add(target.instanceId);
      }
      if (candidates.isEmpty) return false;
      _mechanismChoice(
        player.character,
        [
          {'action': 'skip'},
          for (final targetId in candidates)
            {'action': 'extraAttackTarget', 'targetId': targetId},
        ],
        (option) {
          if (option['targetId'] case final String id) {
            chosen.add(id);
            if (offer()) return;
          }
          complete(chosen);
        },
        source: {
          'kind': 'card',
          'definitionId': cards
              .firstWhere((card) => card.definition.extraAttackTargets > 0)
              .definition
              .id,
        },
      );
      return true;
    }

    return offer();
  }
}
