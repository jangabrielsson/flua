"""M3: the remote HC3 backend — hybrid routing and the auth-lockout guard.

Tests run against a local mock HC3 (a threaded HTTP server), never a real
controller.
"""

import asyncio
import base64
import json
import logging
import os
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

pytest.importorskip("lupa")

from support import spawn_for_ctrl_c

from flua.engine import LuaEngine

pytestmark = pytest.mark.slow  # real wall-clock waits (sleeps, settles, timeouts)

REPO_ROOT = Path(__file__).resolve().parent.parent

GOOD_CREDS = "Basic " + base64.b64encode(b"admin:secret").decode()


async def _wait_until(predicate, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition not met within timeout")
        await asyncio.sleep(0.01)


async def _wait_for_output(capsys, needle: str, timeout: float = 5.0) -> str:
    """Poll capsys until needle appears; returns the accumulated output (the
    accumulator owns capsys from here on — read it instead of capsys)."""
    seen = ""
    deadline = time.monotonic() + timeout
    while needle not in seen:
        if time.monotonic() > deadline:
            raise AssertionError(f"{needle!r} not seen; output so far:\n{seen}")
        await asyncio.sleep(0.01)
        seen += capsys.readouterr().out
    return seen


class _MockHc3(BaseHTTPRequestHandler):
    """A tiny HC3: settings info, one device (id 45), basic-auth enforced."""

    requests_seen: list[str] = []
    refresh_events_sent = False  # serve the event feed exactly once per run
    refresh_polls = 0
    auth_all = False  # when set, every endpoint requires valid basic auth
    hold_refresh = 0.0  # hold the refreshStates response this many seconds (SIGINT tests)
    uploaded: list[dict] = []  # decoded .fqa packages (POST /quickApp)
    file_updates: list[tuple[int, list]] = []  # (qa_id, files) for PUT /quickApp/{id}/files
    files: dict[int, list] = {}  # qa_id -> [{name, type, isMain, isOpen, content}]
    file_posts: list[tuple[int, dict]] = []  # (qa_id, body) for POST /quickApp/{id}/files
    file_deletes: list[tuple[int, str]] = []  # (qa_id, name) for DELETE
    export_post_rejects = False  # bodyless export POSTs get 400 (real-HC3 behavior)
    device_delay = 0.0  # hold /api/devices/45 this many seconds (async-dispatch tests)

    def _read_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        if not raw:
            return None
        try:
            return json.loads(raw)
        except ValueError:
            return raw.decode()

    def _send_json(self, data, status: int = 200) -> None:
        payload = json.dumps(data).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(payload)
        except OSError:
            pass  # the client gave up (e.g. killed by SIGINT mid-poll)

    def _authed(self) -> bool:
        return self.headers.get("Authorization") == GOOD_CREDS

    def do_GET(self):
        type(self).requests_seen.append(self.path)
        if self.path == "/api/devices/1":
            if not self._authed():
                self._send_json({"error": "unauthorized"}, 401)
                return
            self._send_json(
                {
                    "id": 1,
                    "name": "hc3-controller",
                    "type": "com.fibaro.hc3",
                    "properties": {"someReal": 7},
                }
            )
            return
        if self.path == "/api/home":
            if not self._authed():
                self._send_json({"error": "unauthorized"}, 401)
                return
            self._send_json({"currency": "SEK", "hcName": "hc3-home"})
            return
        if self.path == "/api/settings/location":
            if not self._authed():
                self._send_json({"error": "unauthorized"}, 401)
                return
            self._send_json({"latitude": 59.31, "longitude": 18.06})
            return
        if self.path == "/api/icons":
            # the live icon library: the captured catalog plus a custom
            # User set (uploadExternalIconSet) the catalog does not know
            if not self._authed():
                self._send_json({"error": "unauthorized"}, 401)
                return
            self._send_json(
                {
                    "device": [
                        {
                            "id": 300,
                            "deviceType": "com.fibaro.binarySwitch",
                            "iconSetName": "ButtonSwitchV2",
                            "fileExtension": "svg",
                        },
                        {
                            "id": 999,
                            "deviceType": "com.fibaro.genericDevice",
                            "iconSetName": "User999",
                            "fileExtension": "svg",
                        },
                        {
                            "id": 998,
                            "deviceType": "com.fibaro.binarySwitch",
                            "iconSetName": "User998",
                            "fileExtension": "png",
                        },
                    ]
                }
            )
            return
        if (
            self.path == "/api/alarms/v1/partitions"
            or self.path == "/api/alarms/v1/partitions/breached"
        ):
            if not self._authed():
                self._send_json({"error": "unauthorized"}, 401)
                return
            if self.path.endswith("/breached"):
                self._send_json([])
                return
            self._send_json(
                [{"id": 2, "name": "Zone2", "breached": False, "armed": False}]
            )
            return
        if self.path == "/api/rooms":
            if not self._authed():
                self._send_json({"error": "unauthorized"}, 401)
                return
            self._send_json([{"id": 1, "name": "hc3-room"}])
            return
        if self.path == "/api/globalVariables":
            if not self._authed():
                self._send_json({"error": "unauthorized"}, 401)
                return
            self._send_json([{"name": "hc3Global", "value": "42"}])
            return
        if self.path == "/api/scenes":
            if not self._authed():
                self._send_json({"error": "unauthorized"}, 401)
                return
            self._send_json([{"id": 5, "name": "hc3-scene", "running": False}])
            return
        if self.path == "/api/plugins":
            if not self._authed():
                self._send_json({"error": "unauthorized"}, 401)
                return
            # the HC3's real /plugins shape (live-verified 5.221): the
            # plugin-type catalog, not a device list
            self._send_json(
                {
                    "installed": [{"name": "hc3-plugin", "predefined": True}],
                    "all": {"types": []},
                }
            )
            return
        if self.path.startswith("/api/devices/45"):
            if not self._authed():
                self._send_json({"error": "unauthorized"}, 401)
                return
            if type(self).device_delay:
                time.sleep(type(self).device_delay)
            self._send_json({"id": 45, "name": "hc3-device", "type": "com.fibaro.binarySwitch"})
            return
        if self.path == "/api/profiles" or self.path.startswith("/api/profiles?"):
            if not self._authed():
                self._send_json({"error": "unauthorized"}, 401)
                return
            self._send_json(
                {
                    "activeProfile": 2,
                    "profiles": [
                        {
                            "id": 1,
                            "name": "Home",
                            "iconId": 1,
                            "devices": [],
                            "scenes": [],
                            "climateZones": [],
                            "partitions": [],
                        },
                        {
                            "id": 2,
                            "name": "Away",
                            "iconId": 2,
                            "devices": [],
                            "scenes": [],
                            "climateZones": [],
                            "partitions": [],
                        },
                    ],
                }
            )
            return
        if self.path == "/api/devices" or self.path.startswith("/api/devices?"):
            if not self._authed():
                self._send_json({"error": "unauthorized"}, 401)
                return
            query = urllib.parse.parse_qs(self.path.partition("?")[2])
            parent = query.get("parentId", [None])[0]
            devices = [
                {"id": 45, "name": "hc3-device", "type": "com.fibaro.binarySwitch"},
                {"id": 46, "name": "hc3-other", "type": "com.fibaro.binarySwitch"},
            ]
            if parent is not None:
                devices = [d for d in devices if str(d.get("parentId", 0)) == parent]
            self._send_json(devices)
            return
        if self.path.startswith("/api/quickApp/export/"):
            self._send_json(
                {
                    "name": "downloaded",
                    "type": "com.fibaro.binarySwitch",
                    "files": [
                        {
                            "name": "main",
                            "isMain": True,
                            "content": "--%%name:downloaded\nprint('MAIN')\n",
                        },
                        {
                            "name": "lib",
                            "isMain": False,
                            "content": "function helper() return 42 end\n",
                        },
                    ],
                }
            )
            return
        if self.path.startswith("/api/settings/info"):
            self._send_json({"serialNumber": "HC3-00000001", "softVersion": "5.210.12"})
            return
        if self.path.startswith("/api/refreshStates"):
            if type(self).auth_all and not self._authed():
                self._send_json({"error": "unauthorized"}, 401)
                return
            if type(self).hold_refresh:
                time.sleep(type(self).hold_refresh)
            type(self).refresh_polls += 1
            now = int(time.time())
            # the event arrives on the SECOND poll — after QAs have had time
            # to register their subscribers (a first-poll event would race)
            if type(self).refresh_polls == 2 and not type(self).refresh_events_sent:
                type(self).refresh_events_sent = True
                self._send_json(
                    {
                        "status": "IDLE",
                        "last": 5,
                        "date": "x",
                        "timestamp": 1,
                        "timestampMillis": now * 1000,
                        "events": [
                            {
                                "type": "DevicePropertyUpdatedEvent",
                                "created": now,
                                "createdMillis": now * 1000,
                                "sourceType": "system",
                                "sourceId": 0,
                                "objects": [{"objectType": "device", "objectId": 45}],
                                "data": {"id": 45, "property": "value", "newValue": True},
                            }
                        ],
                    }
                )
                return
            self._send_json(
                {
                    "status": "IDLE",
                    "last": 5,
                    "date": "x",
                    "timestamp": now,
                    "timestampMillis": now * 1000,
                }
            )
            return
        if self.path.startswith("/api/quickApp/") and "/files" in self.path:
            if not self._authed():
                self._send_json({"error": "unauthorized"}, 401)
                return
            # /api/quickApp/{id}/files  (list) and  .../files/{name} (detail)
            parts = self.path.split("/")
            try:
                qa_id = int(parts[3])
            except (IndexError, ValueError):
                self._send_json({"error": "bad id"}, 400)
                return
            entries = type(self).files.get(qa_id, [])
            if len(parts) == 5 and parts[4] == "files":
                self._send_json([
                    {
                        "name": f["name"],
                        "type": f["type"],
                        "isMain": f["isMain"],
                        "isOpen": f["isOpen"],
                    }
                    for f in entries
                ])
                return
            if len(parts) == 6 and parts[4] == "files":
                name = urllib.parse.unquote(parts[5])
                entry = next((f for f in entries if f["name"] == name), None)
                if entry is None:
                    self._send_json({"error": "not found"}, 404)
                else:
                    self._send_json(entry)
                return
        self._send_json({"error": "not found"}, 404)

    def do_POST(self):
        path = self.path.split("?")[0]
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        if re.fullmatch(r"/api/devices/\d+/action/[^/]+", path):
            self._send_json(None, 202)  # the real HC3's action channel
            return
        if path == "/api/quickApp/import":
            # the web UI's wire format (multipart/form-data: file + roomId) —
            # the endpoint uploadQA/uploadFQA use against a real HC3: it
            # preserves the package verbatim (custom uiCallbacks included),
            # unlike the JSON create which re-derives them with generated names
            match = re.search(
                rb"boundary=(.+)$", (self.headers.get("Content-Type") or "").encode()
            )
            fields: dict[str, str] = {}
            if match:
                boundary = match.group(1).strip()
                for part in raw.split(b"--" + boundary):
                    part = part.strip(b"\r\n")
                    if not part or part == b"--":
                        continue
                    head, _, content = part.partition(b"\r\n\r\n")
                    name = re.search(rb'name="([^"]+)"', head)
                    if name:
                        fields[name.group(1).decode()] = content.decode("utf-8")
            try:
                fqa = json.loads(fields.get("file") or "")
            except ValueError:
                fqa = None
            if fqa is None or not isinstance(fqa.get("files"), list):
                self._send_json({"error": "bad fqa"}, 400)
                return
            type(self).uploaded.append(fqa)
            self._send_json({"id": 300, "name": fqa["name"]}, 201)
            return
        body = None
        if raw:
            try:
                body = json.loads(raw)
            except ValueError:
                body = raw.decode()
        if re.fullmatch(r"/api/quickApp/\d+/files", path):
            qa_id = int(path.split("/")[3])
            if isinstance(body, dict) and body.get("name"):
                entry = {
                    "name": body["name"],
                    "type": body.get("type") or "lua",
                    "isMain": bool(body.get("isMain")),
                    "isOpen": bool(body.get("isOpen")),
                    "content": body.get("content") or "",
                }
                type(self).files.setdefault(qa_id, []).append(entry)
                type(self).file_posts.append((qa_id, dict(body)))
                self._send_json(
                    {
                        "name": entry["name"],
                        "type": entry["type"],
                        "isMain": entry["isMain"],
                        "isOpen": entry["isOpen"],
                    },
                    200,
                )
            else:
                self._send_json({"error": "bad file"}, 400)
            return
        if path.startswith("/api/quickApp/export/"):
            # some firmware versions reject the export POST altogether (a
            # bodyless one is always a 400 on the real HC3); the deprecated
            # GET still works — the tool falls back to it
            if type(self).export_post_rejects:
                self._send_json({"error": "bad body"}, 400)
                return
            self._send_json(
                {
                    "name": "downloaded",
                    "type": "com.fibaro.binarySwitch",
                    "initialProperties": {
                        "uiView": [
                            {
                                "type": "horizontal",
                                "components": [
                                    {"type": "label", "name": "lbl", "text": "Status"},
                                    {"type": "button", "name": "goBtn", "text": "Go"},
                                ],
                            },
                            {
                                "type": "horizontal",
                                "components": [
                                    {
                                        "type": "slider",
                                        "name": "dim",
                                        "text": "Brightness",
                                        "min": "0",
                                        "max": "100",
                                        "step": "1",
                                        "value": "50",
                                    }
                                ],
                            },
                        ],
                        "uiCallbacks": [
                            {"name": "goBtn", "eventType": "onReleased", "callback": "goNow"},
                            {"name": "dim", "eventType": "onChanged", "callback": "dimChanged"},
                        ],
                        "quickAppVariables": [{"name": "speed", "value": "42"}],
                    },
                    "files": [
                        {
                            "name": "main",
                            "isMain": True,
                            "content": (
                                "--%%name:OLD\n"
                                "--%%mode:offline\n"
                                "-- --------------- EOH ---------------\n"
                                "print('MAIN')\n"
                            ),
                        },
                        {
                            "name": "lib",
                            "isMain": False,
                            "content": "function helper() return 42 end\n",
                        },
                    ],
                }
            )
            return
        if path == "/api/quickApp":
            # the flua client decodes the base64 envelope and sends the raw
            # .fqa JSON body (the real HC3's upload contract)
            fqa = body if isinstance(body, dict) and isinstance(body.get("files"), list) else None
            if fqa is None:
                self._send_json({"error": "bad fqa"}, 400)
                return
            type(self).uploaded.append(fqa)
            self._send_json({"id": 300, "name": fqa["name"]})
            return
        if path in ("/api/plugins/updateProperty", "/api/plugins/interfaces"):
            self._send_json(None, 204)  # updateQA's property/interface sync
            return
        self._send_json({"error": "not found"}, 404)

    def do_PUT(self):
        body = self._read_body()
        path = self.path.split("?")[0]
        if path.startswith("/api/quickApp/") and path.endswith("/files"):
            qa_id = int(path.split("/")[3])
            type(self).file_updates.append((qa_id, body))
            if isinstance(body, list):
                entries = type(self).files.setdefault(qa_id, [])
                by_name = {f["name"]: f for f in entries}
                for f in body:
                    if isinstance(f, dict) and f.get("name"):
                        if f["name"] in by_name:
                            by_name[f["name"]].update(f)
                        else:
                            entries.append(dict(f))
            self._send_json(None, 204)
            return
        if path.startswith("/api/devices/"):
            self._send_json(None, 204)  # name/enabled/visible updates (updateQA renames)
            return
        self._send_json({"error": "not found"}, 404)

    def do_DELETE(self):
        path = self.path.split("?")[0]
        if path.startswith("/api/quickApp/") and "/files/" in path:
            qa_id = int(path.split("/")[3])
            name = urllib.parse.unquote(path.split("/")[-1])
            type(self).file_deletes.append((qa_id, name))
            type(self).files[qa_id] = [
                f for f in type(self).files.get(qa_id, []) if f["name"] != name
            ]
            self._send_json(None, 204)
            return
        self._send_json({"error": "not found"}, 404)

    def log_message(self, *args):  # silence
        pass


@pytest.fixture
def mock_hc3() -> str:
    _MockHc3.requests_seen = []
    _MockHc3.refresh_events_sent = False
    _MockHc3.refresh_polls = 0
    _MockHc3.auth_all = False
    _MockHc3.hold_refresh = 0.0
    _MockHc3.device_delay = 0.0
    _MockHc3.uploaded = []
    _MockHc3.file_updates = []
    _MockHc3.files = {}
    _MockHc3.file_posts = []
    _MockHc3.file_deletes = []
    _MockHc3.export_post_rejects = False
    server = ThreadingHTTPServer(("127.0.0.1", 0), _MockHc3)
    # Python 3.14's serve_forever polls for shutdown at 0.5s by default;
    # the fixture teardown would otherwise cost half a second per test
    threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    ).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


