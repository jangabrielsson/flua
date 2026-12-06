# Note: the QA editor workflow — open in editor → edit → run → push

Status: designed and implemented 2026-12-04 (the VS Code QA explorer loop).
This note records the workflow, the decisions behind it, and the sync
policy — the "why", for when the flow is touched again.

## The loop

1. **Open in editor** — a QA in the HC3 hub tree (action menu or
   right-click): cache-or-fetch the `.fqa`, unpack into
   `<qaWorkspaceRoot>/<name>-<id>` (default `~/flua-workspaces/`), scaffold
   the workspace with `--tool setup` (`.vscode/launch.json` with the
   resolved flua interpreter, `.luarc.json`, `AGENTS.md`, `.luals`, the
   flua skills + agent instructions), write the provenance (hub serial,
   hub URL, device id, downloaded main hash) to `.flua/qa.json`, and open
   the folder in a new VS Code window. The folder is deterministic — a
   second "Open in editor" continues where the last session left off.
2. **Edit + run** — the ordinary offline loop: F5 against the sim, watch,
   debugger. Nothing new; the scaffold is what makes it work immediately.
3. **Save to HC3** — `flua.hub.push` (workspace-scoped): reads the
   provenance, checks for controller-side edits (below), uploads all files
   with `--tool updateQA`, and refreshes the stored main hash so the next
   push only warns about edits the user did not make.

## The sync policy (the triage question)

- **No background sync, no bidirectional sync.** The HC3 has no conflict
  markers, and silent two-way sync invites clobbering. The loop is two
  explicit commands: open (HC3 → local) and save (local → HC3).
- **Controller-side edits are detected, not banned.** The web editor stays
  usable. Before a push, the extension compares the controller's current
  main hash (`--tool qaStatus`, sha256 over
  `/quickApp/{id}/files/main.content`) with the hash recorded at download
  time; a difference means someone edited the QA on the HC3 and the user is
  asked before overwriting (`flua.confirmControllerEdits=false` skips it).
  The tree's "hub newer" badge (modified-timestamp based) is the earlier
  warning. Bans lose to detection here because banning would break the
  legitimate quick-fix-from-the-web-UI flow while adding nothing a
  confirmation does not.
- **GitHub is orthogonal.** The workspace folder is a plain directory —
  `git init` and the user's usual flow. The extension never touches git.
- **Proxy mode** remains the answer for continuous HC3 mirroring; the
  explicit loop is the primary UX.

## The skills/agent answer

`--tool setup` already ships the full agent surface into a project
(`AGENTS.md`, `.luarc.json`, `.luals`, `.github/skills` +
`install-qa-skills.prompt.md`, Copilot instructions) with per-file update
policies (vendor content refreshes, user edits are kept). "Open in editor"
just runs it after the unpack — agents that open the folder get the same
context they get in the flua repo itself. No separate skills-install
setting was needed; the files are there by default.

## Shape of the implementation

- `vscode/src/hub.ts` — `actionOpenInEditor` / `actionPushToHc3`, the
  provenance read/write (`.flua/qa.json`), the sha256 comparison, and the
  quick-pick + `view/item/context` entries. Push uses `execFlua` (awaited)
  rather than the terminal runner, because the stored hash must refresh
  after a successful upload. "Open in editor" also injects a
  `--%%deviceId:<id>` directive into the downloaded main's HEADER (above
  the EOH divider — the only place flua parses directives; a deviceId in
  the QA's own file header below EOH is inert and does not count), so
  `updateQA`/`uploadFile` tooling knows the id without asking; the
  provenance records BOTH the controller hash at download and the local
  (post-injection) hash so the injected line itself never triggers the
  conflict warning. The controller-side hash is the file BELOW the EOH
  divider — exactly what qa_export uploads. Unpack no longer stacks a
  generated envelope over the controller's own header: a header-carrying
  main keeps its header (patched only for the parts that drift: the UI
  rows, the --%%file map, and the deviceId/qaFile pins; run-mode
  directives are dropped so a download is mode-agnostic). name/type and
  the declared --%%var defaults stay — the QA's identity and initial
  values, not its live state (a rename on the HC3 or a runtime variable
  is never baked back in). One EOH, no duplication — the file IS the
  export; only headerless mains (HC3-web-created) get a generated,
  marker-carrying envelope that qa_export strips back off, and extras'
  prepended metadata is stripped the same way (pinned by
  test_export_strips_the_generated_unpack_envelope). The
  envelope carries the `--%%deviceId`/`--%%qaFile` pins:
  "Open in editor" unpacks with `--tool unpack --device-id <id>` (the
  downloadQA convention), so the id never needs extension-side injection.
- `vscode/package.json` — commands `flua.hub.openInEditor` /
  `flua.hub.push`; settings `flua.qaWorkspaceRoot` (default
  `~/flua-workspaces`) and `flua.confirmControllerEdits` (default true).
- `src/flua/tools/qa_status.py` — the hash source:
  `{"id", "name", "modified", "mainHash", "ok"}` from `/devices` +
  `/quickApp/{id}/files/main`; pinned by `tests/test_qa_status.py` against
  a mock HC3.

## Open choices made

- Workspace root default `~/flua-workspaces/` (user-visible, git-able,
  survives cache clears) — the old "Download into the open workspace" stays
  as a secondary action for single-repo workflows.
- `installSkillsOnOpen` from the draft plan was dropped: `--tool setup`
  ships the skills files by default, so the extra setting had no work left
  to do.
- The setup template's `launch.json` carries only the two `luaMobDebug`
  configs — the focus is pip users, and the repo's debugpy run configs
  need the flua Python module importable. The repo's own `.vscode/` keeps
  all five for development. The file uses a `vendor-set` policy instead of
  `if-absent`: a re-run replaces it while every configuration is a known
  vendor one (so old scaffolds with the confusing debugpy configs are
  upgraded on the next `--tool setup` — which "Open in editor" runs on
  every open) and keeps it once a user configuration appears.
