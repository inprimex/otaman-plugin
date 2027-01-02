<requirement>
# spec-proposal-gate Delta

## ADDED Requirements

### Requirement: every spec-change-request SHALL pass through a two-stage gate before the human queue

A spec-change-request SHALL trigger Stage 1 — deterministic lint
(front-matter schema, resolvable JTBD ids and citations, secret scan on
the body, no TBD/TODO in critical fields, affected_repos resolving
against platform.yaml) emitting a 0-100 score with findings — and, on a
Stage 1 pass (no error-level finding), where the program has critic sessions
on, Stage 2 — a Constitutional critique emitting a
`spec-proposal-critique-result` bus message with pass / fail /
has-comments and per-rubric findings. Stage 1 failures SHALL return to
the proposer immediately.

A citation is a reference Stage 1 can look up in the program without
the network: a bus message stem, a change id, a requirement cited as
`Requirement: <name>`, and a repo file path with an optional line. A
reference Stage 1 cannot check (the repo is not checked out, a URL, a
pull request number) is reported as not checked, never as resolved and
never as unresolvable.

#### Scenario: deficient proposal is scored, not swallowed

- **GIVEN** an SCR with an unresolvable citation and a TODO in a critical field
- **WHEN** the gate runs
- **THEN** Stage 1 returns the findings and a low score to the proposer, and the proposal still reaches the human queue carrying them

### Requirement: the gate SHALL comment, never block

Gate results (score, findings, critique verdict) SHALL attach visibly
to the proposal in the human queue; the gate SHALL NOT prevent a human
from approving or rejecting any proposal.

#### Scenario: human overrides a failing critique

- **GIVEN** a proposal whose critique verdict is fail
- **WHEN** the human reviews the queue
- **THEN** the verdict and findings are visible on the row and approval remains available

### Requirement: the critic SHALL be structurally independent

The Stage 2 critic SHALL run in a fresh session sharing no context with
the proposer, SHALL NOT be the proposer, and SHALL make at most 2
critique passes per proposal. The owner of an affected repo MAY be the
critic; only the proposer is excluded.

#### Scenario: no self-review, no context bleed

- **GIVEN** a proposal from cli-agent affecting otaman-cli
- **WHEN** the critic is selected and invoked
- **THEN** the critic is not cli-agent, its session contains only the proposal and the constitution, and a third pass is refused

#### Scenario: an affected repo's owner may be the critic

- **GIVEN** a proposal from cli-agent affecting otaman-cli and otaman-core
- **WHEN** stakeholder-affected selects
- **THEN** core-agent may be the critic and cli-agent is not

### Requirement: the platform SHALL start the critic session itself, only where the program turns it on

Where critic sessions are on, a Stage 1 pass SHALL make the platform
start the Stage 2 session without anyone asking: the runner starts it,
headless, on request from the one dispatch path that both propose paths
call.

The setting SHALL be `hooks.spec-proposal-critique.session` in the
program's `verification-gates.yaml`, with `auto-start` (boolean),
`model`, `max-passes` and `max-sessions`. It is per program and is not inherited from an
org or tenant default. It SHALL be off unless the file can be read and
parsed and `auto-start` is the boolean `true`; when the file exists and
cannot be read or parsed, the surfaces say so. It is on for otaman-dev
and off everywhere else until a program turns it on.

`model` names a model alias and SHALL default to `haiku`, the small
model. An unknown value SHALL start nothing and name the value; it SHALL
NOT fall back to another model. `max-passes` SHALL be 1 or 2, default 2.
A pass starts one session for each selected critic, within
`max-sessions`.

`max-sessions` limits the sessions started for one proposal, all passes
together. It SHALL default to 4 when absent, a program MAY set another
whole number, and 0 SHALL mean no limit. Any other value (negative, not a
whole number, a boolean, text) SHALL start nothing and name the value; it
SHALL NOT be read as 0 or as the default. Critics are started in the
order the policy selected them. A critic the limit leaves out SHALL read
not-run naming the limit, in the critic layer and in the report to the
proposer, and `human` is told once per proposal. A start that never ran
does not count toward the limit.

The session SHALL start in an empty working folder with no conversation
history, agent memory or repo instructions; its task input SHALL be the
proposal and the constitution, and it acts under the selected critic's
name. It SHALL have no tools: the proposal is data to judge, and the
session's output is the findings. The runner SHALL end a session that
has not finished in 10 minutes. The result SHALL name the session the
runner started.

