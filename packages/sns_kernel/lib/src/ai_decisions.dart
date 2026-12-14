part of 'engine.dart';

/// Read-only candidate validation reuses the command handlers' validation stage.
extension KernelAiDecisions on GameKernel {
  // A manual ability is one forward-only decision: selecting its parameters
  // cannot reopen the action window. Settlement/trigger choices are separate.
  bool get aiSelectingAbility {
    if (state.preparation != null) return true;
    final choice = state.choice;
    if (choice == null) return false;
    // Decree uses mechanism choices instead of PendingPreparation.
    return choice.options.any((o) => o['action'] == 'decree') ||
        choice.options.any(
          (o) => o['action'] == 'confirm' && o.containsKey('statusId'),
        );
  }

  /// Deterministic completion of already selected parameters, not a policy
  /// action. Callers must submit and journal this command normally.
  KernelCommand? aiAbilityCommit() {
    final preparation = state.preparation;
    if (preparation != null && preparation.ready && state.choice == null) {
      return ConfirmAbilityCommand(preparation.playerId, preparation.id);
    }
    final choice = state.choice;
    if (choice != null && aiSelectingAbility) {
      final options = choice.options.where((o) => o['action'] != 'cancel');
      if (options.length == 1 && options.single['action'] == 'confirm') {
        return ChooseCommand(
          choice.playerId,
          choice.id,
          options.single['optionId']! as String,
        );
      }
    }
    return null;
  }

  // Candidate summaries describe nominal amounts at decision time, not a
  // simulation of future rolls, triggers, local bindings or private variables.
  bool _aiFeatureConditionKnown(ConditionDefinition? condition) =>
      switch (condition) {
        null || PredicateCondition() || ValueCondition() => true,
        AllCondition() => condition.conditions.every(_aiFeatureConditionKnown),
        AnyCondition() => condition.conditions.every(_aiFeatureConditionKnown),
        NotCondition() => _aiFeatureConditionKnown(condition.condition),
        _ => false,
      };

  bool _aiFeatureValueKnown(EffectValue value, {required bool hasTarget}) {
    const fields = {
      ValueField.hp,
      ValueField.missingHp,
      ValueField.maxHp,
      ValueField.maxMp,
      ValueField.attack,
      ValueField.defense,
      ValueField.mp,
      ValueField.shield,
      ValueField.globalRound,
      ValueField.inputNumber,
    };
    const characterProperties = {
      'id',
      'raceId',
      'raceFamily',
      'hp',
      'maxHp',
      'minHp',
      'missingHp',
      'attack',
      'defense',
      'mp',
      'maxMp',
      'maxHand',
      'shield',
      'activeTurn',
      'alive',
    };
    for (final node in _valueTree(value)) {
      if (node.perIntensity || !_aiFeatureConditionKnown(node.when)) {
        return false;
      }
      final ref = node.reference;
      if (ref != null) {
        if (ref == 'input.number' ||
            ref == 'game.round' ||
            ref == 'game.extraTurn') {
          continue;
        }
        final parts = ref.split('.');
        if (parts.length != 2 ||
            !(parts.first == 'self' || parts.first == 'target' && hasTarget) ||
            !characterProperties.contains(parts.last)) {
          return false;
        }
      } else if (node.field != null &&
          (!fields.contains(node.field) ||
              node.subject == ValueSubject.selected && !hasTarget)) {
        return false;
      }
    }
    return true;
  }