@pytest.mark.asyncio
async def test_hybrid_routing_local_sim_and_remote_hc3(
    tmp_path, capsys, mock_hc3, monkeypatch
) -> None:
    # the QA itself (id 5000) comes from the sim; device 45 comes from the
    # mock HC3 — one api.get call each, same Lua surface
    monkeypatch.setenv("HOME", str(tmp_path / "home"))  # isolate from the user's ~/.env
    monkeypatch.setenv("HC3_URL", mock_hc3)
    monkeypatch.setenv("HC3_USER", "admin")
    monkeypatch.setenv("HC3_PASSWORD", "secret")
    script = tmp_path / "hybrid.lua"
    script.write_text(
        "setTimeout(function()\n"
        "  local localDev = api.get('/devices/'.._FLUA.qaId)\n"
        "  local remoteDev, status = api.get('/devices/45')\n"
        "  print('LOCAL', localDev.id)\n"
        "  print('REMOTE', status, remoteDev.name)\n"
        "end, 20)\n"
    )
    engine = LuaEngine(api_mode="remote")
    await engine.start()
    try:
        engine.start_qa(str(script), None, {}, str(script))
        out = await _wait_for_output(capsys, "REMOTE 200 hc3-device")
    finally:
        await engine.stop()
    assert "LOCAL 5000" in out  # served by the offline sim
    assert "REMOTE 200 hc3-device" in out  # served by the mock HC3


@pytest.mark.asyncio
async def test_icon_map_merges_the_live_icon_library_online(
    tmp_path, capsys, mock_hc3, monkeypatch
) -> None:
    # online: /flua/iconMap merges the LIVE HC3 icon library — custom sets
    # uploaded with uploadExternalIconSet (User999 here) map too. User sets
    # have no state files (only the base image exists, served from the
    # userIcons tree), so their file list is the base alone; captured ids
    # keep their richer manifest lists
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HC3_URL", mock_hc3)
    monkeypatch.setenv("HC3_USER", "admin")
    monkeypatch.setenv("HC3_PASSWORD", "secret")
    engine = LuaEngine(api_mode="remote")
    await engine.start()
    try:
        icon_map, status = engine.api.dispatch("GET", "/flua/iconMap")
        assert status == 200
        assert icon_map["icons"]["999"] == {"set": "User999", "file": "User999.svg"}
        assert icon_map["sets"]["User999"] == ["User999.svg"]
        # a binarySwitch user set lists its state files, default = the off
        # state (no base file exists for it)
        assert icon_map["icons"]["998"] == {"set": "User998", "file": "User9980.png"}
        assert icon_map["sets"]["User998"] == ["User9980.png", "User998100.png"]
        # the captured catalog entry keeps its manifest file list
        assert icon_map["icons"]["300"] == {
            "set": "ButtonSwitchV2",
            "file": "ButtonSwitchV2.svg",
        }
    finally:
        await engine.stop()


async def test_icon_map_offline_has_no_live_merge(tmp_path, capsys) -> None:
    # offline: the iconMap is the checked-in catalog only — no User sets
    engine = LuaEngine()
    await engine.start()
    try:
        icon_map, status = engine.api.dispatch("GET", "/flua/iconMap")
        assert status == 200
        assert "999" not in icon_map["icons"]
        assert "User999" not in icon_map["sets"]
    finally:
        await engine.stop()


async def test_device_icon_warning_suppressed_online(
    tmp_path, capsys, mock_hc3, monkeypatch
) -> None:
    # the deviceIcon catalog warning is an OFFLINE viewer concern; online
    # the live library is merged into the iconMap (the controller owns the
    # id's resolution), so a QA setting an unknown id must not warn
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HC3_URL", mock_hc3)
    monkeypatch.setenv("HC3_USER", "admin")
    monkeypatch.setenv("HC3_PASSWORD", "secret")
    script = tmp_path / "icon.lua"
    script.write_text(
        "--%%mode:online\n"
        "--%%type:com.fibaro.binarySwitch\n"
        "function QuickApp:onInit()\n"
        "  self:updateProperty('deviceIcon', 999999)\n"
        "end\n"
    )
    engine = LuaEngine(api_mode="remote")
    await engine.start()
    try:
        engine.load_qa_file(str(script))
        await asyncio.sleep(0.4)
        out = capsys.readouterr().out
        assert "not in the icon catalog" not in out
        device = engine.api.state.devices[5000]
        assert device["properties"]["deviceIcon"] == 999999  # applied, like the HC3
    finally:
        await engine.stop()


