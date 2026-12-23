"""uploadQA: package an unpacked QA project (or take a ready .fqa) and
upload it to the HC3.

The target is one of:

- a main file (``main.lua`` or anything) — packaged and uploaded as a NEW
  QuickApp;
- a ready-made ``.fqa`` package — uploaded as a NEW QuickApp (the
  uploadFQA path, package verbatim);
- a downloaded ``<Name>_main_<id>.lua`` — updates THAT QA on the HC3:
  files, name, the standard properties (UI structures, description) and
  interfaces, each only when it changed;
- a QA name — the tool finds ``<sanitized-name>_main_<id>.lua`` in the
  current directory (newest id wins) and updates that QA.
"""

from __future__ import annotations

import argparse
import base64
import json
import re
import urllib.parse
from pathlib import Path
from typing import Any

from ..engine import IDENTITY_PROPERTIES, sanitize_filename
from .common import build_fqa, fqa_files, hc3_engine

NAME = "uploadQA"


def _upload_body(fqa: dict[str, Any], room: int | None = None) -> dict[str, Any]:
    """The POST /quickApp body: the .fqa in the {file: base64} envelope.
    The JSON is raw UTF-8 (ensure_ascii=False) — the HC3 stores the
    bytes it receives, and ASCII-escaped names get re-encoded as
    Latin-1 (mojibake in the UTF-8 UI; plua's raw UTF-8 stores
    correctly)."""
    body: dict[str, Any] = {
        "file": base64.b64encode(
            json.dumps(fqa, ensure_ascii=False).encode("utf-8")  # raw UTF-8 (see _upload_body)
        ).decode("ascii")
    }
    if room is not None:
        body["roomId"] = room
    return body
HELP = (
    "package an unpacked QA project (or take a ready .fqa) and upload it "
    "to the HC3 (new QA, or the id in a downloaded <Name>_main_<id>.lua)"
)

_MAIN_RE = re.compile(r"^(.*)_main_(\d+)\.lua$")

# The standard properties updateQA syncs from the package to the device:
# the UI structures, the description, and the identity properties
# (manufacturer, model, ...). quickAppVariables deliberately stay out — they
# are initializers, the user's runtime values win. The identity properties
# only appear in the package when the project declares them (qa_export), so
# this sync cannot clobber a device's live values with skeleton defaults.
_UPDATE_PROPERTIES = (
    "viewLayout",
    "uiView",
    "uiCallbacks",
    "useUiView",
    "userDescription",
    *IDENTITY_PROPERTIES,
)


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "target",
        help="the QA main file, a ready .fqa (new QA), a downloaded "
        "<Name>_main_<id>.lua (updates that QA), or a QA name whose "
        "project files live in the current directory",
    )
    parser.add_argument(
        "--room", type=int, default=None, metavar="ID", help="place the QA in this room"
    )


def _resolve_target(parser: argparse.ArgumentParser, target: str) -> tuple[str, int | None]:
    """The project main path and the HC3 id to update, if the target names one."""
    path = Path(target)
    if path.is_file():
        match = _MAIN_RE.match(path.name)
        return str(path), int(match.group(2)) if match else None
    # not a file: a QA name — find its downloaded project in the cwd
    prefix = sanitize_filename(target) + "_"
    mains = sorted(Path.cwd().glob(re.escape(prefix) + "main_*.lua"))
    if not mains:
        parser.error(
            f"no project found for QA {target!r} — expected "
            f"{prefix}main_<id>.lua in the current directory"
        )
    main = mains[-1]  # several downloads: the newest id wins
    match = _MAIN_RE.match(main.name)
    return str(main), int(match.group(2)) if match else None


def _same(a: Any, b: Any) -> bool:
    return json.dumps(a, sort_keys=True, default=str) == json.dumps(b, sort_keys=True, default=str)


