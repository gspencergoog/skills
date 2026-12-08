# Standard Implementation Plan Template

Use this template for multi-file features, bug fixes, or refactors. When 2 or more tracks operate on disjoint files, group them into parallel tracks between sequential foundation and integration waves (**Sandwich Wave Topology**). For strictly linear changes where every step modifies the same file, use `### Phase 1` and `### Phase 2` headings.

## Two-Layer Prose Rule

Every plan has two prose layers checked by `validate_plan.py`:

- **Brief layer** (`## At a glance`, the `### Commits` or `### PRs` table, `## User Review Required`, `## Open Questions`, and `## Decisions`): written for the human reader under strict [write-prose](../../write-prose/SKILL.md) rules. The five `At a glance` bullets must total 180 words or fewer. Sentences across the brief sections must average 20 words or fewer.
- **Execution layer** (`## Context`, `## Design`, `## Phased Implementation Plan`, `## Verification Plan`, `## Landing`, and `## Rollback & Risk Mitigation`): written for agents using tables and checklists. Follow `write-prose` vocabulary rules (plain words, no AI-isms, no em-dashes, and "Recommended" instead of "default"), while allowing longer sentences and dense code spans.

See [post_plan_ui.md](post_plan_ui.md) for rendering the post-plan worksheet, overview pane, progress board, and landing gate.

---

````markdown
# [Feature / Task Title]

## At a glance

- **Goal:** [One short sentence stating the outcome.]
- **Shape:** [3 waves, 2 parallel tracks, and 1 consolidated PR.]
- **Decisions needed from you:** [1 (Q1 under Open Questions), or "none."]
- **Biggest risk:** [One short sentence naming the main risk and its mitigation.]
- **Not doing:** [Explicit non-goals in one short line.]

<!-- Short 2-wave sequential plans may use flowchart LR. For 3 or more waves or parallel waves, use flowchart TD with subgraph containers and one edge per line. Do not use <br/> tags inside labels. -->

```mermaid
flowchart TD
    W1["Wave 1 · Shared Types"]
    subgraph W2["Wave 2 · Parallel Tracks (Verifier)"]
        W2T0["2A · Parser"]
        W2T1["2B · CLI"]
    end
    W3["Wave 3 · Integration (PR 1)"]
    W1 --> W2
    W2 --> W3
```

### PRs

<!-- Evaluate what should consolidate into one reviewable PR instead of mapping 1:1 to design phases, waves, or parallel tracks. Parallel /swarm tracks do not require separate PRs: group small related consumer updates or encrypted and data files that review better together. Split rows only when reviewer boundaries, independent revertibility, or standalone precursor value outweigh CI and stack overhead. Use comma-separated wave IDs (such as `1, 2, 3 (2A, 2B)`) instead of hyphenated ranges. -->

|    # | Repo   | PR / Commit                                                 | Wave             |
| ---: | :----- | :---------------------------------------------------------- | :--------------- |
|    1 | [repo] | `feat(scope): add types, service A, handler B, and exports` | 1, 2, 3 (2A, 2B) |

[Waves 1 to 3 and Tracks 2A and 2B share one PR because the types and consumers review better together.]

## User Review Required

> [!IMPORTANT]
> [State any breaking change, trade-off, or risk that needs user review. Keep sentences under 20 words on average.]

## Open Questions

### Q1: [Short question title?]

- (Recommended) A: [Recommended choice.] Consequence: [Concrete effect of choosing A.]
- B: [Alternative choice.] Consequence: [Concrete effect of choosing B.]

<!-- When no open questions remain, replace the Q<n> blocks above with:
None currently blocking.
-->

## Decisions

