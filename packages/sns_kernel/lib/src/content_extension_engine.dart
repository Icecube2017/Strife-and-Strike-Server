part of 'engine.dart';

extension _ContentExtensions on GameKernel {
  void _checkContentExtension(EffectDefinition e) {
    if (e is ResolveEffect) {
      _checkBinding(e.bind);
      if (!_canResolveContent(e.effect) ||
          e.effect is DamageEffect &&
              (e.effect as DamageEffect).onDamage.isNotEmpty) {
        throw StateError(
          'resolve requires a supported atomic operation without child effects',
        );
      }
      _checkEffects([e.effect]);
    }
    if (e is TransferResource) {
      _checkValue(e.amount);
      if (e.fromReference != null) _checkReference(e.fromReference!);
      if (e.toReference != null) _checkReference(e.toReference!);
      const endpoints = {
        EffectTarget.self,
        EffectTarget.selected,
        EffectTarget.eventSource,
        EffectTarget.eventTarget,
        EffectTarget.statusSource,
      };
      if (!endpoints.contains(e.from) || !endpoints.contains(e.to)) {
        throw StateError('Transfer endpoints must resolve to one character');
      }
    }
    if (e is RestrictionEffect) {
      if (!e.remove &&
          (e.ids.isNotEmpty || e.selection != null || e.allSources)) {
        throw StateError(
          'Restriction selectors and allSources are only for removal',
        );
      }
      _checkSourceReference(e.source);
      _checkCardQuery(e.query);
      if (e.selection != null) _checkReference(e.selection!);
      if (e.ids.length > 1024 || e.ids.any((s) => s.isEmpty)) {
        throw StateError('Invalid restriction IDs');
      }
      if (e.rounds < 1 ||
          e.rounds > 1000000 ||
          e.operations.isEmpty ||
          (e.tags || e.remove) &&
              e.operations.length != allCardOperations.length ||
          e.tags && e.zone != CardRestrictionZone.hand ||
          e.stagingTag != null &&
              (e.zone != CardRestrictionZone.staging ||
                  e.stagingTag!.isEmpty) ||
          !{
            DurationClock.globalRound,
            DurationClock.anchoredRound,
          }.contains(e.clock) ||
          !e.remove && e.tags && e.tagNames.isEmpty ||
          e.tagNames.length > 128 ||
          e.tagNames.any((t) => t.isEmpty)) {
        throw StateError('Invalid restriction definition');
      }
    }
    if (e is QueryJobs || e is CancelJobs) {
      final q = e is QueryJobs ? e.query : (e as CancelJobs).query;
      final kind = e is QueryJobs ? e.kind : (e as CancelJobs).kind;
      _checkSourceReference(q.source);
      if (q.selection != null) _checkReference(q.selection!);
      if (q.ids.length > 1024 ||
          q.ids.any((s) => s.isEmpty) ||
          kind == JobKind.trigger && q.phase != null) {
        throw StateError('Invalid job query');
      }
      if (e is QueryJobs) _checkBinding(e.bind);
    }
    if (e is GrantSkill) {
      final skill = e.skillId == null
          ? null
          : _require(catalog.skills, e.skillId!);
      if ((skill == null && !e.copyFromPool) ||
          (e.copyFromPool && !e.fromPool) ||
          e.minimumBaseCooldown < 0 ||
          (skill?.exclusive == true && !e.allowExclusive) ||
          e.cooldown < 0 ||
          e.cooldown > 1000000 ||
          e.remainingUses != null &&
              (e.remainingUses! < 1 || e.remainingUses! > 1000000)) {
        throw StateError('Invalid skill grant policy');
      }
    }
    if (e is ChangeSkills) {
      _checkSkillQuery(e.query);
      if (e.toReference != null) _checkReference(e.toReference!);
      if (!e.remove && e.returnToPool) {
        throw StateError('Transferred skills cannot also return to the pool');
      }
      if (!{EffectTarget.self, EffectTarget.selected}.contains(e.to)) {
        throw StateError('Invalid skill recipient');
      }
    }
  }

  bool _isContentExtension(EffectDefinition e) =>
      e is TransferResource ||
      e is RestrictionEffect ||
      e is QueryJobs ||
      e is CancelJobs ||
      e is GrantSkill ||
      e is ChangeSkills;