  // An optimistic fee bound: adding cards may grant a tag discount or a negative
  // cost modifier. Prune only when even that best case is unaffordable.
  bool _aiCardPrefixCanPay(CharacterInstance actor, List<CardInstance> prefix) {
    if (actor.noMp || identical(_automaticActor, actor)) return true;
    final replaced = _repeatCardReplacements(actor, prefix);
    final traitsBlocked = _blocked(actor, (s) => s.blockTraits);
    final freeTags = traitsBlocked
        ? <String>{}
        : actor.traits.expand((t) => t.definition.freeCardTags).toSet();
    int lowerFee(CardInstance card) {
      if (replaced.containsKey(card.instanceId) ||
          card.definition.tags.any(freeTags.contains)) {
        return 0;
      }
      final base = card.definition.mpCost;
      final bonus = card.definition.actionCostBonus;
      return base + (bonus < 0 ? bonus * 2 : bonus);
    }

    var raw = prefix.fold<int>(0, (n, c) => n + lowerFee(c));
    final hand = actor.hand.where((c) => !c.disabled).toList();
    for (final c in hand.where((c) => !prefix.contains(c))) {
      final fee = lowerFee(c);
      if (fee < 0) raw += fee;
    }
    var discount = _actionDiscount(actor);
    if (!traitsBlocked &&
        actor.traits.any((t) => t.definition.cardMaxTagDiscount)) {
      final tags = hand.fold<int>(
        0,
        (n, c) => c.definition.tags.length > n ? c.definition.tags.length : n,
      );
      if (tags > 0) discount += tags - 1;
    }
    var minimum = (raw - discount).clamp(0, 1000000000);
    for (final status in actor.statuses) {
      final cap = status.definition.cardMpCap;
      if (cap != null && cap < minimum) minimum = cap;
    }
    return state.capFieldCardCost(actor, minimum) <= actor.mp;
  }

  String? aiCommandProblem(
    KernelCommand command, {
    void Function(int)? costQuote,
  }) => _withCommandNumber(
    command,
    () => _aiCommandProblem(command, costQuote: costQuote),
  );

  String? _aiCommandProblem(
    KernelCommand command, {
    void Function(int)? costQuote,
  }) {
    try {
      if (state.finished || state.phase == GamePhase.created) {
        throw StateError('Not a playable game');
      }
      final p = _player(command.playerId);
      if (!p.character.alive) throw StateError('Player is dead');
      if (state.preparation != null &&
          (state.choice == null || command is CancelAbilityCommand)) {
        _submitPreparation(p, command, validateOnly: true);
      } else if (state.choice != null) {
        _submitChoice(p, command, validateOnly: true);
      } else if (state.pending != null) {
        _submitResponse(p, command, validateOnly: true);
      } else {
        final anytime =
            command is UseSkillCommand &&
            _executionSkill(
              p.character,
              _ownedModuleSkill(p.character, command.skillInstanceId),
              command,
            ).definition.anytime;
        final anytimeTrait =
            command is ActivateTraitCommand &&
            p.character.traits.any(
              (t) =>
                  t.instanceId == command.traitInstanceId &&
                  t.definition.active?.anytime == true,
            );
        if (p.id != state.activePlayer.id && !anytime && !anytimeTrait) {
          throw StateError('Not the active player');
        }
        if (state.phase == GamePhase.discard) {
          if (command is! DiscardCommand) throw StateError('Discard required');
          _discard(p.character, command.cardInstanceIds, validateOnly: true);
        } else {
          if (state.phase != GamePhase.action) {
            throw StateError('Not an action window');
          }
          switch (command) {
            case AttackCommand():
              _attack(p, command, validateOnly: true, costQuote: costQuote);
            case PlayCardsCommand():
              _playCards(p, command, validateOnly: true, costQuote: costQuote);
            case UseSkillCommand():
              _useSkill(p, command, validateOnly: true, costQuote: costQuote);
            case ActivateTraitCommand():
              _activateTrait(p.character, command, validateOnly: true);
            case ActivateStatusCommand():
              _activateStatus(
                p.character,
                command.statusInstanceId,
                validateOnly: true,
              );
            case EndTurnCommand():
              break;
            default:
              throw StateError('Wrong decision window');
          }
        }
      }
      return null;
      // A rejected proposal is not executed and consumes no RNG or resources.
      // ignore: avoid_catching_errors
    } on StateError catch (e) {
      return e.message;
    }
  }

