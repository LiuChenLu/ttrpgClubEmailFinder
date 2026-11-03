---
name: execution-plan
description:
  Plans a major refactor, migration, or new feature as a multi-phase execution
  plan saved under specs/backlog/, written so a fresh agent with no chat history
  can execute it one phase at a time. Use whenever the user asks to plan, phase,
  sequence, or break down a refactor, migration, rewrite, architectural change,
  or new feature or component touching more than about 3 files or 5 steps, even
  without the words execution plan. Planning only, never edits source code. Not
  for bug fixes or small changes.
---

# Execution plan

The deliverable is a Markdown file, not a chat reply. Its reader is an LLM
executor with no access to this conversation: it knows the language and tools
but not this repo or the target design.

For the plan file, this skill overrides the general large-task rules (the
60-line cap does not apply). Chat-reply limits still apply.

## Workflow

1. **Explore (read-only).** Grep for the involved symbols, read the key files,
   and find the real build, test, and lint commands (package.json, Makefile, CI
   config). For a feature, also find the closest existing analog to mirror (for
   a new pipeline stage, an existing stage). Ask the user only what the code
   can't answer.
2. **Outline in chat, then stop.** State the plan type (see Plan types), the
   goal in one sentence, an outline of at most 5 lines (group phases into
   milestones if there are more than 5; the file lists every phase), and your
   questions. Ask to confirm.
   - Ask about every ambiguity with no good default. A default is good if a
     reasonable engineer would pick it without hesitation and it is cheap to
     change in review. Record those under Assumptions instead.
   - For a feature, requirements are not in the code. Inputs, outputs, failure
     behavior, and where it plugs in rarely have a good default, so ask unless
     the user already stated them.
   - Send all current questions in one message, most plan-changing first. For
     each: name the file it concerns (if any), give 2-3 options with trade-offs,
     and say what changes per answer.
   - Answers can raise new questions. Keep asking until none remain, and don't
     write the plan file before then.
