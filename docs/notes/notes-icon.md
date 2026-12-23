# Note: QA icons — retrieval, assignment, state switching, and refreshStates

Status: reference note (2026-12-15) — consolidated from
`docs/forum/35-icons.html`, the icon capabilities entries, the flua source
(`src/flua/devices/__init__.py`, `src/flua/lua/quickapp.lua`,
`src/flua/tools/icons.py`, `src/flua/setup_templates/viewer/index.html`),
and live probes against a 5.22x controller. Treat the HC3 facts as "how it
behaves on 5.22x", not a contract; the flua parts are documented and tested.

## Context and goal

A Swift app (QA icon support + per-state icon status) needs to know, for
both **built-in** and **user-defined** icon sets:

1. how to retrieve the icon library and the image files,
2. how `deviceIcon` is assigned to a device,
3. which state file is shown for a device's current state,
4. the exceptions and gotchas discovered along the way,
5. how a running app keeps the icon current by watching `refreshStates`.

The model in one line: a device has an integer `deviceIcon` property that
points at one **icon set**; the controller then picks the **file within the
set** from the device's current `value`/`state`. Retrieval is two layers —
the *library* (metadata) and the *asset tree* (bytes).

## The two icon roles

- **The library** — `GET /api/icons` returns the icon *sets* the controller
  knows: an `id`, a set name, and the device type the set was built for. No
  pixels here.
- **The assignment** — a device's `deviceIcon` property holds the set's
  **id** (an integer). Setting it is all that "assigning an icon" means; the
  UI/controller derive the artwork from the id + the device type + the
  current state.

There is no per-state *assignment* in the API. The per-state picture is a
consequence of the set's provider family (next section), never something you
store per device.

## Retrieval 1 — the library (`GET /api/icons`)

The answer is shaped by the `X-Fibaro-Version` header:

| Version | Shape | Who uses it |
|---|---|---|
| **v2** (default) | per-type table `{device:[…], room:[…], scene:[…]}`; each `device` entry is `{id, deviceType, iconSetName, fileExtension}` | the web UI; a QA's `api.get("/icons")` |
| **v1** | the full library — `{<iconId>: {name, stateMaps, …}}` | flua's icon tooling and the iconMap merge |

Gotchas, all live-verified:

- **Never combine query params with v2** on `/icons` — the controller hangs.
- A QA's `api.get("/icons")` answers **v2**. To read the v1 library from QA
  code, use a raw `net.HTTPClient` call with the `X-Fibaro-Version: 1` header.
- `?deviceType=<type>` filters to that type's sets (array variant; 404 for a
  type the controller does not know).
- `room` and `scene` entries use **`iconName`** (not `iconSetName`) and carry
  no `deviceType`. Only `device` entries have `iconSetName`.

## The four provider families (which files a set has)

Each device type belongs to one of four providers. The provider decides how
many files a set needs, and therefore which state files exist:

| Family | Files in the set | State files (`<set><state>.<ext>`) |
|---|---|---|
| `single` | 1 — `icon` | `<set>.<ext>` (base only) |
| `binary` | 2 — `icon0`, `icon100` | `<set>0.<ext>`, `<set>100.<ext>` |
| `multilevel` | 11 — `icon0` … `icon100` in tens | `<set>0` … `<set>100` in tens |
| `baseShutter` | 5 — `iconOpening`, `iconOpened`, `iconClosing`, `iconClosed`, `iconUnknown` | named: `Opening`, `Opened`, `Closing`, `Closed`, `Unknown` |

The type→family mapping is the single source of truth in two places that
must agree: `QuickAppBase.deviceIconTypeMapping` / `iconProviders`
(`src/flua/lua/quickapp.lua`) and `USER_ICON_FAMILY` /
`USER_FAMILY_STATES` (`src/flua/devices/__init__.py`):

| Family | Device types |
|---|---|
| `single` | humiditySensor, powerSensor, energyMeter, temperatureSensor, windSensor, multilevelSensor, deviceController, genericDevice, player |
| `binary` | binarySwitch, doorLock, binarySensor, doorSensor, floodSensor, smokeSensor, windowSensor, motionSensor, rainDetector, heatDetector, gasDetector, coDetector, fireDetector |
| `multilevel` | multilevelSwitch, rollerShutter |
| `baseShutter` | baseShutter |