async def test_profiles_served_from_hc3_online(tmp_path, capsys, mock_hc3, monkeypatch) -> None:
    # online: GET /profiles comes from the controller (its real profiles),
    # not the sim's single seeded "Home" — and the response carries the
    # HC3 shape {profiles: [...], activeProfile: id}
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HC3_URL", mock_hc3)
    monkeypatch.setenv("HC3_USER", "admin")
    monkeypatch.setenv("HC3_PASSWORD", "secret")
    script = tmp_path / "profiles.lua"
    script.write_text(
        "setTimeout(function()\n"
        "  local data = api.get('/profiles')\n"
        "  print('PROFILES', data.activeProfile, data.profiles[1].name,"
        " data.profiles[2].name)\n"
        "end, 20)\n"
    )
    engine = LuaEngine(api_mode="remote")
    await engine.start()
    try:
        engine.start_qa(str(script), None, {}, str(script))
        out = await _wait_for_output(capsys, "PROFILES 2 Home Away")
    finally:
        await engine.stop()
    assert "PROFILES 2 Home Away" in out


@pytest.mark.asyncio
async def test_device_action_during_suspended_boot(
    tmp_path, capsys, mock_hc3, monkeypatch
) -> None:
    # online mode suspends onInit on every api.* call, so a fibaro.call the
    # QA fires at its own child during boot can be delivered while only the
    # boot stub exists — flua must defer the action until the boot finishes
    # (the HC3 Diagnostics V2.0 QA hit this: "deviceAction for unknown device").
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HC3_URL", mock_hc3)
    monkeypatch.setenv("HC3_USER", "admin")
    monkeypatch.setenv("HC3_PASSWORD", "secret")
    script = tmp_path / "remote_child.lua"
    script.write_text(
        "--%%name:RemoteChild\n"
        "--%%type:com.fibaro.binarySwitch\n"
        "class 'TestChild'(QuickAppChild)\n"
        "function TestChild:__init(dev) QuickAppChild.__init(self, dev) end\n"
        "function TestChild:value(v)\n"
        "  self:updateProperty('value', v)\n"
        "end\n"
        "function QuickApp:onInit()\n"
        "  local child = self:createChildDevice(\n"
        "    {name = 'kid', type = 'com.fibaro.multilevelSensor'}, TestChild)\n"
        "  api.get('/profiles')  -- remote: suspends the boot mid-onInit\n"
        "  fibaro.call(child.id, 'value', 42)  -- arrives while only the stub exists\n"
        "  print('BOOTED', child.id)\n"
        "end\n",
    )
    engine = LuaEngine(api_mode="remote")
    await engine.start()
    try:
        engine.start_qa(str(script), None, {}, str(script))
        out = await _wait_for_output(capsys, "BOOTED 900001")
        assert "deviceAction for unknown device" not in out
        # the deferred action runs once the boot completes
        deadline = time.monotonic() + 3
        while True:
            data, status = engine.api.dispatch("GET", "/devices/900001")
            if status == 200 and data.get("properties", {}).get("value") == 42:
                break
            if time.monotonic() > deadline:
                raise AssertionError(f"child never updated: {data}")
            await asyncio.sleep(0.05)
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_partitions_served_from_hc3_online(
    tmp_path, capsys, mock_hc3, monkeypatch
) -> None:
    # online: the list is the UNION of the controller's partitions and the
    # sim's (the sim wins on id clashes, like devices) — a seeded sim
    # partition stays visible next to the controller's zones
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HC3_URL", mock_hc3)
    monkeypatch.setenv("HC3_USER", "admin")
    monkeypatch.setenv("HC3_PASSWORD", "secret")
    script = tmp_path / "partitions.lua"
    script.write_text(
        "setTimeout(function()\n"
        "  local parts = api.get('/alarms/v1/partitions')\n"
        "  local breached = api.get('/alarms/v1/partitions/breached')\n"
        "  print('PARTS', #parts, parts[1].name, parts[2].name, #breached)\n"
        "end, 20)\n"
    )
    engine = LuaEngine(
        api_mode="remote",
        seed={"alarms": [{"id": 3, "name": "SimZone", "armed": False, "breached": False}]},
    )
    await engine.start()
    try:
        engine.start_qa(str(script), None, {}, str(script))
        out = await _wait_for_output(capsys, "PARTS 2 Zone2 SimZone 0")
    finally:
        await engine.stop()
    assert "PARTS 2 Zone2 SimZone 0" in out


@pytest.mark.asyncio
async def test_resource_gets_served_from_hc3_online(
    tmp_path, capsys, mock_hc3, monkeypatch
) -> None:
    # online: room/global reads come from the controller — the HC3 is
    # authoritative for its resources, the sim only fills in local ones
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HC3_URL", mock_hc3)
    monkeypatch.setenv("HC3_USER", "admin")
    monkeypatch.setenv("HC3_PASSWORD", "secret")
    script = tmp_path / "resources.lua"
    script.write_text(
        "setTimeout(function()\n"
        "  local rooms = api.get('/rooms')\n"
        "  local globals = api.get('/globalVariables')\n"
        "  print('RES', #rooms, rooms[1].name, #globals, globals[1].name)\n"
        "end, 20)\n"
    )
    engine = LuaEngine(api_mode="remote")
    await engine.start()
    try:
        engine.start_qa(str(script), None, {}, str(script))
        out = await _wait_for_output(capsys, "RES 1 hc3-room 1 hc3Global")
    finally:
        await engine.stop()
    assert "RES 1 hc3-room 1 hc3Global" in out


@pytest.mark.asyncio
async def test_scenes_merge_online(
    tmp_path, capsys, mock_hc3, monkeypatch
) -> None:
    # online: a local scene QA (an emu-created resource) merges into the
    # controller's scene list
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HC3_URL", mock_hc3)
    monkeypatch.setenv("HC3_USER", "admin")
    monkeypatch.setenv("HC3_PASSWORD", "secret")
    script = tmp_path / "sceneqa.lua"
    script.write_text(
        "--%%scene:true\n"
        "--%%name:myscene\n"
        "COND = { type = 'device', id = 1, property = 'value', isTrigger = true }\n"
        "local s = api.get('/scenes')\n"
        "local names = {}\n"
        "for i = 1, #s do names[#names + 1] = s[i].name end\n"
        "print('SCENES', #s, json.encode(names))\n"
        "-- ===== SCENE ACTIONS =====\n"
    )
    engine = LuaEngine(api_mode="remote")
    await engine.start()
    try:
        engine.start_qa(str(script), None, {"scene": True, "name": "myscene"}, str(script))
        out = await _wait_for_output(capsys, 'SCENES 2 ["hc3-scene","myscene"]')
    finally:
        await engine.stop()
    assert 'SCENES 2 ["hc3-scene","myscene"]' in out


@pytest.mark.asyncio
async def test_plugins_online_passthrough(
    tmp_path, capsys, mock_hc3, monkeypatch
) -> None:
    # online: /plugins is the controller's plugin-type catalog (live-verified
    # 5.221) — passed through as-is; the emulated QAs live in /devices
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HC3_URL", mock_hc3)
    monkeypatch.setenv("HC3_USER", "admin")
    monkeypatch.setenv("HC3_PASSWORD", "secret")
    script = tmp_path / "plugins.lua"
    script.write_text(
        "setTimeout(function()\n"
        "  local p = api.get('/plugins')\n"
        "  print('PLUGINS', type(p), #(p.installed or {}), (p.installed or {})[1].name)\n"
        "end, 20)\n"
    )
    engine = LuaEngine(api_mode="remote")
    await engine.start()
    try:
        engine.start_qa(str(script), None, {}, str(script))
        out = await _wait_for_output(capsys, "PLUGINS")
    finally:
        await engine.stop()
    assert "PLUGINS table 1 hc3-plugin" in out


@pytest.mark.asyncio
async def test_base_structs_merge_hc3_online(
    tmp_path, capsys, mock_hc3, monkeypatch
) -> None:
    # online: the sim's base structs (device 1, /home, /settings/info,
    # /settings/location) merge in the controller's real values, fetched
    # lazily once — the virtual-clock sun times stay computed on top
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HC3_URL", mock_hc3)
    monkeypatch.setenv("HC3_USER", "admin")
    monkeypatch.setenv("HC3_PASSWORD", "secret")
    script = tmp_path / "base_structs.lua"
    script.write_text(
        "setTimeout(function()\n"
        "  local d1 = api.get('/devices/1')\n"
        "  local d2 = api.get('/devices/1')\n"
        "  print('D1', d1.name, d1.properties.someReal,"
        " d1.properties.sunriseHour ~= nil, d2.name)\n"
        "  local list = api.get('/devices')\n"
        "  local one = nil\n"
        "  for i = 1, #list do if list[i].id == 1 then one = list[i] end end\n"
        "  print('L1', one and one.name, one and (one.properties.sunriseHour ~= nil))\n"
        "  local info = api.get('/settings/info')\n"
        "  print('INFO', info.serialNumber, info.softVersion, info.sunriseHour ~= nil)\n"
        "  local home = api.get('/home')\n"
        "  print('HOME', home.currency, home.hcName)\n"
        "  local loc = api.get('/settings/location')\n"
        "  print('LOC', loc.latitude, loc.longitude)\n"
        "end, 20)\n"
    )
    engine = LuaEngine(api_mode="remote")
    await engine.start()
    try:
        engine.start_qa(str(script), None, {}, str(script))
        out = await _wait_for_output(capsys, "LOC 59.31 18.06")
    finally:
        await engine.stop()
    assert "D1 hc3-controller 7 true hc3-controller" in out
    assert "L1 hc3-controller true" in out
    assert "INFO HC3-00000001 5.210.12 true" in out
    assert "HOME SEK hc3-home" in out
    # the lazy cache: three /devices/1 reads, exactly one controller fetch
    assert _MockHc3.requests_seen.count("/api/devices/1") == 1


@pytest.mark.asyncio
async def test_loopback_rewrite_offline_targets_the_sim_server() -> None:
    # offline, the HC3 loopback (127.0.0.1:11111/11112) rewrites to the
    # sim's own API server once one runs (--ui) — controller QA code that
    # calls its own loopback API works unchanged in the emulator. Without a
    # sim server the URL stands (connection refused, like any dead port).
    engine = LuaEngine()
    url, _ = engine._rewrite_loopback_api("http://127.0.0.1:11111/api/quickApp/import", {})
    assert url == "http://127.0.0.1:11111/api/quickApp/import"
    engine.set_sim_api_port(7777)
    url, _ = engine._rewrite_loopback_api("http://127.0.0.1:11111/api/quickApp/import", {})
    assert url == "http://127.0.0.1:7777/api/quickApp/import"
    url, _ = engine._rewrite_loopback_api("http://localhost:11112/api/rooms", {})
    assert url == "http://127.0.0.1:7777/api/rooms"
    # a non-loopback port is untouched
    url, _ = engine._rewrite_loopback_api("http://127.0.0.1:8080/api/rooms", {})
    assert url == "http://127.0.0.1:8080/api/rooms"


