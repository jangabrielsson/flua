"""Wire format for flua messages.

Every message is a plain dict with a string ``"type"`` field and a payload of
JSON-compatible values only (str, int, float, bool, None, list, dict).
Functions never cross the bridge — Lua callbacks are addressed by integer IDs
that the Lua side registers in ``init.lua``.

Keeping the format JSON-compatible means the same messages could travel over
any transport (thread queue, pipe, socket, subprocess) if the engine ever
grows one — the asyncio side can stay identical.
"""

from typing import Any

# --- Lua -> Python (inbound, posted by _PY.post) -----------------------------

SET_TIMEOUT = "setTimeout"  # {"id": int, "delay": int, "qa": int?}  ms + QA attribution
HTTP_REQUEST = (
    "httpRequest"  # {"id": int, "qa": int?, "url": str, "method": str,
    # "headers": dict?, "data": str?, "timeout": number?}
)
TCP_CONNECT = "tcpConnect"  # {"id": int, "qa": int?, "host": str, "port": int, "timeout": number?}
TCP_SEND = "tcpSend"  # {"id": int, "qa": int?, "conn": int, "data": str}
TCP_READ = (
    "tcpRead"  # {"id": int, "qa": int?, "conn": int, "pattern"?: "*l"|"*a"|int, "delimiter"?: str}
)
UDP_SEND = "udpSend"  # {"id": int, "qa": int?, "conn": int, "data": str, "ip": str, "port": int}
UDP_RECEIVE = "udpReceive"  # {"id": int, "qa": int?, "conn": int}
WS_CONNECT = "wsConnect"  # {"id": int, "qa": int?, "conn": int, "url": str, "timeout"?: number}
WS_SEND = "wsSend"  # {"id": int, "qa": int?, "conn": int, "data": str}
MQTT_CONNECT = "mqttConnect"  # {"qa": int?, "conn": int, "uri": str, "options": dict}
MQTT_SUBSCRIBE = (
    "mqttSubscribe"  # {"qa": int?, "conn": int, "packetId": int, "topics": [[topic, qos], ...]}
)
MQTT_UNSUBSCRIBE = "mqttUnsubscribe"  # {"qa": int?, "conn": int, "packetId": int, "topics": [...]}
MQTT_PUBLISH = (
    "mqttPublish"  # {"qa": int?, "conn": int, "packetId": int, "topic": str,
    # "payload": str, "qos": int, "retain": bool}
)
MQTT_DISCONNECT = "mqttDisconnect"  # {"qa": int?, "conn": int}
CLEAR_TIMEOUT = "clearTimeout"  # {"id": int}
LOG = "log"  # {"level": "info|warning|error", "text": str}
LOG_STRUCTURED = (
    "logStructured"  # {"level": str, "tag": str|None, "qaid": int|None, "text": str}
)  # --log json: fields instead of a pre-formatted line
EXIT = "exit"  # {"code": int}
QA_LOADED = "qaLoaded"  # {"id": int}  a QA finished loading its code

# --- Python -> Lua (outbound, delivered via _PY.dispatch) --------------------