  void _bindContentResult(String bind, Map<String, Object?> value) {
    if (_abilityLocals.containsKey(bind)) {
      throw StateError('Local result is already bound: $bind');
    }
    _abilityLocals[bind] = _freezeEventData(value);
  }

  Map<String, Object?> _contentResult(
    List<Map<String, Object?>> rows, {
    List<String> ids = const [],
    int? amount,
  }) => {
    'amount':
        amount ?? rows.fold<int>(0, (n, r) => n + (r['amount'] as int? ?? 0)),
    'delta': rows.fold<int>(0, (n, r) => n + (r['delta'] as int? ?? 0)),
    'actualHpLost': rows.fold<int>(
      0,
      (n, r) => n + (r['actualHpLost'] as int? ?? 0),
    ),
    'shieldAbsorbed': rows.fold<int>(
      0,
      (n, r) => n + (r['shieldAbsorbed'] as int? ?? 0),
    ),
    'intensityDelta': rows.fold<int>(
      0,
      (n, r) => n + (r['intensityDelta'] as int? ?? 0),
    ),
    'count': ids.length,
    'ids': ids,
    'byTarget': rows,
  };

  bool _canResolveContent(EffectDefinition e) =>
      _isContentExtension(e) && e is! QueryJobs ||
      e is DamageEffect ||
      e is PayMp ||
      e is PayLife ||
      e is ModifyMp ||
      e is HealEffect ||
      e is RestoreLife ||
      e is SetLife ||
      e is ShieldEffect ||
      e is DrawEffect ||
      e is RandomDiscard ||
      e is GrantActions ||
      e is ApplyStatus ||
      e is RemoveStatuses ||
      e is ModifyMark ||
      e is ModifyCooldown ||
      e is ScheduleEffect ||
      e is ArmTrigger ||
      (e is ModifyStat && e.onClamp.isEmpty);