A spec-change-request that revises an earlier one MAY name it with the
`revises` field (the earlier request's message stem). The request so
named, and any it names in turn, are one proposal with the new one: they
share the passes and `max-sessions`, counted under the first request's
stem, in the live bus and its archive. A request that names none is a new
proposal. A request SHALL only revise a request of the same proposer.
When `revises` names no message, a message that is not a
spec-change-request, another proposer's request, or leads back to itself,
no session SHALL be started and the critic layer SHALL read not-run
naming the value.

A session line is written when the place is taken and completed when the
session ends. A line with no outcome means nobody knows whether the
session ran: it SHALL count toward the pass and toward `max-sessions`,
and surfaces SHALL show it as unfinished. The line of a start known not to
have run SHALL be removed.

Each session that started SHALL be recorded as one line in
`<otaman-folder>/.agents/usage/critic-cost.jsonl`: change or proposal
stem, critic, pass, model, route, input and output tokens, USD, time and
outcome (`completed`, `failed`, `timeout` or `usage-limit`). A number
the harness did not report SHALL be recorded as unknown, never as zero.

A session that cannot be started (no runner, no harness, unknown model)
or is refused at the account's usage limit SHALL leave the proposal in
the human queue with the critic layer not-run and the reason, and SHALL
send `human` one message naming it. The platform SHALL NOT retry by
itself, wait for the limit to reset, or switch account or model. A start
that never ran uses no pass. A session that ran and gave no result
(failure, timeout, usage limit part way) uses its pass.

Where the setting is off, no session is started and the critic layer
reads not-run naming that. A critique given by an agent in a running
session is shown as such, never as a fresh-session critique.

#### Scenario: a Stage 1 pass starts the critic

- **GIVEN** a program with `auto-start: true` and a proposal with no error-level finding
- **WHEN** the proposal is filed by either propose path
- **THEN** the runner starts one fresh headless session per selected critic, and the result and the cost line name it

#### Scenario: absent or unreadable means off

- **GIVEN** a program whose `verification-gates.yaml` is missing, unparseable, or has `auto-start: "true"` as text
- **WHEN** a proposal passes Stage 1
- **THEN** no session is started and the critic layer reads not-run with the reason

#### Scenario: the usage limit does not turn into a pass or a retry

- **GIVEN** an account at its usage limit
- **WHEN** the platform tries to start the critic
- **THEN** the critic layer reads not-run naming the limit, `human` is told once, and nothing retries by itself

#### Scenario: the session limit is visible, not silent

- **GIVEN** `auto-start: true`, no `max-sessions`, and a proposal for which five critics are selected
- **WHEN** it passes Stage 1
- **THEN** four sessions start, the fifth critic reads not-run naming the limit of 4, and a second pass starts no session and says why

#### Scenario: a program overrides the limit

- **GIVEN** the same proposal and `max-sessions: 0`
- **WHEN** it passes Stage 1
- **THEN** five sessions start, and a second pass may start five more

#### Scenario: a wrong limit does not become no limit

- **GIVEN** `max-sessions: -1` or `max-sessions: "0"` as text
- **WHEN** a proposal passes Stage 1
- **THEN** no session is started and the critic layer reads not-run naming the value

#### Scenario: refiling does not reset the limit

- **GIVEN** a request that has used 4 sessions and a second request from the same proposer with `revises` naming it
- **WHEN** the second passes Stage 1
- **THEN** no session is started and the critic layer reads not-run naming the limit of 4

#### Scenario: a wrong reference does not become a new proposal

- **GIVEN** a request whose `revises` names another proposer's request, or no message
- **WHEN** it passes Stage 1
- **THEN** no session is started and the critic layer reads not-run naming the value

#### Scenario: a session of unknown outcome still counts

- **GIVEN** a reserved line with no outcome because its caller died
- **WHEN** another session is asked for on that proposal
- **THEN** the line counts toward the pass and the limit, and is shown as unfinished

#### Scenario: a third pass is not started

- **GIVEN** a proposal that has had 2 passes
- **WHEN** another pass is asked for
- **THEN** it is refused and no session is started

### Requirement: the constitution SHALL be a versioned skill

The critique rubric SHALL live as the
`tech-startup:spec-critique-constitution` skill, versioned and edited
via the standard skill-pack lifecycle; the critique SHALL cite the
constitution version it applied.

#### Scenario: rubric edits flow through the skill lifecycle

- **WHEN** the constitution is amended
- **THEN** the change lands as a skill-pack update and subsequent critique results cite the new version

</requirement>

<design>
# Design: spec-proposal-constitutional-gate

## D1 — Comment, never block

Gate output attaches to the proposal (score + findings + critique
verdict); approval stays a human decision. A failing proposal is
visibly failing in the queue, not invisible — raising signal without
adding a veto. (Registry text: "failed gate is added as a comment on
the proposal, not a hard block.")

## D2 — Anti-sycophancy is structural

The critic runs in a SEPARATE session with NO shared context with the
proposer (SycEval arXiv 2502.08177: the separate-session boundary
captures ~80% of the benefit; cross-family is JTBD-58's next ~20%).
Critique passes are capped at 2 (research: >2 plateaus or degrades
without an oracle).

## D3 — Constitution is a versioned skill

`tech-startup:spec-critique-constitution` in otaman-plugin/skills/,
updated via the standard skill-pack lifecycle — the rubric is editable
canon, not code. Initial rubric per the SCR: cites an OpenSpec change
id; why linked to an outcome; explicit affected_repos; references a
declared outcome; no Done over-claims (cross-check
outcomes-delivered); names the artifacts to be authored.

## D4 — Phase 1 critic selection

Minimum stakeholder-affected policy: the critic is a fleet agent whose
repo is NOT in affected_repos (never reviews its own scope), selected
deterministically. (Amended by D7, Roman's decision of 2027-01-01, message `20270101T130031`: only the proposer
is excluded.) Policy sophistication (sensitivity-scoped,
consumer-chain, role-based) is JTBD-59; model routing is JTBD-58.

## D5 — Score 0–100 is Stage 1's visible output

The deterministic lint emits the proposal score (per the Roman-approved
fold of the score JTBD into 57). Same five tiers as the reference
model; the score renders on the console proposal row and in spec
status — reviewers triage by number before reading.

## D6 — Rides the SLE substrate

Triggering, stage recording and surfacing reuse spec-lifecycle
machinery: the gate result is metadata on the proposal message +
change, never a parallel state store. Cost telemetry per critic
invocation rides the existing usage plumbing.

## D7 — Who starts the critic, and who may be it

Roman's decision of 2027-01-01, message `20270101T130031`, answering `20270101T123516`.

- The platform starts the session. A request to a running agent cannot
  show freshness (D2), so the gate could never be verified.
- The runner starts it: it already owns headless sessions
  (`otaman-runner` `backends/headless.py`, `POST /spawn` in `daemon.py`).
- The setting lives in `verification-gates.yaml` because that file is the
  single home for gate configuration (critic-selection-policy). core's
  parser refuses unknown keys (`verification_gates.py:234`), so core must
  accept `session:` BEFORE any program writes it, or critic selection
  breaks for that program.
- Off when absent or unreadable: a mistake must not spend money.
- Cost (amends D6): there is no usage sink to ride; core owns the record
  shape and leaves the transport to the caller (`spec_gate.py:552`). The
  file named in the requirement is that sink. core's record needs unknown
  values for tokens and USD.
- Only the proposer is excluded as critic, which matches
  critic-selection-policy.

A pass starts one session per selected critic, so a proposal touching many
repos could start many. Roman's decision of 2027-01-01, answering
`20270101T130300`: at most 4 sessions per proposal by default, as the
setting `max-sessions`, which a program can override; 0 means no limit.
A wrong value starts nothing, because reading it as 0 would spend without
a limit.

## D8 — What one proposal is, and a session nobody can vouch for

Roman's decision of 2027-01-01, message `20270101T205656`.

- Identity is the first request's stem. `revises` on the new request links
  it; core resolves the chain once, for the dispatcher and the surfaces.
- Only the same proposer may revise a request. Otherwise one agent could
  use up another's sessions. A wrong reference starts nothing, because
  treating it as a new proposal would spend past the limit.
- Not caught: a refiled request that names nothing is a new proposal.
- A line with no outcome counts. It errs on the side of not spending, and
  is how core 1.5 already behaves.

</design>
