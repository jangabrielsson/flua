"""The --tool registry: one module per tool, discovered automatically.

Adding a tool means adding a module to flua/tools/ exporting NAME, HELP,
add_arguments() and run() — no other file changes.
"""

import argparse
import base64
import json
import logging
import os
import re
import shutil
import struct
import subprocess
import sys
import threading
import urllib.request
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

pytest.importorskip("lupa")

from flua import __version__, tools  # noqa: E402


def test_registry_discovers_all_tools() -> None:
    assert tools.tool_names() == [
        "api",
        "build",
        "caps",
        "catalog",
        "createDB",
        "downloadFQA",
        "downloadQA",
        "feedback",
        "house",
        "hub",
        "hubList",
        "icons",
        "inspectFQA",
        "installHelper",
        "log",
        "luacheck",
        "migrate",
        "newQA",
        "pack",
        "parityCapture",
        "parityCleanup",
        "qaStatus",
        "setup",
        "state",
        "term",
        "test",
        "typeinfo",
        "ui",
        "uibuilder",
        "unpack",
        "updateQA",
        "uploadFQA",
        "uploadFile",
        "uploadQA",
        "ws",
    ]
    for name in tools.tool_names():
        module = tools._TOOLS[name]
        assert module.NAME == name
        assert module.HELP
        assert callable(module.add_arguments)
        assert callable(module.run)


def test_unknown_tool_reports_and_exits_2(capsys) -> None:
    assert tools.run_tool("bogus", []) == 2
    err = capsys.readouterr().err
    assert "unknown tool 'bogus'" in err
    assert "downloadQA" in err  # the usage hint lists the known tools


def test_tool_listing(capsys) -> None:
    # "help", a bare name, and the flag spellings all list the installed tools
    for name in ("", "help", "list", "-h", "--help"):
        assert tools.run_tool(name, []) == 0
        out = capsys.readouterr().out
        for tool in tools.tool_names():
            assert tool in out
        assert "flua --tool <name> --help" in out


def test_tool_ui_as_lua_prints_paste_ready_literal(tmp_path, capsys) -> None:
    # --tool ui --as-lua: the compiled UI as paste-ready Lua locals — the
    # createChildDevice workflow (child devices are the one HC3 place the
    # editor never rewrites, so v2 elements are safe there). The printed
    # uiView is exactly the compiler's output and evaluates as Lua.
    script = tmp_path / "tabs.lua"
    script.write_text(
        "--%%useUiView:true\n"
        "--%%u:{tabView=\"mainTabs\",activeTab=\"a\",tabs={"
        "{name=\"a\",text=\"A\",components={{{label=\"lbl\",text=\"Hi\"}}}}"
        "}}\n"
        "--%%u:{image=\"img\",url=\"https://x/y.png\"}\n"
        "--%%u:{collapsible=\"c\",text=\"More\",components={{{button=\"b\",text=\"Go\",onReleased=\"go\"}}}}\n"
    )
    assert tools.run_tool("ui", [str(script), "--as-lua"]) == 0
    out = capsys.readouterr().out
    assert "local uiView = {" in out
    assert "local viewLayout = {['$jason']" in out  # $jason quoted: valid Lua key
    assert "local uiCallbacks = {" in out
    assert "type='tabView'" in out and "type='image'" in out and "type='collapsible'" in out
    # a blank line separates the locals: select one table at a time
    lines = out.splitlines()
    assert lines[1].startswith("local uiView")
    assert lines[2] == ""
    assert lines[3].startswith("local viewLayout")
    assert lines[4] == ""
    assert lines[5].startswith("local uiCallbacks")
    # the printed literal IS the compiler's output (single source of truth)
    from flua.config import parse_annotations
    from flua.ui import compile_ui, lua_literal

    rows = parse_annotations(script.read_text())["u"]
    ui = compile_ui(rows, 5000)
    assert f"local uiView = {lua_literal(ui['uiView'])}" in out
    # the WHOLE block evaluates as Lua: one row per directive, tabView
    # first, and the quoted $jason key reaches its body
    from lupa import LuaRuntime

    lua = LuaRuntime()
    result = lua.execute(
        out
        + "\nreturn #uiView, uiView[1].components[1].type, "
        + "viewLayout['$jason'].body ~= nil, type(uiCallbacks)"
    )
    assert result == (3, "tabView", True, "table")
    # the printed uiView is exactly what the .fqa ships (no stock/embedded
    # elements — those are type-level, the HC3 app adds them itself)
    from flua.tools.common import build_fqa

    fqa, _ = build_fqa(str(script))
    assert f"local uiView = {lua_literal(fqa['initialProperties']['uiView'])}" in out


def test_tool_ui_as_lua_child_bindings(capsys) -> None:
    # --as-lua --child: the HC3 delivers child UI events as device actions
    # whose actionName IS the QA method (children have no uiCallbacks). The
    # UIAction wrapper is replaced; value events carry $event.value; button
    # events carry no args; --child without --as-lua is an error.
    import tempfile

    from flua.ui import child_bindings

    with tempfile.TemporaryDirectory() as d:
        script = Path(d) / "child.lua"
        script.write_text(
            "--%%u:{button=\"onBtn\",text=\"On\",onReleased=\"turnOn\"}\n"
            "--%%u:{slider=\"dim\",text=\"Dim\",min=\"0\",max=\"100\",value=\"50\",onChanged=\"dim\"}\n"
        )
        assert tools.run_tool("ui", [str(script), "--as-lua", "--child"]) == 0
        out = capsys.readouterr().out
        # argless bindings emit the marked empty array: a plain {} encodes as
        # an object and the HC3 app silently drops the action (live-verified)
        assert "actionName='turnOn',args=json.array()" in out
        assert "actionName='dim',args={'$event.value'}" in out
        assert "local viewLayout" not in out and "local uiCallbacks" not in out
        assert "UIAction" not in out
        # the pure transform: bindings rewritten, no UIAction left
        from flua.config import parse_annotations
        from flua.ui import compile_ui

        rows = parse_annotations(script.read_text())["u"]
        ui = compile_ui(rows, 5000)
        child_view = child_bindings(ui["uiView"], ui["uiCallbacks"])
        btn = child_view[0]["components"][0]
        assert btn["eventBinding"]["onReleased"][0]["params"]["actionName"] == "turnOn"
        assert btn["eventBinding"]["onReleased"][0]["params"]["args"] == []
        sld = child_view[1]["components"][0]
        assert sld["eventBinding"]["onChanged"][0]["params"]["args"] == ["$event.value"]
        # the original compiled uiView is untouched (the transform copies)
        assert ui["uiView"][0]["components"][0]["eventBinding"]["onReleased"][0]["params"][
            "actionName"
        ] == "UIAction"
    # --child without --as-lua is refused
    with pytest.raises(SystemExit) as exc_info:
        tools.run_tool("ui", [str(script), "--child"])
    assert exc_info.value.code == 2
    assert "--child requires --as-lua" in capsys.readouterr().err


def test_tool_ui_as_lua_strips_stock_elements_from_device_dump() -> None:
    # --as-lua --device: the HC3 materializes its stock (embedded) UI into
    # the device's stored view — '__'-prefixed ids. The paste-ready dump
    # strips them (the app re-adds them), matching the package's contents.
    from flua.tools.ui import _device_ui_for_lua

    props = {
        "uiView": [
            {
                "type": "horizontal",
                "components": [
                    {"type": "button", "name": "__turnOn", "text": "On"},
                    {"type": "button", "name": "myBtn", "text": "Mine"},
                ],
            },
            {
                "type": "horizontal",
                "components": [{"type": "button", "name": "__turnOff", "text": "Off"}],
            },
        ],
        "viewLayout": {
            "$jason": {
                "body": {
                    "sections": {
                        "items": [
                            {
                                "type": "vertical",
                                "components": [
                                    {"type": "button", "name": "__on", "text": "On"},
                                    {"type": "space"},
                                ],
                            },
                            {
                                "type": "vertical",
                                "components": [
                                    {"type": "button", "name": "mine", "text": "Mine"},
                                    {"type": "space"},
                                ],
                            },
                        ]
                    }
                }
            }
        },
        "uiCallbacks": [
            {"name": "__on", "eventType": "onReleased", "callback": ""},
            {"name": "mine", "eventType": "onReleased", "callback": "doMine"},
        ],
    }
    layout, ui_view, callbacks = _device_ui_for_lua(props)
    assert [c["name"] for row in ui_view for c in row["components"]] == ["myBtn"]
    items = layout["$jason"]["body"]["sections"]["items"]
    assert len(items) == 1  # the stock-only row dropped
    assert items[0]["components"][0]["name"] == "mine"
    assert [c["name"] for c in callbacks] == ["mine"]


class _MockHc3(BaseHTTPRequestHandler):
    """Serves the endpoints createDB/uploadFQA/downloadFQA/updateQA read."""

    fqas: dict[int, dict] = {}  # id -> fqa, for the upload/download roundtrip
    devices: dict[int, dict] = {}  # id -> device, for updateQA
    files: dict[int, list] = {}  # qa_id -> [{name, type, isMain, isOpen, content}]
    requests: list[tuple[str, str, object]] = []  # (method, path, body)
    next_id: int = 100
    reject_export_post: bool = False  # firmware that 400s POST /quickApp/{id}/export
    debug_msgs: list[dict] = []  # /debugMessages buffer (cursor + tag filter)

    def _read_body(self):
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length).decode("utf-8")
        return json.loads(raw) if raw else None

    def _send(self, data, status: int = 200) -> None:
        payload = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/api/settings/location":
            self._send({"latitude": 57.7, "longitude": 11.97})
        elif path == "/api/settings/info":
            self._send({"hcName": "my-hc3", "serialNumber": "HC3-1"})
        elif path == "/api/devices/1":
            self._send(
                {
                    "id": 1,
                    "name": "my-hc3",
                    "type": "com.fibaro.zwavePrimaryController",
                    "properties": {"sunriseHour": "06:00", "sunsetHour": "21:30"},
                }
            )
        elif path == "/api/devices":
            self._send(
                [
                    {
                        "id": 1,
                        "name": "my-hc3",
                        "type": "com.fibaro.zwavePrimaryController",
                        "interfaces": ["zwave"],
                        "properties": {"sunriseHour": "06:00", "sunsetHour": "21:30"},
                    },
                    {
                        "id": 2,
                        "name": "Lamp",
                        "type": "com.fibaro.binarySwitch",
                        "interfaces": ["light"],
                        "roomID": 1,
                    },
                    {
                        "id": 3,
                        "name": "MyQA",
                        "type": "com.fibaro.binarySwitch",
                        "interfaces": ["quickApp", "light"],
                    },
                ]
            )
        elif path == "/api/rooms":
            self._send([{"id": 1, "name": "Living", "sectionID": 219}])
        elif path == "/api/sections":
            self._send([{"id": 219, "name": "Default"}])
        elif path == "/api/globalVariables":
            self._send([{"name": "nightMode", "value": "false", "modified": 1700000000}])
        elif path == "/api/scenes":
            self._send([{"id": 5, "name": "Movie", "running": False}])
        elif path == "/api/alarms/v1/partitions":
            self._send([{"id": 1, "name": "Home", "armed": False}])
        elif path == "/api/profiles":
            self._send({"profiles": [{"id": 1, "name": "Admin"}], "activeProfile": 1})
        elif path == "/api/debugMessages":
            query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            tag = query.get("filter", [""])[0]
            offset = int(query.get("offset", ["-1"])[0])
            out = [m for m in type(self).debug_msgs if not tag or m["tag"] == tag]
            out.sort(key=lambda m: m["id"], reverse=True)  # newest first
            if offset >= 0:
                out = out[:offset]
            self._send({"nextLast": 0, "messages": out})
        elif path == "/api/panels/location":
            self._send([{"id": 1, "name": "Home", "latitude": 57.7, "longitude": 11.97}])
        elif path.startswith("/api/devices/") and len(path.split("/")) == 4:
            device = type(self).devices.get(int(path.split("/")[3]))
            self._send(device if device is not None else {}, 200 if device else 404)
        elif path.startswith("/api/quickApp/export/"):
            qa_id = int(path.split("/")[-1])
            fqa = self.fqas.get(qa_id)
            if fqa is None:
                self._send({}, 404)
            else:
                self._send(fqa)
        elif path.startswith("/api/quickApp/") and "/files" in path:
            # /api/quickApp/{id}/files (list) and .../files/{name} (detail)
            parts = path.split("/")
            try:
                qa_id = int(parts[3])
            except (IndexError, ValueError):
                self._send({}, 400)
                return
            entries = type(self).files.get(qa_id, [])
            if len(parts) == 5 and parts[4] == "files":
                self._send([
                    {
                        "name": f["name"],
                        "type": f["type"],
                        "isMain": f["isMain"],
                        "isOpen": f["isOpen"],
                    }
                    for f in entries
                ])
            elif len(parts) == 6 and parts[4] == "files":
                name = urllib.parse.unquote(parts[5])
                entry = next((f for f in entries if f["name"] == name), None)
                self._send(entry if entry is not None else {}, 200 if entry else 404)
            else:
                self._send({}, 404)
        else:
            self._send({}, 404)

    def do_PUT(self):
        path = self.path.split("?")[0]
        body = self._read_body()
        type(self).requests.append(("PUT", path, body))
        if path.startswith("/api/devices/") and len(path.split("/")) == 4:
            device = type(self).devices.get(int(path.split("/")[3]))
            if device is None:
                self._send({}, 404)
                return
            if isinstance(body, dict) and "name" in body:
                device["name"] = body["name"]
            self._send(None, 204)
        elif path.startswith("/api/quickApp/") and path.endswith("/files"):
            qa_id = int(path.split("/")[3])
            if isinstance(body, list):
                entries = type(self).files.setdefault(qa_id, [])
                by_name = {f["name"]: f for f in entries}
                for f in body:
                    if isinstance(f, dict) and f.get("name"):
                        if f["name"] in by_name:
                            by_name[f["name"]].update(f)
                        else:
                            entries.append(dict(f))
            self._send(None, 204)
        else:
            self._send({}, 404)

    def do_DELETE(self):
        path = self.path.split("?")[0]
        type(self).requests.append(("DELETE", path, None))
        if path.startswith("/api/quickApp/") and "/files/" in path:
            qa_id = int(path.split("/")[3])
            name = urllib.parse.unquote(path.split("/")[-1])
            type(self).files[qa_id] = [
                f for f in type(self).files.get(qa_id, []) if f["name"] != name
            ]
            self._send(None, 204)
        else:
            self._send({}, 404)

    def do_POST(self):
        path = self.path.split("?")[0]
        if path == "/api/quickApp":
            # the flua client unwraps its own base64 envelope and sends the
            # raw .fqa JSON body (the real HC3 contract)
            length = int(self.headers.get("Content-Length", 0))
            raw = self.rfile.read(length).decode("utf-8")
            try:
                fqa = json.loads(raw)
            except Exception:
                self._send({}, 400)
                return
            self.fqas[self.next_id] = fqa
            self._send({"id": self.next_id, "name": fqa["name"]})
            self.next_id += 1
        elif path == "/api/quickApp/import":
            # the web UI's wire format: multipart/form-data with file + roomId
            ctype = self.headers.get("Content-Type", "")
            match = re.search(r"boundary=(.+)$", ctype)
            length = int(self.headers.get("Content-Length", 0))
            raw = self.rfile.read(length)
            if not match:
                self._send({}, 400)
                return
            boundary = match.group(1).strip().encode()
            fields: dict[str, str] = {}
            filenames: dict[str, str] = {}
            for part in raw.split(b"--" + boundary):
                part = part.strip(b"\r\n")
                if not part or part == b"--":
                    continue
                head, _, content = part.partition(b"\r\n\r\n")
                name = re.search(rb'name="([^"]+)"', head)
                if name:
                    fields[name.group(1).decode()] = content.decode("utf-8")
                    file_name = re.search(rb'filename="([^"]*)"', head)
                    if file_name:
                        filenames[name.group(1).decode()] = file_name.group(1).decode()
            try:
                fqa = json.loads(fields.get("file", ""))
            except Exception:
                self._send({}, 400)
                return
            self.fqas[self.next_id] = fqa
            type(self).requests.append(
                (
                    "POST",
                    path,
                    {
                        "file": fqa,
                        "roomId": fields.get("roomId"),
                        "filename": filenames.get("file"),
                    },
                )
            )
            self._send({"id": self.next_id, "name": fqa["name"]}, 201)
            self.next_id += 1
        elif path.startswith("/api/quickApp/") and path.endswith("/files"):
            # create a single QA file (the per-file diff's POST verb)
            qa_id = int(path.split("/")[3])
            length = int(self.headers.get("Content-Length", 0))
            raw = self.rfile.read(length).decode("utf-8")
            try:
                body = json.loads(raw)
            except Exception:
                body = {}
            type(self).requests.append(("POST", path, body))
            if isinstance(body, dict) and body.get("name"):
                type(self).files.setdefault(qa_id, []).append(
                    {
                        "name": body["name"],
                        "type": body.get("type") or "lua",
                        "isMain": bool(body.get("isMain")),
                        "isOpen": bool(body.get("isOpen")),
                        "content": body.get("content") or "",
                    }
                )
                self._send(None, 200)
            else:
                self._send({}, 400)
        elif path.startswith("/api/quickApp/export/"):
            # downloadQA's export-by-id endpoint
            qa_id = int(path.split("/")[-1])
            fqa = self.fqas.get(qa_id)
            if fqa is None:
                self._send({}, 404)
            else:
                self._send(fqa)
        elif path.startswith("/api/quickApp/") and path.endswith("/export"):
            # the real HC3 400s a BODYLESS export POST (live-verified) —
            # pin that contract; reject_export_post fakes the firmware that
            # rejects the POST altogether (the tool falls back to the GET)
            length = int(self.headers.get("Content-Length", 0))
            raw = self.rfile.read(length) if length else b""
            if type(self).reject_export_post or not raw:
                self._send({}, 400)
                return
            qa_id = int(path.split("/")[3])
            fqa = self.fqas.get(qa_id)
            if fqa is None:
                self._send({}, 404)
            else:
                self._send(fqa)
        elif path == "/api/plugins/updateProperty":
            body = self._read_body()
            type(self).requests.append(("POST", path, body))
            device = type(self).devices.get((body or {}).get("deviceId"))
            if device is not None and isinstance(body, dict):
                device.setdefault("properties", {})[body["propertyName"]] = body["value"]
            self._send(None, 204)
        elif path == "/api/plugins/interfaces":
            body = self._read_body()
            type(self).requests.append(("POST", path, body))
            device = type(self).devices.get((body or {}).get("deviceId"))
            if device is not None and isinstance(body, dict):
                interfaces = set(device.setdefault("interfaces", []))
                if body["action"] == "add":
                    interfaces.update(body["interfaces"])
                else:
                    interfaces.difference_update(body["interfaces"])
                device["interfaces"] = sorted(interfaces)
            self._send(None, 204)
        else:
            self._send({}, 404)

    def log_message(self, *args) -> None:
        pass


