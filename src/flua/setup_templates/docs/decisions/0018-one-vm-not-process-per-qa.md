# 0018 — one shared Lua VM, not a process (or Lua state) per QA

- **Status:** active
- **Date:** 2026-12-09

## Context

flua runs every QA in one lupa state inside one Python process: per-QA
environments for isolation, per-QA coroutines for concurrency, one pump as
the single Lua entry point. The obvious alternative — one Lua instance and
one Python process per QA, with a shared backend serving the API and the
resource database — is closer to the real HC3's process model (each QA on
the controller *is* a separate Lua state in a separate process) and would
delete flua's most intricate machinery:

- the suspend/defer tables (`sleeping`, `workQueues`, `pendingApi`,
  `wakeTimers` in `lua/init.lua`) — `fibaro.sleep` and remote `api.*`
  would become plain blocking calls;
- the `apiCall`/`apiResult` yield protocol, the `flua-api` worker threads,
  and the in-flight accounting behind ADR 0006 (race lessons 2 and 3 in
  concurrency.md become structurally impossible);
- the single-entry discipline, the per-QA `require`/`dofile` rebinding, and
  the env-isolation metatables.

It would also buy crash isolation, real parallelism (no shared GIL), and
per-QA native libraries.

## Decision

Keep the single shared VM. The hinge is the **virtual clock**: `--instant`
and `--speed N` require knowing globally when every QA is idle so time may
jump to the next deadline. With one pump that knowledge is free — the pump
*is* the scheduler. Across N processes it becomes a distributed-systems
problem: a clock coordinator consulted by every sleep, timer, and
`os.time()`, plus a quiescence protocol — the same scheduler, rebuilt in a
harder place. The rest of the ledger tilts the same way:

- **Determinism dies.** Batch FIFO ordering ("the greeting prints before QA
  output", "a resumed QA runs before its deferred messages") is what makes
  the test suite assert on interleaved stdout; cross-process ordering is
  whatever the OS gives. flua is first a development and test environment —
  deterministic, predictable runs are the product, not an optimization.
- **Shared state moves behind IPC.** Every `api.get` and refreshStates
  event becomes a socket round trip instead of the microsecond in-process
  `_PY.api` fast path; event feeds must fan out to N subscribers.
- **Tooling reads state in-process.** The sim's device registry, the
  `/debugMessages` buffer, and the refreshStates feed are plain in-process
  structures that tools and tests read directly — the `--tool term` log
  tail and event ticker read them at memory speed with zero IPC. Per-process
  turns every one of those reads into a socket round trip, and the test
  suite into a network client.
- **Graceful exit gets harder, not easier.** `has_pending_work()` becomes
  distributed termination detection across N processes + the backend +
  in-flight IPC.
- **Operational surface**: process supervision, orphan cleanup, port
  management, per-QA startup latency, platform spawn differences.

The complexity the shared VM pays — suspend/defer, exit accounting — is
real but contained, documented (concurrency.md), and pinned by tests. The
complexity per-process would buy is worse to live with, and it forfeits
flua's main differentiator over just running QAs on the controller: fast,
deterministic, offline runs on virtual time.

## Consequences

- Per-process becomes attractive only if virtual time is dropped or demoted
  (realtime-only, or instant mode restricted to single-QA runs) **and**
  isolation outranks determinism — e.g. a long-running production emulator
  hosting untrusted or CPU-bound QAs 24/7. Revisit then, not before.
- If the suspend machinery ever becomes unbearable, the escape hatch to
  prototype first is **one process, one `LuaRuntime` per QA, one OS thread
  each**: blocking sleep becomes a condition-wait on the shared in-process
  clock, no IPC, `--instant` stays feasible — at the cost of thread-safety
  work and GIL limits, without the distributed-clock problem.
- **The debugger rides the same single-state assumption.** One shared VM is
  what lets a single `--debugger` attach see every QA, step across QA
  boundaries, and freeze the one virtual clock on a pause — the VS Code
  `mobdebug` configuration fronts one process on one port. Per-process (or
  one state per QA) splits that into N listeners and N attach sessions — or
  a custom multi-target adapter — and turns the pause-frozen clock back into
  the same cross-process quiescence problem as virtual time.
- Intentional behavior differences from the HC3's process-per-QA model
  (shared GIL, no crash isolation between QAs) are accepted and should be
  documented where they surface, not silently fixed by re-architecting.
