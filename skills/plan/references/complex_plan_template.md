# Complex & Migration Plan Template

Use this template for architectural refactors, cross-package migrations, multi-service systems, or breaking API changes that span multiple waves and parallel execution tracks.

## Two-Layer Prose Rule

Every plan has two prose layers checked by `validate_plan.py`:

- **Brief layer** (`## At a glance`, the `### PRs` or `### Commits` table, `## User Review Required`, `## Open Questions`, and `## Decisions`): written for the human reader under strict [write-prose](../../write-prose/SKILL.md) rules. The five `At a glance` bullets must total 180 words or fewer. Sentences across the brief sections must average 20 words or fewer.
- **Execution layer** (`## Context`, `## Design`, `## Migration & Execution Phases`, `## Verification Plan`, `## Landing`, and `## Rollback & Disaster Recovery Plan`): written for agents using tables and checklists. Follow `write-prose` vocabulary rules (plain words, no AI-isms, no em-dashes, and "Recommended" instead of "default"), while allowing longer sentences and dense code spans.

See [post_plan_ui.md](post_plan_ui.md) for rendering the post-plan worksheet, overview pane, progress board, and landing gate.

---

````markdown
# [Migration / Architecture Redesign Title]

## At a glance

- **Goal:** [One short sentence stating the target state and outcome.]
- **Shape:** [3 waves, 3 parallel tracks, and 4 PRs across 2 repositories.]
- **Decisions needed from you:** [1 (Q1 under Open Questions), or "none."]
- **Biggest risk:** [One short sentence naming the main migration risk and its mitigation.]
- **Not doing:** [Out-of-scope packages, legacy versions, or deferred follow-ups in one line.]

```mermaid
flowchart TD
    W1["Wave 1 · Foundation & Shims (PR 1)"]
    subgraph W2["Wave 2 · Subsystem Migration (Verifier · PR 2, PR 3)"]
        W2T0["2A · Package A"]
        W2T1["2B · Package B"]
        W2T2["2C · Client API"]
    end
    W3["Wave 3 · Cutover & Cleanup (PR 4)"]
    W1 --> W2
    W2 --> W3
```

### PRs

<!-- Evaluate what should consolidate into one reviewable PR instead of mapping 1:1 to design phases, waves, or parallel tracks. Parallel /swarm tracks do not require separate PRs: group small related consumer updates or encrypted and data files that review better together. Split rows only when reviewer boundaries, independent revertibility, or standalone precursor value outweigh CI and stack overhead. Use comma-separated wave IDs (such as `2 (2B, 2C)` or `1, 2 (2A, 2B)`) instead of hyphenated ranges. -->

|    # | Repo     | PR / Commit                                                 | Companion PR   | Wave       |
| ---: | :------- | :---------------------------------------------------------- | :------------- | :--------- |
|    1 | [repo-a] | `feat(contracts): add v2 adapter and shared types`          | None           | 1          |
|    2 | [repo-a] | `feat(pkg-a): migrate package A to v2 contract`             | `[repo-b]#142` | 2 (2A)     |
|    3 | [repo-a] | `feat(pkg-b): migrate package B and client API`             | None           | 2 (2B, 2C) |
|    4 | [repo-a] | `refactor(exports): cut over public API and remove v1 shim` | `[repo-b]#143` | 3          |

[Tracks 2B and 2C share PR 3 because they have the same reviewers. Track 2A splits for its companion PR and separate rollback.]

## User Review Required

> [!WARNING]
> [State any breaking changes, protocol migrations, schema updates, or deprecations that require sign-off. Keep sentences under 20 words on average.]

## Open Questions

### Q1: [Short architecture or migration question?]

- (Recommended) A: [Recommended migration path.] Consequence: [Concrete effect of choosing A.]
- B: [Alternative migration path.] Consequence: [Concrete effect of choosing B.]

<!-- When no open questions remain, replace the Q<n> blocks above with:
None currently blocking.
-->

## Decisions