def _mock_hc3(tmp_path, monkeypatch) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _MockHc3)
    threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    ).start()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HC3_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("HC3_USER", "admin")
    monkeypatch.setenv("HC3_PASSWORD", "secret")
    monkeypatch.chdir(tmp_path)
    return server


def test_download_qa_writes_file_metadata(tmp_path, monkeypatch, capsys) -> None:
    # downloadQA stamps every unpacked file with --%%deviceId/--%%qaFile:
    # the main file in its generated header, extras as header lines — the
    # metadata --tool uploadFile reads for single-file updates
    _MockHc3.fqas = {
        100: {
            "name": "MyQA",
            "type": "com.fibaro.binarySwitch",
            "apiVersion": "1.3",
            "initialProperties": {"quickAppVariables": [], "useUiView": False},
            "initialInterfaces": [],
            "files": [
                {
                    "name": "main",
                    "isMain": True,
                    "isOpen": False,
                    "content": "function QuickApp:onInit() end\n",
                },
                {
                    "name": "lib",
                    "isMain": False,
                    "isOpen": False,
                    "content": "function helper() return 1 end\n",
                },
            ],
        }
    }
    server = _mock_hc3(tmp_path, monkeypatch)
    try:
        module = tools._TOOLS["downloadQA"]
        parser = argparse.ArgumentParser()
        module.add_arguments(parser)
        assert module.run(parser, parser.parse_args(["100"])) == 0
        capsys.readouterr()
        # the default target directory is the QA's name
        project = tmp_path / "MyQA"
        main = (project / "MyQA_main_100.lua").read_text()
        assert "--%%deviceId:100" in main
        assert "--%%qaFile:main" in main
        assert "--%%flua-envelope:true" in main
        lib = (project / "MyQA_lib_100.lua").read_text()
        # extras carry the marker first, then the metadata qa_export strips back off
        assert lib.startswith(
            "--%%flua-envelope:true\n--%%deviceId:100\n--%%qaFile:lib\n"
        )
        assert "function helper() return 1 end" in lib
    finally:
        server.shutdown()
        server.server_close()


def test_upload_file_pushes_single_file(tmp_path, monkeypatch, capsys) -> None:
    # the VS Code task flow: edit one downloaded file, push just that file —
    # the directives say which QA and which QA file name; isMain comes from
    # the name, and a name mismatch on the HC3 warns (stale copy) but uploads
    _MockHc3.requests = []
    _MockHc3.devices = {
        100: {"id": 100, "name": "MyQA", "type": "com.fibaro.binarySwitch", "properties": {}},
    }
    server = _mock_hc3(tmp_path, monkeypatch)
    try:
        edited = tmp_path / "MyQA_lib_100.lua"
        edited.write_text("--%%deviceId:100\n--%%qaFile:lib\nfunction helper() return 2 end\n")
        module = tools._TOOLS["uploadFile"]
        parser = argparse.ArgumentParser()
        module.add_arguments(parser)
        assert module.run(parser, parser.parse_args(["MyQA_lib_100.lua"])) == 0
        out = capsys.readouterr().out
        assert "updated MyQA_lib_100.lua -> QA 100 file 'lib'" in out
        puts = [r for r in _MockHc3.requests if r[0] == "PUT" and r[1] == "/api/quickApp/100/files"]
        assert len(puts) == 1
        assert puts[0][2] == [
            {
                "name": "lib",
                "type": "lua",
                "isMain": False,
                "content": "--%%deviceId:100\n--%%qaFile:lib\nfunction helper() return 2 end\n",
            }
        ]
    finally:
        server.shutdown()
        server.server_close()


def test_upload_file_main_and_mismatch_warning(tmp_path, monkeypatch, capsys) -> None:
    # the main file: isMain=true and the message notes the restart; a device
    # name that no longer matches the file name warns about a stale copy
    _MockHc3.requests = []
    _MockHc3.devices = {
        100: {"id": 100, "name": "OtherName", "type": "com.fibaro.binarySwitch", "properties": {}},
    }
    server = _mock_hc3(tmp_path, monkeypatch)
    try:
        main = tmp_path / "MyQA_main_100.lua"
        main.write_text(
            "--%%name:MyQA\n--%%type:com.fibaro.binarySwitch\n"
            "--%%deviceId:100\n--%%qaFile:main\nfunction QuickApp:onInit() end\n"
        )
        module = tools._TOOLS["uploadFile"]
        parser = argparse.ArgumentParser()
        module.add_arguments(parser)
        assert module.run(parser, parser.parse_args(["MyQA_main_100.lua"])) == 0
        out = capsys.readouterr().out
        assert "warning: file name says 'MyQA' but device 100 is named 'OtherName'" in out
        assert "the QA restarts" in out
        puts = [r for r in _MockHc3.requests if r[0] == "PUT"]
        assert puts and puts[0][2][0]["isMain"] is True
        assert puts[0][2][0]["name"] == "main"
    finally:
        server.shutdown()
        server.server_close()


def test_upload_file_falls_back_to_filename_convention(tmp_path, monkeypatch, capsys) -> None:
    # files downloaded before the directives existed still work: the
    # <Name>_<file>_<id>.lua filename carries the same metadata
    _MockHc3.requests = []
    _MockHc3.devices = {
        100: {"id": 100, "name": "MyQA", "type": "com.fibaro.binarySwitch", "properties": {}},
    }
    server = _mock_hc3(tmp_path, monkeypatch)
    try:
        legacy = tmp_path / "MyQA_util_100.lua"
        legacy.write_text("function util() return 1 end\n")
        module = tools._TOOLS["uploadFile"]
        parser = argparse.ArgumentParser()
        module.add_arguments(parser)
        assert module.run(parser, parser.parse_args(["MyQA_util_100.lua"])) == 0
        out = capsys.readouterr().out
        assert "-> QA 100 file 'util'" in out
        puts = [r for r in _MockHc3.requests if r[0] == "PUT"]
        assert puts and puts[0][2][0]["name"] == "util"
    finally:
        server.shutdown()
        server.server_close()


def test_upload_file_without_target_errors(tmp_path, monkeypatch) -> None:
    server = _mock_hc3(tmp_path, monkeypatch)
    try:
        stray = tmp_path / "random.lua"
        stray.write_text("function x() end\n")
        module = tools._TOOLS["uploadFile"]
        parser = argparse.ArgumentParser()
        module.add_arguments(parser)
        with pytest.raises(SystemExit) as exc:
            module.run(parser, parser.parse_args(["random.lua"]))
        assert exc.value.code == 2
    finally:
        server.shutdown()
        server.server_close()


def test_pack_unpack_tools_roundtrip(tmp_path, capsys, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "lib.lua").write_text("function helper() return 'lib' end\n")
    (tmp_path / "main.lua").write_text(
        "--%%name:packed\n"
        "--%%type:com.fibaro.binarySwitch\n"
        "--%%file:lib.lua,lib\n"
        "function QuickApp:onInit() print('HI', helper()) end\n"
    )
    pack = tools._TOOLS["pack"]
    parser = argparse.ArgumentParser()
    pack.add_arguments(parser)
    assert pack.run(parser, parser.parse_args(["main.lua"])) == 0
    assert "packed packed (2 files)" in capsys.readouterr().out
    fqa = json.loads((tmp_path / "packed.fqa").read_text())  # <QA name>.fqa default
    assert fqa["name"] == "packed" and len(fqa["files"]) == 2
    # and back out as a project: <QA-name>_<file>.lua (the downloadQA pattern
    # without the id)
    unpack = tools._TOOLS["unpack"]
    parser = argparse.ArgumentParser()
    unpack.add_arguments(parser)
    assert unpack.run(parser, parser.parse_args(["packed.fqa", "-d", "proj"])) == 0
    assert "unpacked to proj/" in capsys.readouterr().out
    assert "--%%name:packed" in (tmp_path / "proj" / "packed_main.lua").read_text()


def test_pack_default_output_names(tmp_path, capsys, monkeypatch) -> None:
    # the default .fqa output is <QA name>.fqa — the --%%name — or MyQA.fqa
    # when the QA declares no name (never the file's own name like main.fqa)
    monkeypatch.chdir(tmp_path)
    pack = tools._TOOLS["pack"]
    parser = argparse.ArgumentParser()
    pack.add_arguments(parser)
    (tmp_path / "app.lua").write_text("--%%name:Lamp Hall\nprint('x')\n")
    assert pack.run(parser, parser.parse_args(["app.lua"])) == 0
    assert "packed Lamp Hall (1 files) to " in capsys.readouterr().out
    assert (tmp_path / "Lamp_Hall.fqa").exists()  # sanitized for the file system
    (tmp_path / "plain.lua").write_text("print('x')\n")
    assert pack.run(parser, parser.parse_args(["plain.lua"])) == 0
    assert (tmp_path / "MyQA.fqa").exists()  # no --%%name: the neutral default


def test_pack_carries_identity_properties(tmp_path, capsys, monkeypatch) -> None:
    # the identity properties a QA declares travel in the package —
    # --%%manufacturer/--%%model/--%%build/--%%uid/--%%properties:deviceRole —
    # while dynamic properties (value, log, ...) still stay out
    monkeypatch.chdir(tmp_path)
    (tmp_path / "app.lua").write_text(
        "--%%name:idprops\n"
        "--%%manufacturer:FooBar\n"
        "--%%model:Widget-2000\n"
        "--%%build:7\n"
        "--%%uid:9f8e7d6c-0000-4000-8000-000000000000\n"
        "--%%properties:deviceRole=Fan\n"
        "print('x')\n"
    )
    pack = tools._TOOLS["pack"]
    parser = argparse.ArgumentParser()
    pack.add_arguments(parser)
    assert pack.run(parser, parser.parse_args(["app.lua"])) == 0
    capsys.readouterr()
    fqa = json.loads((tmp_path / "idprops.fqa").read_text())
    props = fqa["initialProperties"]
    assert props["manufacturer"] == "FooBar"
    assert props["model"] == "Widget-2000"
    assert props["buildNumber"] == 7
    assert props["deviceRole"] == "Fan"  # the binarySwitch skeleton's "Light" stays out
    assert props["quickAppUuid"] == "9f8e7d6c-0000-4000-8000-000000000000"
    assert "value" not in props  # dynamic properties still do not travel


def test_pack_legacy_ui_matches_the_hc3_export_shape(tmp_path, capsys, monkeypatch) -> None:
    # regression: a legacy-UI package carrying uiView made the HC3's import
    # regenerate uiCallbacks with generated default names (ui<b2>OnReleased),
    # dropping the custom handlers (live-verified 5.22x). The HC3's own
    # export carries only viewLayout + uiCallbacks — pack must match it, so
    # a package someone else installs keeps its custom handler names.
    monkeypatch.chdir(tmp_path)
    (tmp_path / "app.lua").write_text(
        "--%%name:uipack\n"
        "--%%type:com.fibaro.binarySwitch\n"
        '--%%u:{button="b2",text="Go",onReleased="zoneDownButton"}\n'
        '--%%u:{slider="dim",onChanged="setLevel"}\n'
        "function QuickApp:onInit() end\n"
    )
    pack = tools._TOOLS["pack"]
    parser = argparse.ArgumentParser()
    pack.add_arguments(parser)
    assert pack.run(parser, parser.parse_args(["app.lua"])) == 0
    capsys.readouterr()
    fqa = json.loads((tmp_path / "uipack.fqa").read_text())
    props = fqa["initialProperties"]
    assert "viewLayout" in props
    assert "uiView" not in props  # the uiView presence triggers the HC3's regeneration
    assert "useUiView" not in props
    # initialProperties.apiVersion marks the package as current-format: the
    # HC3's JSON create preserves the package verbatim only WITH it
    # (live-verified — the mangled-buttons saga's actual trigger)
    assert props["apiVersion"] == "1.3"
    callbacks = {(c["name"], c["eventType"]): c["callback"] for c in props["uiCallbacks"]}
    assert callbacks[("b2", "onReleased")] == "zoneDownButton"
    assert callbacks[("dim", "onChanged")] == "setLevel"
    # the package describes final, initialized properties (the HC3's own
    # exports carry true; false makes the import re-run type-template init
    # and re-derive uiCallbacks with generated defaults)
    assert props["typeTemplateInitialized"] is True
    assert "userDescription" not in props  # empties stay out like the HC3's exports
    # the uiView format travels when it is the active one
    (tmp_path / "ui2.lua").write_text(
        "--%%name:uipack2\n"
        "--%%type:com.fibaro.binarySwitch\n"
        "--%%useUiView:true\n"
        '--%%u:{button="b2",text="Go",onReleased="zoneDownButton"}\n'
        "function QuickApp:onInit() end\n"
    )
    assert pack.run(parser, parser.parse_args(["ui2.lua", "-o", "ui2.fqa"])) == 0
    capsys.readouterr()
    props = json.loads((tmp_path / "ui2.fqa").read_text())["initialProperties"]
    assert props["useUiView"] is True
    assert props["uiView"][0]["components"][0]["name"] == "b2"


def test_upload_and_download_fqa_tools(tmp_path, monkeypatch, capsys) -> None:
    _MockHc3.fqas = {}
    _MockHc3.next_id = 100
    server = ThreadingHTTPServer(("127.0.0.1", 0), _MockHc3)
    threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    ).start()
    try:
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        monkeypatch.setenv("HC3_URL", f"http://127.0.0.1:{server.server_port}")
        monkeypatch.setenv("HC3_USER", "admin")
        monkeypatch.setenv("HC3_PASSWORD", "secret")
        monkeypatch.chdir(tmp_path)
        (tmp_path / "qa.lua").write_text(
            "--%%name:roundtrip\n--%%type:com.fibaro.binarySwitch\nfunction QuickApp:onInit() end\n"
        )
        pack = tools._TOOLS["pack"]
        parser = argparse.ArgumentParser()
        pack.add_arguments(parser)
        assert pack.run(parser, parser.parse_args(["qa.lua", "-o", "qa.fqa"])) == 0
        upload = tools._TOOLS["uploadFQA"]
        parser = argparse.ArgumentParser()
        upload.add_arguments(parser)
        assert upload.run(parser, parser.parse_args(["qa.fqa"])) == 0
        assert "uploaded roundtrip — HC3 device id 100" in capsys.readouterr().out
        download = tools._TOOLS["downloadFQA"]
        parser = argparse.ArgumentParser()
        download.add_arguments(parser)
        assert download.run(parser, parser.parse_args(["100"])) == 0
        assert "downloaded roundtrip (id 100)" in capsys.readouterr().out
        fqa = json.loads((tmp_path / "roundtrip.fqa").read_text())
        assert fqa["name"] == "roundtrip"
    finally:
        server.shutdown()
        server.server_close()


