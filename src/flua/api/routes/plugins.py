"""Plugins category: QA devices, variable storage, child devices, views.

The status contract for variables mirrors the HC3 so quickapp.lua's
fallback logic works: PUT on a missing variable returns 404 (the lib then
POSTs to create it), PUT on an existing one returns 204.
"""

from __future__ import annotations

import copy
import logging
import re
import time
from typing import Any

from ... import messages
from ...devices import apply_interface
from ...devices.uielements import embedded_view
from ..request import ApiRequest, forward_to_proxy
from ..state import SimState, public

logger = logging.getLogger(__name__)


def _flatten_values(values: Any) -> list[Any]:
    """Flatten a callUIEvent ``values`` payload to the plain selected values.

    The HC3 wraps UI event arguments once (``event.values``), and a proxy on
    the HC3 forwards that shape; option objects carry the plain value in
    their ``value`` field. Nested lists and option objects are flattened so
    only the plain values cross the bridge to the QA.
    """
    flat: list[Any] = []

    def walk(entry: Any) -> None:
        if isinstance(entry, (list, tuple)):
            for item in entry:
                walk(item)
        elif isinstance(entry, dict) and "value" in entry:
            flat.append(entry["value"])
        else:
            flat.append(entry)

    walk(values)
    return flat


def _now(req: ApiRequest) -> float:
    return req.clock.time if req.clock is not None else time.time()


def plugins_list(state: SimState, req: ApiRequest) -> tuple[Any, int]:
    plugins = [d for d in state.devices.values() if state.is_plugin_device(d)]
    if req.remote is not None:
        # online: the HC3's /plugins is the plugin-type catalog (an object,
        # not a device list — live-verified 5.221) — pass it through as-is;
        # the emulated QAs live in /devices either way
        remote_plugins, status = req.remote("GET", "/plugins", None)
        if status == 200 and isinstance(remote_plugins, dict):
            return remote_plugins, 200
    return public(sorted(plugins, key=lambda d: d["id"])), 200


def plugin_get(state: SimState, req: ApiRequest) -> tuple[Any, int]:
    dev = state.plugin(req.path_params["id"])
    return (public(dev), 200) if dev is not None else (None, 404)


def _variables(state: SimState, dev: dict[str, Any]) -> dict[str, dict[str, Any]]:
    # plugin variables live outside the device shape (the real HC3 has no
    # top-level "variables" field — the compat oracle caught it). Served for
    # any existing device: QAs hold their variables, everything else (e.g.
    # device 1) reads an empty set.
    return state.plugin_variables.setdefault(dev["id"], {})


def _proxy_variables(
    dev: dict[str, Any], state: SimState, req: ApiRequest
) -> tuple[Any, int] | None:
    """Proxy devices own their variable state on the controller — it
    survives flua reruns without an explicit db (children included: their
    HC3 shadow keeps the state; plua behaved the same). READS run there
    with the helper bridge — the sim shadow never decides the answer. None
    (bridge missing — unit tests, offline edge) lets the sim-shadow path
    answer."""
    if state.is_proxy(dev["id"]) and req.helper is not None:
        return req.helper(req.method, req.path, req.body)
    return None


def variables_list(state: SimState, req: ApiRequest) -> tuple[Any, int]:
    dev = state.device(req.path_params["id"])
    if dev is None:
        return None, 404
    if (r := _proxy_variables(dev, state, req)) is not None:
        return r
    variables = sorted(_variables(state, dev).values(), key=lambda v: v["name"])
    return public(variables), 200


def variable_get(state: SimState, req: ApiRequest) -> tuple[Any, int]:
    dev = state.device(req.path_params["id"])
    if dev is None:
        return None, 404
    if (r := _proxy_variables(dev, state, req)) is not None:
        return r
    var = _variables(state, dev).get(req.path_params["key"])
    return (public(var), 200) if var is not None else (None, 404)


VARIABLE_NAME_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]*")


def _bad_name(name: Any) -> dict[str, str] | None:
    """The HC3 rejects variable names not matching ``[A-Za-z][A-Za-z0-9_]*``
    (a POST with such a name fails 400; mirror the error shape so flua QAs
    break the same way as on the controller)."""
    if not isinstance(name, str) or VARIABLE_NAME_RE.fullmatch(name) is None:
        return {
            "message": (
                "name: expected Wrong variable name format. "
                f"Accepted format: [A-Za-z][A-Za-z0-9_]* got: {name}"
            ),
            "reason": "WRONG_TYPE",
            "type": "ERROR",
        }
    return None