async def test_net_http_loopback_11111_rewritten_online(
    tmp_path, capsys, mock_hc3, monkeypatch
) -> None:
    # net.HTTPClient parity: QAs call the HC3's loopback-only credential-free
    # API (127.0.0.1:11111) directly — flua rewrites it to the controller's
    # standard API with the configured credentials
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HC3_URL", mock_hc3)
    monkeypatch.setenv("HC3_USER", "admin")
    monkeypatch.setenv("HC3_PASSWORD", "secret")
    script = tmp_path / "netloop.lua"
    script.write_text(
        "setTimeout(function()\n"
        "  local client = net.HTTPClient({ timeout = 3000 })\n"
        "  client:request('http://127.0.0.1:11111/api/rooms', {\n"
        "    options = { method = 'GET' },\n"
        "    success = function(resp)\n"
        "      print('NET', resp.status, resp.data)\n"
        "    end,\n"
        "    error = function(msg) print('NETERR', msg) end,\n"
        "  })\n"
        "end, 20)\n"
    )
    engine = LuaEngine(api_mode="remote")
    await engine.start()
    try:
        engine.start_qa(str(script), None, {}, str(script))
        out = await _wait_for_output(capsys, 'NET 200 [{"id": 1, "name": "hc3-room"}]')
    finally:
        await engine.stop()
    # the mock requires basic auth — the rewrite supplied the credentials
    assert 'NET 200 [{"id": 1, "name": "hc3-room"}]' in out
    assert "/api/rooms" in _MockHc3.requests_seen


@pytest.mark.asyncio
async def test_slow_remote_call_does_not_freeze_other_qas(
    tmp_path, capsys, mock_hc3, monkeypatch
) -> None:
    # QA a makes a SLOW remote api.get; QA b's interval keeps ticking while
    # a waits. The calling QA is suspended (its own messages defer), but the
    # pump and every other QA keep running — with the old blocking dispatch
    # b would tick zero times during a's ~0.5s call. b must be fully booted
    # first (its boot api calls queue behind a's in-flight dispatch lock), so
    # a waits 200ms before its slow call.
    _MockHc3.device_delay = 0.5
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HC3_URL", mock_hc3)
    monkeypatch.setenv("HC3_USER", "admin")
    monkeypatch.setenv("HC3_PASSWORD", "secret")
    slow = tmp_path / "slow.lua"
    slow.write_text(
        "--%%name:slowpoke\n"
        "function QuickApp:onInit()\n"
        "  setTimeout(function()\n"
        "    local d, status = api.get('/devices/45')\n"
        "    print('SLOW DONE', status, d.name)\n"
        "    exit(0)\n"
        "  end, 200)\n"
        "end\n"
    )
    tick = tmp_path / "tick.lua"
    tick.write_text(
        "--%%name:ticker\n"
        "local n = 0\n"
        "function QuickApp:onInit()\n"
        "  setInterval(function()\n"
        "    n = n + 1\n"
        "    print('TICK', n)\n"
        "  end, 100)\n"
        "end\n"
    )
    engine = LuaEngine(api_mode="remote")
    await engine.start()
    try:
        engine.start_qa(str(slow), None, {}, str(slow))
        engine.start_qa(str(tick), None, {}, str(tick))
        out = await _wait_for_output(capsys, "SLOW DONE 200 hc3-device")
    finally:
        await engine.stop()
    ticks = out.count("TICK ")
    assert ticks >= 3, f"other QA frozen during the remote call ({ticks} ticks): {out}"


@pytest.mark.asyncio
async def test_remote_api_call_suspends_only_calling_qa(
    tmp_path, capsys, mock_hc3, monkeypatch
) -> None:
    # while the slow call is in flight, messages for the CALLING QA defer
    # (the sleep machinery): its own timer fires only after the response
    # resumes the coroutine — and api.get returns the response values in
    # order, mid-callback
    _MockHc3.device_delay = 0.4
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HC3_URL", mock_hc3)
    monkeypatch.setenv("HC3_USER", "admin")
    monkeypatch.setenv("HC3_PASSWORD", "secret")
    script = tmp_path / "seq.lua"
    script.write_text(
        "--%%name:sequenced\n"
        "function QuickApp:onInit()\n"
        "  local events = {}\n"
        "  setTimeout(function()\n"
        "    events[#events + 1] = 'timer'\n"
        "    print('ORDER', table.concat(events, ','))\n"
        "    exit(0)\n"
        "  end, 50)\n"
        "  local d, status = api.get('/devices/45')\n"
        "  events[#events + 1] = 'api:' .. status\n"
        "end\n"
    )
    engine = LuaEngine(api_mode="remote")
    await engine.start()
    try:
        engine.start_qa(str(script), None, {}, str(script))
        out = await _wait_for_output(capsys, "ORDER api:200,timer")
    finally:
        await engine.stop()
    # the call completed before the deferred timer (its event list proves it)
    assert "ORDER api:200,timer" in out


@pytest.mark.asyncio
async def test_flua_mode_reports_effective_runtime_mode(
    tmp_path, capsys, mock_hc3, monkeypatch
) -> None:
    # _FLUA.mode: the effective runtime mode — online in a remote run,
    # offline for a QA that pinned itself offline, offline without a backend
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HC3_URL", mock_hc3)
    monkeypatch.setenv("HC3_USER", "admin")
    monkeypatch.setenv("HC3_PASSWORD", "secret")
    online = tmp_path / "online.lua"
    online.write_text(
        "function QuickApp:onInit() print('MODE', _FLUA.mode); exit(0) end\n"
    )
    pinned = tmp_path / "pinned.lua"
    pinned.write_text(
        "--%%mode:offline\nfunction QuickApp:onInit() print('PINNED', _FLUA.mode); exit(0) end\n"
    )
    engine = LuaEngine(api_mode="remote")
    await engine.start()
    try:
        # load_qa_file parses the --%% header (start_qa takes a raw config)
        assert engine.load_qa_file(str(online))[1] is None
        assert engine.load_qa_file(str(pinned))[1] is None
        out = await _wait_for_output(capsys, "PINNED offline")
    finally:
        await engine.stop()
    assert "MODE online" in out
    assert "PINNED offline" in out


@pytest.mark.asyncio
async def test_auth_failure_aborts_immediately(
    tmp_path, capsys, caplog, mock_hc3, monkeypatch
) -> None:
    # wrong password -> 401 -> loud warning + exit(1), exactly ONE attempt
    monkeypatch.setenv("HOME", str(tmp_path / "home"))  # isolate from the user's ~/.env
    monkeypatch.setenv("HC3_URL", mock_hc3)
    monkeypatch.setenv("HC3_USER", "admin")
    monkeypatch.setenv("HC3_PASSWORD", "WRONG")
    script = tmp_path / "auth.lua"
    script.write_text(
        "setTimeout(function()\n"
        "  local d, status = api.get('/devices/45')\n"
        "  print('GOT', status)\n"
        "end, 20)\n"
    )
    engine = LuaEngine(api_mode="remote")
    await engine.start()
    try:
        engine.start_qa(str(script), None, {}, str(script))
        # the auth guard aborts the engine and sets the exit code
        await _wait_until(lambda: engine.exit_code == 1)
    finally:
        await engine.stop()
    captured = capsys.readouterr()
    assert "HC3 authentication failed" not in captured.out  # one channel only
    records = [r for r in caplog.records if "HC3 authentication failed" in r.getMessage()]
    assert len(records) == 1  # logged once (stderr in a real CLI run)
    assert "locks itself after 4 wrong attempts" in records[0].getMessage()
    assert engine.exit_code == 1
    device_requests = [r for r in _MockHc3.requests_seen if r.startswith("/api/devices")]
    assert len(device_requests) == 1  # never retried


@pytest.mark.asyncio
async def test_api_hc3_bypasses_the_hybrid_dispatch(
    tmp_path, capsys, mock_hc3, monkeypatch
) -> None:
    # api.get serves the local QA (id 5000) from the sim; api.hc3.get must
    # bypass the sim and ask the mock HC3 — which doesn't know device 5000.
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HC3_URL", mock_hc3)
    monkeypatch.setenv("HC3_USER", "admin")
    monkeypatch.setenv("HC3_PASSWORD", "secret")
    script = tmp_path / "bypass.lua"
    script.write_text(
        "setTimeout(function()\n"
        "  local simDev = api.get('/devices/'.._FLUA.qaId)\n"
        "  local hc3Dev, hc3Status = api.hc3.get('/devices/'.._FLUA.qaId)\n"
        "  print('SIM', simDev.name)\n"
        "  print('HC3', hc3Status, hc3Dev)\n"
        "  local remoteDev, status = api.hc3.get('/devices/45')\n"
        "  print('REMOTE', status, remoteDev.name)\n"
        "end, 20)\n"
    )
    engine = LuaEngine(api_mode="remote")
    await engine.start()
    try:
        engine.start_qa(str(script), None, {}, str(script))
        out = await _wait_for_output(capsys, "REMOTE 200 hc3-device")
    finally:
        await engine.stop()
    assert "SIM bypass" in out  # the hybrid dispatch: local sim first
    assert "HC3 404" in out  # api.hc3 skipped the sim; the mock 404s on 5000
    assert "REMOTE 200 hc3-device" in out  # and reaches the mock's device 45


@pytest.mark.asyncio
async def test_flua_namespace_ids_never_forward(tmp_path, capsys, mock_hc3, monkeypatch) -> None:
    # ids >= 5000 belong to flua even if the device is not loaded yet: their
    # 404s are local answers, never forwarded to the real HC3
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HC3_URL", mock_hc3)
    monkeypatch.setenv("HC3_USER", "admin")
    monkeypatch.setenv("HC3_PASSWORD", "secret")
    script = tmp_path / "ns.lua"
    script.write_text(
        "setTimeout(function()\n"
        "  local d, s = api.get('/devices/5001/properties/value')\n"
        "  print('FLOA_NS', s)\n"
        "  local e, s2 = api.get('/devices/45')\n"
        "  print('HC3_NS', s2, e and e.name)\n"
        "end, 20)\n"
    )
    engine = LuaEngine(api_mode="remote")
    await engine.start()
    try:
        engine.start_qa(str(script), None, {}, str(script))
        out = await _wait_for_output(capsys, "HC3_NS 200 hc3-device")
    finally:
        await engine.stop()
    assert "FLOA_NS 404" in out  # answered locally, no forwarding
    assert "HC3_NS 200 hc3-device" in out  # lower ids still reach the HC3
    forwarded = [r for r in _MockHc3.requests_seen if r.startswith("/api/devices/5001")]
    assert forwarded == []