  Map<String, Object?> aiObservation(String id) {
    final private = privateView(id);
    // Statistics are not part of the observation whitelist. Avoid rebuilding
    // every historical round for each decision in long matches.
    final public = publicView(includeStatistics: false);
    // Whitelist player-visible views. Never expose saves, RNG, seeds, piles,
    // raw events, statistics internals, or other players' private records.
    final observation = <String, Object?>{
      'public': {
        'ownedTraits': {
          for (final player in state.players)
            player.id: [
              for (final trait in player.character.traits)
                {'definitionId': trait.definition.id},
            ],
        },
        'turnDirection': state.reversedOrder ? -1 : 1,
        'nextRoundDirection': (state.reversedOrder != state.reverseNextRound)
            ? -1
            : 1,
        for (final k in [
          'gameId',
          'version',
          'round',
          'turn',
          'logicalTurn',
          'extraTurn',
          'phase',
          'activePlayerId',
          'duel',
          'players',
          'responseWindow',
          'pending',
          'preparation',
          'outcome',
          'drawPileCount',
          'discardCount',
          'revealedHands',
          'globalEffects',
        ])
          if (public.containsKey(k)) k: public[k],
      },
      'private': {
        'mpFloor': _mpFloor(_player(id).character),
        'aiMemory': {
          'turnsStarted': _player(id).character.turnsStarted,
          'regenProgress': _player(id).character.regenProgress,
          'continuationEntered': _player(id).character.continuationEntered,
          'schedules': [
            for (final job in state.scheduledEffects)
              if (job.sourceId == _player(id).character.instanceId)
                {
                  'anchorId': job.anchorId,
                  'phase': job.phase.name,
                  'due': job.due,
                },
          ],
          'traits': [
            for (final trait in _player(id).character.traits)
              {
                'definitionId': trait.definition.id,
                'activeRound': trait.activeRound,
                'activeUses': trait.activeUses,
                'counters': Map<String, int>.of(trait.counters),
                'uses': {
                  for (final entry in trait.triggerMemory.uses.entries)
                    entry.key.toString(): entry.value,
                },
              },
          ],
        },
        for (final k in [
          'playerId',
          'characterId',
          'version',
          'cards',
          'skills',
          'choice',
          'preparation',
          'responseWindow',
          'marks',
          'variables',
          'actionRecords',
          'traitActions',
          'statusActions',
          'triggerState',
          'canAttack',
          'canPlayCards',
          'attackTargetCandidates',
        ])
          if (private.containsKey(k)) k: private[k],
      },
    };
    return observation;
  }