def _var_from_body(req: ApiRequest, default_name: str | None = None) -> dict[str, Any] | None:
    if not isinstance(req.body, dict):
        return None
    name = req.body.get("name", default_name)
    if not isinstance(name, str) or not name:
        return None
    return {
        "name": name,
        "value": req.body.get("value"),
        "isHidden": bool(req.body.get("isHidden", False)),
    }


def variable_put(state: SimState, req: ApiRequest) -> tuple[Any, int]:
    dev = state.device(req.path_params["id"])
    if dev is None:
        return None, 404
    key = req.path_params["key"]
    if bad := _bad_name(key):
        return bad, 400
    spec = _var_from_body(req, default_name=key)
    if spec is None:
        return None, 400
    if bad := _bad_name(spec["name"]):
        return bad, 400
    if state.is_proxy(dev["id"]) and req.helper is not None:
        # the proxy (HC3 device) owns the state: the write runs there and
        # the shadow mirrors it on success, like property updates do — but
        # without a sim-side refreshState event (variable writes carry no
        # event; anything the HC3 emits arrives through the poller)
        r = req.helper(req.method, req.path, req.body)
        if r[1] is not None and 200 <= r[1] < 300:
            _variables(state, dev)[key] = spec
        return r
    variables = _variables(state, dev)
    if key not in variables:
        return None, 404  # drives quickapp.lua's PUT -> POST fallback
    if state.is_proxy(dev["id"]):
        # helper missing (unit tests, offline edge): shadow + REST forward
        variables[key] = spec
        forward_to_proxy(req, True)
        return None, 204
    entry = state.record_property_event(
        dev["id"], key, spec["value"], variables[key].get("value"), _now(req)
    )
    if entry is not None and req.emit is not None:
        req.emit(messages.refresh_state_event(entry))
    variables[key] = spec
    return None, 204


def variable_post(state: SimState, req: ApiRequest) -> tuple[Any, int]:
    dev = state.device(req.path_params["id"])
    if dev is None:
        return None, 404
    spec = _var_from_body(req)
    if spec is None:
        return None, 400
    if bad := _bad_name(spec["name"]):
        return bad, 400
    if state.is_proxy(dev["id"]) and req.helper is not None:
        r = req.helper(req.method, req.path, req.body)
        if r[1] is not None and 200 <= r[1] < 300:
            _variables(state, dev)[spec["name"]] = spec
        return r
    variables = _variables(state, dev)
    if state.is_proxy(dev["id"]):
        variables[spec["name"]] = spec
        forward_to_proxy(req, True)
        return public(spec), 201
    entry = state.record_property_event(
        dev["id"],
        spec["name"],
        spec["value"],
        variables.get(spec["name"], {}).get("value"),
        _now(req),
    )
    if entry is not None and req.emit is not None:
        req.emit(messages.refresh_state_event(entry))
    variables[spec["name"]] = spec
    return public(spec), 201


def variable_delete(state: SimState, req: ApiRequest) -> tuple[Any, int]:
    dev = state.device(req.path_params["id"])
    if dev is None:
        return None, 404
    key = req.path_params["key"]
    if state.is_proxy(dev["id"]) and req.helper is not None:
        r = req.helper(req.method, req.path, req.body)
        if r[1] is not None and 200 <= r[1] < 300:
            _variables(state, dev).pop(key, None)
        return r
    variables = _variables(state, dev)
    if key not in variables:
        return None, 404
    del variables[key]
    forward_to_proxy(req, state.is_proxy(dev["id"]))
    return None, 204


def variables_clear(state: SimState, req: ApiRequest) -> tuple[Any, int]:
    dev = state.device(req.path_params["id"])
    if dev is None:
        return None, 404
    if state.is_proxy(dev["id"]) and req.helper is not None:
        r = req.helper(req.method, req.path, req.body)
        if r[1] is not None and 200 <= r[1] < 300:
            _variables(state, dev).clear()
        return r
    _variables(state, dev).clear()
    forward_to_proxy(req, state.is_proxy(dev["id"]))
    return None, 204


