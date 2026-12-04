"""The ``_PY`` table — the only surface Lua sees into Python.

Two kinds of functions live here:

- ``post(msg)`` — append a message to the inbound queue. Never blocks, never
  calls Lua; the result (if any) comes back later through ``_PY.dispatch``.
- Pure synchronous helpers (``now()``, ``version()``) that never call back
  into Lua and are therefore safe at any call depth.

``lua/init.lua`` adds the Lua half of the protocol: the callback registry,
the timer globals, the ``print`` override, and ``_PY.dispatch``.
"""

import json
import logging
import os
import pickle
import re
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import __version__
from .config import debug_flag, warn_enabled
from .devices import icon_catalog, property_specs_for, property_type_mismatch, schema_for
from .proxy import local_ip

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from .engine import LuaEngine


def _lua_quote(path: str) -> str:
    return "'" + path.replace("\\", "/").replace("'", "\\'") + "'"


def _is_lua_table(obj: object) -> bool:
    # lupa LuaTable proxies support .items() but are not dicts
    return hasattr(obj, "items") and not isinstance(obj, dict)


def _plain_key(key: object) -> str | int | float | bool | None:
    """A JSON-compatible dict key, or None when the key is a Lua object
    (table/function keys have no JSON equivalent — the entry is dropped)."""
    if isinstance(key, bytes):
        return key.decode("utf-8")
    if isinstance(key, (str, int, float, bool)):
        return key
    return None


