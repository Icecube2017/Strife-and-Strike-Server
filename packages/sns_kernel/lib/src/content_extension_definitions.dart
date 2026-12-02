part of 'definitions.dart';

/// Binds the resolved outcome of one supported operation, not a state diff
/// measured after reactions have modified the same resources again.
final class ResolveEffect extends EffectDefinition {
  ResolveEffect(this.bind, this.effect) : super(effect.target);
  final String bind;
  final EffectDefinition effect;
}

enum TransferResourceKind { hp, mp, shield }

final class TransferResource extends EffectDefinition {
  const TransferResource({
    required this.resource,
    required this.amount,
    this.from = EffectTarget.selected,
    this.to = EffectTarget.self,
    this.fromReference,
    this.toReference,
  }) : super(from);
  final TransferResourceKind resource;
  final EffectValue amount;
  final EffectTarget from;
  final EffectTarget to;
  final String? fromReference;
  final String? toReference;
}

final class RestrictionEffect extends EffectDefinition {
  const RestrictionEffect({
    required this.tags,
    required this.remove,
    this.query = const CardQuery(),
    this.zone = CardRestrictionZone.hand,
    this.operations = allCardOperations,
    this.stagingTag,
    this.tagNames = const [],
    this.ids = const [],
    this.selection,
    this.source = 'self.id',
    this.allSources = false,
    this.rounds = 1,
    this.clock = DurationClock.anchoredRound,
    EffectTarget target = EffectTarget.selected,
  }) : super(target);
  final bool tags;
  final bool remove;
  final CardQuery query;
  final CardRestrictionZone zone;
  final Set<CardOperation> operations;
  final String? stagingTag;
  final List<String> tagNames;
  final List<String> ids;
  final String? selection;
  final String source;
  final bool allSources;
  final int rounds;
  final DurationClock clock;
}

enum JobKind { schedule, trigger }

final class JobQuery {
  const JobQuery({
    this.ids = const [],
    this.selection,
    this.source = 'self.id',
    this.allSources = false,
    this.phase,
  });
  final List<String> ids;
  final String? selection;
  final String source;
  final bool allSources;
  final SchedulePhase? phase;
}

final class QueryJobs extends EffectDefinition {
  const QueryJobs(this.kind, this.bind, {this.query = const JobQuery()})
    : super(EffectTarget.self);
  final JobKind kind;
  final String bind;
  final JobQuery query;
}

final class CancelJobs extends EffectDefinition {
  const CancelJobs(this.kind, {this.query = const JobQuery()})
    : super(EffectTarget.self);
  final JobKind kind;
  final JobQuery query;
}

final class GrantSkill extends EffectDefinition {
  const GrantSkill(
    this.skillId, {
    this.fromPool = true,
    this.copyFromPool = false,
    this.minimumBaseCooldown = 0,
    this.allowExclusive = false,
    this.remainingUses,
    this.cooldown = 0,
    this.revealed = false,
    EffectTarget target = EffectTarget.selected,
  }) : super(target);
  final String? skillId;
  final bool fromPool;
  final bool copyFromPool;
  final int minimumBaseCooldown;
  final bool allowExclusive;
  final int? remainingUses;
  final int cooldown;
  final bool revealed;
}

final class ChangeSkills extends EffectDefinition {
  const ChangeSkills({
    required this.remove,
    this.query = const SkillQuery(),
    this.to = EffectTarget.self,
    this.toReference,
    this.returnToPool = false,
    this.allowExclusive = false,
    this.endBorrowing = false,
    EffectTarget target = EffectTarget.selected,
  }) : super(target);
  final bool remove;
  final SkillQuery query;
  final EffectTarget to;
  final String? toReference;
  final bool returnToPool;
  final bool allowExclusive;
  final bool endBorrowing;
}