  void _resolveContentResult(
    CharacterInstance actor,
    List<String> selected,
    ResolveEffect e,
    void Function() complete, {
    required int multiplier,
    AttackPacket? packet,
  }) {
    final locals = _abilityLocals;
    final trigger = _currentTrigger;
    final origin = _effectStatus;
    final rolled = _rolled;
    final number = _abilityNumber;
    void inContext(void Function() action) {
      final oldLocals = _abilityLocals;
      final oldTrigger = _currentTrigger;
      final oldOrigin = _effectStatus;
      final oldRolled = _rolled;
      final oldNumber = _abilityNumber;
      _abilityLocals = locals;
      _currentTrigger = trigger;
      _effectStatus = origin;
      _rolled = rolled;
      _abilityNumber = number;
      try {
        action();
      } finally {
        _abilityLocals = oldLocals;
        _currentTrigger = oldTrigger;
        _effectStatus = oldOrigin;
        _rolled = oldRolled;
        _abilityNumber = oldNumber;
      }
    }

    void finish(Map<String, Object?> result) {
      final previous = _abilityLocals;
      _abilityLocals = locals;
      try {
        _bindContentResult(e.bind, result);
      } finally {
        _abilityLocals = previous;
      }
      complete();
    }

    final child = e.effect;
    if (_isContentExtension(child)) {
      finish(_executeContentExtension(actor, selected, child, multiplier));
      return;
    }
    final targets = _effectRecipients(
      actor,
      selected,
      child.target,
      attackPacket: packet,
    ).where((c) => c.alive).toList();
    if (child is DamageEffect) {
      final events = <Map<String, Object?>>[];
      void next(int i) {
        if (i == targets.length || !actor.alive) {
          final rows = [
            for (final d in events)
              <String, Object?>{
                'targetId': d['targetId'],
                'amount': d['amount'],
                'delta': -(d['actualHpLost'] as int? ?? 0),
                'actualHpLost': d['actualHpLost'] ?? 0,
                'shieldAbsorbed': d['shieldAbsorbed'] ?? 0,
              },
          ];
          final result = _contentResult(
            rows,
            ids: rows.map((r) => r['targetId']! as String).toSet().toList(),
          );
          if (_settlingAttack) {
            finish(result);
          } else {
            _settleDeaths(() => finish(result));
          }
          return;
        }
        inContext(() {
          final sourceId =
              _currentTrigger?.status?.sourceId ?? _effectStatus?.sourceId;
          final source = child.sourceless
              ? null
              : child.fromStatusSource
              ? (sourceId == null ? null : _character(sourceId))
              : actor;
          final start = state.events.length;
          final status = _currentTrigger?.status ?? _effectStatus;
          _damageAsync(
            source,
            targets[i],
            _amount(child.amount, child.value, actor, targets[i]) * multiplier +
                _nightmareDamageBonus(status),
            child.kind,
            () {
              _healNightmareDamage(status, targets[i], start);
              next(i + 1);
            },
            attack: packet != null,
            packet: packet,
            secondary: packet != null,
            deferDeaths: true,
            resultEvents: events,
          );
        });
      }

      next(0);
      return;
    }
    if (child is ScheduleEffect || child is ArmTrigger) {
      final before = {
        ...state.scheduledEffects.map((j) => j.id),
        ...state.armedTriggers.map((j) => j.id),
      };
      _effects(actor, selected, [child], multiplier: multiplier);
      final ids = [
        ...state.scheduledEffects.map((j) => j.id),
        ...state.armedTriggers.map((j) => j.id),
      ].where((id) => !before.contains(id)).toList();
      finish(_contentResult(const [], ids: ids, amount: ids.length));
      return;
    }
    int measure(CharacterInstance c) => switch (child) {
      PayMp() || ModifyMp() => c.mp,
      PayLife() || HealEffect() || RestoreLife() || SetLife() => c.hp,
      ShieldEffect() => c.shield,
      DrawEffect() || RandomDiscard() => c.hand.length,
      GrantActions() => c.actionsRemaining,
      ModifyStat() => c.value(child.stat),
      ApplyStatus() =>
        c.statuses
            .where((s) => s.definition.id == child.statusId)
            .fold(0, (n, s) => n + s.stacks),
      RemoveStatuses() => c.statuses.fold(0, (n, s) => n + s.stacks),
      ModifyMark() =>
        c.marks
            .where((m) => m.definition.id == child.markId)
            .fold(0, (n, m) => n + m.count),
      ModifyCooldown() => c.skills.fold(0, (n, s) => n + s.cooldown),
      _ => throw StateError('Operation cannot bind a resolved result'),
    };
    final before = {for (final t in targets) t.instanceId: measure(t)};
    Map<String, Map<String, Object?>> objects(CharacterInstance c) => {
      if (child is ApplyStatus || child is RemoveStatuses)
        for (final s in c.statuses)
          s.instanceId: {
            'id': s.instanceId,
            'definitionId': s.definition.id,
            'ownerId': c.instanceId,
            'stacks': s.stacks,
            'intensity': s.intensity,
          },
      if (child is ModifyMark)
        for (final m in c.marks)
          m.instanceId: {
            'id': m.instanceId,
            'definitionId': m.definition.id,
            'ownerId': c.instanceId,
            'count': m.count,
          },
      if (child is ModifyCooldown)
        for (final s in c.skills)
          s.instanceId: {
            'id': s.instanceId,
            'definitionId': s.definition.id,
            'ownerId': c.instanceId,
            'cooldown': s.cooldown,
          },
    };
    final beforeObjects = {for (final t in targets) t.instanceId: objects(t)};
    final cards = {
      for (final t in targets)
        t.instanceId: t.hand.map((c) => c.instanceId).toSet(),
    };
    _effects(
      actor,
      selected,
      [child],
      multiplier: multiplier,
      attackPacket: packet,
    );
    final rows = <Map<String, Object?>>[];
    final ids = <String>{};
    final changedObjects = <Map<String, Object?>>[];
    for (final t in targets) {
      final delta = measure(t) - before[t.instanceId]!;
      final oldObjects = beforeObjects[t.instanceId]!;
      final newObjects = objects(t);
      final changed = <String>[];
      for (final id in {...oldObjects.keys, ...newObjects.keys}) {
        if (jsonEncode(oldObjects[id]) == jsonEncode(newObjects[id])) continue;
        changed.add(id);
        changedObjects.add({
          ...?newObjects[id],
          if (newObjects[id] == null) ...oldObjects[id]!,
          'removed': newObjects[id] == null,
        });
      }
      final intensityDelta =
          newObjects.values.fold<int>(
            0,
            (n, r) => n + (r['intensity'] as int? ?? 0),
          ) -
          oldObjects.values.fold<int>(
            0,
            (n, r) => n + (r['intensity'] as int? ?? 0),
          );
      rows.add({
        'targetId': t.instanceId,
        'amount': delta.abs(),
        'delta': delta,
        'intensityDelta': intensityDelta,
      });
      if (child is DrawEffect || child is RandomDiscard) {
        final after = t.hand.map((c) => c.instanceId).toSet();
        ids.addAll(after.difference(cards[t.instanceId]!));
        ids.addAll(cards[t.instanceId]!.difference(after));
      } else if (oldObjects.isNotEmpty || newObjects.isNotEmpty) {
        ids.addAll(changed);
      } else if (delta != 0) {
        ids.add(t.instanceId);
      }
    }
    finish({
      ..._contentResult(rows, ids: ids.toList()),
      'objects': changedObjects,
    });
  }

