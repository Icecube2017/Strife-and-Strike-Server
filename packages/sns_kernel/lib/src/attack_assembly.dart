part of 'engine.dart';

extension _AttackAssembly on GameKernel {
  void _assembleAttack(
    String playerId,
    List<String> targets,
    List<CardInstance> originals,
    void Function(String, List<CardInstance>) complete, {
    int Function(int)? extraTargetCost,
  }) {
    final actionId = state.id('action');
    final actor = _player(playerId).character;
    final cards = List<CardInstance>.of(originals);
    for (final card in actor.preparedCards) {
      cards.add(card);
      state.discardPile.add(card);
    }
    actor.preparedCards.clear();
    void finish() {
      final replacements = {
        for (final card in originals)
          if (card.effectsReplaced) card.instanceId: card,
      };
      final assembled = List<CardInstance>.unmodifiable([
        for (final card in _assembleRotatingCards(actor, actionId, cards))
          replacements[card.instanceId] ?? card,
      ]);
      void ready() => complete(actionId, assembled);
      if (!actor.alive || _extraCardAttackTargets(assembled) == 0) {
        ready();
        return;
      }
      final declared = originals.map((card) => card.instanceId).toSet();
      final attached = assembled
          .where((card) => !declared.contains(card.instanceId))
          .toList();
      if (_extraCardAttackTargets(attached) == 0) {
        ready();
        return;
      }
      final originalSurcharge = _targetSurcharge(targets);
      final automatic = identical(actor, _automaticActor);
      int fee(List<String> additional) {
        if (automatic) return 0;
        final difference =
            _targetSurcharge([...targets, ...additional]) - originalSurcharge;
        return extraTargetCost?.call(difference) ?? difference;
      }

      final pending = _offerExtraAttackTargets(
        _player(playerId),
        targets,
        attached,
        (extra) {
          _checkArmedAttackTarget(actor, [...targets, ...extra]);
          _checkMp(actor, fee(extra), minimum: 0);
        },
        (extra) {
          if (extra.isNotEmpty) {
            final cost = fee(extra);
            if (cost > 0) _payMp(actor, cost, minimum: 0);
            final originalTargets = targets.toList();
            targets.addAll(extra);
            if (_observedAction case final action?) {
              action.targets.addAll(extra);
              if (!actor.noMp) action.paidMp += cost;
            }
            _rewardTargetFees(targets, excluding: originalTargets);
          }
          ready();
        },
      );
      if (!pending) ready();
    }

    _activatePrey(actor, targets, actionId, cards);
    final traits = actor.traits
        .where((t) => t.definition.borrowAttackCard)
        .toList();
    if (_previewMode && traits.isNotEmpty) {
      throw const PreviewBoundary('unknownBorrowedCards');
    }
    void next(int index) {
      if (index == traits.length ||
          !actor.alive ||
          _blocked(actor, (s) => s.blockTraits) ||
          targets.isEmpty) {
        finish();
        return;
      }
      final owner = _character(targets.first);
      if (_interactionRulesVersion >= 24) {
        _offerRevealedAttackCard(
          playerId,
          actor,
          owner,
          traits[index],
          actionId,
          cards,
          () => next(index + 1),
        );
        return;
      }
      final candidates = owner.hand
          .where((c) => c.canBeAcquired && !c.disabled)
          .toList();
      if (!owner.alive || candidates.isEmpty) {
        next(index + 1);
        return;
      }
      final card = candidates[_nextInt(candidates.length)];
      final held = state.cardCustody.hold(
        id: state.id('heldCard'),
        actionId: actionId,
        owner: owner,
        card: card,
        revealed: true,
      );
      state.revealedCards[card.instanceId] = card.definition.id;
      _event('cardBorrowed', {
        'actorId': actor.instanceId,
        'ownerId': owner.instanceId,
        'actionId': actionId,
        'instanceId': card.instanceId,
        'definitionId': card.definition.id,
      });
      final defenseBonus = [
        ...cards,
        card,
      ].fold(0, (sum, c) => sum + c.definition.defenseBonus * _cardScale(c));
      if (!card.definition.attacks ||
          defenseBonus <= -50 ||
          _blocked(actor, (s) => s.blockCards || s.blockAttackCards)) {
        _restoreAttackCard(held);
        next(index + 1);
        return;
      }
      final attach = state.id('option');
      final decline = state.id('option');
      state.choice = PendingChoice(
        id: state.id('choice'),
        playerId: playerId,
        kind: ChoiceKind.attackCard,
        options: [
          {
            'optionId': attach,
            'action': 'attach',
            'instanceId': card.instanceId,
            'definitionId': card.definition.id,
          },
          {
            'optionId': decline,
            'action': 'return',
            'instanceId': card.instanceId,
            'definitionId': card.definition.id,
          },
        ],
      );
      _choiceContinuation = (id) {
        if (id == attach) {
          cards.add(_effectiveCard(actor, card));
          _observedAction?.attachedHandCards.add(card.instanceId);
          _event('attackCardAttached', {
            'actorId': actor.instanceId,
            'actionId': actionId,
            'instanceId': card.instanceId,
          });
        } else {
          _restoreAttackCard(held);
        }
        next(index + 1);
      };
      _event('choiceOpened', {
        'choiceId': state.choice!.id,
        'playerId': playerId,
        'kind': ChoiceKind.attackCard.name,
      });
    }

    if (traits.isEmpty) {
      finish();
    } else {
      _flowSteps([_drainTriggers, () => next(0)]);
    }
  }

