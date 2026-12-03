# Reviewer Model Measurements

This page records the measurements behind defaulting the Claude reviewer to Opus. All comparisons were measured on concrete ids `claude-opus-5-5` vs `claude-sonnet-5-5`. A smaller model as reviewer is not recommended, though `--reviewer AGENT:MODEL` still accepts any listed model.

## Review-Only Replays

7 accepted-and-failing states, four reviews each (28 reviews per model):

| Model | Full catches | Partial catches |
| --- | --- | --- |
| `claude-opus-5-5` | 23 of 28 | 4 more |
| `claude-sonnet-5-5` | 5 of 28 | none (all full) |

## Full Runs on 21 Failing First Commits

| Model | Ending passing commits | Accepted and failing | Other outcomes |
| --- | --- | --- | --- |
| `claude-opus-5-5` | 17 | 3 | 5 not accepted and passing with repairs exhausted; 0 commits where Sonnet ended passing and Opus did not |
| `claude-sonnet-5-5` | 10 | 10 | - |
| Plain builder | 2 | - | - |

## Earlier 10-Task Set

This set had been run before and was no longer held out:

- `claude-opus-5-5`: 9 of 10 clean passes.
- `claude-sonnet-5-5`: 10 of 10.

Across those 71 full-run reviews on both sets above: 0 invalid, 0 unverified, and 1 timeout.

## Separate 10 Fresh Held-Out Tasks

The builder's first commit already passed on all 10 tasks, so the review could not add a pass there:

- `claude-opus-5-5`: 9 of 10 accepted and passing, with all 10 final commits passing and the other one not accepted with repairs exhausted.
- `claude-sonnet-5-5`: accepted all 10 at the first review with zero blocking findings.

## Cost, Latency, and Strictness

- Reviewer spend per run: Opus costs about three to four times as much (~3.2x on the earlier sets, ~4.1x on the held-out set).
- Wall time: Opus takes about half again as long (~1.5x to 1.7x wall time).
- Strictness: Opus asks for changes more often, including on work that already passes its tests, and can end a run not accepted with repairs exhausted.

## Limits

- Only one builder family was tested.
- Tasks came from one benchmark plus four of the maintainer's own.
- The earlier sets were development sets.
- The first 10-task set had been run before and was no longer held out.
- On the 10 fresh held-out tasks, the builder's first commit already passed on all 10, so the review could not add a pass there.
- Sonnet accepting all 10 on the held-out set at the first review with zero blocking findings shows only that it did not object, not that it judged well.