- **Q0 (YYYY-MM-DD):** A. [Recorded answer in the agent's own words.]

## Context

- **Language / Runtime**: [e.g. Python 3.12, Dart 3.7 / Flutter, TypeScript 5.6]
- **Build / Test Tooling**: [e.g. `pytest`, `flutter test`, `npm test`, `cargo test`]
- **Lint / Static Analysis**: [e.g. `ruff`, `dart analyze`, `eslint`, `mypy`]
- **Existing Abstractions to Reuse**:
  - `[Symbol / Module 1]`: [How this existing code satisfies part of the requirement]
  - `[Symbol / Module 2]`: [Existing utility or helper to reuse]
- **Key Constraints & Non-Goals**: [Backward compatibility, memory limits, explicit out-of-scope items]

## Design

[For fixes or refactors, state in one sentence why this is the right architectural layer rather than patching a symptom downstream.]

[Explain the proposed approach, data model changes, component interactions, and interface definitions.]

### Key Interfaces & Signatures

```[language]
// Outline key interfaces, type definitions, or method signatures
```

### Execution & Verification Strategy

| Setting        | Value                                                                                                                          |
| :------------- | :----------------------------------------------------------------------------------------------------------------------------- |
| Orchestration  | [`/swarm` (named author + verifier workers) \| `/run-workflow` (`parallel()` script)]                                          |
| Workspaces     | [`share` (per-author primary-repo copy) \| `branch` (isolated clone) \| dedicated `git worktree` (for secondary repos) \| `inherit` (read-only verifier)] |
| Verifier ratio | [`1` verifier worker per `2-4` parallel author tracks]                                                                         |
| Chokepoints    | [Barrel exports (`index.ts`, `lib/*.dart`, `__init__.py`) or registries isolated in Wave 1 or Wave 3]                          |
| Model tiers    | [Pick concrete model IDs from your environment's model list: top-tier model for architecture and coordination; parallel author pool for disjoint tracks] |

## Phased Implementation Plan

### Wave 1: Foundation & Shared Contracts [Sequential]

- **Model tier**: [top-tier model, picked from your environment's model list]

Define shared data structures and interfaces that parallel tracks build against.

- [ ] [NEW] [types.ext](file:///absolute/path/to/types.ext)
  - Define `TypeName` struct or class with fields `...`
  - Implement input validation helpers

**Wave 1 Verification**: `[Command to verify Wave 1, e.g. npm run typecheck or pytest tests/unit/test_types.py]`
**Wave 1 Handoff**: Commit Wave 1 changes before spawning Wave 2 `workspace: "share"` workers.

---

### Wave 2: Core Implementation [Parallel]

Independent implementation tracks touching strictly disjoint file sets (`validate_plan.py` enforces zero file overlap across tracks in the same wave).

#### Track 2A: [Subsystem / Component A]

- **Depends on**: Wave 1
- **Model tier**: [parallel author pool, picked from your environment's model list]
- **Owns**: `path/to/service_a.ext`, `tests/test_service_a.ext`
- **Must Not Touch**: `path/to/handler_b.ext`, `path/to/index.ext`
- **Consumes**: `TypeName` and validation helpers from Wave 1 (`path/to/types.ext`)
- **Produces**: `process_request()` in `path/to/service_a.ext` (or `None` if standalone)

- [ ] [MODIFY] [service_a.ext](file:///absolute/path/to/service_a.ext)
  - Implement `process_request()` using `[reused_helper]`
  - Add error handling for invalid inputs
- [ ] [NEW] [test_service_a.ext](file:///absolute/path/to/tests/test_service_a.ext)
  - Add unit tests for `process_request()`

**Track 2A Verification**: `[File-scoped test & lint command for Track 2A, e.g. pytest tests/test_service_a.ext (include worktree env bootstrap such as uv sync or yarn install if needed)]`

#### Track 2B: [Subsystem / Component B]

- **Depends on**: Wave 1
- **Model tier**: [parallel author pool, picked from your environment's model list]
- **Owns**: `path/to/handler_b.ext`, `tests/test_handler_b.ext`
- **Must Not Touch**: `path/to/service_a.ext`, `path/to/index.ext`
- **Consumes**: `TypeName` from Wave 1 (`path/to/types.ext`)
- **Produces**: Request dispatcher in `path/to/handler_b.ext` (or `None` if standalone)

- [ ] [NEW] [handler_b.ext](file:///absolute/path/to/handler_b.ext)
  - Implement request dispatching for Component B
- [ ] [NEW] [test_handler_b.ext](file:///absolute/path/to/tests/test_handler_b.ext)
  - Add unit tests for handler dispatching

**Track 2B Verification**: `[File-scoped test & lint command for Track 2B, e.g. pytest tests/test_handler_b.ext (include worktree env bootstrap if needed)]`

**Wave 2 Verifier & Barrier Gate**:

- Peer `verifier` checks that Track 2A and Track 2B stayed within their owned file boundaries and passed file-scoped track tests.
- Merge Track 2A and Track 2B branches back into the base (or shared PR) branch before Wave 3 starts.
- Wave barrier command: `[Combined test & static analysis command after merge-back, before Wave 3 starts]`

---

### Wave 3: Integration, Exports & CLI Surface [Sequential]

- **Model tier**: [top-tier model, picked from your environment's model list]

Wire parallel tracks into shared chokepoint files, entry points, and documentation.

- [ ] [MODIFY] [index.ext](file:///absolute/path/to/index.ext)
  - Export symbols from Track 2A and Track 2B
  - Register handlers in central dispatcher

**Wave 3 Verification**: `[Command to run integration test suite, e.g. pytest tests/integration/]`

---

## Verification Plan

### Automated Tests

- Run unit tests: `[exact test command, e.g. pytest -v tests/]`
- Run linter and typechecker: `[exact command, e.g. ruff check .]`
- Run full regression suite: `[exact command, e.g. pytest]`

### Edge Cases

<!-- Review Focus: list 3 to 5 implied failure modes the prompt did not state explicitly, and assign each one to a specific wave or track test. -->

1. [Implied failure mode 1, e.g. empty input, null values, or timeout handling (verified in Track 2A unit test)]
2. [Implied failure mode 2, e.g. concurrent access or duplicate IDs (verified in Track 2B unit test)]
3. [Implied failure mode 3, e.g. error propagation when downstream service is unavailable (verified in Wave 3 integration test)]

### Manual Verification

1. [Step 1: Run application command with sample arguments]
2. [Step 2: Inspect output or verify expected state change]

## Landing

1. Run `/code-review --fast` on the full diff and fix blocker or major findings.
2. Commit changes with `commit-changes` matching the `### PRs` or `### Commits` table.
3. Open or update pull requests with `write-pr-description` or `ship-it`.

## Rollback & Risk Mitigation

- **Breaking Changes**: [None, or details of breaking API changes and migration shim]
- **Rollback Strategy**: [How to revert cleanly if issues arise in review or production]
````
