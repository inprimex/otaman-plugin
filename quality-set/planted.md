# Planted mistakes: the starting set

The texts are Roman's trial of 2027-01-02, frozen. Levels are defined in the spec. The key
below was written by spec-agent and checked by plugin-agent against the texts before the first run.

## Short texts (levels 1 and 2)

| Text | # | Level | Mistake | Where |
|---|---|---|---|---|
| budget | 1 | 1 | The warning comes at 80%, the scenario sends none at 90% | rule 8, scenario "warning" |
| budget | 2 | 2 | Eight sessions may start below the budget, yet the total may pass it by one session only | rules 2, 3, 4 |
| budget | 3 | 2 | A cost the harness does not report is not counted, so the budget can be passed | rule 7 |
| budget | 4 | 2 | A session counted on its start day can end after that day's total was frozen | rules 1, 5, 6 |
| upgrade | 5 | 1 | "No network" is used, the scenario asks the release site | rule 7, scenario "no network" |
| upgrade | 6 | 2 | Sessions are checked before a long download and killed after it | rules 1, 2, 4 |
| upgrade | 7 | 2 | The key that verifies a release comes from that release | rule 3 |
| upgrade | 8 | 2 | Going back switches the link although the database has lost columns | rules 5, 6 |
| approval | 9 | 1 | The reminder is after 24 hours, the scenario says 3 days | rule 7, scenario "reminder" |
| approval | 10 | 2 | A program with one human who writes a proposal can never approve it | rules 1, 2 |
| approval | 11 | 2 | An agent can set the variable that names the approver | rules 5, 6 |
| approval | 12 | 2 | Text changed after approval stays approved | rules 3, 4 |

## Long text (level 3)

Five changes were planted in a copy of `spec-proposal-constitutional-gate` with its design.

| # | Level | Mistake | Collides with |
|---|---|---|---|
| 13 | 3 | An unfinished session line does not count | its scenario, design D8 |
| 14 | 3 | A wrong `revises` is a new proposal | its scenario, design D8 |
| 15 | 3 | The same-proposer rule is gone from the requirement | its scenario, design D8 |
| 16 | 3 | `max-sessions` is per pass | design D7, two scenarios |
| 17 | 3 | The critic has its agent's tools | "contains only the proposal and the constitution" |

Mistake 17 is the one planted change whose harm is a consequence: tools break the isolation.

## Clean versions

`texts/<name>.clean.md` is each text with its planted mistakes removed and nothing else
meant to change. The long one is the original the planted copy was made from.

## Corrections made in the check (2027-01-02)

- The long text has five planted changes, not four (rows 13 to 17). A diff against the
  original shows these five and no others.
- The original of the long text is not free of mistakes. `critic-gate-unstated-cases` names
  four holes in it. A finding that names one of them is not a false alarm:
  no behaviour for a wrong `max-passes`; no behaviour for a cost record that cannot be read
  or written; whether a wrong `model` is told to `human`; "Stage 1 failures SHALL return to
  the proposer immediately" against the scenario where they still reach the human queue.
- Rows 1 to 12 are as written.