  CharacterInstance _contentSource(
    String ref,
    CharacterInstance actor,
    CharacterInstance target,
  ) {
    final id = _referenceValue(ref, actor, target);
    if (id is! String) {
      throw StateError('Source reference must resolve to a character');
    }
    return _character(id);
  }

  Map<String, Object?> _executeContentExtension(
    CharacterInstance actor,
    List<String> selected,
    EffectDefinition e,
    int multiplier,
  ) {
    if (_previewMode) {
      throw const PreviewBoundary('unprojectedContentOperation');
    }
    if (e is TransferResource) {
      return _transferResource(actor, selected, e, multiplier);
    }
    if (e is RestrictionEffect) return _changeRestrictions(actor, selected, e);
    if (e is QueryJobs || e is CancelJobs) {
      final kind = e is QueryJobs ? e.kind : (e as CancelJobs).kind;
      final query = e is QueryJobs ? e.query : (e as CancelJobs).query;
      final target = selected.isEmpty ? actor : _character(selected.first);
      final source = _contentSource(query.source, actor, target);
      Set<String>? chosen;
      if (query.selection != null) {
        final value = _referenceValue(query.selection!, actor, target);
        final values = value is Map ? value['ids'] : value;
        if (values is! List || values.any((v) => v is! String)) {
          throw StateError('Job selection requires a bound handle');
        }
        chosen = values.cast<String>().toSet();
      }
      bool matches(String id, String owner) =>
          (query.allSources || owner == source.instanceId) &&
          (query.ids.isEmpty || query.ids.contains(id)) &&
          (chosen == null || chosen.contains(id));
      final jobs = kind == JobKind.schedule
          ? [
              for (final j in state.scheduledEffects)
                if (matches(j.id, j.sourceId) &&
                    (query.phase == null || query.phase == j.phase))
                  <String, Object?>{
                    'id': j.id,
                    'sourceId': j.sourceId,
                    'anchorId': j.anchorId,
                    'phase': j.phase.name,
                    'due': j.due,
                  },
            ]
          : [
              for (final j in state.armedTriggers)
                if (matches(j.id, j.ownerId))
                  <String, Object?>{'id': j.id, 'sourceId': j.ownerId},
            ];
      final ids = jobs.map((j) => j['id']! as String).toList();
      final result = {
        ..._contentResult(const [], ids: ids, amount: ids.length),
        'jobs': jobs,
      };
      if (e is QueryJobs) {
        _bindContentResult(e.bind, result);
      } else {
        state.scheduledEffects.removeWhere(
          (j) => kind == JobKind.schedule && ids.contains(j.id),
        );
        state.armedTriggers.removeWhere(
          (j) => kind == JobKind.trigger && ids.contains(j.id),
        );
        _event('contentJobsCancelled', {
          'sourceId': actor.instanceId,
          'kind': kind.name,
          'ids': ids,
        });
      }
      return result;
    }
    if (e is GrantSkill || e is ChangeSkills) {
      return _changeContentSkills(actor, selected, e);
    }
    throw StateError('Unsupported content extension');
  }

  List<CharacterInstance> _contentEndpoint(
    CharacterInstance actor,
    List<String> selected,
    EffectTarget target,
    String? ref,
  ) {
    if (ref == null) {
      return _effectRecipients(
        actor,
        selected,
        target,
      ).where((c) => c.alive).toList();
    }
    final value = _referenceValue(
      ref,
      actor,
      selected.isEmpty ? actor : _character(selected.first),
    );
    final resolved = value is Map && value['kind'] == 'characters'
        ? (value['items'] as List).map((r) => (r as Map)['instanceId']).toList()
        : value;
    final ids = resolved is String
        ? [resolved]
        : resolved is List
        ? resolved.cast<String>()
        : throw StateError('Resource endpoint must contain character IDs');
    return _effectRecipients(
      actor,
      ids,
      EffectTarget.selected,
    ).where((c) => c.alive).toSet().toList();
  }