@pytest.mark.asyncio
async def test_api_hc3_falls_back_to_sim_offline(tmp_path, capsys, monkeypatch) -> None:
    # local mode: no remote backend, so api.hc3 stands in for the sim
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    script = tmp_path / "fallback.lua"
    script.write_text(
        "setTimeout(function()\n"
        "  local dev = api.hc3.get('/devices/'.._FLUA.qaId)\n"
        "  print('FALLBACK', dev.id)\n"
        "end, 20)\n"
    )
    engine = LuaEngine()
    await engine.start()
    try:
        engine.start_qa(str(script), None, {}, str(script))
        out = await _wait_for_output(capsys, "FALLBACK 5000")
    finally:
        await engine.stop()
    assert "FALLBACK 5000" in out


@pytest.mark.asyncio
async def test_refresh_state_subscriber_receives_sim_events(tmp_path, capsys, monkeypatch) -> None:
    # a QA's RefreshStateSubscriber gets pump-delivered events for sim state
    # changes (the old bridge hack replaced by a message)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    script = tmp_path / "sub.lua"
    script.write_text(
        "setTimeout(function()\n"
        "  local sub = RefreshStateSubscriber()\n"
        "  sub:subscribe(function(e) return e.type == 'DeviceActionRanEvent' end, function(e)\n"
        "    print('SUB', e.type, e.data.actionName)\n"
        "  end)\n"
        "  sub:run()\n"
        "  print('SUB READY')\n"
        "end, 20)\n"
    )
    engine = LuaEngine()
    await engine.start()
    try:
        engine.start_qa(str(script), None, {}, str(script))
        await _wait_for_output(capsys, "SUB READY")
        engine.api.dispatch("POST", "/devices/5000/action/toggle", {"args": []})
        out = await _wait_for_output(capsys, "SUB DeviceActionRanEvent toggle")
        assert "SUB DeviceActionRanEvent toggle" in out
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_online_poller_mirrors_events_into_buffer(
    tmp_path, capsys, mock_hc3, monkeypatch
) -> None:
    # online mode: the poller long-polls the (mock) HC3's refreshStates and
    # mirrors events into the local buffer + the Lua subscribers
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HC3_URL", mock_hc3)
    monkeypatch.setenv("HC3_USER", "admin")
    monkeypatch.setenv("HC3_PASSWORD", "secret")
    script = tmp_path / "sub.lua"
    script.write_text(
        "setTimeout(function()\n"
        "  local sub = RefreshStateSubscriber()\n"
        "  sub:subscribe(function(e) return true end, function(e)\n"
        "    print('MIRROR', e.type, e.data.id)\n"
        "  end)\n"
        "  sub:run()\n"
        "end, 20)\n"
        "setTimeout(function()\n"
        "  local data = api.get('/refreshStates?last=0')\n"
        "  for _, e in ipairs(data.events or {}) do print('BUFFER', e.type) end\n"
        "end, 1500)\n"  # after the second poll (~1s) mirrors the event
    )
    engine = LuaEngine(api_mode="remote")
    await engine.start()
    try:
        engine.start_qa(str(script), None, {}, str(script))
        out = await _wait_for_output(capsys, "BUFFER DevicePropertyUpdatedEvent")
        assert "MIRROR DevicePropertyUpdatedEvent 45" in out
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_keep_alive_directive_keeps_engine_pending(
    tmp_path, capsys, mock_hc3, monkeypatch
) -> None:
    # --%%keep-alive:true keeps the online engine pending past idle (like a QA
    # on the real HC3, which runs forever); without it the run drains and the
    # engine is done — the poller alone must never hold the process open.
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HC3_URL", mock_hc3)
    monkeypatch.setenv("HC3_USER", "admin")
    monkeypatch.setenv("HC3_PASSWORD", "secret")
    script = tmp_path / "idle.lua"

    script.write_text("setTimeout(function() print('DONE') end, 50)\n")
    engine = LuaEngine(api_mode="remote")
    await engine.start()
    try:
        engine.start_qa(str(script), None, {}, str(script))
        out = await _wait_for_output(capsys, "DONE")
        assert "DONE" in out
        await _wait_until(lambda: not engine.has_pending_work())
        # idle run drains despite the poller
    finally:
        await engine.stop()

    script.write_text("--%%keep-alive:true\nsetTimeout(function() print('KEEP') end, 50)\n")
    engine = LuaEngine(api_mode="remote")
    await engine.start()
    try:
        engine.load_qa_file(str(script))  # parses the --%% header like the CLI
        out = await _wait_for_output(capsys, "KEEP")
        assert "KEEP" in out
        assert engine.has_pending_work()  # the keep-alive QA holds the engine open
    finally:
        await engine.stop()

    # a keep-alive QA that exits releases the hold (exit() records a falsy 0)
    script.write_text("--%%keep-alive:true\nsetTimeout(function() exit() end, 50)\n")
    engine = LuaEngine(api_mode="remote")
    await engine.start()
    try:
        engine.load_qa_file(str(script))
        await _wait_until(lambda: not engine.has_pending_work())
        # the exited QA no longer holds it
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_poller_auth_failure_stops_after_one_attempt(
    tmp_path, capsys, caplog, mock_hc3, monkeypatch
) -> None:
    # the poller is usually the FIRST thing to hit the HC3 — wrong credentials
    # must cost exactly ONE attempt against the 4-attempt lockout budget
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HC3_URL", mock_hc3)
    monkeypatch.setenv("HC3_USER", "admin")
    monkeypatch.setenv("HC3_PASSWORD", "WRONG")
    _MockHc3.auth_all = True  # every endpoint (incl. refreshStates) now 401s
    engine = LuaEngine(api_mode="remote")
    try:
        await engine.start()
        try:
            # the auth guard aborts the engine and sets the exit code; once
            # that lands, no further poll can have been attempted
            await _wait_until(lambda: engine.exit_code == 1)
        finally:
            await engine.stop()
    finally:
        _MockHc3.auth_all = False
    polls = [r for r in _MockHc3.requests_seen if r.startswith("/api/refreshStates")]
    assert len(polls) == 1  # the poller never retries an auth failure
    assert engine.exit_code == 1
    captured = capsys.readouterr()
    assert "HC3 authentication failed" not in captured.out  # one channel only
    records = [r for r in caplog.records if "HC3 authentication failed" in r.getMessage()]
    assert len(records) == 1  # logged once (stderr in a real CLI run)
    assert "locks itself after 4 wrong attempts" in records[0].getMessage()


def _hc3_env(mock_url: str, home: str) -> dict[str, str]:
    return {
        **{k: v for k, v in os.environ.items() if not k.startswith("HC3_")},
        "HC3_URL": mock_url,
        "HC3_USER": "admin",
        "HC3_PASSWORD": "secret",
        "HOME": home,
    }