TIMER_EXPIRED = "timerExpired"  # {"id": int}  run registered callback id
START_QA = "startQA"  # {"id": int, "path": str, "config": dict, "arg0": str}
HTTP_END = "httpEnd"  # an SSE stream ended silently (the HC3 quirk): cleanup only, no callback
HTTP_RESULT = (
    "httpResult"  # {"id": int, "qa": int?, "status": int?, "data": str?,
    # "headers": dict?, "error": str?}
)
TCP_RESULT = (
    "tcpResult"  # {"id": int, "qa": int?, "ok": bool, "conn"?: int, "data"?: str, "err"?: str}
)
TCP_CLOSE = "tcpClose"  # QA -> engine: release a net.TCPSocket connection — {"conn": int}
UDP_RESULT = "udpResult"  # {"id": int, "qa": int?, "ok": bool, "data"?: str, "err"?: str}
WS_EVENT = "wsEvent"  # {"qa": int, "conn": int, "event": str, "data"?: str}
SERVER_REQUEST = "serverRequest"  # mock server -> QA handler (flua extension, net.*Server)
API_CALL = (
    # QA -> engine: async api dispatch (remote mode)
    # {"method": str, "url": str, "body": any, "qa": int, "hc3"?: bool}
    "apiCall"
)
HELPER_CALL = (
    # QA -> engine: an RPC through the deployed FluaHelper QA (the HC3's
    # local-only API surface) — {"method", "url", "body", "qa"}. With
    # kind="fibaro" it instead runs fibaro.<name>(...) in the helper QA:
    # {"kind": "fibaro", "name", "args", "qa"}
    "helperCall"
)
API_RESULT = "apiResult"  # engine -> QA: the response — {"qa", "data", "status"}
SCENE_EXECUTE = "sceneExecute"  # engine -> scene QA: manual run — {"qa": int}
SCENE_TRIGGER = "sceneTrigger"  # QA -> engine -> Lua: a sourceTrigger event for the scene runner
POST_REFRESH_EVENT = (
    # QA -> engine: fake a refreshStates event — {"event": {...}}
    "postRefreshEvent"
)
MQTT_EVENT = "mqttEvent"  # {"qa": int, "conn": int, "event": str, "data"?: dict}
REFRESH_STATE_EVENT = (
    "refreshStateEvent"  # {"event": {...}}  pump-delivered to RefreshStateSubscribers
)
RUN_PREAMBLE = "runPreamble"  # {"code": str}  -e bootstrap runs in the main Lua state
RESTART_QA = (
    "restartQA"  # {"id": int, "path": str, "config": dict, "files": [{name,path}], "arg0": str}
)
QA_VARS = "qaVars"  # {"id": int, "vars": {name: value}}  evaluated --%%var values
DEVICE_ACTION = "deviceAction"  # {"id": int, "action": str, "args": list}
UI_EVENT = "uiEvent"  # {"deviceId": int, "elementName": str, "eventType": str, "value"?: str}
CUSTOM_EVENT = "customEvent"  # {"name": str}
USER_API_CALL = "userApiCall"  # engine -> QA: run a registered endpoint handler
USER_API_RESULT = "userApiResult"  # QA -> engine: the handler's (data, status)


def set_timeout(timer_id: int, delay_ms: int, qa: int | None = None) -> dict[str, Any]:
    """Build a setTimeout request. ``timer_id`` doubles as the Lua callback id.

    ``qa`` attributes the timer to a QA (nil = runtime/untracked).
    """
    msg: dict[str, Any] = {"type": SET_TIMEOUT, "id": timer_id, "delay": delay_ms}
    if qa is not None:
        msg["qa"] = qa
    return msg


def clear_timeout(timer_id: int) -> dict[str, Any]:
    return {"type": CLEAR_TIMEOUT, "id": timer_id}


def log(level: str, text: str) -> dict[str, Any]:
    return {"type": LOG, "level": level, "text": text}


def exit_msg(code: int = 0) -> dict[str, Any]:
    return {"type": EXIT, "code": code}


def timer_expired(timer_id: int) -> dict[str, Any]:
    return {"type": TIMER_EXPIRED, "id": timer_id}


def start_qa_msg(qa_id: int, path: str, config: dict[str, Any], arg0: str) -> dict[str, Any]:
    """Bootstrap a dynamically loaded QA (delivered via the pump, so the
    engine never calls into Lua while Lua is on the stack)."""
    files = [{"name": f["name"], "path": f["path"]} for f in config.get("files") or []]
    return {
        "type": START_QA,
        "id": int(qa_id),
        "path": path,
        "config": config,
        "files": files,
        "arg0": arg0,
    }


