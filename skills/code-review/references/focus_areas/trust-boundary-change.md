# Trust Boundary Change

Theme id: `trust-boundary-change`. Lane for merges: B.

## Cues (for triage)

- Input validation, sanitization, authentication, or authorization checks are added, moved, weakened, or removed.
- New endpoints, RPC handlers, CLI flags, webhook receivers, or file importers accept external data.
- Untrusted strings flow into shell commands, file paths, SQL queries, URLs, or templates.

## Failure modes

1. Moving validation or authorization to a caller or middleware leaves other entry points calling the inner function without the check.
   Look at: every caller of the function from which the check was removed or weakened. Settles it: `rg` all call sites of the inner function and trace whether each path enforces the check; `Read`.
2. Authorization verifies that the caller is authenticated (or holds a role) but not that the caller owns the target resource ID.
   Look at: handlers taking a user-supplied resource ID, path parameter, or tenant key. Settles it: trace how the resource ID is scoped to the authenticated principal in the query or lookup; `Read`.
3. Untrusted input reaches a command runner, path join, query builder, or template renderer without parameterization or canonical path containment.
   Look at: string interpolation or concatenation feeding `exec`, `open`, `Path.join`, SQL, HTML, or redirect targets. Settles it: trace the taint path from external input to the sink with `path:line` citations; `Deduction`.
4. Error responses, debug logs, or telemetry include raw credentials, tokens, session cookies, or private keys on failure.
   Look at: log statements and error formatters touching request headers, config structs, or auth payloads. Settles it: read the logged or returned fields and trace what values they hold; `Read`.
5. A fallback or default branch fails open when an auth service, signature check, or policy lookup errors or returns empty.
   Look at: `catch` blocks, default switch arms, and nil/empty checks around permission evaluators. Settles it: trace the return value when the check throws or receives missing config; `Deduction`.
6. A parser, encoder, or path-resolution differential between a sanitizer and its downstream sink lets allowed input break out of an attribute or change resource type (for example, WHATWG `new URL()` preserving `"` in non-special `data:` schemes before HTML attribute interpolation, or a loader interpreting a relative URL as a local filesystem path).
   Look at: every downstream parser, HTML formatter, URL resolver, or file/HTTP dispatcher receiving a sanitized string. Settles it: trace or execute the exact downstream sink with boundary characters (`"`, `\`, `#`, relative paths, non-special schemes); `Executed` or `Read`.
7. Load-time validation of security annotations disagrees with runtime enforcement (for example, validating raw schemas before `$ref` expansion, dropping combinator branches such as `allOf` or mixed `object`/`array` unions, or host overrides skipping pre-annotated child nodes).
   Look at: catalog and schema validators, combinator mergers, and policy override helpers. Settles it: trace an annotation reached via `$ref`, `allOf`/`oneOf`/`anyOf`, or a host override from load time to the runtime filter; `Read` or `Deduction`.
8. A rewriting sanitizer (such as a media proxy hook) runs twice on the same value when nested and direct filter branches overlap, causing rewritten outputs to fail the allowlist on the second pass.
   Look at: recursive sanitizers that handle both direct annotations and container children (`element`, `shape`, `catchall`). Settles it: trace a rewritten URL through every branch of the sanitizer and check whether any value is passed to the policy twice; `Deduction`.

## Hypothesis templates

- "Removing `<check>` from `<inner_fn>` allows caller `<unauthenticated_caller>` to invoke it without authorization."
- "User-controlled `<param>` reaches `<sink>` at `<file:line>` without escaping or path containment."
- "(Server-side handlers) Handler `<handler>` checks authentication but does not verify that `<resource_id>` belongs to the requesting principal."
- "When `<auth_or_policy_call>` fails at `<file:line>`, the fallback branch grants access instead of denying it."
- "Input allowed by `<sanitizer>` is parsed differently by `<downstream_sink>` at `<file:line>`, causing attribute breakout, scheme reinterpretation, or local file access."
- "Security metadata reached via `$ref` or combinators (`allOf`/`oneOf`/`anyOf`) is accepted by `<load_validator>` at `<file:line>` without runtime enforcement in `<runtime_filter>`."
- "A value rewritten by `<sanitizer>` is passed through `<policy_fn>` a second time at `<file:line>`, breaking proxy or rewritten URLs."
