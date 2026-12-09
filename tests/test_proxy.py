"""Proxy mode (--%%mode:proxy): mirror a QA onto the real HC3.

Tests run against a local mock HC3 (a threaded HTTP server), never a real
controller. The mock plays both sides: it answers the controller-side REST
calls (deploy/reuse/CONNECT/updateProperty/...) and, where a test needs it,
acts as the proxy posting actions/UI events back into the emulator's
callback server.
"""

import asyncio
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote

import pytest

pytest.importorskip("lupa")

from flua.engine import LuaEngine  # noqa: E402

pytestmark = pytest.mark.slow  # real wall-clock waits (sleeps, settles, timeouts)

REPO_ROOT = Path(__file__).resolve().parent.parent


class _MockHc3(BaseHTTPRequestHandler):
    """A tiny HC3 that understands exactly what proxy mode calls."""

    devices: dict[int, dict] = {}
    next_id: int = 100
    requests: list[tuple[str, str, object]] = []  # (method, path, body)
    raw_bodies: list[bytes] = []  # every request body as it arrived on the wire
    refresh_events: list[dict] = []  # served on the next refreshStates poll
    uploaded: list[dict] = []  # decoded .fqa packages (POST /quickApp)
    reject_name_filter: bool = False  # a firmware that 400s the unofficial ?name=
    fail_upload: bool = False  # a controller that rejects the proxy upload
    bare_id_upload: bool = False  # a firmware answering POST /quickApp with a bare int id
    fail_delete: bool = False  # a controller whose DELETE /devices/{id} fails
    latin1_response: bool = False  # a firmware serving non-ASCII names as Latin-1 bytes

    def _send_json(self, data, status: int = 200) -> None:
        payload = json.dumps(data)
        if type(self).latin1_response:
            # some firmware serves non-ASCII names as Latin-1 bytes
            payload = payload.encode("latin-1")
        else:
            payload = payload.encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(payload)
        except OSError:
            pass

    def _read_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        type(self).raw_bodies.append(raw)  # the wire bytes, before parsing
        if not raw:
            return None
        try:
            return json.loads(raw)
        except ValueError:
            return raw.decode()

    @classmethod
    def reset(cls) -> None:
        cls.devices = {}
        cls.next_id = 100
        cls.requests = []
        cls.raw_bodies = []
        cls.queries = []  # the decoded query dicts of every GET, in order
        cls.raw_queries = []  # the raw query strings, as they arrived on the wire
        cls.refresh_events = []
        cls.uploaded = []
        cls.reject_name_filter = False
        cls.fail_upload = False
        cls.bare_id_upload = False
        cls.fail_delete = False
        cls.latin1_response = False
        cls.stale_main = False  # serve a pre-marker proxy main (redeploy path)

    @classmethod
    def seen(cls, method: str, path: str) -> list:
        return [r for r in cls.requests if r[0] == method and r[1] == path]

    # -- handlers ---------------------------------------------------------------

    def do_GET(self):
        path, _, query_string = self.path.partition("?")
        type(self).raw_queries.append(query_string)
        query = {}
        for pair in query_string.split("&"):
            if "=" in pair:
                key, _, value = pair.partition("=")
                query[unquote(key)] = unquote(value)
        type(self).queries.append(query)
        type(self).requests.append((self.command, path, None))
        if path == "/api/refreshStates":
            now = int(time.time())
            events, type(self).refresh_events = type(self).refresh_events, []
            self._send_json(
                {
                    "status": "IDLE",
                    "last": 5,
                    "timestamp": now,
                    "timestampMillis": now * 1000,
                    "events": events,
                }
            )
            return
        if path == "/api/devices":
            # the HC3 filters by name in practice (though the OpenAPI doc
            # omits it), plus parentId/interface — decoded values only, so
            # a form-style '+' would NOT match a name with a space
            name = query.get("name")
            if name is not None and type(self).reject_name_filter:
                # some firmware answers an error for the unofficial name
                # filter — flua must fall back to the client-side scan
                self._send_json({"error": "bad request"}, 400)
                return
            parent = query.get("parentId")
            interface = query.get("interface")
            found = [
                d
                for d in type(self).devices.values()
                if (name is None or d["name"] == name)
                and (parent is None or str(d.get("parentId")) == parent)
                and (interface is None or interface in (d.get("interfaces") or []))
            ]
            self._send_json(sorted(found, key=lambda d: d["id"]))
            return
        if path.startswith("/api/quickApp/") and path.endswith("/files/main"):
            # the proxy reuse check: a CURRENT proxy's main carries the marker
            from flua.proxy import PROXY_LUA, PROXY_MARKER

            content = (
                "print('OLD PROXY')\n"
                if type(self).stale_main
                else f"{PROXY_MARKER}\n{PROXY_LUA}"
            )
            self._send_json(
                {"name": "main", "type": "lua", "isMain": True, "content": content}
            )
            return
        if path.startswith("/api/devices/"):
            device_id = int(path.rsplit("/", 1)[1])
            device = type(self).devices.get(device_id)
            if device is None:
                self._send_json({"error": "not found"}, 404)
                return
            self._send_json(device)
            return
        self._send_json({"error": "not found"}, 404)

    def do_POST(self):
        path = self.path.split("?")[0]
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        type(self).raw_bodies.append(raw)  # the wire bytes, before parsing
        body = None
        if raw:
            try:
                body = json.loads(raw)
            except ValueError:
                body = raw.decode()
        type(self).requests.append((self.command, path, body))
        if path == "/api/quickApp/import":
            # the web UI's wire format (multipart with file + roomId) — the
            # create endpoint flua uses: preserves the package verbatim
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
            if type(self).fail_upload:
                # the HC3 quirk: the device shell is created BEFORE file
                # processing — a rejected upload can still leave it behind
                device_id = type(self).next_id
                type(self).next_id += 1
                type(self).devices[device_id] = {
                    "id": device_id,
                    "name": fqa["name"],
                    "type": fqa["type"],
                    "interfaces": [],
                    "properties": {},
                    "parentId": 0,
                }
                self._send_json({"error": "upload service wedged"}, 503)
                return
            type(self).uploaded.append(fqa)
            device_id = type(self).next_id
            type(self).next_id += 1
            device = {
                "id": device_id,
                "name": fqa["name"],
                "type": fqa["type"],
                "interfaces": list(fqa.get("initialInterfaces") or []) + ["quickApp"],
                "properties": dict(fqa.get("initialProperties") or {}),
                "parentId": 0,
            }
            type(self).devices[device_id] = device
            if type(self).bare_id_upload:
                # some firmware answers the import with the bare id too
                self._send_json(device_id, 201)
                return
            self._send_json(device, 201)
            return
        if path == "/api/quickApp":
            # the flua client decodes the base64 envelope and sends the raw
            # .fqa JSON body (same contract as the real HC3)
            fqa = body if isinstance(body, dict) and isinstance(body.get("files"), list) else None
            if fqa is None:
                self._send_json({"error": "bad fqa"}, 400)
                return
            if type(self).fail_upload:
                # the HC3 quirk: the device shell is created BEFORE file
                # processing — a rejected upload can still leave it behind
                device_id = type(self).next_id
                type(self).next_id += 1
                type(self).devices[device_id] = {
                    "id": device_id,
                    "name": fqa["name"],
                    "type": fqa["type"],
                    "interfaces": [],
                    "properties": {},
                    "parentId": 0,
                }
                self._send_json({"error": "upload service wedged"}, 503)
                return
            type(self).uploaded.append(fqa)
            device_id = type(self).next_id
            type(self).next_id += 1
            device = {
                "id": device_id,
                "name": fqa["name"],
                "type": fqa["type"],
                "interfaces": list(fqa.get("initialInterfaces") or []) + ["quickApp"],
                "properties": dict(fqa.get("initialProperties") or {}),
                "parentId": 0,
            }
            type(self).devices[device_id] = device
            if type(self).bare_id_upload:
                # some firmware answers POST /quickApp with the bare id
                self._send_json(device_id)
                return
            self._send_json(device)
            return
        if path.startswith("/api/devices/") and "/action/" in path:
            device_id = int(path.split("/")[3])
            if device_id not in type(self).devices:
                self._send_json({"error": "not found"}, 404)
                return
            self._send_json(None, 202)
            return
        if path == "/api/plugins/updateProperty":
            device_id = body.get("deviceId")
            # like the real HC3: the proxy device emits the property event
            now = int(time.time())
            type(self).refresh_events.append(
                {
                    "type": "DevicePropertyUpdatedEvent",
                    "created": now,
                    "createdMillis": now * 1000,
                    "sourceType": "system",
                    "sourceId": 0,
                    "objects": [{"objectType": "device", "objectId": device_id}],
                    "data": {
                        "id": device_id,
                        "property": body.get("propertyName"),
                        "newValue": body.get("value"),
                        "oldValue": None,
                    },
                }
            )
            self._send_json(None, 204)
            return
        if path == "/api/plugins/updateView":
            self._send_json(None, 204)
            return
        if path == "/api/plugins/createChildDevice":
            device_id = type(self).next_id
            type(self).next_id += 1
            child = {
                "id": device_id,
                "name": body["name"],
                "type": body["type"],
                "parentId": body["parentId"],
                "interfaces": body.get("initialInterfaces") or ["quickAppChild"],
                "properties": dict(body.get("initialProperties") or {}),
            }
            type(self).devices[device_id] = child
            self._send_json(child, 201)
            return
        if path == "/api/plugins/interfaces":
            self._send_json(None, 204)
            return
        if path == "/api/plugins/restart":
            self._send_json(None, 204)
            return
        if path.startswith("/api/plugins/") and "/variables" in path:
            self._send_json({"name": "x", "value": None}, 201)
            return
        self._send_json({"error": "not found"}, 404)

    def do_PUT(self):
        body = self._read_body()
        path = self.path.split("?")[0]
        type(self).requests.append((self.command, path, body))
        if path.startswith("/api/devices/"):
            device_id = int(path.rsplit("/", 1)[1])
            device = type(self).devices.get(device_id)
            if device is None:
                self._send_json({"error": "not found"}, 404)
                return
            device.update(body or {})
            self._send_json(None, 204)
            return
        if path.startswith("/api/plugins/") and "/variables" in path:
            self._send_json(None, 204)
            return
        self._send_json({"error": "not found"}, 404)

    def do_DELETE(self):
        path = self.path.split("?")[0]
        type(self).requests.append((self.command, path, None))
        if type(self).fail_delete:
            self._send_json({"error": "delete rejected"}, 500)
            return
        if path.startswith("/api/devices/"):
            device_id = int(path.rsplit("/", 1)[1])
            type(self).devices.pop(device_id, None)
            self._send_json(None, 204)
            return
        if path.startswith("/api/plugins/removeChildDevice/"):
            device_id = int(path.rsplit("/", 1)[1])
            type(self).devices.pop(device_id, None)
            self._send_json(None, 204)
            return
        if path.startswith("/api/plugins/") and "/variables" in path:
            self._send_json(None, 204)
            return
        self._send_json({"error": "not found"}, 404)

    def log_message(self, *args):  # silence
        pass