def test_upload_fqa_uses_the_web_import_endpoint(tmp_path, monkeypatch, capsys) -> None:
    # regression: POST /quickApp (the API-create path) makes the HC3
    # re-derive uiCallbacks with generated defaults, breaking custom button
    # handlers; the web UI's POST /quickApp/import (multipart) preserves the
    # package verbatim — uploadFQA/uploadQA must use it when the HC3 is real
    _MockHc3.fqas = {}
    _MockHc3.next_id = 100
    _MockHc3.requests = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _MockHc3)
    threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    ).start()
    try:
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        monkeypatch.setenv("HC3_URL", f"http://127.0.0.1:{server.server_port}")
        monkeypatch.setenv("HC3_USER", "admin")
        monkeypatch.setenv("HC3_PASSWORD", "secret")
        monkeypatch.chdir(tmp_path)
        (tmp_path / "app.lua").write_text(
            "--%%name:uiflow\n--%%type:com.fibaro.binarySwitch\n"
            '--%%u:{button="b2",text="Go",onReleased="zoneDownButton"}\n'
            "function QuickApp:onInit() end\n"
        )
        pack = tools._TOOLS["pack"]
        parser = argparse.ArgumentParser()
        pack.add_arguments(parser)
        assert pack.run(parser, parser.parse_args(["app.lua", "-o", "app.fqa"])) == 0
        capsys.readouterr()
        upload = tools._TOOLS["uploadFQA"]
        parser = argparse.ArgumentParser()
        upload.add_arguments(parser)
        assert upload.run(parser, parser.parse_args(["app.fqa", "--room", "7"])) == 0
        out = capsys.readouterr().out
        assert "uploaded uiflow — HC3 device id 100" in out
        # the multipart import path was used, carrying the fqa verbatim
        posts = [
            r for r in _MockHc3.requests if r[0] == "POST" and r[1] == "/api/quickApp/import"
        ]
        assert len(posts) == 1
        assert posts[0][2]["roomId"] == "7"
        # the file part carries a filename — a filename-less part crashes
        # the HC3's import handler with a bodyless 500 (live-verified)
        assert posts[0][2]["filename"] == "uiflow.fqa"
        fqa = posts[0][2]["file"]
        callbacks = {
            (c["name"], c["eventType"]): c["callback"]
            for c in fqa["initialProperties"]["uiCallbacks"]
        }
        assert callbacks[("b2", "onReleased")] == "zoneDownButton"
    finally:
        server.shutdown()
        server.server_close()


def test_upload_qa_accepts_a_ready_fqa(tmp_path, monkeypatch, capsys) -> None:
    # uploadQA's target is an unpacked project; a ready .fqa delegates to the
    # uploadFQA path (same web-import new-QA upload) — one tool for both file
    # kinds, so the VS Code menu needs a single upload entry
    _MockHc3.fqas = {}
    _MockHc3.next_id = 100
    _MockHc3.requests = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _MockHc3)
    threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    ).start()
    try:
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        monkeypatch.setenv("HC3_URL", f"http://127.0.0.1:{server.server_port}")
        monkeypatch.setenv("HC3_USER", "admin")
        monkeypatch.setenv("HC3_PASSWORD", "secret")
        monkeypatch.chdir(tmp_path)
        (tmp_path / "qa.lua").write_text(
            "--%%name:onestep\n--%%type:com.fibaro.binarySwitch\nfunction QuickApp:onInit() end\n"
        )
        pack = tools._TOOLS["pack"]
        parser = argparse.ArgumentParser()
        pack.add_arguments(parser)
        assert pack.run(parser, parser.parse_args(["qa.lua", "-o", "qa.fqa"])) == 0
        capsys.readouterr()
        upload = tools._TOOLS["uploadQA"]
        parser = argparse.ArgumentParser()
        upload.add_arguments(parser)
        assert upload.run(parser, parser.parse_args(["qa.fqa", "--room", "7"])) == 0
        out = capsys.readouterr().out
        assert "uploaded onestep — HC3 device id 100" in out
        posts = [
            r for r in _MockHc3.requests if r[0] == "POST" and r[1] == "/api/quickApp/import"
        ]
        assert len(posts) == 1
        assert posts[0][2]["roomId"] == "7"
        assert posts[0][2]["filename"] == "onestep.fqa"
    finally:
        server.shutdown()
        server.server_close()


def test_api_tool_pretty_and_json_output(tmp_path, monkeypatch, capsys) -> None:
    # --tool api probes the HC3 with the env-chain credentials: pretty JSON
    # + HTTP status by default, one-line {res, code} with --json, exit 1 on
    # non-2xx
    _MockHc3.fqas = {}
    _MockHc3.next_id = 100
    _MockHc3.requests = []
    _MockHc3.devices = {100: {"id": 100, "name": "probe"}}
    server = ThreadingHTTPServer(("127.0.0.1", 0), _MockHc3)
    threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    ).start()
    try:
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        monkeypatch.setenv("HC3_URL", f"http://127.0.0.1:{server.server_port}")
        monkeypatch.setenv("HC3_USER", "admin")
        monkeypatch.setenv("HC3_PASSWORD", "secret")
        module = tools._TOOLS["api"]
        parser = argparse.ArgumentParser()
        module.add_arguments(parser)
        # a bare path gains the leading slash; pretty JSON + status on stderr
        assert module.run(parser, parser.parse_args(["devices/100"])) == 0
        out = capsys.readouterr()
        assert '"name": "probe"' in out.out
        assert "HTTP 200" in out.err
        # --json: one compact line for agents/scripts
        assert module.run(parser, parser.parse_args(["--json", "/devices/100"])) == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload == {"res": {"id": 100, "name": "probe"}, "code": 200}
        # a 404 prints and exits 1
        assert module.run(parser, parser.parse_args(["/nope"])) == 1
        assert "HTTP 404" in capsys.readouterr().err
        # POST with a JSON body (updateProperty: the mock records it, 200)
        assert (
            module.run(
                parser,
                parser.parse_args(
                    [
                        "-X",
                        "POST",
                        "-d",
                        '{"deviceId": 100, "propertyName": "x", "value": 1}',
                        "/plugins/updateProperty",
                    ]
                ),
            )
            == 0
        )
        posted = [
            r
            for r in _MockHc3.requests
            if r[0] == "POST" and r[1] == "/api/plugins/updateProperty"
        ]
        assert posted and posted[-1][2] == {"deviceId": 100, "propertyName": "x", "value": 1}
        # an invalid --data body is a usage error
        with pytest.raises(SystemExit):
            module.run(parser, parser.parse_args(["-d", "not json", "/devices/100"]))
    finally:
        server.shutdown()
        server.server_close()


def test_pack_proxy_mode_qa_is_silent_and_keeps_the_directive(
    tmp_path, capsys, monkeypatch, caplog
) -> None:
    # packing is credential-free by design, so --%%mode:proxy can never
    # engage there — the pack must not emit the offline "proxy disabled"
    # warning (that warning is for actually RUNNING the QA offline). The
    # directive still travels in the packed main file (the author's run-mode
    # intent for flua users of the package).
    monkeypatch.chdir(tmp_path)
    (tmp_path / "app.lua").write_text(
        "--%%name:px\n--%%mode:proxy\nprint('x')\n"
    )
    pack = tools._TOOLS["pack"]
    parser = argparse.ArgumentParser()
    pack.add_arguments(parser)
    with caplog.at_level(logging.WARNING):
        assert pack.run(parser, parser.parse_args(["app.lua"])) == 0
    assert "proxy disabled" not in caplog.text
    assert "proxy disabled" not in capsys.readouterr().out
    fqa = json.loads((tmp_path / "px.fqa").read_text())
    main = next(f for f in fqa["files"] if f["isMain"])
    assert "--%%mode:proxy" in main["content"]


def test_icons_download_enumerates_live_custom_sets(tmp_path, monkeypatch) -> None:
    # a live /api/icons listing a custom User set (uploadExternalIconSet)
    # extends the download list with the pattern-derived file names — the
    # checked-in manifest does not know those sets
    class _IconsHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/api/icons":
                payload = json.dumps(
                    {
                        "device": [
                            {"id": 999, "iconSetName": "User999", "fileExtension": "svg"}
                        ]
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(payload)
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), _IconsHandler)
    threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    ).start()
    try:
        monkeypatch.setenv("HC3_URL", f"http://127.0.0.1:{server.server_port}")
        monkeypatch.setenv("HC3_USER", "admin")
        monkeypatch.setenv("HC3_PASSWORD", "secret")
        from flua.tools.icons import _with_live_custom_sets

        wanted = [("ButtonSwitchV2", "ButtonSwitchV2.svg")]
        extended = _with_live_custom_sets(wanted)
        assert wanted == extended[:1]  # the manifest list stays first
        assert ("User999", "User999.svg") in extended
        assert ("User999", "User999Unknown.svg") in extended
        assert ("User999", "User999255.svg") in extended
        # a known set is not re-added
        assert sum(1 for pair in extended if pair[0] == "ButtonSwitchV2") == 1
    finally:
        server.shutdown()
        server.server_close()


def test_download_restores_identity_properties(tmp_path, monkeypatch) -> None:
    # the HC3's export omits manufacturer/model/... — both download tools
    # merge them back from /devices/{id} (only the identity keys, only
    # non-empty values)
    _MockHc3.fqas = {
        100: {
            "name": "ident",
            "type": "com.fibaro.binarySwitch",
            "initialProperties": {"quickAppVariables": []},
            "files": [{"name": "main", "isMain": True, "content": "print('x')\n"}],
        }
    }
    _MockHc3.devices = {
        100: {
            "id": 100,
            "name": "ident",
            "type": "com.fibaro.binarySwitch",
            "properties": {
                "manufacturer": "FooBar",
                "model": "Widget",
                "buildNumber": 9,
                "deviceRole": "Fan",
                "quickAppUuid": "u-u-i-d",
                "log": "",
            },
        }
    }
    server = ThreadingHTTPServer(("127.0.0.1", 0), _MockHc3)
    threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    ).start()
    try:
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        monkeypatch.setenv("HC3_URL", f"http://127.0.0.1:{server.server_port}")
        monkeypatch.setenv("HC3_USER", "admin")
        monkeypatch.setenv("HC3_PASSWORD", "secret")
        monkeypatch.chdir(tmp_path)
        # downloadFQA: the saved package carries the identity properties
        module = tools._TOOLS["downloadFQA"]
        parser = argparse.ArgumentParser()
        module.add_arguments(parser)
        assert module.run(parser, parser.parse_args(["100"])) == 0
        fqa = json.loads((tmp_path / "ident.fqa").read_text())
        props = fqa["initialProperties"]
        assert props["manufacturer"] == "FooBar"
        assert props["model"] == "Widget"
        assert props["buildNumber"] == 9
        assert props["deviceRole"] == "Fan"
        assert props["quickAppUuid"] == "u-u-i-d"
        assert "log" not in props  # only the identity keys are merged
        # downloadQA: the unpacked main regenerates them as --%%property lines
        module = tools._TOOLS["downloadQA"]
        parser = argparse.ArgumentParser()
        module.add_arguments(parser)
        assert module.run(parser, parser.parse_args(["100"])) == 0
        main = (tmp_path / "ident" / "ident_main_100.lua").read_text()
        assert "--%%property:manufacturer=FooBar" in main
        assert "--%%property:model=Widget" in main
        assert "--%%property:buildNumber=9" in main
        assert "--%%property:deviceRole=Fan" in main
    finally:
        server.shutdown()
        server.server_close()


def test_download_fqa_falls_back_to_get_export(tmp_path, monkeypatch) -> None:
    # some firmware 400s POST /quickApp/{id}/export altogether —
    # downloadFQA falls back to the deprecated GET /quickApp/export/{id}
    # (the same proven fallback downloadQA uses), so the download works
    _MockHc3.fqas = {
        100: {
            "name": "fb",
            "type": "com.fibaro.binarySwitch",
            "initialProperties": {"quickAppVariables": []},
            "files": [{"name": "main", "isMain": True, "content": "print('x')\n"}],
        }
    }
    _MockHc3.reject_export_post = True
    server = ThreadingHTTPServer(("127.0.0.1", 0), _MockHc3)
    threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    ).start()
    try:
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        monkeypatch.setenv("HC3_URL", f"http://127.0.0.1:{server.server_port}")
        monkeypatch.setenv("HC3_USER", "admin")
        monkeypatch.setenv("HC3_PASSWORD", "secret")
        monkeypatch.chdir(tmp_path)
        module = tools._TOOLS["downloadFQA"]
        parser = argparse.ArgumentParser()
        module.add_arguments(parser)
        assert module.run(parser, parser.parse_args(["100"])) == 0
        fqa = json.loads((tmp_path / "fb.fqa").read_text())
        assert fqa["name"] == "fb"
    finally:
        _MockHc3.reject_export_post = False
        server.shutdown()
        server.server_close()


def test_update_qa_syncs_files_name_properties_and_interfaces(
    tmp_path, monkeypatch, capsys
) -> None:
    # updateQA is no longer files-only: it syncs the package's name, the
    # standard properties (UI structures + description) and the interfaces,
    # each only when it changed — and is idempotent after that
    _MockHc3.requests = []
    _MockHc3.files = {}
    _MockHc3.devices = {
        100: {
            "id": 100,
            "name": "oldname",
            "type": "com.fibaro.binarySwitch",
            "properties": {},
            "interfaces": ["quickApp"],
        }
    }
    server = ThreadingHTTPServer(("127.0.0.1", 0), _MockHc3)
    threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    ).start()
    try:
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        monkeypatch.setenv("HC3_URL", f"http://127.0.0.1:{server.server_port}")
        monkeypatch.setenv("HC3_USER", "admin")
        monkeypatch.setenv("HC3_PASSWORD", "secret")
        monkeypatch.chdir(tmp_path)
        main = tmp_path / "qa_main_100.lua"
        main.write_text(
            "--%%name:newname\n"
            "--%%type:com.fibaro.binarySwitch\n"
            "--%%manufacturer:FooBar\n"
            "--%%build:5\n"
            '--%%u:{label="lbl",text="Hi"}\n'
            "--%%description:Updated description\n"
            "function QuickApp:onInit() end\n"
        )
        module = tools._TOOLS["uploadQA"]
        parser = argparse.ArgumentParser()
        module.add_arguments(parser)
        assert module.run(parser, parser.parse_args(["qa_main_100.lua"])) == 0
        out = capsys.readouterr().out
        assert "updated QA 100 from newname" in out
        # the QA has no files on the "controller" yet, so the per-file diff
        # creates the main file (POST) rather than bulk-updating it
        created = [
            r for r in _MockHc3.requests if r[0] == "POST" and r[1] == "/api/quickApp/100/files"
        ]
        assert created and created[0][2]["name"] == "main"
        # name, properties and interfaces changed
        puts = [r for r in _MockHc3.requests if r[0] == "PUT" and r[1] == "/api/devices/100"]
        assert puts and puts[-1][2] == {"name": "newname"}
        props = [
            r for r in _MockHc3.requests if r[0] == "POST" and r[1] == "/api/plugins/updateProperty"
        ]
        names = {r[2]["propertyName"] for r in props}
        # uiView/useUiView are absent from a legacy package (the HC3's
        # standard export shape — carrying uiView makes the HC3's import
        # regenerate uiCallbacks with generated defaults), so they are not
        # synced
        assert {
            "viewLayout", "uiCallbacks", "userDescription",
            "manufacturer", "buildNumber",  # the declared identity properties sync too
        } <= names
        iface = [
            r for r in _MockHc3.requests if r[0] == "POST" and r[1] == "/api/plugins/interfaces"
        ]
        assert iface and iface[0][2] == {
            "deviceId": 100,
            "action": "add",
            "interfaces": ["autoTurnOff", "light"],
        }
        # idempotent: a second run pushes nothing — the files, name,
        # properties and interfaces all already match the package
        _MockHc3.requests = []
        assert module.run(parser, parser.parse_args(["qa_main_100.lua"])) == 0
        capsys.readouterr()
        assert _MockHc3.requests == []
    finally:
        server.shutdown()
        server.server_close()