  void _offerRevealedAttackCard(
    String playerId,
    CharacterInstance actor,
    CharacterInstance owner,
    TraitInstance trait,
    String actionId,
    List<CardInstance> cards,
    void Function() complete,
  ) {
    final candidates = owner.hand.where((c) => c.canBeAcquired).toList();
    if (!owner.alive || candidates.isEmpty) {
      complete();
      return;
    }
    final card = candidates[_nextInt(candidates.length)];
    state.revealedCards[card.instanceId] = card.definition.id;
    _event('handRevealed', {
      'actorId': actor.instanceId,
      'targetId': owner.instanceId,
      'cards': [
        {'instanceId': card.instanceId, 'definitionId': card.definition.id},
      ],
    });
    final defenseBonus = [
      ...cards,
      card,
    ].fold(0, (sum, c) => sum + c.definition.defenseBonus * _cardScale(c));
    // Revealing does not move a card. Recheck Xiang Yue's lock on acceptance,
    // even when another character would play the card without paying its cost.
    if (card.disabled ||
        defenseBonus <= -50 ||
        _blocked(actor, (s) => s.blockCards || s.blockAttackCards)) {
      complete();
      return;
    }
    final attach = state.id('option');
    final skip = state.id('option');
    state.choice = PendingChoice(
      id: state.id('choice'),
      playerId: playerId,
      kind: ChoiceKind.attackCard,
      details: {
        'source': {'kind': 'trait', 'definitionId': trait.definition.id},
      },
      options: [
        for (final entry in [(attach, 'attach'), (skip, 'skip')])
          {
            'optionId': entry.$1,
            'action': entry.$2,
            'instanceId': card.instanceId,
            'definitionId': card.definition.id,
          },
      ],
    );
    _choiceContinuation = (id) {
      if (id == attach &&
          actor.alive &&
          owner.alive &&
          card.canBeAcquired &&
          !card.disabled &&
          owner.hand.contains(card) &&
          !_blocked(actor, (s) => s.blockCards || s.blockAttackCards)) {
        owner.hand.remove(card);
        state.discardPile.add(card);
        cards.add(_effectiveCard(actor, card));
        _observedAction?.attachedHandCards.add(card.instanceId);
        _performance.resourceChange(
          actor,
          owner,
          -1,
          resource: StatisticsResource.hand,
        );
        _event('cardsLost', {'actorId': owner.instanceId, 'count': 1});
        _event('cardTaken', {
          'actorId': actor.instanceId,
          'ownerId': owner.instanceId,
          'actionId': actionId,
          'instanceId': card.instanceId,
          'definitionId': card.definition.id,
        });
        _event('attackCardAttached', {
          'actorId': actor.instanceId,
          'actionId': actionId,
          'instanceId': card.instanceId,
        });
      }
      complete();
    };
    _event('choiceOpened', {
      'choiceId': state.choice!.id,
      'playerId': playerId,
      'kind': ChoiceKind.attackCard.name,
    });
  }

  void _restoreAttackCard(HeldCard held) {
    final before = held.owner.hand.length;
    state.cardCustody.restore(held, state.discardPile);
    _handCountIncreased(held.owner, before);
    _event('cardReturned', {
      'actionId': held.actionId,
      'ownerId': held.owner.instanceId,
      'instanceId': held.card.instanceId,
      'destination': held.owner.alive ? 'hand' : 'discardPile',
    });
  }

  void _returnAttackCards(String actionId) {
    _attackCaps.remove(actionId);
    _cardContentModule.finishAction(actionId);
    _preyModule.finishAction(actionId);
    for (final held
        in state.cardCustody.entries
            .where((h) => h.actionId == actionId)
            .toList()
            .reversed) {
      _restoreAttackCard(held);
    }
  }
}
