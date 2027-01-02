---
name: spec-critique-constitution
version: 1.2.0
description: "Versioned rubric for the Stage-2 spec-proposal critic (spec-proposal-constitutional-gate, JTBD-57, design D3). NOT a user-facing skill — it is read by the spec-critique skill inside a fresh critic session and is never invoked directly. The critique SHALL cite this version."
triggers: []
---

# Spec-Critique Constitution v1.2.0

This is the rubric the `spec-critique` skill applies. It is editable canon,
not code — amend it exactly like any other skill (a PR to this file), and
every critique produced after the amendment cites the new `version:`.

Do not amend this file to reference a specific program, proposal, or
outcome. Like the `tech-startup` pack, this rubric is generic methodology;
program-specific judgment belongs in the critique output, not the
constitution.

## Scope

This constitution governs Stage 2 of the spec-proposal gate only. Stage 1
(deterministic lint: front-matter schema, resolvable ids, secret scan,
placeholder scan, `affected_repos` resolution) already ran and passed —
`otaman_core.spec_gate.lint_proposal`. Stage 2 is qualitative judgment on
what Stage 1 cannot check mechanically.

## Rubric

Score each item `pass` / `fail` / `comment` (a `comment` is neither a pass
nor a fail — it is a note the critic wants on record without withholding
approval eligibility). The overall verdict is:

- **pass** — every item is `pass` or `comment`
- **has-comments** — every item is `pass` or `comment`, and at least one
  `comment` was recorded
- **fail** — any item is `fail`

| # | Item | What "pass" means |
|---|------|--------------------|
| 1 | Cites an OpenSpec change id | The proposal names the `openspec/changes/<name>/` it belongs to (or, for a brand-new change, the id it proposes to create) — not a vague reference to "the spec". The proposer is not asked for one: naming none is a `comment`, not a `fail`. An id that is given and is wrong can `fail` |
| 2 | Why is linked to an outcome | The proposal's rationale traces to a real, resolvable outcome (JTBD id) — not an isolated technical preference with no business tie. The proposer is not asked for an outcome: naming none is a `comment`, not a `fail`. An outcome that is given and does not fit the rationale can `fail`, and so can evidence that is about something other than the stated problem (thin or unmeasured evidence is a `comment`) |
| 3 | `affected_repos` is explicit | Every repo the change touches is named; "and possibly others" or an empty list on a clearly cross-repo change is a `fail` |
| 4 | References a declared outcome | The cited outcome id actually resolves (this overlaps Stage 1's `unresolved-outcome` check, but Stage 2 additionally judges whether the outcome is the *right* one, not just a resolvable one). No outcome cited is a `comment`, not a `fail`; a cited one that is wrong can `fail` |
| 5 | No Done over-claims | Any claim that prior work is "done", "shipped", or "complete" is cross-checked against what has actually been delivered (`otaman complete` history / merged PRs) — an aspirational claim stated as fact is a `fail` |
| 6 | Names the artifacts to be authored | The proposal says what `proposal.md` / `design.md` / `tasks.md` / `spec.md` deltas will exist when done, in enough detail that a reader could tell if the work stalled at "proposed" forever. The proposer is not asked for this list: naming none is a `comment`, not a `fail`. A list that is given and is wrong can `fail` |
| 7 | No contradiction or hole | The proposal does not contradict itself, and what it proposes has no hole in logic or security, up to the level asked for (see below) |

## Levels of mistake (item 7)

Look for contradictions, and for holes in logic and security, up to the level
the task names; where it names none, up to level 2.

1. A plain contradiction: two places say opposite things.
2. Also two rules that collide in one case, and a hole in logic or security
   that is visible in a short text.
3. Also a mistake seen only by comparing distant places or two documents, and
   what follows from it.

Conflicts with code, data and other requirements are level 4: you were not
given them, so do not look for them and do not claim the proposal is free of
them.

For item 7, write one finding row per mistake, and name or quote every place it
is about. `fail` is for a mistake you can show from the text; a doubt is a
`comment`. With nothing found, write one `pass` row.

## Output shape the critic emits

The `spec-critique` skill packages the rubric evaluation as:

```yaml
verdict: pass | fail | has-comments
constitution_version: "1.2.0"
findings:
  - item: 1
    result: pass | fail | comment
    note: "<one sentence — cite text from the proposal, don't paraphrase judgment as fact>"
remarks:
  - "<anything else you want on record; leave the list out when there is nothing>"
```

Everything you return is recorded with the result, whether or not it fits an
item.

## Non-negotiables for the critic session

- **Comment, never block (D1).** This rubric produces metadata, not a
  veto. A `fail` verdict still reaches the human queue for approval —
  never refuse to emit a result because the proposal looks weak.
- **No proposer context (D2).** The critic session sees only the
  proposal text and this constitution. It does not see the proposer's
  conversation, reasoning, or any argument for why concerns don't apply.
  If the critique feels like it's "missing context" the proposer would
  supply — that is the point, not a bug (SycEval arXiv 2502.08177).
- **Cite the version.** Every critique result states
  `constitution_version` from this file's frontmatter, so a later rubric
  amendment doesn't silently reinterpret old verdicts.
