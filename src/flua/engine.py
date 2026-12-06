"""Core flua engine: lupa VM + asyncio pump + message queues.

Single-entry discipline
-----------------------
The Lua VM is entered from exactly one place — the pump task's call to
``_PY.dispatch(batch)`` — and never while Lua code is on the stack. Lua ->
Python traffic is append-only (``_PY.post``), so a Python handler is never
asked to call back into Lua synchronously. This sidesteps lupa's reentrancy
constraints and keeps the message protocol transport-agnostic (every message
is JSON-compatible), so future asyncio work (HTTP, MQTT, threads) can plug
into the same queues.

Flow::

    Lua code  -> _PY.post(msg)         -> inbound deque
    pump      -> handler(msg)          -> side effects (timers, future I/O)
    handlers  -> enqueue_outbound(msg) -> outbound asyncio.Queue
    pump      -> _PY.dispatch(batch)   -> Lua handles results (timer fires)
"""

import asyncio
import base64
import contextlib
import json
import locale
import logging
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import urllib.parse
from collections import deque
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import lupa

from . import messages
from .api import Api
from .api.state import public
from .bindings import install_bindings, lua_to_python
from .bytebridge import _unescape_data
from .clock import VirtualClock
from .config import (
    DEVICE_ID_DIRECTIVE,
    QA_FILE_DIRECTIVE,
    _apply_mode,
    _is_eoh,
    debug_flag,
    expand_includes,
    file_name_error,
    file_name_warning,
    merge_annotations,
    parse_annotations,
    split_annotations,
    warn_enabled,
)
from .devices import apply_interface, catalog_types, parent_type, property_specs_for
from .environment import EnvChain
from .hc3 import Hc3Remote
from .helper import (
    _HELPER_TIMEOUT,
    _HELPER_WAKE_WAIT,
    DEFAULT_HELPER_PORT,
    Hc3Helper,
    helper_identity,
)
from .http import abort_http_response, http_call, open_http, read_sse_block
from .http_server import ApiServer
from .loghtml import render_html as render_html_tags
from .mqtt import MqttPool
from .proxy import PROXY_PORT_DEFAULT, connect_proxy, local_ip, resolve_proxy
from .server import ServerHost
from .sync_socket import SyncTCPSockets, SyncUDPSockets
from .timers import TimerManager
from .ui import child_bindings, compile_ui, lua_literal, ui_to_u_rows
from .websocket import WebSocketPool

logger = logging.getLogger(__name__)


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")  # logfile copies carry no colors


# Libraries bundled with flua (--%%file:$name.lua loads from here). The
# directory ships in the wheel (pyproject package-data: lua/lib/*.lua).
BUNDLED_LIB_DIR = Path(__file__).parent / "lua" / "lib"
# Simulated devices bundled with flua (_FLUA.loadSimDevice(name) loads from
# here, so pip-only installs have them too). Ships in the wheel
# (pyproject package-data: simdevices/*.lua).
SIM_DEVICES_DIR = Path(__file__).parent / "simdevices"


def _simdevice_for_type(device_type: str) -> str | None:
    """The bundled simdevice name for a device type: the type's own name
    (com.fibaro.X -> X.lua) or, walking the catalog's parent chain, the
    nearest ancestor with a bundled device — a Fibaro physical model like
    com.fibaro.FGMS001 falls back to its com.fibaro.motionSensor base, so
    real house dumps instantiate with the templates flua bundles."""
    current = device_type
    seen: set[str] = set()
    while current and current not in seen:
        seen.add(current)
        if current.startswith("com.fibaro."):
            name = current[len("com.fibaro.") :]
            if Path(name).name == name and name not in ("", ".", "..") and (
                SIM_DEVICES_DIR / f"{name}.lua"
            ).is_file():
                return name
        current = parent_type(current)
    return None
# --%% directives that map directly onto device properties (local per QA)
_PROPERTY_DIRECTIVES = {
    "uid": "quickAppUuid",
    "description": "userDescription",
    "model": "model",
    "build": "buildNumber",
    "manufacturer": "manufacturer",
}

# The identity properties a QA declares (--%%manufacturer/--%%model/
# --%%build/--%%uid/--%%properties:deviceRole): they travel in .fqa packages
# only when DECLARED (see qa_export), downloadQA/downloadFQA merge them back
# from the device (the HC3's own export omits them), and updateQA syncs them
# to an existing QA.
IDENTITY_PROPERTIES = ("manufacturer", "model", "buildNumber", "deviceRole", "quickAppUuid")

# .fqa export whitelist: the property set a real HC3 5.21x exports in a
# package (verified against a live export), plus the identity properties
# above. Everything else is dynamic and must not travel.
_EXPORT_PROPERTIES = frozenset(
    {
        "viewLayout",
        "uiView",
        "useUiView",
        "uiCallbacks",
        "quickAppVariables",
        "typeTemplateInitialized",
        "userDescription",
    }
) | frozenset(IDENTITY_PROPERTIES)

# Seconds the pump waits on the outbound queue before re-checking the inbound
# queue and the running flag. Upper bound on timer delivery latency.
_PUMP_POLL = 0.01
# The pump's idle poll: no pending timers means no virtual-clock deadline
# precision to keep — sleep long so an idle run (a keep-alive QA, a server
# session) stops waking 100 times a second. New work still lands within
# one poll (50 ms) — imperceptible for the viewer/tools.
_PUMP_POLL_IDLE = 0.05

# Structured run traces (--trace / LuaEngine(trace=...)): opt-in extra
# events agents can read from the syslog file to follow what a QA does.
TRACE_CATEGORIES = ("api", "ui", "net", "timer")


def _parse_trace(trace: str) -> set[str]:
    categories = {part.strip() for part in trace.split(",") if part.strip()}
    if "all" in categories:
        return set(TRACE_CATEGORIES)
    return {c for c in categories if c in TRACE_CATEGORIES}


# Seconds the client waits on the HC3's refreshStates long poll: the HC3
# answers immediately with events and holds the request ~30s when idle.
# The request runs on a dedicated daemon thread (see _poll_once), never the
# default executor, so an abandoned poll can't delay Ctrl-C or exit —
# asyncio.run would otherwise wait for the executor worker at shutdown.
_HC3_POLL_TIMEOUT = 40.0


def sanitize_filename(text: str) -> str:
    """A filename-safe QA name: runs of non-alphanumerics collapse to ``_``
    (used for the downloaded project file names)."""
    sanitized = re.sub(r"[^A-Za-z0-9]+", "_", str(text)).strip("_")
    return sanitized or "qa"