def child_device_create(state: SimState, req: ApiRequest) -> tuple[Any, int]:
    if not isinstance(req.body, dict) or not req.body.get("name") or "parentId" not in req.body:
        return None, 400
    if state.device(req.body.get("parentId")) is None:
        return None, 404
    if state.is_proxy(int(req.body["parentId"])):
        # the HC3 owns the parent: create the child there and shadow it
        # under the HC3-assigned id, so callbacks route to the right device
        # (the HC3 emits the DeviceCreatedEvent; the poll mirrors it)
        if req.remote is None:
            return None, 404
        child, status = req.remote(req.method, req.path, req.body)
        if not isinstance(child, dict) or child.get("id") is None:
            return None, 400
        state.register_proxy_child(child)
        return public(child), 200  # the HC3 returns 200 (spec: 200/400/500)
    dev = state.create_child_device(int(req.body["parentId"]), req.body)
    entry = state.record_device_created(dev, _now(req))
    if req.emit is not None:
        req.emit(messages.refresh_state_event(entry))
    return dev, 200  # the HC3 returns 200 (spec: 200/400/500)


def child_device_remove(state: SimState, req: ApiRequest) -> tuple[Any, int]:
    """DELETE /plugins/removeChildDevice/{id}: remove a QA's child device.

    Proxy mode: the HC3 owns the child — the delete is mirrored there and
    the local shadow is dropped.
    Unknown ids 404; the dispatcher forwards those to the real HC3 online
    (a child created there outside the emulator). Non-children 501, like
    NOT_IMPLEMENTED on the HC3.
    """
    dev = state.device(req.path_params["id"])
    if dev is None:
        return None, 404
    interfaces = dev.get("interfaces") or []
    if "quickAppChild" not in interfaces:
        return None, 501
    child_id = int(req.path_params["id"])
    proxy = state.is_proxy(child_id)
    del state.devices[child_id]
    state.proxy_ids.discard(child_id)
    state.plugin_variables.pop(child_id, None)
    if proxy:
        # the HC3 owns the child: its DeviceRemovedEvent comes back through
        # the refreshStates poll, so the sim must not emit a duplicate
        forward_to_proxy(req, True)
        return None, 204
    entry = state.record_device_removed(dev, _now(req))
    if req.emit is not None:
        req.emit(messages.refresh_state_event(entry))
    return None, 204


def plugin_update_property(state: SimState, req: ApiRequest) -> tuple[Any, int]:
    if not isinstance(req.body, dict):
        return None, 400
    dev = state.device(req.body.get("deviceId"))
    if dev is None:
        return None, 404
    # the HC3 rejects property updates from other callers (live-verified
    # 5.221: external REST answers 400) — the device's own QA updates it,
    # and a parent QA updates its child devices
    caller = req.qa_id
    if caller is None or (
        int(caller) != int(dev["id"])
        and int(caller) != int(dev.get("parentId") or 0)
    ):
        return None, 400
    name = req.body.get("propertyName")
    if not isinstance(name, str):
        return None, 400
    properties = dev.setdefault("properties", {})
    old = properties.get(name)
    properties[name] = req.body.get("value")
    dev["modified"] = int(_now(req))
    if state.is_proxy(dev["id"]):
        # the HC3 owns the device: push the update there and DON'T emit a
        # local refresh event — the HC3 proxy emits DevicePropertyUpdatedEvent
        # and the poll mirrors it back (caveat 1: exactly one event)
        forward_to_proxy(req, True)
        return None, 204
    entry = state.record_property_event(dev["id"], name, req.body.get("value"), old, _now(req))
    if entry is not None and req.emit is not None:
        req.emit(messages.refresh_state_event(entry))
    return None, 204


