# Reserve choice progress (legal-progress-v7)

Mina's reserve editor holds a draft until `confirmStaging`. Each edit opens a
new choice, so neither a kernel version change nor a new choice ID is evidence
of progress. `AiArena` now counts all four reserve edit operations across those
changes. Its budget is `32 + 2 * (hand cards + owned staged cards)`. When exhausted,
only legal `skip` / `confirmStaging` choices remain. Selecting an exit increments
`progressInterventions`; observation reads do not. The count is checkpointed,
and completing the window resets it. This applies to learner and opponent seats.

Encoder version 6 / candidate feature schema 4 distinguishes edit direction,
hand versus reserve cards, individual card positions, skip, and confirmation.
The full private choice supplies the draft even when edit candidates are masked.
No runtime option ID is added to the static definition registry. Tensor shapes
and encodings outside reserve choices are unchanged.

Existing frozen schema-3 models remain identifiable, but are not silently
compatible with the new encoding: exact manifest/source checks still apply.
New training runs must freeze this runtime and schema. Old evaluation reports
must not be combined with v7 reports as though they used the same decision policy.

Regression commands (from the repository root):

```text
dart test ai/tests/staging_progress_test.dart
python -m unittest discover -s ai/tests -p test_staging_progress.py -v
```
