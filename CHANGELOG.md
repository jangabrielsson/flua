# Changelog

All notable changes to flua. Versions follow the package version; each entry
summarizes the commits in that release (full history:
`git log --pretty=format:"%h %ad %s" --date=short`).

## [0.2.2] - 2026-12-23

### Changed
- build: pin ruff to 0.17.8

### Fixed
- updateQA clears a stale uiView on classic QAs
- parity mutations loop var shadows dataclasses.field (ruff F402)

## [0.2.1] - 2026-12-23

### Changed
- fix indexes
- tools: per-file updateQA sync — fix HTTP 500 on --%%file changes and lost UI
- note the debugger's dependence on the single shared VM
- test: stamp feedback reports against the live flua version

## [0.2.0] - 2026-12-10

### Changed
- Add phase-1 --tool term dashboard with tabbed screens and colored log levels

## [0.1.227] - 2026-12-09

### Changed
- child tabs are web-only + clarify raw-UTF-8 request
- ADR 0018 — one shared Lua VM, not a process per QA

### Fixed
- tabView supports text titles (image icons optional)

## [0.1.226] - 2026-12-08

### Added
- --tool term <file> — a terminal dev dashboard
- debugger step-into can skip flua's runtime Lua files

### Changed
- examples: Hue v2 SSE stream + fix http.lua timeout unit
- note how to stop a long-lived SSE QA cleanly
- correct SSE keepalive + document debug printf and SSE id

### Fixed
- proxy forwards image 'source' as 'url' to child devices
- net.HTTPClient options.timeout is milliseconds, not seconds

## [0.1.225] - 2026-12-07

### Changed
- refresh the shipped AGENTS.md
- Child demo from Christb

## [0.1.224] - 2026-12-06

### Fixed
- WebSocket constructor takes no arguments (HC3 parity)

## [0.1.223] - 2026-12-06

### Changed
- proxy: fix child updateView targeting the child, not the proxy
- ADR 0017 — don't fork vscode-mobdebug; take over only when VS Code breaks it

### Fixed
- viewer live-updates nested vertical elements

## [0.1.222] - 2026-12-06

### Fixed
- uiView empty LIST fields cross the bridge as arrays, not objects
- v2 select always carries values=[] — the HC3 rejects a uiView whose select lacks it

## [0.1.221] - 2026-12-06

### Changed
- proxy: CONNECT ping matches the known-working HC3 GET shape (headers, no options.timeout)
- proxy: re-deploy a stale HC3 proxy — name-matching reused old PROXY_LUA forever

## [0.1.220] - 2026-12-06

### Changed
- proxy: warning wording — 'callback … did not arrive', not 'deployed'
- proxy: 12s grace for the CONNECT round-trip ping — the HC3 pings late

### Fixed
- proxy ping check no longer false-positives on the ping-before-arm race
- sanitizeMsg preserves the json-array marker on the bridge
- proxy actionHandler forwards argless args as an array, not an object

## [0.1.219] - 2026-12-06

### Changed
- troubleshooting audit — proxy ping warning, --tool log, PEP 668 installs
- troubleshooting — the exact ports the HC3 needs inbound (proxy + helper)
- forum post — what happens when you upload and download a QA (the header story)

## [0.1.218] - 2026-12-06

### Changed
- unpack: keep the QA's declared name/type and --%%var defaults
- unpack: patch identity/mode/var from the device — the kept header is the QA's author intent, not its live state
- unpack: keep the controller's own header — one EOH, patched in place
- proxy: CONNECT round-trip ping surfaces a blocked callback path (firewall)
- vscode: the deviceId pin lives in the generated envelope — unpack --device-id

## [0.1.217] - 2026-12-05

### Changed
- export: strip the generated unpack envelope — controller files stay byte-stable
- vscode: the deviceId pin lives in the HEADER — below-EOH directives are inert for flua
- setup: vendor-set policy for launch.json — migrate old scaffolds, keep custom configs
- vscode: deviceId pin on download + mobdebug-only launch.json in the setup template

## [0.1.216] - 2026-12-04

### Added
- the QA editor loop — open in editor, edit offline, save to HC3 (vscode)

### Changed
- luals: mqtt in the .luarc.json diagnostics globals (the HC3 global was missing)
- luals: bit32/bit in the .luarc.json diagnostics globals (repo + pip template)
- check: whitelist the bit32/bit compatibility shims as known globals

## [0.1.215] - 2026-12-04