def plugin_update_view(state: SimState, req: ApiRequest) -> tuple[Any, int]:
    if not isinstance(req.body, dict):
        return None, 400
    dev = state.device(req.body.get("deviceId"))
    if dev is None:
        return None, 404
    view = dev.get("view")
    if not isinstance(view, dict):
        view = {}  # catalog skeletons carry a list-shaped template view
        dev["view"] = view
    component_name = str(req.body.get("componentName", ""))
    property_name = str(req.body.get("propertyName", ""))
    new_value = req.body.get("newValue")
    # the HC3's updateView remaps 'source' to the image element's url (its
    # legacy property name — a real 5.221 HC3 changes the picture on
    # self:updateView(elm,'source',url)); mirror it so QAs behave the same
    # in the sim (the viewer reads device.view.<elm>.url)
    target_name = [property_name]
    # uiView-format devices (useUiView / qwikchild's generated UI): updateView
    # patches the COMPONENT itself — the HC3 contract the lib relies on (the
    # legacy tree merge above does not cover them)
    ui_view = (dev.get("properties") or {}).get("uiView")
    if isinstance(ui_view, list):

        def _patch(component: dict[str, Any]) -> bool:
            # walk rows, tabs and nested components so updateView reaches
            # elements inside a tabView (their names never appear in the
            # top-level rows)
            if component.get("name") == component_name:
                if property_name == "source" and component.get("type") == "image":
                    target_name[0] = "url"
                # store an independent copy: the same object must never
                # live in two state paths — lupa's table_from dedup
                # breaks on such aliases ('lost reference')
                component[target_name[0]] = copy.deepcopy(new_value)
                return True
            for child in component.get("components") or []:
                if _patch(child):
                    return True
            for tab in component.get("tabs") or []:
                if _patch(tab):
                    return True
            return False

        for row in ui_view:
            for comp in row.get("components") or []:
                _patch(comp)
    component = view.setdefault(component_name, {})
    component[target_name[0]] = new_value
    if state.is_proxy(dev["id"]) and req.remote is not None:
        # the HC3's /plugins/updateView rejects external callers (400
        # 'The document is empty', live-verified) and cross-QA local calls
        # (404) — only the device's own updateView reaches the live UI.
        # Route through the proxy's own QA instead: its UPDATEVIEW action
        # applies self:updateView natively (same channel CONNECT uses).
        req.remote(
            "POST",
            f"/devices/{dev['id']}/action/UPDATEVIEW",
            {
                "args": [
                    {
                        "componentName": component_name,
                        # forward the REMAPPED name: the sim rewrites image
                        # 'source' to 'url' (the HC3's own self:updateView
                        # does the same), but the child's action handler uses
                        # the raw property name — send 'url' so a child image
                        # updates like the parent's
                        "propertyName": target_name[0],
                        "newValue": new_value,
                    }
                ]
            },
        )
        return None, 204
    return None, 204


def _merge_view_state(node: Any, view: dict[str, Any]) -> None:
    """Merge the updateView state (device.view) into one $jason layout tree:
    every named element picks up its live values (label text, slider value,
    ...). Walks nested horizontal rows."""
    if not isinstance(node, dict):
        return
    live = view.get(node.get("name"))
    if live:
        for key, value in live.items():
            node[key] = value
    for child in node.get("components") or []:
        _merge_view_state(child, view)
    for tab in node.get("tabs") or []:
        _merge_view_state(tab, view)


def plugin_get_view(state: SimState, req: ApiRequest) -> tuple[Any, int]:
    """GET /plugins/getView?id=<deviceId> — the plugin's legacy viewLayout
    ($jason) with the live updateView state merged in, like the HC3 UI serves
    it (user code parses the layout to read label texts and element values)."""
    try:
        device_id = int(req.query.get("id") or "")
    except (TypeError, ValueError):
        return None, 400
    dev = state.device(device_id)
    if dev is None:
        return None, 404
    layout = (dev.get("properties") or {}).get("viewLayout")
    if not isinstance(layout, dict):
        return None, 404
    layout = public(layout)
    view = dev.get("view")
    if isinstance(view, dict):
        jason = layout.get("$jason")
        if isinstance(jason, dict):
            sections = jason.get("body", {}).get("sections")
            if isinstance(sections, dict) and isinstance(sections.get("items"), list):
                for item in sections["items"]:
                    _merge_view_state(item, view)
    return layout, 200