def test_update_qa_clears_stale_uiview(tmp_path, monkeypatch, capsys) -> None:
    # a classic package carries no uiView (qa_export strips it), so updateQA
    # must clear a device's stale uiView explicitly — the HC3 app prefers a
    # non-empty uiView over viewLayout, so removed elements would stay visible.
    _MockHc3.requests = []
    _MockHc3.files = {}
    _MockHc3.devices = {
        100: {
            "id": 100,
            "name": "uiviewqa",
            "type": "com.fibaro.binarySwitch",
            "properties": {
                "uiView": [
                    {"type": "label", "name": "clientsTable", "text": "akuku1"},
                    {"type": "label", "name": "clientsTable1", "text": "akuku2"},
                ],
                "viewLayout": {"$jason": {}},
            },
            "interfaces": ["quickApp"],
        }
    }
    server = ThreadingHTTPServer(("127.0.0.1", 0), _MockHc3)
    threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    ).start()
    try:
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        monkeypatch.setenv("HC3_URL", f"http://127.0.0.1:{server.server_port}")
        monkeypatch.setenv("HC3_USER", "admin")
        monkeypatch.setenv("HC3_PASSWORD", "secret")
        monkeypatch.chdir(tmp_path)
        main = tmp_path / "qa_main_100.lua"
        main.write_text(
            "--%%name:uiviewqa\n"
            "--%%type:com.fibaro.binarySwitch\n"
            '--%%u:{label="clientsTable",text="akuku1"}\n'
            "function QuickApp:onInit() end\n"
        )
        module = tools._TOOLS["uploadQA"]
        parser = argparse.ArgumentParser()
        module.add_arguments(parser)
        assert module.run(parser, parser.parse_args(["qa_main_100.lua"])) == 0
        clears = [
            r
            for r in _MockHc3.requests
            if r[0] == "POST"
            and r[1] == "/api/plugins/updateProperty"
            and r[2]["propertyName"] == "uiView"
        ]
        assert clears and clears[0][2]["value"] == []
    finally:
        server.shutdown()
        server.server_close()


def test_create_db_tool(tmp_path, monkeypatch, capsys) -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _MockHc3)
    threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    ).start()
    try:
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        monkeypatch.setenv("HC3_URL", f"http://127.0.0.1:{server.server_port}")
        monkeypatch.setenv("HC3_USER", "admin")
        monkeypatch.setenv("HC3_PASSWORD", "secret")
        parser = argparse.ArgumentParser()
        module = tools._TOOLS["createDB"]
        module.add_arguments(parser)
        out = tmp_path / "db.json"
        assert module.run(parser, parser.parse_args(["-o", str(out)])) == 0
        doc = json.loads(out.read_text(encoding="utf-8"))
        assert doc["location"] == {"latitude": 57.7, "longitude": 11.97}
        assert doc["devices"][0]["name"] == "my-hc3"
        assert doc["devices"][0]["type"] == "com.fibaro.zwavePrimaryController"
        assert doc["devices"][0]["properties"]["sunsetHour"] == "21:30"
        assert doc["familyLocations"][0]["name"] == "Home"
        # an existing file is protected unless --force
        with pytest.raises(SystemExit):
            module.run(parser, parser.parse_args(["-o", str(out)]))
        assert "exists" in capsys.readouterr().err
    finally:
        server.shutdown()


def test_log_tool_streams_qa_messages(tmp_path, monkeypatch, capsys) -> None:
    # --tool log: the initial page is the controller's whole buffer for the
    # tag (so messages between two commands are not lost), then the cursor
    # poll streams only new ones until Ctrl-C
    _MockHc3.debug_msgs = [
        {"id": 1, "timestamp": 1700000000, "type": "DEBUG",
         "tag": "QUICKAPP1464", "message": "booted"},
        {"id": 2, "timestamp": 1700000001, "type": "DEBUG",
         "tag": "QUICKAPP9", "message": "other QA"},
        {"id": 3, "timestamp": 1700000002, "type": "ERROR",
         "tag": "QUICKAPP1464", "message": "boom"},
    ]
    server = ThreadingHTTPServer(("127.0.0.1", 0), _MockHc3)
    threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    ).start()
    try:
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        monkeypatch.setenv("HC3_URL", f"http://127.0.0.1:{server.server_port}")
        monkeypatch.setenv("HC3_USER", "admin")
        monkeypatch.setenv("HC3_PASSWORD", "secret")
        parser = argparse.ArgumentParser()
        module = tools._TOOLS["log"]
        module.add_arguments(parser)
        # the stream: a new message arrives between polls; the second poll
        # is Ctrl-C (the dedupe must print each line exactly once)
        calls = {"n": 0}

        def _sleep(_interval):
            calls["n"] += 1
            if calls["n"] == 1:
                _MockHc3.debug_msgs.append(
                    {"id": 4, "timestamp": 1700000003, "type": "DEBUG",
                     "tag": "QUICKAPP1464", "message": "later line"}
                )
            else:
                raise KeyboardInterrupt()

        monkeypatch.setattr(module.time, "sleep", _sleep)
        assert module.run(parser, parser.parse_args(["1464"])) == 0
        out = capsys.readouterr().out
        assert "QUICKAPP1464" in out  # the header names the resolved tag
        assert "booted" in out and "boom" in out and "later line" in out
        assert out.count("booted") == 1  # dedupe: no repeats across polls
        assert "other QA" not in out  # the tag filter stays server-side
    finally:
        server.shutdown()
        _MockHc3.debug_msgs = []


def test_create_db_full_captures_the_house(tmp_path, monkeypatch, capsys) -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _MockHc3)
    threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    ).start()
    try:
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        monkeypatch.setenv("HC3_URL", f"http://127.0.0.1:{server.server_port}")
        monkeypatch.setenv("HC3_USER", "admin")
        monkeypatch.setenv("HC3_PASSWORD", "secret")
        parser = argparse.ArgumentParser()
        module = tools._TOOLS["createDB"]
        module.add_arguments(parser)
        out = tmp_path / "db.json"
        assert module.run(parser, parser.parse_args(["--full", "-o", str(out)])) == 0
        doc = json.loads(out.read_text(encoding="utf-8"))
        # physical devices only: device 1 and the lamp — the QA is code, not
        # house data, and excluded from the capture
        assert [d["id"] for d in doc["devices"]] == [1, 2]
        assert doc["rooms"][0]["name"] == "Living"
        assert doc["sections"][0]["name"] == "Default"
        assert doc["globalVariables"]["nightMode"] == {
            "value": "false",
            "modified": 1700000000,
        }
        assert doc["scenes"][0]["name"] == "Movie"
        assert doc["alarms"][0]["name"] == "Home"
        assert doc["profiles"][0]["name"] == "Admin"
        assert doc["location"] == {"latitude": 57.7, "longitude": 11.97}
    finally:
        server.shutdown()


def test_family_locations_seed_and_serve(tmp_path) -> None:
    from flua.api import Api

    api = Api(seed={"familyLocations": [{"id": 1, "name": "Sommarstuga"}]})
    data, status = api.dispatch("GET", "/panels/location")
    assert status == 200 and data[0]["name"] == "Sommarstuga"