### Changed
- the mock-server HTTP contract, the offline /quickApp files API, and dev-only globals (issue #8)

## [0.1.214] - 2026-12-04

### Changed
- test: wait for the disconnected print in the two pong-timeout tests

## [0.1.213] - 2026-12-04

### Added
- setTimeout/setInterval take the HC3's optional error callback

### Changed
- test env.

### Fixed
- single-file PUT of main for imported QAs + live file list on restart (issue #7)

## [0.1.212] - 2026-12-04

### Fixed
- ws keepalive settings made before connect() are applied, not dropped (issue #6)

## [0.1.211] - 2026-12-03

### Added
- the HC3 SDK globals __fibaroSleep and encodeURL
- ws setPongTimeout + HC3-parity pong-timeout event (no close)
- HC3-compatible websocket keepalive pings — enablePing/setPingInterval/disablePing, off by default

### Changed
- net-impl note — what the HC3's net.* modules are built from (LuaEnvironment field guide)
- best-practices post — scenario files via --%%include and the --%%-prefix trick to disable directives

## [0.1.210] - 2026-12-03

### Changed
- best-practices post — the flua-test snippet ships portably (--%%file) and no-ops on the HC3
- forum post — best practices for calm QuickApp development
- better alarm test example
- alarms: reject non-list devices (the Lua off-by-one trap); fix the alarm-test example's array append
- viewer: labels render HTML again (lenient v1-style preview) — documented against the HC3's plain-text v2 labels
- viewer: v2 labels render plain text like the HC3 (the rich-text route is the v1 view)
- forum post — what's new in 0.1.184-0.1.209
- fix

## [0.1.209] - 2026-12-01

### Changed
- drop the alarm-panel example test (the example is gone) and its docs references
- fix
- alarms: match the HC3's home-state events — HomeDisarmStateChangedEvent on transitions only (newValue/oldValue = disarmed state), no HomeArm variant
- alarms: no auto-created default partition — the sim starts partition-less like a fresh controller

### Fixed
- feed events reach RefreshStateSubscribers through one pump sweep — route-recorded alarm events were never delivered

## [0.1.208] - 2026-12-01

### Added
- native HC3 alarm partitions — devices-list breach (binarySensor value), QA partitions, tryArm, alarm events, online union

### Changed
- fix
- the idle count hook costs ~half terminal speed on tight-loop benchmarks, nothing on real QA code
- mobdebug: idle count hook fires every 1000 instructions and skips the per-event preamble
- mobdebug: idle attached sessions use a count hook (200 instructions) instead of call events — near-free, still receives mid-run breakpoints
- expose the debug hook's live mask (_FLUA.debuggerMask) — the cost signal F5/^F5 can't provide
- debugger observability: announce the mobdebug attach, expose _FLUA.debuggerAttached()
- spec: distill leaf schemas (enum values) into hc3-api.json; document the alarm partition contract in the REST skill

## [0.1.207] - 2026-12-01

### Added
- --tool log — tail a QA's /debugMessages from the HC3 (full buffer first, then a cursor stream)

### Fixed
- --tool log tail — the HC3's last/nextLast is a backward cursor; re-poll the newest page and dedupe by id

## [0.1.206] - 2026-11-30

### Added
- _FLUA.debuggerOff/On — drop/reinstall the mobdebug hook around heavy computations

### Changed
- fix

## [0.1.205] - 2026-11-30

### Added
- native-backed bit32/bit shims in every QA environment (HC3 Lua 5.3 compat; sha2 takes the fast path)

### Changed
- ackerman speed test

## [0.1.204] - 2026-11-30

### Fixed
- unwrap the tree node VS Code passes to hub context-menu commands; surface handler errors
- hub context-menu commands act on the tree selection (VS Code passes no args from view/item/context)

## [0.1.203] - 2026-11-29

### Fixed
- hub context-menu commands got no args (tree items declared none) — wire QaInfo, warn on unreachable hub

## [0.1.202] - 2026-11-29

### Changed
- test: tabs.lua declares --%%keep-alive now honored offline — override it in the drain test
- post 38 — classes clarified (textPositionBelow/toggle shapes, slider one-liners, layout classes are container-level)
- note — flua as an agent tool (analysis + prioritized improvement candidates)
- make --%%keep-alive:true work in every mode — the portable form of _FLUA.keepAlive()
- ui: panel view is a responsive auto-fit grid (panels keep their own heights)

## [0.1.201] - 2026-11-27

### Changed
- test: assert the new simdevice boot line (type included)
- fixed log for simdevices

## [0.1.200] - 2026-11-27

### Added
- createDB --full captures the whole house (physical devices, rooms, globals, scenes, alarms, profiles)
- resolve sim devices through the catalog's base-type chain (com.fibaro.FGMS001 -> motionSensor)
- seed 'emulate' key — instantiate bundled sim devices behind seeded house devices (layer-2 selection)

### Changed
- fix
- example: emulate the whole demo house; usedb.lua runs it via --%%db

### Fixed
- pinned QAs keep the seeded room; regenerate the capabilities index; end the house-seed test despite the live house

## [0.1.199] - 2026-11-27

### Changed
- test: pin the class parentheses rule; note it in the auto-applied QA instructions
- assert a parent class when () is given; note the parentheses rule in lua-basics

## [0.1.198] - 2026-11-26

### Added
- rollerShutter sim device (mirrors the HC3 quickapp template)

### Changed
- fix

## [0.1.197] - 2026-11-26

### Added
- honor --%%deviceId as a device id pin in the emulator (layer-2 device emulation)

### Changed
- test: poll the port flua actually bound in the --ui/--docs CLI tests (busy-port fallback race)
- warn when an online seed shadows same-id HC3 devices (startup + per-id in the /devices union)
- rebuild the tutorial PDF after the chapter refresh
- refresh tutorial minors — doctor/setup blocks, error output, banner text, --instant/--step, variable persistence, UI element list, TRACE lines
- fix tutorial claims that drifted from the engine (directive comments, proxy ids, updateQA, --%%rsrc in libs, test tooling)
- sync post 03's log excerpt with current boot/fire timestamps

## [0.1.196] - 2026-11-25

### Changed
- rsrc: reject the old whole-view form again — Christb mixed the two forms
- test: node --check guards the viewer's inline script

### Fixed
- viewer JS parse error; accept the old whole-view --%%rsrc form

## [0.1.195] - 2026-11-25

### Changed
- drop 'plugin-only territory' from post 38's index covers
- drop the plugin-only section from post 38
- ui: vertical elements — columns of nested rows, shareable in a row
- forum post 38 — the uiView format field guide

## [0.1.194] - 2026-11-25

### Changed
- docs/example: the divider is v2-only (no line in the legacy renderer)
- examples: ui-divider — the HC3's divider line on a child uiView
- ui: space elements — the HC3's divider (classes borderTop)
- quote --tool api paths with ? (the shell globs them)
- tests: the api tool joins the registry's pinned list
- tools: flua --tool api — probe the HC3 without curl

## [0.1.193] - 2026-11-25

### Changed
- rsrc: one directive is ONE row (--%%u shape); uibuilder exports per row
- image updates are 'source'-only on the HC3; uiView keeps the original url
- sim: updateView 'source' remaps to an image element's url

## [0.1.192] - 2026-11-25

### Changed
- classes switch label styling, not the rendering path
- v2 labels render plain text on the HC3 — HTML shows literally
- v2 label HTML is Angular-sanitized — font color works, style attributes don't
- docs/viewer: circle/squircle did not affect a child-dialog button (5.221)
- ui: classes= passes through on every element; viewer honors the size classes

## [0.1.191] - 2026-11-25

### Changed
- uibuilder: label textAlign and button color properties
- --%%rsrc value is a list of ROWS — explicit row nesting
- ui: textAlign= rides in the element style; viewer aligns labels
- docs/viewer: style.color is inert on labels — color text with HTML
- viewer: label style.color tints the text (HC3 parity); docs: color format
- weight never changes text size
- rsrc: repeated --%%rsrc:name: directives extend the resource's rows
- viewer: image elements render like the HC3 — natural aspect, no weight scaling
- runtime: a uiView-bearing child device gets useUiView=true
- ui: hoist a lone element's weight onto its uiView row
- ui: element weight= and color= ride in style; viewer honors both

## [0.1.190] - 2026-11-25

### Changed
- cross-doc links, GitHub anchors, and Windows-safe rendering
- render the core .md guides as themed .html pages

## [0.1.189] - 2026-11-25

### Changed
- cli: flua --docs — serve the docs channel and open it straight in the browser
- toolbox page — link posts 36/37, cover all 31 tools
- vscode: reuse the shared flua terminal; autoCloseTerminal option
- tools: uploadQA takes a ready .fqa; vscode: one-step Upload as new QA
- fix
- the list element is not usable on the HC3 from QA views

## [0.1.188] - 2026-11-24

### Added
- uibuilder — reorder rows with per-row up/down arrows
- examples/list.lua — the data-bound list demo
- the list element — the HC3's data-bound list (the last view element)

### Changed
- fix
- list element live verdict — HC3 renders lists only from plugin views

### Fixed
- child_bindings keeps direct-action bindings verbatim + list-child probe

## [0.1.187] - 2026-11-24

### Changed
- test: harden the --ui keepalive pin against parallel-load hiccups
- the useUiView skeleton default's scope (children override at creation)
- quickapp-ui skill covers the new elements

### Fixed
- a uiView-bearing child is implicitly v2, whatever the parent's format
- children inherit the parent QA's useUiView

## [0.1.186] - 2026-11-24

### Added
- --%%rsrc accepts the explicit :u: kind marker

## [0.1.185] - 2026-11-24

### Added
- colorPicker + colorTemperaturePicker — the last two view elements

### Changed
- forum post 37 — the uibuilder

## [0.1.184] - 2026-11-23

### Added
- uibuilder — options box documents its one-per-line Text=value format
- uibuilder — per-chip element removal
- uibuilder — assembly-in-the-middle, properties-on-the-right, click-to-select preview
- rows allow up to 10 elements; the builder enforces the row rules
- --tool uibuilder — the visual UI builder (ADR 0016)

### Changed
- ADR 0016 accepted — three-way target, directives-first export
- ADR 0016 — a web UI builder for --%%u/--%%rsrc (proposal)
- post 36 — drop the --child flag mention
- examples: keep the inline-literal ui-3-children as ui-3-children_old.lua
- forum post 36 — child UIs as resources, packaged automatically
- forum post — What's new in flua 0.1.174 through 0.1.183

### Fixed
- uibuilder duplicate-name warning; viewer keeps empty-text controls full-height
- uibuilder — typing in the properties panel keeps focus

## [0.1.183] - 2026-11-23

### Added
- --%%rsrc scans --%%file extras too
- --%%rsrc — named child uiViews as resources, packaged as rsrc.lua

### Fixed
- --%%rsrc re-packaging stays idempotent; declared rsrc files own the name
- image components carry no text/icon passthrough + rsrc unpack roundtrip test

## [0.1.182] - 2026-11-23

### Added
- ui-3-children — tabbed, collapsible and 6-button child demos

### Changed
- fix
- fix
- soften the UI-events post — observations, not claimed source access
- note the main-vs-child delivery asymmetry (event table vs raw value)
- drop the debate-leftover sentences from the child-dispatch texts

### Fixed
- sync .luarc.json into the setup template

## [0.1.181] - 2026-11-23

### Changed
- fix
- forum index lists the new UI-events post
- forum post as HTML, in the series format
- forum post — v1/v2 described by their actual structure
- forum post — replace the two-roads framing with the three cases
- drop the wrong child-dispatch claim — each child resolves its own methods
- forum post — fix the child-dispatch passages
- forum post — how QuickApp UI events really work on the HC3
- the HC3 UI event dispatch model (QA, children, v1, v2)
- one uiView format for main QA and children — --child is a delivery choice

### Fixed
- guard _FLUA.keepAlive() in the uploadable examples
- --as-lua --child argless bindings emit json.array() — the HC3 app drops {} args

## [0.1.180] - 2026-11-23

### Added
- child-UI delivery — --as-lua --child bindings + declarative action execution

### Changed
- ui child test

### Fixed
- --as-lua emits valid Lua for $jason and separates the locals

## [0.1.179] - 2026-11-23

### Added
- --tool ui --as-lua — paste-ready UI tables for createChildDevice

## [0.1.178] - 2026-11-23

### Added
- image + collapsible UI elements, v2 check guard, live-verified HC3 notes
- tabView UI element — declaration, viewer rendering, HC3-verified upload

## [0.1.177] - 2026-11-22

### Changed
- fix

### Fixed
- dofile and _FLUA.loadFile run in the QA env; document class() and loader contracts

## [0.1.176] - 2026-11-18

### Changed
- test runner: the deadline is the runner's own wall clock

## [0.1.175] - 2026-11-18

### Changed
- luacheck: bundled-lib style suppression + the project-config contract
- forum: What's new in flua — 0.1.138 through 0.1.173

## [0.1.174] - 2026-11-18

### Changed
- luacheck: the leftovers — __-runtime sweep, std-table fields, no style gate

## [0.1.173] - 2026-11-17

### Changed
- luacheck: allow_defined, class scanning, project config wins

## [0.1.172] - 2026-11-17

### Changed
- luacheck: the config-file form, the class global, and a clean-recipes gate
- luacheck tool: the ecosystem linter over a QA's file closure
- HassQA field report (issue #4): triage — fixes, aliases, the test runner

## [0.1.171] - 2026-11-16

### Changed
- caps: six more entries — builder, self-tests, deploy, icons, migrate, debugger

## [0.1.170] - 2026-11-16

### Changed
- caps: regenerate the index — the feedback tool joined the registry
- feedback: the tool half of the loop — scaffold, list, file as an issue
- caps: the integration-protocol story — workflow, device models, mock peers
- caps: the complete net.* surface — sockets, servers, ws client, mqtt
- caps: ten more entries — the tooling, agent, and runtime surfaces
- caps: the derived half — tools, sim devices, REST routes in the index
- caps: twelve more curated entries — the runtime knowledge agents need
- caps: the capabilities index — curated, pinned knowledge for agents
- tests: de-flake the scene date-trigger test (CI minute-boundary race)

## [0.1.169] - 2026-11-15

### Changed
- tests: the plain-readonly gate fake gets the readonly+call hook
- readonly+call: device actions pass, everything else stays blocked
- readonly mode: online reads, no HC3 writes
- ADR 0015 — the recipe builder is a parked tool, not a wizard

## [0.1.168] - 2026-11-15

### Changed
- builder: simulated-device picks — the offline (and not-yet-installed) path
- verify: fixed start times + waitUntil — the noon-anchored sunset scenario
- verify: the sunset scenario — rewind the clock to just before sunset
- ci: verify-all — the template scenarios as a paths-gated gate
- builder: --list and --verify — run a recipe's scenario in the sim
- recipes: event-driven reactions for motion, door, and flood
- recipes: threshold sliders in the QA UI, synced both ways
- the recipe manifest schema (params, filters, categories, simDevices)
- recipes: heat-when-cold + simDevices — recipes can declare world devices
- simdevices: sensor UIs — breach buttons and value sliders in the web view
- tests: de-flake the ws server disconnect test (CI 3.11 failure)
- builder: View UI — the HC3-style web view of the running QA
- builder: a fresh sim log per run, not one shared appended file
- builder: simulate-in-place — run the generated QA on the laptop
- builder: a category selector above the template list

## [0.1.167] - 2026-11-15

### Changed
- recipes: widen the humidity and flood pickers to their base types
- recipes: device actions through fibaro.call, not raw api.post
- qa builder MVP: flua --tool build — recipes to QAs in the browser
- recipes: read variables in onInit, never at module scope
- The recipe library: finished QAs for the builder and the forum
- Tutorial refresh + the wider-audience plan

## [0.1.166] - 2026-11-14

### Changed
- Icon manager: custom room/scene icons serve flat, not in a directory

## [0.1.165] - 2026-11-14

### Changed
- inspectFQA + pack --verify: prove a packed artifact came out right
- Triage the Sonos offline-suite report (skills + parked items)

## [0.1.164] - 2026-11-13

### Changed
- Skill: document the WebSocket mock server's push surface
- net.WebSocketServer: server-initiated push, lifecycle events, disconnect

### Fixed
- add missing interface declaration for RemoteController

## [0.1.163] - 2026-11-13

### Changed
- Icon families resolve through the type hierarchy

## [0.1.162] - 2026-11-13

### Changed
- QA-facing GET /icons serves the v2 type table, like on the controller

## [0.1.161] - 2026-11-13

### Changed
- Send X-Fibaro-Version: 2 on the remote REST, like the web UI interceptor

## [0.1.160] - 2026-11-13

### Changed
- Icon manager: probe the asset tree instead of trusting deviceType
- Icon manager: bump the port instead of crashing when it is taken
- /devices?isTypeOf= — the HC3's inheritance filter, emulated

## [0.1.159] - 2026-11-13

### Added
- add support for .fqa files in flua.examples package data
- update icon installation logic and add demo configuration

### Changed
- example: provider-generic icon files (all four families)
- example: guard _FLUA.mode — nil on a real HC3
- example: fix the icon URL overrides — getVariable returns "", never nil
- Self-installing icon set example + full loopback rewrite policy

## [0.1.158] - 2026-11-13

### Changed
- Icon manager: room and scene tabs

## [0.1.157] - 2026-11-13

### Added
- add displayIcons example for browsing and displaying user icons
- add _FLUA.hostIP for accessing the dev machine's LAN address and update documentation

### Changed
- flua --tool icons ui — the HC3 icon manager
- park the /proxy username/password emulation gap
- add project review for flua with detailed assessments and recommendations
- the asset tree is public on port 80 — fix the icon recipe
- net.HTTPClient responses are byte-faithful (raw bytes, like the HC3)
- extend the icon note with the 11111/11112 split and flua divergences
- icon tutorial post (forum series + web docs)

### Fixed
- update icon URL to use port 11111 and improve documentation clarity

## [0.1.156] - 2026-11-12

### Changed
- --%%icons:path — preview a local icon set in the web view
- park the QA self-installs-its-icon-set recipe
- Custom icon sets: render state files (binary/multilevel/shutter)
- Custom icons: fetch the real artwork from the userIcons tree
- improve file name validation for HC3 editor compatibility
- release.sh: retry the tag push on GitHub's object-store race

## [0.1.155] - 2026-11-12

### Changed
- Skills: never patch flua from downstream projects — file an issue
- Skill docs: the apiVersion marker preserves the JSON create, not the endpoint

## [0.1.154] - 2026-11-12

### Changed
- Collapse CI bursts with concurrency groups + manual PyPI dispatch
- Park the upload-wire-format simplification
- The real trigger: initialProperties.apiVersion, not the endpoint

## [0.1.153] - 2026-11-11

### Changed
- Skill recipe: install an .fqa from a QA (QA-installs-QA)

## [0.1.152] - 2026-11-11

### Changed
- Rewrite the HC3 loopback API to the sim's own server offline
- Parse the web-import multipart format in the sim

## [0.1.151] - 2026-11-11

### Changed
- Merge the live icon library into the viewer's iconMap online
- Warn when a QA sets a deviceIcon outside the icon catalog

## [0.1.150] - 2026-11-11

### Changed
- Tolerate a prompt signal-death in the Ctrl-C long-poll test

## [0.1.149] - 2026-11-11

### Changed
- Cover all QA-create paths with the web-import endpoint + skill entries
- Silence the proxy-mode warning on the pack path
- Send the .fqa as a real file part in the multipart import

## [0.1.148] - 2026-11-11

### Changed
- Serve the web-import endpoint in the release-test mock HC3
- Upload QAs through the HC3's web-import endpoint
- Match the HC3's own legacy export shape byte-for-byte

## [0.1.147] - 2026-11-11

### Changed
- Pack legacy UIs in the HC3's standard export shape (no uiView)

## [0.1.146] - 2026-11-11

### Changed
- Pack declared UI handler names onto the legacy viewLayout elements
- Add note: HC3 MQTT client vs app-facing brokers (field report)

## [0.1.145] - 2026-11-11

### Added
- pre-commit hook keeps the synced trees fresh
- address the Copilot-feedback trio — clearer defaults, the mock recipe, structural assertion totals

### Changed
- park the remaining Copilot-feedback items in the rainy-day list
- the Copilot feedback ships in the packaged docs tree too
- feedback from the Copilot Skoda session (pip-only workspace)

## [0.1.144] - 2026-11-11

### Added
- ship the packaged Skoda QA, pinned against drift
- the mock charges the battery to the target, at chargeRate per virtual hour
- respect the real MySkoda rate limit — 5-minute poll, 429 handling, mock parity
- the Skoda control QA loads the mock QA itself (loadQAfromFile)
- warn when updateProperty targets a property the type does not declare
- Skoda control QA + MyŠkoda API mock (offline pair)
- add comprehensive API documentation for Fibaro HC3 endpoints
- update API documentation for device retrieval with dynamic ID and property prompts
- expand API documentation with additional endpoints for custom events, weather, users, and quickApps
- add API documentation for device retrieval and event refresh
- add argument definitions for setBrightness, setColorTemperature, setIdleTimeout, setInterval, setMute, and setVolume actions
- typeinfo action signatures — argc-1 params, hand-maintained overrides

### Changed
- the low-barrier HC3 path — download Skoda.fqa, upload, set the variables
- refresh the Skoda README to the current pair
- streamline the Skoda mock-context setup (user edit)
- test: the embedded-mock test uses its own port (mockPort variable)
- genericDevice types and livelier Skoda UIs
- the Skoda pair runs on a fixed mock port — no global, no env dance
- the mock publishes its port in a global — no probe, no url wiring
- quickapp-patterns — the getVariable empty-string trap, and fix the pattern that had it
- prune argc<=1 actions from the overrides starter

### Fixed
- the mock label follows the charging progress too
- mock vin/key defaults apply only to the embedded mock
- the viewer battery indicator shows one decimal for fractional levels
- battery labels show one decimal
- the chargeLimit slider mirrors the fetched target charge
- guard os.getenv behind _FLUA in the Skoda QA; document the rule
- correct formatting in AGENTS.md for improved readability

## [0.1.143] - 2026-11-10

### Changed
- update toolbox post status to published with link and date
- update toolbox post status to published with link and date
- forum post — the flua toolbox (every --tool command)

## [0.1.142] - 2026-11-10

### Added
- --tool typeinfo — a type's or interface's implementation contract

### Changed
- forum post 34 posted
- post 34 + quickapp-patterns — guard interface changes with hasInterface
- forum post 34 draft — interfaces that work (types, interfaces, checked values)

### Fixed
- --check shows the updateProperty literal as written, not its repr

## [0.1.141] - 2026-11-10

### Added
- property type/enum checks against the distilled schema (Phase 2)
- device structures and interface semantics from the distilled type/interface schema (ADR 0014)

### Changed
- soften ADR 0014's source description
- demote devices.json — the schema answers, the capture only falls back
- ADR 0014 — setVariable's coercion is a different surface
- updateProperty mismatches — the HC3 ignores, flua warns and applies
- test: the interface-conflict pin compares only the interfaces a type declares
- record the mined type-system oddities; pin the conflict-free interface layer
- plan — device schemas from the HC3 type/interface XML
- update .gitignore to include HC3_info directory
- park the requirements flow — mark the design notes as the resume point

### Fixed
- match the HC3's served device shapes (parity alignment)

## [0.1.140] - 2026-11-09

### Added
- serve the skill guidance as resources, and the house-resolution rules

### Changed
- update .gitignore to include .vscode/mcp.json
- requirements flow — flua checks facts, the agent checks thinking
- requirements flow — loop 1 is analysis, not transcription
- requirements flow — spec format draft v0.1 (worked example)
- requirements flow — the state machine: two loops, two human gates
- requirements flow — the agent drives the interview via MCP Tasks
- requirements flow — the editor: chat in, interpretation out
- requirements flow — the sub-agent brief, the house as emulator setup, the demo gate
- reframe the requirements flow — the spec compiles to the agent's driving prompt
- design note — the requirements flow (elicitation + verification)
- ADR 0013 — no wizard app; the agent loop is the product surface
- quickapp-patterns — name/room resolution, the homeTable, and sunset scheduling
- teach agents about controller switching (hub profiles)
- ci: migrate the lupa cache off the deprecated save-always input

## [0.1.139] - 2026-11-09

### Added
- GET /weather serves the real HC3 in online mode
- qa_test — run self-asserting test QAs (flua test --json, the Test Explorer contract)

### Changed
- agents-future — the requirements-compiler analogy
- update forum index with new post links and statuses
- forum draft — working with agents (the loop, the testbed, and your part)
- forum post 33 — scenes around your QAs (the glue, tested offline)

### Fixed
- clarify comment for storing shaped partition in the table

## [0.1.138] - 2026-11-08

### Added
- enhance device id completion with name fragment matching
- honor the Test Explorer's per-file selection (run this one)
- Test Explorer adapter for self-asserting test QAs
- flua test --json — the machine contract for the Test Explorer adapter

### Changed
- run Test Explorer discovery without xdist (-n 0 overrides the addopts)
- configure the Python Test Explorer for pytest (and the venv interpreter)
- fix the feedback-loop post date (Oct 31)
- mark the forum series posted with links
- forum what's-new summary for 0.1.127-0.1.137
- forum post 32 — the VS Code extension workflow (and fix post 31's teaser)

## [0.1.137] - 2026-11-08

### Added
- switch-hub picker and serial-keyed per-hub state in the extension
- hub profiles tool (--tool hub add/list/switch/remove) with pinning tests

### Changed
- hub profiles design note and USAGE section
- ci: heal the lupa cache — save-always + a fresh key slate the poisoned entries
- ci: pin the cached lupa wheel to <2.7 — the cache held a 2.8 artifact the resolver rightly rejected
- ci: install the cached lupa wheel by path (3.15 resolver ignored find-links)

## [0.1.136] - 2026-11-08

### Added
- hub-newer staleness badge and 30-day cache pruning in the hub view
- hub resource cache for the VS Code extension (View .fqa, cached downloads)
- hubList carries the modified timestamp for cache freshness
- HC3 hub tree and hub-aware completions in the VS Code extension
- hub and house data tools (--tool hubList, --tool house) with pinning tests

### Changed
- document the new tools, the hub view, and the house completions
- position flua as the engine with apps built on top
- design notes for the VS Code extension surfaces
- test: ensure log tag reflects correct QA ID without duplication
- add forum troubleshooting post (Windows + macOS)

### Fixed
- downloadFQA sends an empty-object body and falls back to the GET export

## [0.1.135] - 2026-11-05

### Added
- ensure non-ASCII UI text is sent as raw UTF-8 in proxy mode

## [0.1.134] - 2026-11-05

### Added
- add _FLUA.mainPath for accessing sibling files in QA directory
- proxy example echoes slider value back with updateView

### Changed
- note the HC3 classic-UI slider updateView render bug

### Fixed
- enhance debug output in UPDATEVIEW for better value tracking

## [0.1.133] - 2026-11-05

### Added
- a friendly goodbye on Ctrl-C (👋 Goodbye!)

### Fixed
- proxy updateView now reaches the live HC3 UI via the proxy's own QA

## [0.1.132] - 2026-11-05

### Changed
- ci: bump actions/cache to v5 (Node 20 deprecation)

### Fixed
- deviceAction dispatches by id through onAction; hold booting targets

## [0.1.131] - 2026-11-05

### Fixed
- route device actions through the QA's global onAction

## [0.1.130] - 2026-11-05

### Changed
- test: retry the wall-clock budget in the virtual-second run-for test

### Fixed
- enable tracing in onAction function for better event logging
- upload raw UTF-8 fqa bodies — the HC3 stores escapes as Latin-1
- upload .fqa bodies as ASCII-escaped JSON (non-ASCII names garbled)
- tolerate the HC3's Latin-1 and string-wrapped upload responses

## [0.1.129] - 2026-11-04

### Fixed
- proxy cleanup failures abort with a clear error instead of piling on

## [0.1.128] - 2026-11-04

### Fixed
- accept a bare-id POST /quickApp response when deploying the proxy
- report devices a failed proxy deploy created anyway (the HC3 quirk)
- proxy discovery fallback and deploy diagnostics (forum bug report)
- declare json.util.InitArray and json.array in the LuaLS types

## [0.1.127] - 2026-11-04

### Added
- enforce the HC3 file editor's name rule for --%%file names
- fetch an HC3 device's UI back to --%%u rows (--tool ui --device)

### Changed
- forum post 31 — the promised proxy-mode deep dive
- the mode x call routing matrix in USAGE.md
- forum posts 30 (FluaHelper) and the compatibility notes

## [0.1.126] - 2026-11-04

### Added
- parity probe QA transcript and helperFibaro probes (step 4)
- parity mutation sequences, artifact tracker, and parityCleanup (step 3)
- parity capture tool and offline replay suite (Tier 1, step 2)
- helper server binds a free OS port by default
- route variable endpoints by device namespace like the other REST APIs
- FluaHelper bridge — api.helper and api.helperFibaro through a helper QA on the HC3
- add tests for pump idle polling behavior and update documentation in rainy-day todos
- add .gitattributes to manage GitHub language statistics and exclude generated files
- add VS Code snippets for common QA patterns and update documentation
- enhance shell argument quoting for cross-platform compatibility and improve webview panel messaging

### Changed
- stop recording the real HC3 serial in parity fixtures
- extract the parity shape oracle into flua.parity.normalize
- design the HC3 parity harness (capture once per FW, replay offline)
- warn against running the same QA in proxy mode from parallel flua instances
- drop unused examples/error.lua probe

### Fixed
- parity round complete — 65 offline tests pin the 5.221.21 contract
- QA-context parity from the probe transcript (HC3-verified 5.221)
- capture-side parity tooling + quickApp/device-delete statuses
- shape parity — weather, profiles, panels/notifications + harness normalization
- customEvents/globalVariables parity with the live HC3 (5.221 verified)
- parityCapture --dry-run must not execute the write-side probes
- add QuickApp:getProperty — the HC3 method the sim lacked
- validate variable names like the HC3 in the variables routes

## [0.1.125] - 2026-11-03

### Fixed
- update wheel installation script to use absolute paths for compatibility

## [0.1.124] - 2026-11-03

### Added
- enhance CI workflow to support Windows and improve compatibility documentation
- implement shape-only stub warnings and route classification for API endpoints
- add alarm system control panel and enhance alarm endpoint functionality
- enhance loadSimDevice functionality with optional directives for property overrides

### Changed
- Enhance documentation and compatibility information for flua
- test: add coverage for all example files in package-data globs

### Fixed
- correct rootDir configuration in tsconfig.json

## [0.1.123] - 2026-11-02

### Added
- enhance color handling in UI components and add tests for RGB sliders

## [0.1.122] - 2026-11-02

### Added
- add alarmEndpoint for managing alarm partitions with state handling

## [0.1.121] - 2026-11-02

### Fixed
- increase poll limit to 300 for better timing accuracy in alarm panel readiness check

## [0.1.120] - 2026-11-02

### Added
- improve UI element handling and add warning for missing elements

## [0.1.119] - 2026-11-02

### Added
- enhance documentation styling and add interactive CodeLens features for QuickApp methods

## [0.1.118] - 2026-11-02

### Added
- enhance structured findings with line and column information for better diagnostics
- remove deprecated QuickApp UI examples and add refresh state logger

### Changed
- Add installation guides for macOS and Windows, along with documentation and troubleshooting resources
- enhance troubleshooting documentation for HC3 QA sandbox restrictions
- Add simulated devices for HVAC, sensors, and weather management

## [0.1.117] - 2026-11-01

### Added
- implement custom REST route registration with enhanced capabilities

### Changed
- remove outdated HC3 views documentation

## [0.1.116] - 2026-10-31

### Added
- enhance locale handling for Lua patterns and update documentation

## [0.1.115] - 2026-10-31

### Added
- add feedback issue template and documentation for user feedback process
- add UI interaction test and JSON fixture for self-asserting pattern

### Changed
- Add response to additional Flua proposals and update rainy day todos

### Fixed
- add "COND" to the list of log levels in .luarc.json
- improve error handling in QuickAppBase and enhance test coverage for UI callback failures

## [0.1.114] - 2026-10-31

### Added
- add Batch B verification results and fix for mapped UI callback errors

## [0.1.113] - 2026-10-31

### Added
- add response document for GPTAstra feedback on Fibaro QuickApps

### Changed
- Enhance documentation and testing for flua

## [0.1.112] - 2026-10-31

### Added
- implement --strict-tests and --result-json options for improved error handling and reporting

## [0.1.111] - 2026-10-31

### Added
- Add proposed changes for Flua and improve Sonos debugging experience

## [0.1.110] - 2026-10-31

### Changed
- Enhance WebSocket debugging and migration support

## [0.1.109] - 2026-10-31

### Fixed
- improve socket timeout handling in WsClient to enhance connection stability

## [0.1.108] - 2026-10-31

### Fixed
- enhance websocket client and server handling for connection stability and error resilience
- ensure thread-safe writes in WsClient and handle server-initiated close correctly

## [0.1.107] - 2026-10-30

### Fixed
- improve wait mechanism in test_db_online_persists_only_emulator_state to avoid race conditions

## [0.1.106] - 2026-10-30

### Added
- add support for secret QuickApp variables with --%%svar directive

## [0.1.105] - 2026-10-30

### Added
- accept legacy directive spellings for compatibility in plua migration
- add support for old-style directive spelling in checks and migrations

## [0.1.104] - 2026-10-29

### Added
- release button focus after action to ensure UI updates without page reload

## [0.1.103] - 2026-10-29

### Added
- optimize year-pinned cron scene boot performance by skipping unnecessary date scans

## [0.1.102] - 2026-10-29

### Changed
- Implement Sec-WebSocket-Protocol header validation and handling in WsClient

## [0.1.101] - 2026-10-28

### Added
- mcp - add flua_tool command and enhance QA run with step and runFor options

## [0.1.100] - 2026-10-28

### Added
- add plua to flua migration tool and documentation

## [0.1.99] - 2026-10-28

### Added
- enhance API behavior and documentation for remote mode and plugin.restart()
- implement watch mode to survive QA boot errors and restart on file save

## [0.1.98] - 2026-10-28

### Added
- write JSON with raw UTF-8 encoding to handle emojis correctly

## [0.1.97] - 2026-10-27

### Added
- ensure deterministic exit for step-rearming engine with idle checks

## [0.1.96] - 2026-10-27

### Added
- implement background timers that fire without keeping the run alive

## [0.1.95] - 2026-10-27

### Added
- update date trigger evaluation to consider scheduled fire time and adjust related tests

## [0.1.94] - 2026-10-27

### Added
- update --run-for handling to include wall cap logic and adjust related tests

## [0.1.93] - 2026-10-27

### Added
- enhance --run-for option to support step mode and update related documentation

## [0.1.92] - 2026-10-27

### Added
- add --step mode for deterministic deadline-ordered fast-forward

## [0.1.91] - 2026-10-27

### Added
- update include file path resolution to anchor against the include's directory
- enhance tool command help text to include icons download information

## [0.1.90] - 2026-10-26

### Added
- implement icon management for devices

## [0.1.89] - 2026-10-26

### Added
- add support for light sensor and update UI elements for device health

### Changed
- Enhance embedded UI functionality and improve HTTP response handling

## [0.1.88] - 2026-10-25

### Added
- enhance websocket debugging and state inspection tools

## [0.1.87] - 2026-10-25

### Changed
- add detailed documentation for 'updateView' lost reference bug and reproduction steps

### Fixed
- resolve 'lost reference' issue by ensuring independent copies in updateView

## [0.1.86] - 2026-10-25

### Added
- enhance Lua object handling in JSON conversion and add tests for websocket frame delivery

## [0.1.85] - 2026-10-25

### Added
- add self-testing capabilities for QuickApps with `flua test` and enhance documentation
- enhance CLI argument handling for --debugger and --ui flags to support optional ports

### Fixed
- update test for packaged documentation to handle timestamped PDFs

## [0.1.84] - 2026-10-25

### Added
- add timeline feature to UI, including new timeline page and integration with system log
- add support for stepping into internal wrappers in debugger, enhancing debugging experience
- implement flua-mcp registration and unregistration with Copilot, enhance directive handling in CLI and documentation

### Changed
- Remove deprecated thermostat and sensor templates; introduce flua test runner and audit tests

## [0.1.83] - 2026-10-24

### Added
- automate VS Code extension publishing with GitHub workflow
- update VS Code extension details, add license, and include icon
- enhance .fqa package handling and identity property management

## [0.1.82] - 2026-10-24

### Added
- update unpacked file naming convention to include QA name
- implement .flua-directives for directory-scoped overrides and update documentation

### Changed
- remove obsolete db.json and log.json files

### Fixed
- sync __init__ version with the released 0.1.81

## [0.1.81] - 2026-10-23

### Fixed
- qa_start waits for the QAs to finish booting before returning, so a probe
  right after start sees booted QAs and their events (was a race on slow
  runners)
- the Ctrl-C exit test nudges SIGINT twice and reports the child's stderr
  when it wedges

## [0.1.80] - 2026-10-23

### Added
- add structured run traces for agents with --trace option

## [0.1.79] - 2026-10-22

### Added
- update Modbus mock server to support configurable listen port
- enhance viewer UI with remembered view toggle and improved condensed mode display

## [0.1.78] - 2026-10-22

### Added
- Enhance UI and functionality for Modbus Server and QuickApps
- enhance UI with log property and improved rendering

## [0.1.77] - 2026-10-22

### Added
- enhance diagnostics endpoint to return detailed CPU, memory, and storage information feat: add tests for diagnostics response shape and HTML entity rendering in logs

## [0.1.76] - 2026-10-22

### Added
- add support for loading .fqa packages and directive injection in CLI
- add QwikChildSensors example and enhance multilevelSensor value handling in UI

## [0.1.75] - 2026-10-21

### Added
- add shared helper function for subprocess handling with Ctrl-C support
- Enhance HC3 API integration and loopback handling
- implement viewer theme configuration and URL parameters for color customization

### Fixed
- enhance QA filtering logic in poll function and update status message

## [0.1.74] - 2026-10-21

### Added
- add detach button for filtered QA view and enhance poll status message

### Changed
- test: add tests for setup tool to verify vendor file refresh behavior

### Fixed
- correct wording in help message for setup tool
- correct formatting comments in prettyprint.lua for escape sequences

## [0.1.73] - 2026-10-21

### Added
- enhance WebSocketClientTls to support certificate verification and update documentation

## [0.1.72] - 2026-10-20

### Added
- update qwikchild documentation and add self-testing example for child device management

### Fixed
- remove unnecessary debug prints and ensure proper exit on failures in QwikChildTest

## [0.1.71] - 2026-10-20

### Fixed
- implement abort_http_response to force-close HTTP responses and prevent blocking on live streams

## [0.1.70] - 2026-10-20

### Added
- enhance documentation and checks for plua migration, including warnings for plua-style directives and updates to run-for behavior

### Changed
- update AGENTS.md for clarity and additional directives

### Fixed
- reduce sleep duration in HTTP handler and set server threads to daemon

## [0.1.69] - 2026-10-20

### Added
- update migration documentation from plua to flua and enhance verification steps for .fqa packages

## [0.1.68] - 2026-10-20

### Added
- add Flua_round logo image to setup templates
- initialize quickApp reference in QuickApp constructor

## [0.1.67] - 2026-10-19

### Added
- implement SSE support for HTTP client and update documentation
- enhance flua philosophy section with agent-friendly features
- add Flua logo image to setup templates
- add Flua logo to README and include image file
- enhance caching strategy for lupa wheel in CI workflow

### Changed
- Add logo image to README fix

## [0.1.66] - 2026-10-19

### Added
- enable scene execution in flua with new syntax and triggers

## [0.1.65] - 2026-10-19

### Added
- enhance device filtering to handle names with '&' and add corresponding tests

## [0.1.64] - 2026-10-19

### Added
- enhance device filtering and add urlencode function with tests
- add SolarEdge Modbus demo and mock server for Fibaro HC3

## [0.1.63] - 2026-10-19

### Added
- implement byte-safe payload transport and enhance TCP connection handling

### Changed
- test: improve signal handling in CI for clean exits under load

## [0.1.62] - 2026-10-19

### Changed
- test: improve reliability of HTTP server exit test under CI load

## [0.1.61] - 2026-10-19

### Added
- ensure atomic handoff for API result processing to prevent premature exit

## [0.1.60] - 2026-10-19

### Added
- enhance documentation for HC3 QuickApp package format and Lua scenes; add notifications guide

## [0.1.59] - 2026-10-19

### Added
- update net.HTTPClient to support constructor timeout and enhance usage documentation
- add third-party notices and update license files in pyproject.toml

## [0.1.58] - 2026-10-19

### Added
- add startup patterns and fixed-rate loop examples to SKILL.md
- enhance debugger performance and improve skill accuracy; add example for drift

## [0.1.57] - 2026-10-19

### Changed
- Debugger overhaul: the mobdebug line hook installs only while stepping
  or when breakpoints exist — a plain attached run (VS Code F5/^F5 without
  breakpoints) runs at full speed instead of ~100x slower on hot loops.
  Closed IDE connections detach cleanly (no more "Unexpected socket error:
  nil"), and a `-v` run logs flua's argv + MOBDEBUG_PORT for diagnosing
  host launches.
- Skill corrections: hc3-rest-api endpoints verified against the official
  spec (bogus endpoints removed, alarm partition paths fixed, counts
  reconciled), hc3-write-safety rewritten around the documented
  non-restarting updateProperty channel and device-PUT restart semantics,
  flua-troubleshooting updated, obsolete hc3-vfs skill removed.

### Added
- examples/drift.lua — setInterval drift and work-timing demo.

## [0.1.56] - 2026-10-18

### Added
- add POST /devices endpoint to create base devices from type skeleton
- add caching and building for lupa wheel in CI for Python 3.15

## [0.1.55] - 2026-10-18

### Added
- enhance device property management with new PUT endpoint and update documentation
- add CRUD operations for custom events and update API documentation

## [0.1.54] - 2026-10-18

### Changed
- update CI workflows to use ubuntu-24.04 and enhance Python version support

## [0.1.53] - 2026-10-18

### Added
- implement layer 1 device emulation for seeded physical devices with canonical light actions

## [0.1.52] - 2026-10-18

### Added
- enhance simulated controller settings and endpoints, add PUT support for /home, /settings/info, and /weather

## [0.1.51] - 2026-10-18

### Added
- enhance MQTT error handling and add tests for malformed SUBACK scenarios

## [0.1.50] - 2026-10-18

### Added
- add maxHours parameter to cap virtual time and update related documentation and tests

## [0.1.49] - 2026-10-18

### Added
- enhance error handling and logging in MCP server and tools

## [0.1.48] - 2026-10-18

### Added
- add docs_list and docs_read tools for accessing documentation in MCP server

## [0.1.47] - 2026-10-18

### Added
- add device type catalog tool and enhance error handling for unknown types

## [0.1.46] - 2026-10-18

### Added
- implement concurrency cap for one-shot tools and update documentation
- update README with MCP server details and new tools
- add 'devices' tool to run QA files and return final device list

## [0.1.45] - 2026-10-17

### Added
- implement Streamable HTTP transport for flua-mcp in stateless mode

## [0.1.44] - 2026-10-17

### Added
- implement reusable prompts for debugging and QA templates

### Changed
- Add multi-file QuickApps tutorial and debugging guide

## [0.1.43] - 2026-10-17

### Added
- implement session management and new tools for MCP server

## [0.1.42] - 2026-10-17

### Added
- implement dual-era protocol support for MCP server and update documentation

## [0.1.41] - 2026-10-17

### Added
- implement MCP server with JSON-RPC transport and initial tools

## [0.1.40] - 2026-10-17

### Fixed
- ensure EOF handling reports closed state correctly in tests

## [0.1.39] - 2026-10-17

### Added
- enhance logging capabilities with structured JSON output and add support for Python 3.14
- add support for .fqa files as scripts and enhance logging over REST
- add support for running and checking .fqa packages directly from CLI

### Changed
- Implement HC3 REST API parity for debug messages and system logs
- Implement ADRs for id namespaces, proxy device behavior, and device lifecycle events

### Fixed
- enhance project validation and include checks in the --check command

## [0.1.38] - 2026-10-15

### Fixed
- track in-flight API calls to ensure graceful exit during remote operations

## [0.1.37] - 2026-10-15

### Fixed
- improve outbound queue handling and error management in LuaEngine fix: handle OSError in EchoServer to prevent thread noise during timeout tests

## [0.1.36] - 2026-10-15

### Changed
- Housekeeping

## [0.1.35] - 2026-10-14

### Fixed
- ensure proper closure of HTTPError responses to prevent warnings at GC time

## [0.1.34] - 2026-10-14

### Added
- implement DeviceCreatedEvent and DeviceRemovedEvent handling in API and state management

### Changed
- Add serial execution option for pytest, improve sleep durations, and enhance test stability
- add initial draft for distribution surfaces including package managers and VS Code extension
- add benefit analysis for MCP server and tool schemas in notes-agents.md

### Fixed
- update logging messages and improve event handling in documentation and code

## [0.1.33] - 2026-10-13

### Added
- enhance flua-test library with support for assertions on HC3 and add new documentation for agent features

### Fixed
- update lupa dependency to version 2.8 for improved compatibility with Lua 5.5
- comment out unused variable assignment in potato_client.lua

## [0.1.32] - 2026-10-13

### Added
- add structured logging and UI helpers for QAs
- simplify flua installation instructions for Windows 11 and clarify usage without a virtual environment
- add comprehensive installation guide for flua on Windows 11

## [0.1.31] - 2026-10-12

### Added
- add installation guide for Windows 11 including Python, pip, and VS Code setup
- add installation guide for macOS including Python, pip, and VS Code setup
- enhance Windows compatibility and UTF-8 handling in CLI and logging
- add verification instructions for virtual time in QuickApp development
- add initial documentation for MQTT broker concept to aid testing

### Changed
- remove outdated Windows installation guide
- update viewer path references and remove obsolete index.html

## [0.1.30] - 2026-10-11

### Added
- enhance variable handling in packaging tools and documentation

## [0.1.29] - 2026-10-09

### Changed
- Add source trigger event handling in sourcetrigger.lua

## [0.1.28] - 2026-10-09

### Added
- add custom event handler and update test for custom events in event_tests
- add global variable event handler and update test timing for improved execution flow
- update weather event handling methods to setTemperature, setHumidity, and setWind for consistency
- add bundled library support with $ prefix for event handling and improve QA file management
- add support for _FLUA.postRefreshEvent and qa_mode, enhancing event handling and runtime mode reporting

## [0.1.27] - 2026-10-08

### Added
- enhance QA environment isolation by ensuring each QA's _G is its own globals

## [0.1.26] - 2026-10-08

### Added
- implement --%%include directive for default configuration management and enhance directive handling
- update config pipeline documentation to clarify directive handling and include expansion

### Changed
- remove offline mode directive from .directives file

## [0.1.25] - 2026-10-08

### Added
- implement asynchronous API calls for remote backends, allowing non-blocking QA execution
- enhance MQTT TLS support with SNI configuration and add tests

## [0.1.24] - 2026-10-07

### Added
- implement uploadFile tool for single QA file updates and enhance VS Code integration
- add net.*Server extension for mock server functionality

## [0.1.23] - 2026-10-06

### Added
- enhance Lua Language Server support and improve UI handling for multi-selects

### Fixed
- add comments to examples for clarity and remove unused image files

## [0.1.22] - 2026-10-06

### Fixed
- update ignore directories in .luarc.json for improved diagnostics
- add diagnostic directive to suppress type mismatch warning in deviceController.lua
- add ignore directories to .luarc.json for improved diagnostics

## [0.1.21] - 2026-10-06

### Added
- update LuaLS configuration and add type definitions

## [0.1.20] - 2026-10-05

### Fixed
- initialize FOO variable in files2.lua example for dynamic file addition

## [0.1.19] - 2026-10-05

### Changed
- update usage and installation instructions to clarify viewer handling

## [0.1.18] - 2026-10-05

### Added
- add test for runtime file addition persistence in QuickApp

### Changed
- update default modes and improve documentation for HC3 interactions

### Fixed
- enhance breakpoint assertion messages in debugger tests

## [0.1.17] - 2026-10-05

### Changed
- update GitHub Actions to use latest versions of checkout and setup-python

### Fixed
- disable diagnostic for undefined field in hasInterface method

## [0.1.16] - 2026-10-05

### Added
- add endpoint to get plugin view with live state

## [0.1.15] - 2026-10-05

### Added
- add GitHub Actions workflow for testing and scripts for syncing skills
- add PDF build support for tutorial with mermaid diagrams
- add multi-file QA examples and debugging tutorial
- --%%mode:proxy,noUI leaves the proxy UI untouched

### Changed
- Refactor QuickApp templates and add new device types

### Fixed
- initialize QuickAppChild before defining MyBinarySwitch class

## [0.1.14] - 2026-10-05

### Added
- update useUiView to default to false and enhance documentation for flua devices
- update potato_master to use dynamic IDs and modify useUiView default in proxy.py
- remove EOH markers from example scripts and update documentation
- update SunsetLamp to use variables instead of properties for auto mode
- add section on using directives in QuickApp headers for F5 compatibility
- add UI launch configuration and update documentation for VS Code setup

### Changed
- clarify variable usage in QuickApp tutorial

## [0.1.13] - 2026-10-04

### Added
- enhance flua UI viewer and improve QA exit handling
- add Markdown Preview Mermaid extension recommendation for VS Code
- add tutorial chapters for QuickApps and Sunset Lamp example

### Changed
- improve logging messages in potato client and master scripts

## [0.1.12] - 2026-10-04

### Added
- enhance dynamic QA loading with directive support and improve debug configuration
- add UI+mobdebug launch configuration and update documentation

## [0.1.11] - 2026-10-04

### Added
- implement embedded UI support for device types with default views
- automate changelog generation for new releases

## [0.1.10] - 2026-10-04

### Added

- UI viewer restyled after the HC3 look: light theme with white device
  cards, HC3-style buttons, sliders with a blue fill and round knob,
  toggle switches.
- Selects render as collapsed dropdowns (radio circles / check squares in
  the popup), like the HC3 — with the text as a placeholder.
- Components in one `--%%u` row share the row (buttons side by side).
- Label elements render their HTML (`<table>`, `<font color>`, ...).
- Viewer docs in USAGE.md (starting the `--ui` server, the callUIEvent
  contract, proxy mode for the real HC3 UI).

### Changed

- The viewer only rebuilds a device panel when its rendered state actually
  changes (value/structure fingerprint), and never mid-interaction — polls
  are otherwise a no-op, so open dropdowns stay open.

## [0.1.9] - 2026-10-03

- `net.HTTPClient`: `options.checkCertificate = false` skips HTTPS certificate
  verification (the HC3 option; default still verifies — tested against a
  self-signed local server).
- `net.WebSocketClient:connect(url, headers)` — headers table as the second
  argument (the HC3 contract).
- New HC3 WebSocket binary mode: `sendBinary(data)` sends binary frames;
  `dataReceived(payload, isBinary)` receives them as raw bytes.
- `flua --tool setup [dir]` — scaffolds a QA project for pip users: `.vscode`
  run/debug configs, `extensions.json`, `.luarc.json`, `AGENTS.md`, and the
  `.github` skills/instructions/prompts (templates ship inside the wheel,
  guarded by a sync test against the repo originals).

## [0.1.8] - 2026-10-02

- Binary-safe TCP/UDP payloads: raw bytes (NUL, >=0x80, literal `\x`
  sequences) round-trip the message bridge byte-for-byte in both directions
  (`_FLUA.escapeBytes` + engine-side un-escape; receive returns raw bytes).
- Flua's own log lines get a distinct format: `[date][FLUA   ][tag]: message`
  (restart messages, `--%%warn` api warnings, unknown-device/handler
  warnings) — QA logs keep their `[DEBUG]/[TRACE]/…` columns.

## [0.1.7] - 2026-10-01

- `--%%location:latitude=N,longitude=N` directive pins the sim's location
  (precedence: default < db file < `.flua.lua` < directive < runtime PUT).
- `.flua.lua` can configure the location (`return { location = {latitude=…,
  longitude=…} }`).
- `flua --tool createDB` — builds an offline db from the real HC3 (device 1,
  `/settings/location`, `/settings/info`, `/panels/location`).
- `/panels/location` serves the seeded familyLocations (persisted in the db).

## [0.1.6] - 2026-10-01

- Device 1 — the HC3 itself: always present, with `sunriseHour`/`sunsetHour`
  computed on read from the virtual clock's date and the configured location
  (suncalc ported from the HC3 algorithm, `src/flua/suncalc.py`).
- `GET/PUT /settings/location` and `GET /settings/info`.
- Default room and section 219 (rooms without a section land in 219), a
  default climate zone, and the batch of GET endpoints `dev/apitest.lua`
  exercises (customEvents, home, debugMessages, weather, alarms devices,
  notificationCenter, profiles/{id}, icons, users, energy, panels/*,
  diagnostics, `/proxy` — plus `POST /customEvents` with a body).
- `fibaro.sleep` works at QA top level and in `onInit`: the QA identity is
  registered (a stub in `qaInstances`) before the file executes; `onInit`
  runs synchronously in `__init`, in the HC3 order (before
  `initChildDevices`).
- `internalStorage` variables persist with the QA's state in `--%%db:+`.

## [0.1.5] - 2026-09-30

- `--%%db:file.json` / `--%%db:+file.json` — seed the sim and (with `+`)
  persist emulator state back: offline the whole house, online the emulator's
  own artifacts (QA state + globalVariables), proxy ignores `+`.
- `fibaro.sleep` queues messages during the sleep and delivers them after
  the callback resumes (arrival order); works in onInit.
- HTML subset in log messages rendered to the terminal (bold/italic/
  underline, font colors, tables, lists, `<br/>`; stripped when colors are
  off).
- `__TAG` bound to `<name><id>` before the QA's files execute (no onInit
  required).
- Issue templates and contributor guidelines.

## [0.1.4] - 2026-09-29

- `--examples` / `flua --examples` prints the installed examples directory
  (the wheel ships the examples).

## [0.1.3] - 2026-09-29

- `--tool` commands: `downloadQA` (unpacks a QA into individual `.lua`
  files, regenerating the `--%%` header and `--%%u` rows), `uploadQA`,
  `updateQA` — one module per tool, auto-discovered.
- Script to extract the HC3 REST API reference from the official swagger
  (→ `docs/specs/hc3-api.json`).
- mobdebug diagnostics/cleanups.

## [0.1.2] - 2026-09-28

- **Proxy mode** — `--%%mode:proxy` mirrors a QA onto the HC3 (reuse/deploy
  a `<name>_Proxy` QA), funnels `onAction`/UI events back, syncs properties
  and UI state, children created on the HC3 mirrored in the emulator.
- `--%%u` UI directives (→ `viewLayout`/`uiView`/`uiCallbacks`) and the
  `--ui` HTTP channel + HTML viewer.
- `--%%keep-alive` directive and the online refreshStates poller.
- Global variable create/update/delete endpoints with refreshState events.
- `os.getenv` environment chain: local `.env` → `~/.env` → process env.
- ARCHITECTURE.md; compatibility and opt-in live-HC3 test suites.

## [0.1.1] - 2026-09-13

- Initial release of the versioned package (release script, PyPI metadata).

## [0.1.0] - 2026-09-13

The first release:

- Lua engine skeleton: lupa (bundled Lua) + asyncio pump, virtual clock,
  message-passing bridge.
- QA timers with attribution/tracking; multiple isolated QAs.
- HC3-compatible `json` module; mobdebug debugger integration.
- WebSocket client (RFC 6455, stdlib-only).
- Device property directives (`--%%properties`/`--%%property`) and
  validation; `flua --check` static checks.
- Versioning, licensing (MIT), release script.