def plugin_update_interfaces(state: SimState, req: ApiRequest) -> tuple[Any, int]:
    if not isinstance(req.body, dict):
        return None, 400
    dev = state.device(req.body.get("deviceId"))
    if dev is None:
        return None, 404
    action = req.body.get("action")
    interfaces = req.body.get("interfaces")
    if action not in ("add", "remove", "delete") or not isinstance(interfaces, (list, tuple)):
        # "delete" is the HC3's enum; "remove" is flua's historical spelling
        return None, 400
    current = dev.setdefault("interfaces", [])
    for interface in interfaces:
        if action == "add" and interface not in current:
            current.append(interface)
        elif action == "remove" and interface in current:
            current.remove(interface)
        # schema semantics: adding an interface brings its properties (at
        # their defaults) and action metadata; removing drops them — except
        # properties the device's type itself declares (ADR 0014)
        apply_interface(dev, interface, action)
    forward_to_proxy(req, state.is_proxy(dev["id"]))
    # interface changes restart the plugin on the HC3 (the proxy path
    # forwards above — the HC3 restarts its own plugin there)
    if not state.is_proxy(dev["id"]) and dev.get("isPlugin") and req.restart_qa is not None:
        req.restart_qa(int(dev["id"]))
    return None, 204


def plugin_restart(state: SimState, req: ApiRequest) -> tuple[Any, int]:
    # HC3 restarts the plugin process; flua QAs run cooperatively, so the
    # restart re-runs the QA's code (timers cancelled, deferred messages
    # dropped, onInit runs again) through the pump.
    if isinstance(req.body, dict):
        device_id = req.body.get("deviceId")
        if state.is_proxy(device_id):
            # a proxy-mode QA owns a real plugin on the HC3: restart that one
            # too (the HC3 owns the device; the sim only shadows it)
            forward_to_proxy(req, True)
            return None, 204
        try:
            device_id = int(device_id)
        except (TypeError, ValueError):
            device_id = None
        if device_id is not None and req.restart_qa is not None and req.restart_qa(device_id):
            return None, 204
    logger.warning("plugin restart requested for %r: simulated (QA keeps running)", req.body)
    return None, 204


def embedded_ui_list(state: SimState, req: ApiRequest) -> tuple[Any, int]:
    """GET /flua/embeddedUI — the default (embedded) view channel for the UI
    viewer.

    flua-specific (no HC3 counterpart): the HC3 UI client renders these
    elements itself. Returns ``{deviceId: {type, uiView, values}}`` for every
    plugin device whose type has a default view — emulated devices only, so
    the elements never appear in the /devices structure or the .fqa export.
    ``values`` holds the live label texts/control values resolved from the
    watched device properties, in the same shape the viewer merges from
    ``device.view``.
    """
    out: dict[str, Any] = {}
    for device in state.devices.values():
        if not state.is_plugin_device(device):
            continue
        view = embedded_view(device)
        if view is not None:
            out[str(device["id"])] = view
    return public(out), 200


def ui_event_call(state: SimState, req: ApiRequest) -> tuple[Any, int]:
    """GET or POST /plugins/callUIEvent — deliver a UI interaction to a QA device.

    Mirrors the real HC3 endpoint and pumps a ``uiEvent`` message to the QA,
    which routes it through the QA's uiCallbacks like a tap on the real UI
    would. GET (query params) is the viewer's channel; POST (JSON body) is
    what a proxy device on the HC3 uses to send interactions back.
    """
    body = req.body if isinstance(req.body, dict) else {}

    def field(key: str) -> Any:
        value = body.get(key)
        if value is None:
            value = req.query.get(key)
        return value

    try:
        device_id = int(field("deviceID") or field("deviceId") or "")
    except (TypeError, ValueError):
        return None, 400
    element_name = field("elementName")
    event_type = field("eventType")
    if not element_name or not event_type:
        return None, 400
    value = field("value")
    values = body.get("values")
    if value is None and isinstance(values, (list, tuple)):
        # multi selects arrive as a list; join them — the Lua handler splits
        # the single value param back into the list. A proxy round trip may
        # deliver the HC3's event.values shape (a list of the selected
        # values) or option objects — flatten to the plain values the QA
        # expects, so nothing Python-shaped leaks into the event.
        value = ",".join(str(entry) for entry in _flatten_values(values))
    if req.emit is not None:
        req.emit(messages.ui_event(device_id, element_name, event_type, value))
    return None, 200