  Map<String, Object?> _transferResource(
    CharacterInstance actor,
    List<String> selected,
    TransferResource e,
    int multiplier,
  ) {
    final froms = _contentEndpoint(actor, selected, e.from, e.fromReference);
    final tos = _contentEndpoint(actor, selected, e.to, e.toReference);
    if (froms.isEmpty || tos.isEmpty) return _contentResult(const []);
    if (froms.length != 1 || tos.length != 1) {
      throw StateError('Resource transfer requires one source and recipient');
    }
    final from = froms.single, to = tos.single;
    if (from == to) return _contentResult(const []);
    final wanted = (_amount(0, e.amount, actor, from) * multiplier).clamp(
      0,
      1000000000,
    );
    final available = switch (e.resource) {
      TransferResourceKind.hp => from.hp,
      TransferResourceKind.mp => from.mp,
      TransferResourceKind.shield => from.shield,
    };
    final capacity = switch (e.resource) {
      TransferResourceKind.hp => to.value(Stat.maxHp) - to.hp,
      TransferResourceKind.mp => to.value(Stat.maxMp) - to.mp,
      TransferResourceKind.shield => 1000000000 - to.shield,
    };
    final blocked = switch (e.resource) {
      TransferResourceKind.mp =>
        from.noMp || to.noMp || _blocked(to, (s) => s.blockMpRegen),
      TransferResourceKind.hp =>
        from.defenseLife ||
            to.defenseLife ||
            from.lifeLocked ||
            to.lifeLocked ||
            _summonHealingBlocked(to) ||
            to.traits.any((t) => t.definition.healingForbidden),
      TransferResourceKind.shield => false,
    };
    final n = blocked
        ? 0
        : wanted
              .clamp(0, available.clamp(0, 1000000000))
              .clamp(0, capacity.clamp(0, 1000000000));
    if (n == 0) return _contentResult(const []);
    switch (e.resource) {
      case TransferResourceKind.mp:
        final previousFrom = from.mp, previousTo = to.mp;
        from.mp -= n;
        to.mp += n;
        _negativeMpCrossed(actor, from, previousFrom);
        _negativeMpCrossed(actor, to, previousTo);
        if (previousFrom > 0 &&
            from.mp == 0 &&
            from.race.regenMode == MpRegenMode.refillAfterExhaustion) {
          from.refillAfterExhaustionPending = true;
        }
        for (final pair in [(from, -n), (to, n)]) {
          _scoreResourceChange(actor, pair.$1, pair.$2);
          _event('mpChanged', {
            'sourceId': actor.instanceId,
            'targetId': pair.$1.instanceId,
            'amount': pair.$2,
            'nominalAmount': pair.$2,
            'overflow': 0,
          });
        }
      case TransferResourceKind.hp:
        from.hp -= n;
        to.hp += n;
        to.healedThisGlobalRound += n;
        _event('lifePaid', {'actorId': from.instanceId, 'amount': n});
        _scoreHealing(to, n, n, capacity);
        _event('healed', {
          'sourceId': actor.instanceId,
          'targetId': to.instanceId,
          'amount': n,
          'requestedAmount': n,
          'resolvedAmount': n,
          'overheal': 0,
          'ignoredHealing': 0,
        });
        _normalize(from);
        _normalize(to);
      case TransferResourceKind.shield:
        from.shield -= n;
        var remaining = n;
        for (final shield in from.temporaryShields) {
          final used = shield.remaining.clamp(0, remaining);
          if (used > 0) {
            to.temporaryShields.add(
              TemporaryShield(
                remaining: used,
                expires: shield.expires,
                anchor: shield.anchor,
              ),
            );
          }
          shield.remaining -= used;
          remaining -= used;
        }
        from.temporaryShields.removeWhere((s) => s.remaining <= 0);
        _performance.shieldRemoved(actor, from, n);
        _effects(
          actor,
          [to.instanceId],
          [ShieldEffect(n, target: EffectTarget.selected)],
        );
        _event('shieldTransferred', {
          'sourceId': from.instanceId,
          'targetId': to.instanceId,
          'amount': n,
        });
        if (from.shield == 0) {
          _event('shieldBroken', {
            'sourceId': actor.instanceId,
            'targetId': from.instanceId,
          });
        }
    }
    return _contentResult(
      [
        {'targetId': from.instanceId, 'amount': n, 'delta': -n},
        {'targetId': to.instanceId, 'amount': n, 'delta': n},
      ],
      ids: [from.instanceId, to.instanceId],
      amount: n,
    );
  }