  AiDecision? aiDecision({
    String? playerId,
    int maximumProposals = 100000,
    List<String> cardPrefix = const [],
    bool allowCardEdits = true,
    bool allowCardBacktracking = true,
    ActivateTraitCommand? traitSelection,
  }) {
    if (state.finished) return null;
    final forced =
        state.choice?.playerId ??
        state.preparation?.playerId ??
        state.pending?.waitingPlayerId;
    if (forced != null && playerId != null && playerId != forced) return null;
    final id = forced ?? playerId ?? state.activePlayer.id;
    final player = _player(id);
    final actor = player.character;
    final observation = aiObservation(id);
    final private = observation['private']! as Map<String, Object?>;
    final candidates = <AiCandidate>[];
    final seen = <String>{};
    var proposals = 0;
    void add(KernelCommand c, {Map<String, Object?> features = const {}}) {
      if (++proposals > maximumProposals) {
        throw const AiCoverageError('candidateProposalBudgetExceeded');
      }
      int? quoted;
      if (aiCommandProblem(c, costQuote: (value) => quoted = value) != null) {
        return;
      }
      final signature = jsonEncode(KernelRecoveryCodec.command(c));
      if (seen.add(signature)) {
        candidates.add(
          AiCandidate(
            c,
            features: {...features, if (quoted != null) 'quotedMpCost': quoted},
          ),
        );
      }
    }

    Map<String, Object?> effectsFeatures(
      List<EffectDefinition> effects, {
      List<String> targets = const [],
      bool attack = false,
      int bonus = 0,
      int? number,
    }) {
      final effectList = _walkEffects(effects).toList();
      var unresolved = 0;
      int amount(EffectDefinition effect, int fallback, EffectValue? value) {
        if (value == null) return fallback;
        // Transient targets belong to the effect's eventual execution frame.
        if (const {
          EffectTarget.statusSource,
          EffectTarget.eventSource,
          EffectTarget.eventTarget,
        }.contains(effect.target)) {
          unresolved++;
          return fallback;
        }
        final resolvedTargets = _effectTargets(actor, targets, effect.target);
        if (!_aiFeatureValueKnown(
          value,
          hasTarget: resolvedTargets.isNotEmpty,
        )) {
          unresolved++;
          return fallback;
        }
        try {
          // Preserve the existing per-effect scale for multi-target effects:
          // use the mean nominal amount, rather than multiplying by target count.
          final subjects = resolvedTargets.isEmpty ? [actor] : resolvedTargets;
          return _withSkillNumber(number, () {
            final total = subjects.fold<int>(
              0,
              (sum, target) => sum + _amount(fallback, value, actor, target),
            );
            return (total / subjects.length).floor();
          });
        } on StateError {
          // An unavailable or invalid operand must not remove legal actions.
          unresolved++;
          return fallback;
        }
      }

      return {
        'targets': targets,
        'attack': attack,
        'attackPower': actor.value(Stat.attack) + bonus,
        'damage': effectList.whereType<DamageEffect>().fold<int>(
          0,
          (s, e) => s + amount(e, e.amount, e.value),
        ),
        'healing': effectList.whereType<HealEffect>().fold<int>(
          0,
          (s, e) => s + amount(e, e.amount, e.value),
        ),
        'shield': effectList.whereType<ShieldEffect>().fold<int>(
          0,
          (s, e) => s + amount(e, e.amount, e.value),
        ),
        'draw': effectList.whereType<DrawEffect>().fold<int>(
          0,
          (s, e) => s + amount(e, e.count, e.value),
        ),
        if (unresolved > 0) 'unresolvedEffectValues': unresolved,
        'statuses': effectList.whereType<ApplyStatus>().length,
        'targetStatusBenefit': effectList
            .whereType<ApplyStatus>()
            .where(
              (e) =>
                  e.target == EffectTarget.selected ||
                  e.target == EffectTarget.selfOrSelected,
            )
            .fold<int>(
              0,
              (sum, e) =>
                  sum +
                  (catalog.statuses[e.statusId]?.negative == true ? -10 : 5),
            ),
        'selfStatusBenefit': effectList
            .whereType<ApplyStatus>()
            .where((e) => e.target == EffectTarget.self)
            .fold<int>(
              0,
              (sum, e) =>
                  sum +
                  (catalog.statuses[e.statusId]?.negative == true ? -10 : 5),
            ),
        'cancel': effectList.any((e) => e is CancelSkill || e is CancelCard),
      };
    }

    // Selection is adapter state: do not spend cards, advance the kernel or run
    // triggers until the complete command is explicitly committed.
    void selectCards(
      List<String> cards,
      int count,
      KernelCommand Function(List<String>) command, {
      required String kind,
      Map<String, Object?> features = const {},
      bool cancellable = false,
    }) {
      final prefix = cardPrefix;
      if (count < 0 ||
          count > cards.length ||
          prefix.length > count ||
          prefix.toSet().length != prefix.length ||
          prefix.any((iid) => !cards.contains(iid))) {
        throw StateError('Invalid card selection prefix');
      }
      final context = <String, Object?>{
        ...features,
        'selectionKind': kind,
        'selectedCardIds': prefix,
        'requiredCardCount': count,
        'discardCount': count,
        'cardCount': prefix.length,
      };
      private['cardSelection'] = context;
      if (prefix.length < count) {
        for (final iid in cards.where((iid) => !prefix.contains(iid))) {
          final card = actor.hand.singleWhere((c) => c.instanceId == iid);
          candidates.add(
            AiCandidate(
              null,
              adapterAction: 'selectCard',
              features: {
                ...context,
                if (kind == 'discard') 'definitionId': card.definition.id,
                'cardInstanceId': iid,
                'cardCount': prefix.length + 1,
                'canCommit': prefix.length + 1 == count,
              },
            ),
          );
        }
      } else {
        add(command(prefix), features: context);
      }
      if (kind != 'activateTrait' && allowCardEdits && allowCardBacktracking) {
        if (prefix.isNotEmpty) {
          candidates.add(
            AiCandidate(null, adapterAction: 'unselectCard', features: context),
          );
        }
        if (prefix.isNotEmpty || cancellable) {
          candidates.add(
            AiCandidate(
              null,
              adapterAction: 'cancelCardSelection',
              features: context,
            ),
          );
        }
      }
    }

    Map<String, Object?> traitFeatures(Map t, Map option, String mode) {
      final trait = actor.traits.firstWhere(
        (trait) => trait.instanceId == t['instanceId'],
      );
      final base = trait.definition.active!;
      final action = base.options.isEmpty ? base : base.options[mode]!;
      return {
        ...effectsFeatures(action.effects, targets: [actor.instanceId]),
        'definitionId': trait.definition.id,
        'traitInstanceId': trait.instanceId,
        'mode': mode,
        'mpCost': option['mpCost'],
        'discardCount': option['discardCount'],
        'markCosts': option['markCosts'],
        'maxUses': t['maxUses'],
        'uses': t['uses'],
        'limitWindow': t['limitWindow'],
      };
    }

    void skills(SkillInstance owned, {PendingResolution? response}) {
      final executions =
          owned.definition.mechanism == SkillMechanism.copyPublicSkill
          ? _copyCandidates(actor, owned)
          : [owned];
      for (final execution in executions) {
        final d = execution.definition;
        if (d.passive ||
            owned.cooldown > 0 ||
            owned.remainingUses == 0 ||
            owned.leasedOut ||
            (response == null && id != state.activePlayer.id && !d.anytime)) {
          continue;
        }
        final targets = _skillTargetCandidates(actor, d);
        final parameter = d.numberParameter;
        var numberMaximum = parameter == null
            ? 0
            : _configuredSkillNumberMaximum(
                actor,
                d,
                parameter,
              ).clamp(0, parameter.maximum);
        final suppressed = _negateSkills(actor);
        if (parameter != null && !suppressed) {
          if (!actor.defenseLife && parameter.lifeCostPerUnit > 0) {
            numberMaximum = numberMaximum.clamp(
              0,
              ((actor.hp - d.lifeCost) ~/ parameter.lifeCostPerUnit).clamp(
                0,
                numberMaximum,
              ),
            );
          }
          if (parameter.markCostId != null) {
            numberMaximum = numberMaximum.clamp(
              0,
              _markCount(actor, parameter.markCostId!).clamp(0, numberMaximum),
            );
          }
        }
        if (response != null && response.maximumDiceResult > 256) {
          throw const AiCoverageError('diceParameterRangeExceeded');
        }
        final Iterable<int?> availableNumbers = parameter == null
            ? <int?>[null]
            : parameter.allowedValues.isNotEmpty
            ? parameter.allowedValues.where(
                (n) => _interactionRulesVersion < 37 || n <= numberMaximum,
              )
            : Iterable<int>.generate(
                (numberMaximum - parameter.minimum + 1).clamp(
                  0,
                  numberMaximum + 1,
                ),
                (index) => parameter.minimum + index,
              );
        final numbers =
            _interactionRulesVersion >= 37 &&
                suppressed &&
                parameter?.countTargets == false
            ? availableNumbers.take(1)
            : availableNumbers;
        final records = d.mechanism == SkillMechanism.replayRecord
            ? [
                for (final r
                    in _recordingModule.records[actor.instanceId] ??
                        <RecordedAction>[])
                  r.id,
              ]
            : <String?>[null];
        final dice =
            response != null && d.effects.any((e) => e is SetDiceResult)
            ? <int?>[for (var n = 1; n <= response.maximumDiceResult; n++) n]
            : <int?>[null];
        final cards = response != null && d.effects.any((e) => e is CancelCard)
            ? <String?>[for (final c in response.cards) c.instanceId]
            : <String?>[null];
        for (final selected in aiSelections(
          targets,
          d.minTargets,
          d.maxTargets,
          ordered: true,
        )) {
          for (final number in numbers) {
            for (final record in records) {
              for (final reverse in record == null ? [false] : [false, true]) {
                for (final die in dice) {
                  for (final card in cards) {
                    add(
                      UseSkillCommand(
                        id,
                        owned.instanceId,
                        targetIds: selected,
                        number: number,
                        recordId: record,
                        reverse: reverse,
                        copiedSkillId: identical(execution, owned)
                            ? null
                            : d.id,
                        pendingActionId: response?.windowId,
                        diceResult: die,
                        cardInstanceId: card,
                      ),
                      features: {
                        ...effectsFeatures(
                          d.effects,
                          targets: selected,
                          number: number,
                        ),
                        'definitionId': d.id,
                        'mpCost': _skillMpCost(actor, d, number: number),
                        if (die != null) 'diceResult': die,
                      },
                    );
                  }
                }
              }
            }
          }
        }
      }
    }

    final choice = state.choice;
    final preparation = state.preparation;
    final pending = state.pending;
    final String phase;
    if (choice != null) {
      phase = 'choice';
      final visible = private['choice']! as Map;
      for (final raw in visible['options']! as List) {
        final option = Map<String, Object?>.from(raw as Map);
        if (aiSelectingAbility && option['action'] == 'cancel') continue;
        add(
          ChooseCommand(id, choice.id, option['optionId']! as String),
          features: {'option': option},
        );
      }
    } else if (preparation != null) {
      phase = 'preparation';
      if (preparation.ready) add(ConfirmAbilityCommand(id, preparation.id));
    } else if (pending != null) {
      phase = 'response';
      add(PassCommand(id, pending.windowId));
      final window = private['responseWindow']! as Map;
      final options = (window['options']! as List).cast<Map>();
      if (window['preparingOptionId'] == null &&
          window['canBeginResponse'] == true) {
        for (final o in options.where(
          (o) => o['enabled'] == true && o['kind'] != 'pass',
        )) {
          add(
            BeginResponseCommand(
              id,
              pending.windowId,
              o['optionId']! as String,
            ),
          );
        }
      }
      for (final o in options.where((o) => o['enabled'] == true)) {
        if (o['kind'] == 'playCard') {
          add(
            RespondCardCommand(
              id,
              pending.windowId,
              o['instanceId']! as String,
            ),
            features: {'protection': true},
          );
        } else if (o['kind'] == 'recordAction') {
          for (final card
              in pending.cards.isEmpty
                  ? <String?>[null]
                  : <String?>[for (final c in pending.cards) c.instanceId]) {
            add(
              RecordActionCommand(
                id,
                pending.windowId,
                o['instanceId']! as String,
                cardInstanceId: card,
              ),
            );
          }
        } else if (o['kind'] == 'useSkill') {
          final owned = actor.skills
              .where((s) => s.instanceId == o['instanceId'])
              .firstOrNull;
          if (owned != null) skills(owned, response: pending);
        }
      }
    } else if (traitSelection != null) {
      phase = id == state.activePlayer.id ? 'action' : 'opportunity';
      if (traitSelection.playerId != id) {
        throw StateError('Card selection actor changed');
      }
      final t = (private['traitActions']! as List).cast<Map>().singleWhere(
        (t) => t['instanceId'] == traitSelection.traitInstanceId,
      );
      final mode = traitSelection.mode;
      final option =
          (t['options']! as List)
              .cast<Map>()
              .where((o) => o['mode'] == mode)
              .firstOrNull ??
          t;
      selectCards(
        (t['cardCandidates']! as List)
            .cast<String>()
            .where(
              (iid) => actor.hand.any(
                (c) =>
                    c.instanceId == iid &&
                    (_interactionRulesVersion < 34 ? c.canUse : c.canDiscard),
              ),
            )
            .toList(),
        option['discardCount']! as int,
        (ids) => ActivateTraitCommand(
          id,
          traitSelection.traitInstanceId,
          cardInstanceIds: ids,
          mode: mode,
        ),
        kind: 'activateTrait',
        features: traitFeatures(t, option, mode),
        cancellable: true,
      );
    } else if (state.phase == GamePhase.discard) {
      phase = 'discard';
      final cards = actor.hand
          .where((c) => c.canDiscard)
          .map((c) => c.instanceId)
          .toList();
      final count = (actor.hand.length - actor.value(Stat.maxHand)).clamp(
        0,
        cards.length,
      );
      selectCards(
        cards,
        count,
        (ids) => DiscardCommand(id, ids),
        kind: 'discard',
      );
    } else {
      phase = id == state.activePlayer.id ? 'action' : 'opportunity';
      if (id == state.activePlayer.id) {
        add(EndTurnCommand(id));
        if (actor.nextActionCard != null && private['canPlayCards'] == true) {
          for (final target in <String?>[
            null,
            for (final p in state.players.where((p) => p.character.alive))
              p.character.instanceId,
          ]) {
            add(PlayCardsCommand(id, const [], targetId: target));
          }
        }
        if (private['canAttack'] == true) {
          for (final p in state.players.where(
            (p) => p.character.alive && p.id != id,
          )) {
            add(
              AttackCommand(id, p.character.instanceId),
              features: effectsFeatures(
                const [],
                targets: [p.character.instanceId],
                attack: true,
              ),
            );
          }
        }
        if (private['canPlayCards'] == true) {
          final hand = actor.hand.where((c) => !c.disabled).toList();
          final batch = [
            for (final iid in cardPrefix)
              hand.singleWhere((c) => c.instanceId == iid),
          ];
          final rootCandidates = List<AiCandidate>.of(candidates);
          if (batch.isNotEmpty) candidates.clear();
          if (batch.isNotEmpty) {
            private['cardSelection'] = {
              'selectionKind': 'playCards',
              'selectedCardIds': cardPrefix,
            };
          }
          for (final card in hand.where(
            (c) =>
                allowCardEdits &&
                !cardPrefix.contains(c.instanceId) &&
                _aiCardPrefixCanPay(actor, [...batch, c]),
          )) {
            candidates.add(
              AiCandidate(
                null,
                adapterAction: 'selectCard',
                features: {
                  ...effectsFeatures(
                    card.definition.effects,
                    attack: card.definition.attacks,
                    bonus: card.definition.attackBonus,
                  ),
                  'canCommit':
                      <String?>[
                        null,
                        for (final p in state.players.where(
                          (p) => p.character.alive,
                        ))
                          p.character.instanceId,
                      ].any(
                        (target) =>
                            aiCommandProblem(
                              PlayCardsCommand(id, [
                                ...cardPrefix,
                                card.instanceId,
                              ], targetId: target),
                            ) ==
                            null,
                      ),
                  'definitionId': card.definition.id,
                  'cardInstanceId': card.instanceId,
                  'selectedCardIds': cardPrefix,
                  'cardCount': batch.length + 1,
                },
              ),
            );
          }
          if (batch.isNotEmpty) {
            if (allowCardEdits && allowCardBacktracking) {
              candidates.add(
                AiCandidate(
                  null,
                  adapterAction: 'unselectCard',
                  features: {'selectedCardIds': cardPrefix},
                ),
              );
              candidates.add(
                AiCandidate(
                  null,
                  adapterAction: 'cancelCardSelection',
                  features: {'selectedCardIds': cardPrefix},
                ),
              );
            }
            final replacements = _repeatCardReplacements(actor, batch);
            final played = [
              for (final card in batch) replacements[card.instanceId] ?? card,
            ];
            for (final target in <String?>[
              null,
              for (final p in state.players.where((p) => p.character.alive))
                p.character.instanceId,
            ]) {
              add(
                PlayCardsCommand(id, cardPrefix, targetId: target),
                features: {
                  ...effectsFeatures(
                    [for (final c in played) ...c.definition.effects],
                    targets: target == null ? [] : [target],
                    attack: batch.every((c) => c.definition.attacks),
                    bonus: played.fold<int>(
                      0,
                      (n, c) => n + c.definition.attackBonus,
                    ),
                  ),
                  'cardCount': batch.length,
                },
              );
            }
            // Keep a payable selection in its window even after the edit
            // budget expires. Only a dead end may fall back to root actions.
            if (candidates.isNotEmpty) {
              return AiDecision(
                decisionId: '${state.gameId}:${state.version}:cards',
                gameVersion: state.version,
                actorId: id,
                phase: 'action',
                observation: observation,
                candidates: candidates,
              );
            }
            candidates.addAll(rootCandidates);
          }
        }
        for (final s in actor.statuses.where(
          (s) => s.definition.active != null,
        )) {
          add(
            ActivateStatusCommand(id, s.instanceId),
            features: {
              ...effectsFeatures(s.definition.active!.effects),
              'definitionId': s.definition.id,
            },
          );
        }
      }
      for (final s in actor.skills) {
        skills(s);
      }
      for (final t in (private['traitActions']! as List).cast<Map>()) {
        if (t['disabledReason'] != null) continue;
        final options = (t['options']! as List).cast<Map>();
        for (final mode in (t['modes']! as List).cast<String>()) {
          final option =
              options.where((o) => o['mode'] == mode).firstOrNull ?? t;
          if (option['disabledReason'] != null) continue;
          final discardCount = option['discardCount']! as int;
          final cards = (t['cardCandidates']! as List)
              .cast<String>()
              .where(
                (iid) => actor.hand.any(
                  (c) =>
                      c.instanceId == iid &&
                      (_interactionRulesVersion < 34 ? c.canUse : c.canDiscard),
                ),
              )
              .toList();
          if (cards.length < discardCount) continue;
          ActivateTraitCommand command(List<String> ids) =>
              ActivateTraitCommand(
                id,
                t['instanceId']! as String,
                cardInstanceIds: ids,
                mode: mode,
              );
          final features = traitFeatures(t, option, mode);
          if (discardCount == 0) {
            add(command(const []), features: features);
          } else if (aiCommandProblem(
                command(cards.take(discardCount).toList()),
              ) ==
              null) {
            candidates.add(
              AiCandidate(
                null,
                adapterAction: 'beginCardSelection',
                features: {
                  ...features,
                  'selectionKind': 'activateTrait',
                  'selectedCardIds': const <String>[],
                  'requiredCardCount': discardCount,
                },
              ),
            );
          }
        }
      }
      if (id != state.activePlayer.id) candidates.add(AiCandidate(null));
    }
    if (candidates.isEmpty) {
      throw AiCoverageError('noLegalCandidates:$phase:$id');
    }
    return AiDecision(
      decisionId:
          '${state.gameId}:${state.version}:$phase:$id:${choice?.id ?? preparation?.id ?? pending?.windowId ?? ''}',
      gameVersion: state.version,
      actorId: id,
      phase: phase,
      observation: observation,
      candidates: candidates,
    );
  }
}