def http_result(
    request_id: int,
    qa: int | None,
    status: int | None = None,
    data: str | bytes | None = None,
    headers: dict[str, str] | None = None,
    error: str | None = None,
    more: bool = False,
) -> dict[str, Any]:
    """Response for a net.HTTPClient request: status/data/headers or error.

    ``data`` is the raw response body — bytes for binary (byte-faithful,
    like the HC3's response.data; lupa carries Python bytes into the Lua
    string unchanged). ``more=True`` marks an SSE stream event: the Lua
    side keeps the request entry alive and calls success again on the
    next event."""
    msg: dict[str, Any] = {"type": HTTP_RESULT, "id": int(request_id)}
    if qa is not None:
        msg["qa"] = qa
    if more:
        msg["more"] = True
    if error is not None:
        msg["error"] = error
    else:
        msg["status"] = status
        msg["data"] = data
        msg["headers"] = headers or {}
    return msg


def tcp_result(
    request_id: int,
    qa: int | None,
    ok: bool,
    conn: int | None = None,
    data: str | None = None,
    err: str | None = None,
) -> dict[str, Any]:
    """Result for a net.TCPSocket operation: connect returns conn, reads
    return data, failures carry err."""
    msg: dict[str, Any] = {"type": TCP_RESULT, "id": int(request_id), "ok": bool(ok)}
    if qa is not None:
        msg["qa"] = qa
    if ok:
        if conn is not None:
            msg["conn"] = conn
        if data is not None:
            msg["data"] = data
    else:
        msg["err"] = err or "error"
    return msg


def udp_result(
    request_id: int,
    qa: int | None,
    ok: bool,
    data: str | None = None,
    err: str | None = None,
) -> dict[str, Any]:
    """Result for a net.UDPSocket operation: receive returns data, sendTo
    just reports ok, failures carry err."""
    msg: dict[str, Any] = {"type": UDP_RESULT, "id": int(request_id), "ok": bool(ok)}
    if qa is not None:
        msg["qa"] = qa
    if ok:
        if data is not None:
            msg["data"] = data
    else:
        msg["err"] = err or "error"
    return msg


def ws_event(
    qa: int,
    conn: int,
    event: str,
    data: Any = None,
    is_binary: bool = False,
) -> dict[str, Any]:
    """A net.WebSocketClient event: connected/disconnected/error/dataReceived.
    Binary frames carry the raw bytes plus isBinary=true (the HC3's new
    binary mode)."""
    msg: dict[str, Any] = {"type": WS_EVENT, "qa": int(qa), "conn": int(conn), "event": event}
    if data is not None:
        msg["data"] = data
    if is_binary:
        msg["isBinary"] = True
    return msg


def server_request(
    server: int,
    conn: int,
    kind: str,
    qa: int,
    **fields: Any,
) -> dict[str, Any]:
    """A mock-server request delivered to the hosting QA's handler.

    flua extension (net.*Server): the Python host posts one of these for
    every incoming request; the QA handler's return value flows back via
    the net_server_reply bridge call. ``kind`` is http/tcp/udp/ws; the
    remaining fields are kind-specific (http: method/url/headers/body;
    tcp: data; udp: data/addr/port; ws: message/binary). A lifecycle
    ``event`` field ("connected"/"disconnected", ws servers only) carries
    the connection notice instead of a request — the QA routes it to the
    server's addEventListener listener and sends no reply.
    """
    msg: dict[str, Any] = {
        "type": SERVER_REQUEST,
        "server": int(server),
        "conn": int(conn),
        "kind": kind,
        "qa": int(qa),
    }
    msg.update(fields)
    return msg


def http_end(request_id: int, qa: int | None) -> dict[str, Any]:
    """An SSE stream ended (server closed): remove the request entry, fire
    no callback — the HC3 stays silent on stream end."""
    msg: dict[str, Any] = {"type": HTTP_END, "id": int(request_id)}
    if qa is not None:
        msg["qa"] = qa
    return msg