  Iterable<CardInstance> _restrictionCards() sync* {
    final seen = <String>{};
    for (final card in [
      ...state.drawPile,
      ...state.discardPile,
      for (final p in state.players) ...p.character.hand,
      for (final p in state.players) ...p.character.preparedCards,
      for (final p in state.players)
        if (p.character.nextActionCard case final card?) card,
      for (final h in state.cardCustody.entries) h.card,
    ]) {
      if (seen.add(card.instanceId)) yield card;
    }
  }

  void _refreshCardRestrictionSummary(CardInstance card) {
    // Legacy deadlines belong to the legacy lock, never to a newer source.
    if (card.legacyDisabled) return;
    if (card.restrictions.isEmpty) {
      if (!card.legacyDisabled) {
        card.disabledUntilAnchor = null;
        card.disabledUntilRound = null;
      }
      return;
    }
    card.disabledUntilAnchor = card.restrictions
        .map((r) => r.anchor)
        .whereType<AnchorExpiry>()
        .firstOrNull;
    card.disabledUntilRound = card.restrictions
        .map((r) => r.untilRound)
        .whereType<int>()
        .firstOrNull;
  }

  Map<String, int> _restrictedTagView(CharacterInstance c) => {
    ...c.restrictedCardTags,
    for (final r in c.tagRestrictions)
      if (r.tag != null && r.untilRound != null) r.tag!: r.untilRound!,
  };

  Map<String, List<Map<String, Object?>>> _anchoredTagView(
    CharacterInstance c,
  ) {
    final result = <String, List<Map<String, Object?>>>{
      for (final e in c.anchoredCardTags.entries)
        e.key: e.value.map((a) => a.toJson()).toList(),
    };
    for (final r in c.tagRestrictions) {
      if (r.tag != null && r.anchor != null) {
        result.putIfAbsent(r.tag!, () => []).add(r.anchor!.toJson());
      }
    }
    return result;
  }

  ContentRestriction _addSourceRestriction(
    CharacterInstance source,
    CharacterInstance owner, {
    CardInstance? card,
    String? tag,
    required int rounds,
    required DurationClock clock,
    Set<CardOperation> operations = allCardOperations,
  }) {
    final list = card?.restrictions ?? owner.tagRestrictions;
    if (list.length >= 128) throw StateError('Too many source restrictions');
    final restriction = ContentRestriction(
      state.id('restriction'),
      source.instanceId,
      tag: tag,
      operations: operations,
      anchor: clock == DurationClock.anchoredRound
          ? _newAnchorExpiry(rounds)
          : null,
      untilRound: clock == DurationClock.globalRound
          ? state.round + rounds
          : null,
    );
    list.add(restriction);
    if (card != null) _refreshCardRestrictionSummary(card);
    return restriction;
  }

  void _expireSourceRestrictions({String? playerId, bool atEnd = false}) {
    bool due(ContentRestriction r) => r.anchor != null
        ? playerId != null &&
              _anchorExpiryDue(r.anchor!, playerId, atEnd: atEnd)
        : playerId == null &&
              r.untilRound != null &&
              r.untilRound! <= state.round;
    for (final card in _restrictionCards()) {
      final was = card.disabled;
      card.restrictions.removeWhere(due);
      _refreshCardRestrictionSummary(card);
      if (was && !card.disabled && _cardOwnerId(card) != null) {
        _event('handCardEnabled', {'ownerId': _cardOwnerId(card), 'count': 1});
      }
    }
    for (final p in state.players) {
      p.character.tagRestrictions.removeWhere(due);
    }
  }