3. **Write the plan** to `specs/backlog/<task-slug>.md` (or the user's path)
   using the template below. Create only this file; don't touch source files.
4. **Self-review** against the checklist at the end and fix problems silently.
   Reply with the path and at most 5 lines: phase count, optional phases,
   biggest risk. End with "Review the file; say go to start P1." Then stop. On
   review feedback, edit the plan in place and re-run the checklist.

## Plan types

- **Refactor:** behavior stays the same, structure changes.
- **Feature:** new behavior or new code.
- **Mixed:** a feature that needs preparatory restructuring. Plan it as a
  feature whose early phases follow the refactor defaults.

## Sizing phases

A phase is right-sized when:

- the build and its listed tests pass after it (no broken intermediate state);
- it can be committed and reverted alone;
- it has one concern: don't mix behavior-preserving restructuring with behavior
  changes;
- completion is checkable by a command or observable result;
- a reviewer can judge it in one sitting. A mechanical change (rename, move)
  across many files is still one phase; changes needing judgment in more than
  about 5 files should be split.

Don't split below a coherent boundary: if a split would leave the build broken
or untestable, merge. Each extra phase adds handoff cost.

## Default ordering

Deviate only with a stated reason.

**Refactor**

1. Pin behavior first. If the code being changed lacks tests, the first phase
   adds characterization tests and nothing else. Without them, "tests pass"
   proves nothing.
2. Expand, migrate, contract: add the new structure beside the old, move callers
   in small batches, remove the old structure last.
3. Put deletions in their own late phase.

**Feature**

1. If the code can't accept the feature cleanly, start with preparatory refactor
   phases (refactor defaults, no feature behavior).
2. Walking skeleton: wire in the smallest end-to-end slice, inert by default (a
   flag if the repo has that pattern, otherwise unreachable until the enabling
   phase). Existing tests must pass unchanged.
3. Add behavior in increments, each with tests asserting the new behavior.
4. Handle failure and edge cases in their own phase.
5. Enable it (flip the flag, docs, backfill) in the last required phase so
   rollout is reversible. Mark extras such as metrics optional.

A feature's Done-when items assert new behavior ("input X produces output Y")
and that existing tests still pass.

## Plan template

Use this structure and order.

````markdown
# <Title>

**For the executor:** read this whole file before starting.

- Do one phase at a time. Start a phase only when its dependencies are ticked in
  Progress.
- Before editing, check the phase's Current state and file list against the
  repo. If they differ, stop and report the mismatch with a proposed fix. Do not
  improvise.
- Stay inside the phase. Note unrelated problems in your report; do not fix
  them.
- When done: run the phase's tests, verify every Done-when item, tick it in
  Progress, report in at most 5 lines (done / next / needs decision), and wait.
- Skip an optional phase only if the user says so.

## Progress

- [ ] P1 <title>
- [ ] P2 <title> (optional)

## 1. Context

- **Type:** refactor | feature | mixed
- **Goal:**
- **Non-goals:**
- **Behavior contract:** what must hold when done. Refactor: the behavior that
  must not change. Feature: inputs, outputs, failure behavior, and where it
  plugs in.
- **Baseline:** branch and short commit hash this plan was written against
- **Repo orientation:** `path/` — role (only what the executor needs)
- **Commands:** build `...` · all tests `...` · one test `...` · lint/typecheck
  `...`
- **Conventions:** only those that affect this work
- **Glossary:** project terms and target-architecture terms, each defined once
- **Decisions made:** each with its reason
- **Assumptions to confirm:**

## 2. Strategy

The approach in at most 8 lines: what changes structurally, why this order, what
keeps the build green between phases. **Rejected alternatives:** option —
reason.

## 3. Phase graph

```mermaid
flowchart TD
    P1["Pin behavior with tests"] --> P2["Add new interface"]
    P2 --> P3["Migrate callers"]
    P3 --> P4["Remove old module"]
    P2 --> P5["Add metrics"]
    classDef optional stroke-dasharray: 5 5
    class P5 optional
```

Solid border = required, dashed = optional. Arrow A → B means B needs A.

## 4. Phases

### P<n> — <short title>

**Purpose:** one sentence. **Depends on:** none, or P<m> — what this phase needs
from it. **Necessity:** required | optional. **If skipped:** the consequence.
**Current state:** what is true when this phase starts, with earlier phases
done. **Target state:** what is true when it ends.

**Changes** (non-test files; test files go under Tests) | Action | Path | What
changes | |---|---|---| | add / modify / delete / move | `path` (move:
`old → new`) | summary |

**Tests**

- Run: `exact command` — expected result
- Add: `path` — behavior asserted
- Modify: `path` — what and why
- Delete: `path` — why

**Done when**

- [ ] `build/test command` exits 0
- [ ] another command or observable condition
````

## Example phases

Illustrative only. Match their level of detail, not their content.

Refactor:

```markdown
### P3 — Migrate checkout callers

**Purpose:** Move checkout code from `LegacyPaymentClient` to the new
`PaymentGateway` interface. **Depends on:** P2 — `PaymentGateway` and
`LegacyAdapter` must exist before callers can use them. **Necessity:** required.
**If skipped:** P4 cannot delete the legacy client; both code paths stay live.
**Current state:** `PaymentGateway` (`src/payments/gateway.ts`) and
`LegacyAdapter` exist and are unit-tested. `src/checkout/*.ts` still calls
`LegacyPaymentClient` directly. **Target state:** Nothing under `src/checkout/`
imports `LegacyPaymentClient`. Behavior is unchanged.

**Changes** (non-test files; test files go under Tests) | Action | Path | What
changes | |---|---|---| | modify | `src/checkout/submit.ts` | Accept a
`PaymentGateway` parameter; replace `client.charge()` with `gateway.charge()` |
| modify | `src/checkout/refund.ts` | Same replacement for `refund()` | | modify
| `src/app.ts` | Construct `LegacyAdapter` and inject it into checkout |

**Tests**

- Run: `npm test -- src/checkout` — all pass
- Add: none
- Modify: `src/checkout/submit.test.ts`, `src/checkout/refund.test.ts` — inject
  a fake `PaymentGateway` instead of mocking `LegacyPaymentClient`
- Delete: none

**Done when**

- [ ] `npm test` exits 0
- [ ] `grep -rn "LegacyPaymentClient" src/checkout` prints nothing
```

Feature:

```markdown
### P2 — Add dedupe logic

**Purpose:** Implement record deduplication in the `dedupe` stage that P1 wired
in as a pass-through. **Depends on:** P1 — the stage must be registered in the
pipeline, inert by default, before logic is added. **Necessity:** required. **If
skipped:** the stage stays a no-op and the feature delivers nothing. **Current
state:** `DedupeStage` (`src/pipeline/stages/dedupe.ts`) runs after `parse`
behind `ENABLE_DEDUPE` (default off) and returns its input unchanged. **Target
state:** With the flag on, records sharing an `id` collapse to the one with the
latest `updatedAt`, preserving input order. With the flag off, nothing changes.

**Changes** (non-test files; test files go under Tests) | Action | Path | What
changes | |---|---|---| | modify | `src/pipeline/stages/dedupe.ts` | Group
records by `id`; keep the latest by `updatedAt` |

**Tests**

- Run: `npm test -- src/pipeline` — all pass
- Add: `src/pipeline/stages/dedupe.test.ts` — duplicates collapse to the latest;
  unique records pass through; empty input returns empty
- Modify: none
- Delete: none

**Done when**

- [ ] `npm test` exits 0, including the new dedupe tests
- [ ] `grep -n "ENABLE_DEDUPE" src/pipeline/index.ts` still shows the stage
      gated by the flag
```

## Writing rules

- Clarity beats brevity; cut repetition, not facts. Define each term once in the
  Glossary, skip general programming explanations, and don't restate the file
  table in prose.
- Describe changes; don't paste implementations. Add a signature, schema, or
  short snippet only where words would be ambiguous (full code goes stale).
- Every field appears in every phase: one line if trivial, `none` if empty.
- Required means the Goal isn't met without the phase; optional means it is.
- Verify before writing: existing paths were seen via grep or read, commands
  come from the repo's own config, new files are marked `add`.
- List up to about 10 files per phase. Beyond that, give the glob or grep
  command that enumerates them and the expected count.
- Don't refer to this conversation ("as discussed", "above"); state the decision
  and its reason.
- Use one term per concept: "phase", not stage or step.
- Write bare commands; the executor's terminal rules decide how to run them.
- Keep the file under about 300 lines. If it would exceed that, propose
  splitting the work into sequential plans at a milestone boundary.

## Mermaid rules

Renderers fail on loose syntax. Use `flowchart TD`; node IDs `P1`, `P2`, and so
on; labels in double quotes (at most 5 words, no parentheses, colons, brackets,
or quotes); the `optional` class for optional phases, as in the template; and no
edge between phases that can run in parallel. The diagram must match every
"Depends on" field.

## Self-review checklist

- [ ] Plan type is stated and its default ordering followed, or the deviation is
      explained.
- [ ] Context, including the behavior contract, lets a reader with no chat
      history start P1.
- [ ] Every phase has every field.
- [ ] Diagram arrows match "Depends on"; dashed nodes match "optional".
- [ ] No phase leaves the build or tests broken, or mixes restructuring with new
      behavior.
- [ ] Every Done-when item is a command or observable check.
- [ ] No chat references; paths and commands verified; file under about 300
      lines.
