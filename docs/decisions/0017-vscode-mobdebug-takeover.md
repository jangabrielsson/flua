# 0017 — don't fork vscode-mobdebug; take over only when VS Code breaks it

- Status: **active**
- Date: 2026-12-06

## Context

The VS Code debug adapter flua uses (`moteus/vscode-mobdebug`, MIT) is
unmaintained (3+ years). flua already owns the intelligent half of
debugging — `src/flua/lua/mobdebug.lua` is a heavily-patched fork of the
adapter's Lua agent (hook-cost optimization, path fixes, socket-error
surfacing). The adapter itself is a thin DAP↔TCP bridge.

## Decision

Do **not** fork or reimplement the adapter now. Keep treating it as a
black-box transport and keep all debugging intelligence in flua's
`mobdebug.lua` agent (and the engine). The takeover trigger is narrow:
**when a VS Code release breaks the adapter** (API removal/deprecation,
or an unfixable DAP-side bug such as conditional breakpoints), build a
**minimal** DAP adapter of our own — breakpoints, stepping, eval — that
delegates the rest to flua's agent. Don't carry the moteus feature set.

## Why

The high-value items are flua-side and already ours: the hook-cost fix,
the "debugger on/off" signal (`_FLUA.debuggerOff`/`debuggerOn`, extendable
to a query), and the F5/^F5 distinction (a launch-config + env flag).
Conditional breakpoints are the only genuinely DAP-side item, and they
only justify work once confirmed broken. A full fork inherits a Node.js
VS Code extension lifecycle (Marketplace publishing, API churn) for a
thin bridge — maintenance we don't need until the trigger fires.