  Map<String, Object?> _changeRestrictions(
    CharacterInstance actor,
    List<String> selected,
    RestrictionEffect e,
  ) {
    final ids = <String>[];
    final restrictionIds = <String>[];
    for (final target in _effectRecipients(
      actor,
      selected,
      e.target,
    ).where((c) => c.alive)) {
      final source = _contentSource(e.source, actor, target);
      Set<String>? chosen;
      if (e.selection != null) {
        final raw = _referenceValue(e.selection!, actor, target);
        final list = raw is Map ? raw['restrictionIds'] : raw;
        if (list is! List || list.any((v) => v is! String)) {
          throw StateError('Restriction selection requires IDs');
        }
        chosen = list.cast<String>().toSet();
      }
      bool matches(ContentRestriction r) =>
          (e.ids.isEmpty || e.ids.contains(r.id)) &&
          (chosen == null || chosen.contains(r.id)) &&
          (e.allSources || r.sourceId == source.instanceId) &&
          (!e.tags || e.tagNames.isEmpty || e.tagNames.contains(r.tag));
      if (e.tags) {
        if (e.remove) {
          final removed = target.tagRestrictions
              .where(matches)
              .map((r) => r.id)
              .toList();
          ids.addAll(removed);
          restrictionIds.addAll(removed);
          target.tagRestrictions.removeWhere(matches);
          if (e.allSources && e.ids.isEmpty && e.selection == null) {
            for (final tag in {
              ...target.restrictedCardTags.keys,
              ...target.anchoredCardTags.keys,
            }.toList()) {
              if (e.tagNames.isEmpty || e.tagNames.contains(tag)) {
                ids.add(tag);
                target.restrictedCardTags.remove(tag);
                target.anchoredCardTags.remove(tag);
              }
            }
          }
        } else {
          for (final tag in e.tagNames) {
            final added = _addSourceRestriction(
              source,
              target,
              tag: tag,
              rounds: e.rounds,
              clock: e.clock,
            );
            ids.add(added.id);
            restrictionIds.add(added.id);
            _event('cardTagRestricted', {
              'sourceId': source.instanceId,
              'targetId': target.instanceId,
              'tag': tag,
              'durationRounds': e.rounds,
            });
          }
        }
      } else {
        final cards = switch (e.zone) {
          CardRestrictionZone.hand => target.hand,
          CardRestrictionZone.staging =>
            state.cardCustody.staging
                .where(
                  (s) =>
                      s.holderId == target.instanceId &&
                      (e.stagingTag == null || s.tags.contains(e.stagingTag)),
                )
                .map((s) => s.held.card),
        };
        for (final card in cards.where(
          (c) => _matchesCard(c, e.query, actor, target),
        )) {
          final was = card.disabled;
          if (e.remove) {
            final removed = card.restrictions.where(matches).toList();
            restrictionIds.addAll(removed.map((r) => r.id));
            card.restrictions.removeWhere(matches);
            if (e.allSources &&
                e.ids.isEmpty &&
                e.selection == null &&
                card.legacyDisabled) {
              card.disabled = false;
              card.disabledUntilRound = null;
              card.disabledUntilAnchor = null;
            }
            if (removed.isNotEmpty || was && !card.disabled) {
              ids.add(card.instanceId);
            }
          } else {
            final added = _addSourceRestriction(
              source,
              target,
              card: card,
              rounds: e.rounds,
              clock: e.clock,
              operations: e.operations,
            );
            restrictionIds.add(added.id);
            ids.add(card.instanceId);
          }
          _refreshCardRestrictionSummary(card);
          if (e.zone == CardRestrictionZone.hand && was && !card.disabled) {
            _event('handCardEnabled', {
              'ownerId': target.instanceId,
              'count': 1,
            });
          }
          if (e.zone == CardRestrictionZone.hand && !was && card.disabled) {
            _event('handCardsDisabled', {
              'sourceId': source.instanceId,
              'targetId': target.instanceId,
              'count': 1,
              'durationRounds': e.rounds,
            });
          }
        }
      }
    }
    return {
      ..._contentResult(const [], ids: ids, amount: ids.length),
      'restrictionIds': restrictionIds,
    };
  }

