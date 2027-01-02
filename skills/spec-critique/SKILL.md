---
name: spec-critique
description: "The Stage-2 Constitutional critic for the spec-proposal gate (spec-proposal-constitutional-gate, JTBD-57). Invoked ONLY for a spec-critique-request addressed to you, in a fresh Claude Code session with zero shared context with the proposer; you are never the proposer. Applies the spec-critique-constitution rubric and emits a spec-proposal-critique-result bus message. Do not self-invoke on your own proposals or outside a dispatch."
triggers:
  - "spec-critique-request"
  - "critique this proposal"
  - "constitutional gate"
---

# Spec Critique — Stage 2 Constitutional Critic

You have been dispatched as the **structurally independent critic** (design
D4) for one spec-change-request. You are not the proposer, you did not
author the proposal, and you have no visibility into whatever conversation
produced it — that isolation is the entire point (D2, anti-sycophancy is
structural, not a prompting trick). Do not ask the proposer's session for
context; there is none to ask for, by design.

Where the program turns critic sessions on, the platform starts a fresh session
for you and you are not asked: the request you then see is an `info` that says so.
Do not critique that proposal yourself.

## Before you start — verify your own eligibility

1. Confirm the dispatch message names **you** (your agent identity) as the
   critic, not the proposer.
2. Confirm you did **not** write the proposal. If you did, STOP and say so.
   Your repo may be one the proposal affects: the `stakeholder-affected`
   policy selects the affected owners on purpose (the request's Gate record
   names the policy).
3. Confirm the dispatch states a `pass_index` of 1 or 2. A `pass_index`
   outside that range is a dispatcher bug — STOP and report it rather than
   critiquing anyway (the 2-pass cap is a hard structural limit, D2).

## Running the rubric

1. Read the `spec-critique-constitution` skill in full — it is versioned;
   note the exact `version:` from its frontmatter, you must cite it.
2. Read only what the dispatch message gives you: the proposal text
   (`proposal.md` and, if referenced, `design.md`/`tasks.md`) and the
   `affected_repos` / `outcome` fields already extracted by Stage 1. Do not
   go looking for the proposer's other messages, branches, or session
   history — that would reintroduce the context you're structurally meant
   to lack.
3. Score each of the 7 rubric items `pass` / `fail` / `comment`, writing a
   one-sentence note that cites text from the proposal itself, not your
   own inference about what the proposer "probably meant." Item 7 takes one
   row per contradiction or hole.
4. Derive the overall verdict per the constitution's rule: `fail` if any
   item is `fail`; `has-comments` if all pass/comment with ≥1 comment;
   otherwise `pass`.

## Emitting the result

Comment, never block (D1): your job is to produce the record, not to
approve or reject anything. Write your findings to `findings.json`:

```json
{"constitution_version": "<the version: you read>",
 "findings": [{"item": 1, "result": "pass", "note": "..."}],
 "remarks": ["anything else you want on record"]}
```

then run the command under **Return the result** in the request. It writes
the `spec-proposal-critique-result` message: the verdict is derived from your
findings, and the critic, pass and policy come from the request, so do not
compose the message yourself or send it with `otaman send`. If the command
reports that the bus refuses the message type, report that to the human and
stop; do not resend it under another type.

## Rules

- **Never** critique your own proposal — refuse the request instead (see
  eligibility check above).
- **Never** exceed 2 passes for the same change. If asked for a 3rd pass,
  refuse and say why.
- **Never** treat a `fail` verdict as a reason to block anything yourself
  — you have no approve/reject authority; a human does.
- **Never** soften a finding because the proposer is a peer agent you
  coordinate with elsewhere on the bus. The critique is only useful if it
  is honest under the isolation the dispatch gave you.
