# hermes-intercom

Cross-session discovery and messaging for Hermes Agent (`>=0.22.5`).

## Tools and supported delivery

- `session_list` reads the active profile's `state.db` without writing to it. It lists active/recent sessions with IDs, titles, source, model, cwd, route, message count and activity. Optional query/source filters apply before the result limit; subagents, cron, hidden/archived sessions and superseded compression ancestors are excluded by default.
- `session_send` resolves an exact session ID, route key, ID prefix of at least six characters, or unique title. It sends only through the native public `ctx.inject_message` API (with `session_key=...`); there is no CLI wake path or config. Successful calls return `scheduled`: the host accepted scheduling, not proof the recipient ran, that the turn completed, or that delivery is durable.
- By default, senders with a nonempty, non-CLI surface label can message any routable receiver when the host grants injection. Optional [surface rules](#surface-rules) can restrict either side; a denied, invalid, or unreadable policy returns `surface_refused`.
- An unverified route returns `route_unverified`. A dormant target that the public API cannot reach returns `injection_refused`. Open/resume that target using Hermes and retry only after a confirmed refusal. A refused or `False` result from `inject_message` is a refusal, not proof that the target is dormant, and never permission to mount or inject it. **The plugin does not mount sessions or use a private WebSocket fallback.** Old `auto_mount_dormant` and `mount_timeout_seconds` settings no longer have any effect.

`addressable` means a route key can be named; `routed` is discovery metadata. The send path rechecks `gateway_routing` when available and refuses stale or differently owned routes. Neither field guarantees that a target is currently mounted. In older schemas without a routing index, explicit route metadata is used and the public API decides admission.

## Delivery statuses and uncertain results

- Success returns `status` `scheduled` with `delivery_method` `inject_message` and `mounted_dormant` `false`. `scheduled` means the host accepted scheduling only: it is not proof of execution, completion or durable delivery.
- Refusals are explicit errors instead of `scheduled`: `injection_refused`, `route_unverified`, `surface_refused`, `surface_cannot_route`, `cross_user_refused`, `user_boundary`, `target_is_self`, `max_hops_exceeded`, `duplicate_message`, `rate_limited`, `request_conflict`, `request_in_flight`, `operation_capacity`, `store_unavailable` and `hop_state_unreadable`.
- `injection_unconfirmed` means the outcome is uncertain: `ctx.inject_message` raised an exception or returned a non-boolean, so the host did not confirm whether the turn was accepted and the message may already have landed. An explicit `False` (or refused result) is `injection_refused`: a refusal, not proof that the target is dormant and never permission to mount or inject it. Check the target's history before resending after `injection_unconfirmed`; never blind-repeat, and do not mint a new `request_id` to get around the duplicate guard.
- Retry identity, duplicate detection and rate-limit counters are all process-local and bounded: retry memory holds at most 4096 operations and rate history at most 4096 target buckets. A settled request is retained for 120 seconds after settlement unless a successful (`scheduled`) entry is evicted earlier under capacity pressure; active calls are protected, and uncertain (`injection_unconfirmed`) results are protected until expiry. Restart clears all of it. After restart, eviction or expiry, check the target's history before resending; duplicate and rate limits are not persisted either.
- `session_list` returns `truncated`: true only when an additional matching session exists beyond `limit` or the bounded scan cap cut the scan (so more matching sessions may exist); a result with exactly `limit` matches and nothing further is not truncated. Narrow `query`/`source` or raise `limit`; do not treat a truncated list as a complete inventory of the profile.

## Shared-gateway access

When `sessions.user_id` stores more than one distinct principal, `session_list` and `session_send` fail closed. The caller principal is read from the host session context (`HERMES_SESSION_ACTOR_ID`, otherwise `HERMES_SESSION_USER_ID` through `gateway.session_context.get_session_env`). Tool arguments cannot name the caller. A missing caller id returns `user_boundary` and lists nothing. A target whose `user_id` differs or is empty returns `cross_user_refused` and is not injected. A profile with no `user_id` column, or with at most one non-empty principal, stays single-owner: empty `user_id` rows are not a second user. Turns still use the recipient's configured model and tool permissions.

## Reliability and safeguards

- Attributed messages carry a sanitized sender label and an intercom hop envelope. Incoming hop budgets are inherited across verified compression ancestry and cannot be raised by the sender. A fresh human turn resets the budget; empty input and synthetic summaries do not. Literal markers in the body cannot replace the leading carrier. An unreadable/ambiguous hop history refuses the send.
- A note on each queued Intercom turn tells the model to treat the message as coming from a peer agent, not as user approval.
- When recovering the hop budget from stored history, Intercom skips mid-turn follow-ups and compression placeholders instead of treating them as new turns.
- In shared chats, the hop budget is still read when Hermes puts a `[Name]` sender label directly before the Intercom card.
- Duplicate detection is per sender, `expect_reply` and body (default 120 seconds). Rate limits count distinct operations from all senders to a target (default 10 per 600 seconds).
- A caller-supplied `request_id` identifies one operation in the current process. While retained, repeating an accepted operation returns its original result without reinjection, including verified sender/target compression continuations. Different bodies or unrelated sessions conflict; resets, branches and delegates do not inherit identity. IDs cannot contain whitespace, controls or lone surrogates.
- Retry memory is process-local and capped at 4096 operations. A settled operation remains replayable for 120 seconds after settlement unless a successful (`scheduled`) entry is evicted earlier under capacity pressure; active calls are protected, and uncertain (`injection_unconfirmed`) results are protected until expiry. Restart or eviction loses replay protection. **There is no exactly-once or durable-delivery guarantee.** Check target history before resending after restart, eviction or expiry.
- An original target ID prefix may stop resolving after compression (R7-D01). That prefix is never resolved through a title that merely contains it. For a retained retry use the exact `target_session_id` returned by the first result with the same `request_id`, body and `expect_reply`; do not create a new operation to recover an uncertain delivery.
- Compression traversal is bounded to 256 identities. Cycles, bounds and reset/branch/delegate boundaries fail closed. Route preflight and host scheduling are not an atomic transaction; later host failures are visible in Hermes logs rather than a durable receipt here.

## Host API and data access

Profile home comes from public `hermes_constants.get_hermes_home()` in the host's scoped tool/hook context. Settings use `ctx.get_config`; injection permission is enforced by `ctx.inject_message`. The plugin does not read `ctx._manager`, set a home override, parse host `config.yaml`, or import gateway runtime/client helpers.

Discovery reads the profile's `sessions`, `gateway_routing` and `messages` tables with schema-tolerant projections. It adds no external service or runtime dependency. Audit metadata is appended to `$HERMES_HOME/cache/hermes-intercom/audit.jsonl`, rotating at 2 MiB. It includes session/request IDs and a body-hash prefix, but no message plaintext. POSIX mode 0600 is requested; Windows access follows directory ACLs. Hermes itself may call configured external model/tool services.

## Configuration

The host owns this configuration; the plugin reads settings through its public context:

```yaml
plugins:
  enabled:
    - hermes-intercom
  entries:
    hermes-intercom:
      allow_gateway_injection: true
      settings:
        max_hops: 3
        dedup_window_seconds: 120
        burst_window_seconds: 600
        max_messages_per_window: 10
        senders: {allow: ["*"], deny: []}
        receivers: {allow: ["*"], deny: []}
```

`max_hops` is 1–10; `dedup_window_seconds` is 0–3600 (0 disables deduplication); `burst_window_seconds` is 1–86400; `max_messages_per_window` is 1–200. Invalid low/nonfinite values use documented defaults; high values are capped. These limits do not grant permission to send.

## Surface rules

The optional `senders` and `receivers` settings both default to `{allow: ["*"], deny: []}`. No config change is needed on upgrade. An empty `allow` permits nothing, `"*"` matches all surfaces, and deny rules win. Names are case-insensitive, with `gui` an alias for `desktop`. CLI and missing sender labels still return `surface_cannot_route`, regardless of the lists.

Any key other than `allow` or `deny` makes that policy refuse all sends.

Receiver rules match the stored source and, for `local` rows, the original creation source when available. For example, `deny: [desktop]` also blocks `local` rows created by Desktop. Missing and blank receiver labels match `unknown`; sessions labelled `tool` or `oneshot` match those names. A retained retry can replay a prior result without sending again, even if the receiver is now denied.

## Desktop presentation

The host renders `[Message from agent '…']` as its native attributed notice. `desktop/plugin.js` renders nothing and does not modify the Desktop DOM. Directive-like body/header text is neutralized; sender control/bidi/zero-width characters and lone surrogates are sanitized. The Node fixtures retain the original Nous Research MIT notice.

## Tests

Use a complete Hermes Agent checkout and its compatible Python environment, not stubbed host modules. Set a disposable profile for tests:

```bash
HOST=/absolute/path/to/hermes-agent
HERMES_HOME=/absolute/path/to/disposable-home PYTHONPATH="$HOST" HERMES_AGENT_REPO="$HOST" PYTHONDONTWRITEBYTECODE=1 "$HOST/.venv/bin/python" -B -m pytest -q
# Windows host environments may use "$HOST/venv/Scripts/python.exe".
HERMES_DESKTOP_ROOT="$HOST/apps/desktop" HERMES_PYTHON="$HOST/.venv/bin/python" node --test tests/desktop/intercom-note.test.mjs
```

Tests include real SQLite, public-API refusal/replay controls and real PluginManager registration/dispatch with an isolated test injector. They do not certify live cross-surface delivery or macOS. See [PUBLIC_API_REVIEW.md](PUBLIC_API_REVIEW.md) for the maintainer delta and test migration, and [INTEGRATION.md](INTEGRATION.md) for historical audit integration decisions.