def _sync_files(
    engine: Any, parser: argparse.ArgumentParser, qa_id: int, files: list[dict[str, Any]]
) -> None:
    """Update a QA's file set on the HC3 with a per-file diff.

    The bulk ``PUT /quickApp/{id}/files`` only rewrites files that already
    exist — on the real HC3 it answers HTTP 500 when the array adds or drops
    a name (adding a ``--%%file`` is the common trigger). So a structural
    change needs the per-file verbs instead: ``POST /quickApp/{id}/files``
    creates a new file, ``DELETE /quickApp/{id}/files/{name}`` removes a
    dropped one, and the bulk ``PUT`` then carries only the *changed*
    existing files — the same recipe plua's ``updateQA`` and the community
    "HC3 Studio" tool use.
    """
    existing, status = engine.api.dispatch_hc3("GET", f"/quickApp/{qa_id}/files")
    if status != 200 or not isinstance(existing, list):
        parser.error(f"cannot read QA {qa_id} files (HTTP {status})")
    old = {
        str(f.get("name")): f for f in existing if isinstance(f, dict) and f.get("name")
    }
    wanted = {str(f["name"]): f for f in files}

    # files no longer in the package are deleted first
    for name in list(old):
        if name in wanted:
            continue
        quoted = urllib.parse.quote(name, safe="")
        _data, status = engine.api.dispatch_hc3(
            "DELETE", f"/quickApp/{qa_id}/files/{quoted}"
        )
        if status not in (200, 204):
            parser.error(f"cannot delete QA {qa_id} file {name} (HTTP {status})")

    # files the controller does not have yet are created
    for name, entry in wanted.items():
        if name in old:
            continue
        _data, status = engine.api.dispatch_hc3(
            "POST",
            f"/quickApp/{qa_id}/files",
            {
                "name": entry["name"],
                "type": entry["type"],
                "isMain": False,  # a new file is never the main file
                "isOpen": False,
                "content": entry["content"],
            },
        )
        if status not in (200, 204):
            parser.error(f"cannot create QA {qa_id} file {name} (HTTP {status})")

    # existing files are updated only when their content changed
    changed: list[dict[str, Any]] = []
    for name, entry in wanted.items():
        if name not in old:
            continue
        quoted = urllib.parse.quote(name, safe="")
        current, status = engine.api.dispatch_hc3(
            "GET", f"/quickApp/{qa_id}/files/{quoted}"
        )
        if status != 200 or not isinstance(current, dict):
            parser.error(f"cannot read QA {qa_id} file {name} (HTTP {status})")
        if str(current.get("content") or "") != str(entry.get("content") or ""):
            changed.append(
                {
                    "name": entry["name"],
                    "type": entry["type"],
                    "isMain": entry["isMain"],
                    "isOpen": False,
                    "content": entry["content"],
                }
            )
    if changed:
        _data, status = engine.api.dispatch_hc3("PUT", f"/quickApp/{qa_id}/files", changed)
        if status not in (200, 204):
            parser.error(f"cannot update QA {qa_id} files (HTTP {status})")