  Map<String, Object?> _changeContentSkills(
    CharacterInstance actor,
    List<String> selected,
    EffectDefinition e,
  ) {
    final ids = <String>[];
    for (final target in _effectRecipients(
      actor,
      selected,
      e.target,
    ).where((c) => c.alive)) {
      if (e is GrantSkill) {
        SkillDefinition? definition = catalog.skills[e.skillId];
        if (e.copyFromPool) {
          if (_previewMode) throw const PreviewBoundary('unprojectedSkillPool');
          final stock = <String, SkillDefinition>{
            for (final skill in state.skillPool)
              if ((e.skillId == null || skill.definition.id == e.skillId) &&
                  !skill.definition.exclusive &&
                  !skill.definition.passive &&
                  skill.definition.cooldown >= e.minimumBaseCooldown &&
                  !(rules.enforceSkillUniqueness
                          ? state.players.expand((p) => p.character.skills)
                          : target.skills)
                      .any((s) => s.definition.id == skill.definition.id))
                skill.definition.id: skill.definition,
          }.values.toList();
          if (stock.isEmpty) continue;
          definition = stock[_nextInt(stock.length)];
        }
        if (definition == null) continue;
        if (definition.exclusive && !e.allowExclusive) continue;
        final grantedDefinition = definition;
        if (target.skills.any((s) => s.definition.id == grantedDefinition.id)) {
          continue;
        }
        if (!e.copyFromPool &&
            rules.enforceSkillUniqueness &&
            !definition.exclusive &&
            state.players.any(
              (p) => p.character.skills.any(
                (s) => s.definition.id == grantedDefinition.id,
              ),
            )) {
          continue;
        }
        final pooled = state.skillPool
            .where((s) => s.definition.id == grantedDefinition.id)
            .firstOrNull;
        if (e.fromPool && pooled == null) continue;
        final skill = e.fromPool && !e.copyFromPool
            ? pooled!
            : SkillInstance(state.id('skill'), definition);
        if (!e.copyFromPool && (rules.enforceSkillUniqueness || e.fromPool)) {
          state.skillPool.removeWhere(
            (s) =>
                s.definition.id == grantedDefinition.id &&
                (rules.enforceSkillUniqueness || identical(s, skill)),
          );
        }
        skill.remainingUses = e.remainingUses;
        skill.revealed = e.revealed;
        _setSkillCooldown(skill, e.cooldown, preserveAnchor: false);
        target.skills.add(skill);
        ids.add(skill.instanceId);
        if (skill.revealed) {
          state.publicSkillHistory[definition.id] = definition;
        }
        _event('contentSkillGranted', {
          'sourceId': actor.instanceId,
          'targetId': target.instanceId,
          'instanceId': skill.instanceId,
          'definitionId': definition.id,
        });
      } else if (e is ChangeSkills) {
        final destinations = e.remove
            ? <CharacterInstance>[]
            : _contentEndpoint(actor, selected, e.to, e.toReference);
        if (!e.remove && destinations.length != 1) {
          throw StateError('Skill transfer requires one recipient');
        }
        final recipient = destinations.firstOrNull;
        if (recipient == target) continue;
        for (final skill
            in target.skills
                .where(
                  (s) => _matchesSkillData(
                    _skillQueryData(s, target.instanceId),
                    e.query,
                    actor,
                    target,
                  ),
                )
                .toList()) {
          if (skill.definition.exclusive && !e.allowExclusive) continue;
          if ((skill.borrowed || skill.leasedOut) && !e.endBorrowing) continue;
          if (skill.borrowed) {
            if (e.remove && _skillBorrowModule.release(skill)) {
              ids.add(skill.instanceId);
            }
            continue;
          }
          if (recipient?.skills.any(
                (s) =>
                    s.definition.id == skill.definition.id &&
                    !(e.endBorrowing && skill.leasedOut && s.borrowed),
              ) ??
              false) {
            continue;
          }
          if (skill.leasedOut && !_skillBorrowModule.release(skill)) continue;
          if (!target.skills.remove(skill)) continue;
          if (recipient != null) {
            recipient.skills.add(skill);
          } else if (e.returnToPool &&
              !skill.definition.exclusive &&
              setup.skillPool.contains(skill.definition.id) &&
              !state.players.any(
                (p) => p.character.skills.any(
                  (s) => s.definition.id == skill.definition.id,
                ),
              ) &&
              !state.skillPool.any(
                (s) => s.definition.id == skill.definition.id,
              )) {
            state.skillPool.add(
              SkillInstance(skill.instanceId, skill.definition),
            );
          }
          ids.add(skill.instanceId);
          _event(e.remove ? 'contentSkillRemoved' : 'contentSkillTransferred', {
            'sourceId': actor.instanceId,
            'targetId': target.instanceId,
            if (recipient != null) 'recipientId': recipient.instanceId,
            'instanceId': skill.instanceId,
            'definitionId': skill.definition.id,
          });
        }
      }
    }
    return _contentResult(const [], ids: ids, amount: ids.length);
  }
}