def api_result(qa: int, data: Any, status: int) -> dict[str, Any]:
    """The response to a suspended QA's async api call (remote mode)."""
    msg: dict[str, Any] = {"type": API_RESULT, "qa": int(qa)}
    if data is not None:
        msg["data"] = data
    msg["status"] = int(status)
    return msg


def user_api_call(
    qa: int,
    route_id: int,
    method: str,
    path: str,
    params: dict[str, str],
    query: dict[str, list[str]],
    body: Any,
    caller: int,
) -> dict[str, Any]:
    """Deliver a suspended api.* call to the OWNER QA's registered endpoint
    handler (``qa`` = the route's owner, ``caller`` = the QA whose api.*
    call is suspended — the handler's answer resumes the caller)."""
    return {
        "type": USER_API_CALL,
        "qa": int(qa),
        "caller": int(caller),
        "route": int(route_id),
        "method": method,
        "path": path,
        "params": params,
        "query": query,
        "body": body,
    }


def user_api_result(qa: int, data: Any, status: int, error: str | None = None) -> dict[str, Any]:
    """The handler's answer: (data, status), or an error marker when the
    handler crashed."""
    msg: dict[str, Any] = {"type": USER_API_RESULT, "qa": int(qa)}
    if data is not None:
        msg["data"] = data
    msg["status"] = int(status)
    if error:
        msg["error"] = error
    return msg


def scene_execute(qa: int) -> dict[str, Any]:
    """A scene QA should run (manual execute): actions with sourceTrigger=user."""
    return {"type": SCENE_EXECUTE, "qa": int(qa)}


def mqtt_event(qa: int, conn: int, event: str, data: Any = None) -> dict[str, Any]:
    """An mqtt.* client event: connected/subscribed/message/.../opDone."""
    msg: dict[str, Any] = {"type": MQTT_EVENT, "qa": int(qa), "conn": int(conn), "event": event}
    if data is not None:
        msg["data"] = data
    return msg


def restart_qa_msg(
    qa_id: int,
    path: str,
    config: dict[str, Any],
    arg0: str,
    files: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Re-run a QA's code (files changed): extras load first, main last.
    `files` is the QA's live list at enqueue (the Lua side re-fetches the
    authoritative list at processing time anyway)."""
    if files is None:
        files = [{"name": f["name"], "path": f["path"]} for f in config.get("files") or []]
    return {
        "type": RESTART_QA,
        "id": int(qa_id),
        "path": path,
        "config": config,
        "files": files,
        "arg0": arg0,
    }


def refresh_state_event(entry: dict[str, Any]) -> dict[str, Any]:
    """A refreshStates event for the Lua RefreshStateSubscribers (delivered
    through the pump, not via direct bridge calls)."""
    return {"type": REFRESH_STATE_EVENT, "event": entry}


def run_preamble(code: str) -> dict[str, Any]:
    """A -e debugger bootstrap: run in the MAIN Lua state (not as a QA), so
    the VS Code mobdebug preamble does not consume a QA id."""
    return {"type": RUN_PREAMBLE, "code": code}


def device_action(device_id: int, action: str, args: list[Any] | None = None) -> dict[str, Any]:
    """Run ``action`` on a QA device's QuickApp (via its callAction)."""
    return {
        "type": DEVICE_ACTION,
        "id": int(device_id),
        "action": action,
        "args": list(args or []),
    }


def custom_event(name: str) -> dict[str, Any]:
    """Deliver a custom event to QAs that define onCustomEvent."""
    return {"type": CUSTOM_EVENT, "name": name}


def ui_event(
    device_id: int, element_name: str, event_type: str, value: str | None = None
) -> dict[str, Any]:
    """Deliver a UI interaction to a QA device — the message behind the
    real HC3's GET /plugins/callUIEvent endpoint."""
    msg: dict[str, Any] = {
        "type": UI_EVENT,
        "deviceId": int(device_id),
        "elementName": element_name,
        "eventType": event_type,
    }
    if value is not None:
        msg["value"] = value
    return msg