Unknown types fall back to `single`; the family is resolved through the
**type hierarchy** (a concrete product type inherits its base family — see
the exceptions).

## Retrieval 2 — the image files (the asset tree)

The bytes live **outside `/api`** under `/assets`, not in the REST JSON
tree. The controller's plain web server (port 80) serves `/assets`
credential-free; the authenticated REST host serves the same tree. This is
the part nobody documents and the source of most confusion:

| Set | URL |
|---|---|
| Standard device set | `/assets/icon/fibaro/<set>/<set><state>.<ext>` |
| **Custom** device set (`User<id>`) | `/assets/userIcons/devices/User<id>/User<id><state>.png` |
| Standard room icon | `/assets/icon/fibaro/rooms/<set>/<file>` |
| **Custom** room icon | `/assets/userIcons/rooms/<file>` — **flat**, no directory |
| Standard scene icon | `/assets/icon/fibaro/scena/<set>/<file>` |
| **Custom** scene icon | `/assets/userIcons/scenes/<file>` — **flat** |

The state suffixes follow the uniform pattern `("", "0", "10", …, "90",
"100", "255", "Unknown")` — see `_ICON_STATE_SUFFIXES` /
`icon_pattern_files`. The manifest (`devices/icon_manifest.json`) records the
*actual* file names per set; many sets are missing some of these slots.

## Assigning an icon to a device

- The property is **`deviceIcon`** (integer). Assign by
  `self:updateProperty("deviceIcon", id)` in Lua, or
  `PUT /devices/{id}` with `{"properties":{"deviceIcon":id}}`.
- Defaults differ per type and live in `devices/type_schemas.json`
  (`deviceIcon.default`): `binarySwitch` = 301, `rollerShutter` /
  `baseShutter` = 337, `multilevelSwitch` = 582, `temperatureSensor` = 317,
  `binarySensor` = 417, etc. The typed `deviceIcon` default is declared per
  type in the distilled schema, not inherited from a single base.
- flua warns offline when a QA sets a `deviceIcon` id the checked-in catalog
  does not know (`bindings.py`): the flua viewer shows no icon for that id,
  while the real HC3 renders its own. Online, the live library is merged, so
  no warning.

## State switching — which file for the current state

The canonical algorithm is flua's viewer (`viewer/index.html:iconFileFor`),
which mirrors the HC3 UI. Given a set name and its file list:

1. **Named state** (`state` is a non-empty string): try
   `<set><State>.<ext>`, then `<set>-<state>.<ext>`, then
   `<set>_<state>.<ext>` (lowercase) — exact-case first.
2. **Value ladder**: numeric (`value` int/real, numeric string, or boolean
   `false`→0 / `true`→100), clamped to 0–100, mapped to the **nearest**
   numeric suffix present among the set's files (`<set><digits>.<ext>`).
3. **Order**: `baseShutter` is **state-first** (named, then ladder);
   every other family is **value-first** (ladder, then named as a secondary
   signal — a stale `Unknown` must not block the ladder).
4. Fall back to the set's **default file** (base, else `0`, else `50`, else
   the first file) when the state file is not cached/absent.

Practical rules for a Swift implementation:

- Only treat `state` as a signal when it is a **string** — `state` is `bool`
  on binarySwitch/multilevelSwitch, `int` on coDetector, `string` on
  shutters/multimedia (see `notes-device-schemas.md`).
- Binary sets: `value` 0/100. Multilevel: nearest of 0,10,…,100. Shutters:
  `state` in `Opening`/`Opened`/`Closing`/`Closed`/`PartialOpen`/`Unknown`
  (the canonical five are the provider's; `PartialOpen` also occurs — flua's
  icon manager probes it for user sets).

## Built-in vs user-defined sets

- **Built-in** sets are named after their device family (`ButtonSwitchV2`,
  `LightBulbV3`, `PresenceSensorV1`, …), served from the fibaro tree, and
  ship in the checked-in manifest. ~5,300 files / ~30 MB, so flua ships only
  the manifest and downloads the artwork once.
