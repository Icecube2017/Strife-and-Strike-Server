part of 'engine.dart';

extension _SkillNumberPatches on GameKernel {
  // DeFen-5 has no HP to bound Devotion's life-based numeric input. Its
  // explicit replacement limit is floor(current defense / 2.25). Apply this
  // to the executed definition, so copied Devotion follows the same rule.
  int _patchedSkillNumberMaximum(
    CharacterInstance actor,
    SkillDefinition skill,
    int maximum,
  ) {
    if (_interactionRulesVersion >= 36 &&
        actor.defenseLife &&
        skill.id == '689d093f-20ca-4da5-a798-89173c0e4cc0') {
      return (actor.value(Stat.defense) * 4 ~/ 9).clamp(0, maximum);
    }
    return maximum;
  }
}