def test_new_qa_tool_scaffolds_from_templates(tmp_path, capsys, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    module = tools._TOOLS["newQA"]
    parser = argparse.ArgumentParser()
    module.add_arguments(parser)
    # no type: lists all templates
    assert module.run(parser, parser.parse_args([])) == 0
    out = capsys.readouterr().out
    assert "binarySwitch" in out and "motionSensor" in out
    # scaffold with a name: the --%%name is substituted, the type kept
    assert module.run(parser, parser.parse_args(["binarySwitch", "Hall lamp"])) == 0
    out = capsys.readouterr().out
    assert "wrote binarySwitch.lua" in out
    source = (tmp_path / "binarySwitch.lua").read_text()
    assert "--%%name:Hall lamp" in source
    assert "--%%type:com.fibaro.binarySwitch" in source
    # an existing file is kept unless --force
    assert module.run(parser, parser.parse_args(["binarySwitch", "x"])) == 1
    assert "exists" in capsys.readouterr().err
    assert module.run(parser, parser.parse_args(["-f", "binarySwitch", "x"])) == 0
    # unknown and ambiguous types are reported, not guessed
    assert module.run(parser, parser.parse_args(["bogus"])) == 1
    assert "unknown" in capsys.readouterr().err
    assert module.run(parser, parser.parse_args(["sensor"])) == 1
    assert "ambiguous" in capsys.readouterr().err


def test_install_helper_decides_by_version() -> None:
    # installHelper is idempotent: same/newer helper = keep + reconnect,
    # older = delete + re-upload, absent = install
    from flua.tools.install_helper import _bundled_identity, _decide, _filter_helpers

    uuid, version = _bundled_identity()
    assert uuid and version  # the bundled source declares its identity

    def helper(ver: str, name: str = "FluaHelper") -> dict:
        return {"id": 1, "name": name, "properties": {"quickAppUuid": uuid, "model": ver}}

    assert _decide([], version) == ("install", None)
    same = helper(version)
    assert _decide([same], version) == ("skip", same)
    assert _decide([helper("1.0.0")], version)[0] == "replace"
    assert _decide([helper("9.9.9")], version)[0] == "skip"  # never downgrade
    # discovery is by quickAppUuid only: a RENAMED helper is still found,
    # an unrelated device named FluaHelper is not
    renamed = {
        "id": 2, "name": "Garage door",
        "properties": {"quickAppUuid": uuid, "model": "1.0.0"},
    }
    impostor = {"id": 3, "name": "FluaHelper", "properties": {}}
    assert _filter_helpers([same, renamed, impostor], uuid) == [same, renamed]
    # equal versions: the latest creation date wins the keep slot
    older = {"id": 4, "properties": {"quickAppUuid": uuid, "model": version}, "created": 100}
    newer = {"id": 5, "properties": {"quickAppUuid": uuid, "model": version}, "created": 200}
    decision, best = _decide([older, newer], version)
    assert decision == "skip" and best["id"] == 5
    # a newer version beats an older one regardless of creation order
    decision, best = _decide(
        [{"id": 6, "properties": {"quickAppUuid": uuid, "model": "1.0.0"}, "created": 999}],
        version,
    )
    assert decision == "replace"


def test_setup_tool_scaffolds_a_qa_project(tmp_path, capsys) -> None:
    module = tools._TOOLS["setup"]
    parser = argparse.ArgumentParser()
    module.add_arguments(parser)
    assert module.run(parser, parser.parse_args([str(tmp_path)])) == 0
    out = capsys.readouterr().out
    # the VS Code configs, the LuaLS type library, and the agent files land
    # (the viewer is NOT copied — flua --ui serves it from the package)
    for path in (
        ".vscode/launch.json",
        ".vscode/extensions.json",
        ".luals/QuickApp.lua",
        ".luals/fibaro.lua",
        ".luals/api.lua",
        ".luarc.json",
        "AGENTS.md",
        ".github/copilot-instructions.md",
        ".github/instructions/quickapp-dev.instructions.md",
        ".github/prompts/install-qa-skills.prompt.md",
        ".github/skills/quickapp-api/SKILL.md",
    ):
        assert (tmp_path / path).exists(), path
    assert "wrote .luals" in out
    assert "wrote .vscode/launch.json" in out
    # the reading links (clickable in the VS Code terminal)
    assert "github.com/jangabrielsson/flua/blob/main/USAGE.md" in out
    assert "github.com/jangabrielsson/flua/tree/main/docs/tutorial" in out
    # the launch configs: the two mobdebug configs (debug, debug + UI
    # viewer) — the pip-user focus; the repo's debugpy run configs need
    # the flua module importable and stay in the repo's own .vscode. No
    # --api flag anywhere, so the QA's own --%%mode directive decides
    # (the default is the offline sim)
    launch = (tmp_path / ".vscode/launch.json").read_text()
    assert "Flua: Debug Current File (mobdebug)" in launch
    assert "Flua: Debug Current File (UI+mobdebug)" in launch
    assert "Flua: Run Current File (UI)" not in launch
    assert "debugpy" not in launch
    assert "--api" not in launch
    configs = json.loads(launch)["configurations"]
    interpreters = [c["interpreter"] for c in configs if "interpreter" in c]
    # absolute paths on all platforms: .../bin/flua on POSIX, flua.exe on
    # Windows (shutil.which resolves the console script via PATHEXT there)
    assert interpreters and all(
        i.endswith(("flua", "flua.exe")) and i != "flua" for i in interpreters
    )
    # the mermaid extension recommendation renders docs/tutorial diagrams in
    # VS Code's markdown preview; the flua extension drives the explorer tools
    extensions = (tmp_path / ".vscode/extensions.json").read_text()
    assert "bierner.markdown-mermaid" in extensions
    assert "GsonSoft-development.flua" in extensions
    # the common QA snippets (qa-header/qa-http/qa-rs/…) ship too — scoped
    # to Lua, and managed: refreshed while unmodified, kept once edited
    snippets_path = tmp_path / ".vscode" / "flua.code-snippets"
    assert snippets_path.exists()
    snippets = json.loads(snippets_path.read_text())
    assert snippets["QuickApp header"]["prefix"] == "qa-header"
    assert snippets["RefreshStateSubscriber"]["scope"] == "lua"
    snippets_path.write_text('{"mine": {"prefix": "x", "body": ["x"]}}\n')
    assert module.run(parser, parser.parse_args([str(tmp_path)])) == 0
    assert "kept .vscode/flua.code-snippets" in capsys.readouterr().out
    assert "mine" in snippets_path.read_text()
    # idempotent: a second run keeps the existing files
    (tmp_path / "AGENTS.md").write_text("custom\n")
    assert module.run(parser, parser.parse_args([str(tmp_path)])) == 0
    assert "kept AGENTS.md" in capsys.readouterr().out
    assert (tmp_path / "AGENTS.md").read_text() == "custom\n"
    # --force overwrites
    assert module.run(parser, parser.parse_args(["--force", str(tmp_path)])) == 0
    assert "flua" in (tmp_path / "AGENTS.md").read_text()


def test_setup_refreshes_vendor_files(tmp_path, capsys) -> None:
    # the skills, instructions and LuaLS stubs are flua's content: a re-run
    # after an upgrade overwrites them, even when locally edited (the
    # "pip install --upgrade" contract — user edits belong elsewhere)
    module = tools._TOOLS["setup"]
    parser = argparse.ArgumentParser()
    module.add_arguments(parser)
    assert module.run(parser, parser.parse_args([str(tmp_path)])) == 0
    skill = tmp_path / ".github" / "skills" / "quickapp-api" / "SKILL.md"
    luarc = tmp_path / ".luarc.json"
    skill.write_text("local edits\n")
    luarc.write_text("{}\n")
    assert module.run(parser, parser.parse_args([str(tmp_path)])) == 0
    out = capsys.readouterr().out
    assert "updated .github/skills" in out
    assert "updated .luarc.json" in out
    assert "local edits" not in skill.read_text()  # restored to the shipped content


def test_setup_refreshes_unmodified_agentes(tmp_path, capsys) -> None:
    # AGENTS.md is managed: refreshed while it still matches the shipped
    # template byte for byte, kept once the user has edited it
    module = tools._TOOLS["setup"]
    parser = argparse.ArgumentParser()
    module.add_arguments(parser)
    assert module.run(parser, parser.parse_args([str(tmp_path)])) == 0
    assert module.run(parser, parser.parse_args([str(tmp_path)])) == 0
    out = capsys.readouterr().out
    assert "updated AGENTS.md" in out  # unchanged -> refreshed
    assert "locally modified" not in out


def test_setup_falls_back_to_bare_flua_when_not_on_path(tmp_path, capsys, monkeypatch) -> None:
    monkeypatch.setattr("shutil.which", lambda _name: None)
    module = tools._TOOLS["setup"]
    parser = argparse.ArgumentParser()
    module.add_arguments(parser)
    assert module.run(parser, parser.parse_args([str(tmp_path)])) == 0
    out = capsys.readouterr().out
    assert "flua not found on PATH" in out
    launch = json.loads((tmp_path / ".vscode/launch.json").read_text())
    interpreters = [c["interpreter"] for c in launch["configurations"] if "interpreter" in c]
    assert interpreters and all(i == "flua" for i in interpreters)


def test_setup_reports_missing_templates_cleanly(tmp_path, capsys, monkeypatch) -> None:
    # a wheel packaging gap (e.g. a template the globs dropped) must be a
    # clear error, not a half-scaffolded project + FileNotFoundError
    module = tools._TOOLS["setup"]
    empty = tmp_path / "templates"
    empty.mkdir()
    monkeypatch.setattr(module, "_templates_dir", lambda: empty)
    parser = argparse.ArgumentParser()
    module.add_arguments(parser)
    with pytest.raises(SystemExit) as exc:
        module.run(parser, parser.parse_args([str(tmp_path / "proj")]))
    assert exc.value.code == 2  # parser.error
    err = capsys.readouterr().err
    assert "missing packaged templates" in err
    assert "reinstall fibaro-flua" in err
    assert not list((tmp_path / "proj").iterdir())  # nothing half-written


def test_packaged_luarc_matches_the_repo() -> None:
    # the setup template's LuaLS config must match the repo's (Lua 5.5 +
    # HC3 globals + the .luals type library) so pip users get the same
    # diagnostics and autocomplete as contributors
    repo = Path(__file__).resolve().parent.parent
    packaged = repo / "src" / "flua" / "setup_templates" / ".luarc.json"
    origin = repo / ".luarc.json"
    assert packaged.read_bytes() == origin.read_bytes(), "sync .luarc.json into setup_templates"


def test_repo_vscode_snippets_match_the_setup_template() -> None:
    # the repo's own .vscode/flua.code-snippets is the same file --tool
    # setup ships to QA projects — a sync guard keeps the two identical
    repo = Path(__file__).resolve().parent.parent
    repo_copy = repo / ".vscode" / "flua.code-snippets"
    template = repo / "src" / "flua" / "setup_templates" / "vscode" / "flua.code-snippets"
    assert repo_copy.read_bytes() == template.read_bytes(), "sync the snippets into .vscode/"


def test_packaged_luals_library_matches_the_repo() -> None:
    # the LuaLS type definitions ship in the wheel for --tool setup; a sync
    # guard keeps the packaged copies identical to the repo's .luals/
    repo = Path(__file__).resolve().parent.parent
    packaged = repo / "src" / "flua" / "setup_templates" / "luals"
    for origin in (repo / ".luals").rglob("*.lua"):
        copy = packaged / origin.relative_to(repo / ".luals")
        assert copy.exists(), f"missing packaged luals file: {copy}"
        assert copy.read_bytes() == origin.read_bytes(), f"drifted: {copy}"


def test_wheel_ships_bundled_lua_libraries() -> None:
    # --%%file:$name.lua resolves against src/flua/lua/lib — pyproject's
    # package-data must ship that directory, or pip users lose the libs
    import tomllib

    repo = Path(__file__).resolve().parent.parent
    with open(repo / "pyproject.toml", "rb") as handle:
        pyproject = tomllib.load(handle)
    flua_data = pyproject["tool"]["setuptools"]["package-data"]["flua"]
    assert "lua/lib/*.lua" in flua_data
    lib_dir = repo / "src" / "flua" / "lua" / "lib"
    assert lib_dir.is_dir() and list(lib_dir.glob("*.lua"))


def test_wheel_ships_every_example_file() -> None:
    # examples/ ships in the wheel as the flua.examples package — the
    # package-data globs must cover every file under examples/, or pip
    # users silently lose examples (fixtures, subdirectory demos, …)
    import fnmatch
    import tomllib

    repo = Path(__file__).resolve().parent.parent
    with open(repo / "pyproject.toml", "rb") as handle:
        pyproject = tomllib.load(handle)
    globs = pyproject["tool"]["setuptools"]["package-data"]["flua.examples"]
    examples = repo / "examples"
    uncovered: list[str] = []
    for path in examples.rglob("*"):
        if not path.is_file() or "__pycache__" in path.parts:
            continue
        if path.name.startswith("."):
            continue  # Finder/editor metadata — never shipped, never covered
        if path.name == "__init__.py":
            continue  # ships as the package itself, not package-data
        relative = path.relative_to(examples).as_posix()
        if not any(fnmatch.fnmatch(relative, pattern) for pattern in globs):
            uncovered.append(relative)
    assert not uncovered, f"examples not covered by package-data globs: {uncovered}"


def test_viewer_script_parses() -> None:
    # the viewer's whole page lives in one inline script — a stray brace
    # ships a blank viewer and a dead uibuilder preview (the 0.1.195
    # regression). node --check guards it when node is available.
    import re
    import shutil
    import subprocess

    if shutil.which("node") is None:
        pytest.skip("node not installed")
    viewer = (
        Path(__file__).resolve().parent.parent
        / "src"
        / "flua"
        / "setup_templates"
        / "viewer"
        / "index.html"
    )
    scripts = re.findall(r"<script>(.*?)</script>", viewer.read_text(encoding="utf-8"), re.S)
    assert scripts, "the viewer carries no inline script"
    result = subprocess.run(
        ["node", "--check", "-"],
        input=scripts[0],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


def test_packaged_skills_match_the_repo() -> None:
    # the wheel ships the skills; a sync guard keeps the copies honest
    repo = Path(__file__).resolve().parent.parent
    packaged = repo / "src" / "flua" / "setup_templates" / "github" / "skills"
    for origin in (repo / ".github" / "skills").rglob("*"):
        if origin.is_file():
            copy = packaged / origin.relative_to(repo / ".github" / "skills")
            assert copy.exists(), f"missing packaged skill: {copy}"
            assert copy.read_bytes() == origin.read_bytes(), f"drifted: {copy}"


def test_packaged_docs_match_the_repo() -> None:
    # the flua-mcp resource tier serves the packaged docs from pip installs;
    # keep the copies honest like the skills (sync: scripts/sync-skills.sh)
    repo = Path(__file__).resolve().parent.parent
    packaged = repo / "src" / "flua" / "setup_templates" / "docs"
    # build artifacts with embedded timestamps: rebuilt PDFs can never be
    # byte-identical — existence is the contract, sync-skills.sh ships them
    timestamped = {"flua-tutorial.pdf"}
    for origin in (repo / "docs").rglob("*"):
        if origin.is_file():
            copy = packaged / origin.relative_to(repo / "docs")
            assert copy.exists(), f"missing packaged doc: {copy}"
            if origin.name in timestamped:
                continue
            assert copy.read_bytes() == origin.read_bytes(), f"drifted: {copy}"
    for name in ("USAGE.md", "ARCHITECTURE.md", "CONTRIBUTING.md"):
        assert (packaged / name).read_bytes() == (repo / name).read_bytes(), f"drifted: {name}"
    # root README.md is deliberately not copied: docs/README.md (the docs
    # index) owns that name in the packaged tree, so flua://docs/README.md
    # is unambiguous — and the loop above already pinned it to docs/README.md
    assert (packaged / "README.md").read_bytes() == (repo / "docs" / "README.md").read_bytes()


def test_rendered_docs_html_matches_the_sources() -> None:
    # the /docs channel serves the core guides as rendered .html (built by
    # scripts/render-docs-html.py at sync time); the guard re-renders into a
    # temp tree and fails when the committed pages drifted — a doc edit that
    # forgot to re-render fails the suite instead of shipping stale HTML
    repo = Path(__file__).resolve().parent.parent
    result = subprocess.run(
        [sys.executable, "scripts/render-docs-html.py", "--check"],
        cwd=repo,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


def test_packaged_instructions_match_the_repo() -> None:
    # quickapp-dev.instructions.md lives in the repo (.github/instructions,
    # auto-applied to all *.lua work) and ships in the wheel — keep the
    # copies identical like the skills
    repo = Path(__file__).resolve().parent.parent
    packaged = repo / "src" / "flua" / "setup_templates" / "github" / "instructions"
    for origin in (repo / ".github" / "instructions").rglob("*"):
        if origin.is_file():
            copy = packaged / origin.relative_to(repo / ".github" / "instructions")
            assert copy.exists(), f"missing packaged instructions file: {copy}"
            assert copy.read_bytes() == origin.read_bytes(), f"drifted: {copy}"


def test_sync_skills_script_restores_drift(tmp_path) -> None:
    # scripts/sync-skills.sh is the manual way back in sync: run it after a
    # deliberate drift and the packaged copies match the repo again. The test
    # runs against temp copies (SKILLS_SRC/SKILLS_DEST) so the repo tree is
    # never rewritten mid-suite — other tests read it concurrently.
    repo = Path(__file__).resolve().parent.parent
    skills = tmp_path / "skills"
    shutil.copytree(repo / ".github" / "skills", skills)
    packaged = tmp_path / "packaged"
    shutil.copytree(repo / "src" / "flua" / "setup_templates" / "github" / "skills", packaged)
    victim = packaged / "quickapp-types" / "SKILL.md"
    victim.write_bytes(victim.read_bytes() + b"\n<!-- drift -->\n")
    # the docs half of the sync gets temp targets too — never the repo tree
    docs = tmp_path / "docs-src"
    shutil.copytree(repo / "docs", docs)
    packaged_docs = tmp_path / "docs-packaged"
    packaged_docs.mkdir()
    doc_victim = packaged_docs / "walkthroughs.md"
    doc_victim.write_bytes(b"drifted\n")
    env = {
        **os.environ,
        "SKILLS_SRC": str(skills),
        "SKILLS_DEST": str(packaged),
        "DOCS_SRC": str(docs),
        "DOCS_DEST": str(packaged_docs),
    }
    result = subprocess.run(
        [str(repo / "scripts" / "sync-skills.sh")],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert "synced" in result.stdout
    # the drift is gone: the packaged copy matches the skill dir again
    assert victim.read_bytes() == (skills / "quickapp-types" / "SKILL.md").read_bytes()
    assert "<!-- drift -->" not in victim.read_text(encoding="utf-8")
    # ...and the docs copy matches the docs tree (plus the root READMEs)
    assert doc_victim.read_bytes() == (docs / "walkthroughs.md").read_bytes()
    assert (packaged_docs / "USAGE.md").read_bytes() == (repo / "USAGE.md").read_bytes()


def test_tool_catalog_lists_device_types() -> None:
    # the answer to "unknown device type": the full --%%type catalog, as
    # lines and as JSON
    repo = Path(__file__).resolve().parent.parent
    result = subprocess.run(
        [sys.executable, "-m", "flua", "--tool", "catalog"],
        cwd=repo,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert "com.fibaro.binarySwitch" in result.stdout
    assert "com.fibaro.multilevelSwitch" in result.stdout
    result_json = subprocess.run(
        [sys.executable, "-m", "flua", "--tool", "catalog", "--json"],
        cwd=repo,
        capture_output=True,
        text=True,
        timeout=60,
    )
    types = json.loads(result_json.stdout)
    assert isinstance(types, list) and "com.fibaro.binarySwitch" in types


def test_packaged_viewer_serves_from_the_package() -> None:
    # the wheel ships the UI viewer for --tool setup; --ui serves that same
    # packaged copy (src/flua/setup_templates/viewer/index.html) — the
    # repo's single source of truth for the viewer page
    repo = Path(__file__).resolve().parent.parent
    packaged = repo / "src" / "flua" / "setup_templates" / "viewer" / "index.html"
    assert packaged.is_file()


def test_sanitize_filename() -> None:
    from flua.engine import sanitize_filename

    assert sanitize_filename("My QA!") == "My_QA"
    assert sanitize_filename("compiler-qa.v2") == "compiler_qa_v2"
    assert sanitize_filename("  ") == "qa"  # nothing usable left -> "qa"


def test_pack_bakes_package_values_into_dist_fqa(tmp_path, monkeypatch) -> None:
    # A distribution package (--tool pack / flua export) gets each --%%var's
    # PACKAGE value where declared (--%%var:name=expr,"<placeholder>" and the
    # --%%clobber alias), the evaluated value otherwise; unset (nil) variables
    # are dropped, and the main file's --%%var header lines are scrubbed to
    # the baked literals (no expression or secret literal travels).
    from flua.tools import common

    monkeypatch.chdir(tmp_path)
    (tmp_path / ".flua.lua").write_text("return { secretPwd = 'hunter2', apiKey = 'sk-real' }\n")
    (tmp_path / "main.lua").write_text(
        "--%%name:pkg\n"
        "--%%type:com.fibaro.binarySwitch\n"
        "--%%var:pwd=config.secretPwd,'<set to service password>'\n"
        "--%%var:key=config.apiKey\n"
        "--%%var:legacy=config.legacyKey\n"
        "--%%clobber:legacy=<set in Plua>\n"
        "--%%var:opt=config.nothere\n"
        "--%%var:policy={alerts=true,units='C'}\n"
        "-- --------------- EOH ---------------\n"
        "function QuickApp:onInit() end\n"
    )
    fqa, _ = common.build_fqa("main.lua", dist=True)
    qv = {v["name"]: v["value"] for v in fqa["initialProperties"]["quickAppVariables"]}
    assert qv["pwd"] == "<set to service password>"
    assert qv["key"] == "sk-real"  # no package value -> the evaluated value
    assert qv["legacy"] == "<set in Plua>"  # --%%clobber is the same thing
    assert json.loads(qv["policy"]) == {"alerts": True, "units": "C"}
    assert "opt" not in qv  # evaluated nil -> not packaged
    main = next(f for f in fqa["files"] if f["isMain"])["content"]
    assert "--%%var:pwd='<set to service password>'" in main
    assert "config.secretPwd" not in main
    assert "hunter2" not in main
    assert "--%%clobber" not in main
    assert "--%%var:opt" not in main


def test_build_fqa_svar_bakes_password_type(tmp_path, monkeypatch) -> None:
    # --%%svar keeps type='password' in the baked package: a distribution
    # package ships the masked placeholder, a personal upload the real value
    from flua.tools import common

    monkeypatch.chdir(tmp_path)
    (tmp_path / ".flua.lua").write_text("return { secretPwd = 'hunter2' }\n")
    (tmp_path / "main.lua").write_text(
        "--%%name:pkg\n"
        "--%%svar:pwd=config.secretPwd,'<set password>'\n"
        "-- --------------- EOH ---------------\n"
        "function QuickApp:onInit() end\n"
    )
    fqa, _ = common.build_fqa("main.lua", dist=True)
    assert fqa["initialProperties"]["quickAppVariables"] == [
        {"name": "pwd", "value": "<set password>", "type": "password"}
    ]
    main = next(f for f in fqa["files"] if f["isMain"])["content"]
    assert "--%%svar:pwd='<set password>'" in main
    assert "config.secretPwd" not in main
    assert "hunter2" not in main
    # personal upload: the real value, still password-typed
    fqa_up, _ = common.build_fqa("main.lua", dist=False)
    assert fqa_up["initialProperties"]["quickAppVariables"] == [
        {"name": "pwd", "value": "hunter2", "type": "password"}
    ]


def test_build_fqa_upload_bakes_real_values(tmp_path, monkeypatch) -> None:
    # A personal upload (--tool uploadQA) bakes the REAL evaluated values —
    # the placeholder is a distribution concern, your own HC3 gets the
    # credentials the QA needs.
    from flua.tools import common

    monkeypatch.chdir(tmp_path)
    (tmp_path / ".flua.lua").write_text("return { secretPwd = 'hunter2' }\n")
    (tmp_path / "main.lua").write_text(
        "--%%name:up\n"
        "--%%var:pwd=config.secretPwd,'<placeholder>'\n"
        "-- --------------- EOH ---------------\n"
        "function QuickApp:onInit() end\n"
    )
    fqa, _ = common.build_fqa("main.lua", dist=False)
    assert fqa["initialProperties"]["quickAppVariables"] == [{"name": "pwd", "value": "hunter2"}]
    main = next(f for f in fqa["files"] if f["isMain"])["content"]
    assert "--%%var:pwd='hunter2'" in main


def test_packaged_var_errors_are_loud(tmp_path, monkeypatch) -> None:
    from flua.tools import common

    monkeypatch.chdir(tmp_path)
    (tmp_path / "main.lua").write_text(
        "--%%clobber:nope=<x>\n-- --------------- EOH ---------------\n"
        "function QuickApp:onInit() end\n"
    )
    with pytest.raises(ValueError, match="names a variable without"):
        common.build_fqa("main.lua", dist=True)
    (tmp_path / "main.lua").write_text(
        "--%%var:pwd=config.x,'<a>'\n--%%clobber:pwd=<b>\n"
        "-- --------------- EOH ---------------\n"
        "function QuickApp:onInit() end\n"
    )
    with pytest.raises(ValueError, match="use one"):
        common.build_fqa("main.lua", dist=True)
    (tmp_path / "main.lua").write_text(
        "--%%var:boom=config.foo.bar.baz\n-- --------------- EOH ---------------\n"
        "function QuickApp:onInit() end\n"
    )
    with pytest.raises(ValueError, match="--%%var:boom"):
        common.build_fqa("main.lua", dist=True)


def test_packaged_timeline_serves_from_the_package() -> None:
    # the timeline page ships with the viewer; --ui serves it at /timeline
    repo = Path(__file__).resolve().parent.parent
    packaged = repo / "src" / "flua" / "setup_templates" / "viewer" / "timeline.html"
    assert packaged.is_file()


def test_timeline_page_and_trace_feed_end_to_end(tmp_path) -> None:
    # --ui serves /timeline, which polls /flua/systemLog — the trace entries
    # (--%%trace:api) carry the category data the timeline colors by
    import socket
    import subprocess
    import time
    import urllib.request

    script = tmp_path / "qa.lua"
    script.write_text(
        "--%%trace:api\n"
        "print('RUN')\n"
        "setTimeout(function() api.get('/devices/'.._FLUA.qaId) end, 100)\n"
        "setTimeout(function() exit(0) end, 400)\n"
    )
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    process = subprocess.Popen(
        [sys.executable, "-m", "flua", "--ui", str(port), "--run-for", "8", str(script)],
        cwd=tmp_path,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 15
        page = None
        while time.monotonic() < deadline:
            try:
                page = urllib.request.urlopen(f"http://127.0.0.1:{port}/timeline", timeout=2)
                break
            except OSError:
                time.sleep(0.2)
        assert page is not None, "the --ui server never came up"
        body = page.read().decode("utf-8")
        assert page.status == 200 and "flua timeline" in body
        # the feed the timeline polls: trace entries with their category
        deadline = time.monotonic() + 10
        entries = []
        while time.monotonic() < deadline and not entries:
            feed = urllib.request.urlopen(
                f"http://127.0.0.1:{port}/flua/systemLog?last=0", timeout=2
            ).read()
            entries = json.loads(feed).get("entries") or []
            if not any(e.get("data", {}).get("category") == "api" for e in entries):
                entries = []
                time.sleep(0.2)
        assert any(e.get("data", {}).get("category") == "api" for e in entries), entries
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()


def test_icons_download_from_dump(tmp_path, capsys) -> None:
    # `--tool icons download --dump` copies the manifest-listed files that a
    # local webroot dump carries into the shared cache; already-cached files
    # are skipped unless --force; placeholder bodies (an SVG served under a
    # .png name) are dropped, never cached
    dump = tmp_path / "www" / "assets" / "icon" / "fibaro"
    (dump / "ButtonSwitchV2").mkdir(parents=True)
    (dump / "ButtonSwitchV2" / "ButtonSwitchV20.svg").write_bytes(b"<svg>off</svg>")
    (dump / "ButtonSwitchV2" / "ButtonSwitchV20.png").write_bytes(b"<svg>placeholder</svg>")
    cache = tmp_path / "cache"
    www = tmp_path / "www"

    assert tools.run_tool("icons", ["download", "--dump", str(www), "--dir", str(cache)]) == 0
    assert (cache / "ButtonSwitchV2" / "ButtonSwitchV20.svg").read_bytes() == b"<svg>off</svg>"
    assert not (cache / "ButtonSwitchV2" / "ButtonSwitchV20.png").exists()
    out = capsys.readouterr().out
    assert "copied 1 icon file(s)" in out
    assert "1 placeholder(s) dropped" in out

    # second run skips the cached file; --force copies it again
    assert tools.run_tool("icons", ["download", "--dump", str(www), "--dir", str(cache)]) == 0
    assert "skipped 1 cached" in capsys.readouterr().out
    (dump / "ButtonSwitchV2" / "ButtonSwitchV20.svg").write_bytes(b"<svg>new</svg>")
    assert (
        tools.run_tool("icons", ["download", "--dump", str(www), "--dir", str(cache), "--force"])
        == 0
    )
    assert (cache / "ButtonSwitchV2" / "ButtonSwitchV20.svg").read_bytes() == b"<svg>new</svg>"


def test_icons_download_user_sets_use_the_usericons_tree(tmp_path, capsys) -> None:
    # User<id> sets live under /assets/userIcons/devices as <set><state>.png
    # — the base plus the provider family's states. The dump's fibaro tree
    # holds placeholder art for them and is never consulted; the download
    # copies the real files and drops stale cached names outside the set's
    # candidate list.
    fibaro = tmp_path / "www" / "assets" / "icon" / "fibaro" / "User1001"
    fibaro.mkdir(parents=True)
    (fibaro / "User1001.svg").write_bytes(b"<svg>placeholder</svg>")
    (fibaro / "User100110.svg").write_bytes(b"<svg>placeholder state</svg>")
    usericons = tmp_path / "www" / "assets" / "userIcons" / "devices" / "User1001"
    usericons.mkdir(parents=True)
    (usericons / "User1001.png").write_bytes(b"\x89PNGbase")
    (usericons / "User1001100.png").write_bytes(b"\x89PNGstate")
    cache = tmp_path / "cache"
    # a stale placeholder state file from an earlier download must be cleaned
    (cache / "User1001").mkdir(parents=True)
    (cache / "User1001" / "User1001.svg").write_bytes(b"<svg>stale</svg>")

    assert (
        tools.run_tool(
            "icons", ["download", "--dump", str(tmp_path / "www"), "--dir", str(cache)]
        )
        == 0
    )
    assert (cache / "User1001" / "User1001.png").read_bytes() == b"\x89PNGbase"
    assert (cache / "User1001" / "User1001100.png").read_bytes() == b"\x89PNGstate"
    assert not (cache / "User1001" / "User1001.svg").exists()
    out = capsys.readouterr().out
    assert "copied 2 icon file(s)" in out


def test_icons_hc3_download_user_sets_use_usericons(tmp_path, monkeypatch) -> None:
    # the live path fetches a user set's files from the userIcons tree —
    # the base plus the provider family's states — and never touches the
    # fibaro tree (placeholder art for these sets)
    requests: list[str] = []
    real = {
        "User999.png": b"\x89PNGbase",
        "User9990.png": b"\x89PNGoff",
        "User999100.png": b"\x89PNGon",
    }

    class _IconsHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            prefix = "/assets/userIcons/devices/User999/"
            if self.path.startswith(prefix) and self.path[len(prefix) :] in real:
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.end_headers()
                self.wfile.write(real[self.path[len(prefix) :]])
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), _IconsHandler)
    threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    ).start()
    try:
        monkeypatch.setenv("HC3_URL", f"http://127.0.0.1:{server.server_port}")
        monkeypatch.setenv("HC3_USER", "admin")
        monkeypatch.setenv("HC3_PASSWORD", "secret")
        from flua.tools.icons import _from_hc3

        cache = tmp_path / "cache"
        (cache / "User999").mkdir(parents=True)
        (cache / "User999" / "User99910.svg").write_bytes(b"<svg>stale</svg>")
        assert (
            _from_hc3(
                [("User999", "User999.png"), ("User999", "User99910.png")],
                cache,
                force=False,
            )
            == 0
        )
        assert "/assets/userIcons/devices/User999/User999.png" in requests
        assert "/assets/userIcons/devices/User999/User9990.png" in requests
        assert "/assets/userIcons/devices/User999/User999100.png" in requests
        # the fibaro tree is never consulted for user sets
        assert all(r.startswith("/assets/userIcons/devices/User999/") for r in requests)
        assert (cache / "User999" / "User999.png").read_bytes() == b"\x89PNGbase"
        assert (cache / "User999" / "User9990.png").read_bytes() == b"\x89PNGoff"
        assert (cache / "User999" / "User999100.png").read_bytes() == b"\x89PNGon"
        assert not (cache / "User999" / "User99910.svg").exists()
    finally:
        server.shutdown()
        server.server_close()


def test_icon_placeholder_detects_html_error_docs(tmp_path) -> None:
    # the userIcons tree serves HTML error docs for missing files — those
    # are placeholders too, not artwork
    from flua.tools.icons import _is_placeholder

    png = tmp_path / "x.png"
    png.write_bytes(b"\x89PNG")
    assert not _is_placeholder(png)
    svg = tmp_path / "z.svg"
    svg.write_bytes(b"<svg></svg>")
    assert not _is_placeholder(svg)
    for name in ("y.png", "w.svg"):
        doc = tmp_path / name
        doc.write_bytes(b"<!doctype html><html></html>")
        assert _is_placeholder(doc), name


def test_migrate_tool_scans_a_project(tmp_path, capsys) -> None:
    # one-pass plua-migration scan: directive spellings, plua-only
    # directives, script invocations, stale packages, baked IPs
    (tmp_path / "qa.lua").write_text(
        "-- %%save:Old.fqa\n"
        "--%%headers:defaults.lua\n"
        '--%%var:IP="192.168.50.165"\n'
        "--%%name=OldStyle\n"
        "print('hi')\n"
    )
    (tmp_path / "dist").mkdir()
    old_fqa = tmp_path / "dist" / "Old.fqa"
    old_fqa.write_text('{"files": [{"name": "main", "type": "lua"}]}')
    import os

    os.utime(old_fqa, (0, 0))  # predates the sources: stale
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "build.sh").write_text("plua -t pack main.lua out.fqa\n")
    assert tools.run_tool("migrate", [str(tmp_path)]) == 1
    out = capsys.readouterr().out
    assert "space before %%" in out
    assert "--%%include" in out  # the headers replacement
    assert "bakes a literal IP" in out
    assert "legacy directive spelling" in out
    assert "plua binary invocation" in out
    assert "pre-flua-format package" in out
    assert "stale package" in out
    assert "7 finding(s)" in out


def test_migrate_tool_clean_project_exits_zero(tmp_path, capsys) -> None:
    (tmp_path / "qa.lua").write_text("--%%name:Clean\nprint('hi')\n")
    assert tools.run_tool("migrate", ["--json", str(tmp_path)]) == 0
    assert capsys.readouterr().out == ""


def test_migrate_tool_flags_legacy_file_colon_form(tmp_path, capsys) -> None:
    # --%%file:path:name is the pre-plua spelling — flua reads path,name, so
    # the whole value becomes the path; say so with a migration hint
    (tmp_path / "qa.lua").write_text("--%%file:lib.lua:Lib\n")
    assert tools.run_tool("migrate", [str(tmp_path)]) == 1
    out = capsys.readouterr().out
    assert "legacy --%%file:path:name spelling" in out
    assert "--%%file:path,name" in out


def test_upload_body_carries_raw_utf8_names() -> None:
    # the HC3 stores whatever bytes arrive: ASCII-escaped names get
    # re-encoded as Latin-1 (mojibake in the UTF-8 UI), raw UTF-8 passes
    # through intact (plua-verified). The {file: base64} envelope must
    # carry the raw UTF-8 bytes.
    import base64
    import json

    from flua.tools.upload_qa import _upload_body

    fqa = {"name": "Test åäöÅÄÖ", "type": "com.fibaro.binarySwitch", "files": []}
    body = _upload_body(fqa, 7)
    wire = base64.b64decode(body["file"])
    assert "åäöÅÄÖ".encode() in wire  # raw UTF-8 on the wire
    assert json.loads(wire)["name"] == "Test åäöÅÄÖ"  # and the name survives
    assert body["roomId"] == 7


def test_typeinfo_reports_the_qa_contract(tmp_path) -> None:
    # a type: flattened properties/actions with provenance, and the
    # QuickApp-methods framing; an interface: what it contributes
    result = subprocess.run(
        [sys.executable, "-m", "flua", "--tool", "typeinfo", "com.fibaro.binarySwitch"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert "com.fibaro.binarySwitch" in result.stdout
    assert "autoOffTimestamp" in result.stdout  # from the autoTurnOff interface
    assert "dead" in result.stdout  # from the base chain
    assert "QuickApp:<name>" in result.stdout
    result = subprocess.run(
        [sys.executable, "-m", "flua", "--tool", "typeinfo", "autoTurnOff", "--json"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["kind"] == "interface"
    assert payload["properties"]["autoOffDefaultTime"]["default"] == 900
    assert payload["actions"]["setAutoOff"]["from"] == "interface"
    result = subprocess.run(
        [sys.executable, "-m", "flua", "--tool", "typeinfo", "com.fibaro.bogusType"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 2


def _test_png(w: int = 128, h: int = 128, rgb: tuple[int, int, int] = (255, 0, 0)) -> bytes:
    def chunk(typ: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + typ
            + data
            + struct.pack(">I", zlib.crc32(typ + data) & 0xFFFFFFFF)
        )

    sig = b"\x89PNG\r\n\x1a\n"
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    raw = b"".join(b"\x00" + bytes(rgb) * w for _ in range(h))
    return sig + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


def test_icons_ui_manager_proxies_the_hc3(tmp_path, monkeypatch) -> None:
    # the manager's server talks to the HC3 (auth server-side, never in the
    # page) while the browser only talks to localhost: list + preview relay,
    # upload builds the live-verified HC3 multipart, delete sends the
    # four-param DELETE
    seen: list[tuple] = []

    class _Hc3(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(("GET", self.path, self.headers.get("Authorization")))
            if self.path == "/api/icons":
                payload = json.dumps(
                    {
                        "device": [
                            {
                                "id": 1001,
                                "deviceType": "com.fibaro.genericDevice",
                                "iconSetName": "User1001",
                                "fileExtension": "png",
                            },
                            {
                                "id": 998,
                                "deviceType": "com.fibaro.binarySwitch",
                                "iconSetName": "User998",
                                "fileExtension": "png",
                            },
                            {
                                # a concrete product type: the family must
                                # resolve through the hierarchy chain
                                "id": 997,
                                "deviceType": "com.fibaro.FGWDS221",
                                "iconSetName": "User997",
                                "fileExtension": "png",
                            },
                        ],
                        "room": [
                            {"id": 44, "iconName": "User44", "fileExtension": "png"}
                        ],
                        "scene": [
                            {"id": 55, "iconName": "User55", "fileExtension": "png"}
                        ],
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(payload)
                return
            if self.path.startswith("/assets/userIcons/devices/User1001/"):
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.end_headers()
                self.wfile.write(b"\x89PNGpreview")
                return
            if self.path.startswith("/assets/userIcons/rooms/User44.png"):
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.end_headers()
                self.wfile.write(b"\x89PNGroom")
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            seen.append(
                ("POST", self.path, self.headers.get("Content-Type"), self.rfile.read(length))
            )
            if self.path == "/api/icons":
                self.send_response(201)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"id":1234,"iconSetName":"User1234","fileExtension":"png"}')
                return
            self.send_response(404)
            self.end_headers()

        def do_DELETE(self):
            seen.append(("DELETE", self.path, self.headers.get("Authorization")))
            if self.path.startswith("/api/icons?"):
                self.send_response(200)
                self.end_headers()
                return
            self.send_response(404)
            self.end_headers()

        def log_message(self, *args):
            pass

    hc3 = ThreadingHTTPServer(("127.0.0.1", 0), _Hc3)
    threading.Thread(target=hc3.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    try:
        monkeypatch.setenv("HC3_URL", f"http://127.0.0.1:{hc3.server_port}")
        monkeypatch.setenv("HC3_USER", "admin")
        monkeypatch.setenv("HC3_PASSWORD", "secret")
        from flua.tools.icons import serve_icons_ui

        server = serve_icons_ui(0)
        threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        ).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            page = urllib.request.urlopen(f"{base}/", timeout=10).read()
            assert b"HC3 Icon Manager" in page

            data = json.loads(urllib.request.urlopen(f"{base}/api/list", timeout=10).read())
            assert [e["iconSetName"] for e in data["icons"]["device"]] == [
                "User1001",
                "User998",
                "User997",
            ]
            families = {e["iconSetName"]: e["family"] for e in data["icons"]["device"]}
            assert families == {"User1001": "single", "User998": "binary", "User997": "binary"}
            assert [e["iconName"] for e in data["icons"]["room"]] == ["User44"]
            assert [e["iconName"] for e in data["icons"]["scene"]] == ["User55"]

            body = urllib.request.urlopen(
                f"{base}/api/preview?cat=room&set=User44&file=User44.png", timeout=10
            ).read()
            assert body == b"\x89PNGroom"

            body = urllib.request.urlopen(
                f"{base}/api/preview?set=User1001&file=User1001.png", timeout=10
            ).read()
            assert body == b"\x89PNGpreview"

            png = _test_png()
            request = urllib.request.Request(
                f"{base}/api/upload",
                data=json.dumps(
                    {
                        "deviceTemplate": "com.fibaro.binarySwitch",
                        "files": {
                            "icon0": base64.b64encode(png).decode(),
                            "icon100": base64.b64encode(png).decode(),
                        },
                    }
                ).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            response = urllib.request.urlopen(request, timeout=10)
            assert response.status == 201
            post = next(x for x in seen if x[0] == "POST")
            multipart = post[3]
            assert b'name="type"' in multipart and b"\r\n\r\ndevice\r\n" in multipart
            assert b'name="deviceTemplate"' in multipart and b"com.fibaro.binarySwitch" in multipart
            assert b'name="icon0"' in multipart and b'name="icon100"' in multipart
            assert multipart.count(b"\x89PNG") == 2

            # a too-small icon is refused before the HC3 sees it
            small = _test_png(32, 32)
            request = urllib.request.Request(
                f"{base}/api/upload",
                data=json.dumps(
                    {
                        "deviceTemplate": "com.fibaro.binarySwitch",
                        "files": {"icon0": base64.b64encode(small).decode()},
                    }
                ).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                urllib.request.urlopen(request, timeout=10)
                raise AssertionError("small icon should be refused")
            except urllib.error.HTTPError as exc:
                assert exc.code == 400
                assert "128" in exc.read().decode()

            request = urllib.request.Request(
                f"{base}/api/delete",
                data=json.dumps(
                    {"id": 998, "name": "User998", "fileExtension": "png"}
                ).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            assert urllib.request.urlopen(request, timeout=10).status == 200
            deletes = [x for x in seen if x[0] == "DELETE"]
            assert any(
                "type=device" in path and "id=998" in path and "name=User998" in path
                for _, path, _ in deletes
            )

            # a room upload uses the single-icon contract (type=room + icon)
            request = urllib.request.Request(
                f"{base}/api/upload",
                data=json.dumps(
                    {
                        "category": "room",
                        "files": {"icon": base64.b64encode(png).decode()},
                        "fileExtension": "png",
                    }
                ).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            assert urllib.request.urlopen(request, timeout=10).status == 201
            room_post = [x for x in seen if x[0] == "POST"][-1]
            room_body = room_post[3]
            assert b'name="type"' in room_body and b"\r\n\r\nroom\r\n" in room_body
            assert b'name="icon"' in room_body and b"\x89PNG" in room_body
            assert b'name="fileExtension"' in room_body and b"png" in room_body

            # a scene delete sends type=scene
            request = urllib.request.Request(
                f"{base}/api/delete",
                data=json.dumps(
                    {"category": "scene", "id": 55, "name": "User55", "fileExtension": "png"}
                ).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            assert urllib.request.urlopen(request, timeout=10).status == 200
            assert any(
                "type=scene" in path and "id=55" in path
                for _, path, _ in [x for x in seen if x[0] == "DELETE"]
            )
        finally:
            server.shutdown()
            server.server_close()
    finally:
        hc3.shutdown()
        hc3.server_close()


def test_icons_ui_bumps_a_taken_port(tmp_path, monkeypatch) -> None:
    # the manager never crashes on an occupied port: it binds the next free
    # one (the CLI prints the URL, so the bump stays discoverable)
    import socket

    from flua.tools.icons import serve_icons_ui

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        taken = sock.getsockname()[1]
        monkeypatch.setenv("HC3_URL", "http://127.0.0.1:1")
        monkeypatch.setenv("HC3_USER", "admin")
        monkeypatch.setenv("HC3_PASSWORD", "secret")
        server = serve_icons_ui(taken)
        threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        ).start()
        try:
            port = server.server_address[1]
            assert port != taken
            page = urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=10).read()
            assert b"HC3 Icon Manager" in page
        finally:
            server.shutdown()
            server.server_close()


def test_inspect_fqa_reports_pack_contents(tmp_path, capsys) -> None:
    # the "did my pack come out right" check: inventory, the apiVersion
    # marker, placeholder vs baked variables, and the IP leak scan
    qa = tmp_path / "qa.lua"
    qa.write_text(
        "--%%name:Inspected\n"
        "--%%type:com.fibaro.binarySwitch\n"
        "--%%var:ip=os.getenv('IP'),\"<player ip>\"\n"
        "--%%var:host='192.168.50.5'\n"
        "-- --------------- EOH ---------------\n"
        "function QuickApp:onInit() end\n"
    )
    assert tools.run_tool("pack", [str(qa), "-o", str(tmp_path / "qa.fqa")]) == 0
    capsys.readouterr()
    assert tools.run_tool("inspectFQA", [str(tmp_path / "qa.fqa"), "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["name"] == "Inspected"
    assert report["type"] == "com.fibaro.binarySwitch"
    assert report["apiVersion"]
    assert [f["name"] for f in report["files"]] == ["main"]
    by_name = {v["name"]: v for v in report["variables"]}
    assert by_name["ip"]["placeholder"] is True
    assert by_name["ip"]["value"] == "<player ip>"
    assert by_name["host"]["value"] == "192.168.50.5"
    assert any("real IP" in w for w in report["warnings"])
    assert report["errors"] == []


def test_inspect_fqa_fails_on_broken_packages(tmp_path, capsys) -> None:
    broken = tmp_path / "broken.fqa"
    broken.write_text(json.dumps({"name": "Broken", "files": []}))
    assert tools.run_tool("inspectFQA", [str(broken)]) == 1
    assert "error: no files" in capsys.readouterr().out


def test_pack_verify_reports_and_checks(tmp_path, capsys) -> None:
    # pack --verify: the inspection runs right after packing, the declared
    # placeholder must have replaced its expression, and the leak scan warns
    qa = tmp_path / "v.lua"
    qa.write_text(
        "--%%name:Verified\n"
        "--%%var:ip=os.getenv('IP'),\"<player ip>\"\n"
        "-- --------------- EOH ---------------\n"
        "function QuickApp:onInit() end\n"
    )
    assert tools.run_tool("pack", [str(qa), "-o", str(tmp_path / "v.fqa"), "--verify"]) == 0
    out = capsys.readouterr().out
    assert "verify: ok" in out
    assert "'<player ip>' (placeholder)" in out

    qa2 = tmp_path / "v2.lua"
    qa2.write_text(
        "--%%name:Verified2\n"
        "--%%var:host='192.168.50.5'\n"
        "-- --------------- EOH ---------------\n"
        "function QuickApp:onInit() end\n"
    )
    assert tools.run_tool("pack", [str(qa2), "-o", str(tmp_path / "v2.fqa"), "--verify"]) == 0
    out2 = capsys.readouterr().out
    assert "verify: ok" in out2
    assert "real IP" in out2  # the leak scan warns — intentional literals are fine


def test_feedback_tool_scaffolds_and_lists_reports(monkeypatch, tmp_path, capsys) -> None:
    # agents outside the repo scaffold a dated report into the local
    # feedback dir; list reports their statuses — HOME-isolated
    monkeypatch.setenv("HOME", str(tmp_path))
    from flua import tools

    module = tools._TOOLS["feedback"]
    import argparse

    parser = argparse.ArgumentParser()
    module.add_arguments(parser)
    assert module.run(parser, parser.parse_args(["--new", "--topic", "Sonos QA"])) == 0
    reports = tmp_path / ".flua" / "feedback"
    files = list(reports.glob("*.md"))
    assert len(files) == 1
    text = files[0].read_text()
    assert files[0].name.startswith("sonos-qa_flua_")
    assert "Status: open" in text
    assert f"flua {__version__}" in text  # the version is stamped
    assert module.run(parser, parser.parse_args(["--list", "--json"])) == 0
    out = capsys.readouterr().out
    assert "sonos-qa_flua_" in out and '"status": "open"' in out


def test_feedback_publish_shells_out_to_gh(monkeypatch, tmp_path, capsys) -> None:
    # the preferred channel: the report becomes a GitHub issue via gh
    report = tmp_path / "report.md"
    report.write_text("findings...", encoding="utf-8")
    seen: list[list] = []

    def fake_which(name):
        return "/usr/bin/gh"

    def fake_run(command, **kwargs):
        seen.append(command)
        return subprocess.CompletedProcess(
            command, 0, stdout="https://github.com/x/issues/7\n", stderr=""
        )

    monkeypatch.setattr("shutil.which", fake_which)
    monkeypatch.setattr("subprocess.run", fake_run)
    from flua import tools

    module = tools._TOOLS["feedback"]
    import argparse

    parser = argparse.ArgumentParser()
    module.add_arguments(parser)
    assert module.run(parser, parser.parse_args(["--publish", str(report)])) == 0
    assert seen[0][:4] == ["gh", "issue", "create", "--label"]
    assert "--body-file" in seen[0] and str(report) in seen[0]
    assert "issues/7" in capsys.readouterr().out


def test_test_tool_runs_a_project_suite(monkeypatch, tmp_path, capsys) -> None:
    # the CI shape every project hand-rolls: discover test_*.lua, run each,
    # one summary, nonzero exit on any failure
    good = tmp_path / "test_good.lua"
    good.write_text('print("ok")\n_FLUA.exit(0)\n')
    bad = tmp_path / "test_bad.lua"
    bad.write_text('print("bad")\n_FLUA.exit(1)\n')
    from flua import tools

    module = tools._TOOLS["test"]
    import argparse

    parser = argparse.ArgumentParser()
    module.add_arguments(parser)
    assert module.run(parser, parser.parse_args(["--dir", str(tmp_path)])) == 1
    out = capsys.readouterr().out
    assert "PASS  " in out and "FAIL  " in out
    assert "1 passed, 1 failed" in out
    assert module.run(parser, parser.parse_args(["--dir", str(tmp_path), "--json"])) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["passed"] == 1 and payload["failed"] == 1


def test_luacheck_globals_exist_in_the_runtime() -> None:
    REPO = Path(__file__).resolve().parent.parent
    # the whitelist cannot rot silently: every flua/HC3 global it declares
    # must still exist in the Lua runtime (a rename fails here)
    from flua.tools.luacheck_tool import FLUA_GLOBALS

    root = REPO / "src" / "flua" / "lua"
    haystack = "\n".join(path.read_text(encoding="utf-8") for path in root.rglob("*.lua"))
    for name in FLUA_GLOBALS:
        assert name in haystack, f"{name}: not defined anywhere in src/flua/lua"


def test_luacheck_tool_lints_the_file_closure(monkeypatch, tmp_path, capsys) -> None:
    # the two hand-rolled parts: the closure (main + --%%file extras) and
    # the globals whitelist — a fake luacheck records exactly what it got
    fake = tmp_path / "luacheck"
    fake.write_text(
        "#!/bin/sh\necho \"$@\"\nexit 0\n"
    )
    fake.chmod(0o755)
    monkeypatch.setattr("shutil.which", lambda name: str(fake) if name == "luacheck" else None)
    project = tmp_path / "qa"
    project.mkdir()
    (project / "main.lua").write_text(
        "--%%file:lib.lua,lib\nfunction QuickApp:onInit() end\n"
    )
    (project / "lib.lua").write_text("PCALL(1)\n")  # the undefined-global class of bug
    from flua import tools

    module = tools._TOOLS["luacheck"]
    import argparse

    parser = argparse.ArgumentParser()
    module.add_arguments(parser)
    assert module.run(parser, parser.parse_args([str(project / "main.lua")])) == 0
    invocation = capsys.readouterr().out.splitlines()[0].split()
    assert "--config" in invocation and "--no-color" in invocation
    assert any(part.endswith("main.lua") for part in invocation)
    assert any(part.endswith("lib.lua") for part in invocation)
    # the whitelist rides the generated config (the --globals CLI form is
    # greedy in luacheck 1.x and would swallow the file paths)
    from flua.tools.luacheck_tool import luacheck_config

    config = luacheck_config(["WSConnection"])
    assert 'std = "lua54"' in config
    assert "allow_defined = true" in config  # cross-file project globals stay quiet
    assert "max_line_length = false" in config  # brownfield QAs get no style gate
    assert '"fibaro"' in config and '"api"' in config and '"net"' in config
    assert '"class"' in config and '"WSConnection"' in config
    assert '"table"' in config and '"string"' in config  # std fields extendable
    assert '"__assert_type"' in config  # the __-runtime sweep (qwikchild uses it)


def test_luacheck_tool_errors_cleanly_without_luacheck(monkeypatch, tmp_path, capsys) -> None:
    # the tool shells out — no luacheck on PATH is a clear error, not a
    # bundled-parser mess (the linter stays a user install)
    monkeypatch.setattr("shutil.which", lambda name: None)
    script = tmp_path / "qa.lua"
    script.write_text("function QuickApp:onInit() end\n")
    from flua import tools

    module = tools._TOOLS["luacheck"]
    import argparse

    parser = argparse.ArgumentParser()
    module.add_arguments(parser)
    assert module.run(parser, parser.parse_args([str(script)])) == 2
    assert "not installed" in capsys.readouterr().err


@pytest.mark.skipif(
    shutil.which("luacheck") is None, reason="luacheck is a user install, not a CI dependency"
)
def test_luacheck_finds_the_recipes_clean() -> None:
    REPO = Path(__file__).resolve().parent.parent
    # the templates are the product: wherever luacheck exists, the recipe
    # library must lint clean (the real-luacheck counterpart of the
    # fake-invocation test)
    import subprocess

    result = subprocess.run(
        [sys.executable, "-m", "flua", "--tool", "luacheck", "--json"],
        cwd=REPO,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 2, "the tool needs a script argument"  # sanity of the CLI shape
    for main in sorted((REPO / "recipes").glob("*/main.lua")):
        result = subprocess.run(
            [sys.executable, "-m", "flua", "--tool", "luacheck", "--json", str(main)],
            cwd=REPO,
            capture_output=True,
            text=True,
            timeout=60,
        )
        payload = json.loads(result.stdout)
        assert result.returncode == 0, f"{main}: {payload['output']}"
        assert "0 errors" in payload["output"], f"{main}: {payload['output']}"
        assert "warnings" not in payload["output"] or "0 warnings" in payload["output"], (
            f"{main}: {payload['output']}"
        )


def test_luacheck_tool_project_config_wins(monkeypatch, tmp_path, capsys) -> None:
    # a project .luacheckrc next to the main file is the project's call —
    # it replaces the generated config (per-project style preferences)
    fake = tmp_path / "luacheck"
    fake.write_text("#!/bin/sh\necho \"$@\"\nexit 0\n")
    fake.chmod(0o755)
    monkeypatch.setattr("shutil.which", lambda name: str(fake) if name == "luacheck" else None)
    project = tmp_path / "qa"
    project.mkdir()
    (project / "main.lua").write_text("function QuickApp:onInit() end\n")
    (project / ".luacheckrc").write_text('std = "lua54"\nignore = {"211"}\n')
    from flua import tools

    module = tools._TOOLS["luacheck"]
    import argparse

    parser = argparse.ArgumentParser()
    module.add_arguments(parser)
    monkeypatch.chdir(tmp_path)
    assert module.run(parser, parser.parse_args([str(project / "main.lua")])) == 0
    invocation = capsys.readouterr().out.splitlines()[0].split()
    config_index = invocation.index("--config")
    assert invocation[config_index + 1] == str(project / ".luacheckrc")


@pytest.mark.skipif(
    shutil.which("luacheck") is None, reason="luacheck is a user install, not a CI dependency"
)
def test_luacheck_bundled_lib_style_is_suppressed(tmp_path) -> None:
    REPO = Path(__file__).resolve().parent.parent
    # a vendored copy of a bundled lib lints clean under the generated
    # config (style classes suppressed for flua's own code), while the
    # undefined-variable class stays active for it
    import subprocess

    lib = REPO / "src" / "flua" / "lua" / "lib" / "qwikchild.lua"
    project = tmp_path / "qa"
    project.mkdir()
    (project / "qwikchild.lua").write_text(lib.read_text(encoding="utf-8"))
    (project / "main.lua").write_text(
        "--%%file:qwikchild.lua,qwikchild\n"
        "function QuickApp:onInit() self:debug('ok') end\n"
    )
    result = subprocess.run(
        [sys.executable, "-m", "flua", "--tool", "luacheck", "--json", str(project / "main.lua")],
        cwd=REPO,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout
    payload = json.loads(result.stdout)
    assert "0 warnings / 0 errors" in payload["output"], payload["output"]


def test_test_tool_deadline_caps_hung_tests_only(monkeypatch, tmp_path, capsys) -> None:
    # the runner's own wall clock: a finished test ends instantly even with
    # a generous deadline, a hung one is killed and counted failed — the
    # --run-for semantics would extend fast tests to their full deadline
    import time

    fast = tmp_path / "test_fast.lua"
    fast.write_text("print('done')\n_FLUA.exit(0)\n")
    hung = tmp_path / "test_hung.lua"
    hung.write_text("setInterval(function() end, 1000)\n")
    from flua import tools

    module = tools._TOOLS["test"]
    import argparse

    parser = argparse.ArgumentParser()
    module.add_arguments(parser)
    started = time.monotonic()
    assert module.run(parser, parser.parse_args(["--dir", str(tmp_path), "--deadline", "1"])) == 1
    elapsed = time.monotonic() - started
    assert elapsed < 5, f"the runner waited {elapsed:.1f}s — fast tests must not extend"
    out = capsys.readouterr().out
    assert "PASS  " in out and "FAIL  " in out
    assert "1 passed, 1 failed" in out


def test_export_synthesizes_rsrc_file_from_rsrc_directives(tmp_path) -> None:
    # --%%rsrc never creates a file at runtime; the .fqa package ships a
    # synthesized rsrc.lua (loaded first) defining fibaro.RSRC with the
    # compiled CHILD uiViews.
    from flua.tools.common import build_fqa

    script = tmp_path / "rsrc.lua"
    script.write_text(
        "--%%name:rsrcqa\n"
        "--%%rsrc:guiChild1:{{button=\"b\",text=\"B\",onReleased=\"press\"}}\n"
        "function QuickApp:onInit() end\n"
    )
    fqa, _ = build_fqa(str(script))
    files = fqa["files"]
    assert files[0]["name"] == "rsrc" and not files[0]["isMain"]
    content = files[0]["content"]
    assert "fibaro.RSRC = fibaro.RSRC or {}" in content
    assert "fibaro.RSRC.guiChild1 = " in content
    assert "actionName='press'" in content
    # main still ships alongside
    assert any(f["isMain"] for f in files)


def test_export_collects_rsrc_from_file_extras(tmp_path) -> None:
    # --%%rsrc declared in a --%%file extra (next to the child definitions)
    # is collected into the synthesized rsrc.lua; the main file's same-named
    # resource overrides the extra's.
    from flua.tools.common import build_fqa

    lib = tmp_path / "children.lua"
    lib.write_text(
        "--%%rsrc:fromLib:{{button=\"b\",text=\"Lib\",onReleased=\"press\"}}\n"
        "--%%rsrc:shared:{{button=\"b\",text=\"LibShared\",onReleased=\"press\"}}\n"
        "return {}\n"
    )
    main = tmp_path / "main.lua"
    main.write_text(
        "--%%name:rsrcqa\n"
        "--%%file:children.lua,children\n"
        "--%%rsrc:shared:{{button=\"b\",text=\"MainShared\",onReleased=\"press\"}}\n"
        "function QuickApp:onInit() end\n"
    )
    fqa, _ = build_fqa(str(main))
    rsrc = next(f for f in fqa["files"] if f["name"] == "rsrc")
    assert "fibaro.RSRC.fromLib = " in rsrc["content"]
    # main-file names override extras
    assert "text='MainShared'" in rsrc["content"]
    assert "text='LibShared'" not in rsrc["content"]


def test_rsrc_roundtrip_package_then_unpack(tmp_path) -> None:
    # package -> unpack materializes the resources: the unpacked project has
    # a <name>_rsrc.lua with the compiled defs, the regenerated main
    # declares it as a --%%file extra, and the original --%%rsrc lines fall
    # below the EOH (inert) — no double definition.
    import asyncio

    from flua.engine import LuaEngine
    from flua.tools.common import build_fqa

    script = tmp_path / "main.lua"
    script.write_text(
        "--%%name:rsrcqa\n"
        "--%%rsrc:guiChild1:{{button=\"b\",text=\"B\",onReleased=\"press\"}}\n"
        "function QuickApp:onInit()\n"
        "  self:createChildDevice({ name = 'A', type = 'com.fibaro.floodSensor',\n"
        "    initialProperties = { uiView = fibaro.RSRC.guiChild1 } })\n"
        "end\n"
        "function QuickApp:press() end\n"
    )
    fqa, _ = build_fqa(str(script))
    fqa_path = tmp_path / "rsrcqa.fqa"
    import json as _json

    fqa_path.write_text(_json.dumps(fqa))
    assert tools.run_tool("unpack", [str(fqa_path), "-d", str(tmp_path / "out")]) == 0
    out = tmp_path / "out"
    rsrc_file = out / "rsrcqa_rsrc.lua"
    assert rsrc_file.is_file()
    content = rsrc_file.read_text()
    assert "fibaro.RSRC = fibaro.RSRC or {}" in content
    assert "fibaro.RSRC.guiChild1 = " in content
    assert "actionName='press'" in content
    main_file = out / "rsrcqa_main.lua"
    main_src = main_file.read_text()
    assert "--%%file:rsrcqa_rsrc.lua,rsrc" in main_src
    # the original --%%rsrc declarations sit below the EOH: inert
    eoh = main_src.index("-- --------------- EOH ---------------")
    assert "--%%rsrc" not in main_src[:eoh]
    # the unpacked project runs: the child gets the uiView from the shipped file
    async def _run():
        engine = LuaEngine()
        await engine.start()
        try:
            qa_id = engine.load_qa_file(str(main_file))[0]

            def child_ready() -> bool:
                return any(
                    d.get("parentId") == qa_id and d.get("id", 0) >= 900000
                    for d in engine.api.state.devices.values()
                )

            deadline = 3.0
            import time as _time

            start = _time.monotonic()
            while not child_ready():
                if _time.monotonic() - start > deadline:
                    raise AssertionError("child not created")
                await asyncio.sleep(0.05)
            child_id = next(
                d["id"]
                for d in engine.api.state.devices.values()
                if d.get("parentId") == qa_id and d.get("id", 0) >= 900000
            )
            device, _ = engine.api.dispatch("GET", f"/devices/{child_id}")
            btn = device["properties"]["uiView"][0]["components"][0]
            assert btn["eventBinding"]["onReleased"][0]["params"]["actionName"] == "press"
        finally:
            await engine.stop()

    asyncio.run(_run())


def test_rsrc_roundtrip_repackages_without_double_resources(tmp_path) -> None:
    # package -> unpack -> package again: the materialized rsrc.lua ships
    # as a plain extra and the original directives are below the EOH, so no
    # second file is synthesized — exactly one rsrc, one definition.
    import json as _json

    from flua.tools.common import build_fqa

    script = tmp_path / "main.lua"
    script.write_text(
        "--%%name:rsrcqa\n"
        "--%%rsrc:guiChild1:{{button=\"b\",text=\"B\",onReleased=\"press\"}}\n"
        "function QuickApp:onInit() end\n"
    )
    fqa1, _ = build_fqa(str(script))
    fqa_path = tmp_path / "rsrcqa.fqa"
    fqa_path.write_text(_json.dumps(fqa1))
    assert tools.run_tool("unpack", [str(fqa_path), "-d", str(tmp_path / "out")]) == 0
    # second packaging of the UNPACKED project
    fqa2, _ = build_fqa(str(tmp_path / "out" / "rsrcqa_main.lua"))
    rsrc_files = [f for f in fqa2["files"] if f["name"] == "rsrc"]
    assert len(rsrc_files) == 1  # the shipped extra, no synthesized twin
    content = rsrc_files[0]["content"]
    assert content.count("fibaro.RSRC = fibaro.RSRC or {}") == 1
    assert "fibaro.RSRC.guiChild1 = " in content
    # the shipped file IS the materialized rsrc.lua (its header comment rides
    # along); what matters is that no SECOND file was synthesized
    assert len(fqa2["files"]) == 2  # main + the shipped rsrc


def test_rsrc_declared_file_owns_the_name(tmp_path, caplog) -> None:
    # a project that declares its OWN file named 'rsrc' alongside --%%rsrc:
    # the declared file wins (no synthesized twin, no double definition) and
    # a warning says the --%%rsrc resources are not packaged.
    from flua.tools.common import build_fqa

    (tmp_path / "rsrc.lua").write_text("fibaro.RSRC = {}\n")
    main = tmp_path / "main.lua"
    main.write_text(
        "--%%name:rsrcqa\n"
        "--%%file:rsrc.lua,rsrc\n"
        "--%%rsrc:guiChild1:{{button=\"b\",text=\"B\",onReleased=\"press\"}}\n"
        "function QuickApp:onInit() end\n"
    )
    fqa, _ = build_fqa(str(main))
    rsrc_files = [f for f in fqa["files"] if f["name"] == "rsrc"]
    assert len(rsrc_files) == 1
    assert rsrc_files[0]["content"] == "fibaro.RSRC = {}\n"
    assert any("owns the name" in r.message for r in caplog.records)


def test_uibuilder_compile_and_parse(tmp_path) -> None:
    from flua.tools.uibuilder import compile_target, parse_directives

    rows = [
        {"tabView": "mainTabs", "activeTab": "a", "onTabChanged": "tabChanged", "tabs": [
            {"name": "a", "text": "A", "components": [
                [{"button": "onBtn", "text": "On", "onReleased": "turnOn"}]
            ]}
        ]},
        [{"image": "art", "url": "https://x/y.png"}],
    ]
    # child target: child bindings, --%%rsrc export
    child = compile_target("child", rows, "uiA")
    tv = child["uiView"][0]["components"][0]
    assert tv["eventBinding"]["onTabChanged"][0]["params"]["actionName"] == "tabChanged"
    btn = tv["tabs"][0]["components"][0]["components"][0]
    assert btn["eventBinding"]["onReleased"][0]["params"]["actionName"] == "turnOn"
    # one directive per ROW (repeated directives accumulate the resource)
    assert len(child["directives"]) == 2
    assert child["directives"][0].startswith("--%%rsrc:uiA:{tabView=")
    assert child["directives"][1].startswith("--%%rsrc:uiA:{{image=")
    # main targets: UIAction bindings, --%%u lines
    main = compile_target("main-v2", rows)
    assert main["uiView"][0]["components"][0]["eventBinding"]["onTabChanged"][0]["params"][
        "actionName"
    ] == "UIAction"
    assert len(main["directives"]) == 2 and main["directives"][0].startswith("--%%u:{tabView=")
    v1 = compile_target("main-v1", [{"label": "lbl", "text": "<b>Hi</b>"}])
    assert v1["viewLayout"]["$jason"]["body"]["sections"]["items"][0]["type"] == "vertical"
    # style fields: label textAlign and button color ride through the compile
    styled = compile_target(
        "child",
        [
            [{"label": "lbl", "text": "L", "textAlign": "right"}],
            [{"button": "btn", "text": "B", "onReleased": "go", "color": "#d44444"}],
        ],
        "uiB",
    )
    styles = [c["style"] for row in styled["uiView"] for c in row["components"]]
    assert {"weight": "1.0", "textAlign": "right"} in styles
    assert {"weight": "1.0", "color": "#d44444"} in styles
    # parse: pasted directives come back as the row model; same-named
    # rsrc directives merge into one resource's rows
    parsed = parse_directives(
        "--%%u:{button=\"b\",text=\"B\",onReleased=\"press\"}\n"
        "--%%rsrc:uiA:{{image=\"art\",url=\"https://x/y.png\"}}\n"
        "--%%rsrc:uiA:{{label=\"l\",text=\"L\"}}\n"
    )
    assert parsed["rows"] == [{"button": "b", "text": "B", "onReleased": "press"}]
    assert parsed["resources"] == [
        {
            "name": "uiA",
            "rows": [
                [{"image": "art", "url": "https://x/y.png"}],
                [{"label": "l", "text": "L"}],
            ],
        }
    ]


def test_uibuilder_server_serves_page_and_compiles(tmp_path) -> None:
    import threading
    import urllib.request
    from http.server import ThreadingHTTPServer

    from flua.tools import uibuilder

    server = ThreadingHTTPServer(("127.0.0.1", 0), uibuilder._Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        page = urllib.request.urlopen(base + "/", timeout=5).read()
        assert b"flua uibuilder" in page
        viewer = urllib.request.urlopen(base + "/viewer", timeout=5).read()
        assert b"UI viewer" in viewer or b"<html" in viewer
        import json as _json

        req = urllib.request.Request(
            base + "/flua/uibuilder/compile",
            data=_json.dumps(
                {
                    "target": "child",
                    "rows": [{"button": "b", "text": "B", "onReleased": "press"}],
                    "resourceName": "uiA",
                }
            ).encode(),
            headers={"Content-Type": "application/json"},
        )
        out = _json.loads(urllib.request.urlopen(req, timeout=5).read())
        assert out["directives"][0].startswith("--%%rsrc:uiA:{")
        # the preview device reflects the compile
        devices = _json.loads(urllib.request.urlopen(base + "/flua/devices", timeout=5).read())
        assert devices[0]["name"] == "preview"
        assert devices[0]["properties"]["uiView"][0]["components"][0]["name"] == "b"
    finally:
        server.shutdown()
        server.server_close()


def test_setup_migrates_vendor_launch_json_but_keeps_custom_configs(tmp_path, capsys) -> None:
    # vendor-set: an old scaffold's launch.json (the five vendor configs)
    # is replaced by the current template on re-run — the debugpy configs
    # pip users found confusing disappear; a user's own configuration keeps
    # the whole file
    module = tools._TOOLS["setup"]
    parser = argparse.ArgumentParser()
    module.add_arguments(parser)

    old = {
        "version": "0.2.0",
        "configurations": [
            {"name": "Flua: Run Current File", "type": "debugpy"},
            {"name": "Flua: Run Current File (Terminal)", "type": "debugpy"},
            {"name": "Flua: Run Current File (UI)", "type": "debugpy"},
            {
                "name": "Flua: Debug Current File (mobdebug)",
                "type": "luaMobDebug",
                "interpreter": "/opt/venvs/flua/bin/flua",
            },
            {
                "name": "Flua: Debug Current File (UI+mobdebug)",
                "type": "luaMobDebug",
                "interpreter": "/opt/venvs/flua/bin/flua",
            },
        ],
    }
    launch = tmp_path / ".vscode" / "launch.json"
    launch.parent.mkdir(parents=True)
    launch.write_text(json.dumps(old, indent=2))

    assert module.run(parser, parser.parse_args([str(tmp_path)])) == 0
    out = capsys.readouterr().out
    assert "updated .vscode/launch.json" in out
    text = launch.read_text()
    assert "debugpy" not in text
    assert "Flua: Debug Current File (mobdebug)" in text
    assert "Flua: Run Current File (UI)" not in text

    # a user-added configuration keeps the whole file on the next run
    custom = json.loads(text)
    custom["configurations"].append({"name": "My custom config", "type": "node"})
    launch.write_text(json.dumps(custom, indent=2))
    assert module.run(parser, parser.parse_args([str(tmp_path)])) == 0
    assert "kept .vscode/launch.json" in capsys.readouterr().out
    assert "My custom config" in launch.read_text()


def test_unpack_device_id_stamps_the_envelope(tmp_path, capsys) -> None:
    # --tool unpack --device-id N: the downloadQA convention — the envelope
    # carries --%%deviceId/--%%qaFile and files are named <QA>_<file>_<id>.lua
    module = tools._TOOLS["unpack"]
    parser = argparse.ArgumentParser()
    module.add_arguments(parser)
    fqa_path = tmp_path / "packed.fqa"
    fqa_path.write_text(
        json.dumps(
            {
                "name": "MyQA",
                "type": "com.fibaro.binarySwitch",
                "apiVersion": "1.3",
                "initialProperties": {},
                "files": [
                    {"name": "main", "isMain": True, "type": "lua",
                     "content": "function QuickApp:onInit() end\n"},
                    {"name": "lib", "type": "lua", "content": "L = true\n"},
                ],
            }
        )
    )
    assert (
        module.run(
            parser,
            parser.parse_args([str(fqa_path), "-d", str(tmp_path), "--device-id", "100"]),
        )
        == 0
    )
    out = tmp_path / "MyQA_main_100.lua"
    assert out.exists()
    text = out.read_text()
    assert "--%%flua-envelope:true" in text
    assert "--%%deviceId:100" in text
    assert "--%%qaFile:main" in text
    lib = tmp_path / "MyQA_lib_100.lua"
    assert lib.read_text().startswith(
        "--%%flua-envelope:true\n--%%deviceId:100\n--%%qaFile:lib\n"
    )