- **User-defined** sets are `User<id>`, one per upload, id assigned at upload
  time. In the v2 library they appear with the **concrete registered type**
  (`com.fibaro.FGWDS221`), not the base type — resolve the family through the
  hierarchy and match candidates with `isTypeOf`, not `==` on `deviceType`.

## Uploading a custom set

`POST /api/icons`, multipart form:
`type=device`, `deviceTemplate=<deviceType>`, one file part per provider file
(`icon0`, `icon100`, …), `Content-Type: image/png`, filename = part name.
Response `201 {"id":1109,"iconSetName":"User1109","fileExtension":"png"}`.

- Images must be reasonably large: 128×128 PNGs are accepted, a 32×32 was
  refused with `INVALID_ICON_SIZE`.
- Room/scene single-icon uploads use `type=room|scene`, exactly one file part
  named `icon`, plus `fileExtension`.
- `DELETE /api/icons?type=device&id=…&name=…&fileExtension=…` removes a set.
- `QuickApp:uploadExternalIconSet(urls, options, success, error)` downloads
  the URLs and uploads them, then sets `deviceIcon` itself. It uses
  `deviceIconTypeMapping[deviceType]` with an **exact** key — a concrete
  product type is unsupported (`Unsupported type`); use the base type or
  `uploadIconFiles(providerContext, …)` with an explicit provider.
- Idempotent install: the controller's library is the state of record. Scan
  `/icons` for `User<id>` entries with the right type, byte-compare their
  `/assets/userIcons/devices/…` state files against your bundled art (the HC3
  serves uploaded bytes verbatim), and only upload on no-match. Remember the
  installed id in **internalStorage**, not a quickAppVariable (variables
  travel with downloads; internalStorage does not). See
  `examples/iconInstall.lua` and `docs/capabilities/entries/icon-install-pattern.md`.

## Exceptions and gotchas (the discovered list)

1. **The fibaro tree lies for custom sets.** For `User<id>`, every name in
   `/assets/icon/fibaro/…` serves the generic grey-box placeholder — *including
   the declared `.png` slot, which returns an SVG body*. Real art is only in
   `/assets/userIcons/devices/User<id>/…`. A naive download of "the icon
   files" gets grey boxes.
2. **Missing names return HTML error pages**, not image 404s, in the
   userIcons tree. Placeholder detection must handle both the
   body/extension mismatch (SVG served as `.png`) and the `<!doctype html>`
   error pages (`_is_placeholder` in `tools/icons.py`).
3. **Binary/multilevel sets have no base file** — `User<id>.png` does not
   exist. Some standard sets ship no base either (e.g. `PresenceSensorV1`
   only has `0`/`100`); the "default" is the off state or the multilevel
   middle.
4. **v1 vs v2** on `/icons`, and **never query params with v2** (hang).
5. **Custom sets register under concrete product types** — family resolution
   must walk the type hierarchy; matching must use `isTypeOf`.
6. **Sibling-extension swap**: the HC3 sometimes declares `.png` but serves an
   SVG body (and vice versa). flua's `icon_file` falls back `png ↔ svg` so a
   set still renders when only the sibling extension cached.
7. **`128×128` minimum in practice** (`INVALID_ICON_SIZE` otherwise).
8. **room/scene ≠ device**: `iconName` field, different (and for custom
   icons *flat*) asset paths, single `icon` file.
9. **State suffixes include `255` and `Unknown`** in the uniform pattern,
   not just 0–100; don't assume a set has all of them — the manifest is the
   truth for standard sets, the provider family for custom sets.
10. **`uploadExternalIconSet` rejects concrete types** (exact key lookup).
11. **No-op updates are silent** — `updateProperty` only emits a
    `DevicePropertyUpdatedEvent` when the value actually changes, and Lua
    `true ~= 1` semantics apply. An app must not rely on an icon event for a
    value it already knows.
12. **`deviceIcon` is an integer**, and flua warns offline for ids outside
    its catalog — a missing icon in the flua viewer is a stale id, not an
    error.

## Swift app: monitoring `refreshStates` for icon status