class LuaEngine:
    """Owns the lupa VM, the message queues, and the dispatch pump."""

    def __init__(
        self,
        start: float | None = None,
        speed: float = 1.0,
        step: bool = False,
        config: dict[str, Any] | None = None,
        color: str = "auto",
        api_mode: str = "local",
        seed: dict[str, Any] | None = None,
        db_path: str | None = None,
        db_persist: bool = False,
        replay_path: str | None = None,
        location: dict[str, Any] | None = None,
        log_stream: Any = None,
        trace: str = "",
    ) -> None:
        # QA log lines print here: the injected stream when the embedder
        # sets one (the MCP server uses stderr), else late-bound sys.stdout
        # so test capture (capsys) and monkeypatching keep working.
        self._log_stream = log_stream
        # --trace LIST: extra structured run traces for agents (api, ui,
        # net, timer; "all"). Off by default — every trace lands in the
        # syslog file / systemLog buffer as an "event: trace" entry.
        self._trace = _parse_trace(trace)
        # plua 1.2.79's locale fix, adopted — with one refinement: Lua's
        # pattern classes (%s/%a/%d/...) are libc ctype lookups, so they
        # are locale-dependent. On pl_PL.UTF-8 and Windows-Polish locales
        # isspace(0x85) is true, and 0x85 is the second byte of UTF-8 'ą'
        # (U+0105), so %S+ splits multibyte characters mid-byte. Forcing an
        # ASCII-only LC_CTYPE makes the classes identical everywhere. Use
        # C.UTF-8 rather than C when available: same ASCII ctype, but the
        # UTF-8 codeset keeps Python's locale.getencoding() at UTF-8 — a
        # plain "C" would silently switch subprocess(text=True) decoding
        # to ASCII and break the embedders (MCP, tools, the test suite).
        # LC_CTYPE only — date/time names (LC_TIME) keep the user's locale.
        try:
            locale.setlocale(locale.LC_CTYPE, "C.UTF-8")
        except locale.Error:
            try:
                locale.setlocale(locale.LC_CTYPE, "C")
            except locale.Error:
                pass  # a platform with neither: run with what we have
        self._lua = lupa.LuaRuntime(unpack_returned_tuples=True, encoding="UTF-8")
        self._inbound: deque[dict[str, Any]] = deque()
        self._outbound: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        # the HC3 helper bridge (FluaHelper QA): online mode only; the
        # service binds 0.0.0.0 so the controller's QA can reach the laptop
        helper_port = (config or {}).get("helperPort")
        self.helper = Hc3Helper(
            int(helper_port) if helper_port is not None else DEFAULT_HELPER_PORT
        )
        # (qa_id, method, url) of shape-only stub calls already warned about
        # (one warning per QA per route — the default-on stub warning)
        self._stub_warned: set[tuple[int, str, str]] = set()
        # --%%db: a JSON file seeding the sim (like --seed) and, with the +
        # variant, the file emulator state persists back to. The QA-state
        # section is engine-owned (keyed by QA name, not id); the rest seeds
        # the sim directly.
        self.db_path = str(Path(db_path).resolve()) if db_path else None
        self._db_persist = bool(db_persist)
        self._db_qa_state: dict[str, Any] = {}
        self._db_dirty = False
        self._db_last_written: str | None = None
        if self.db_path is not None:
            try:
                raw = json.loads(Path(self.db_path).read_text(encoding="utf-8"))
            except OSError as exc:
                raise ValueError(f"cannot read --%%db file: {exc}") from exc
            except ValueError as exc:
                raise ValueError(f"invalid --%%db JSON: {exc}") from exc
            if not isinstance(raw, dict):
                raise ValueError("--%%db file must contain a JSON object")
            self._db_qa_state = raw.get("qaState") or {}
            seed = {k: v for k, v in raw.items() if k not in ("qaState", "version")}
        # --%%replay: a recorded house session (flua record): the recording
        # seeds the sim with the captured devices and fires its refreshState
        # events on the virtual timeline (scheduled below, after the timers).
        self._replay_events: dict[int, dict[str, Any]] = {}
        if replay_path is not None:
            try:
                raw = json.loads(Path(replay_path).read_text(encoding="utf-8"))
            except OSError as exc:
                raise ValueError(f"cannot read --%%replay file: {exc}") from exc
            except ValueError as exc:
                raise ValueError(f"invalid --%%replay JSON: {exc}") from exc
            if not isinstance(raw, dict):
                raise ValueError("--%%replay file must contain a JSON object")
            events = raw.get("events")
            if not isinstance(events, list):
                raise ValueError("--%%replay file has no events list (is it a flua record output?)")
            replay_seed = {
                key: value
                for key, value in raw.items()
                if key not in ("events", "meta", "qaState", "version")
            }
            seed = {**(seed or {}), **replay_seed}
            self._replay_queue: list[dict[str, Any]] = list(events)
        # Virtual time: 1 = realtime, N = accelerated, inf = instant (timers
        # fire immediately and virtual time jumps to their deadlines), or
        # step mode — deadline-ordered fast-forward, one timer at a time
        self.clock = VirtualClock(speed, step=step)
        if start is not None:
            self.clock.set_start(start)
        # --%% annotations parsed from the script (exposed to Lua as _FLUA.config)
        self.config = config or {}
        # ANSI coloring for QA log lines: auto (tty only), always, never
        self._color = color
        self._timers = TimerManager(self.clock, self._on_timer_fired)
        # schedule the recorded house events on the virtual clock: timer ids
        # in the negative namespace can never collide with QA timers, and
        # they count as pending work, so the run stays alive until the whole
        # recording has replayed (or the horizon caps it)
        for index, event in enumerate(getattr(self, "_replay_queue", [])):
            timer_id = -1 - index
            when = float(event.get("t") or 0) if isinstance(event, dict) else 0.0
            # the recording's t is relative to its own start — schedule it at
            # that offset on the virtual clock (elapsed, not epoch time)
            delay_ms = max(0, int(round((when - self.clock.elapsed()) * 1000)))
            self._timers.set_timeout(timer_id, delay_ms)
            self._replay_events[timer_id] = event
        # Blocking LuaSocket-compatible sockets for mobdebug (main-thread,
        # loop-freezing by design — see sync_socket.py).
        self.sync_sockets = SyncTCPSockets()
        self._running = False
        self._exit_code = 0
        # --strict-tests: unhandled callback errors are recorded at the
        # dispatch boundaries (timer/UI/net) and fail the run even if a
        # later callback exits 0 — sticky, never cleared
        self._callback_failures: list[dict[str, Any]] = []
        self._callback_failures_truncated = False
        self._strict_tests = bool((config or {}).get("strict-tests"))
        # api.registerEndpoint: QA-registered endpoint handlers (offline-sim
        # feature — modules/QAs can emulate missing HC3 panels, or override
        # built-in behavior). qa -> route_id -> (method, regex, params,
        # override); earliest route id wins on pattern collisions.
        self._user_routes: dict[
            int, dict[int, tuple[str, re.Pattern[str], dict[str, int], bool]]
        ] = {}
        self._user_route_seq = 0
        self._pending_user_api: dict[int, int] = {}  # suspended CALLER qa -> OWNER qa
        self._log_json = False  # --log json: QA log lines as JSON
        self._logfile: Any = None  # --logfile FILE: log copy (ANSI stripped)
        self._syslog: Any = None  # --syslog FILE: system events, one JSON line each
        self._pump_task: asyncio.Task[None] | None = None
        # replay bookkeeping: whether the first outbound batch has reached
        # Lua, and the events that fired before it (the QA's boot is
        # timer-wrapped — they are buffered and flushed after the next
        # fire_due pass, so the boot timer always beats them)
        self._replay_delivered = False
        self._replay_pending: list[dict[str, Any]] = []
        # feed delivery: state.events index already swept to subscribers
        # (the pump's one sweep covers every recorded event — routes, QAs,
        # mirrors, replay)
        self._feed_idx = 0
        self.env = EnvChain()  # os.getenv chain: local .env > ~/.env > process env
        # HC3 REST API: the offline sim with api_mode="local" (the explicit
        # constructor default), the real HC3 otherwise — and with None (no
        # flag at all) the default is OFFLINE, so no credentials are needed
        # unless the caller opts into the HC3.
        if api_mode is None:
            api_mode = "local"  # default: offline (the sim) — online is opt-in
        if api_mode != "local":
            base_url = self.env.get("HC3_URL")
            host = self.env.get("HC3_HOST")
            if not base_url and host:
                base_url = f"http://{host}/"
            if not base_url:
                raise ValueError(
                    "online mode requires HC3_URL (or HC3_HOST) in the environment "
                    "— run with --api local or --%%mode:offline for the simulated HC3"
                )
            self.hc3 = Hc3Remote(
                base_url,
                user=self.env.get("HC3_USER"),
                password=self.env.get("HC3_PASSWORD"),
                pin=self.env.get("HC3_PIN"),
                on_auth_error=self._on_hc3_auth_error,
            )
        else:
            self.hc3 = None
        self.api = Api(self, seed)
        # Online (and proxy, which requires online): a seeded house keeps its
        # own copies of the seeded ids — the sim answers first for ids it
        # owns, so a seeded id that also exists on the controller shadows
        # the real device (reads AND actions). Warn up front; each actual
        # clash is also reported once in the /devices union.
        if self.hc3 is not None and seed and seed.get("devices"):
            logger.warning(
                "online mode with a seeded house: emulated devices shadow "
                "same-id HC3 devices — reads and actions on a seeded id run "
                "in the emulator, not on the controller"
            )
        # Layer-2 selection: the seed's "emulate" key instantiates the
        # bundled sim device for the listed house devices (or "all"),
        # pinned to their ids. Loaded at start() — the pump must be up.
        # Absent = layer 1 only (the seeded entries stay inert), the default.
        self._emulate_devices: list[int] = []
        self._auto_emulating = False
        if seed and "emulate" in seed:
            emulate = seed["emulate"]
            if emulate in ("all", True):
                self._emulate_devices = [
                    int(device["id"])
                    for device in seed.get("devices") or []
                    if _simdevice_for_type(str(device.get("type") or ""))
                ]
            elif isinstance(emulate, list):
                for entry in emulate:
                    try:
                        self._emulate_devices.append(int(entry))
                    except (TypeError, ValueError) as exc:
                        raise ValueError(
                            "--%%db 'emulate' entries must be device ids, got {entry!r}"
                        ) from exc
            else:
                raise ValueError("--%%db 'emulate' must be a list of device ids or 'all'")
        self._handlers: dict[str, Callable[[dict[str, Any]], Any]] = {
            messages.SET_TIMEOUT: self._handle_set_timeout,
            messages.HTTP_REQUEST: self._handle_http_request,
            messages.TCP_CONNECT: self._handle_tcp_connect,
            messages.SCENE_TRIGGER: self._handle_scene_trigger,
            messages.TCP_SEND: self._handle_tcp_send,
            messages.TCP_READ: self._handle_tcp_read,
            messages.TCP_CLOSE: self._handle_tcp_close,
            messages.UDP_SEND: self._handle_udp_send,
            messages.UDP_RECEIVE: self._handle_udp_receive,
            messages.WS_CONNECT: self._handle_ws_connect,
            messages.WS_SEND: self._handle_ws_send,
            messages.MQTT_CONNECT: self._handle_mqtt_connect,
            messages.MQTT_SUBSCRIBE: self._handle_mqtt_subscribe,
            messages.MQTT_UNSUBSCRIBE: self._handle_mqtt_unsubscribe,
            messages.MQTT_PUBLISH: self._handle_mqtt_publish,
            messages.MQTT_DISCONNECT: self._handle_mqtt_disconnect,
            messages.CLEAR_TIMEOUT: self._handle_clear_timeout,
            messages.API_CALL: self._handle_api_call,
            messages.HELPER_CALL: self._handle_api_call,
            messages.USER_API_RESULT: self._handle_user_api_result,
            messages.POST_REFRESH_EVENT: self._handle_post_refresh_event,
            messages.QA_VARS: self._handle_qa_vars,
            messages.LOG: self._handle_log,
            messages.EXIT: self._handle_exit,
            messages.QA_LOADED: self._handle_qa_loaded,
        }
        self._next_qa_id = 5000  # engine-assigned QA ids start at 5000
        self._qas: dict[int, dict[str, Any]] = {}  # QA directory (engine-owned)
        # temp files backing loadQAfromString QAs; deleted once the QA loads
        self._temp_qa_paths: set[str] = set()
        self._qa_file_dirs: set[str] = set()  # temp dirs for api-managed QA files
        # in-flight net.HTTPClient tasks: they count as pending work, so the
        # CLI keeps running until responses are delivered
        self._http_tasks: set[asyncio.Task[None]] = set()
        self._qa_http_tasks: dict[int, set[asyncio.Task[None]]] = {}  # qa -> in-flight HTTP/SSE
        # remote api.* calls in flight on flua-api worker threads (a
        # suspended QA is waiting on each). Counted by has_pending_work so
        # the graceful-exit check never ends a run mid-call; incremented
        # before the thread starts, decremented in its finally (GIL-atomic).
        self._api_calls_inflight = 0
        # net.TCPSocket ops run in worker threads over their own pool (the
        # debugger's sockets stay single-threaded on the main thread)
        self.qa_sockets = SyncTCPSockets()
        self.qa_udp = SyncUDPSockets()
        self.qa_websockets = WebSocketPool(self._on_ws_event, trace=self._ws_trace)
        self.server_host = ServerHost(self)  # net.*Server hosts (mock servers)
        self._loop: asyncio.AbstractEventLoop | None = None
        self.qa_mqtt = MqttPool(self._on_mqtt_event)
        # Proxy mode (--%%mode:proxy): the callback server the HC3 proxy
        # posts actions/UI events to, plus the in-flight CONNECT tasks.
        self._proxy_server: ApiServer | None = None
        self._proxy_tasks: set[asyncio.Task[None]] = set()
        # The sim's own HTTP API server port (--ui), when one runs: offline
        # loopback requests (127.0.0.1:11111/11112) rewrite here.
        self._sim_api_port: int | None = None
        install_bindings(self)
        # .flua.lua (local > home > legacy ~/.plua/config.lua)
        self._load_lua_config()
        # --%%location (the main QA's directive) pins the sim's location; it
        # wins over .flua.lua (which won over the db/seed file) — a runtime
        # PUT /settings/location wins over all of them
        if isinstance(location, dict):
            for key in ("latitude", "longitude"):
                if location.get(key) is not None:
                    self.api.state.location[key] = location[key]

    def virtual_now(self) -> float:
        """The virtual clock, advanced to wall. os.time()/millitime reads
        mid-callback must see current time — the pump cannot tick while a
        long QA callback runs, so the raw clock would lag by the callback's
        duration and timer-compensation math (loop patterns in QAs) would
        drift. tick() is delta-based, so the pump's own ticks stay exact."""
        self.clock.tick(time.monotonic())
        return self.clock.time

    def qa_is_offline(self, qa_id: int | None) -> bool:
        """--%%mode:offline (legacy --%%offline:true) on a QA pins its api.*
        calls to the sim."""
        if qa_id is None:
            return False
        info = self._qas.get(int(qa_id))
        return bool(info and info.get("config", {}).get("offline"))

    def qa_is_readonly(self, qa_id: int | None) -> bool:
        """--%%mode:readonly on a QA: its api.* calls may read the HC3 but
        never mutate it — remote writes are refused with 403 (sim-owned
        writes still work; they never reach the controller)."""
        if qa_id is None:
            return False
        info = self._qas.get(int(qa_id))
        return bool(info and info.get("config", {}).get("readonly"))

    def qa_readonly_call(self, qa_id: int | None) -> bool:
        """--%%mode:readonly+call: the readonly QA may still run device
        actions (POST /devices/{id}/action/..., the fibaro.call channel) —
        test code wants to flip a light to see it work; creating or
        deleting resources stays blocked."""
        if qa_id is None:
            return False
        info = self._qas.get(int(qa_id))
        return bool(info and info.get("config", {}).get("readonlyCall"))

    def qa_mode(self, qa_id: int) -> str:
        """The QA's effective runtime mode ("proxy" | "online" | "offline"):
        a proxy QA in a remote run is proxy; otherwise remote, unless the QA
        pinned itself offline (--%%mode:offline) or no HC3 backend exists."""
        info = self._qas.get(int(qa_id))
        if info is not None and info.get("proxy"):
            return "proxy"
        if self.hc3 is not None and not self.qa_is_offline(qa_id):
            return "online"
        return "offline"

    def qa_keep_alive(self, qa_id: int) -> None:
        """_FLUA.keepAlive(): keep the run alive past idle for this QA's
        lifetime (simulated devices, servers under test). Counted by
        has_pending_work in every mode; the QA's exit clears it."""
        info = self._qas.get(int(qa_id))
        if info is not None:
            info["keepAlive"] = True

    def _keep_alive_active(self) -> bool:
        """True while any loaded, not-yet-exited QA asked to stay up:
        ``_FLUA.keepAlive()`` at runtime (simulated devices, test servers)
        or the ``--%%keep-alive:true`` directive / proxy mode — in every
        mode. The directive is the portable form: on the real HC3 it is
        just a comment, so a QA can opt in without flua-only calls."""
        for info in self._qas.values():
            if not info.get("loaded") or info.get("exited") is not None:
                continue
            if info.get("keepAlive"):
                return True
            if bool(info.get("config", {}).get("keep-alive") or info.get("proxy")):
                return True
        return False

    @staticmethod
    def _find_lua_config() -> Path | None:
        for path in (
            Path.cwd() / ".flua.lua",
            Path.home() / ".flua.lua",
            Path.home() / ".plua" / "config.lua",
        ):
            if path.exists():
                return path
        return None

    def _load_lua_config(self) -> None:
        """Load the Lua config file into the Lua state as _FLUA.configFile.
        Per-QA configs merge it at bootstrap (the file is the base, --%%
        annotations win). The file must ``return { ... }`` — a bare table
        is not a valid Lua chunk."""
        path = self._find_lua_config()
        if path is None:
            return
        source = path.read_text(encoding="utf-8")
        try:
            table = self._lua.execute(source)
        except Exception as exc:
            raise ValueError(f"error in Lua config {path}: {exc}") from exc
        if lupa.lua_type(table) != "table":
            raise ValueError(f"Lua config {path} must return a table")
        self._lua.globals()["_FLUA"]["configFile"] = table
        # the UI viewer's default theme: viewer = { bg = "#...", panel = "#..." }
        # in .flua.lua — served at /flua/theme; ?bg=/ ?panel= URL params still
        # win per window
        viewer = table["viewer"]
        if lupa.lua_type(viewer) == "table":
            theme = {}
            for key in ("bg", "panel"):
                value = viewer[key]
                # lupa converts Lua strings to Python str (lua_type is None
                # for them) — isinstance is the right check
                if isinstance(value, str):
                    theme[key] = value
            self.api.state.viewer_theme = theme
        location = table["location"]
        if lupa.lua_type(location) == "table":
            # .flua.lua configures the sim's controller location (device 1's
            # sunrise/sunset); it wins over the db file's location, and a
            # runtime PUT /settings/location wins over both
            for key in ("latitude", "longitude"):
                value = location[key]
                if value is not None:
                    self.api.state.location[key] = float(value)

    # -- bridge surface (used by bindings.py) ---------------------------------

    def post(self, msg: dict[str, Any]) -> None:
        """Append a Lua -> Python message. Never blocks, never calls Lua."""
        self._inbound.append(msg)

    def post_log(self, level: str, text: str) -> None:
        """Post a flua notice through the pump in the plain console format
        AND record it in the /debugMessages buffer with the 'flua' tag — the
        greeting, viewer announces, proxy lifecycle, watch notices all use
        this, so the console buffer is complete in both log modes."""
        self.api.state.record_debug_message(str(level).lower(), "flua", text, self.clock.time)
        self.post(messages.log(level, text))

    def _debug_message(self, level: str, tag: str | None, text: str) -> None:
        """Record one QA console line in the sim's /debugMessages buffer
        (same sync/depth guarantees as log_line: pure state append, never
        Lua, so it is safe inside debugger-stepped code)."""
        self.api.state.record_debug_message(str(level).lower(), tag, text, self.clock.time)

    def _system_event(self, event: str, qa: int | None, detail: str, code: int = 0) -> None:
        """Record one structured lifecycle/crash entry in /flua/systemLog
        (pure state append — safe at any call depth, any thread)."""
        tag = None
        if qa is not None:
            info = self.qa_info(int(qa))
            if info is not None:
                tag = f"{info['name']}{qa}"
        entry = self.api.state.record_system_event(
            event, None if qa is None else int(qa), tag, detail, self.clock.time, code=code
        )
        if self._syslog is not None:
            try:
                self._syslog.write(json.dumps(entry, ensure_ascii=False) + "\n")
                self._syslog.flush()
            except OSError:
                pass

    def trace_event(self, category: str, qa: int | None, data: dict[str, Any]) -> None:
        """Record one opt-in structured trace (--trace): an "event: trace"
        entry with a ``category`` and a ``data`` dict — the same channel as
        system events (syslog file + /flua/systemLog). Silent unless the
        category was enabled; thread-safe like _system_event."""
        if category not in self._trace:
            return
        detail = ", ".join(f"{key}={value}" for key, value in data.items())
        if len(detail) > 200:
            detail = detail[:200] + "..."
        tag = None
        if qa is not None:
            info = self.qa_info(int(qa))
            if info is not None:
                tag = f"{info['name']}{qa}"
        entry = self.api.state.record_system_event(
            "trace",
            None if qa is None else int(qa),
            tag,
            detail,
            self.clock.time,
            data={"category": category, **data},
        )
        if self._syslog is not None:
            try:
                self._syslog.write(json.dumps(entry, ensure_ascii=False) + "\n")
                self._syslog.flush()
            except OSError:
                pass

    def log_line(self, level: str, text: str) -> None:
        """Print a QA log line directly (safe at any call depth: only stdout
        and logging, never Lua state — so it works inside debugger-stepped
        code, where the pump is frozen)."""
        self._handle_log({"type": messages.LOG, "level": level, "text": text})

    def log_structured(self, level: str, tag: Any, qaid: Any, text: str) -> None:
        """--log json: a QA log line as fields (level, tag, qa id, message)
        instead of a pre-formatted line. Same sync/depth guarantees as
        log_line."""
        self._handle_log_structured(
            {
                "type": messages.LOG_STRUCTURED,
                "level": str(level),
                "tag": None if tag is None else str(tag),
                "qaid": None if qaid is None else int(qaid),
                "text": str(text),
            }
        )

    def set_log_mode(self, fmt: str = "text", logfile: str | None = None) -> None:
        """--log/--logfile: JSON-lines QA logs and/or a log copy in a file
        (ANSI stripped). Must run before the QAs load (it flips the Lua-side
        flag the log formatter consults)."""
        self._log_json = fmt == "json"
        self._lua.globals()["_FLUA"]["logJson"] = self._log_json
        if logfile:
            self._logfile = open(logfile, "a", encoding="utf-8")

    def set_syslog(self, path: str) -> None:
        """--syslog FILE: append every system/crash event as one JSON line —
        the complete on-disk history, where /flua/systemLog is the bounded
        in-memory buffer."""
        self._syslog = open(path, "a", encoding="utf-8")

    def _logfile_write(self, line: str) -> None:
        if self._logfile is None:
            return
        try:
            self._logfile.write(line + "\n")
            self._logfile.flush()
        except OSError:
            pass

    def _print(self, text: str) -> None:
        """Print a QA log line to the engine's log stream, tolerating
        encodings the stream cannot represent (backslash escapes)."""
        stream = self._log_stream if self._log_stream is not None else sys.stdout
        encoding = getattr(stream, "encoding", None)
        if encoding:
            text = text.encode(encoding, errors="backslashreplace").decode(encoding)
        print(text, file=stream, flush=True)

    def flua_log(self, level: str, qa_id: int | None, message: str) -> None:
        """Flua's own log lines — visually distinct from QA logs: a [FLUA]
        level column plus the QA tag (name+id) the message belongs to, with
        the virtual-clock timestamp. Pure Python, safe at any call depth
        (like log_line)."""
        date = datetime.fromtimestamp(self.clock.time).strftime("[%d.%m.%Y][%H:%M:%S]")
        tag = "flua"
        if qa_id is not None:
            info = self.qa_info(int(qa_id))
            if info is not None:
                tag = f"{info['name']}{qa_id}"
        text = str(message)
        logger.debug("Flua [%s]: %s", level, text)
        self.api.state.record_debug_message(str(level).lower(), tag, text, self.clock.time)
        if self._log_json:
            # stdout stays pure JSON; flua's own notices go to stderr
            print(f"{date}[FLUA   ][{tag}]: {text}", file=sys.stderr)
            return
        if self.color_enabled():
            self._print(f"\x1b[37m{date}\x1b[35m[FLUA   ]\x1b[37m[{tag}]: {text}\x1b[0m")
        else:
            self._print(f"{date}[FLUA   ][{tag}]: {text}")

    def render_html(self, text: str, plain: bool = False) -> str:
        """Render the HTML subset the HC3 console supports in QA log
        messages (see loghtml.py). Pure Python — safe at any Lua call depth
        like log_line. ``plain`` strips the tags without colors (JSON logs)."""
        return render_html_tags(str(text), False if plain else self.color_enabled())

    def fetch_url(self, url: str) -> tuple[int | None, str | bytes, dict[str, str]]:
        """Server-side fetch for GET /proxy?url=... (the HC3's UI helper):
        one blocking HTTP GET through the engine's HTTP client. Transport
        failures return status None (the route answers 502). The body comes
        back as RAW bytes (byte-faithful for images; the route JSON-decodes
        when it can).

        Embedded credentials work like the HC3's proxy: urllib does not
        consume userinfo URLs itself, so the userinfo is stripped and sent
        as a Basic Authorization header (user/pass percent-decoded — the
        classic restricted-endpoint call, e.g. the zigbee API). The HC3's
        loopback-only credential-free API (ports 11111/11112) is rewritten
        to the controller's standard API with the configured credentials —
        QAs use it to avoid embedding credentials in the code."""
        try:
            parts = urllib.parse.urlsplit(url)
            # QAs write HC3-relative URLs: 127.0.0.1/localhost means "the
            # controller itself". In online mode that is the real HC3 — not
            # the machine flua runs on — so rewrite the host to the HC3's.
            loopback = parts.hostname in ("127.0.0.1", "localhost")
            # ports 11111/11112 are the HC3's loopback-only, credential-free
            # API (11112 is rumoured to be its TLS twin, but QAs write plain
            # http anyway): QAs on the controller call them to avoid
            # embedding credentials. flua runs on the dev machine, not the
            # controller — substitute the standard API (scheme, host, port)
            # and use the configured credentials below.
            port_11111 = loopback and parts.port in (11111, 11112) and self.hc3 is not None
            if loopback and self.hc3 is not None:
                hc3_parts = urllib.parse.urlsplit(self.hc3.base_url)
                new_host = hc3_parts.hostname or parts.hostname
                if port_11111:
                    new_port = hc3_parts.port
                    scheme = hc3_parts.scheme or parts.scheme
                else:
                    new_port = parts.port if parts.port is not None else hc3_parts.port
                    scheme = parts.scheme
                hostport = f"[{new_host}]" if ":" in new_host else new_host
                if new_port is not None:
                    hostport += f":{new_port}"
                # keep the userinfo — the auth is injected below (dropping it
                # here silently skipped the Authorization header: 401s)
                netloc = parts.netloc
                if "@" in netloc:
                    netloc = netloc.rsplit("@", 1)[0] + "@" + hostport
                else:
                    netloc = hostport
                url = urllib.parse.urlunsplit(
                    (scheme, netloc, parts.path, parts.query, parts.fragment)
                )
                parts = urllib.parse.urlsplit(url)
            if parts.username is not None:
                user = urllib.parse.unquote(parts.username)
                password = urllib.parse.unquote(parts.password or "")
                host = parts.hostname or ""
                if parts.port is not None:
                    host += f":{parts.port}"
                url = urllib.parse.urlunsplit(
                    (parts.scheme, host, parts.path, parts.query, parts.fragment)
                )
                token = base64.b64encode(f"{user}:{password}".encode()).decode()
                return http_call("GET", url, {"Authorization": f"Basic {token}"}, binary=True)
            if port_11111:
                auth = self.hc3.auth_header
                if auth is not None:
                    return http_call("GET", url, {"Authorization": auth}, binary=True)
            return http_call("GET", url, binary=True)
        except OSError:
            return None, "", {}

    def debug_log(self, text: str) -> None:
        """Print a --%%debug line, cut short after --%%loglength characters
        (default 120; "..." marks the cut)."""
        try:
            limit = int(self.config.get("loglength") or 120)
        except (TypeError, ValueError):
            limit = 120
        if len(text) > limit:
            text = text[:limit] + "..."
        self.log_line("debug", text)

    def enqueue_outbound(self, msg: dict[str, Any]) -> None:
        """Queue a Python -> Lua message for the pump to deliver."""
        self._outbound.put_nowait(msg)

    def _post_from_worker(
        self, out: dict[str, Any], loop: Any, done: Callable[[], None] | None = None
    ) -> None:
        """Hand a message from a worker thread to the pump loop, with the
        enqueue and an optional bookkeeping callback (``done``) run together
        on the loop — atomically as seen by has_pending_work(): never a state
        where the counter is already decremented but the result is not yet in
        the outbound queue (the window where the CLI's 50 ms idle poll ended
        the run mid-call). Drops both when the loop is already closed (the
        engine was torn down while the call was in flight — the QA is gone,
        the result means nothing)."""

        def finish() -> None:
            self.enqueue_outbound(out)
            if done is not None:
                done()

        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if loop is not None and running is not loop:
            try:
                loop.call_soon_threadsafe(finish)
                return
            except RuntimeError:
                return  # loop closed — the run is over
        finish()

    def lua_runtime(self) -> lupa.LuaRuntime:
        return self._lua

    def lua_version(self) -> str:
        """The Lua interpreter version string (e.g. "Lua 5.4")."""
        return self._lua.execute("return _VERSION")

    def evaluate_vars(self, var_exprs: dict[str, str]) -> dict[str, Any]:
        """Evaluate ``--%%var`` expressions without loading or running QA
        code — the packaging tools' bake step. Same scope and rules as QA
        bootstrap: ``{config, os}`` in scope, ``config`` = the .flua.lua
        config file, ``os.getenv`` reads the .env chain. A faulty expression
        raises ValueError (naming the variable); an expression that
        evaluates to nil leaves the variable out of the result."""
        if not var_exprs:
            return {}
        try:
            flua = self._lua.globals()["_FLUA"]
            result = flua["evalVars"](self._lua.table_from(var_exprs, recursive=True))
        except Exception as exc:
            message = str(exc).splitlines()[0] if str(exc) else "--%%var evaluation failed"
            raise ValueError(message) from exc
        return {str(key): lua_to_python(value, self._lua) for key, value in (result or {}).items()}

    def execute(self, lua_code: str) -> Any:
        """Execute Lua code synchronously at the top level.

        Only call when Lua is not on the stack (CLI bootstrap, tests). All
        runtime traffic must go through the queues.
        """
        return self._lua.execute(lua_code)

    def set_lua_global(self, name: str, value: Any) -> None:
        self._lua.globals()[name] = value

    def start_qa(
        self,
        path: str | None,
        code: str | None,
        qa_config: dict[str, Any],
        arg0: str,
    ) -> int:
        """Load a QuickApp in its own sandboxed environment.

        The QA runs as a tracked 0 ms timer inside a per-QA environment
        (isolated globals, per-QA timer tracking); see the QA section of
        lua/init.lua. ``path`` (loadfile) or ``code`` (load) is the QA body.

        Returns the QA id assigned by the engine — unique within this run,
        starting at 5000 and incrementing per QA.
        """
        qa_id = self._prepare_qa(path, code, qa_config, arg0)
        cfg = self._lua.table_from(self._qas[qa_id]["config"], recursive=True)
        arg = self._lua.table()
        arg[0] = arg0
        flua = self._lua.globals()["_FLUA"]
        if path is not None:
            flua["startQaFile"](qa_id, path, cfg, arg)
        else:
            flua["startQaCode"](qa_id, code, cfg, arg)
        return qa_id

    def _prepare_qa(
        self,
        path: str | None,
        code: str | None,
        qa_config: dict[str, Any],
        arg0: str,
        *,
        packing: bool = False,
    ) -> int:
        """Assign a QA id, resolve its name, register it in the sim directory.

        Proxy mode (--%%mode:proxy, online only) resolves the proxy device on
        the HC3 FIRST, before the id is assigned: the emulated QA runs under
        the proxy's HC3 id, so the two are treated as one device (caveat 2: same
        deviceID). ``packing`` (build_fqa) never engages proxy mode or warns:
        the package captures the QA's own files and properties, and packing is
        credential-free by design.
        """
        qa_config = _apply_mode(dict(qa_config))  # mode/offline/proxy -> flags
        name = qa_config.get("name")
        if name is None:
            # names need not be unique: config name, else the script's
            # basename without path/suffix, else plain QA. The log tag is
            # always <name><id>, so embedding the id here would double it
            # (QA50005000) — "QA" alone yields the tag QA5000.
            name = Path(arg0).stem if arg0.endswith(".lua") else "QA"
            qa_config["name"] = name
        # Proxy mode needs the real HC3; offline it degrades to a plain QA
        # with a warning ("Offline mode, proxy disabled") — except when
        # packing, which is credential-free by design (no warning there).
        proxy_enabled = bool(qa_config.get("proxy"))
        if proxy_enabled and self.hc3 is None:
            if not packing:
                logger.warning(
                    "--%%mode:proxy needs online mode (HC3 credentials) — proxy disabled for %s",
                    name,
                )
            proxy_enabled = False
        if proxy_enabled and self._db_persist:
            # proxy mode mirrors everything on the HC3 — the db file would
            # only fight the mirror
            logger.warning("--%%db:+ persistence ignored in proxy mode (state lives on the HC3)")
            self._db_persist = False
        self._normalize_files(qa_config)
        # Device properties: skeleton defaults < --%%properties < --%%property
        # and the named directives (--%%uid/description/model/build/
        # manufacturer), which map onto the device's properties directly.
        device_properties = dict(qa_config.get("properties") or {})
        device_properties.update(qa_config.get("property") or {})
        for directive, prop in _PROPERTY_DIRECTIVES.items():
            if qa_config.get(directive) is not None:
                device_properties[prop] = qa_config[directive]
        if qa_config.get("u"):
            # --%%u rows -> the HC3's UI property structures (viewLayout =
            # legacy $jason, uiView = the new component format, uiCallbacks =
            # {name, eventType, callback} for UI event routing). The layout
            # title embeds the preliminary engine id; the HC3 rewrites titles
            # at device creation (same as the .fqa export path).
            ui = compile_ui(qa_config["u"], self._next_qa_id)
            device_properties["uiCallbacks"] = ui["uiCallbacks"]
            device_properties["viewLayout"] = ui["viewLayout"]
            device_properties["uiView"] = ui["uiView"]
        if qa_config.get("useUiView") is not None:
            device_properties["useUiView"] = bool(qa_config["useUiView"])
        else:
            # undeclared: default to the legacy layout (viewLayout is still
            # the common case) — this also overrides the catalog skeleton's
            # captured instance value, which says true from its donor device
            device_properties["useUiView"] = False
        if path is not None:
            # --%%file paths resolve relative to the main file's directory;
            # a $ prefix (--%%file:$lib.lua,name) loads a library BUNDLED
            # with flua (src/flua/lua/lib, shipped in the wheel) — plain
            # Lua that also runs on the HC3, so it travels in the .fqa like
            # any QA file
            base = Path(path).parent
            for entry in qa_config.get("files") or []:
                entry_path = entry.get("path")
                if not entry_path:
                    continue
                if entry_path.startswith("$"):
                    lib_name = entry_path[1:].lstrip("/")
                    if Path(lib_name).name != lib_name or lib_name in ("", ".", ".."):
                        raise ValueError(f"bad bundled library name: {entry_path!r}")
                    bundled = BUNDLED_LIB_DIR / lib_name
                    if not bundled.is_file():
                        raise ValueError(
                            f"bundled library not found: {entry_path!r} (not in {BUNDLED_LIB_DIR})"
                        )
                    entry["path"] = str(bundled)
                elif not Path(entry_path).is_absolute():
                    entry["path"] = str(base / entry_path)
        if qa_config.get("rsrc") or qa_config.get("files"):
            # --%%rsrc:name:{rows} -> child uiViews reachable as
            # fibaro.RSRC.name in the running QA (the Lua side injects the
            # table into the QA env; the export synthesizes rsrc.lua). The
            # compiled form replaces the parsed entries so config travels
            # self-contained (restarts and exports rebuild from it).
            #
            # --%%rsrc declarations are also collected from the --%%file
            # extras (resources belong with the file that defines the
            # children, whose paths are now resolved). Repeated directives
            # with the same name EXTEND the resource's rows (--%%u style),
            # but a name re-declared by a later FILE replaces the earlier
            # file's rows (the main overrides an extra's — the pinned
            # contract). The loop variable must not shadow ``name`` — the
            # QA's name below.
            rsrc_entries: list[tuple[str, dict[str, Any]]] = []
            for entry in qa_config.get("files") or []:
                source = self._read_source(entry["path"]) if entry.get("path") else ""
                if source:
                    for rsrc in parse_annotations(source, warn_unknown=False).get("rsrc") or []:
                        rsrc_entries.append((str(entry["name"]), rsrc))
            for rsrc in qa_config.get("rsrc") or []:
                rsrc_entries.append(("main", rsrc))
            if rsrc_entries:
                by_name: dict[str, list[Any]] = {}
                owner: dict[str, str] = {}  # the file that last declared the name
                for owner_tag, rsrc in rsrc_entries:
                    rsrc_name = str(rsrc["name"])
                    if owner.get(rsrc_name, owner_tag) != owner_tag:
                        # a later file re-declares the name: its rows replace
                        by_name[rsrc_name] = list(rsrc["rows"])
                    else:
                        by_name.setdefault(rsrc_name, []).extend(rsrc["rows"])
                    owner[rsrc_name] = owner_tag
                compiled = {}
                for rsrc_name, rows in by_name.items():
                    ui = compile_ui(rows, self._next_qa_id)
                    compiled[rsrc_name] = child_bindings(ui["uiView"], ui["uiCallbacks"])
                qa_config["rsrc"] = compiled
        # --%%icons:path — a LOCAL icon set folder for the web view: the QA
        # previews its custom icons without uploading them (a synthetic
        # Local<qaId> set serves the folder's icon*.png/svg files and the
        # QA's own id becomes the deviceIcon). Resolves like --%%file.
        icon_dir = None
        if qa_config.get("icons"):
            if path is None:
                logger.warning("--%%icons needs a QA file to resolve against: %s", name)
            else:
                icon_dir = (Path(path).parent / str(qa_config["icons"])).resolve()
                if not icon_dir.is_dir():
                    logger.warning("--%%icons: %s is not a directory — no local icon set", icon_dir)
                    icon_dir = None
        # --%%deviceId:N pins the QA to a fixed device id (layer-2 device
        # emulation: a downloaded QA or a loadSimDevice stand-in runs under
        # the real house device's id). downloadQA writes the directive into
        # downloaded files, uploadFile reads it back. Packing never pins —
        # the id is runtime identity, not package content.
        device_id_pin = None if packing else qa_config.get("deviceId")
        if device_id_pin is not None:
            try:
                device_id_pin = int(device_id_pin)
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    f"--%%deviceId must be an integer device id, got {device_id_pin!r}"
                ) from exc
            if device_id_pin <= 1:
                raise ValueError(
                    "--%%deviceId must be > 1 (device 1 is the controller itself), "
                    f"got {device_id_pin}"
                )
        if proxy_enabled:
            if device_id_pin is not None:
                logger.warning(
                    "--%%deviceId:%d ignored in proxy mode (the HC3 assigns the proxy's id)",
                    device_id_pin,
                )
            # reuse or deploy the proxy FIRST: its HC3 id becomes the QA's id
            proxy_device = resolve_proxy(
                self,
                name,
                qa_config.get("type"),
                device_properties,
                qa_config.get("useUiView"),  # None unless --%%useUiView is declared
                no_ui=bool(qa_config.get("proxyNoUI")),  # --%%mode:proxy,noUI
            )
            qa_id = int(proxy_device["id"])
        elif device_id_pin is not None:
            qa_id = device_id_pin
            if self.hc3 is not None and not self._auto_emulating:
                logger.warning(
                    "--%%deviceId:%d pins an emulated QA to a fixed id while online — "
                    "a same-id HC3 device is shadowed: reads and actions on the id "
                    "run in the emulator, not on the controller",
                    qa_id,
                )
            if qa_id in self._qas:
                raise ValueError(f"--%%deviceId:{qa_id} is already a running QA's id")
            if qa_id in self.api.state.devices and not self._auto_emulating:
                existing = self.api.state.devices[qa_id]
                logger.warning(
                    "--%%deviceId:%d replaces the sim's existing %r device — the "
                    "pinned QA takes over the id",
                    qa_id,
                    existing.get("name"),
                )
            # the pin may reach beyond the auto-assigned range: keep the
            # counter ahead of it so future QAs never collide with the pin
            if qa_id >= self._next_qa_id:
                self._next_qa_id = qa_id + 1
        else:
            qa_id = self._next_qa_id
            self._next_qa_id += 1
            while qa_id in self._qas or qa_id in self.api.state.devices:
                qa_id = self._next_qa_id
                self._next_qa_id += 1
        if icon_dir is not None and not packing:
            # the fake iconset id is the QA's own id: unique per QA, never a
            # real icon id, and the iconMap/channel resolve it to the local
            # folder. An explicit --%%property:deviceIcon wins (setdefault).
            # Skipped when packing: a distributable package must not carry
            # the local preview id.
            device_properties.setdefault("deviceIcon", qa_id)
            self.api.state.local_icons[qa_id] = {
                "dir": str(icon_dir),
                "type": str(qa_config.get("type") or ""),
            }
        self._qas[qa_id] = {
            "name": name,
            "path": path,
            "code": code,
            "loaded": False,
            "type": qa_config.get("type"),
            "properties": device_properties,
            "config": qa_config,  # resolved copy (name/type/properties filled in)
            "proxy": proxy_enabled,
        }
        self._qas[qa_id]["files"] = self._build_files(path, code, qa_config)
        # --%%var/--%%svar values become the device's quickAppVariables
        # BEFORE the QA boots: on the HC3 the device is created with
        # initialProperties, so api.get("/devices/<id>") inside onInit
        # already shows them (QAs that build child devices from variable
        # names depend on this). Evaluate the expressions in Lua with the
        # same scope as the QA's own bootstrap (bootstrapQa), then seed the
        # registration properties. --%%svar entries are typed 'password'
        # (the HC3's web editor masks them). A secret wins over a
        # same-named --%%var.
        var_exprs = qa_config.get("var")
        svar_exprs = qa_config.get("svar")
        exprs: dict[str, Any] = {}
        if isinstance(var_exprs, dict):
            exprs.update(var_exprs)
        if isinstance(svar_exprs, dict):
            exprs.update(svar_exprs)
        if exprs:
            try:
                flua = self._lua.globals()["_FLUA"]
                evaluated = flua["evalVars"](
                    self._lua.table_from(exprs, recursive=True),
                    self._lua.table_from(qa_config, recursive=True),
                )
                variables = lua_to_python(evaluated, self._lua)
                if isinstance(variables, dict) and variables:
                    device_properties["quickAppVariables"] = [
                        {
                            "name": str(var_name),
                            "value": value,
                            "isHidden": False,
                            **(
                                {"type": "password"}
                                if isinstance(svar_exprs, dict) and var_name in svar_exprs
                                else {}
                            ),
                        }
                        for var_name, value in variables.items()
                    ]
            except Exception:
                # faulty --%%var/--%%svar expressions are reported by the
                # QA's own bootstrap (which exits the QA) — seeding is
                # best-effort
                logger.warning("could not evaluate --%%var/--%%svar for QA %s: %s", name, qa_id)
        # Register the QA as a device before its code runs: on the HC3 the
        # plugin device exists before onInit executes, and onInit's own api
        # calls (internalStorage, updateProperty) must find it.
        self._restore_qa_state(name, qa_id, device_properties)
        self.api.register_qa(
            qa_id, name, qa_config.get("type"), device_properties, proxy=proxy_enabled
        )
        # (the DeviceCreatedEvent reaches subscribers through the pump's feed
        # sweep — no per-site enqueue)
        if qa_config.get("scene"):
            # a scene QA also lives in the scene table: GET /scenes serves it
            # and POST /scenes/{id}/execute runs its actions (phase 1: manual
            # runs only — the conditions evaluator arrives in phase 2)
            self.api.state.scenes[qa_id] = {
                "id": qa_id,
                "name": name,
                "running": False,
                "kind": "luaScene",
            }
        # a packaged .fqa can declare interfaces beyond the type skeleton
        # (e.g. a child device's extra interfaces) — apply them, like
        # import_qa does for uploads
        interfaces = qa_config.get("initialInterfaces")
        if isinstance(interfaces, list):
            device = self.api.state.devices.get(qa_id)
            if device is not None:
                current = device.get("interfaces")
                if not isinstance(current, list):
                    current = []
                    device["interfaces"] = current
                for interface in interfaces:
                    if interface != "quickApp" and interface not in current:
                        current.append(interface)
        # --%%interface:name[,name...] — the QA's device gets the
        # interface's properties (at their defaults) and action metadata
        # (schema semantics, ADR 0014)
        interfaces = qa_config.get("interface")
        if isinstance(interfaces, list):
            device = self.api.state.devices.get(qa_id)
            if device is not None:
                current = device.get("interfaces")
                if not isinstance(current, list):
                    current = []
                    device["interfaces"] = current
                for interface in interfaces:
                    if interface != "quickApp" and interface not in current:
                        current.append(interface)
                    apply_interface(device, interface, "add")
        self.mark_db_dirty()
        if proxy_enabled:
            # the sim only shadows the HC3's device from here on
            self.api.state.mark_proxy(qa_id)
            self._schedule_proxy_connect(qa_id, name)
        return qa_id

    @staticmethod
    def _normalize_files(config: dict[str, Any]) -> list[dict[str, str]]:
        """--%%file:path,name entries -> ordered [{name, path}] (config["files"])."""
        raw = config.pop("file", None)
        entries: list[dict[str, str]] = []
        if raw is not None:
            if not isinstance(raw, list):
                raw = [raw]
            for spec in raw:
                path, _, name = str(spec).partition(",")
                path = path.strip()
                declared = name.strip()
                name = declared or (Path(path).name if path else "")
                if declared and not config.get("fqafiles"):
                    problem = file_name_error(declared)
                    if problem is not None:
                        raise ValueError(problem)
                    warning = file_name_warning(declared)
                    if warning is not None:
                        logger.warning("%s", warning)
                entries.append({"name": name, "path": path})
        config["files"] = entries
        return entries

    @staticmethod
    def _rsrc_source(config: dict[str, Any]) -> str | None:
        """The synthesized rsrc.lua for --%%rsrc declarations: defines
        fibaro.RSRC with the compiled child uiViews. Only the .fqa ships it;
        the running sim injects the same table into the QA env instead."""
        rsrc = config.get("rsrc")
        if not isinstance(rsrc, dict) or not rsrc:
            return None
        lines = [
            "-- generated by flua: --%%rsrc declarations",
            "fibaro.RSRC = fibaro.RSRC or {}",
        ]
        for name, ui_view in rsrc.items():
            lines.append(f"fibaro.RSRC.{name} = {lua_literal(ui_view)}")
        return "\n".join(lines) + "\n"

    @staticmethod
    def _read_source(path: str) -> str:
        try:
            return Path(path).read_text(encoding="utf-8")
        except OSError as exc:
            logger.warning("cannot read QA file %s: %s", path, exc)
            return ""

    def _build_files(
        self, path: str | None, code: str | None, config: dict[str, Any]
    ) -> list[dict[str, Any]]:
        """Full file list (main first): {name, path, isMain, type, source}."""
        if path is not None:
            files: list[dict[str, Any]] = [
                {
                    # HC3 has no file paths: the main file is named "main";
                    # the disk path stays internal (engine directory only)
                    "name": "main",
                    "path": str(path),
                    "isMain": True,
                    "type": "lua",
                    "source": self._read_source(str(path)),
                }
            ]
        else:
            files = [
                {
                    "name": "main",
                    "path": "",
                    "isMain": True,
                    "type": "lua",
                    "source": code or "",
                }
            ]
        rsrc_source = self._rsrc_source(config)
        if rsrc_source is not None:
            if any(entry.get("name") == "rsrc" for entry in config.get("files") or []):
                # the project declares its own rsrc.lua — it owns the name;
                # synthesizing a second file would double-define the table
                logger.warning(
                    "--%%rsrc declarations AND a --%%file named 'rsrc': the declared "
                    "file owns the name and ships as-is (the --%%rsrc resources "
                    "are not packaged — move them into the file or rename it)"
                )
            else:
                # before main: the HC3 loads files in order, and the QA's code
                # reads fibaro.RSRC in onInit — define it first
                files.insert(0, {
                    "name": "rsrc",
                    "path": "",
                    "isMain": False,
                    "type": "lua",
                    "source": rsrc_source,
                })
        for entry in config.get("files") or []:
            source = self._read_source(entry["path"]) if entry.get("path") else ""
            files.append(
                {
                    "name": entry["name"],
                    "path": entry.get("path") or "",
                    "isMain": False,
                    "type": "lua",
                    "source": source,
                }
            )
        return files

    # -- dynamic loading (loadQAfromFile / loadQAfromString) ----------------------

    def load_qa_file(
        self, path: str, directives: list[str] | None = None
    ) -> tuple[int | None, str | None]:
        """Install and run a QA from a file — callable from running QA code.

        Reads the file's ``--%%`` annotations like the CLI (they win over the
        engine config; global params stay local to the loaded QA — a test QA
        must not change the running engine's clock). ``directives`` (a list of
        directive strings, e.g. ``["var:friend=42"]``) adds extra ``--%%``
        lines as if appended to the QA's header: variables/properties merge
        per key, UI rows and files append, scalar directives override. The
        bootstrap is queued as a ``startQA`` message so the pump runs it with
        no Lua on the stack, and it boots eagerly so follow-up calls from the
        same callback already reach the new QA. Returns (qa_id, None) or
        (None, error).
        """
        path = str(Path(path))
        try:
            source = Path(path).read_text(encoding="utf-8")
            annotations = expand_includes(parse_annotations(source), Path(path).parent)
        except Exception as exc:  # missing file, bad encoding, bad include, ...
            return None, str(exc)
        if directives:
            if not isinstance(directives, (list, tuple)) or not all(
                isinstance(entry, str) for entry in directives
            ):
                return None, "directives must be a table of strings"
            annotations = merge_annotations(
                annotations,
                parse_annotations("\n".join("--%%" + entry for entry in directives)),
            )
        global_params, local_params = split_annotations(annotations)
        config = dict(self.config)
        config.update(global_params)
        config.update(local_params)
        try:
            qa_id = self._prepare_qa(path, None, config, path)
        except ValueError as exc:
            return None, str(exc)  # bad device type, proxy deploy failure, ...
        resolved = self._qas[qa_id]["config"]  # files normalized inside _prepare_qa
        self.enqueue_outbound(messages.start_qa_msg(qa_id, path, resolved, path))
        return qa_id, None

    def load_fqa_file(
        self, path: str, directives: list[str] | None = None
    ) -> tuple[int | None, str | None]:
        """Unpack a .fqa package to a temp dir and run its main file — the
        _FLUA.loadFQAfromFile convenience (the same pipeline `flua x.fqa`
        uses on the CLI). Returns (qa_id, None) or (None, error)."""
        path = str(Path(path))
        try:
            raw = Path(path).read_text(encoding="utf-8")
            body = json.loads(raw)
        except (OSError, ValueError) as exc:
            return None, f"cannot open {path}: {exc}"
        fqa = Api._parse_fqa_body(body)
        if fqa is None or not isinstance(fqa.get("files"), list):
            return None, f"cannot open {path}: not a .fqa package (no files list)"
        base = os.path.join(tempfile.gettempdir(), f"flua-qa-files-{os.getpid()}")
        os.makedirs(base, exist_ok=True)
        directory = tempfile.mkdtemp(prefix="fqa-", dir=base)
        main_path, err = LuaEngine.fqa_to_files(fqa, directory)
        if err is not None or main_path is None:
            with contextlib.suppress(OSError):
                shutil.rmtree(directory, ignore_errors=True)
            return None, f"cannot open {path}: {err or 'package has no main file'}"
        self.track_temp_dir(base)
        return self.load_qa_file(main_path, directives)

    def load_sim_device(
        self, name: str | None, directives: list[str] | None = None
    ) -> tuple[int | None, str | None]:
        """Load a bundled simulated device by its file name (no suffix):
        ``_FLUA.loadSimDevice("temperatureSensor")``. Resolves .lua first,
        then .fqa, inside the simdevices/ directory that ships in the wheel.
        ``directives`` (a table of directive strings, like loadQAfromFile's
        second argument) is applied as if appended to the device's --%%
        header — e.g. rename it or preset its properties:
        {"name:Hall temp", "property:value=21.5", "property:unit=C"}.
        Returns (qa_id, None) or (None, error)."""
        if (
            not isinstance(name, str)
            or not name
            or name in (".", "..")
            or "/" in name
            or "\\" in name
        ):
            return None, f"bad sim device name: {name!r}"
        if Path(name).name == name:
            for suffix in (".lua", ".fqa"):
                path = SIM_DEVICES_DIR / f"{name}{suffix}"
                if path.is_file():
                    return self.load_qa_file(str(path), directives)
        # a full device type (com.fibaro.FGMS001) resolves through the
        # base-type chain to the bundled template that implements it
        resolved = _simdevice_for_type(name)
        if resolved is not None:
            return self.load_sim_device(resolved, directives)
        available = sorted(
            p.stem for p in SIM_DEVICES_DIR.iterdir() if p.suffix in (".lua", ".fqa")
        )
        return None, f"unknown sim device {name!r} (bundled: {', '.join(available)})"

    def qa_temp_file(self, code: str) -> str:
        """Write inline QA code to a temp file (deleted once the QA loads)."""
        directory = tempfile.mkdtemp(prefix="flua-qa-")
        path = os.path.join(directory, "qa.lua")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(code)
        self._temp_qa_paths.add(path)
        return path

    def _cleanup_temp_qa(self, path: str) -> None:
        self._temp_qa_paths.discard(path)
        with contextlib.suppress(OSError):
            Path(path).unlink()
            Path(path).parent.rmdir()

    # -- quickApp files API (multi-file QAs + .fqa export) -----------------------

    def _on_hc3_auth_error(self, status: int, url: str) -> None:
        """The HC3 locks after 4 failed credential attempts — abort NOW and
        never retry (this fires from the synchronous remote dispatch)."""
        message = (
            f"HC3 authentication failed (HTTP {status} for {url}): "
            "check HC3_USER/HC3_PASSWORD in the environment — flua exits "
            "immediately, the HC3 locks itself after 4 wrong attempts."
        )
        logger.error(message)
        self._exit_code = 1
        self._running = False

    def _poll_once(
        self, query: dict[str, str], timeout: float
    ) -> "asyncio.Future[tuple[Any, int]]":
        """One blocking refreshStates request on a dedicated daemon thread.

        The default executor would be joined by asyncio.run at shutdown, so an
        abandoned long poll (Ctrl-C, engine stop) would delay exit by up to its
        full timeout. Daemon threads are never joined: the process always
        leaves at once, and a cancelled poll simply drops its result.
        """
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[tuple[Any, int]] = loop.create_future()

        def worker() -> None:
            # Hc3Remote.request never raises (transport errors -> (None, 0));
            # its 401/403 auth guard fires inside request, from this thread.
            result = self.hc3.request("GET", "/refreshStates", query, None, timeout)
            try:
                loop.call_soon_threadsafe(self._deliver_poll_result, fut, result)
            except RuntimeError:
                pass  # loop already closed — the process is exiting

        threading.Thread(target=worker, name="flua-hc3-poll", daemon=True).start()
        return fut

    @staticmethod
    def _deliver_poll_result(
        fut: "asyncio.Future[tuple[Any, int]]", result: tuple[Any, int]
    ) -> None:
        if not fut.done():  # cancelled/abandoned polls drop their result
            fut.set_result(result)

    async def _hc3_poll(self) -> None:
        """Long-poll the real HC3's refreshStates (online mode) and mirror
        incoming events into the local buffer + the Lua
        RefreshStateSubscribers. The HC3 returns immediately with events, or
        after ~30s idle — then we simply retry."""
        while self._running:
            try:
                query = {} if self._hc3_last is None else {"last": self._hc3_last}
                data, status = await self._poll_once(query, _HC3_POLL_TIMEOUT)
                if status in (401, 403):
                    # the auth guard has aborted the engine — stop polling
                    # immediately: every retry is another attempt against the
                    # HC3's 4-attempt lockout budget
                    break
                if status == 200 and isinstance(data, dict):
                    self._hc3_last = int(data.get("last") or self._hc3_last)
                    for entry in data.get("events") or []:
                        self._mirror_event(entry)
                    for entry in data.get("changes") or []:
                        self._mirror_change(entry)
            except Exception as exc:
                logger.debug("hc3 refreshStates poll failed: %s", exc)
                await asyncio.sleep(5)
            # keep the retry tight; the HC3 itself holds the long poll open
            await asyncio.sleep(1)

    def _handle_post_refresh_event(self, msg: dict[str, Any]) -> None:
        """_FLUA.postRefreshEvent(event): inject a fake refreshStates event
        (alarm, weather, device property change, ...) — it lands in the sim
        feed (api.get('/refreshStates')) and reaches every
        RefreshStateSubscriber, and DevicePropertyUpdatedEvents update the
        shadowed device like a mirrored real-HC3 event. Missing timestamps
        are filled from the virtual clock."""
        entry = msg.get("event")
        if not isinstance(entry, dict):
            logger.warning("postRefreshEvent: event must be a table, got %r", entry)
            return
        if entry.get("created") is None:
            created = int(self.clock.time)
            entry["created"] = created
            entry["createdMillis"] = created * 1000
        if entry.get("sourceType") is None:
            entry["sourceType"] = "system"
        self._mirror_event(entry)

    def _mirror_event(self, entry: dict[str, Any]) -> None:
        """Into the local buffer (merged api.get feed) + the pump-delivered
        subscriber message."""
        # Keep local shadows of registered devices (proxy-mode QAs) in sync:
        # the HC3 owns the device, so its events update the mirror too.
        if entry.get("type") == "DevicePropertyUpdatedEvent" and isinstance(
            entry.get("data"), dict
        ):
            data = entry["data"]
            try:
                device = self.api.state.devices.get(int(data.get("id")))
            except (TypeError, ValueError):
                device = None
            if device is not None and data.get("property"):
                properties = device.setdefault("properties", {})
                properties[str(data["property"])] = data.get("newValue")
        self.api.state.mirror_event(entry)
        # (subscriber delivery is the pump's feed sweep — no enqueue here)

    def _mirror_change(self, entry: dict[str, Any]) -> None:
        self.api.state.mirror_change(entry)

    # -- proxy mode (--%%mode:proxy) ---------------------------------------------

    def _schedule_proxy_connect(self, qa_id: int, name: str) -> None:
        """Arm the callback server and tell the HC3 proxy where the emulator
        listens. Runs on the event loop: the server must bind first so the
        CONNECT carries the real port (busy ports fall back)."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # no running loop (proxy needs online mode, so never here)
        task = loop.create_task(self._connect_proxy(qa_id, name))
        self._proxy_tasks.add(task)
        task.add_done_callback(self._proxy_tasks.discard)

    async def _ensure_proxy_server(self) -> ApiServer:
        """The HTTP server the HC3 proxy calls back into (0.0.0.0 so the
        controller can reach it). One per engine, port from FLUA_PROXY_PORT
        (default 8080); busy ports fall back like the --ui server."""
        if self._proxy_server is None:
            try:
                port = int(self.env.get("FLUA_PROXY_PORT") or PROXY_PORT_DEFAULT)
            except ValueError:
                port = PROXY_PORT_DEFAULT
            self._proxy_server = ApiServer(self.api, host="0.0.0.0", port=port)
            await self._proxy_server.start()
        return self._proxy_server

    async def _connect_proxy(self, qa_id: int, name: str) -> None:
        """CONNECT the proxy to the emulator (async: bind first, then post)."""
        try:
            server = await self._ensure_proxy_server()
        except (OSError, RuntimeError) as exc:
            logger.warning("cannot start the proxy callback server: %s", exc)
            return
        ip = local_ip()
        port = server.port
        loop = asyncio.get_running_loop()
        # snapshot the ping timestamp BEFORE the CONNECT post: the HC3's
        # CONNECT handler fires its round-trip ping while the CONNECT
        # response is still in flight, so the ping can reach the emulator
        # before _proxy_connect_done arms the check — comparing against a
        # timestamp taken AT arm time would false-positive
        before = self.api.state.proxy_pings.get(qa_id, 0.0)

        def worker() -> None:
            # blocking urllib on a daemon thread: a hung HC3 must never delay
            # Ctrl-C or exit (same policy as the refreshStates poller)
            _data, status = connect_proxy(self, qa_id, ip, port)
            try:
                loop.call_soon_threadsafe(
                    self._proxy_connect_done, qa_id, name, ip, port, status, before
                )
            except RuntimeError:
                pass  # loop closed — the process is exiting

        threading.Thread(target=worker, name="flua-proxy-connect", daemon=True).start()

    def _proxy_connect_done(
        self, qa_id: int, name: str, ip: str, port: int, status: int, before: float
    ) -> None:
        if status in (200, 202):
            self.post_log(
                "info",
                f"flua: proxy connected — {name}_Proxy ({qa_id}) sends "
                f"actions and UI events to http://{ip}:{port}",
            )
            self._arm_proxy_ping_check(qa_id, name, ip, port, before)
        else:
            logger.warning(
                "proxy CONNECT failed (HTTP %s): the HC3 proxy cannot reach the emulator",
                status,
            )

    def _arm_proxy_ping_check(
        self, qa_id: int, name: str, ip: str, port: int, before: float
    ) -> None:
        """The proxy's CONNECT round-trip: after a short grace, warn when the
        HC3's callback probe never reached the emulator (the usual culprit is
        a firewall on the machine running flua — the HC3->PC direction only
        gets exercised lazily on the first UI/action event, so the ping
        surfaces the failure up front)."""

        async def check() -> None:
            grace = getattr(self, "proxy_ping_grace", 12.0)
            await asyncio.sleep(grace)
            # generous grace: the HC3's CONNECT ping can lag several seconds
            # behind the deploy (it travels controller -> PC over the LAN),
            # so a short window fires the firewall warning before the ping
            # arrives. A real block never arrives, so a late warning is fine.
            pinged = self.api.state.proxy_pings.get(qa_id, 0.0)
            if pinged == before:
                self.post_log(
                    "warning",
                    f"flua: {name}_Proxy deployed but its callback to "
                    f"http://{ip}:{port} did not arrive — check the firewall",
                )

        task = asyncio.create_task(check(), name="flua-proxy-ping-check")
        self._proxy_tasks.add(task)
        task.add_done_callback(self._proxy_tasks.discard)

    def restart_qa(self, qa_id: int) -> None:
        """Re-run a QA's code (after a file change). Timers are cancelled,
        sources re-read from disk, and the new code boots via the pump.
        Device entry and variables persist — like an HC3 restart."""
        info = self._qas.get(int(qa_id))
        if info is None:
            raise ValueError(f"unknown QA {qa_id}")
        info["files"] = self._build_files(info["path"], info["code"], info["config"])
        info["exited"] = None  # revive: the new code's timers must not be refused
        self._timers.cancel_qa(int(qa_id))
        self.clear_user_routes(int(qa_id))  # onInit re-registers on boot
        self.server_host.close_qa(int(qa_id))  # old code's mock servers die too
        self.enqueue_outbound(
            messages.restart_qa_msg(
                int(qa_id),
                info["path"] or "",
                info["config"],
                info["path"] or "",
                info["files"],
            )
        )
        self._system_event("qa_restart", qa_id, "")

    def qa_owns_file(self, path: str) -> bool:
        """True when the file lives in an engine-owned directory (imported
        QAs, .fqa unpack dirs) — its bytes belong to flua, so rewriting
        main is the HC3 semantics. A CLI project's real source file
        returns False (the PUT-main guard)."""
        real = os.path.realpath(str(path))
        for base in self._qa_file_dirs:
            prefix = os.path.realpath(base)
            if real == prefix or real.startswith(prefix + os.sep):
                return True
        return False

    def qa_file_entries(self, qa_id: int) -> list[dict[str, Any]] | None:
        """The QA's CURRENT file entries ({name, path, isMain}) — the
        authoritative set for a restart, fresher than any queued
        restartQA message (a DELETE mid-update lands between enqueue and
        processing; issue #7). Distinct from qa_file_list, the
        metadata-only view the REST GET /files route serves."""
        info = self._qas.get(int(qa_id))
        if info is None:
            return None
        return [
            {"name": f["name"], "path": f["path"], "isMain": bool(f.get("isMain"))}
            for f in info.get("files") or []
        ]

    def _qa_file_dir(self, qa_id: int) -> str:
        base = os.path.join(tempfile.gettempdir(), f"flua-qa-files-{os.getpid()}")
        directory = os.path.join(base, str(qa_id))
        os.makedirs(directory, exist_ok=True)
        self._qa_file_dirs.add(base)
        return directory

    def track_temp_dir(self, directory: str) -> None:
        """Register a directory for removal at stop — the CLI's .fqa script
        imports unpack into one and the engine owns its cleanup."""
        self._qa_file_dirs.add(directory)

    @staticmethod
    def _safe_file_name(name: str) -> str:
        safe = os.path.basename(str(name)).strip()
        if not safe or safe in (".", ".."):
            raise ValueError(f"bad file name: {name!r}")
        return safe

    def qa_file_list(self, qa_id: int) -> list[dict[str, Any]] | None:
        """Public (metadata-only) view of a QA's files, main first."""
        info = self._qas.get(int(qa_id))
        if info is None:
            return None
        return [
            {"name": f["name"], "type": f["type"], "isMain": f["isMain"], "isOpen": False}
            for f in info["files"]
        ]

    def qa_file_get(self, qa_id: int, name: str) -> dict[str, Any] | None:
        info = self._qas.get(int(qa_id))
        if info is None:
            return None
        entry = next((f for f in info["files"] if f["name"] == name), None)
        if entry is None:
            return None
        return {
            "name": entry["name"],
            "type": entry["type"],
            "isMain": entry["isMain"],
            "isOpen": False,
            "content": entry["source"],
        }

    def qa_file_put(self, qa_id: int, name: str, content: str) -> dict[str, Any] | None:
        """Create/update a QA file (on disk in a temp dir) and restart the QA."""
        info = self._qas.get(int(qa_id))
        if info is None:
            return None
        safe = self._safe_file_name(name)
        entry = next((f for f in info["files"] if f["name"] == safe), None)
        if entry is None:
            path = os.path.join(self._qa_file_dir(int(qa_id)), safe)
            entry = {"name": safe, "path": path, "isMain": False, "type": "lua", "source": ""}
            info["files"].append(entry)
            info["config"]["files"] = info["config"].get("files") or []
            info["config"]["files"].append({"name": safe, "path": path})
        with open(entry["path"], "w", encoding="utf-8") as handle:
            handle.write(content)
        entry["source"] = content
        self.restart_qa(int(qa_id))
        return self.qa_file_get(int(qa_id), safe)

    def qa_file_delete(self, qa_id: int, name: str) -> bool:
        info = self._qas.get(int(qa_id))
        if info is None:
            return False
        entry = next((f for f in info["files"] if f["name"] == name), None)
        if entry is None or entry["isMain"]:
            return False
        info["files"].remove(entry)
        info["config"]["files"] = [
            f for f in info["config"].get("files") or [] if f["name"] != name
        ]
        with contextlib.suppress(OSError):
            Path(entry["path"]).unlink()
        self.restart_qa(int(qa_id))
        return True

    def qa_file_post(
        self, qa_id: int, name: str, file_type: str = "lua", content: str = ""
    ) -> dict[str, Any] | None:
        """POST /quickApp/{id}/files: create a file (empty by default), restart."""
        return self.qa_file_put(qa_id, name, content or "")

    def qa_files_put(
        self, qa_id: int, details: list[dict[str, Any]]
    ) -> list[dict[str, Any]] | None:
        """PUT /quickApp/{id}/files: update several files, restart once."""
        info = self._qas.get(int(qa_id))
        if info is None:
            return None
        for entry in details:
            if isinstance(entry, dict) and entry.get("name") and entry.get("content") is not None:
                self.qa_file_put(qa_id, str(entry["name"]), str(entry["content"]))
        return self.qa_file_list(int(qa_id))

    def qa_available_types(self) -> list[dict[str, str]]:
        """GET /quickApp/availableTypes: the device catalog as {type, label}."""
        return [{"type": t, "label": t} for t in catalog_types()]

    def create_qa(self, request: dict[str, Any]) -> dict[str, Any] | None:
        """POST /quickApp: create a QuickApp device (empty main) with the
        request's initial properties/interfaces/view/roomId."""
        if not isinstance(request, dict) or not request.get("name"):
            return None
        base = os.path.join(tempfile.gettempdir(), f"flua-qa-files-{os.getpid()}")
        os.makedirs(base, exist_ok=True)
        self._qa_file_dirs.add(base)
        directory = tempfile.mkdtemp(prefix="create-", dir=base)
        header = [f"--%%name:{request['name']}"]
        if request.get("type"):
            header.append(f"--%%type:{request['type']}")
        main_path = os.path.join(directory, "main.lua")
        with open(main_path, "w", encoding="utf-8") as handle:
            handle.write("\n".join(header) + "\n")
        qa_id, err = self.load_qa_file(main_path)
        if err is not None or qa_id is None:
            return None
        device = self.api.state.devices[qa_id]
        initial = request.get("initialProperties")
        if isinstance(initial, dict):
            device.setdefault("properties", {}).update(dict(initial))
        for interface in request.get("initialInterfaces") or []:
            if interface != "quickApp" and interface not in device.get("interfaces", []):
                device["interfaces"].append(interface)
        if request.get("roomId") is not None:
            device["roomID"] = int(request["roomId"])
        if isinstance(request.get("initialView"), dict):
            device["view"] = dict(request["initialView"])
        return public(device)

    def qa_export(self, qa_id: int) -> dict[str, Any] | None:
        """Export a QA as .fqa JSON — the real HC3 package shape:
        {name, type (device type), apiVersion, initialProperties, files}.

        Only whitelisted properties travel: the system fills dynamic
        properties at device creation and a real HC3 rejects packages that
        carry them (the set verified against real HC3s)."""
        info = self._qas.get(int(qa_id))
        if info is None:
            return None
        device = self.api.state.devices.get(int(qa_id)) or {}
        # the export whitelist compares against the schema's DECLARED
        # defaults (authoritative), not the demoted capture
        specs = property_specs_for(device.get("type"), device.get("interfaces"))
        properties: dict[str, Any] = {}
        for key, value in (device.get("properties") or {}).items():
            if key not in _EXPORT_PROPERTIES:
                continue
            if key in IDENTITY_PROPERTIES:
                # identity properties travel only when declared: empty
                # values and the type skeleton's defaults stay out, so a
                # project that never declared them cannot clobber a
                # device's live values when updateQA syncs the package
                if value in (None, ""):
                    continue
                default = (specs.get(key) or {}).get("default")
                if default is not None and default == value:
                    continue
            properties[key] = value
        # private (__-prefixed) UI callbacks never travel
        callbacks = [
            c
            for c in (properties.get("uiCallbacks") or [])
            if not str(c.get("name", "")).startswith("__")
        ]
        properties["uiCallbacks"] = callbacks
        if properties.get("useUiView") is False:
            # the HC3's own legacy export carries only viewLayout + uiCallbacks
            # (no uiView, no useUiView). Match the standard legacy shape.
            properties.pop("uiView", None)
            properties.pop("useUiView", None)
        # initialProperties.apiVersion marks the package as current-format for
        # the HC3's JSON create (POST /quickApp): WITHOUT it the controller
        # treats the package as legacy and re-derives uiCallbacks with
        # generated default names (ui<b2>OnReleased), dropping custom
        # handlers — the mangled-buttons saga, live-verified 5.221.22.
        # WITH it the create preserves the package verbatim (plua has always
        # shipped this field; that is why its uploads survived).
        properties["apiVersion"] = "1.3"
        # the package's properties are final: a false typeTemplateInitialized
        # makes the HC3's import re-run its type-template initialization, which
        # re-derives uiCallbacks from the UI with generated default names
        # (ui<b2>OnReleased) and drops the custom handlers (live-verified
        # 5.22x). The HC3's own exports carry true.
        properties["typeTemplateInitialized"] = True
        # empties stay out, like the HC3's own exports
        if properties.get("userDescription") == "":
            properties.pop("userDescription", None)
        # the HC3 expects these five fields as JSON arrays, never objects
        for key in ("quickAppVariables", "uiView", "supportedDeviceRoles"):
            if key not in properties:
                continue  # filtered out by the whitelist (e.g. supportedDeviceRoles)
            value = properties.get(key)
            properties[key] = (
                list(value.values())
                if isinstance(value, dict)
                else (value if isinstance(value, list) else [])
            )
        interfaces = [i for i in (device.get("interfaces") or []) if i != "quickApp"]
        fqa = {
            "name": info["name"],
            "type": device.get("type") or "com.fibaro.binarySwitch",
            "apiVersion": "1.3",
            "initialProperties": properties,
            "files": [
                {
                    "name": f["name"],
                    "isMain": f["isMain"],
                    "isOpen": False,
                    # downloaded projects carry a generated unpack envelope
                    # (--%%flua-envelope marker): it is LOCAL run-config —
                    # strip it so the controller's files stay byte-stable
                    # across download->edit->upload cycles. Hand-written
                    # files have no marker and pass through verbatim.
                    "content": LuaEngine._strip_envelope(f["source"], bool(f["isMain"])),
                }
                for f in info["files"]
            ],
        }
        if interfaces:
            fqa["initialInterfaces"] = interfaces
        return self._arrayify_fqa(fqa)

    @staticmethod
    def _arrayify_fqa(fqa: dict[str, Any]) -> dict[str, Any]:
        """The HC3's import rejects empty JSON objects where its schema declares
        arrays (empty Lua tables serialize ambiguously). Fix the known array
        paths — the template's sections.items is the one that bit: the catalog
        captured it as {}."""
        properties = fqa.get("initialProperties")
        if not isinstance(properties, dict):
            return fqa
        layout = properties.get("viewLayout")
        if isinstance(layout, dict):
            sections = ((layout.get("$jason") or {}).get("body") or {}).get("sections")
            if isinstance(sections, dict):
                items = sections.get("items")
                if isinstance(items, dict):
                    sections["items"] = list(items.values()) if items else []
                elif not isinstance(items, list):
                    sections["items"] = []
        return fqa

    def import_qa(self, fqa: dict[str, Any]) -> tuple[int | None, str | None]:
        """Install and run a QA from a .fqa package.

        The package is unpacked to Lua files in a temp dir and the generated
        main file carries --%% directives (name + --%%file entries), so the
        standard pipeline — annotation parsing, file normalization, startQA —
        loads it like any other QA. Returns (qa_id, None) or (None, error)."""
        files = fqa.get("files")
        if not isinstance(files, list) or not files:
            return None, "fqa package has no files"
        main = next((f for f in files if f.get("isMain") or f.get("name") == "main"), None)
        if main is None:
            return None, "fqa package has no main file"
        base = os.path.join(tempfile.gettempdir(), f"flua-qa-files-{os.getpid()}")
        os.makedirs(base, exist_ok=True)
        self._qa_file_dirs.add(base)
        directory = tempfile.mkdtemp(prefix="import-", dir=base)
        main_path, err = self.fqa_to_files(fqa, directory)
        if err is not None:
            return None, err
        qa_id, err = self.load_qa_file(main_path)
        if err is not None:
            return qa_id, err
        device = self.api.state.devices.get(qa_id) if qa_id is not None else None
        if device is not None:
            initial = fqa.get("initialProperties")
            if isinstance(initial, dict):
                device.setdefault("properties", {}).update(dict(initial))
            for interface in fqa.get("initialInterfaces") or []:
                if interface != "quickApp" and interface not in device.get("interfaces", []):
                    device["interfaces"].append(interface)
        return qa_id, None

    @staticmethod
    def _lua_scalar(value: Any) -> str:
        if isinstance(value, bool):
            return "true" if value else "false"
        if value is None:
            return "nil"
        return str(value)

    @staticmethod
    def fqa_to_files(
        fqa: dict[str, Any],
        directory: str,
        device_id: int | None = None,
    ) -> tuple[str | None, str | None]:
        """Unpack a .fqa package into ``directory``.

        The main file keeps the controller's own --%% header when it has one
        (the QA was developed with flua), patched only where the header can
        drift from the device state: the UI rows (the HC3 editor's changes
        live in initialProperties, not in the file), the --%%file map (the
        unpacked disk names), and the deviceId/qaFile pins. A file without a
        header (created in the HC3 web editor) gets a generated one. Extras
        keep their assigned names and, with ``device_id``, the uploadFile
        metadata lines.
        """
        files = fqa.get("files")
        if not isinstance(files, list) or not files:
            return None, "fqa package has no files"
        main = next((f for f in files if f.get("isMain") or f.get("name") == "main"), None)
        if main is None:
            return None, "fqa package has no main file"
        identity = [f"--%%name:{fqa.get('name') or 'QuickApp'}"]
        device_type = fqa.get("type")
        if device_type and device_type != "QuickApp":  # legacy marker: no type
            identity.append(f"--%%type:{device_type}")
        initial = fqa.get("initialProperties")
        property_lines: list[str] = []
        var_lines: list[str] = []
        ui_rows: list[str] = []
        if isinstance(initial, dict):
            for key, value in initial.items():
                if isinstance(value, (str, int, float, bool)) or value is None:
                    property_lines.append(f"--%%property:{key}={LuaEngine._lua_scalar(value)}")
            variables = initial.get("quickAppVariables")
            if isinstance(variables, list):
                for var in variables:
                    if isinstance(var, dict) and var.get("name"):
                        var_lines.append(f"--%%var:{var['name']}={lua_literal(var.get('value'))}")
            if initial.get("useUiView") is False:
                ui_rows.append("--%%useUiView:false")
            for row in ui_to_u_rows(
                ui_view=initial.get("uiView"),
                view_layout=initial.get("viewLayout"),
                ui_callbacks=initial.get("uiCallbacks"),
            ):
                ui_rows.append(f"--%%u:{row}")
        prefix = sanitize_filename(str(fqa.get("name") or "QuickApp"))
        file_entries: list[str] = []
        for entry in files:
            if entry is main:
                continue
            try:
                name = LuaEngine._safe_file_name(str(entry.get("name") or ""))
            except ValueError as exc:
                return None, str(exc)
            if device_id is not None:
                disk_name = f"{prefix}_{name}_{device_id}.lua"
            else:
                disk_name = f"{prefix}_{name}.lua"
            path = os.path.join(directory, disk_name)
            content = str(entry.get("content") or "")
            if device_id is not None:
                # downloaded-file metadata: --tool uploadFile reads it to push
                # this file back to its QA on the HC3 (comments there). The
                # envelope marker lets qa_export strip this block back off
                # (round trips stay byte-stable on the controller)
                content = (
                    f"--%%flua-envelope:true\n"
                    f"--%%{DEVICE_ID_DIRECTIVE}:{device_id}\n"
                    f"--%%{QA_FILE_DIRECTIVE}:{name}\n" + content
                )
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(content)
            file_entries.append(f"--%%file:{disk_name},{name}")
        pins: list[str] = []
        if device_id is not None:
            pins = [
                f"--%%{DEVICE_ID_DIRECTIVE}:{device_id}",
                f"--%%{QA_FILE_DIRECTIVE}:main",
            ]
        content = str(main.get("content") or "")
        leading, body = LuaEngine._split_leading_header(content)
        directives = [line for line in leading if line.strip().startswith("--%%")]
        # the drift-prone directives always come from the unpacked reality,
        # never from a possibly-stale file header
        drop = (
            "--%%mode:",
            "--%%offline:",  # legacy mode alias: a download must be mode-agnostic
            "--%%proxy:",
            "--%%u:",
            "--%%useUiView:",
            "--%%file:",
            "--%%rsrc:",  # synthesized into <name>_rsrc.lua on export — the
            # compiled file is the single source of truth on unpack
            f"--%%{DEVICE_ID_DIRECTIVE}:",
            f"--%%{QA_FILE_DIRECTIVE}:",
            "--%%flua-envelope:",
            "--%%fqafiles:",
        )
        if directives:
            kept = [line for line in directives if not line.strip().startswith(drop)]
            final = kept + ui_rows + file_entries + pins + ["--%%fqafiles:true"]
        else:
            final = [
                "--%%flua-envelope:true"
            ] + identity + property_lines + var_lines + ui_rows + file_entries + pins + [
                "--%%fqafiles:true"
            ]
        if device_id is not None:
            main_name = f"{prefix}_main_{device_id}.lua"
        else:
            main_name = f"{prefix}_main.lua"
        main_path = os.path.join(directory, main_name)
        main_text = "\n".join(final) + "\n-- --------------- EOH ---------------\n" + body
        with open(main_path, "w", encoding="utf-8") as handle:
            handle.write(main_text)
        return main_path, None

    @staticmethod
    def _split_leading_header(content: str) -> tuple[list[str], str]:
        """Split a QA file into (leading --%%/EOH/blank lines, the rest).
        The leading block is the header; the rest is the code, byte-verbatim
        from its first line (trailing newline preserved)."""
        lines = content.splitlines()
        i = 0
        while i < len(lines):
            stripped = lines[i].strip()
            if stripped.startswith("--%%") or _is_eoh(stripped) or not stripped:
                i += 1
            else:
                break
        body = "\n".join(lines[i:])
        if body and content.endswith("\n") and not body.endswith("\n"):
            body += "\n"
        return lines[:i], body

    @staticmethod
    def _strip_envelope(source: str, is_main: bool) -> str:
        """Remove a generated unpack envelope (marker --%%flua-envelope:true
        in the leading comment block). For the main, everything through the
        first EOH divider + following blank lines; for extras, the leading
        marker/deviceId/qaFile metadata lines. Files without the marker are
        hand-written and pass through byte-verbatim."""
        lines = source.splitlines()
        # the marker must sit in the LEADING comment block (before code)
        leading: list[str] = []
        for line in lines:
            stripped = line.strip()
            if stripped.startswith("--"):
                leading.append(stripped)
                continue
            break
        if "--%%flua-envelope:true" not in leading:
            return source
        if is_main:
            start = 0
            for i, line in enumerate(lines):
                if _is_eoh(line.strip()):
                    start = i + 1
                    break
            while start < len(lines) and not lines[start].strip():
                start += 1
            result = "\n".join(lines[start:])
        else:
            start = 0
            while start < len(lines):
                stripped = lines[start].strip()
                if (
                    stripped.startswith("--%%flua-envelope:")
                    or stripped.startswith(f"--%%{DEVICE_ID_DIRECTIVE}:")
                    or stripped.startswith(f"--%%{QA_FILE_DIRECTIVE}:")
                ):
                    start += 1
                    continue
                break
            result = "\n".join(lines[start:])
        # byte-verbatim: a trailing newline in the controller file survives
        if result and source.endswith("\n"):
            result += "\n"
        return result

    # -- QA directory -----------------------------------------------------------

    def qa_ids(self) -> list[int]:
        """Ids of all QAs started, in start order."""
        return list(self._qas)

    def qa_info(self, qa_id: int) -> dict[str, Any] | None:
        """Directory entry for a QA: name, path/code, loaded flag."""
        return self._qas.get(qa_id)

    def qa_instance(self, qa_id: int) -> Any:
        """The QA's QuickApp instance (a lupa table proxy), or None."""
        return self._lua.globals()["_FLUA"]["qa"](qa_id)

    def qa_timer_count(self, qa_id: int) -> int:
        """Active timers attributed to a QA (engine-side, single source of truth)."""
        return self._timers.qa_timer_count(qa_id)

    # -- lifecycle --------------------------------------------------------------

    def limit_run(self, virtual_seconds: float) -> None:
        """Cap simulated time (fixed ``--run-for -N``, ``--%%maxhours``):
        timers whose deadline lies beyond this many virtual seconds never
        fire, so instant mode stops exactly at the limit instead of racing
        past it between CLI polls."""
        self.clock.rebase()  # startup wall time must not become virtual time
        self._timers.set_horizon(self.clock.time + virtual_seconds)

    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        if self._running:
            return
        self._running = True
        self._system_event("run_start", None, "")
        self._pump_task = asyncio.create_task(self._pump(), name="flua-pump")
        # Layer-2 selection: instantiate the bundled sim device for each
        # selected house device, pinned to its id (the pinned QA takes over
        # the seeded entry, keeping the device's name). Enqueued before any
        # caller-loaded QA, so the house is alive when user code boots.
        if self._emulate_devices:
            self._auto_emulating = True
            try:
                for device_id in self._emulate_devices:
                    dev = self.api.state.devices.get(device_id)
                    if dev is None:
                        logger.warning(
                            "emulate: device %d is not in the seed — skipped", device_id
                        )
                        continue
                    sim_name = _simdevice_for_type(str(dev.get("type") or ""))
                    if sim_name is None:
                        logger.warning(
                            "emulate: device %d (%s) has no bundled sim device — "
                            "staying inert",
                            device_id,
                            dev.get("type"),
                        )
                        continue
                    qa_id, err = self.load_sim_device(
                        sim_name,
                        [f"deviceId:{device_id}", "name:" + str(dev.get("name") or "")],
                    )
                    if qa_id is None:
                        logger.warning("emulate: device %d failed to load: %s", device_id, err)
            finally:
                self._auto_emulating = False
        if self.hc3 is not None:
            # the FluaHelper bridge only matters against a real controller
            await self.helper.start()
            # online mode: mirror the real HC3's refreshStates feed
            self._hc3_last: int | None = None
            self._poller_task = asyncio.create_task(self._hc3_poll(), name="flua-hc3-poll")

    async def stop(self) -> None:
        if self._running:
            self._system_event("run_stop", None, "")
        self._running = False
        self._timers.stop()
        await self.helper.stop()
        self.sync_sockets.close_all()
        self.server_host.close_all()
        if self._logfile is not None:
            try:
                self._logfile.close()
            except OSError:
                pass
            self._logfile = None
        if self._syslog is not None:
            try:
                self._syslog.close()
            except OSError:
                pass
            self._syslog = None
        if self._pump_task is not None:
            self._pump_task.cancel()
            try:
                await self._pump_task
            except asyncio.CancelledError:
                pass
            self._pump_task = None
        if self.hc3 is not None and self._poller_task is not None:
            self._poller_task.cancel()
            self._poller_task = None
        for task in list(self._proxy_tasks):
            task.cancel()
        self._proxy_tasks.clear()
        if self._proxy_server is not None:
            await self._proxy_server.stop()
            self._proxy_server = None
        for path in list(self._temp_qa_paths):
            self._cleanup_temp_qa(path)
        for task in list(self._http_tasks):
            task.cancel()
        self.qa_websockets.close_all()
        self.qa_mqtt.close_all()
        for base in list(self._qa_file_dirs):
            with contextlib.suppress(OSError):
                shutil.rmtree(base, ignore_errors=True)
        self._qa_file_dirs.clear()
        self._flush_db()  # last chance to persist --%%db:+ state

    def is_running(self) -> bool:
        return self._running

    @property
    def exit_code(self) -> int:
        """Exit code requested by Lua via the ``exit`` message (0 = none yet).
        Under --strict-tests a recorded callback failure turns a clean exit
        into 1 — sticky: a later successful callback or exit(0) cannot
        clear it."""
        if self._strict_tests and self._callback_failures and self._exit_code == 0:
            return 1
        return self._exit_code

    def record_callback_failure(self, qa: int | None, kind: str, message: str) -> None:
        """Record one unhandled Lua callback error (called from the runtime's
        dispatch boundaries — timer coroutines, UI events, net callbacks).
        The record is sticky: nothing clears it. Bounded at 100 entries;
        later failures are dropped with a ``truncated`` marker."""
        if len(self._callback_failures) >= 100:
            self._callback_failures_truncated = True
            return
        self._callback_failures.append(
            {
                "kind": "callback_error",
                "callbackKind": str(kind or "callback"),
                "qa": qa,
                "error": str(message)[:500],
            }
        )

    @property
    def callback_failures(self) -> list[dict[str, Any]]:
        """The recorded unhandled callback errors (see
        :meth:`record_callback_failure`)."""
        failures = list(self._callback_failures)
        if self._callback_failures_truncated:
            failures.append({"kind": "callback_error", "callbackKind": "...", "truncated": True})
        return failures

    def register_user_route(
        self, qa: int, method: str, pattern: str, override: bool = False
    ) -> int:
        """Register a QA endpoint handler (api.registerEndpoint): returns the
        route id the Lua side binds the handler function to. ``override``
        routes win over BUILT-IN routes (prototype a panel's logic in Lua;
        promote to a Python built-in once the contract is understood)."""
        from .api import compile_pattern

        regex, params = compile_pattern(pattern)
        self._user_route_seq += 1
        route_id = self._user_route_seq
        self._user_routes.setdefault(int(qa), {})[route_id] = (
            method.upper(),
            regex,
            params,
            bool(override),
        )
        return route_id

    def clear_user_routes(self, qa: int) -> None:
        """Routes die with the QA: exit/restart clears them (restart re-runs
        onInit, which re-registers). Callers suspended on a dying owner
        complete with 500 instead of hanging."""
        self._user_routes.pop(int(qa), None)
        self._pending_user_api.pop(int(qa), None)
        for caller, owner in list(self._pending_user_api.items()):
            if owner == int(qa):
                self._pending_user_api.pop(caller, None)
                self._api_calls_inflight -= 1
                self.enqueue_outbound(messages.api_result(caller, None, 500))

    def user_route_match(self, qa: int, method: str, url: str) -> bool:
        """The api.* pre-check: would this call resolve to a registered
        endpoint (offline sim)? Override routes win over built-ins, built-ins
        win over normal routes; a QA's OWN routes are consulted first, then
        every other QA's in registration order (a deployed mock-panel QA
        answers other QAs' calls). A caller suspended in a handler, or an
        owner with a handler in flight, matches nothing — no recursion."""
        caller = int(qa)
        if caller in self._pending_user_api or caller in self._pending_user_api.values():
            return False
        from .api import parse_url, route_match

        segments, _query = parse_url(url)
        path = "/" + "/".join(segments)
        if self._match_user_route(caller, method, path, override_only=True) is not None:
            return True  # an override route owns this URL
        if route_match(method, path):
            return False  # a built-in owns this URL
        return self._match_user_route(caller, method, path) is not None

    def _match_user_route(
        self, caller: int, method: str, path: str, override_only: bool = False
    ) -> tuple[int, int, dict[str, str]] | None:
        """First registered-route match: the caller's own routes first, then
        every other QA's in route-id order. Returns (owner, route_id, params)."""
        qas = [int(caller)] + [q for q in self._user_routes if q != int(caller)]
        for owner in qas:
            for route_id, (r_method, regex, params, override) in self._user_routes.get(
                owner, {}
            ).items():
                if override_only and not override:
                    continue
                if r_method != method.upper():
                    continue
                match = regex.match(path)
                if match:
                    return (
                        owner,
                        route_id,
                        {name: match.group(index) for name, index in params.items()},
                    )
        return None

    def _handle_user_api_result(self, msg: dict[str, Any]) -> None:
        """The registered handler's answer: resume the suspended CALLER with
        (data, status) — an error marker becomes a 500."""
        caller = int(msg.get("qa") or 0)
        self._pending_user_api.pop(caller, None)
        self._api_calls_inflight -= 1
        status = int(msg.get("status") or (500 if msg.get("error") else 200))
        self.enqueue_outbound(messages.api_result(caller, msg.get("data"), status))

    @property
    def strict_tests(self) -> bool:
        return self._strict_tests

    def failed_qas(self) -> list[tuple[int, str, int]]:
        """QAs that exited nonzero, as (id, name, code) — the CLI prints
        these as a final verdict so agents can attribute the exit code."""
        out: list[tuple[int, str, int]] = []
        for qa_id, info in self._qas.items():
            code = info.get("exited")
            if code:
                out.append((int(qa_id), str(info.get("name", "")), int(code)))
        return sorted(out)

    def has_pending_work(self) -> bool:
        """True while timers, message queues, in-flight worker tasks, or a
        keep-alive exist (``_FLUA.keepAlive()`` at runtime or the
        --%%keep-alive:true directive / proxy mode — any mode). Timers whose
        callback is tagged ``_FLUA.background`` (housekeeping loops like
        EventRunner's midnight scheduler) fire while the run lives but never
        keep it alive."""
        return (
            self._timers.active_count() - self._timers.background_count() > 0
            or self._keep_alive_active()
            or bool(self._inbound)
            or not self._outbound.empty()
            or bool(self._http_tasks)
            or self._api_calls_inflight > 0
            or self.qa_websockets.active_count() > 0
            or self.qa_mqtt.active_count() > 0
        )

    # -- pump --------------------------------------------------------------------

    async def _pump(self) -> None:
        while self._running:
            self.clock.tick(time.monotonic())
            if self.clock.deadline_ordered:
                # step/instant mode: process the previous callback's messages
                # (its timer re-scheduling) BEFORE the next deadline jump — a
                # setTimeout posted by the fired callback must be scheduled
                # while the clock still reads the deadline that just fired,
                # or the next fire_due would jump the clock first and the
                # new deadline would be computed against the WRONG time
                await self._drain_inbound()
            self._timers.fire_due()
            await self._drain_inbound()
            # every feed event reaches RefreshStateSubscribers — one sweep
            # covers route-recorded (actions, alarm events, custom events),
            # QA-recorded, mirrored and replay events; the scattered
            # per-site enqueues are gone
            events = self.api.state.events
            if self._feed_idx < len(events):
                for _seq, entry in events[self._feed_idx:]:
                    self.enqueue_outbound(messages.refresh_state_event(entry))
                self._feed_idx = len(events)
            if self._replay_delivered and self._replay_pending:
                pending, self._replay_pending = self._replay_pending, []
                for event in pending:
                    self._apply_replay_event(event)
            # Poll the outbound queue without a cancellable get(): on
            # Python <= 3.12, ``asyncio.wait_for(queue.get(), timeout)``
            # could cancel the getter at the very moment an item arrived —
            # the item was consumed but the TimeoutError discarded it, and
            # the message (a timer, a restart, an api result) vanished. That
            # raced the graceful-exit check into ending runs early on
            # loaded machines (the CI failures on 3.11/3.12). get_nowait()
            # can never lose an item.
            try:
                batch = [self._outbound.get_nowait()]
            except asyncio.QueueEmpty:
                self._flush_db()  # idle: persist any --%%db:+ changes
                await asyncio.sleep(self._idle_poll_delay())
                continue
            while not self._outbound.empty():
                batch.append(self._outbound.get_nowait())
            self._deliver_to_lua(batch)
            self._replay_delivered = True
            if self.clock.deadline_ordered:
                # the delivered callback may have posted messages (its own
                # re-scheduling): process them BEFORE yielding, so the
                # pending-work check sees the SCHEDULED background timer,
                # not a transient inbound message that would keep the run
                # alive forever
                await self._drain_inbound()
                # an endless timer chain keeps the outbound queue busy
                # forever: yield to the event loop so the CLI's wall-cap
                # check runs (and Ctrl-C stays interruptible)
                await asyncio.sleep(0)

    def _idle_poll_delay(self) -> float:
        """The pump's sleep when the outbound queue is empty: the tight
        poll while timers are pending (virtual-clock deadline precision),
        the long one otherwise (an idle run must not spin)."""
        return _PUMP_POLL if self._timers.active_count() else _PUMP_POLL_IDLE

    async def _drain_inbound(self) -> None:
        while self._inbound:
            msg = self._inbound.popleft()
            handler = self._handlers.get(msg.get("type"))
            if handler is None:
                logger.warning("no handler for message type %r; dropped %r", msg.get("type"), msg)
                continue
            try:
                result = handler(msg)
                if asyncio.iscoroutine(result):
                    await result
            except Exception:
                logger.exception("handler %r failed for message %r", msg.get("type"), msg)
                self._system_event("error", None, f"handler {msg.get('type')} failed")

    def _deliver_to_lua(self, batch: list[dict[str, Any]]) -> None:
        """The single Python -> Lua entry point."""
        try:
            lua_batch = self._lua.table_from(batch, recursive=True)
            self._lua.globals()["_FLUA"]["dispatch"](lua_batch)
        except Exception:
            logger.exception("lua dispatch failed for batch %r", batch)
            self._system_event("error", None, "lua dispatch failed")

    # -- handlers (Lua -> Python message types) -----------------------------------

    def _handle_set_timeout(self, msg: dict[str, Any]) -> None:
        qa = msg.get("qa")
        if qa is not None:
            info = self._qas.get(int(qa))
            if info is not None and info.get("exited") is not None:
                # a dead QA's timer registration — typically an interval
                # re-arming after its callback called exit(): refuse it, so
                # the chain dies (cancel_qa can't see it yet — it is still
                # a message, not a scheduled timer)
                return
        self._timers.set_timeout(int(msg["id"]), int(msg["delay"]), qa, bool(msg.get("background")))
        self.trace_event(
            "timer",
            int(qa) if qa is not None else None,
            {"kind": "start", "id": int(msg["id"]), "delay": int(msg["delay"])},
        )

    def _handle_qa_vars(self, msg: dict[str, Any]) -> None:
        """Merge evaluated --%%var values into the QA device's variables."""
        device = self.api.state.devices.get(int(msg["id"]))
        if device is None:
            return
        properties = device.setdefault("properties", {})
        existing = properties.get("quickAppVariables")
        if not isinstance(existing, list):
            existing = []
        merged = {v.get("name"): v for v in existing if isinstance(v, dict) and v.get("name")}
        for name, value in (msg.get("vars") or {}).items():
            if str(name) not in merged:  # initializers never clobber runtime state
                merged[str(name)] = {"name": str(name), "value": value}
        variables = list(merged.values())
        properties["quickAppVariables"] = variables
        # proxy mode: the HC3 owns the device — push the evaluated variables
        # to the proxy so its UI reflects them (the HC3 emits the event)
        info = self._qas.get(int(msg["id"]))
        if info and info.get("proxy") and self.hc3 is not None:
            self.api.dispatch_hc3(
                "POST",
                "/plugins/updateProperty",
                {
                    "deviceId": int(msg["id"]),
                    "propertyName": "quickAppVariables",
                    "value": variables,
                },
            )

    def set_sim_api_port(self, port: int) -> None:
        """The port of the sim's own HTTP API server (--ui). Offline QA
        net.HTTPClient requests to the HC3's loopback ports 11111/11112 are
        rewritten here, so controller QA code that calls its own loopback
        API — e.g. installing an .fqa over multipart — runs unchanged in
        the emulator."""
        self._sim_api_port = port

    def _rewrite_loopback_api(
        self, url: str, headers: dict[str, str]
    ) -> tuple[str, dict[str, str]]:
        """net.HTTPClient parity with the /proxy 11111/11112 hack: QAs on
        the HC3 reach the loopback-only credential-free API without
        credentials. On the HC3, ``127.0.0.1``/``localhost`` IS the
        controller — every port, the public web server included (the
        /assets icon tree lives there). Online, flua rewrites ALL loopback
        URLs to the configured controller and adds the credentials (an
        explicit Authorization header or embedded userinfo wins); QAs that
        want the dev laptop use ``_FLUA.hostIP`` — a real LAN address,
        never loopback, never rewritten. Offline, only the controller's
        11111/11112 surface stands in at the sim API server (--ui); any
        other loopback URL stays local (mock servers on the laptop)."""
        parts = urllib.parse.urlsplit(url)
        if parts.hostname not in ("127.0.0.1", "localhost"):
            return url, headers
        if self.hc3 is None:
            if parts.port not in (11111, 11112) or self._sim_api_port is None:
                return url, headers
            hostport = f"127.0.0.1:{self._sim_api_port}"
            netloc = parts.netloc
            if "@" in netloc:
                netloc = netloc.rsplit("@", 1)[0] + "@" + hostport
            else:
                netloc = hostport
            return (
                urllib.parse.urlunsplit(
                    (parts.scheme, netloc, parts.path, parts.query, parts.fragment)
                ),
                headers,
            )
        hc3_parts = urllib.parse.urlsplit(self.hc3.base_url)
        new_host = hc3_parts.hostname or parts.hostname
        hostport = f"[{new_host}]" if ":" in new_host else new_host
        if hc3_parts.port is not None:
            hostport += f":{hc3_parts.port}"
        netloc = parts.netloc
        if "@" in netloc:
            netloc = netloc.rsplit("@", 1)[0] + "@" + hostport
        else:
            netloc = hostport
        url = urllib.parse.urlunsplit(
            (hc3_parts.scheme or parts.scheme, netloc, parts.path, parts.query, parts.fragment)
        )
        auth = self.hc3.auth_header
        if (
            auth is not None
            and "@" not in parts.netloc
            and not any(str(k).lower() == "authorization" for k in headers)
        ):
            headers = dict(headers)
            headers["Authorization"] = auth
        return url, headers

    def _handle_http_request(self, msg: dict[str, Any]) -> None:
        """Run a net.HTTPClient request in a worker thread (never blocks the pump)."""
        url = str(msg.get("url") or "")
        headers = {str(k): str(v) for k, v in (msg.get("headers") or {}).items()}
        url, headers = self._rewrite_loopback_api(url, headers)
        msg["url"] = url
        msg["headers"] = headers
        logger.debug("http request id=%s %s %s", msg["id"], msg.get("method"), msg["url"])
        self.trace_event(
            "net",
            int(msg["qa"]) if msg.get("qa") is not None else None,
            {"kind": "httpRequest", "method": msg.get("method") or "GET", "url": msg["url"]},
        )
        if debug_flag(self.config, "http"):
            # user net.HTTPClient traffic only — api.* calls are the "api" flag
            self.debug_log(f"http {msg.get('method') or 'GET'} {msg.get('url')}")
        task = asyncio.create_task(self._run_http_request(msg), name="flua-http")
        self._http_tasks.add(task)
        qa = msg.get("qa")
        if qa is not None:
            bucket = self._qa_http_tasks.setdefault(int(qa), set())
            bucket.add(task)

            def http_done(t: asyncio.Task[None]) -> None:
                self._http_tasks.discard(t)
                bucket.discard(t)

            task.add_done_callback(http_done)
        else:
            task.add_done_callback(self._http_tasks.discard)

    def _helper_bridge(self, method: str, path: str, body: Any) -> tuple[Any, int]:
        """api.* fallback for HC3-namespace variables endpoints: the
        controller refuses external REST callers for them, so route through
        the deployed FluaHelper QA (its local context). Wake-on-demand like
        the explicit api.helper path; (None, 0) + a warning when the helper
        is missing or unreachable. Runs on the api worker thread."""
        if not self.helper.connected:
            self._wake_helper()
        data, status = asyncio.run_coroutine_threadsafe(
            self.helper.call(method, path, body), self._loop
        ).result(_HELPER_TIMEOUT)
        if status == 0 and data is None:
            logger.warning(
                "variables %s %s -> helper not connected (run flua --tool installHelper)",
                method,
                path,
            )
        return data, status

    def _wake_helper(self) -> None:
        """The helper's connection is down and flua needs to send: ask the
        deployed FluaHelper to dial in — discover it by quickAppUuid, fire
        its connect action with this machine's ws:// URL through the HC3's
        public action API — and wait up to _HELPER_WAKE_WAIT for it. Runs
        in the api worker thread; best-effort — a missing helper means the
        caller gets the usual (nil, 0) + warning. The helper itself never
        re-dials: it waits idle until asked."""
        if self.hc3 is None:
            return
        try:
            uuid, _version = helper_identity()
            # the HC3's property filter takes the raw UNQUOTED form (quoted
            # values match nothing — verified live on 5.221)
            devices, status = self.api.dispatch_hc3(
                "GET", f"/devices?property=[quickAppUuid,{uuid}]"
            )
            helpers = [
                device
                for device in (devices or [])
                if isinstance(device, dict)
                and (device.get("properties") or {}).get("quickAppUuid") == uuid
            ]
            if not helpers:
                return
            controller = urllib.parse.urlparse(self.hc3.base_url).hostname or "127.0.0.1"
            url = f"ws://{Hc3Helper.lan_ip(controller)}:{self.helper.effective_port}/"
            for device in helpers:
                self.api.dispatch_hc3(
                    "POST", f"/devices/{device['id']}/action/connect", {"args": [url]}
                )
        except Exception:
            logger.debug("helper wake-up failed", exc_info=True)
            return
        deadline = time.monotonic() + _HELPER_WAKE_WAIT
        while not self.helper.connected and time.monotonic() < deadline:
            time.sleep(0.1)

    def _handle_api_call(self, msg: dict[str, Any]) -> None:
        """A suspended QA's api.* call (remote mode): dispatch in a worker
        thread so the slow HC3 part never freezes the pump — the calling QA
        stays suspended, every other QA keeps running. The response resumes
        the QA's coroutine via the apiResult message."""
        qa = int(msg.get("qa") or 0)
        method = str(msg.get("method") or "GET").upper()
        url = str(msg.get("url") or "")
        body = msg.get("body")
        hc3_direct = bool(msg.get("hc3"))
        is_helper = msg.get("type") == messages.HELPER_CALL
        # kind == "fibaro": a controller-side fibaro.<name>(...) RPC through
        # the helper (parity probes, real device actions) instead of an api.*
        # call; name/args carry the function and its argument list
        kind = msg.get("kind") or "api"
        fname = str(msg.get("name") or "")
        fargs = msg.get("args") if isinstance(msg.get("args"), list) else []
        # api.registerEndpoint: an offline-sim feature — the QA's own
        # registered endpoints answer its api.* calls (built-ins were
        # already excluded by the caller's pre-check; in remote mode the
        # real HC3 owns the house, so user routes never apply there).
        # Deliver to the handler on the pump; the handler's answer resumes
        # the suspended call via USER_API_RESULT -> apiResult.
        if self.hc3 is None and not hc3_direct and qa not in self._pending_user_api:
            from .api import parse_url

            # match on the PATH only — the query string must not pollute
            # {params} (the handler receives them separately)
            segments, query = parse_url(url)
            path = "/" + "/".join(segments)
            route = self._match_user_route(qa, method, path, override_only=True)
            if route is None:
                route = self._match_user_route(qa, method, path)
            if route is not None:
                owner, route_id, params = route
                self._pending_user_api[qa] = owner
                # a suspended call is pending work, exactly like the remote
                # dispatch path counts it — without this the run drains and
                # the suspended caller dies silently
                self._api_calls_inflight += 1
                self.enqueue_outbound(
                    messages.user_api_call(
                        owner, route_id, method, path, params, query, body, caller=qa
                    )
                )
                return
        if debug_flag(self.config, "api"):
            self.debug_log(f"api {method} {url}")
        self._api_calls_inflight += 1  # counted before start: no exit window

        def worker() -> None:
            try:
                try:
                    if is_helper:
                        # the helper bridge: the RPC runs on the controller
                        # through the deployed FluaHelper QA's local context.
                        # The helper never re-dials on its own — when the
                        # connection is down, flua asks it to connect (its
                        # connect action through the HC3) and waits for it.
                        if not self.helper.connected:
                            self._wake_helper()
                        if kind == "fibaro":
                            values, ok = asyncio.run_coroutine_threadsafe(
                                self.helper.call_fibaro(fname, fargs), self._loop
                            ).result(_HELPER_TIMEOUT)
                            if not ok:
                                self.flua_log(
                                    "warning",
                                    qa,
                                    f"api.helperFibaro {fname} -> "
                                    + (
                                        values
                                        if isinstance(values, str)
                                        else "helper not connected/failed "
                                        "(run flua --tool installHelper)"
                                    ),
                                )
                                data, status = None, 0
                            else:
                                data, status = values, 1
                        else:
                            data, status = asyncio.run_coroutine_threadsafe(
                                self.helper.call(method, url, body), self._loop
                            ).result(_HELPER_TIMEOUT)
                            if status == 0 and data is None:
                                self.flua_log(
                                    "warning",
                                    qa,
                                    f"api.helper {method} {url} -> helper not connected "
                                    "(run flua --tool installHelper)",
                                )
                    elif hc3_direct:
                        data, status = self.api.dispatch_hc3(method, url, body)
                    else:
                        data, status = self.api.dispatch(method, url, body, qa_id=qa)
                except Exception:
                    logger.exception("async api dispatch failed for %s %s", method, url)
                    data, status = None, 0
                # --%%warn status channel — error status codes are easy to
                # miss (the HC3 stays silent, the emulator can shout)
                merged: dict[str, Any] = dict(self.config)
                info = self._qas.get(qa)
                if info is not None:
                    merged.update(info.get("config", {}))
                if warn_enabled(merged, "status", False) and (status >= 300 or status <= 0):
                    self.flua_log("warning", qa, f"api {method} {url} -> {status}")
                info = self._qas.get(qa)
                if info is not None and info.get("exited") is not None:
                    self._api_calls_inflight -= 1  # QA died mid-call — drop it
                    return
                out = messages.api_result(qa, data, status)

                # Atomic handoff: the enqueue and the counter decrement run
                # together on the pump loop (_post_from_worker's finish), so
                # has_pending_work() never observes "counter zero, result not
                # yet queued" — the window where the CLI's idle poll ended the
                # run between a returned api.* call and its delivery (ADR 0006).
                def done() -> None:
                    self._api_calls_inflight -= 1

                self._post_from_worker(out, self._loop, done=done)
            except Exception:
                logger.exception("api worker failed for %s %s", method, url)
                self._api_calls_inflight -= 1

        threading.Thread(target=worker, name="flua-api", daemon=True).start()

    # -- net.TCPSocket (worker threads over the dedicated qa_sockets pool) ------

    def _spawn_tcp(self, msg: dict[str, Any], kind: str, func: Any, *args: Any) -> None:
        logger.debug("tcp %s id=%s", msg["type"], msg["id"])
        task = asyncio.create_task(self._run_tcp_op(msg, kind, func, *args), name="flua-tcp")
        self._http_tasks.add(task)
        task.add_done_callback(self._http_tasks.discard)

    def _handle_tcp_connect(self, msg: dict[str, Any]) -> None:
        self._spawn_tcp(
            msg,
            "connect",
            self.qa_sockets.connect,
            str(msg["host"]),
            int(msg["port"]),
            float(msg.get("timeout") or 1.0),
        )

    def _handle_scene_trigger(self, msg: dict[str, Any]) -> None:
        """QA-posted scene trigger events (scene.lua's date timers and the
        refreshEvents transform): forward to the Lua dispatch, where the
        scene runners evaluate them."""
        self.enqueue_outbound(msg)

    def _handle_tcp_close(self, msg: dict[str, Any]) -> None:
        # net.TCPSocket:close() — release the connection in the QA's pool.
        # (The _PY.tcp_close bridge is the mobdebug facade's pool — a
        # different registry; closing there once popped the debugger's own
        # socket id and killed it with "invalid connection id".)
        self.qa_sockets.close(int(msg["conn"]))

    def _handle_tcp_send(self, msg: dict[str, Any]) -> None:
        self._spawn_tcp(
            msg,
            "send",
            self.qa_sockets.write,
            int(msg["conn"]),
            _unescape_data(msg.get("data") or ""),
        )

    def _handle_tcp_read(self, msg: dict[str, Any]) -> None:
        conn = int(msg["conn"])
        if msg.get("delimiter") is not None:
            self._spawn_tcp(
                msg, "read", self.qa_sockets.read_until_bytes, conn, str(msg["delimiter"])
            )
        elif msg.get("pattern") == "*l":
            self._spawn_tcp(msg, "read", self.qa_sockets.read, conn, "*l")
        elif msg.get("pattern") == "*a":
            self._spawn_tcp(msg, "read", self.qa_sockets.read, conn, "*a")
        else:
            # HC3's read() returns the next available data package: one recv
            self._spawn_tcp(msg, "read", self.qa_sockets.read_chunk_bytes, conn)

    async def _run_tcp_op(self, msg: dict[str, Any], kind: str, func: Any, *args: Any) -> None:
        try:
            result = await asyncio.to_thread(func, *args)
        except Exception as exc:
            result = (False, f"tcp: {exc}")
        ok = bool(result[0])
        value = result[1] if len(result) > 1 else None
        if kind == "connect":
            out = messages.tcp_result(
                msg["id"], msg.get("qa"), ok, conn=value if ok else None, err=None if ok else value
            )
            self.trace_event(
                "net",
                int(msg["qa"]) if msg.get("qa") is not None else None,
                {"kind": "tcpConnect", "ok": ok, "error": None if ok else value},
            )
        elif kind == "send":
            out = messages.tcp_result(msg["id"], msg.get("qa"), ok, err=None if ok else value)
            self.trace_event(
                "net",
                int(msg["qa"]) if msg.get("qa") is not None else None,
                {
                    "kind": "tcpSend",
                    "ok": ok,
                    "bytes": value if ok else None,
                    "error": None if ok else value,
                },
            )
        else:
            out = messages.tcp_result(
                msg["id"], msg.get("qa"), ok, data=value if ok else None, err=None if ok else value
            )
            self.trace_event(
                "net",
                int(msg["qa"]) if msg.get("qa") is not None else None,
                {
                    "kind": "tcpRead",
                    "ok": ok,
                    "bytes": len(value) if ok else None,
                    "error": None if ok else value,
                },
            )
        self.enqueue_outbound(out)

    # -- net.UDPSocket (worker threads over the dedicated qa_udp pool) ---------

    def _handle_udp_send(self, msg: dict[str, Any]) -> None:
        logger.debug("udp %s id=%s", msg["type"], msg["id"])
        task = asyncio.create_task(
            self._run_udp_op(
                msg,
                self.qa_udp.send_to,
                int(msg["conn"]),
                _unescape_data(msg.get("data") or ""),
                str(msg["ip"]),
                int(msg["port"]),
            ),
            name="flua-udp",
        )
        self._http_tasks.add(task)
        task.add_done_callback(self._http_tasks.discard)

    def _handle_udp_receive(self, msg: dict[str, Any]) -> None:
        logger.debug("udp %s id=%s", msg["type"], msg["id"])
        task = asyncio.create_task(
            self._run_udp_op(msg, self.qa_udp.receive_bytes, int(msg["conn"])),
            name="flua-udp",
        )
        self._http_tasks.add(task)
        task.add_done_callback(self._http_tasks.discard)

    async def _run_udp_op(self, msg: dict[str, Any], func: Any, *args: Any) -> None:
        try:
            result = await asyncio.to_thread(func, *args)
        except Exception as exc:
            result = (False, f"udp: {exc}")
        ok = bool(result[0])
        value = result[1] if len(result) > 1 else None
        out = messages.udp_result(
            msg["id"], msg.get("qa"), ok, data=value if ok else None, err=None if ok else value
        )
        self.trace_event(
            "net",
            int(msg["qa"]) if msg.get("qa") is not None else None,
            {
                "kind": "udp",
                "ok": ok,
                "bytes": len(value) if isinstance(value, (str, bytes)) else value,
                "error": None if ok else value,
            },
        )
        self.enqueue_outbound(out)

    # -- net.WebSocketClient (RFC 6455 client in worker threads) ---------------

    def _handle_ws_connect(self, msg: dict[str, Any]) -> None:
        logger.debug("ws connect conn=%s url=%s", msg["conn"], msg["url"])
        task = asyncio.create_task(self._run_ws_connect(msg), name="flua-ws")
        self._http_tasks.add(task)
        task.add_done_callback(self._http_tasks.discard)

    async def _run_ws_connect(self, msg: dict[str, Any]) -> None:
        conn = int(msg["conn"])
        ok, err = await asyncio.to_thread(
            self.qa_websockets.connect,
            conn,
            str(msg["url"]),
            float(msg.get("timeout") or 10.0),
            {str(k): str(v) for k, v in (msg.get("headers") or {}).items()},
            bool(msg.get("checkCertificate", False)),  # HC3 default: no verification
        )
        if not ok:
            self.trace_event(
                "net",
                int(msg["qa"]) if msg.get("qa") is not None else None,
                {"kind": "wsConnect", "url": str(msg["url"]), "ok": False, "error": err},
            )
            self._on_ws_event(conn, "error", err)
            return
        self.trace_event(
            "net",
            int(msg["qa"]) if msg.get("qa") is not None else None,
            {"kind": "wsConnect", "url": str(msg["url"]), "ok": True},
        )
        if self.qa_websockets.is_open(conn):
            self._on_ws_event(conn, "connected", None)
            self.qa_websockets.start_receiver(conn)
        # else: a close() raced the handshake — the pool already closed the
        # socket and delivered disconnected (the HC3 contract: connected is
        # never fired after a pre-handshake close)

    def _handle_ws_send(self, msg: dict[str, Any]) -> None:
        logger.debug("ws send conn=%s", msg["conn"])
        binary = bool(msg.get("binary"))
        data: str | bytes = str(msg.get("data") or "")
        if binary:
            data = _unescape_data(msg.get("data") or "")  # the escaped raw bytes
        task = asyncio.create_task(
            self._run_ws_send(msg, int(msg["conn"]), data, binary),
            name="flua-ws",
        )
        self._http_tasks.add(task)
        task.add_done_callback(self._http_tasks.discard)

    async def _run_ws_send(
        self, msg: dict[str, Any], conn: int, data: str | bytes, binary: bool = False
    ) -> None:
        ok, err = await asyncio.to_thread(self.qa_websockets.send, conn, data, binary)
        if not ok:
            self._on_ws_event(conn, "error", err)

    def _ws_trace(self, text: str) -> None:
        """Byte-level websocket client trace (--%%debug:ws=true): handshake
        leftovers, per-frame rx/tx lines with masked previews, close codes.
        Each line is already labeled with its connection and host by the
        pool (ws[c3 192.168.50.223] …)."""
        if debug_flag(self.config, "ws"):
            self.debug_log(text)

    def _on_ws_event(self, conn: int, event: str, data: Any, is_binary: bool = False) -> None:
        """Event sink for WsClient receiver threads (any thread)."""
        qa = self.qa_websockets.qa_of(conn)
        if qa is None:
            return
        self.trace_event(
            "net",
            qa,
            {
                "kind": "wsEvent",
                "event": event,
                "binary": is_binary,
                "bytes": len(data) if isinstance(data, (str, bytes)) else None,
            },
        )
        out = messages.ws_event(qa, conn, event, data, is_binary)
        self._post_from_worker(out, self._loop)

    # -- mqtt.* client (MQTT 3.1.1 in worker threads) ---------------------------

    def _spawn_mqtt_op(self, msg: dict[str, Any], func: Any, *args: Any) -> None:
        task = asyncio.create_task(self._run_mqtt_op(msg, func, *args), name="flua-mqtt")
        self._http_tasks.add(task)
        task.add_done_callback(self._http_tasks.discard)

    async def _run_mqtt_op(self, msg: dict[str, Any], func: Any, *args: Any) -> None:
        # completion events (opDone) are emitted by the pool methods from the
        # op worker thread — the same thread that sent the packet — so the
        # pump sees ops complete in causal order (opDone before the broker's
        # ack event). This catch is only the safety net for pool bugs.
        try:
            ok, err = await asyncio.to_thread(func, *args)
        except Exception as exc:
            ok, err = False, str(exc)
        if not ok:
            self._on_mqtt_event(
                int(msg["conn"]),
                "opDone",
                {
                    "kind": msg["type"],
                    "packetId": msg.get("packetId"),
                    "code": -1,
                    "message": err,
                },
            )

    def _handle_mqtt_connect(self, msg: dict[str, Any]) -> None:
        conn = int(msg["conn"])
        options = dict(msg.get("options") or {})

        async def run() -> None:
            # the pool emits connectDone + connected (in order) from the
            # connect worker thread; here we only start the receiver
            ok, _err = await asyncio.to_thread(
                self.qa_mqtt.connect,
                conn,
                str(msg["uri"]),
                options,
                float(options.get("timeout") or 10.0),
            )
            if ok:
                self.qa_mqtt.start_receiver(conn)

        task = asyncio.create_task(run(), name="flua-mqtt")
        self._http_tasks.add(task)
        task.add_done_callback(self._http_tasks.discard)

    def _handle_mqtt_subscribe(self, msg: dict[str, Any]) -> None:
        topics = [[str(t), int(q)] for t, q in (msg.get("topics") or [])]
        self._spawn_mqtt_op(
            msg, self.qa_mqtt.subscribe, int(msg["conn"]), int(msg["packetId"]), topics
        )

    def _handle_mqtt_unsubscribe(self, msg: dict[str, Any]) -> None:
        topics = [str(t) for t in (msg.get("topics") or [])]
        self._spawn_mqtt_op(
            msg, self.qa_mqtt.unsubscribe, int(msg["conn"]), int(msg["packetId"]), topics
        )

    def _handle_mqtt_publish(self, msg: dict[str, Any]) -> None:
        self._spawn_mqtt_op(
            msg,
            self.qa_mqtt.publish,
            int(msg["conn"]),
            int(msg["packetId"]),
            str(msg["topic"]),
            str(msg.get("payload") or ""),
            int(msg.get("qos") or 0),
            bool(msg.get("retain", False)),
        )

    def _handle_mqtt_disconnect(self, msg: dict[str, Any]) -> None:
        self._spawn_mqtt_op(msg, self.qa_mqtt.disconnect, int(msg["conn"]))

    def _on_mqtt_event(self, conn: int, event: str, data: Any) -> None:
        """Event sink for MqttClient receiver threads (any thread)."""
        qa = self.qa_mqtt.qa_of(conn)
        if qa is None:
            return
        extra: dict[str, Any] = {}
        if isinstance(data, dict) and data.get("topic"):
            extra["topic"] = data["topic"]
        self.trace_event("net", qa, {"kind": "mqtt", "event": event, **extra})
        out = messages.mqtt_event(qa, conn, event, data)
        self._post_from_worker(out, self._loop)

    async def _run_http_request(self, msg: dict[str, Any]) -> None:
        method = str(msg.get("method") or "GET")
        url = str(msg["url"])
        headers = {str(k): str(v) for k, v in (msg.get("headers") or {}).items()}
        payload = _unescape_data(msg.get("data")) if msg.get("data") is not None else None
        timeout = float(msg.get("timeout") or 30.0)
        check = bool(msg.get("checkCertificate", True))
        try:
            status, resp_headers, response = await asyncio.to_thread(
                open_http, method, url, headers, payload, timeout, check
            )
        except Exception as exc:
            self.trace_event(
                "net",
                int(msg["qa"]) if msg.get("qa") is not None else None,
                {"kind": "httpResult", "method": method, "url": url, "error": str(exc)},
            )
            self.enqueue_outbound(messages.http_result(msg["id"], msg.get("qa"), error=str(exc)))
            return
        content_type = ""
        for key, value in resp_headers.items():
            if str(key).lower() == "content-type":
                content_type = str(value)
                break
        if content_type.lower().startswith("text/event-stream"):
            # SSE: the HC3's success fires per raw event block; the stream
            # ends silently when the server closes (an HC3 quirk we mirror)
            await self._run_http_stream(msg, response, status, resp_headers)
            return
        try:
            data = await asyncio.to_thread(response.read)
            result = messages.http_result(
                msg["id"],
                msg.get("qa"),
                status,
                data,  # RAW bytes — the HC3 hands the QA the raw body; a
                # text decode here would corrupt binary (utf-8 replace
                # inflates a 2442B PNG to 4829B) and break byte-compare
                # recipes. lupa carries Python bytes into the Lua string
                # unchanged.
                resp_headers,
            )
        except Exception as exc:
            result = messages.http_result(msg["id"], msg.get("qa"), error=str(exc))
        finally:
            abort_http_response(response)
        logger.debug("http result id=%s %s", msg["id"], result.get("status", result.get("error")))
        self.trace_event(
            "net",
            int(msg["qa"]) if msg.get("qa") is not None else None,
            {
                "kind": "httpResult",
                "method": method,
                "url": url,
                "status": result.get("status"),
                "error": result.get("error"),
                "bytes": len(result.get("data") or ""),
            },
        )
        self.enqueue_outbound(result)

    async def _run_http_stream(
        self, msg: dict[str, Any], response: Any, status: int, headers: dict[str, str]
    ) -> None:
        """SSE streaming: one httpResult per raw event block (more=True keeps
        the Lua-side request entry alive), silent cleanup at the end."""
        request_id = msg["id"]
        qa = msg.get("qa")
        try:
            while True:
                block = await asyncio.to_thread(read_sse_block, response)
                if block is None:
                    break  # EOF: the HC3 stays silent on stream end
                self.enqueue_outbound(
                    messages.http_result(request_id, qa, status, block, headers, more=True)
                )
        except Exception as exc:
            # a stalled/read timeout mid-stream IS a transport failure
            self.enqueue_outbound(messages.http_result(request_id, qa, error=str(exc)))
            return
        finally:
            # force-close: a draining close() would block the pump on a live
            # chunked stream until the next event (the Hue bridge linger)
            abort_http_response(response)
        self.enqueue_outbound(messages.http_end(request_id, qa))

    def _handle_clear_timeout(self, msg: dict[str, Any]) -> None:
        self._timers.clear_timeout(int(msg["id"]))

    def _handle_log(self, msg: dict[str, Any]) -> None:
        level = str(msg.get("level", "info")).upper()
        text = str(msg.get("text", ""))
        if self._log_json:
            # Python-originated lines (the greeting, notices) ride the same
            # path — keep stdout pure JSON
            self._handle_log_structured(
                {
                    "type": messages.LOG_STRUCTURED,
                    "level": level,
                    "tag": None,
                    "qaid": None,
                    "text": text,
                }
            )
            return
        logger.debug("Lua [%s]: %s", level, text)
        # colors (if enabled) are embedded in the text by the Lua side
        self._print(text)
        self._logfile_write(_ANSI_RE.sub("", text))

    def _handle_log_structured(self, msg: dict[str, Any]) -> None:
        entry: dict[str, Any] = {
            "time": datetime.fromtimestamp(self.clock.time).isoformat(timespec="seconds"),
            "level": str(msg.get("level", "info")).upper(),
            "tag": msg.get("tag"),
            "qaid": msg.get("qaid"),
            "msg": str(msg.get("text", "")),
        }
        # the /debugMessages buffer is fed by the Lua-side taps
        # (_PY.debug_message) and flua_log/post_log — no recording here
        line = json.dumps(entry, ensure_ascii=False)
        self._print(line)
        self._logfile_write(line)

    def color_enabled(self) -> bool:
        """Whether QA log lines should carry ANSI colors.

        Consulted by the Lua log formatter via _PY.color_enabled.
        """
        if self._color == "always":
            return True
        if self._color == "never":
            return False
        return sys.stdout.isatty()

    def _handle_exit(self, msg: dict[str, Any]) -> None:
        code = int(msg.get("code", 0))
        if "qa" in msg:
            # HC3 semantics: exit() terminates the QA that called it (each QA
            # is its own process on the HC3; flua runs them cooperatively).
            # Cancel the QA's timers, record its exit, and keep the engine
            # running for the other QAs — the run loop stops it once no work
            # is left.
            qa_id = int(msg["qa"])
            self._timers.cancel_qa(qa_id)
            self.clear_user_routes(qa_id)
            self.server_host.close_qa(qa_id)  # mock servers die with their QA
            # in-flight HTTP/SSE requests die with their QA too — an open
            # SSE stream would otherwise keep the run alive until its socket
            # read timed out (~60s of lingering after exit())
            for task in list(self._qa_http_tasks.pop(qa_id, ())):
                task.cancel()
            info = self._qas.get(qa_id)
            if info is not None:
                info["exited"] = code
                logger.debug("QA %d (%s) exited with code %d", qa_id, info["name"], code)
            self._system_event("qa_exit", qa_id, f"exit({code})", code=code)
            if code != 0:
                self._exit_code = code  # last failing QA wins
            return
        self._exit_code = code
        self._running = False

    def _handle_qa_loaded(self, msg: dict[str, Any]) -> None:
        qa_id = int(msg["id"])
        info = self._qas.get(qa_id)
        if info is not None:
            info["loaded"] = True
            logger.debug("QA %d (%s) loaded", qa_id, info["name"])
            self._system_event("qa_load", qa_id, "")
            if info.get("path") in self._temp_qa_paths:
                # the temp file backing loadQAfromString was consumed
                self._cleanup_temp_qa(info["path"])

    # -- --%%db persistence --------------------------------------------------------

    def mark_db_dirty(self) -> None:
        """Note that sim state may have changed (flushed when the pump idles)."""
        self._db_dirty = True

    def _restore_qa_state(self, name: str, qa_id: int, device_properties: dict[str, Any]) -> None:
        """Merge persisted --%%db state onto a fresh QA shell: saved properties
        (incl. quickAppVariables) sit under the explicit directives, and
        children re-register under their persisted ids (the QA's startup
        children lookup then finds them)."""
        saved = self._db_qa_state.get(name)
        if not isinstance(saved, dict):
            return
        for key, value in (saved.get("properties") or {}).items():
            device_properties.setdefault(key, value)
        for child in saved.get("children") or []:
            if isinstance(child, dict) and "id" in child:
                self.api.state.restore_child(child, qa_id)
        saved_vars = saved.get("variables")
        if isinstance(saved_vars, dict) and saved_vars:
            # internalStorage: plugin variables persist with the QA state
            # (keyed by QA name in the file, re-keyed to the run's id here)
            self.api.state.plugin_variables[qa_id] = {
                key: dict(var) for key, var in saved_vars.items() if isinstance(var, dict)
            }

    def _db_document(self) -> dict[str, Any]:
        """The JSON document written to the --%%db file: the sim snapshot plus
        per-QA state (properties + children) keyed by QA name. Online, the
        real HC3 owns the house data, so only the emulator's own artifacts
        (QA state + globalVariables) are persisted."""
        doc = self.api.state.snapshot(exclude_qa_ids=set(self._qas))
        qa_state: dict[str, Any] = {}
        for qa_id, info in self._qas.items():
            dev = self.api.state.devices.get(qa_id)
            if dev is None:
                continue
            children = [
                public(d) for d in self.api.state.devices.values() if d.get("parentId") == qa_id
            ]
            qa_state[info["name"]] = {
                "properties": public(dev.get("properties") or {}),
                "children": children,
                "variables": public(self.api.state.plugin_variables.get(qa_id) or {}),
            }
        if self.hc3 is not None:
            return {
                "version": doc.get("version"),
                "globalVariables": doc["globalVariables"],
                "qaState": qa_state,
            }
        doc["qaState"] = qa_state
        return doc

    def _flush_db(self) -> None:
        """Write the db file if state changed since the last flush (atomic)."""
        if not self._db_dirty or not self._db_persist or not self.db_path:
            return
        text = json.dumps(self._db_document(), indent=2)
        if text == self._db_last_written:
            self._db_dirty = False
            return
        tmp = self.db_path + ".tmp"
        Path(tmp).write_text(text, encoding="utf-8")
        os.replace(tmp, self.db_path)
        self._db_last_written = text
        self._db_dirty = False

    # -- timer bridge ---------------------------------------------------------------

    def _on_timer_fired(self, timer_id: int) -> None:
        event = self._replay_events.pop(timer_id, None)
        if event is not None:
            self._apply_replay_event(event)
            return
        self.enqueue_outbound(messages.timer_expired(timer_id))
        self.trace_event(
            "timer", self._timers.timer_qa(timer_id), {"kind": "expire", "id": timer_id}
        )

    def _apply_replay_event(self, event: dict[str, Any]) -> None:
        """One recorded house event: update the simulated device and emit the
        same refresh event a live change would, so subscribed QAs react on
        the recorded timeline (the exact path the online mirror uses)."""
        if not self._replay_delivered:
            # instant mode fires the whole recording in the pump's first
            # pass, before the QA's (timer-wrapped) boot has run — no
            # subscriber exists yet. Buffer and flush on the next pump
            # pass (after fire_due), where the boot timer has fired first.
            self._replay_pending.append(event)
            return
        try:
            device_id = int(event.get("deviceId"))
            property_name = str(event.get("property") or "")
        except (TypeError, ValueError):
            return
        if not property_name:
            return
        device = self.api.state.devices.get(device_id)
        if device is None:
            return  # recorded a device the replay run did not seed — skip silently
        properties = device.setdefault("properties", {})
        new_value = event.get("newValue")
        old_value = properties.get(property_name)
        properties[property_name] = new_value
        self.api.state.record_property_event(
            device_id, property_name, new_value, old_value, self.clock.time
        )
        # (subscriber delivery is the pump's feed sweep — no enqueue here)

    def note_debugger_pause(self) -> None:
        """Freeze virtual time while the debugger waits (mobdebug yield hook)."""
        self.clock.note_pause()