def _plain_value(value: object) -> object:
    """A JSON-compatible scalar, or None for Lua objects (functions,
    userdata, proxies). The engine must only ever see plain data — a leaked
    lupa proxy breaks copy.deepcopy and table_from later ('lost reference')."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return None


def _fresh_copy(data: object) -> object:
    """Break shared-reference aliasing before the data reaches Lua.

    lupa's table_from deduplicates by identity (id(obj) -> stack slot); a
    list reachable at two different depths makes the second hit land on a
    stale slot -> 'lost reference' (the updateView route once aliased one
    options list into view AND properties.uiView — see
    flua-bug-updateView-alias.md). A JSON round-trip loses identity, so
    every occurrence becomes a fresh table. The data is JSON-shaped already;
    the cost is one serialize/parse per api result."""
    return json.loads(json.dumps(data, default=str))


def dump_bridge_failure(data: object) -> Path:
    """Dump a payload that failed Lua conversion for offline diagnosis.

    JSON when possible (identity-sharing survives — json ignores it), with a
    pickle fallback for cycles and non-plain objects. Deterministic
    location: <tmp>/flua-bridge-fail-<ts>-<pid>.<json|pkl>."""
    path = Path(tempfile.gettempdir()) / (
        f"flua-bridge-fail-{int(time.time())}-{os.getpid()}.json"
    )
    try:
        path.write_text(json.dumps(data, default=str, indent=1), encoding="utf-8")
        return path
    except (TypeError, ValueError):
        pkl = path.with_suffix(".pkl")
        with open(pkl, "wb") as handle:
            pickle.dump(data, handle)
        return pkl


def to_lua_table(
    lua: object,
    engine: "LuaEngine",
    data: object,
    context: str,
    qa_id: int | None = None,
) -> object:
    """table_from with bridge-error telemetry (--%%debug:bridge=true).

    On failure the full Python traceback is logged, the payload is dumped
    to a deterministic file (dump_bridge_failure), and a structured
    bridge_error event lands in /flua/systemLog — one run yields everything
    an agent needs to root-cause a conversion bug. The exception still
    propagates into Lua (the QA sees the same error)."""
    try:
        return lua.table_from(_fresh_copy(data), recursive=True)
    except Exception as exc:
        if debug_flag(engine.config, "bridge"):
            dump = dump_bridge_failure(data)
            engine._system_event(
                "bridge_error",
                qa_id,
                f"type={type(exc).__name__} context={context} dump={dump}",
            )
            engine.flua_log(
                "error",
                qa_id,
                f"bridge error: {exc} @ {context} — payload dumped to {dump}",
            )
            logger.exception("bridge conversion failed for %s", context)
        raise


def lua_to_python(value: object, lua: object | None = None) -> object:
    """Convert a lupa value to plain JSON-compatible Python data.

    Lua tables arrive in Python as lupa proxies, not dicts. Messages must be
    converted at the post() boundary so the engine only ever sees plain data.
    Tables marked with json.util.InitArray (a metatable with __isArray =
    true) become lists even when empty — the one case the 1..n key heuristic
    cannot decide ({} vs []).
    """
    if isinstance(value, bytes):
        return value.decode("utf-8")
    if _is_lua_table(value):
        items = list(value.items())
        keys = [key for key, _ in items]
        marked = False
        if lua is not None:
            mt = lua.globals().getmetatable(value)
            marked = mt is not None and bool(getattr(mt, "__isArray", False))
        if marked:
            int_keys = sorted(key for key in keys if isinstance(key, int) and key >= 1)
            return [lua_to_python(value[key], lua) for key in int_keys]
        if (
            keys
            and all(isinstance(key, int) and key >= 1 for key in keys)
            and sorted(keys) == list(range(1, len(keys) + 1))
        ):
            # array-shaped table -> list
            return [lua_to_python(val, lua) for _, val in sorted(items)]
        result = {}
        for key, val in items:
            python_key = _plain_key(key)
            if python_key is None:
                continue  # a Lua-object key cannot survive the bridge
            result[python_key] = lua_to_python(val, lua)
        return result
    if isinstance(value, (list, tuple)):
        return [lua_to_python(item, lua) for item in value]
    return _plain_value(value)


def _json_to_python(value: object, lua: object) -> object:
    """lupa value -> JSON-compatible Python, honoring json.util.InitArray.

    Like lua_to_python, but a table marked with json.util.InitArray (a
    metatable with __isArray = true) encodes as an array even when empty —
    the one case the 1..n key heuristic cannot decide ({} vs []). Reads the
    metatable through Lua's C builtin getmetatable, which lupa allows from
    Python callbacks.
    """
    if isinstance(value, bytes):
        return value.decode("utf-8")
    if _is_lua_table(value):
        items = list(value.items())
        keys = [key for key, _ in items]
        mt = lua.globals().getmetatable(value)
        marked = mt is not None and bool(getattr(mt, "__isArray", False))
        if marked:
            int_keys = sorted(key for key in keys if isinstance(key, int) and key >= 1)
            return [_json_to_python(value[key], lua) for key in int_keys]
        if (
            keys
            and all(isinstance(key, int) and key >= 1 for key in keys)
            and sorted(keys) == list(range(1, len(keys) + 1))
        ):
            # array-shaped table -> list
            return [_json_to_python(val, lua) for _, val in sorted(items)]
        result = {}
        for key, val in items:
            python_key = _plain_key(key)
            if python_key is None:
                continue  # a Lua-object key cannot survive the bridge
            result[python_key] = _json_to_python(val, lua)
        return result
    if isinstance(value, (list, tuple)):
        return [_json_to_python(item, lua) for item in value]
    return _plain_value(value)


def install_bindings(engine: "LuaEngine") -> None:
    """Install the _PY table into the engine's Lua globals and run init.lua."""
    lua = engine.lua_runtime()

    def post(msg: object) -> None:
        engine.post(lua_to_python(msg, lua))

    py = lua.table()
    py["post"] = post
    # Virtual engine time (see clock.py): realtime by default, accelerated
    # with --speed, frozen during debugger pauses, jumping with --instant.
    py["now"] = lambda: engine.clock.time
    py["vtime"] = engine.virtual_now
    py["vclock"] = lambda: engine.clock.elapsed()
    py["note_debugger_pause"] = engine.note_debugger_pause
    py["log"] = engine.log_line
    py["log_structured"] = engine.log_structured
    py["record_callback_failure"] = engine.record_callback_failure
    py["register_user_route"] = engine.register_user_route
    py["user_route_match"] = engine.user_route_match

    def debug_message(level: object, tag: object, qaid: object, msg: object) -> None:
        # QA console lines (lua formatLogLine): qaid is implied by the tag
        engine._debug_message(str(level), None if tag is None else str(tag), str(msg))

    py["debug_message"] = debug_message

    def system_event(event: object, qa: object, detail: object) -> None:
        # QA crashes and boot errors (lua side): qa may be nil
        engine._system_event(
            str(event), None if qa is None else int(qa), str(detail or "")
        )

    py["system_event"] = system_event
    py["flua_log"] = engine.flua_log
    py["getenv"] = engine.env.get
    py["api_remote_mode"] = lambda: engine.hc3 is not None
    py["qa_mode"] = lambda qa_id: engine.qa_mode(int(qa_id))

    def qa_file_entries(qa_id: object) -> object:
        entries = engine.qa_file_entries(int(qa_id))
        if entries is None:
            return None
        return to_lua_table(lua, engine, entries, "qa_file_entries", int(qa_id))

    py["qa_file_entries"] = qa_file_entries
    py["version"] = lambda: __version__
    py["hostIP"] = local_ip
    py["color_enabled"] = engine.color_enabled
    py["render_html"] = engine.render_html

    # net.*Server (flua extension): mock servers hosted on the engine's
    # event loop. start binds synchronously (port 0 resolves immediately)
    # and raises as a Lua error when the port is taken; reply carries the
    # QA handler's return value back to the awaiting connection.
    def net_server_start(kind: str, port: object, qa_id: object) -> tuple[int, int]:
        try:
            return engine.server_host.start(
                str(kind), int(port or 0), int(qa_id) if qa_id is not None else 0
            )
        except OSError as exc:
            names = {
                "http": "HTTPServer",
                "tcp": "TCPServer",
                "udp": "UDPServer",
                "ws": "WebSocketServer",
            }
            raise RuntimeError(f"net.{names.get(str(kind), str(kind) + 'Server')}: {exc}") from exc

    def net_server_reply(server_id: object, conn_id: object, response: object) -> None:
        engine.server_host.reply(int(server_id), int(conn_id), lua_to_python(response, lua))

    def net_server_close(server_id: object) -> None:
        engine.server_host.close_server(int(server_id))

    def net_server_push(server_id: object, conn_id: object, data: object, binary: object) -> None:
        engine.server_host.push(
            int(server_id), int(conn_id), str(data or ""), bool(binary)
        )

    def net_server_disconnect(server_id: object, conn_id: object) -> None:
        engine.server_host.disconnect(int(server_id), int(conn_id))

    py["net_server_start"] = net_server_start
    py["net_server_reply"] = net_server_reply
    py["net_server_close"] = net_server_close
    py["net_server_push"] = net_server_push
    py["net_server_disconnect"] = net_server_disconnect

    # JSON for QA code and mobdebug's VSCODE protocol (json.lua delegates
    # here). Both converters honor json.util.InitArray's __isArray marker, so
    # an empty marked table crosses as [] instead of {} — the one case the
    # 1..n key heuristic cannot decide.
    def to_json(value: object, indent: int | None = None) -> str:
        # compact separators like the HC3's encoder: json.encode({2,4,6})
        # is "[2,4,6]", not Python's default "[2, 4, 6]" — string-exact
        # assertions written for the HC3/plua compare byte-for-byte. An
        # explicit indent (json.encodeFormatted) opts into pretty output.
        if indent:
            return json.dumps(_json_to_python(value, lua), indent=int(indent))
        return json.dumps(_json_to_python(value, lua), separators=(",", ":"))

    def parse_json(text: str | bytes) -> object:
        if isinstance(text, bytes):
            text = text.decode("utf-8")
        return lua.table_from(json.loads(text), recursive=True)

    # HC3 REST bridge: api.get/post/put/delete -> (data, status). Synchronous
    # like the real HC3 builtins; offline it dispatches to the simulated HC3
    # (running QAs + seeded state), online mode will route to the real HC3.
    def warn_api(method: str, url: str, status: int, qa_id: int | None) -> None:
        """--%%warn status channel: error status codes are easy to miss
        (most QA code ignores them) — the HC3 stays silent, the emulator
        can shout."""
        config: dict[str, object] = dict(engine.config)
        if qa_id is not None:
            info = engine.qa_info(int(qa_id))
            if info is not None:
                config.update(info.get("config", {}))
        if warn_enabled(config, "status", False) and (status >= 300 or status <= 0):
            engine.flua_log("warning", qa_id, f"api {method.upper()} {url} -> {status}")

    def warn_stub_api(method: str, url: str, qa_id: int) -> None:
        """Default-on: a QA calling a shape-only stub route gets ONE warning
        per route per run (the stubs answer 200 with empty/zeroed data that
        looks plausible). --%%warn:stubApi=false (or --%%warn:false)
        silences it."""
        from .api import route_classification

        if route_classification(method, url) != "stub":
            return
        config: dict[str, object] = dict(engine.config)
        info = engine.qa_info(qa_id)
        if info is not None:
            config.update(info.get("config", {}))
        if not warn_enabled(config, "stubApi", True):
            return
        key = (qa_id, method.upper(), url)
        if key in engine._stub_warned:
            return
        engine._stub_warned.add(key)
        engine.flua_log(
            "warning",
            qa_id,
            f"api {method.upper()} {url} is a shape-only stub in the sim "
            "(200 with empty/zeroed data) — mock it with api.registerEndpoint "
            "or run online/proxy for real controller data",
        )

    def warn_property_type(
        method: str, url: str, body: object, qa_id: int | None
    ) -> None:
        """Default-on: the QA's own updateProperty with a value that does
        not fit the schema's declared type/enum warns once per property
        (the HC3 coerces silently). --%%warn:propertyType=false (or
        --%%warn:false) silences it."""
        if qa_id is None:
            return
        device_id: int | None = None
        name: Any = None
        value: Any = None
        if method == "POST" and url == "/plugins/updateProperty":
            parsed = lua_to_python(body, lua)
            if not isinstance(parsed, dict):
                return
            device_id = parsed.get("deviceId")
            name = parsed.get("propertyName")
            value = parsed.get("value")
        elif method == "PUT":
            match = re.match(r"^/plugins/(\d+)/properties/([A-Za-z0-9_]+)$", url)
            if match is None:
                return
            device_id, name = int(match.group(1)), match.group(2)
            parsed = lua_to_python(body, lua)
            value = parsed.get("value") if isinstance(parsed, dict) else parsed
        else:
            return
        if not isinstance(device_id, int) or not isinstance(name, str):
            return
        device = engine.api.state.devices.get(device_id)
        if device is None or int(qa_id) not in (device_id, int(device.get("parentId") or 0)):
            return
        config: dict[str, object] = dict(engine.config)
        info = engine.qa_info(int(qa_id))
        if info is not None:
            config.update(info.get("config", {}))
        if not warn_enabled(config, "propertyType", True):
            return
        key = (int(qa_id), name)
        if key in engine._stub_warned:
            return
        mismatch = property_type_mismatch(
            device.get("type"), device.get("interfaces"), name, value
        )
        if (
            mismatch is None
            and name == "deviceIcon"
            and isinstance(value, (int, float))
            and engine.hc3 is None
        ):
            # an icon id the checked-in catalog does not know: the sim stores
            # it (and the HC3 would render its own icon for the id), but the
            # OFFLINE flua viewer has no art — a QA setting a placeholder id
            # gets no icon in the viewer and no clue why. Online the live
            # icon library is merged into the viewer's iconMap, so the
            # controller owns the resolution — no warning there.
            catalog = icon_catalog()
            entries = catalog.get("device") if isinstance(catalog, dict) else None
            known = {
                int(entry["id"])
                for entry in (entries or [])
                if isinstance(entry, dict) and isinstance(entry.get("id"), (int, float))
            }
            if known and int(value) not in known:
                mismatch = (
                    f"deviceIcon {int(value)} is not in the icon catalog — "
                    "the flua viewer shows no icon (the HC3 renders its own icon for that id)"
                )
        if mismatch is None and schema_for(device.get("type")) is not None:
            declared = property_specs_for(device.get("type"), device.get("interfaces"))
            if name not in declared:
                # a property the type does not declare: the sim stores it,
                # the real HC3 silently ignores the update — the QA would
                # work here and do nothing on the controller
                mismatch = (
                    f"property {name!r} is not declared by {device.get('type')} "
                    "(the real HC3 silently ignores the update)"
                )
        if mismatch is None:
            return
        engine._stub_warned.add(key)
        engine.flua_log(
            "warning",
            int(qa_id),
            f"updateProperty: {mismatch}",
        )

    def api_call(
        method: str, url: str, body: object, qa_id: int | None = None
    ) -> tuple[object, int]:
        if debug_flag(engine.config, "api"):
            engine.debug_log(f"api {method.upper()} {url}")
        if qa_id is not None:
            warn_stub_api(method, url, int(qa_id))
            warn_property_type(method, url, body, int(qa_id))
        data, status = engine.api.dispatch(method, url, lua_to_python(body, lua), qa_id=qa_id)
        warn_api(method, url, status, qa_id)
        if data is None:
            return None, status
        if not isinstance(data, (dict, list, tuple)):
            return data, status  # scalars cross the bridge natively
        return to_lua_table(lua, engine, data, f"{method.upper()} {url}", qa_id), status

    # api.hc3.*: the real HC3 directly (no hybrid dispatch) — callhc3 and
    # test code; falls back to the local sim without a remote backend.
    def api_hc3(method: str, url: str, body: object) -> tuple[object, int]:
        if debug_flag(engine.config, "api"):
            engine.debug_log(f"api.hc3 {method.upper()} {url}")
        data, status = engine.api.dispatch_hc3(method, url, lua_to_python(body, lua))
        warn_api(method, url, status, None)
        if data is None:
            return None, status
        if not isinstance(data, (dict, list, tuple)):
            return data, status
        return to_lua_table(lua, engine, data, f"{method.upper()} {url}"), status

    # Enriched device for a QA (type skeleton + config, registered by the
    # engine at start_qa). The Lua bootstrap builds the QuickApp instance
    # from it, so the instance matches what the API serves.
    def device_for(qa_id: int) -> object:
        device = engine.api.state.devices.get(int(qa_id))
        if device is None:
            return None
        return to_lua_table(lua, engine, device, f"device_for {qa_id}", int(qa_id))

    # Dynamic QA loading (dev/test convenience): install and run another QA
    # from a file (its --%% annotations are parsed) or from inline code.
    # File loading returns (qa_id, nil) or (nil, error message). A second
    # argument (a table of directive strings, e.g. {"var:friend=42"}) adds
    # extra --%% lines on top of the file's own header.
    def load_qa_file(path: str, directives: object = None) -> tuple[object, object]:
        extra = None if directives is None else lua_to_python(directives)
        qa_id, err = engine.load_qa_file(path, extra)
        return qa_id, err

    # .fqa packages: unpack to a temp dir, then the file pipeline above
    def load_fqa_file(path: str, directives: object = None) -> tuple[object, object]:
        extra = None if directives is None else lua_to_python(directives)
        qa_id, err = engine.load_fqa_file(path, extra)
        return qa_id, err

    # bundled simulated devices (src/flua/simdevices, shipped in the wheel)
    def load_sim_device(name: str, directives: object = None) -> tuple[object, object]:
        extra = None if directives is None else lua_to_python(directives)
        return engine.load_sim_device(name, extra)

    # _FLUA.keepAlive(): this QA keeps the run alive until it exits
    def keep_alive(qa_id: object) -> None:
        engine.qa_keep_alive(int(qa_id))

    def qa_temp_file(code: str) -> str:
        return engine.qa_temp_file(code)

    # net.UDPSocket: the constructor binds an ephemeral UDP socket
    # synchronously (bind is instant, no network I/O); send/receive go
    # through the message pump like the other net classes.
    def udp_open(broadcast: bool, timeout: float | None) -> tuple[object, object, object]:
        ok, conn, port = engine.qa_udp.open(0, bool(broadcast), timeout)
        if ok:
            return True, conn, port
        return False, conn, None

    py["to_json"] = to_json
    py["parse_json"] = parse_json
    # api.helper from main-state code (no coroutine to suspend): the RPC
    # runs inline on the event loop and returns (data, status)
    def helper_call(method: str, url: str, body: object, qa_id: object) -> tuple[object, object]:
        import asyncio

        from .helper import _HELPER_TIMEOUT

        if not engine.helper.connected:
            return None, 0
        return asyncio.run_coroutine_threadsafe(
            engine.helper.call(method, url, lua_to_python(body, lua)), engine._loop
        ).result(_HELPER_TIMEOUT)

    py["api"] = api_call
    py["api_hc3"] = api_hc3
    py["helper_call"] = helper_call
    # the QA-context status translation (unknown routes and GET /plugins/{id}
    # answer 501 in the HC3's QA-runtime layer — live-verified)
    def qa_context_status(method: object, url: object, status: object) -> int:
        from .api import qa_context_status as _translate

        return _translate(str(method), str(url), int(status))

    py["qa_context_status"] = qa_context_status
    # user-route existence WITHOUT the recursion guard (the api.* pre-check
    # deliberately matches nothing mid-handler): the QA-context 501
    # translation must not rewrite the user-route layer's own answers
    def user_route_exists(qa: object, method: object, url: object) -> bool:
        from .api import parse_url

        segments, _query = parse_url(str(url))
        path = "/" + "/".join(segments)
        return (
            engine._match_user_route(int(qa), str(method), path, override_only=False)
            is not None
        )

    py["user_route_exists"] = user_route_exists
    # api.helperFibaro from main-state code (no coroutine to suspend): the
    # RPC runs inline on the event loop and returns the function's values
    def helper_fibaro(name: object, args: object, qa_id: object) -> tuple:
        import asyncio

        from .helper import _HELPER_TIMEOUT

        if not engine.helper.connected:
            engine.flua_log(
                "warning", qa_id, f"api.helperFibaro {name} -> helper not connected"
            )
            return ()
        values, ok = asyncio.run_coroutine_threadsafe(
            engine.helper.call_fibaro(str(name), lua_to_python(args, lua) or []),
            engine._loop,
        ).result(_HELPER_TIMEOUT)
        if not ok:
            engine.flua_log(
                "warning", qa_id, f"api.helperFibaro {name} -> {values or 'helper failed'}"
            )
            return ()
        return tuple(values)

    py["helper_fibaro"] = helper_fibaro
    py["device_for"] = device_for
    py["load_qa_file"] = load_qa_file
    py["load_fqa_file"] = load_fqa_file
    py["load_sim_device"] = load_sim_device
    py["keep_alive"] = keep_alive
    py["qa_temp_file"] = qa_temp_file
    py["udp_open"] = udp_open
    py["udp_close"] = engine.qa_udp.close
    # net.WebSocketClient: the constructor claims a connection slot
    # synchronously (no I/O); connect/send ride the pump, events come back
    # as wsEvent messages. isOpen/close are instant state operations.
    py["ws_new"] = engine.qa_websockets.new_slot
    py["ws_is_open"] = engine.qa_websockets.is_open
    py["ws_close"] = engine.qa_websockets.close
    py["ws_enable_ping"] = engine.qa_websockets.enable_ping
    py["ws_set_ping_interval"] = engine.qa_websockets.set_ping_interval
    py["ws_set_pong_timeout"] = engine.qa_websockets.set_pong_timeout
    py["ws_disable_ping"] = engine.qa_websockets.disable_ping
    # mqtt.* client: the constructor claims a connection slot synchronously
    # (no I/O); ops ride the pump, events come back as mqttEvent messages.
    py["mqtt_new"] = engine.qa_mqtt.new_slot

    # Blocking LuaSocket-compatible TCP calls for mobdebug. These may block
    # the asyncio loop (documented exception — a debugger pause freezes time).
    sc = engine.sync_sockets
    py["tcp_connect"] = sc.connect
    py["tcp_write"] = sc.write
    py["tcp_read"] = sc.read
    py["tcp_close"] = sc.close
    py["tcp_set_timeout"] = sc.set_timeout
    py["tcp_bind"] = sc.bind
    py["tcp_accept"] = sc.accept
    py["tcp_getsockname"] = sc.getsockname

    lua.globals()["_PY"] = py

    # Make the runtime dir require-able: require("socket"), require("mobdebug").
    runtime_dir = Path(__file__).parent / "lua"
    if not runtime_dir.exists():
        raise FileNotFoundError(f"flua runtime missing: {runtime_dir}")
    lua.execute(f"package.path = {_lua_quote(str(runtime_dir))} .. '/?.lua;' .. package.path")
    # The Lua side needs the runtime dir as an absolute fact: QAs may rewrite
    # package.path (the VS Code mobdebug extension's injected bootstrap
    # prepends its own dir), so init.lua must not derive it from package.path.
    py["runtime_dir"] = str(runtime_dir)

    # The installed examples directory (the wheel ships examples/ as the
    # flua.examples package; a checkout resolves to the repo's examples/) —
    # QAs locate bundled example files (e.g. the Skoda mock QA) through it.
    try:
        import flua.examples as examples_pkg

        location = getattr(examples_pkg, "__file__", None)
        py["examples_dir"] = str(Path(location).resolve().parent) if location else ""
    except ImportError:
        py["examples_dir"] = str(Path(__file__).resolve().parent.parent.parent / "examples")

    init_path = runtime_dir / "init.lua"
    lua.execute(f"loadfile({_lua_quote(str(init_path))})()")
    # The global config lives on the Lua-side API table _FLUA (created by
    # init.lua), not on the Python bridge.
    lua.globals()["_FLUA"]["config"] = lua.table_from(engine.config, recursive=True)