- **Q0 (YYYY-MM-DD):** A. [Recorded answer in the agent's own words.]

## Context

- **Repository Structure**: [Monorepo / Multi-package / Service layout]
- **Language / Runtime Versions**: [List active runtimes across packages]
- **Affected Packages / Modules**:
  - `package-a`: [Role and scope of changes]
  - `package-b`: [Role and scope of changes]
- **Compatibility Boundaries**: [APIs, network protocols, serialized data, or wire formats that must maintain backward compatibility]
- **Explicit Non-Goals**: [Out-of-scope packages, legacy versions, or deferred follow-ups]

## Design

[For fixes or refactors, state in one sentence why this is the right architectural layer rather than patching a symptom downstream.]

[Describe the target architecture, modular boundaries, and wave-by-wave migration progression.]

### Execution Strategy & Parallel Verification Matrix

Pick concrete model IDs for each tier from your environment's model list.
<!-- Note: `workspace: "share"` isolates only the primary repository; use dedicated git worktrees or a sequential wave for tracks modifying a secondary repository, and list any untracked environment bootstrap (`yarn install`, `uv sync`) in track verification setup. -->

| Wave / Track        | Execution Mode    | Orchestrator / Role                         | Model Tier              | Workspace Isolation                | Owned Files / Scope                            | Verification Gate                          |
| :------------------ | :---------------- | :------------------------------------------ | :---------------------- | :--------------------------------- | :--------------------------------------------- | :----------------------------------------- |
| **Wave 1**          | Sequential        | Coordinator / Single Agent                  | `[top-tier model]`      | Primary workspace or base worktree | Shared interfaces & shims                      | `[Wave 1 typecheck + compatibility suite]` |
| **Track 2A**        | Parallel (Wave 2) | `/swarm` author (`pkg-a`)                   | `[parallel author pool]` | `workspace: "share"`               | `packages/pkg_a/**`                            | `[Track 2A unit tests + linter]`           |
| **Track 2B**        | Parallel (Wave 2) | `/swarm` author (`pkg-b`)                   | `[parallel author pool]` | `workspace: "share"`               | `packages/pkg_b/**`                            | `[Track 2B unit tests + linter]`           |
| **Wave 2 Verifier** | Parallel Critic   | `/swarm` `verifier` (`1` per `2-4` authors) | `[top-tier model]`      | `workspace: "inherit"` (read-only) | Audits Track 2A & 2B diffs and file bounds     | `[Wave 2 cross-package integration gate]`  |
| **Wave 3**          | Sequential        | Coordinator / Single Agent                  | `[top-tier model]`      | Primary workspace or merged branch | Barrel exports, `CHANGELOG.md`, legacy removal | `[Full repo regression + code-review]`     |

### Interface & Schema Specifications

```[language]
// New interfaces, protocol buffers, types, or schemas
```

## Migration & Execution Phases

### Wave 1: Compatibility Shims & Shared Contracts [Sequential]

- **Model tier**: [top-tier model, picked from your environment's model list]

Introduce non-breaking abstractions, backward-compatibility shims, and shared interfaces so Wave 2 tracks can run in parallel without editing shared files.

- [ ] [NEW] [shim.ext](file:///absolute/path/to/shim.ext)
  - Introduce adapter layer and shared interface definitions
- [ ] [MODIFY] [existing_contract.ext](file:///absolute/path/to/existing_contract.ext)
  - Route base contract through adapter

**Wave 1 Verification**: `[Commands to run compatibility and regression suites]`
**Wave 1 Handoff**: Commit Wave 1 changes before spawning Wave 2 `workspace: "share"` workers.

---

### Wave 2: Core Subsystem Migration [Parallel]

Implement the new subsystems and migrate independent packages or modules concurrently across strictly disjoint file sets.

#### Track 2A: [Package A / Subsystem A]

- **Depends on**: Wave 1
- **Model tier**: [parallel author pool, picked from your environment's model list]
- **Owns**: `path/to/subsystem_a.ext`, `tests/test_subsystem_a.ext`
- **Must Not Touch**: `path/to/subsystem_b.ext`, `path/to/exports.ext`, `CHANGELOG.md`
- **Consumes**: Wave 1 adapter and shared contract (`path/to/shim.ext`)
- **Produces**: Package A v2 subsystem in `path/to/subsystem_a.ext` (or `None` if standalone)

- [ ] [NEW] [subsystem_a.ext](file:///absolute/path/to/subsystem_a.ext)
  - Implement Subsystem A logic against Wave 1 contract
- [ ] [MODIFY] [test_subsystem_a.ext](file:///absolute/path/to/tests/test_subsystem_a.ext)
  - Add unit and regression tests for Subsystem A

**Track 2A Verification**: `[File-scoped test & static analysis command for Track 2A (include worktree env bootstrap such as yarn install or uv sync if needed)]`

#### Track 2B: [Package B / Subsystem B]

- **Depends on**: Wave 1
- **Model tier**: [parallel author pool, picked from your environment's model list]
- **Owns**: `path/to/subsystem_b.ext`, `tests/test_subsystem_b.ext`
- **Must Not Touch**: `path/to/subsystem_a.ext`, `path/to/exports.ext`, `CHANGELOG.md`
- **Consumes**: Wave 1 adapter and shared contract (`path/to/shim.ext`)
- **Produces**: Package B v2 consumers in `path/to/subsystem_b.ext` (or `None` if standalone)

- [ ] [MODIFY] [subsystem_b.ext](file:///absolute/path/to/subsystem_b.ext)
  - Switch Package B consumers to Wave 1 contract
- [ ] [MODIFY] [test_subsystem_b.ext](file:///absolute/path/to/tests/test_subsystem_b.ext)
  - Update Package B test suite

**Track 2B Verification**: `[File-scoped test & static analysis command for Track 2B (include worktree env bootstrap if needed)]`

**Wave 2 Verifier & Barrier Gate**:

- Peer `verifier` confirms zero out-of-scope file edits, runs file-scoped Track 2A and Track 2B test suites, and checks cognitive complexity ($\le 15$).
- Merge Track 2A and Track 2B branches back into the base (or shared PR) branch before Wave 3 starts.
- Wave barrier command: `[Cross-package integration test command after merge-back, before Wave 3 begins]`

---

### Wave 3: Cutover, Chokepoint Wiring & Cleanup [Sequential]

- **Model tier**: [top-tier model, picked from your environment's model list]

Wire public barrel exports, remove legacy shims, and update documentation and changelogs once all Wave 2 tracks have merged.

- [ ] [DELETE] [deprecated_file.ext](file:///absolute/path/to/deprecated_file.ext)
  - Remove legacy implementation
- [ ] [MODIFY] [exports.ext](file:///absolute/path/to/exports.ext)
  - Export finalized public API surface

**Wave 3 Verification**: `[Commands to verify zero dangling references and full suite pass]`

---

## Verification Plan

### Automated Regression & Integration Tests

- Package A tests: `[test command]`
- Package B tests: `[test command]`
- Cross-package end-to-end suite: `[e2e command]`
- Static analysis & lint: `[lint command]`

### Edge Cases & Failure Scenarios

<!-- Review Focus: list 3 to 5 implied failure modes the prompt did not state explicitly, and assign each one to a specific wave or track test. -->

1. [Implied failure scenario 1, e.g. network partition during transition (verified in Track 2A unit test)]
2. [Implied failure scenario 2, e.g. mixed version data serialization (verified in Track 2B unit test)]
3. [Implied failure scenario 3, e.g. concurrent schema migrations (verified in Wave 3 integration test)]

### Performance & Complexity Audit

- Benchmark command: `[benchmark command if applicable]`
- Complexity check: Verify that new functions comply with cognitive complexity limits ($\le 15$).

## Landing

1. Run `/code-review --fast` across each package diff and fix blocker or major findings.
2. Commit changes with `commit-changes` following the `### PRs` table order.
3. Open stacked or companion pull requests with `write-pr-description` or `ship-it`, linking each companion PR in the description.

## Rollback & Disaster Recovery Plan

1. **Rollback Trigger**: [Specific error rate, latency spike, or test failure that requires aborting the rollout]
2. **Rollback Steps**: [Exact steps and commands to revert to the previous stable state without data loss]
````