def test_cli_defaults_to_offline_even_with_hc3_env(tmp_path, mock_hc3) -> None:
    # no --api flag, no --%%mode: OFFLINE is the default — the sim answers,
    # the HC3 (even with credentials in the environment) is not consulted
    script = tmp_path / "main.lua"
    script.write_text(
        "setTimeout(function()\n"
        "  local d, s = api.get('/devices/45')\n"
        "  print('MODE', s, d and d.name)\n"
        "end, 20)\n"
    )
    home = tmp_path / "home"
    home.mkdir()
    result = subprocess.run(
        [sys.executable, "-m", "flua", str(script)],
        env=_hc3_env(mock_hc3, str(home)),
        cwd=tmp_path,  # isolated from the developer's .directives
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "mode offline" in result.stdout
    assert "MODE 404 nil" in result.stdout  # the sim has no device 45


def test_ctrl_c_terminates_promptly_mid_long_poll(tmp_path, mock_hc3) -> None:
    # Ctrl-C must not wait out a held refreshStates long poll: the request
    # runs on a daemon thread, so the process exits right away (code 130).
    # (Before the daemon thread, asyncio.run joined the abandoned executor
    # worker — exit waited out the mock's full 20s hold.)
    script = tmp_path / "keep.lua"
    script.write_text("--%%keep-alive:true\n--%%mode:online\nprint('KA')\n")
    home = tmp_path / "home"
    home.mkdir()
    _MockHc3.hold_refresh = 20.0
    proc = spawn_for_ctrl_c(
        [sys.executable, "-m", "flua", str(script)],
        env=_hc3_env(mock_hc3, str(home)),
        cwd=tmp_path,  # isolated from the developer's .directives
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        # the keep-alive long poll must be in flight (the handler holds it
        # 20s) — the request record lands when the handler starts
        deadline = time.monotonic() + 5.0
        while "/api/refreshStates" not in _MockHc3.requests_seen:
            if time.monotonic() > deadline:
                raise AssertionError("long poll never reached the mock HC3")
            time.sleep(0.02)
        started = time.monotonic()
        proc.send_signal(signal.SIGINT)
        # Poll: signal scheduling jitter on a loaded runner must not fail
        # the wait (same flake family as the 0.1.61 MCP release failure) —
        # the promptness assert below is the real contract.
        deadline = time.monotonic() + 30.0
        while proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.1)
        if proc.poll() is None:
            proc.kill()
        _out, err = proc.communicate(timeout=10)
    finally:
        _MockHc3.hold_refresh = 0.0
        if proc.poll() is None:
            proc.kill()
    # prompt exit, not the 20s hold — 8s absorbs CI scheduling jitter
    # while still being far from the mock's hold time
    assert time.monotonic() - started < 8.0
    if proc.returncode == 130:
        assert "Goodbye!" in err.decode()  # the friendly Ctrl-C farewell (pipes: no ANSI)
    else:
        # a prompt signal-death instead of the handled 130: SIGINT raced the
        # interpreter's own delivery and crashed the process (lupa/CPython
        # 3.13 on Linux under CI load — live-verified 0.1.149, segfault
        # -11; flua installs no signal handler that enters Lua, the
        # KeyboardInterrupt path is the plain one). The promptness bound
        # above is the contract this test owns; the graceful path stays
        # pinned by the 130 branch above.
        assert proc.returncode < 0, f"expected SIGINT exit 130, got {proc.returncode}"


def test_cli_main_file_offline_directive_forces_sim(tmp_path, mock_hc3) -> None:
    # the MAIN QA's --%%offline:true (peeked before the engine starts)
    # selects offline mode even with HC3 credentials present
    script = tmp_path / "main.lua"
    script.write_text(
        "--%%offline:true\n"
        "-- --------------- EOH ---------------\n"
        "setTimeout(function()\n"
        "  local d, s = api.get('/devices/45')\n"
        "  print('MODE', s)\n"
        "end, 20)\n"
    )
    home = tmp_path / "home"
    home.mkdir()
    result = subprocess.run(
        [sys.executable, "-m", "flua", str(script)],
        env=_hc3_env(mock_hc3, str(home)),
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "MODE 404" in result.stdout  # served by the sim, never forwarded
    assert not any(r.startswith("/api/devices/45") for r in _MockHc3.requests_seen)


def test_cli_main_file_mode_offline_forces_sim(tmp_path, mock_hc3) -> None:
    # the MAIN QA's --%%mode:offline (peeked before the engine starts)
    # selects offline mode even with HC3 credentials present
    script = tmp_path / "main.lua"
    script.write_text(
        "--%%mode:offline\n"
        "-- --------------- EOH ---------------\n"
        "setTimeout(function()\n"
        "  local d, s = api.get('/devices/45')\n"
        "  print('MODE', s)\n"
        "end, 20)\n"
    )
    home = tmp_path / "home"
    home.mkdir()
    result = subprocess.run(
        [sys.executable, "-m", "flua", str(script)],
        env=_hc3_env(mock_hc3, str(home)),
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "MODE 404" in result.stdout  # served by the sim, never forwarded
    assert not any(r.startswith("/api/devices/45") for r in _MockHc3.requests_seen)


def test_cli_main_file_mode_online_forces_remote_without_credentials(tmp_path) -> None:
    # the MAIN QA's --%%mode:online selects the real HC3 — without HC3
    # credentials the engine refuses to start (like --api remote)
    home = tmp_path / "home"
    home.mkdir()
    script = tmp_path / "main.lua"
    script.write_text("--%%mode:online\nprint('x')\n")
    result = subprocess.run(
        [sys.executable, "-m", "flua", str(script)],
        env={
            **{k: v for k, v in os.environ.items() if not k.startswith("HC3_")},
            "HOME": str(home),
        },
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 2
    assert "HC3_URL" in result.stderr


@pytest.mark.asyncio
async def test_offline_directive_pins_secondary_qa_to_sim(
    tmp_path, capsys, mock_hc3, monkeypatch
) -> None:
    # in an online run, a SECONDARY QA with --%%offline:true stays in the sim
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HC3_URL", mock_hc3)
    monkeypatch.setenv("HC3_USER", "admin")
    monkeypatch.setenv("HC3_PASSWORD", "secret")
    a = tmp_path / "a.lua"
    a.write_text(
        "setTimeout(function() local d, s = api.get('/devices/45'); "
        "print('A', s, d and d.name) end, 20)\n"
    )
    b = tmp_path / "b.lua"
    b.write_text(
        "--%%offline:true\n"
        "-- --------------- EOH ---------------\n"
        "setTimeout(function() local d, s = api.get('/devices/45'); print('B', s) end, 30)\n"
    )
    engine = LuaEngine(api_mode="remote")
    await engine.start()
    try:
        engine.load_qa_file(str(a))
        engine.load_qa_file(str(b))
        out = await _wait_for_output(capsys, "B 404")
    finally:
        await engine.stop()
    assert "A 200 hc3-device" in out  # the online QA reaches the mock HC3
    assert "B 404" in out  # the pinned QA stays in the sim


@pytest.mark.asyncio
async def test_mode_directive_pins_secondary_qa_to_sim(
    tmp_path, capsys, mock_hc3, monkeypatch
) -> None:
    # like test_offline_directive_pins_secondary_qa_to_sim, but with the
    # canonical --%%mode:offline
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HC3_URL", mock_hc3)
    monkeypatch.setenv("HC3_USER", "admin")
    monkeypatch.setenv("HC3_PASSWORD", "secret")
    a = tmp_path / "a.lua"
    a.write_text(
        "setTimeout(function() local d, s = api.get('/devices/45'); "
        "print('A', s, d and d.name) end, 20)\n"
    )
    b = tmp_path / "b.lua"
    b.write_text(
        "--%%mode:offline\n"
        "-- --------------- EOH ---------------\n"
        "setTimeout(function() local d, s = api.get('/devices/45'); print('B', s) end, 30)\n"
    )
    engine = LuaEngine(api_mode="remote")
    await engine.start()
    try:
        engine.load_qa_file(str(a))
        engine.load_qa_file(str(b))
        out = await _wait_for_output(capsys, "B 404")
    finally:
        await engine.stop()
    assert "A 200 hc3-device" in out  # the online QA reaches the mock HC3
    assert "B 404" in out  # the pinned QA stays in the sim


def test_cli_default_mode_is_offline(tmp_path, monkeypatch) -> None:
    # no --api flag and no --%%mode directive: OFFLINE is the default —
    # no HC3 credentials are needed (online is opt-in via --%%mode)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.delenv("HC3_URL", raising=False)
    monkeypatch.delenv("HC3_HOST", raising=False)
    script = tmp_path / "x.lua"
    script.write_text("print('x')\n")
    result = subprocess.run(
        [sys.executable, "-m", "flua", str(script)],
        env={
            **{k: v for k, v in os.environ.items() if not k.startswith("HC3_")},
            "HOME": str(home),
        },
        cwd=tmp_path,  # isolated from the developer's .directives
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "mode offline" in result.stdout  # the sim is the default
    assert "x" in result.stdout


def test_cli_mode_online_directive_selects_hc3(tmp_path, mock_hc3) -> None:
    # --%%mode:online in the QA's header overrides the offline default —
    # the QA's api.* then talks to the real HC3
    script = tmp_path / "main.lua"
    script.write_text(
        "--%%mode:online\n"
        "setTimeout(function()\n"
        "  local d, s = api.get('/devices/45')\n"
        "  print('MODE', s, d and d.name)\n"
        "end, 20)\n"
    )
    home = tmp_path / "home"
    home.mkdir()
    result = subprocess.run(
        [sys.executable, "-m", "flua", str(script)],
        env=_hc3_env(mock_hc3, str(home)),
        cwd=tmp_path,  # isolated from the developer's .directives
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "mode online" in result.stdout
    assert "MODE 200 hc3-device" in result.stdout


@pytest.mark.asyncio
async def test_devices_list_is_union_of_sim_and_hc3(
    tmp_path, capsys, mock_hc3, monkeypatch
) -> None:
    # online: api.get('/devices') serves the UNION of the emulated QAs and
    # the HC3's devices — the developer feels at home on the controller.
    # An offline-pinned QA always sees the sim only.
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HC3_URL", mock_hc3)
    monkeypatch.setenv("HC3_USER", "admin")
    monkeypatch.setenv("HC3_PASSWORD", "secret")
    a = tmp_path / "a.lua"
    a.write_text(
        "setTimeout(function()\n"
        "  local ds = api.get('/devices')\n"
        "  print('A', #ds, ds[1].name, ds[2].name, ds[3].name)\n"
        "end, 20)\n"
    )
    b = tmp_path / "b.lua"
    b.write_text(
        "--%%mode:offline\n"
        "-- --------------- EOH ---------------\n"
        "setTimeout(function()\n"
        "  local ds = api.get('/devices')\n"
        "  print('B', #ds)\n"
        "end, 30)\n"
    )
    engine = LuaEngine(api_mode="remote")
    await engine.start()
    try:
        engine.load_qa_file(str(a))
        engine.load_qa_file(str(b))
        out = await _wait_for_output(capsys, "B 3")
    finally:
        await engine.stop()
    # QA a + QA b + the controller's device 1 (merged struct) + the two
    # HC3 devices
    assert "A 5" in out
    assert "hc3-device" in out and "hc3-other" in out
    assert "hc3-controller" in out  # device 1 is the HC3's real struct
    assert "B 3" in out  # the offline-pinned QA sees the sim only (1 + a + b)


@pytest.mark.asyncio
async def test_devices_list_warns_when_seed_shadows_hc3_device(
    tmp_path, capsys, mock_hc3, monkeypatch, caplog
) -> None:
    # online: a seeded device whose id also exists on the HC3 shadows the
    # real one — reads AND actions on that id use the emulated copy. flua
    # warns at startup (stderr) and once per id in the /devices union.
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HC3_URL", mock_hc3)
    monkeypatch.setenv("HC3_USER", "admin")
    monkeypatch.setenv("HC3_PASSWORD", "secret")
    seed = {"devices": [{"id": 45, "name": "seed-twin", "type": "com.fibaro.binarySwitch"}]}
    a = tmp_path / "a.lua"
    a.write_text(
        "setTimeout(function()\n"
        "  local d45 = nil\n"
        "  for _, d in ipairs(api.get('/devices')) do\n"
        "    if d.id == 45 then d45 = d end\n"
        "  end\n"
        "  api.get('/devices')\n"  # second list: still one warning per id
        "  print('NAME', d45 and d45.name)\n"
        "  print('DONE')\n"
        "end, 20)\n"
    )
    with caplog.at_level(logging.WARNING, logger="flua.engine"):
        engine = LuaEngine(api_mode="remote", seed=seed)
    assert any("seeded house" in r.message for r in caplog.records)
    await engine.start()
    try:
        engine.load_qa_file(str(a))
        out = await _wait_for_output(capsys, "DONE")
    finally:
        await engine.stop()
    assert "device 45 exists in the emulator and on the HC3" in out
    assert out.count("device 45 exists") == 1
    assert "NAME seed-twin" in out  # the emulated copy wins the list


@pytest.mark.asyncio
async def test_device_id_pin_warns_when_online(
    tmp_path, capsys, mock_hc3, monkeypatch, caplog
) -> None:
    # online: --%%deviceId pins an emulated QA to a fixed id — any same-id
    # HC3 device is shadowed, and flua says so when the pin is used
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HC3_URL", mock_hc3)
    monkeypatch.setenv("HC3_USER", "admin")
    monkeypatch.setenv("HC3_PASSWORD", "secret")
    a = tmp_path / "a.lua"
    a.write_text("--%%deviceId:45\nprint('hi')\n")
    with caplog.at_level(logging.WARNING, logger="flua.engine"):
        engine = LuaEngine(api_mode="remote")
        await engine.start()
        try:
            engine.load_qa_file(str(a))
            await _wait_for_output(capsys, "hi")
        finally:
            await engine.stop()
    assert any(
        "deviceId:45" in r.message and "shadowed" in r.message for r in caplog.records
    )


def test_cli_remote_requires_hc3_url(tmp_path, monkeypatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.delenv("HC3_URL", raising=False)
    monkeypatch.delenv("HC3_HOST", raising=False)
    script = tmp_path / "x.lua"
    script.write_text("print('x')\n")
    result = subprocess.run(
        [sys.executable, "-m", "flua", "--api", "remote", str(script)],
        env={
            **{k: v for k, v in os.environ.items() if not k.startswith("HC3_")},
            "HOME": str(home),
        },
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 2
    assert "HC3_URL" in result.stderr


# -- --tool/-t: HC3 file transfer tools ------------------------------------------


def _tool_project(tmp_path, name: str = "Proj") -> tuple[Path, Path]:
    main = tmp_path / "main.lua"
    main.write_text(
        f"--%%name:{name}\n"
        "--%%type:com.fibaro.binarySwitch\n"
        "--%%file:lib.lua,lib\n"
        "-- --------------- EOH ---------------\n"
        "print(helper())\n"
    )
    lib = tmp_path / "lib.lua"
    lib.write_text("function helper() return 42 end\n")
    return main, lib


def test_tool_download_qa_unpacks_to_directory(tmp_path, mock_hc3) -> None:
    home = tmp_path / "home"
    home.mkdir()
    target = tmp_path / "out"
    result = subprocess.run(
        [sys.executable, "-m", "flua", "--tool", "downloadQA", "45", "-d", str(target)],
        env=_hc3_env(mock_hc3, str(home)),
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    main = (target / "downloaded_main_45.lua").read_text(encoding="utf-8")
    assert "--%%name:OLD" in main  # the QA's declared name is kept, not the rename
    assert "--%%file:downloaded_lib_45.lua,lib" in main
    assert "print('MAIN')" in main
    # the UI structures translate back to --%%u rows, with callback names
    assert (
        "--%%u:{{label='lbl',text='Status'},{button='goBtn',text='Go',onReleased='goNow'}}"
    ) in main
    assert (
        "--%%u:{slider='dim',text='Brightness',min='0',max='100',step='1',"
        "value='50',onChanged='dimChanged'}"
    ) in main
    # the QA's declared variables are kept (there are none here); a runtime
    # quickAppVariable is NOT dragged back in as a default
    assert "--%%var:speed" not in main
    # run-mode directives reset: a download is mode-agnostic
    assert "--%%mode:offline" not in main
    # extras are namespaced <name>_<file>_<id>.lua, so several downloads can
    # share a directory
    assert "function helper() return 42 end" in (
        target / "downloaded_lib_45.lua"
    ).read_text(encoding="utf-8")


def test_tool_download_qa_falls_back_to_get_export(tmp_path, mock_hc3) -> None:
    # some firmware 400s the export POST altogether; the tool falls back to
    # the deprecated-but-working GET
    _MockHc3.export_post_rejects = True
    home = tmp_path / "home"
    home.mkdir()
    target = tmp_path / "out"
    result = subprocess.run(
        [sys.executable, "-m", "flua", "--tool", "downloadQA", "45", "-d", str(target)],
        env=_hc3_env(mock_hc3, str(home)),
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert (target / "downloaded_main_45.lua").exists()
    assert (target / "downloaded_lib_45.lua").exists()  # fetched through the GET fallback


def test_tool_upload_qa_posts_packaged_fqa(tmp_path, mock_hc3) -> None:
    home = tmp_path / "home"
    home.mkdir()
    main, _lib = _tool_project(tmp_path)
    result = subprocess.run(
        [sys.executable, "-m", "flua", "-t", "uploadQA", str(main), "--room", "7"],
        env=_hc3_env(mock_hc3, str(home)),
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "uploaded Proj — HC3 device id 300" in result.stdout
    assert len(_MockHc3.uploaded) == 1
    fqa = _MockHc3.uploaded[0]
    assert fqa["name"] == "Proj"
    assert fqa["type"] == "com.fibaro.binarySwitch"
    assert [f["name"] for f in fqa["files"]] == ["main", "lib"]
    assert "print(helper())" in fqa["files"][0]["content"]
    assert "function helper()" in fqa["files"][1]["content"]


def _downloaded_project(tmp_path, name: str = "downloaded", qa_id: int = 45) -> Path:
    # a downloadQA-shaped project: <name>_main_<id>.lua + namespaced extras
    main = tmp_path / f"{name}_main_{qa_id}.lua"
    main.write_text(
        f"--%%name:{name}\n"
        "--%%type:com.fibaro.binarySwitch\n"
        f"--%%file:{name}_lib_{qa_id}.lua,lib\n"
        "-- --------------- EOH ---------------\n"
        "print(helper())\n"
    )
    (tmp_path / f"{name}_lib_{qa_id}.lua").write_text(
        "function helper() return 42 end\n"
    )
    return main


def _seed_qa_files(qa_id: int = 45) -> None:
    # the QA exists on the "controller" with stale main+lib files — the
    # per-file diff sees them as existing-but-changed and bulk-PUTs them
    _MockHc3.files = {
        qa_id: [
            {
                "name": "main",
                "type": "lua",
                "isMain": True,
                "isOpen": False,
                "content": "old main\n",
            },
            {
                "name": "lib",
                "type": "lua",
                "isMain": False,
                "isOpen": False,
                "content": "old lib\n",
            },
        ]
    }


def test_tool_upload_qa_updates_id_from_qualified_main(tmp_path, mock_hc3) -> None:
    # a downloaded <Name>_main_<id>.lua carries the HC3 id — uploadQA updates
    # that QA instead of creating a new one
    home = tmp_path / "home"
    home.mkdir()
    _seed_qa_files()
    main = _downloaded_project(tmp_path)
    result = subprocess.run(
        [sys.executable, "-m", "flua", "--tool", "uploadQA", str(main)],
        env=_hc3_env(mock_hc3, str(home)),
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "updated QA 45 from downloaded (2 files" in result.stdout  # prefix: sync extras follow
    assert _MockHc3.uploaded == []  # no new QA was created
    assert len(_MockHc3.file_updates) == 1
    qa_id, files = _MockHc3.file_updates[0]
    assert qa_id == 45
    assert [f["name"] for f in files] == ["main", "lib"]


def test_tool_upload_qa_resolves_qa_name_in_cwd(tmp_path, mock_hc3) -> None:
    # a bare QA name finds <sanitized>_main_<id>.lua in the current directory
    home = tmp_path / "home"
    home.mkdir()
    _seed_qa_files()
    _downloaded_project(tmp_path)
    result = subprocess.run(
        [sys.executable, "-m", "flua", "--tool", "uploadQA", "downloaded"],
        env=_hc3_env(mock_hc3, str(home)),
        cwd=tmp_path,  # the project files live here
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "updated QA 45 from downloaded (2 files" in result.stdout  # prefix: sync extras follow
    assert len(_MockHc3.file_updates) == 1


def test_tool_update_qa_puts_all_files(tmp_path, mock_hc3) -> None:
    home = tmp_path / "home"
    home.mkdir()
    _seed_qa_files()
    main, _lib = _tool_project(tmp_path, name="Upd")
    result = subprocess.run(
        [sys.executable, "-m", "flua", "--tool=updateQA", "45", str(main)],
        env=_hc3_env(mock_hc3, str(home)),
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "updated QA 45 from Upd (2 files" in result.stdout  # prefix: sync extras follow
    assert len(_MockHc3.file_updates) == 1
    qa_id, files = _MockHc3.file_updates[0]
    assert qa_id == 45
    assert [f["name"] for f in files] == ["main", "lib"]
    assert files[0]["isMain"] is True and files[1]["isMain"] is False
    assert files[0]["type"] == "lua" and files[1]["type"] == "lua"
    assert _MockHc3.file_posts == [] and _MockHc3.file_deletes == []


def test_tool_update_qa_adds_and_removes_files(tmp_path, mock_hc3) -> None:
    # the reported 500: the controller's file SET differs from the package.
    # A new --%%file must go through POST and a dropped file through DELETE —
    # never through the bulk PUT, which 500s on a name it does not already have.
    home = tmp_path / "home"
    home.mkdir()
    _MockHc3.files = {
        45: [
            {
                "name": "main",
                "type": "lua",
                "isMain": True,
                "isOpen": False,
                "content": "old main\n",
            },
            {
                "name": "lib",
                "type": "lua",
                "isMain": False,
                "isOpen": False,
                "content": "old lib\n",
            },
            {
                "name": "stale",
                "type": "lua",
                "isMain": False,
                "isOpen": False,
                "content": "old stale\n",
            },
        ]
    }
    main = tmp_path / "main.lua"
    main.write_text(
        "--%%name:Struct\n"
        "--%%type:com.fibaro.binarySwitch\n"
        "--%%file:lib.lua,lib\n"
        "--%%file:extra.lua,extra\n"
        "-- --------------- EOH ---------------\n"
        "print(helper())\n"
    )
    (tmp_path / "lib.lua").write_text("function helper() return 42 end\n")
    (tmp_path / "extra.lua").write_text("EXTRA = true\n")
    result = subprocess.run(
        [sys.executable, "-m", "flua", "--tool=updateQA", "45", str(main)],
        env=_hc3_env(mock_hc3, str(home)),
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert [body["name"] for _qa_id, body in _MockHc3.file_posts] == ["extra"]
    assert [name for _qa_id, name in _MockHc3.file_deletes] == ["stale"]
    # the changed existing files (main, lib) go through the bulk PUT; the
    # new "extra" and the removed "stale" never ride along
    qa_id, files = _MockHc3.file_updates[0]
    assert qa_id == 45
    assert [f["name"] for f in files] == ["main", "lib"]


def test_tool_unknown_command(tmp_path) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "flua", "--tool", "bogus"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 2
    assert "unknown tool" in result.stderr


def test_cli_tool_listing(tmp_path) -> None:
    # a bare --tool (or --tool help, or -t) lists the installed tools
    for args in (["--tool"], ["--tool", "help"], ["-t"]):
        result = subprocess.run(
            [sys.executable, "-m", "flua", *args],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        for tool in ("downloadQA", "updateQA", "uploadQA"):
            assert tool in result.stdout
        assert "flua --tool <name> --help" in result.stdout


def test_api_remote_overrides_main_qa_offline_pin(
    tmp_path, capsys, mock_hc3, monkeypatch
) -> None:
    # the Dirigera report: the main QA's --%%mode:offline used to pin its
    # api.* calls to the sim even under an explicit --api remote — the flag
    # now overrides the MAIN QA's pin (secondary QAs' pins stay their own
    # feature). _FLUA.mode reports online too.
    monkeypatch.setenv("HOME", str(tmp_path / "home"))  # isolate from the user's ~/.env
    monkeypatch.setenv("HC3_URL", mock_hc3)
    monkeypatch.setenv("HC3_USER", "admin")
    monkeypatch.setenv("HC3_PASSWORD", "secret")
    script = tmp_path / "pinned.lua"
    script.write_text(
        "--%%mode:offline\n"
        "function QuickApp:onInit()\n"
        "  print('MODE', _FLUA.mode)\n"
        "  local info = api.get('/settings/info')\n"
        "  print('SERIAL', info and info.serialNumber)\n"
        "  _FLUA.exit(0)\n"
        "end\n"
    )
    result = subprocess.run(
        [sys.executable, "-m", "flua", "--api", "remote", "--nogreet", str(script)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "MODE online" in result.stdout  # the pin no longer applies
    assert "SERIAL HC3-00000001" in result.stdout  # the MOCK HC3's serial, not the sim's


# -- the self-installing icon set example (examples/iconInstall.lua) ----------


def _icon_png(rgb: tuple[int, int, int]) -> bytes:
    import struct
    import zlib

    def chunk(typ: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + typ
            + data
            + struct.pack(">I", zlib.crc32(typ + data) & 0xFFFFFFFF)
        )

    sig = b"\x89PNG\r\n\x1a\n"
    ihdr = struct.pack(">IIBBBBB", 128, 128, 8, 2, 0, 0, 0)
    raw = b"".join(b"\x00" + bytes(rgb) * 128 for _ in range(128))
    return sig + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


RED = _icon_png((255, 0, 0))
GREEN = _icon_png((0, 255, 0))
BLUE = _icon_png((0, 0, 255))


class _IconHc3(BaseHTTPRequestHandler):
    # a stateful icon library: sets listed here are served byte-identical on
    # the asset tree; POST /api/icons installs a new set with id 9000.
    # User777 serves BLUE art (never matches the example's red/green icons);
    # add_matching() adds User888 serving the matching art.
    uploads = 0
    matching = False

    def do_GET(self):
        if self.path == "/api/icons":
            entries = [
                {"id": 777, "deviceType": "com.fibaro.binarySwitch",
                 "iconSetName": "User777", "fileExtension": "png"},
            ]
            if _IconHc3.matching:
                entries.append(
                    {"id": 888, "deviceType": "com.fibaro.binarySwitch",
                     "iconSetName": "User888", "fileExtension": "png"}
                )
            self._json({"device": entries})
            return
        if self.path.startswith("/assets/userIcons/devices/User777/User7770.png"):
            self._blob(BLUE)
            return
        if self.path.startswith("/assets/userIcons/devices/User777/User777100.png"):
            self._blob(BLUE)
            return
        if self.path.startswith("/assets/userIcons/devices/User888/User8880.png"):
            self._blob(RED)
            return
        if self.path.startswith("/assets/userIcons/devices/User888/User888100.png"):
            self._blob(GREEN)
            return
        if self.path.startswith("/assets/userIcons/devices/User9000/User90000.png"):
            self._blob(RED)
            return
        if self.path.startswith("/assets/userIcons/devices/User9000/User9000100.png"):
            self._blob(GREEN)
            return
        if self.path == "/icons-src/icon0.png":
            self._blob(RED)
            return
        if self.path == "/icons-src/icon100.png":
            self._blob(GREEN)
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length)
        assert self.path == "/api/icons"
        assert b'name="type"' in body and b"\r\n\r\ndevice\r\n" in body
        assert b'name="deviceTemplate"' in body and b"com.fibaro.binarySwitch" in body
        assert b'name="icon0"' in body and b'name="icon100"' in body
        assert body.count(b"\x89PNG") == 2
        _IconHc3.uploads += 1
        self._json({"id": 9000, "iconSetName": "User9000", "fileExtension": "png"}, status=201)

    def _json(self, payload, status=200):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _blob(self, data):
        self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


async def _icon_install_wait(capsys, needle: str, timeout: float = 8.0) -> str:
    out = ""
    deadline = time.monotonic() + timeout
    while needle not in out:
        if time.monotonic() > deadline:
            raise AssertionError(f"not seen: {needle!r}; output so far:\n{out}")
        await asyncio.sleep(0.02)
        out += capsys.readouterr().out
    return out


def _start_icon_hc3(monkeypatch) -> ThreadingHTTPServer:
    _IconHc3.uploads = 0
    _IconHc3.matching = False
    server = ThreadingHTTPServer(("127.0.0.1", 0), _IconHc3)
    threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    ).start()
    monkeypatch.setenv("HC3_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("HC3_USER", "admin")
    monkeypatch.setenv("HC3_PASSWORD", "secret")
    return server


@pytest.mark.asyncio
async def test_example_icon_install_uploads_on_fresh_install(
    tmp_path, capsys, monkeypatch
) -> None:
    # first start, no flag: the QA downloads its icons and scans the
    # library — the mock's User888 serves the identical art, so the scan
    # FINDS it (no upload; the deviceIcon and the flag get the found id)
    server = _start_icon_hc3(monkeypatch)
    try:
        _IconHc3.matching = True
        engine = LuaEngine(api_mode="remote")
        await engine.start()
        try:
            example = Path(__file__).resolve().parent.parent / "examples" / "iconInstall.lua"
            qa_id, err = engine.load_qa_file(
                str(example),
                directives=[
                    f'var:iconURL0="http://127.0.0.1:{server.server_port}/icons-src/icon0.png"',
                    f'var:iconURL100="http://127.0.0.1:{server.server_port}/icons-src/icon100.png"',
                ],
            )
            assert qa_id is not None and err is None
            await _icon_install_wait(capsys, "found existing icon set 888")
            assert _IconHc3.uploads == 0  # byte match — nothing to upload
            device = engine.api.state.devices[qa_id]
            assert device["properties"]["deviceIcon"] == 888
            assert (
                engine.api.state.plugin_variables[qa_id]["installedIconSet"]["value"]
                == "888"
            )
        finally:
            await engine.stop()
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.asyncio
async def test_example_icon_install_restart_with_flag_skips(
    tmp_path, capsys, monkeypatch
) -> None:
    # the stored id is still listed: one cheap liveness check, no scan, no
    # upload, and the user's deviceIcon is left alone
    server = _start_icon_hc3(monkeypatch)
    try:
        engine = LuaEngine(api_mode="remote")
        await engine.start()
        try:
            engine.api.state.plugin_variables[5000] = {
                "installedIconSet": {
                    "name": "installedIconSet", "value": "777", "isHidden": True,
                }
            }
            example = Path(__file__).resolve().parent.parent / "examples" / "iconInstall.lua"
            qa_id, err = engine.load_qa_file(str(example))
            assert qa_id is not None and err is None
            await _icon_install_wait(capsys, "already installed — leaving deviceIcon alone")
            assert _IconHc3.uploads == 0
            # the user's deviceIcon is respected: the QA must not set it
            assert engine.api.state.devices[qa_id]["properties"].get("deviceIcon") != 777
        finally:
            await engine.stop()
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.asyncio
async def test_example_icon_install_stale_flag_reinstalls(
    tmp_path, capsys, monkeypatch
) -> None:
    # the stored id is gone from the library (deleted via the icon manager):
    # the QA treats it as missing and uploads a fresh set
    server = _start_icon_hc3(monkeypatch)
    try:
        engine = LuaEngine(api_mode="remote")
        await engine.start()
        try:
            # a stored id the mock's library does not list
            engine.api.state.plugin_variables[5000] = {
                "installedIconSet": {
                    "name": "installedIconSet", "value": "9999", "isHidden": True,
                }
            }
            example = Path(__file__).resolve().parent.parent / "examples" / "iconInstall.lua"
            qa_id, err = engine.load_qa_file(
                str(example),
                directives=[
                    f'var:iconURL0="http://127.0.0.1:{server.server_port}/icons-src/icon0.png"',
                    f'var:iconURL100="http://127.0.0.1:{server.server_port}/icons-src/icon100.png"',
                ],
            )
            assert qa_id is not None and err is None
            await _icon_install_wait(capsys, "uploaded new icon set 9000")
            assert _IconHc3.uploads == 1
            device = engine.api.state.devices[qa_id]
            assert device["properties"]["deviceIcon"] == 9000
            assert (
                engine.api.state.plugin_variables[qa_id]["installedIconSet"]["value"]
                == "9000"
            )
        finally:
            await engine.stop()
    finally:
        server.shutdown()
        server.server_close()


def test_hc3_remote_sends_fibaro_version_header() -> None:
    # the engine's remote REST rides X-Fibaro-Version: 2 like the web UI's
    # interceptor (the QA-context shape); version="1" opts out for resources
    # whose library listing lives there (GET /api/icons)
    seen: list = []

    class _Hc3(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.headers.get("X-Fibaro-Version"))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Hc3)
    threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    ).start()
    try:
        from flua.hc3 import Hc3Remote

        remote = Hc3Remote(f"http://127.0.0.1:{server.server_port}/api", "admin", "secret")
        data, status = remote.request("GET", "/icons")
        assert status == 200 and data == {}
        data, status = remote.request("GET", "/icons", version="1")
        assert status == 200
        assert seen == ["2", "1"]
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.asyncio
async def test_readonly_mode_reads_online_but_never_writes(
    tmp_path, capsys, mock_hc3, monkeypatch
) -> None:
    # --%%mode:readonly: the QA reads the live HC3 (device 45) but its
    # writes are refused with 403 before reaching the controller
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HC3_URL", mock_hc3)
    monkeypatch.setenv("HC3_USER", "admin")
    monkeypatch.setenv("HC3_PASSWORD", "secret")
    script = tmp_path / "readonly.lua"
    script.write_text(
        "--%%mode:readonly\n"
        "setTimeout(function()\n"
        "  local dev, status = api.get('/devices/45')\n"
        "  print('READ', status, dev and dev.name)\n"
        "  local data, put = api.put('/devices/45', {properties={userDescription='x'}})\n"
        "  print('WRITE', put)\n"
        "end, 20)\n"
    )
    engine = LuaEngine(api_mode="remote")
    await engine.start()
    try:
        engine.start_qa(str(script), None, {"mode": "readonly"}, str(script))
        out = await _wait_for_output(capsys, "WRITE")
    finally:
        await engine.stop()
    assert "READ 200 hc3-device" in out  # reads pass through
    assert "WRITE 403" in out  # writes are refused


@pytest.mark.asyncio
async def test_readonly_plus_call_runs_actions_but_blocks_writes(
    tmp_path, capsys, mock_hc3, monkeypatch
) -> None:
    # --%%mode:readonly+call: fibaro.call reaches the HC3 (flip a light to
    # see it work); anything else mutating stays refused
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HC3_URL", mock_hc3)
    monkeypatch.setenv("HC3_USER", "admin")
    monkeypatch.setenv("HC3_PASSWORD", "secret")
    script = tmp_path / "readonly_call.lua"
    script.write_text(
        "setTimeout(function()\n"
        "  local dev, status = api.get('/devices/45')\n"
        "  print('READ', status)\n"
        "  local data, call = fibaro.call(45, 'turnOn')\n"
        "  print('CALL', call)\n"
        "  local d, put = api.put('/devices/45', {properties={userDescription='x'}})\n"
        "  print('WRITE', put)\n"
        "end, 20)\n"
    )
    engine = LuaEngine(api_mode="remote")
    await engine.start()
    try:
        engine.start_qa(str(script), None, {"mode": "readonly+call"}, str(script))
        out = await _wait_for_output(capsys, "WRITE")
    finally:
        await engine.stop()
    assert "READ 200" in out
    assert "CALL 202" in out  # the action reached the controller
    assert "WRITE 403" in out  # the write did not