def _update_existing(
    engine: Any, parser: argparse.ArgumentParser, qa_id: int, fqa: dict[str, Any]
) -> int:
    """Sync an existing QA to the package: files, name, the standard
    properties (UI structures, description), and interfaces — each only when
    it actually changed. The device type cannot change on the HC3."""
    device, status = engine.api.dispatch_hc3("GET", f"/devices/{qa_id}")
    if status != 200 or not isinstance(device, dict):
        parser.error(f"cannot read QA {qa_id} (HTTP {status})")
    if device.get("type") != fqa.get("type"):
        parser.error(
            f"cannot change the device type ({device.get('type')} -> "
            f"{fqa.get('type')}) — upload as a new QA instead"
        )
    updated: list[str] = []
    files = fqa_files(fqa)
    _sync_files(engine, parser, qa_id, files)
    if fqa.get("name") and device.get("name") != fqa["name"]:
        _data, status = engine.api.dispatch_hc3(
            "PUT", f"/devices/{qa_id}", {"name": fqa["name"]}
        )
        if status not in (200, 204):
            parser.error(f"cannot rename QA {qa_id} (HTTP {status})")
        updated.append("name")
    initial = fqa.get("initialProperties") or {}
    current = device.get("properties") or {}
    for key in _UPDATE_PROPERTIES:
        if key in initial and not _same(current.get(key), initial[key]):
            _data, status = engine.api.dispatch_hc3(
                "POST",
                "/plugins/updateProperty",
                {"deviceId": qa_id, "propertyName": key, "value": initial[key]},
            )
            if status not in (200, 204):
                parser.error(f"cannot update QA {qa_id} property {key} (HTTP {status})")
            updated.append(key)
    # A classic package carries viewLayout but no uiView (qa_export strips the
    # v2 view to match the HC3's legacy export). A device can still hold a
    # stale uiView from an earlier v2 life — and the HC3 app prefers a
    # non-empty uiView over viewLayout, so the old elements stay visible even
    # after viewLayout was updated. Clear the stale view explicitly.
    if "uiView" not in initial and current.get("uiView"):
        _data, status = engine.api.dispatch_hc3(
            "POST",
            "/plugins/updateProperty",
            {"deviceId": qa_id, "propertyName": "uiView", "value": []},
        )
        if status not in (200, 204):
            parser.error(f"cannot clear QA {qa_id} uiView (HTTP {status})")
        updated.append("uiView")
    wanted = set(fqa.get("initialInterfaces") or [])
    have = set(device.get("interfaces") or [])
    # the "quickApp" marker is part of every QA device but never travels in a
    # package (qa_export strips it). Add it to the wanted set so the diff does
    # not try to DELETE it — removing the marker 403s on the real HC3 (plua's
    # updateQAparts guards the same way).
    wanted.add("quickApp")
    if wanted != have:
        for action, interfaces in (("add", wanted - have), ("delete", have - wanted)):
            if interfaces:
                _data, status = engine.api.dispatch_hc3(
                    "POST",
                    "/plugins/interfaces",
                    {"deviceId": qa_id, "action": action, "interfaces": sorted(interfaces)},
                )
                if status not in (200, 204):
                    parser.error(f"cannot update QA {qa_id} interfaces (HTTP {status})")
        updated.append("interfaces")
    detail = f", {', '.join(updated)}" if updated else ""
    print(f"updated QA {qa_id} from {fqa['name']} ({len(files)} files{detail})")
    return 0


def run(parser: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    if Path(args.target).suffix.lower() == ".fqa":
        # a ready package: the uploadFQA path, package verbatim. One tool
        # for both file kinds, so the VS Code menu needs a single entry.
        from . import upload_fqa

        return upload_fqa.run(
            parser, argparse.Namespace(package=args.target, room=args.room)
        )
    engine = hc3_engine(parser)
    main_path, qa_id = _resolve_target(parser, args.target)
    try:
        fqa, _ = build_fqa(main_path)
    except (FileNotFoundError, ValueError) as exc:
        parser.error(str(exc))
    if qa_id is not None:
        # the target names an existing QA: sync files, name, properties, UI
        return _update_existing(engine, parser, qa_id, fqa)
    if engine.hc3 is not None:
        # the web-import path preserves the package verbatim (custom UI
        # handler names included); the JSON POST /quickApp re-derives
        # uiCallbacks with generated defaults (live-verified 5.22x)
        filename = f"{sanitize_filename(str(fqa.get('name') or 'QuickApp'))}.fqa"
        fields = [] if args.room is None else [("roomId", str(args.room))]
        device, status = engine.hc3.multipart(
            "POST",
            "/quickApp/import",
            fields=fields,
            files=[("file", filename, json.dumps(fqa, ensure_ascii=False))],
        )
    else:
        body = _upload_body(fqa, args.room)
        device, status = engine.api.dispatch_hc3("POST", "/quickApp", body)
    if status not in (200, 201) or not isinstance(device, dict):
        parser.error(f"cannot upload QA to the HC3 (HTTP {status})")
    print(f"uploaded {fqa['name']} — HC3 device id {device.get('id')}")
    return 0
