# Measurements

This page records the empirical evaluations behind `sortie-kit`'s default workflow and reviewer choices, including their scope and limits.

## Matched Comparison: Starting Commit vs Self-Review vs Sortie

We compared four arms on the same committed starting patches (built by `claude-sonnet-5-5` at `high` effort) across 7 matched real-repository tasks (4 failing starting commits and 3 passing controls), graded offline against independent hidden test suites:

- **Arm A (Starting commit):** the initial Sonnet commit with no review.
- **Arm B (Plain self-review):** one follow-up self-review and repair turn by Sonnet (`high` effort) in the same repository.
- **Arm C1 (Sortie + Opus):** `sortie` reviewing the starting commit with `claude-opus-5-5` (`high` effort, same-family) and up to 1 repair round by Sonnet, gated by `--verify-repair-cmd`.
- **Arm C2 (Sortie + Gemini):** `sortie` reviewing the starting commit with default `agy` (`gemini-4-neon-medium`, cross-family) and up to 1 repair round by Sonnet, gated by `--verify-repair-cmd`.

| Task (starting state) | Starting commit | Plain self-review | Sortie + Opus (`high`) | Sortie + Gemini (`medium`) |
| --- | ---: | --- | --- | --- |
| Task 1 (fail) | 0 | 1 (57s) | 1 (1 repair, 2m 37s) | 1 (1 repair, 5m 19s) |
| Task 2 (fail) | 0 | 0 (2m 08s) | 1 (1 repair, 2m 39s) | 1 (1 repair, 4m 19s) |
| Task 3, Open Library author matching (fail) | 0 | 0 (38s) | 1 (1 repair, 3m 37s) | 1 (1 repair, 5m 27s) |
| Task 4 (fail) | 0 | 0 (1m 10s) | 0 (R0 accept, 1m 06s) | 0 (R0 accept, 1m 55s) |
| Task 5 (pass) | 1 | 1 (1m 09s) | 1 (R0 accept, 1m 14s) | 1 (R0 accept, 3m 14s) |
| Task 6 (pass) | 1 | 1 (50s) | 1 (1 repair, 3m 10s) | 1 (R0 accept, 2m 58s) |
| Task 7 (pass) | 1 | 1 (30s) | 1 (R0 accept, 40s) | 1 (R0 accept, 2m 27s) |
| **Matched total (7 tasks)** | **3/7** | **4/7 (+1 rescue, 0 reg)** | **6/7 (+3 rescues, 0 reg)** | **6/7 (+3 rescues, 0 reg)** |
| **Mean R0 review / total wall** | - | 1m 03s wall | 1m 26s R0 / 2m 09s wall | 2m 50s R0 / 3m 40s wall |

### What happened on Task 3 (Open Library author matching)

Sonnet implemented author matching and added unit tests; all 28 local tests passed. The hidden test suite failed (7/8) because the implementation queried a `surname` field that real Open Library `/type/author` records do not have, while the generated tests fabricated `surname=` on their test fixtures. Plain self-review stayed at 7/8. Both Opus and Gemini independently caught the nonexistent field in Sortie's scratch sandbox and accepted a clean repair in 1 round (8/8 hidden tests).

### Scope and limits of the 7-task comparison

- **Sample size:** 7 matched tasks establish an early result, not a universal guarantee across all languages and repositories.
- **Dropped 8th task:** An 8th failing task completed on Arm B (0) and Arm C2 (0), and disconnected during final patch export on Arm C1 when the test host went offline; it is excluded from the 7-task matched total above.
- **Shared miss:** On Task 4, Opus noticed the dropped cookie and flash message but rated the finding `minor` (`ACCEPT`), and Gemini accepted without flagging it; neither rescued Task 4.
- **Two nearby revisions:** During the run, one Opus `ACCEPT` on Task 1 was initially rejected because Opus omitted `"why": ""` on a `ran: true` run entry. That parser bug was fixed (normalizing omitted `why` on `ran: true` to `""`), and the affected cells re-ran cleanly on the fixed revision.
- **Cost and time:** Sortie took roughly 2x (Opus) to 3.5x (Gemini) the wall time of a plain second turn to achieve 3x the rescues (3/4 vs 1/4) with 0/3 regressions.

## Earlier Reviewer Model Measurements (Opus vs Sonnet)

This section records the earlier measurements behind defaulting the Claude reviewer to Opus (`claude-opus-5-5` vs `claude-sonnet-5-5`, measured prior to lowering Claude's default reasoning effort to `high`; exact earlier CLI default effort was higher/unpinned). A smaller model as reviewer is not recommended, though `--reviewer AGENT:MODEL` still accepts any listed model.

### Review-Only Replays

7 accepted-and-failing states, four reviews each (28 reviews per model):

| Model | Full catches | Partial catches |
| --- | --- | --- |
| `claude-opus-5-5` | 23 of 28 | 4 more |
| `claude-sonnet-5-5` | 5 of 28 | none (all full) |

### Full Runs on 21 Failing First Commits

| Model | Ending passing commits | Accepted and failing | Other outcomes |
| --- | --- | --- | --- |
| `claude-opus-5-5` | 17 | 3 | 5 not accepted and passing with repairs exhausted; 0 commits where Sonnet ended passing and Opus did not |
| `claude-sonnet-5-5` | 10 | 10 | - |
| Plain builder | 2 | - | - |

### Earlier 10-Task Set (Development Set)

- `claude-opus-5-5`: 9 of 10 clean passes.
- `claude-sonnet-5-5`: 10 of 10.

Across those 71 full-run reviews on both sets above: 0 invalid, 0 unverified, and 1 timeout.

### Separate 10 Fresh Held-Out Tasks

The builder's first commit already passed on all 10 tasks, so the review could not add a pass there:

- `claude-opus-5-5`: 9 of 10 accepted and passing, with all 10 final commits passing and the other one not accepted with repairs exhausted.
- `claude-sonnet-5-5`: accepted all 10 at the first review with zero blocking findings.

### Earlier Cost, Latency, and Strictness Notes

- Reviewer spend per run: Opus cost about three to four times as much (~3.2x on the earlier sets, ~4.1x on the held-out set).
- Wall time: Opus took about half again as long (~1.5x to 1.7x wall time).
- Strictness: Opus asks for changes more often, including on work that already passes its tests, and can end a run not accepted with repairs exhausted.
- Limits: only one builder family was tested in these earlier sets; the first 10-task set was a development set; on the 10 fresh passing tasks, Sonnet accepting all 10 with zero findings shows only that it did not object, not that it judged well.