The HC3's polling change feed is `GET /refreshStates?last=N`. The response
always carries the base fields `{status:"IDLE", last, date, timestamp,
timestampMillis}` and adds `changes` and/or `events` only when something new
has been emitted since `last`. Keep `last` and pass it back as `?last=N`
each poll (long-poll on the real HC3; flua answers immediately and mirrors
the real feed in online/proxy mode).

Two arrays:

- **`events`** — full envelopes. The one that matters is
  `DevicePropertyUpdatedEvent`:
  ```json
  {"type":"DevicePropertyUpdatedEvent","created":…,"createdMillis":…,
   "sourceType":"system","sourceId":0,
   "objects":[{"objectType":"device","objectId":809}],
   "data":{"id":809,"property":"value","newValue":55,"oldValue":0}}
  ```
- **`changes`** — flat `{id, name, newValue, oldValue}` entries, produced by
  raw `PUT /devices/{id}` and by HC3-mirrored changes.

For icon status, subscribe to `events` and key on
`objects[0].objectId` (== `data.id`). Handle by `data.property`:

| `data.property` | What to do |
|---|---|
| `deviceIcon` | the set id changed — re-resolve set name/extension via the library, (re)fetch its state file(s), then re-pick the file for the current `value`/`state` |
| `value` | same set, new state — re-pick the state file via the value ladder |
| `state` | same set, new state — re-pick via the named-state match (shutters) |
| `dead` / `isDead` / `batteryLevel` | device card status, not the icon art |

Also handle the lifecycle events (`DeviceCreatedEvent`,
`DeviceRemovedEvent`) so a QA appearing or disappearing adds/removes the icon
you are tracking — a property event for an unknown device is not an error,
just a device you do not track yet.

Resolve the set name + extension + device type from the library
(`/api/icons`) — the v2 `device` table lists both built-in sets and custom
`User<id>` sets, so id → set-name/extension/type is available from v2
directly (v1 only adds richer per-state `stateMaps`). Derive the file list
from the **provider family** for `User<id>` sets (exactly the family's
states — see the exception list) or from the manifest for built-ins. The
state file URL is then
`/assets/userIcons/devices/User<id>/User<id><state>.png` for custom sets,
`/assets/icon/fibaro/<set>/<set><state>.<ext>` for built-ins.

## flua-specific channels (if the app talks to flua, not the HC3)

flua exposes the same model to a local front end:

- `GET /flua/iconMap` → `{icons: {"<id>": {set, file}}, sets: {"<set>":
  [<file>…]}}` — the `deviceIcon` id → set + default file lookup, with the
  live controller's library merged in when running online. `icons.<id>.file`
  is the default; `sets.<set>` is the full file list for state switching.
- `GET /flua/icons/<set>/<file>` → the image bytes, from the shared cache
  (`~/.flua/icons`, populated once by `flua --tool icons download`) or from a
  QA's local `--%%icons:` folder.
- `GET /flua/devices` → the devices with `properties.deviceIcon/value/state`
  for the initial state; then keep it fresh via `refreshStates`.

Local preview (`--%%icons:path`, synthetic `Local<qaId>` set, the QA's own id
as `deviceIcon`) is for offline development only and never travels into
packed `.fqa` files.

## Reference pointers

- `docs/forum/35-icons.html` — the field notes behind everything above.
- `docs/capabilities/entries/icon-install-pattern.md`,
  `icon-tooling.md`, `icons-x-fibaro-version.md`.
- `src/flua/devices/__init__.py` — `USER_ICON_FAMILY`,
  `USER_FAMILY_STATES`, `type_icon_family`, `icon_file`, `icon_manifest`,
  `icon_pattern_files`, `icon_default_file`.
- `src/flua/lua/quickapp.lua` — `iconProviders`, `deviceIconTypeMapping`,
  `uploadIconFiles`, `externalIconsDownload`, `uploadExternalIconSet`.
- `src/flua/setup_templates/viewer/index.html` — `iconFileFor` /
  `deviceIconImg` (the state-switching algorithm).
- `examples/iconInstall.lua`, `examples/local-icons.lua`.
- `src/flua/tools/icons.py` — cache population, placeholder detection, the
  multipart upload contract.