@pytest.fixture
def mock_hc3():
    _MockHc3.reset()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _MockHc3)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    )
    thread.start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    yield url
    server.shutdown()
    server.server_close()


def add_existing_proxy(proxy_id: int, name: str, device_type: str) -> None:
    _MockHc3.devices[proxy_id] = {
        "id": proxy_id,
        "name": name,
        "type": device_type,
        "interfaces": ["quickApp"],
        "properties": {},
    }


PROXY_SCRIPT = """--%%name:sw
--%%mode:proxy
--%%u:{button="btn",text="Go",onReleased="turnOn"}
-- --------------- EOH ---------------
function QuickApp:onInit()
  print("INIT", self.id, self.name)
  setTimeout(function() self:updateProperty("value", true) end, 20)
end
function QuickApp:turnOn(event)
  local name = type(event) == "table" and (event.elementName or "none") or tostring(event)
  print("TURNON", self.id, name)
end
"""


async def wait_until(predicate, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition not met within timeout")
        await asyncio.sleep(0.01)


async def wait_for_output(capsys, needle: str, timeout: float = 5.0) -> str:
    """Accumulate stdout until ``needle`` appears (capsys reads consume)."""
    seen = ""
    deadline = time.monotonic() + timeout
    while needle not in seen:
        if time.monotonic() > deadline:
            raise AssertionError(f"{needle!r} not printed; saw: {seen}")
        seen += capsys.readouterr().out
        await asyncio.sleep(0.01)
    return seen


def set_hc3_env(monkeypatch, tmp_path, url: str) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HC3_URL", url)
    monkeypatch.setenv("HC3_USER", "admin")
    monkeypatch.setenv("HC3_PASSWORD", "secret")


def write_script(tmp_path, content: str = PROXY_SCRIPT) -> Path:
    script = tmp_path / "sw.lua"
    script.write_text(content)
    return script


@pytest.mark.asyncio
async def test_proxy_flua_mode_reports_proxy(tmp_path, capsys, mock_hc3, monkeypatch) -> None:
    # _FLUA.mode reflects the effective runtime mode — a proxy QA says proxy
    set_hc3_env(monkeypatch, tmp_path, mock_hc3)
    script = write_script(
        tmp_path,
        "--%%name:sw\n--%%mode:proxy\n"
        "function QuickApp:onInit()\n"
        "  print('MODE', _FLUA.mode)\n"
        "end\n",
    )
    engine = LuaEngine(api_mode="remote")
    await engine.start()
    try:
        qa_id, err = engine.load_qa_file(str(script))
        assert err is None, err
        await wait_until(lambda: "MODE proxy" in capsys.readouterr().out)
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_proxy_fresh_deploy_reuses_id_and_connects(
    tmp_path, capsys, mock_hc3, monkeypatch
) -> None:
    # no proxy on the HC3 -> flua uploads one, and the emulated QA runs
    # under the HC3-assigned id (caveat 2)
    set_hc3_env(monkeypatch, tmp_path, mock_hc3)
    script = write_script(tmp_path)
    engine = LuaEngine(api_mode="remote")
    await engine.start()
    try:
        qa_id, err = engine.load_qa_file(str(script))
        assert err is None, err
        assert qa_id == 100  # the proxy's HC3 id, not an engine id
        # wait for the QA's updateProperty timer: proves boot + forwarding
        await wait_until(lambda: _MockHc3.seen("POST", "/api/plugins/updateProperty"))
    finally:
        await engine.stop()
    out = capsys.readouterr().out
    assert "INIT 100 sw" in out  # QA sees the proxy id, keeps its own name
    # the deployed package: name_Proxy, same type, the proxy Lua code
    assert len(_MockHc3.uploaded) == 1
    fqa = _MockHc3.uploaded[0]
    assert fqa["name"] == "sw_Proxy"
    assert fqa["type"] == "com.fibaro.binarySwitch"
    assert "actionHandler" in fqa["files"][0]["content"]
    assert fqa["initialProperties"]["viewLayout"]["$jason"]  # UI travels along
    assert fqa["initialProperties"]["useUiView"] is False  # undeclared -> legacy layout
    # a fresh proxy gets its UI through initialProperties — no redundant PUT
    assert not _MockHc3.seen("PUT", "/api/devices/100")
    # the CONNECT action carries the emulator's ip:port
    connects = [
        r for r in _MockHc3.requests if r[0] == "POST" and r[1] == "/api/devices/100/action/CONNECT"
    ]
    assert connects, "proxy was never told where the emulator listens"
    args = connects[0][2]["args"]
    assert args and args[0]["ip"] and args[0]["port"] > 0


def test_cli_greeting_shows_proxy_mode_and_id(tmp_path, mock_hc3) -> None:
    # the one-line CLI greeting carries the resolved mode and, in proxy
    # mode, the proxy's HC3 id
    script = tmp_path / "sw.lua"
    script.write_text(
        "--%%name:sw\n--%%mode:proxy\n"
        "-- --------------- EOH ---------------\n"
        "function QuickApp:onInit()\n"
        "  setTimeout(function() exit(0) end, 50)\n"
        "end\n"
    )
    home = tmp_path / "home"
    home.mkdir()
    result = subprocess.run(
        [sys.executable, "-m", "flua", str(script)],
        env={
            **{k: v for k, v in os.environ.items() if not k.startswith("HC3_")},
            "HOME": str(home),
            "HC3_URL": mock_hc3,
            "HC3_USER": "admin",
            "HC3_PASSWORD": "secret",
        },
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert re.search(
        r"flua \d+\.\d+\.\d+ \(Lua 5\.\d+, Python 3\.\d+\.\d+\), mode proxy:100",
        result.stdout,
    )


@pytest.mark.asyncio
async def test_proxy_update_property_forwarded_event_comes_from_hc3(
    tmp_path, capsys, mock_hc3, monkeypatch
) -> None:
    # Caveat 1: the emulator pushes updateProperty to the HC3 and does NOT
    # generate its own refresh event — the one event the feed holds is the
    # HC3 proxy's, mirrored through the poll
    set_hc3_env(monkeypatch, tmp_path, mock_hc3)
    script = write_script(tmp_path)
    engine = LuaEngine(api_mode="remote")
    await engine.start()
    try:
        qa_id, err = engine.load_qa_file(str(script))
        assert err is None, err
        await wait_until(lambda: _MockHc3.seen("POST", "/api/plugins/updateProperty"))
        # wait for the HC3's event to come back through the poll
        await wait_until(
            lambda: any(
                entry.get("type") == "DevicePropertyUpdatedEvent"
                for _, entry in engine.api.state.events
            )
        )
        updates = _MockHc3.seen("POST", "/api/plugins/updateProperty")
        assert any(
            update[2] == {"deviceId": qa_id, "propertyName": "value", "value": True}
            for update in updates
        )
        # exactly ONE event for the change (the mirrored HC3 event) — a local
        # duplicate would make it two
        value_events = [
            entry
            for _, entry in engine.api.state.events
            if entry.get("type") == "DevicePropertyUpdatedEvent"
            and (entry.get("data") or {}).get("id") == qa_id
        ]
        assert len(value_events) == 1
        # the local mirror was updated immediately (and by the mirrored event)
        assert engine.api.state.devices[qa_id]["properties"]["value"] is True
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_proxy_existing_reused_and_wrong_type_replaced(
    tmp_path, mock_hc3, monkeypatch
) -> None:
    set_hc3_env(monkeypatch, tmp_path, mock_hc3)
    script = write_script(tmp_path)
    # a matching proxy already exists -> reused, no upload
    add_existing_proxy(57, "sw_Proxy", "com.fibaro.binarySwitch")
    engine = LuaEngine(api_mode="remote")
    await engine.start()
    try:
        qa_id, err = engine.load_qa_file(str(script))
        assert err is None, err
        # the CONNECT rides the loop; wait for it before stopping the engine
        await wait_until(lambda: _MockHc3.seen("POST", "/api/devices/57/action/CONNECT"))
    finally:
        await engine.stop()
    assert qa_id == 57
    assert _MockHc3.uploaded == []
    assert _MockHc3.seen("POST", "/api/devices/57/action/CONNECT")
    # a proxy of the wrong type is deleted and replaced
    _MockHc3.reset()
    add_existing_proxy(57, "sw_Proxy", "com.fibaro.multilevelSwitch")
    engine = LuaEngine(api_mode="remote")
    await engine.start()
    try:
        qa_id, err = engine.load_qa_file(str(script))
        assert err is None, err
    finally:
        await engine.stop()
    assert qa_id == 100  # the fresh proxy's id
    assert _MockHc3.seen("DELETE", "/api/devices/57")
    assert len(_MockHc3.uploaded) == 1


@pytest.mark.asyncio
async def test_proxy_ui_sync_sends_raw_utf8(tmp_path, capsys, mock_hc3, monkeypatch) -> None:
    # non-ASCII UI text (arrows, °C, ∞) must arrive as raw UTF-8, never as
    # \uXXXX escapes — the HC3's JSON parser mangles escapes (BMP -> Latin-1
    # low byte, surrogate pairs -> garbage), but raw UTF-8 bytes round-trip
    # whole. Same wire rule as the .fqa upload path in proxy.py.
    set_hc3_env(monkeypatch, tmp_path, mock_hc3)
    script = write_script(
        tmp_path,
        "--%%name:sw\n"
        "--%%mode:proxy\n"
        '--%%u:{label="l1",text="▲ Up ▼ Down °C ∞"}\n'
        "-- --------------- EOH ---------------\n"
        'function QuickApp:onInit()\n  print("INIT", self.id)\nend\n',
    )
    add_existing_proxy(57, "sw_Proxy", "com.fibaro.binarySwitch")
    engine = LuaEngine(api_mode="remote")
    await engine.start()
    try:
        qa_id, err = engine.load_qa_file(str(script))
        assert err is None, err
        # the reconnect UI sync (sync_proxy_ui) rides the loop
        await wait_until(lambda: _MockHc3.seen("PUT", "/api/devices/57"))
    finally:
        await engine.stop()
    assert qa_id == 57
    ui_puts = [raw for raw in _MockHc3.raw_bodies if b"viewLayout" in raw]
    assert ui_puts, "the UI sync PUT was not recorded"
    for raw in ui_puts:
        assert "▲".encode() in raw  # raw UTF-8 on the wire
        assert "▼".encode() in raw
        assert "°".encode() in raw
        assert "∞".encode() in raw
        assert b"\\u25b2" not in raw  # never the escaped form


@pytest.mark.asyncio
async def test_proxy_name_with_space_is_reused(tmp_path, mock_hc3, monkeypatch) -> None:
    # regression: a QA named "my qa" used to never find its "my qa_Proxy" —
    # the name query reached the HC3 with the space encoded as '+' (the
    # HC3 decodes %-escapes, not form-style '+'; PLua's urlencode sends
    # %20). The wire format is %20 now, so the filter matches.
    set_hc3_env(monkeypatch, tmp_path, mock_hc3)
    script = write_script(
        tmp_path,
        content="--%%name:my qa\n"
        "--%%mode:proxy\n"
        "-- --------------- EOH ---------------\n"
        "function QuickApp:onInit() print('INIT', self.id, self.name) end\n",
    )
    add_existing_proxy(57, "my qa_Proxy", "com.fibaro.binarySwitch")
    engine = LuaEngine(api_mode="remote")
    await engine.start()
    try:
        qa_id, err = engine.load_qa_file(str(script))
        assert err is None, err
        await wait_until(lambda: _MockHc3.seen("POST", "/api/devices/57/action/CONNECT"))
    finally:
        await engine.stop()
    assert qa_id == 57  # the existing proxy, not a new one
    assert _MockHc3.uploaded == []
    # the lookup used the name filter — with the name arriving as %20 on the
    # wire (the HC3 decodes %-escapes, not form-style '+')
    assert {"name": "my qa_Proxy"} in _MockHc3.queries
    assert any("name=my%20qa_Proxy" in raw for raw in _MockHc3.raw_queries)
    assert all("+" not in raw.split("name=", 1)[-1] for raw in _MockHc3.raw_queries)


@pytest.mark.asyncio
async def test_proxy_mode_no_ui_leaves_proxy_ui_untouched(
    tmp_path, mock_hc3, monkeypatch
) -> None:
    # --%%mode:proxy,noUI: the existing proxy is reused and CONNECTed, but
    # its UI properties are NOT pushed — the developer edits the UI in the
    # HC3's own editor and the connect must not clobber it
    set_hc3_env(monkeypatch, tmp_path, mock_hc3)
    script = write_script(
        tmp_path,
        content="--%%name:sw\n"
        "--%%mode:proxy,noUI\n"
        '--%%u:{button="btn",text="Go",onReleased="turnOn"}\n'
        "-- --------------- EOH ---------------\n"
        "function QuickApp:onInit() print('INIT', self.id) end\n",
    )
    add_existing_proxy(57, "sw_Proxy", "com.fibaro.binarySwitch")
    engine = LuaEngine(api_mode="remote")
    await engine.start()
    try:
        qa_id, err = engine.load_qa_file(str(script))
        assert err is None, err
        await wait_until(lambda: _MockHc3.seen("POST", "/api/devices/57/action/CONNECT"))
    finally:
        await engine.stop()
    assert qa_id == 57
    assert _MockHc3.uploaded == []
    assert not _MockHc3.seen("PUT", "/api/devices/57")  # the UI sync is skipped


async def test_proxy_mode_no_ui_fresh_proxy_carries_empty_ui(
    tmp_path, mock_hc3, monkeypatch
) -> None:
    # --%%mode:proxy,noUI with NO existing proxy: the fresh proxy deploys
    # with the EMPTY UI shapes — the developer builds the UI in the HC3's
    # editor from scratch (the QA's --%%u stays on the laptop)
    set_hc3_env(monkeypatch, tmp_path, mock_hc3)
    script = write_script(
        tmp_path,
        content="--%%name:sw\n"
        "--%%mode:proxy,noUI\n"
        '--%%u:{button="btn",text="Go",onReleased="turnOn"}\n'
        "-- --------------- EOH ---------------\n"
        "function QuickApp:onInit() print('INIT', self.id) end\n",
    )
    engine = LuaEngine(api_mode="remote")
    await engine.start()
    try:
        qa_id, err = engine.load_qa_file(str(script))
        assert err is None, err
        await wait_until(lambda: bool(_MockHc3.uploaded))
    finally:
        await engine.stop()
    assert qa_id is not None
    fqa = _MockHc3.uploaded[0]
    initial = fqa.get("initialProperties") or {}
    assert initial.get("uiCallbacks") == []  # the QA's --%%u was NOT pushed
    assert (initial.get("uiView") or []) == []


@pytest.mark.asyncio
async def test_devices_list_has_no_proxy_doublets(
    tmp_path, capsys, mock_hc3, monkeypatch
) -> None:
    # the proxy QA and its HC3 twin share a deviceID — api.get('/devices')
    # serves them ONCE, and the emulated shadow wins
    set_hc3_env(monkeypatch, tmp_path, mock_hc3)
    add_existing_proxy(57, "sw_Proxy", "com.fibaro.binarySwitch")
    script = tmp_path / "sw.lua"
    script.write_text(
        "--%%name:sw\n--%%mode:proxy\n"
        "-- --------------- EOH ---------------\n"
        "function QuickApp:onInit()\n"
        "  local found, name = 0, nil\n"
        "  for _, d in ipairs(api.get('/devices')) do\n"
        "    if d.id == self.id then found = found + 1; name = d.name end\n"
        "  end\n"
        "  print('DOUBLET', found, name)\n"
        "end\n"
    )
    engine = LuaEngine(api_mode="remote")
    await engine.start()
    try:
        qa_id, err = engine.load_qa_file(str(script))
        assert err is None, err
        assert qa_id == 57
        out = await wait_for_output(capsys, "DOUBLET")
        assert "DOUBLET 1 sw" in out  # counted once, with the shadow's name
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_proxy_existing_gets_current_ui_synced(tmp_path, mock_hc3, monkeypatch) -> None:
    # reusing an existing proxy refreshes its UI properties: the user may
    # have edited the --%%u directives between runs
    set_hc3_env(monkeypatch, tmp_path, mock_hc3)
    script = write_script(tmp_path)  # declares button "btn"
    add_existing_proxy(57, "sw_Proxy", "com.fibaro.binarySwitch")
    engine = LuaEngine(api_mode="remote")
    await engine.start()
    try:
        qa_id, err = engine.load_qa_file(str(script))
        assert err is None, err
        assert qa_id == 57
    finally:
        await engine.stop()
    puts = [r for r in _MockHc3.requests if r[0] == "PUT" and r[1] == "/api/devices/57"]
    assert puts, "the existing proxy's UI was not refreshed"
    properties = puts[0][2]["properties"]
    assert set(properties) == {"viewLayout", "uiView", "uiCallbacks"}
    # useUiView is not declared: the HC3's own setting is respected
    assert "useUiView" not in properties
    # the pushed UI reflects the CURRENT --%%u directives, not whatever the
    # proxy carried before
    assert properties["uiView"][0]["components"][0]["name"] == "btn"
    assert properties["uiCallbacks"][0]["name"] == "btn"
    assert properties["viewLayout"]["$jason"]


@pytest.mark.asyncio
async def test_proxy_existing_children_are_shadowed(
    tmp_path, capsys, mock_hc3, monkeypatch
) -> None:
    # reusing a proxy that already has children on the HC3: the emulator
    # shadows them under their HC3 ids, so the QA's initChildDevices finds
    # them, property updates land somewhere, and callbacks route by id
    set_hc3_env(monkeypatch, tmp_path, mock_hc3)
    add_existing_proxy(57, "sw_Proxy", "com.fibaro.binarySwitch")
    _MockHc3.devices[58] = {
        "id": 58,
        "name": "c1",
        "type": "com.fibaro.binarySwitch",
        "parentId": 57,
        "interfaces": ["quickAppChild"],
        "properties": {"value": False},
    }
    script = tmp_path / "kids.lua"
    script.write_text(
        "--%%name:sw\n--%%mode:proxy\n"
        "-- --------------- EOH ---------------\n"
        "function QuickAppChild:turnOn(event) print('CHILD-ON', self.id, tostring(event)) end\n"
        "function QuickApp:onInit()\n"
        "  self:initChildDevices()\n"
        "  local kids = api.get('/devices?parentId='..self.id)\n"
        "  print('KIDS', #kids, kids[1] and kids[1].id, kids[1] and kids[1].name)\n"
        "  setTimeout(function() self.childDevices[58]:updateProperty('value', true) end, 20)\n"
        "end\n"
    )
    engine = LuaEngine(api_mode="remote")
    await engine.start()
    try:
        qa_id, err = engine.load_qa_file(str(script))
        assert err is None, err
        assert qa_id == 57
        out = await wait_for_output(capsys, "KIDS")
        assert "KIDS 1 58 c1" in out  # the QA found the shadowed HC3 child
        # the shadow is proxy-marked and lives under the HC3's id
        assert engine.api.state.devices[58]["parentId"] == 57
        assert engine.api.state.is_proxy(58)
        # the child's updateProperty forwards to the HC3 (not just locally)
        await wait_until(
            lambda: any(
                u[2] == {"deviceId": 58, "propertyName": "value", "value": True}
                for u in _MockHc3.seen("POST", "/api/plugins/updateProperty")
            )
        )
        # a child action callback routes to the child's QuickAppChild method
        await wait_until(lambda: _MockHc3.seen("POST", "/api/devices/57/action/CONNECT"))
        server = engine._proxy_server
        request = urllib.request.Request(
            f"http://127.0.0.1:{server.port}/api/devices/58/action/turnOn",
            data=json.dumps({"args": [9]}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with await asyncio.to_thread(urllib.request.urlopen, request, timeout=5) as response:
            assert response.status == 202
        out = await wait_for_output(capsys, "CHILD-ON")
        assert "CHILD-ON 58 9" in out
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_proxy_child_device_remove_deletes_on_hc3(
    tmp_path, capsys, mock_hc3, monkeypatch
) -> None:
    # api.delete("/plugins/removeChildDevice/"..id) on a proxy child mirrors
    # the delete to the HC3 and drops the local shadow
    set_hc3_env(monkeypatch, tmp_path, mock_hc3)
    add_existing_proxy(57, "sw_Proxy", "com.fibaro.binarySwitch")
    _MockHc3.devices[58] = {
        "id": 58,
        "name": "c1",
        "type": "com.fibaro.binarySwitch",
        "parentId": 57,
        "interfaces": ["quickAppChild"],
        "properties": {"value": False},
    }
    script = tmp_path / "kids.lua"
    script.write_text(
        "--%%name:sw\n--%%mode:proxy\n"
        "-- --------------- EOH ---------------\n"
        "function QuickApp:onInit()\n"
        "  self:initChildDevices()\n"
        "  local stat = select(2, api.delete('/plugins/removeChildDevice/58'))\n"
        "  print('DELETED', stat)\n"
        "  local kids = api.get('/devices?parentId='..self.id)\n"
        "  print('LEFT', #kids)\n"
        "end\n"
    )
    engine = LuaEngine(api_mode="remote")
    await engine.start()
    try:
        qa_id, err = engine.load_qa_file(str(script))
        assert err is None, err
        assert qa_id == 57
        out = await wait_for_output(capsys, "LEFT")
        assert "DELETED 204" in out
        assert "LEFT 0" in out  # the shadow is gone from the emulator
        # the delete was mirrored to the HC3, which owns the child
        assert _MockHc3.seen("DELETE", "/api/plugins/removeChildDevice/58")
        assert 58 not in engine.api.state.devices
        assert not engine.api.state.is_proxy(58)
        # no local DeviceRemovedEvent: the HC3 emits its own, mirrored by the
        # refreshStates poll (a local one would duplicate it)
        assert not any(
            entry.get("type") == "DeviceRemovedEvent" for _, entry in engine.api.state.events
        )
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_proxy_use_ui_view_respects_hc3_unless_declared(
    tmp_path, mock_hc3, monkeypatch
) -> None:
    # an explicit --%%useUiView directive is pushed; without one, the proxy
    # keeps whatever the user configured on the HC3 (legacy viewLayout users)
    set_hc3_env(monkeypatch, tmp_path, mock_hc3)
    add_existing_proxy(57, "sw_Proxy", "com.fibaro.binarySwitch")
    script = write_script(tmp_path)
    engine = LuaEngine(api_mode="remote")
    await engine.start()
    try:
        _qa_id, err = engine.load_qa_file(str(script))
        assert err is None, err
    finally:
        await engine.stop()
    puts = [r for r in _MockHc3.requests if r[0] == "PUT" and r[1] == "/api/devices/57"]
    assert puts and "useUiView" not in puts[0][2]["properties"]
    # now the QA declares the legacy view: the directive is pushed through.
    # (This half also exercises the legacy --%%proxy:true alias end to end.)
    _MockHc3.reset()
    add_existing_proxy(57, "sw_Proxy", "com.fibaro.binarySwitch")
    script.write_text(
        "--%%name:sw\n"
        "--%%proxy:true\n"
        "--%%useUiView:false\n"
        '--%%u:{button="btn",text="Go",onReleased="turnOn"}\n'
        "-- --------------- EOH ---------------\n"
    )
    engine = LuaEngine(api_mode="remote")
    await engine.start()
    try:
        _qa_id, err = engine.load_qa_file(str(script))
        assert err is None, err
    finally:
        await engine.stop()
    puts = [r for r in _MockHc3.requests if r[0] == "PUT" and r[1] == "/api/devices/57"]
    assert puts and puts[0][2]["properties"]["useUiView"] is False


@pytest.mark.asyncio
async def test_proxy_duplicate_proxies_keep_newest(tmp_path, mock_hc3, monkeypatch) -> None:
    set_hc3_env(monkeypatch, tmp_path, mock_hc3)
    script = write_script(tmp_path)
    add_existing_proxy(56, "sw_Proxy", "com.fibaro.binarySwitch")
    add_existing_proxy(57, "sw_Proxy", "com.fibaro.binarySwitch")
    engine = LuaEngine(api_mode="remote")
    await engine.start()
    try:
        qa_id, err = engine.load_qa_file(str(script))
        assert err is None, err
    finally:
        await engine.stop()
    assert qa_id == 57  # newest wins
    assert _MockHc3.seen("DELETE", "/api/devices/56")
    assert _MockHc3.uploaded == []


@pytest.mark.asyncio
async def test_proxy_action_callback_runs_qa(tmp_path, capsys, mock_hc3, monkeypatch) -> None:
    # the HC3 proxy posts device actions back into the emulator's callback
    # server, which runs them through the QA's callAction
    set_hc3_env(monkeypatch, tmp_path, mock_hc3)
    script = write_script(tmp_path)
    engine = LuaEngine(api_mode="remote")
    await engine.start()
    try:
        qa_id, err = engine.load_qa_file(str(script))
        assert err is None, err
        assert qa_id == 100
        # wait for CONNECT: proves the callback server bound (its real port
        # is only known after start())
        await wait_until(lambda: _MockHc3.seen("POST", "/api/devices/100/action/CONNECT"))
        server = engine._proxy_server
        request = urllib.request.Request(
            f"http://127.0.0.1:{server.port}/api/devices/{qa_id}/action/turnOn",
            data=json.dumps({"args": [42]}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        # a synchronous urlopen on the loop would deadlock the server
        with await asyncio.to_thread(urllib.request.urlopen, request, timeout=5) as response:
            assert response.status == 202
        out = await wait_for_output(capsys, "TURNON")
        assert "TURNON 100 42" in out  # the action args reached callAction
        # the action was already recorded by the real HC3: no local duplicate
        action_events = [
            entry
            for _, entry in engine.api.state.events
            if entry.get("type") == "DeviceActionRanEvent"
        ]
        assert action_events == []
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_proxy_ui_event_callback_runs_callback(
    tmp_path, capsys, mock_hc3, monkeypatch
) -> None:
    # the HC3 proxy posts UI events to /api/plugins/callUIEvent (JSON body)
    set_hc3_env(monkeypatch, tmp_path, mock_hc3)
    script = write_script(tmp_path)
    engine = LuaEngine(api_mode="remote")
    await engine.start()
    try:
        qa_id, err = engine.load_qa_file(str(script))
        assert err is None, err
        await wait_until(lambda: _MockHc3.seen("POST", "/api/devices/100/action/CONNECT"))
        server = engine._proxy_server
        request = urllib.request.Request(
            f"http://127.0.0.1:{server.port}/api/plugins/callUIEvent",
            data=json.dumps(
                {"deviceID": qa_id, "eventType": "onReleased", "elementName": "btn"}
            ).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with await asyncio.to_thread(urllib.request.urlopen, request, timeout=5) as response:
            assert response.status == 200
        out = await wait_for_output(capsys, "TURNON")
        assert "TURNON 100 btn" in out
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_proxy_create_child_device_uses_hc3_id(
    tmp_path, capsys, mock_hc3, monkeypatch
) -> None:
    # children of a proxy QA are created on the HC3 and shadowed under the
    # HC3-assigned id
    script = tmp_path / "kids.lua"
    script.write_text(
        "--%%name:kids\n--%%mode:proxy\n"
        "-- --------------- EOH ---------------\n"
        "function QuickApp:onInit()\n"
        "  local child = self:createChildDevice({name='c', type='com.fibaro.binarySwitch'})\n"
        "  print('CHILD', child.id, child.name)\n"
        "end\n"
    )
    set_hc3_env(monkeypatch, tmp_path, mock_hc3)
    engine = LuaEngine(api_mode="remote")
    await engine.start()
    try:
        qa_id, err = engine.load_qa_file(str(script))
        assert err is None, err
        assert qa_id == 100
        out = await wait_for_output(capsys, "CHILD")
        assert "CHILD 101 c" in out  # the HC3-assigned id, not a sim id
        assert _MockHc3.seen("POST", "/api/plugins/createChildDevice")
        assert engine.api.state.devices[101]["parentId"] == 100
        assert engine.api.state.is_proxy(101)
        # the HC3 created the device, so the sim emits no local
        # DeviceCreatedEvent (the poll mirrors the HC3's own event)
        assert not any(
            entry.get("type") == "DeviceCreatedEvent" for _, entry in engine.api.state.events
        )
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_proxy_offline_is_disabled_with_warning(
    tmp_path, capsys, caplog, monkeypatch
) -> None:
    # proxy mode only works online: offline it degrades to a plain QA with a
    # warning and never touches an HC3
    script = write_script(tmp_path)
    engine = LuaEngine()  # api_mode local: no HC3
    await engine.start()
    try:
        qa_id = engine.start_qa(str(script), None, {"mode": "proxy"}, str(script))
        assert qa_id == 5000  # engine id: no proxy involved
        await wait_until(lambda: not engine.has_pending_work())
    finally:
        await engine.stop()
    assert "proxy disabled" in caplog.text
    assert not engine.api.state.is_proxy(qa_id)
    assert capsys.readouterr().out  # the QA still ran normally


async def test_proxy_reuse_falls_back_to_client_scan_when_name_filter_fails(
    tmp_path, mock_hc3, monkeypatch
) -> None:
    # some firmware answers an error for the unofficial ?name= filter — the
    # discovery must fall back to the client-side scan instead of deploying
    # a duplicate proxy on every run (the accumulation bug report)
    set_hc3_env(monkeypatch, tmp_path, mock_hc3)
    _MockHc3.reject_name_filter = True
    add_existing_proxy(57, "sw_Proxy", "com.fibaro.binarySwitch")
    script = write_script(tmp_path)
    engine = LuaEngine(api_mode="remote")
    await engine.start()
    try:
        qa_id, err = engine.load_qa_file(str(script))
        assert err is None, err
        await wait_until(lambda: _MockHc3.seen("POST", "/api/devices/57/action/CONNECT"))
    finally:
        await engine.stop()
    assert qa_id == 57  # reused, not freshly deployed
    assert _MockHc3.uploaded == []


async def test_proxy_deploy_failure_names_the_http_status(
    tmp_path, mock_hc3, monkeypatch
) -> None:
    # when the controller rejects the proxy upload, the error must carry
    # the status and response — "cannot create proxy" alone hides the cause
    set_hc3_env(monkeypatch, tmp_path, mock_hc3)
    _MockHc3.fail_upload = True
    script = write_script(tmp_path)
    engine = LuaEngine(api_mode="remote")
    await engine.start()
    try:
        qa_id, err = engine.load_qa_file(str(script))
        assert qa_id is None
        assert err and "HTTP 503" in err and "upload service wedged" in err
        # the HC3 quirk: the failed upload still created the device — the
        # error must say so (the accumulating-duplicates bug report)
        assert "created 1 same-named device(s) anyway" in err
    finally:
        await engine.stop()


async def test_proxy_deploy_accepts_a_bare_id_response(
    tmp_path, mock_hc3, monkeypatch
) -> None:
    # some firmware answers POST /quickApp with the bare integer id — the
    # deploy must treat it as success (the forum report: 'cannot create
    # proxy' while the controller had created the device just fine)
    set_hc3_env(monkeypatch, tmp_path, mock_hc3)
    _MockHc3.bare_id_upload = True
    script = write_script(tmp_path)
    engine = LuaEngine(api_mode="remote")
    await engine.start()
    try:
        qa_id, err = engine.load_qa_file(str(script))
        assert err is None, err
        await wait_until(lambda: _MockHc3.seen("POST", "/api/devices/100/action/CONNECT"))
    finally:
        await engine.stop()
    assert qa_id is not None  # the proxy runs under the HC3-assigned id


async def test_proxy_cleanup_failure_aborts_instead_of_piling_on(
    tmp_path, mock_hc3, monkeypatch
) -> None:
    # when a duplicate proxy cannot be deleted, flua must say so and NOT
    # deploy yet another same-named device on top (the accumulation report)
    set_hc3_env(monkeypatch, tmp_path, mock_hc3)
    _MockHc3.fail_delete = True
    add_existing_proxy(57, "sw_Proxy", "com.fibaro.binarySwitch")
    add_existing_proxy(58, "sw_Proxy", "com.fibaro.binarySwitch")
    script = write_script(tmp_path)
    engine = LuaEngine(api_mode="remote")
    await engine.start()
    try:
        qa_id, err = engine.load_qa_file(str(script))
        assert qa_id is None
        assert err and "cannot remove duplicate proxy" in err and "HTTP 500" in err
    finally:
        await engine.stop()
    assert _MockHc3.uploaded == []  # nothing new was deployed on top


async def test_proxy_deploy_tolerates_latin1_response_names(
    tmp_path, mock_hc3, monkeypatch
) -> None:
    # a QA named 'P ö test' uploads fine, but some firmware answers with
    # the name as Latin-1 bytes — the response must still parse (the
    # 'unexpected 2xx response: ...\ufffd...' report)
    set_hc3_env(monkeypatch, tmp_path, mock_hc3)
    _MockHc3.latin1_response = True
    script = write_script(
        tmp_path,
        content="--%%name:P ö test\n"
        "--%%mode:proxy\n"
        "-- --------------- EOH ---------------\n"
        "function QuickApp:onInit() print('INIT', self.id) end\n",
    )
    engine = LuaEngine(api_mode="remote")
    await engine.start()
    try:
        qa_id, err = engine.load_qa_file(str(script))
        assert err is None, err
        await wait_until(lambda: _MockHc3.seen("POST", "/api/devices/100/action/CONNECT"))
    finally:
        await engine.stop()
    assert qa_id == 100  # the deploy parsed the Latin-1 response and ran


async def test_proxy_deploy_unwraps_a_string_wrapped_response(
    tmp_path, mock_hc3, monkeypatch
) -> None:
    # some firmware answers 2xx with the JSON body wrapped in a JSON string
    # — the deploy must unwrap it (belt-and-braces beside the Latin-1 fix)
    set_hc3_env(monkeypatch, tmp_path, mock_hc3)
    script = write_script(tmp_path)

    original = _MockHc3._send_json

    def _string_wrapped(self, data, status: int = 200) -> None:
        if self.command == "POST" and self.path.split("?")[0] == "/api/quickApp":
            data = json.dumps(data)  # the body is a JSON string containing JSON
        original(self, data, status)

    monkeypatch.setattr(_MockHc3, "_send_json", _string_wrapped)
    engine = LuaEngine(api_mode="remote")
    await engine.start()
    try:
        qa_id, err = engine.load_qa_file(str(script))
        assert err is None, err
        await wait_until(lambda: _MockHc3.seen("POST", "/api/devices/100/action/CONNECT"))
    finally:
        await engine.stop()
    assert qa_id == 100


async def test_proxy_update_view_routes_through_the_proxy_action(
    tmp_path, mock_hc3, monkeypatch
) -> None:
    # the HC3's /plugins/updateView rejects external callers — the emulated
    # QA's updateView must route through the proxy's own UPDATEVIEW action
    # (its self:updateView reaches the live UI)
    set_hc3_env(monkeypatch, tmp_path, mock_hc3)
    add_existing_proxy(57, "sw_Proxy", "com.fibaro.binarySwitch")
    script = write_script(
        tmp_path,
        content="--%%name:sw\n"
        "--%%mode:proxy\n"
        '--%%u:{label="l1",text="before"}\n'
        "-- --------------- EOH ---------------\n"
        "function QuickApp:onInit()\n"
        "  self:updateView('l1', 'text', 'after')\n"
        "end\n",
    )
    engine = LuaEngine(api_mode="remote")
    await engine.start()
    try:
        qa_id, err = engine.load_qa_file(str(script))
        assert err is None, err
        await wait_until(
            lambda: _MockHc3.seen("POST", "/api/devices/57/action/UPDATEVIEW")
        )
    finally:
        await engine.stop()
    assert qa_id == 57
    calls = _MockHc3.seen("POST", "/api/devices/57/action/UPDATEVIEW")
    assert calls[0][2]["args"][0] == {
        "componentName": "l1",
        "propertyName": "text",
        "newValue": "after",
    }


@pytest.mark.asyncio
async def test_proxy_callback_ping_warns_when_the_hc3_cannot_reach_us(
    tmp_path, capsys, mock_hc3, monkeypatch
) -> None:
    # the HC3 proxy's CONNECT round-trip probe never arrived -> the local
    # warning names the firewall (the HC3->PC direction is otherwise only
    # exercised lazily on the first UI/action event)
    set_hc3_env(monkeypatch, tmp_path, mock_hc3)
    engine = LuaEngine(api_mode="remote")
    engine.proxy_ping_grace = 0.3
    await engine.start()
    try:
        qa_id, err = engine.load_qa_file(str(write_script(tmp_path)))
        assert err is None, err
        await wait_until(lambda: _MockHc3.seen("POST", "/api/devices/100/action/CONNECT"))
        out = await wait_for_output(capsys, "did not arrive — check the firewall")
        assert "did not arrive — check the firewall" in out
        assert engine.api.state.proxy_pings.get(qa_id) is None
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_proxy_callback_ping_silences_the_warning(
    tmp_path, capsys, mock_hc3, monkeypatch
) -> None:
    # the probe lands before the grace elapses -> no firewall warning
    set_hc3_env(monkeypatch, tmp_path, mock_hc3)
    engine = LuaEngine(api_mode="remote")
    engine.proxy_ping_grace = 0.3
    await engine.start()
    try:
        qa_id, err = engine.load_qa_file(str(write_script(tmp_path)))
        assert err is None, err
        await wait_until(lambda: _MockHc3.seen("POST", "/api/devices/100/action/CONNECT"))
        port = engine._proxy_server.port
        await asyncio.to_thread(
            urllib.request.urlopen,
            f"http://127.0.0.1:{port}/api/flua/proxy/ping/{qa_id}",
            timeout=5,
        )
        assert engine.api.state.proxy_pings.get(qa_id)
        await asyncio.sleep(0.7)  # past the grace
        assert "check the firewall" not in capsys.readouterr().out
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_proxy_action_handler_forwards_argless_args_as_array(tmp_path, capsys) -> None:
    # the proxy's own code (PROXY_LUA) runs its actionHandler — the one
    # thing the mock HC3 cannot exercise. An argless action must cross the
    # bridge as {"args":[]}, not {"args":{}} — the HC3's json turns an
    # empty Lua table into an object, which the emulator's action route
    # drops (the argless child-button report).
    from flua.proxy import PROXY_LUA

    script = tmp_path / "proxy.lua"
    script.write_text(
        PROXY_LUA
        + "\n"
        + "local http = net.HTTPServer()\n"
        + "http:listen(0, function(req) print('BODY', req.body) return nil end)\n"
        + "setTimeout(function()\n"
        + "  quickApp:CONNECT({ip='127.0.0.1', port=http.port})\n"
        + "  quickApp:actionHandler({actionName='turnOn', args={}, deviceId=5})\n"
        + "end, 20)\n"
        + "setTimeout(function() exit(0) end, 600)\n"
    )
    engine = LuaEngine()
    await engine.start()
    try:
        engine.load_qa_file(str(script))
        out = await wait_for_output(capsys, "BODY", timeout=5.0)
        assert 'BODY {"args":[]}' in out, out
        assert '"args":{}' not in out
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_proxy_update_view_handler_targets_the_action_device(tmp_path) -> None:
    # the proxy's UPDATEVIEW action carries the TARGET deviceId (the emulated
    # QA or one of its children). self:updateView would always patch the
    # proxy's OWN view, so the handler must post /plugins/updateView with the
    # action's deviceId — a child's updateView otherwise lands on the proxy
    # (which has no such element) and the child stays stale on the controller.
    from flua.proxy import PROXY_LUA

    script = tmp_path / "proxy.lua"
    script.write_text(
        PROXY_LUA
        + "\n"
        + "setTimeout(function()\n"
        + "  quickApp:actionHandler({actionName='UPDATEVIEW',"
        + " args={{componentName='B3', propertyName='text', newValue='hi'}},"
        + " deviceId=77})\n"
        + "end, 20)\n"
        + "setTimeout(function() exit(0) end, 600)\n"
    )
    engine = LuaEngine()
    # the child device the action targets: 77 is NOT the proxy's own id
    engine.api.state.devices[77] = {
        "id": 77,
        "name": "child",
        "type": "com.fibaro.deviceController",
        "parentId": 100,
        "properties": {"uiView": [{"components": [{"name": "B3", "text": "B3", "type": "label"}]}]},
        "view": {},
    }
    await engine.start()
    try:
        engine.load_qa_file(str(script))
        await wait_until(
            lambda: engine.api.state.devices[77].get("view", {}).get("B3", {}).get("text") == "hi"
        )
        # the child got the patch …
        assert engine.api.state.devices[77]["view"]["B3"]["text"] == "hi"
        # … and no OTHER device's view was patched (the proxy's own stays clean)
        for device in engine.api.state.devices.values():
            if device["id"] != 77:
                assert not device.get("view") or device["view"].get("B3") is None
    finally:
        await engine.stop()


def test_proxy_child_image_update_view_remaps_source_to_url() -> None:
    # the sim rewrites an image element's 'source' to 'url' (the HC3's own
    # self:updateView does the same), and the forwarded child UPDATEVIEW
    # action must carry the remapped name too — a child's action handler
    # uses the raw property, so 'source' would silently not update the image
    from flua.api.request import ApiRequest
    from flua.api.routes.plugins import plugin_update_view
    from flua.api.state import SimState

    state = SimState()
    state.devices[100] = {
        "id": 100,
        "name": "child",
        "type": "com.fibaro.deviceController",
        "parentId": 50,
        "properties": {
            "uiView": [{"components": [{"name": "Icon", "type": "image", "url": "a.png"}]}]
        },
        "view": {},
    }
    state.mark_proxy(100)

    forwarded: list[tuple[str, str, object]] = []

    def remote(method: str, path: str, body: object) -> tuple[None, int]:
        forwarded.append((method, path, body))
        return None, 200

    req = ApiRequest(
        method="POST",
        segments=["plugins", "updateView"],
        query={},
        body={
            "deviceId": 100,
            "componentName": "Icon",
            "propertyName": "source",
            "newValue": "b.png",
        },
        remote=remote,
    )
    status = plugin_update_view(state, req)[1]
    assert status == 204
    assert len(forwarded) == 1
    args = forwarded[0][2]["args"][0]
    assert args["componentName"] == "Icon"
    assert args["propertyName"] == "url"  # remapped, not 'source'
    assert args["newValue"] == "b.png"


@pytest.mark.asyncio
async def test_proxy_create_child_device_forwards_argless_binding_as_array(
    tmp_path, capsys, mock_hc3, monkeypatch
) -> None:
    # the argless child-button report: an empty marked args=[] must reach the
    # HC3's createChildDevice as a JSON ARRAY. The sanitizeMsg rebuild on the
    # bridge used to strip the json-array marker, so the empty args became {}
    # and the HC3 dropped the press.
    set_hc3_env(monkeypatch, tmp_path, mock_hc3)
    script = tmp_path / "main.lua"
    script.write_text(
        "--%%name:Probe\n"
        "--%%type:com.fibaro.deviceController\n"
        "--%%mode:proxy\n"
        "--%%rsrc:uiA:{button='b',text='B',onReleased='b1'}\n"
        "function QuickApp:onInit()\n"
        "  self:createChildDevice({name='c',type='com.fibaro.deviceController',"
        "initialProperties={uiView=fibaro.RSRC.uiA}})\n"
        "end\n"
    )
    engine = LuaEngine(api_mode="remote")
    await engine.start()
    try:
        engine.load_qa_file(str(script))
        await wait_until(
            lambda: any(p == "/api/plugins/createChildDevice" for _, p, _ in _MockHc3.requests)
        )
        for _, path, body in _MockHc3.requests:
            if path == "/api/plugins/createChildDevice":
                ui = body["initialProperties"]["uiView"]
                args = ui[0]["components"][0]["eventBinding"]["onReleased"][0]["params"]["args"]
                assert args == [], repr(args)
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_proxy_redeploys_when_the_hc3_proxy_is_stale(
    tmp_path, capsys, mock_hc3, monkeypatch
) -> None:
    # a name-matched proxy whose main predates this flua's PROXY_LUA (no
    # marker) must be replaced, or new proxy features never reach it
    set_hc3_env(monkeypatch, tmp_path, mock_hc3)
    add_existing_proxy(100, "sw_Proxy", "com.fibaro.binarySwitch")
    _MockHc3.stale_main = True
    script = write_script(tmp_path)
    engine = LuaEngine(api_mode="remote")
    await engine.start()
    try:
        qa_id, err = engine.load_qa_file(str(script))
        assert err is None, err
        await wait_until(lambda: _MockHc3.seen("DELETE", "/api/devices/100"))
        assert _MockHc3.seen("POST", "/api/quickApp/import")  # the fresh upload
        await wait_for_output(capsys, "stale proxy deleted")
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_proxy_create_child_device_forwards_empty_select_values_as_array(
    tmp_path, capsys, mock_hc3, monkeypatch
) -> None:
    # the blank-canvas report: a select with no declared value must reach the
    # HC3 with values=[] — the compiled uiView's empty LIST fields cross the
    # bridge as arrays, not objects
    set_hc3_env(monkeypatch, tmp_path, mock_hc3)
    script = tmp_path / "main.lua"
    script.write_text(
        "--%%name:Probe\n"
        "--%%type:com.fibaro.deviceController\n"
        "--%%mode:proxy\n"
        "--%%rsrc:uiA:{select='s',text='S',options={{type='option',text='A',value='a'}}}\n"
        "function QuickApp:onInit()\n"
        "  self:createChildDevice({name='c',type='com.fibaro.deviceController',"
        "initialProperties={uiView=fibaro.RSRC.uiA}})\n"
        "end\n"
    )
    engine = LuaEngine(api_mode="remote")
    await engine.start()
    try:
        engine.load_qa_file(str(script))
        await wait_until(
            lambda: any(p == "/api/plugins/createChildDevice" for _, p, _ in _MockHc3.requests)
        )
        for _, path, body in _MockHc3.requests:
            if path == "/api/plugins/createChildDevice":
                ui = body["initialProperties"]["uiView"]
                select = ui[0]["components"][0]
                assert select["values"] == [], repr(select["values"])
                assert select["options"] == [{"type": "option", "text": "A", "value": "a"}]
    finally:
        await engine.stop()
