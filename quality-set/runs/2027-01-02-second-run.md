# Second recorded run, 2027-01-02 (task 3.5)

42 sessions through the runner's critic sessions at otaman-runner `f948091` (PR 107), all
completed: 18 proposal sessions with rubric 1.2.0 and `haiku` at level 2 (the three short
texts), 24 requirement sessions with rubric 1.0.0 and `sonnet` at level 3 (all four texts).
Three per text, planted and clean. 0.91 USD in all, under the limit of 3 USD.

Judged by plugin-agent (a model), one judge. Records: `*-second.json`.

## Against the targets

Level 1 every mistake, levels 2 and 3 at least 95%. Only findings count as found.

| Kind | Level 1 | Level 2 | Level 3 | Target |
|---|---|---|---|---|
| proposal, haiku | 9/9 | **25/27 (92.6%)** | not asked | **missed** |
| requirement, sonnet | 9/9 | 27/27 | 15/15 | met |

Both misses are mistake 8 (going back after the database lost columns): once written only in
`remarks`, once not at all. One more finding (26/27, 96.3%) would have met the target.

## Against the first run

| | First | Second |
|---|---|---|
| proposal, level 2 found | 26/27 | 25/27 |
| proposal, clean findings (wrong) | 21 (9) | 16 (3) |
| proposal, cost | 0.03 USD | 0.03 USD |
| requirement, level 1 / 2 / 3 | 9/9, 27/27, 15/15 | 9/9, 27/27, 15/15 |
| requirement, planted findings not planted (wrong) | 58 of 112 (1) | 46 of 100 (1) |
| requirement, clean findings (real / debatable / wrong) | 127 (48/75/4) | 107 (38/67/2) |
| requirement, cost | 0.89 USD | 0.89 USD |

- The first run was reported as "missed by one" for proposals. That was against the target of
  the time, every level 2 mistake. Against today's 95% its 26/27 would have met it.
- The proposal sessions had the same rubric, model, level and system prompt both times, so
  the step from 26 to 25 is the spread between runs. With 3 repeats the result sits at the
  edge of the target: mistake 8 was a finding in 2 of 3 sessions, then in 1 of 3.
- The requirement sessions are not the same session as before. The first run used the
  proposal's session; this one uses the requirement session, which reads a change folder.
  The text was its `specs/requirement/spec.md`, with no proposal, design or tasks.
- The counts of false alarms come from two separate readings. Small differences in the
  split between real and debatable may be the reader's, not the critic's.

## Limits of this run

- The requirement rubric and the proposal rubric's item 7 were written after reading the
  set. Nothing was changed between the two runs.
- The short clean texts still hold real gaps, so "findings on a clean text" is not a
  false-alarm count.
