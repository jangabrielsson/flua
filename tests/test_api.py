"""Offline HC3 REST API: routing, simulated state, and the Lua bridge.

Unit tests drive Api.dispatch directly (no Lua, no asyncio); integration
tests run QAs against the API through the engine, and a CLI test covers
``--seed`` end to end.
"""

import asyncio
import json
import os
import re
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

pytest.importorskip("lupa")

from flua.api import Api
from flua.api.state import FIRST_RUNTIME_ID
from flua.engine import LuaEngine

REPO_ROOT = Path(__file__).resolve().parent.parent

SEED = {
    "devices": [
        {
            "id": 10,
            "name": "lamp",
            "type": "com.fibaro.binarySwitch",
            "properties": {"value": False},
            "roomID": 1,
        },
        {
            "id": 20,
            "name": "motion",
            "type": "com.fibaro.binarySensor",
            "properties": {"value": False},
            "parentId": 10,
        },
    ],
    "rooms": [{"id": 1, "name": "Living Room"}],
    "scenes": [{"id": 5, "name": "Evening"}],
    "globalVariables": {"night": {"value": "false"}, "plain": "hello"},
}


@pytest.fixture
def api() -> Api:
    return Api(seed=SEED)


# -- devices ----------------------------------------------------------------


def test_devices_list(api: Api) -> None:
    data, status = api.dispatch("GET", "/devices")
    assert status == 200
    assert [d["id"] for d in data] == [1, 10, 20]  # the HC3 + the seed


def test_devices_query_filters(api: Api) -> None:
    data, status = api.dispatch("GET", "/devices?type=com.fibaro.binarySensor")
    assert status == 200 and [d["id"] for d in data] == [20]

    # isTypeOf follows the inheritance chain (live-verified HC3 finding):
    # binarySwitch IS-A actor IS-A device, binarySensor IS-A sensor IS-A
    # device — ancestor filters match along the chain, type= stays exact
    data, _ = api.dispatch("GET", "/devices?isTypeOf=com.fibaro.sensor")
    assert [d["id"] for d in data] == [20]
    data, _ = api.dispatch("GET", "/devices?isTypeOf=com.fibaro.actor")
    assert [d["id"] for d in data] == [10]
    data, _ = api.dispatch("GET", "/devices?isTypeOf=com.fibaro.device")
    assert [d["id"] for d in data] == [10, 20]  # every chain ends at device
    data, _ = api.dispatch("GET", "/devices?isTypeOf=com.fibaro.motionSensor")
    assert data == []  # motionSensor is BELOW both — no ancestor match
    data, _ = api.dispatch("GET", "/devices?type=com.fibaro.sensor")
    assert data == []  # type= stays exact

    data, _ = api.dispatch("GET", "/devices?parentId=10")
    assert [d["id"] for d in data] == [20]

    data, _ = api.dispatch("GET", "/devices?visible=false")
    assert data == []

    data, _ = api.dispatch("GET", "/devices?roomID=1")
    assert [d["id"] for d in data] == [10]

    data, _ = api.dispatch("GET", "/devices?name=lamp")
    assert [d["id"] for d in data] == [10]

    # case-insensitive, like the HC3 (observed: "Wake on LAN" hit "Wake on Lan")
    data, _ = api.dispatch("GET", "/devices?name=LAMP")
    assert [d["id"] for d in data] == [10]

    data, _ = api.dispatch("GET", "/devices?name=nomatch")
    assert data == []

    # ?property=[name,value]: the value is stringified (Lua-style: true/false)
    data, _ = api.dispatch("GET", "/devices?property=[value,false]")
    assert [d["id"] for d in data] == [10, 20]  # both seeded devices hold value=false

    data, _ = api.dispatch("GET", "/devices?property=[value,true]")
    assert data == []

    data, _ = api.dispatch("GET", "/devices?property=[value,False]")  # string compare
    assert data == []

    data, _ = api.dispatch("GET", "/devices?property=[nosuchprop,1]")
    assert data == []

    # names containing '&': the HC3 cannot match them at all (verified live:
    # both the encoded and the raw form return 0 — the controller re-splits
    # on the decoded '&', leaving a trailing-space name). flua matches the
    # encoded form correctly — a deliberate, documented difference.
    dev, _ = api.dispatch(
        "POST",
        "/devices",
        {"name": "Thermostat & Heating Zone", "type": "com.fibaro.setPointForwarder"},
    )
    data, _ = api.dispatch("GET", "/devices?name=Thermostat%20%26%20Heating%20Zone")
    assert [d["id"] for d in data] == [dev["id"]]
    # ... and the divergence is called out: a warning rides the pump
    assert any(
        e.get("level") == "warning" and "&" in e.get("text", "")
        for e in api.emitted
    )


def test_devices_query_interface_sees_qa_devices(api: Api) -> None:
    api.register_qa(5000, "qa", None, {"value": True})
    data, status = api.dispatch("GET", "/devices?interface=quickApp")
    assert status == 200 and [d["id"] for d in data] == [5000]


def test_device_get_and_missing(api: Api) -> None:
    data, status = api.dispatch("GET", "/devices/10")
    assert status == 200
    assert data["name"] == "lamp"
    assert data["properties"]["value"] is False
    assert api.dispatch("GET", "/devices/99") == (None, 404)
    assert api.dispatch("GET", "/devices/abc") == (None, 404)


def test_device_update(api: Api) -> None:
    assert api.dispatch("PUT", "/devices/10", {"name": "lamp2", "visible": False}) == (
        None,
        204,
    )
    data, _ = api.dispatch("GET", "/devices/10")
    assert data["name"] == "lamp2"
    assert data["visible"] is False
    # only name/visible/enabled/roomID (+ a merged properties dict) are
    # updatable; everything else 400s
    status = api.dispatch("PUT", "/devices/10", {"type": "com.fibaro.x"})[1]
    assert status == 400
    # properties merge: only the given keys change, the rest stay
    assert api.dispatch(
        "PUT", "/devices/10", {"properties": {"value": True, "extra": 1}}
    ) == (None, 204)
    data, _ = api.dispatch("GET", "/devices/10")
    assert data["properties"]["value"] is True
    assert data["properties"]["extra"] == 1
    assert api.dispatch("PUT", "/devices/10", {"properties": "nope"})[1] == 400
    assert api.dispatch("PUT", "/devices/10", {"roomID": 220}) == (None, 204)
    assert api.dispatch("PUT", "/devices/99", {"name": "x"}) == (None, 404)


def test_device_property_put(api: Api) -> None:
    # the device-route properties PUT (the restarting channel)
    assert api.dispatch("PUT", "/devices/10/properties/value", {"value": True}) == (
        None,
        204,
    )
    data, status = api.dispatch("GET", "/devices/10/properties/value")
    assert status == 200 and data["value"] is True and isinstance(data["modified"], int)
    assert api.dispatch("PUT", "/devices/10/properties/value", {"nope": 1}) == (None, 400)
    assert api.dispatch("PUT", "/devices/99/properties/value", {"value": 1}) == (None, 404)


def test_device_delete(api: Api) -> None:
    assert api.dispatch("DELETE", "/devices/20") == (None, 200)  # the HC3's answer
    assert api.dispatch("GET", "/devices/20") == (None, 404)
    assert api.dispatch("DELETE", "/devices/20") == (None, 404)


def test_device_property_get(api: Api) -> None:
    # the HC3 envelope — pinned by a live capture:
    # docs/feedback/hc3_property_endpoint_capture.md — scalars AND objects
    # come back as {value, modified}; a missing property is 404/null
    data, status = api.dispatch("GET", "/devices/10/properties/value")
    assert status == 200 and data["value"] is False and isinstance(data["modified"], int)
    assert api.dispatch("GET", "/devices/10/properties/nope") == (None, 404)
    assert api.dispatch("GET", "/devices/99/properties/value") == (None, 404)


def test_responses_are_copies(api: Api) -> None:
    data, _ = api.dispatch("GET", "/devices/10")
    data["properties"]["value"] = True
    again, _ = api.dispatch("GET", "/devices/10")
    assert again["properties"]["value"] is False


# -- plugins ------------------------------------------------------------------


def test_variables_status_contract(api: Api) -> None:
    api.register_qa(5000, "qa", None, {})
    # PUT on a missing variable -> 404 (quickapp.lua then POSTs to create it)
    assert api.dispatch("PUT", "/plugins/5000/variables/k", {"name": "k", "value": "v"}) == (
        None,
        404,
    )
    var, status = api.dispatch("POST", "/plugins/5000/variables", {"name": "k", "value": "v"})
    assert status == 201 and var["name"] == "k" and var["value"] == "v"
    assert api.dispatch(
        "PUT", "/plugins/5000/variables/k", {"name": "k", "value": "v2", "isHidden": True}
    ) == (None, 204)
    var, status = api.dispatch("GET", "/plugins/5000/variables/k")
    assert status == 200 and var["value"] == "v2" and var["isHidden"] is True
    assert api.dispatch("DELETE", "/plugins/5000/variables/k") == (None, 204)
    assert api.dispatch("GET", "/plugins/5000/variables/k") == (None, 404)


def test_variables_name_format(api: Api) -> None:
    # the HC3 enforces [A-Za-z][A-Za-z0-9_]* on variable names (a POST with
    # a bad name fails 400) — flua mirrors it so QAs break the same way
    api.register_qa(5000, "qa", None, {})
    err, status = api.dispatch(
        "POST", "/plugins/5000/variables", {"name": "bad-name", "value": "1"}
    )
    assert status == 400 and err["reason"] == "WRONG_TYPE"
    # digits and underscores are fine after the leading letter
    var, status = api.dispatch("POST", "/plugins/5000/variables", {"name": "a1_b", "value": "1"})
    assert status == 201 and var["name"] == "a1_b"
    # PUT validates the path key and the body name
    err, status = api.dispatch(
        "PUT", "/plugins/5000/variables/bad-key", {"name": "bad-key", "value": "1"}
    )
    assert status == 400 and err["reason"] == "WRONG_TYPE"
    err, status = api.dispatch(
        "PUT", "/plugins/5000/variables/a1_b", {"name": "bad name", "value": "2"}
    )
    assert status == 400 and err["reason"] == "WRONG_TYPE"
    assert api.dispatch("GET", "/plugins/5000/variables/a1_b")[1] == 200


def test_variables_hc3_ids_route_through_helper_bridge(api: Api) -> None:
    # HC3-namespace ids (< 5000) in online mode: the variables endpoints
    # the controller refuses to external REST callers go through the
    # FluaHelper bridge; the list still rides the REST transport
    bridge_calls: list[tuple[str, str]] = []
    rest_calls: list[tuple[str, str]] = []

    class FakeRemote:
        base_url = "http://hc3/"

        def request(self, method: str, path: str, query=None, body=None, version=None):
            rest_calls.append((method, path))
            return None, 500  # the real HC3 refuses these externally

    def fake_bridge(method: str, path: str, body):
        bridge_calls.append((method, path))
        return {"name": "x", "value": "1", "isHidden": False}, 200

    api._remote = FakeRemote()  # type: ignore[attr-defined]
    api._helper_bridge = fake_bridge  # type: ignore[attr-defined]
    var, status = api.dispatch("GET", "/plugins/4357/variables/x", None)
    assert status == 200 and var["value"] == "1"
    api.dispatch("PUT", "/plugins/4357/variables/x", {"name": "x", "value": "2"})
    api.dispatch("POST", "/plugins/4357/variables", {"name": "y", "value": "2"})
    api.dispatch("DELETE", "/plugins/4357/variables/x", None)
    assert bridge_calls == [
        ("GET", "/plugins/4357/variables/x"),
        ("PUT", "/plugins/4357/variables/x"),
        ("POST", "/plugins/4357/variables"),
        ("DELETE", "/plugins/4357/variables/x"),
    ]
    # the list endpoint works over REST (and keeps the REST array shape)
    assert api.dispatch("GET", "/plugins/4357/variables") == (None, 500)
    assert rest_calls == [("GET", "/plugins/4357/variables")]
    # emulated ids (>= 5000) never leave the sim
    assert api.dispatch("GET", "/plugins/5000/variables/x") == (None, 404)
    assert rest_calls == [("GET", "/plugins/4357/variables")]


def test_variables_proxy_devices_route_to_the_helper_bridge(api: Api) -> None:
    # proxy QAs own their variable state on the controller (it survives
    # flua reruns — plua behavior): the whole variables surface routes
    # through the helper bridge, and the sim shadow must not decide
    # existence (a fresh shadow is empty even when the HC3 has the key)
    bridge_calls: list[tuple[str, str]] = []
    rest_calls: list[tuple[str, str]] = []

    class FakeRemote:
        base_url = "http://hc3/"

        def request(self, method: str, path: str, query=None, body=None, version=None):
            rest_calls.append((method, path))
            return None, 500

    def fake_bridge(method: str, path: str, body):
        bridge_calls.append((method, path))
        return {"name": "x", "value": "hc3", "isHidden": False}, 200

    api._remote = FakeRemote()  # type: ignore[attr-defined]
    api._helper_bridge = fake_bridge  # type: ignore[attr-defined]
    api.register_qa(777, "proxy", None, {}, proxy=True)
    api.state.mark_proxy(777)  # the engine marks proxy QAs when they start
    api.state.register_proxy_child({"id": 778, "name": "kid"})

    var, status = api.dispatch("GET", "/plugins/777/variables/x", None)
    assert status == 200 and var["value"] == "hc3"
    api.dispatch("PUT", "/plugins/777/variables/x", {"name": "x", "value": "2"})
    api.dispatch("POST", "/plugins/777/variables", {"name": "y", "value": "2"})
    api.dispatch("GET", "/plugins/777/variables")
    # the shadow mirrors successful writes (like property updates do) —
    # silently, without a sim-side refreshState event
    shadow = api.state.plugin_variables[777]
    assert {k: v["value"] for k, v in shadow.items()} == {"x": "2", "y": "2"}
    assert api.emitted == []
    api.dispatch("DELETE", "/plugins/777/variables/x", None)
    api.dispatch("DELETE", "/plugins/777/variables", None)
    assert api.state.plugin_variables[777] == {}
    # a proxy CHILD's variables go to the controller too (QwikChild keeps
    # its state in child variables and recreates the child from it)
    api.dispatch("GET", "/plugins/778/variables/class", None)
    assert bridge_calls == [
        ("GET", "/plugins/777/variables/x"),
        ("PUT", "/plugins/777/variables/x"),
        ("POST", "/plugins/777/variables"),
        ("GET", "/plugins/777/variables"),
        ("DELETE", "/plugins/777/variables/x"),
        ("DELETE", "/plugins/777/variables"),
        ("GET", "/plugins/778/variables/class"),
    ]
    assert rest_calls == []  # the REST transport is never hit
    # non-proxy emulated ids stay in the sim
    api.register_qa(5000, "qa", None, {})
    api.dispatch("POST", "/plugins/5000/variables", {"name": "z", "value": "1"})
    assert bridge_calls[-1] == ("GET", "/plugins/778/variables/class")
    assert api.dispatch("GET", "/plugins/5000/variables/z")[1] == 200


def test_variables_offline_only_emulated(api: Api) -> None:
    api.register_qa(5000, "qa", None, {})
    api.dispatch("POST", "/plugins/5000/variables", {"name": "x", "value": "1"})
    assert api.dispatch("GET", "/plugins/5000/variables/x")[1] == 200
    # no remote backend: the HC3 namespace is out of reach
    assert api.dispatch("GET", "/plugins/4357/variables/x") == (None, 404)
    assert api.dispatch("PUT", "/plugins/4357/variables/x", {"name": "x", "value": "1"}) == (
        None,
        404,
    )


def test_variables_list_and_clear(api: Api) -> None:
    api.register_qa(5000, "qa", None, {})
    api.dispatch("POST", "/plugins/5000/variables", {"name": "b", "value": "2"})
    api.dispatch("POST", "/plugins/5000/variables", {"name": "a", "value": "1"})
    data, status = api.dispatch("GET", "/plugins/5000/variables")
    assert status == 200 and [v["name"] for v in data] == ["a", "b"]
    assert api.dispatch("DELETE", "/plugins/5000/variables") == (None, 204)
    assert api.dispatch("GET", "/plugins/5000/variables") == ([], 200)


def test_plugin_routes_reject_non_plugins(api: Api) -> None:
    assert api.dispatch("GET", "/plugins/10") == (None, 404)
    assert api.dispatch("GET", "/plugins/99/variables") == (None, 404)
    # variables serve any existing device (empty for non-QAs — dev/apitest
    # reads them on device 1), but unknown devices still 404
    data, status = api.dispatch("GET", "/plugins/10/variables")
    assert status == 200 and data == []
    api.register_qa(5000, "qa", None, {})
    data, status = api.dispatch("GET", "/plugins/5000")
    assert status == 200 and data["name"] == "qa"


def test_create_child_device(api: Api) -> None:
    api.register_qa(5000, "qa", None, {})
    child, status = api.dispatch(
        "POST",
        "/plugins/createChildDevice",
        {
            "name": "light",
            "type": "com.fibaro.binarySwitch",
            "parentId": 5000,
            "initialProperties": {"value": False},
            "initialInterfaces": ["light"],
        },
    )
    assert status == 200  # the HC3 returns 200 (spec: 200/400/500)
    assert child["id"] >= FIRST_RUNTIME_ID
    assert child["parentId"] == 5000
    assert child["properties"]["value"] is False
    assert child["interfaces"] == ["light"]
    children, _ = api.dispatch("GET", "/devices?parentId=5000")
    assert [d["id"] for d in children] == [child["id"]]
    # unknown parent
    assert api.dispatch("POST", "/plugins/createChildDevice", {"name": "x", "parentId": 9999}) == (
        None,
        404,
    )


def test_update_property(api: Api) -> None:
    api.register_qa(5000, "qa", None, {})
    assert api.dispatch(
        "POST",
        "/plugins/updateProperty",
        {"deviceId": 5000, "propertyName": "value", "value": True},
        qa_id=5000,
    ) == (None, 204)
    data, _ = api.dispatch("GET", "/devices/5000")
    assert data["properties"]["value"] is True
    # other callers are rejected (the HC3 answers 400 externally — live-
    # verified 5.221): only the device's own QA updates its properties
    assert api.dispatch(
        "POST", "/plugins/updateProperty", {"deviceId": 5000, "propertyName": "v", "value": 1}
    ) == (None, 400)
    assert api.dispatch(
        "POST", "/plugins/updateProperty", {"deviceId": 9999, "propertyName": "v", "value": 1}
    ) == (None, 404)


def test_update_view(api: Api) -> None:
    api.register_qa(5000, "qa", None, {})
    assert api.dispatch(
        "POST",
        "/plugins/updateView",
        {"deviceId": 5000, "componentName": "btn", "propertyName": "text", "newValue": "on"},
    ) == (None, 204)
    data, _ = api.dispatch("GET", "/devices/5000")
    assert data["view"]["btn"]["text"] == "on"


def test_update_view_never_aliases_one_object_into_two_state_paths(api: Api) -> None:
    # the updateView payload's newValue once landed as the SAME Python object
    # in both device.view and properties.uiView — lupa's table_from dedup
    # broke on that alias ('lost reference', flua-bug-updateView-alias.md)
    api.register_qa(
        5000,
        "qa",
        None,
        {
            "uiView": [
                {
                    "label": "row",
                    "components": [
                        {"select": "sel", "name": "sel", "options": [{"text": "a"}]}
                    ],
                }
            ]
        },
    )
    new_value = [{"text": "x"}, {"text": "y"}]
    assert api.dispatch(
        "POST",
        "/plugins/updateView",
        {
            "deviceId": 5000,
            "componentName": "sel",
            "propertyName": "options",
            "newValue": new_value,
        },
    ) == (None, 204)
    device = api.state.devices[5000]
    view_options = device["view"]["sel"]["options"]
    ui_options = device["properties"]["uiView"][0]["components"][0]["options"]
    assert view_options == new_value and ui_options == new_value
    assert view_options is not ui_options  # independent copies, no alias


def test_update_view_source_remaps_to_image_url(api: Api) -> None:
    # the HC3's updateView takes 'source' for an image element's picture (its
    # legacy property name — live-verified on a real 5.221 HC3); the sim
    # remaps it to the url the viewer reads
    api.register_qa(
        5000,
        "qa",
        None,
        {
            "uiView": [
                {
                    "type": "horizontal",
                    "components": [
                        {"image": "art", "name": "art", "type": "image", "url": "old.png"}
                    ],
                }
            ]
        },
    )
    assert api.dispatch(
        "POST",
        "/plugins/updateView",
        {
            "deviceId": 5000,
            "componentName": "art",
            "propertyName": "source",
            "newValue": "new.png",
        },
    ) == (None, 204)
    device = api.state.devices[5000]
    assert device["view"]["art"] == {"url": "new.png"}
    assert device["properties"]["uiView"][0]["components"][0]["url"] == "new.png"
    assert "source" not in device["view"]["art"]
    assert "source" not in device["properties"]["uiView"][0]["components"][0]
    # a non-image element keeps the property verbatim
    api.register_qa(5001, "qa2", None, {
        "uiView": [{"type": "horizontal", "components": [
            {"label": "lbl", "name": "lbl", "type": "label", "text": "x"}]}]
    })
    assert api.dispatch(
        "POST",
        "/plugins/updateView",
        {"deviceId": 5001, "componentName": "lbl", "propertyName": "source", "newValue": "y"},
    ) == (None, 204)
    assert api.state.devices[5001]["view"]["lbl"] == {"source": "y"}


def test_get_view_returns_layout_with_live_values(api: Api) -> None:
    # GET /plugins/getView?id=... — the legacy $jason layout with the
    # updateView state merged in, like the HC3 UI serves it (user code parses
    # the layout to read label texts and element values)
    api.register_qa(
        5000,
        "qa",
        None,
        {
            "viewLayout": {
                "$jason": {
                    "body": {
                        "sections": {
                            "items": [
                                {
                                    "type": "vertical",
                                    "components": [
                                        {"type": "label", "name": "lbl", "text": "Static"},
                                        {"type": "button", "name": "btn", "text": "Go"},
                                    ],
                                }
                            ]
                        }
                    }
                }
            }
        },
    )
    api.dispatch(
        "POST",
        "/plugins/updateView",
        {"deviceId": 5000, "componentName": "lbl", "propertyName": "text", "newValue": "Live!"},
    )
    data, status = api.dispatch("GET", "/plugins/getView?id=5000")
    assert status == 200
    items = data["$jason"]["body"]["sections"]["items"]
    by_name = {c["name"]: c for c in items[0]["components"]}
    assert by_name["lbl"]["text"] == "Live!"  # the updateView value, merged
    assert by_name["btn"]["text"] == "Go"  # untouched elements stay static
    # errors: unknown id, missing id
    assert api.dispatch("GET", "/plugins/getView?id=9999") == (None, 404)
    assert api.dispatch("GET", "/plugins/getView") == (None, 400)


def test_update_interfaces(api: Api) -> None:
    api.register_qa(5000, "qa", None, {})
    assert api.dispatch(
        "POST", "/plugins/interfaces", {"action": "add", "deviceId": 5000, "interfaces": ["power"]}
    ) == (None, 204)
    data, _ = api.dispatch("GET", "/devices/5000")
    assert "power" in data["interfaces"]
    assert api.dispatch(
        "POST",
        "/plugins/interfaces",
        {"action": "remove", "deviceId": 5000, "interfaces": ["power"]},
    ) == (None, 204)
    data, _ = api.dispatch("GET", "/devices/5000")
    assert "power" not in data["interfaces"]


def test_update_interfaces_applies_schema_semantics(api: Api) -> None:
    # ADR 0014: adding an interface brings its properties (at their
    # defaults) and action metadata; removing drops them again
    api.register_qa(5000, "qa", "com.fibaro.binarySwitch", {})
    data, _ = api.dispatch("GET", "/devices/5000")
    assert "autoTurnOff" in data["interfaces"]  # the type declares it
    assert data["properties"]["autoOffTimestamp"] == 0  # interface defaults
    assert data["properties"]["autoOffDefaultTime"] == 900
    assert data["actions"]["setAutoOff"] == 3
    # removing the type's own interface drops the interface-owned
    # properties and action metadata
    assert api.dispatch(
        "POST",
        "/plugins/interfaces",
        {"action": "remove", "deviceId": 5000, "interfaces": ["autoTurnOff"]},
    ) == (None, 204)
    data, _ = api.dispatch("GET", "/devices/5000")
    assert "autoTurnOff" not in data["interfaces"]
    assert "autoOffTimestamp" not in data["properties"]
    assert "setAutoOff" not in data["actions"]
    # re-adding restores the defaults
    assert api.dispatch(
        "POST",
        "/plugins/interfaces",
        {"action": "add", "deviceId": 5000, "interfaces": ["autoTurnOff"]},
    ) == (None, 204)
    data, _ = api.dispatch("GET", "/devices/5000")
    assert data["properties"]["autoOffTimestamp"] == 0
    # an unknown interface stays the ADR 0012 plumbing: stored, no semantics
    assert api.dispatch(
        "POST",
        "/plugins/interfaces",
        {"action": "add", "deviceId": 5000, "interfaces": ["nonsenseIface"]},
    ) == (None, 204)
    data, _ = api.dispatch("GET", "/devices/5000")
    assert "nonsenseIface" in data["interfaces"]


def test_plugin_restart_is_simulated(api: Api) -> None:
    assert api.dispatch("POST", "/plugins/restart", {"deviceId": 10}) == (None, 204)


# -- system -------------------------------------------------------------------


def test_global_variables(api: Api) -> None:
    data, status = api.dispatch("GET", "/globalVariables/night")
    assert status == 200 and data["value"] == "false"
    assert api.dispatch("GET", "/globalVariables/missing") == (None, 404)
    var, status = api.dispatch(
        "PUT", "/globalVariables/night", {"value": True, "invokeScenes": True}
    )
    assert status == 200 and var["value"] == "True"
    # the real HC3 404s a PUT on a missing variable — create is a POST
    assert api.dispatch("PUT", "/globalVariables/new", {"value": 42}) == (None, 404)
    data, _ = api.dispatch("GET", "/globalVariables")
    assert [v["name"] for v in data] == ["night", "plain"]


def test_global_variable_create(api: Api) -> None:
    # POST /globalVariables — the real HC3's create call (the body carries
    # the name; a nameless body is a bad request)
    var, status = api.dispatch("POST", "/globalVariables", {"name": "FLUA", "value": "1"})
    assert status == 201
    assert var["name"] == "FLUA" and var["value"] == "1"
    assert var["readOnly"] is False and var["isEnum"] is False and var["enumValues"] == []
    assert abs(var["modified"] - int(time.time())) <= 2  # stamped with now
    got, status = api.dispatch("GET", "/globalVariables/FLUA")
    assert status == 200 and got["value"] == "1"
    assert api.dispatch("POST", "/globalVariables", {"value": "1"})[1] == 400
    # the name-format rule (the HC3's WRONG_TYPE answer) — same pattern as
    # QA variable names
    assert api.dispatch("POST", "/globalVariables", {"name": "bad-name", "value": "1"})[1] == 400
    # creating over an existing variable is a conflict — and the value stays
    assert api.dispatch("POST", "/globalVariables", {"name": "FLUA", "value": "2"})[1] == 409
    got, _ = api.dispatch("GET", "/globalVariables/FLUA")
    assert got["value"] == "1"
    data, _ = api.dispatch("GET", "/globalVariables")
    assert [v["name"] for v in data] == ["FLUA", "night", "plain"]


def test_global_variable_events(api: Api) -> None:
    # create/change/delete emit the corresponding refreshStates events (the
    # real HC3's GlobalVariableAdded/Changed/RemovedEvent shapes) — and an
    # unchanged PUT stays silent, like device property events
    api.dispatch("POST", "/globalVariables", {"name": "GV", "value": "1"})
    api.dispatch("PUT", "/globalVariables/GV", {"value": "2"})
    api.dispatch("PUT", "/globalVariables/GV", {"value": "2"})  # no change
    # deleting an absent variable is fine on the HC3 (idempotent, 200)
    assert api.dispatch("DELETE", "/globalVariables/missing")[1] == 200
    api.dispatch("DELETE", "/globalVariables/GV")
    events = [entry for _, entry in api.state.events]
    assert [e["type"] for e in events] == [
        "GlobalVariableAddedEvent",
        "GlobalVariableChangedEvent",
        "GlobalVariableRemovedEvent",
    ]
    assert events[0]["data"] == {"variableName": "GV", "value": "1"}
    assert events[1]["data"] == {"variableName": "GV", "oldValue": "1", "newValue": "2"}
    assert events[2]["data"] == {"variableName": "GV"}
    for entry in events:
        # the lighter global-event envelope: no objects/sourceId
        assert entry["sourceType"] == "system"
        assert "objects" not in entry and "sourceId" not in entry


@pytest.mark.asyncio
async def test_post_refresh_event_fakes_events(tmp_path, capsys) -> None:
    # _FLUA.postRefreshEvent: fake refreshStates events to debug reactive
    # QAs — they reach subscribers, the api feed, and DevicePropertyUpdated-
    # events update the shadowed device like a mirrored real-HC3 event
    script = tmp_path / "fake.lua"
    script.write_text(
        "local sub = RefreshStateSubscriber()\n"
        "sub:subscribe(function(e) return true end, "
        "function(e) print('EV', e.type, e.data and e.data.property) end)\n"
        "sub:run()\n"
        "function QuickApp:onInit()\n"
        "  _FLUA.postRefreshEvent{type='AlarmStateChangedEvent', data={id=45, armed=false}}\n"
        "  _FLUA.postRefreshEvent{type='DevicePropertyUpdatedEvent', "
        "data={id=_FLUA.qaId, property='value', newValue=true}}\n"
        "  setTimeout(function()\n"
        "    local feed = api.get('/refreshStates?last=0')\n"
        "    local n = 0\n"
        "    for _, e in ipairs(feed.events or {}) do\n"
        "      if e.type == 'AlarmStateChangedEvent' then n = n + 1 end\n"
        "    end\n"
        "    local dev = api.get('/devices/' .. _FLUA.qaId)\n"
        "    print('FEED', n, dev.properties.value)\n"
        "    exit(0)\n"
        "  end, 50)\n"
        "end\n"
    )
    engine = LuaEngine()
    await engine.start()
    try:
        engine.start_qa(str(script), None, {}, str(script))
        await asyncio.sleep(0.4)
    finally:
        await engine.stop()
    out = capsys.readouterr().out
    assert "EV AlarmStateChangedEvent" in out
    assert "EV DevicePropertyUpdatedEvent value" in out
    assert "FEED 1 true" in out  # the feed holds the fake; the shadow updated


@pytest.mark.asyncio
async def test_global_variable_events_reach_subscribers(tmp_path, capsys) -> None:
    # the events ride the pump: a RefreshStateSubscriber sees them
    script = tmp_path / "gv.lua"
    script.write_text(
        "local sub = RefreshStateSubscriber()\n"
        "sub:subscribe(function(e) return true end, "
        "function(e) print('EV', e.type, e.data and e.data.variableName) end)\n"
        "sub:run()\n"
        "function QuickApp:onInit()\n"
        "  api.post('/globalVariables', {name='SUBGV', value='0'})\n"
        "  fibaro.setGlobalVariable('SUBGV', 'x')\n"
        "  fibaro.setGlobalVariable('SUBGV', 'y')\n"
        "  fibaro.deleteGlobalVariable('SUBGV')\n"
        "end\n"
    )
    engine = LuaEngine()
    await engine.start()
    try:
        engine.start_qa(str(script), None, {}, str(script))
        await asyncio.sleep(0.3)
    finally:
        await engine.stop()
    out = capsys.readouterr().out
    assert "EV GlobalVariableChangedEvent SUBGV" in out
    assert "EV GlobalVariableRemovedEvent SUBGV" in out


@pytest.mark.asyncio
async def test_warn_directive_logs_api_error_codes(tmp_path, capsys) -> None:
    # --%%warn:true: api error codes are easy to ignore — the emulator logs
    # them so the developer notices
    script = tmp_path / "w.lua"
    script.write_text(
        "--%%warn:true\n"
        "-- --------------- EOH ---------------\n"
        "function QuickApp:onInit()\n"
        "  api.get('/notAnEndpoint')\n"
        "  api.post('/alsoMissing', {name='x'})\n"
        "  print('DONE')\n"
        "end\n"
    )
    engine = LuaEngine()
    await engine.start()
    try:
        qa_id, err = engine.load_qa_file(str(script))
        assert err is None, err
        await asyncio.sleep(0.3)
    finally:
        await engine.stop()
    out = capsys.readouterr().out
    # flua's own format: a [FLUA] level column + the QA tag (name+id)
    assert "api GET /notAnEndpoint -> 404" in out
    assert "[FLUA" in out and "[w5000]" in out
    assert "api POST /alsoMissing -> 404" in out
    assert "DONE" in out  # warnings don't stop the QA


@pytest.mark.asyncio
async def test_warn_directive_off_by_default(tmp_path, capsys) -> None:
    # without --%%warn the error codes stay silent, like on the HC3
    script = tmp_path / "w.lua"
    script.write_text(
        "function QuickApp:onInit()\n  api.get('/notAnEndpoint')\n  print('DONE')\nend\n"
    )
    engine = LuaEngine()
    await engine.start()
    try:
        engine.start_qa(str(script), None, {}, str(script))
        await asyncio.sleep(0.3)
    finally:
        await engine.stop()
    out = capsys.readouterr().out
    assert "-> 404" not in out
    assert "DONE" in out


@pytest.mark.asyncio
async def test_print_of_api_error_shows_status(tmp_path, capsys) -> None:
    # print(api.post(...)) on an unknown endpoint returns (nil, status); a nil
    # first arg must not blank the QA log message (logStr used to drop it)
    script = tmp_path / "p.lua"
    script.write_text(
        "print(api.post('/notAnEndpoint', {name='FLUA', value='1'}))\n"
        "print(api.post('/globalVariables', {name='FLUA', value='1'}))\n"
        "local v = api.get('/globalVariables/FLUA')\n"
        "print('MOD', v.modified == os.time())\n"  # stamped with virtual now
    )
    engine = LuaEngine()
    await engine.start()
    try:
        engine.start_qa(str(script), None, {}, str(script))
        await asyncio.sleep(0.4)
    finally:
        await engine.stop()
    out = capsys.readouterr().out
    # unknown routes answer 501 in the QA context (the HC3's local layer —
    # live-verified 5.221); the status must print, not be blanked
    assert "nil 501" in out
    assert " 201" in out  # the create call's status prints beside the table
    assert "MOD true" in out  # modified == os.time() (the virtual clock)


def test_rooms(api: Api) -> None:
    data, status = api.dispatch("GET", "/rooms")
    assert status == 200 and data[0]["name"] == "Living Room"
    room, status = api.dispatch("GET", "/rooms/1")
    assert status == 200 and room["id"] == 1
    # the HC3 always has the default room, id 219
    default, status = api.dispatch("GET", "/rooms/219")
    assert status == 200 and default["name"] == "Default room"
    assert default["sectionID"] == 219
    assert any(r["id"] == 219 for r in data)
    # and the default section, also 219 — rooms without an explicit section
    # land there (the seeded Living Room has no sectionID)
    sections, status = api.dispatch("GET", "/sections")
    assert status == 200
    assert any(s["id"] == 219 and s["name"] == "Default section" for s in sections)
    section, status = api.dispatch("GET", "/sections/219")
    assert status == 200 and section["id"] == 219
    assert room.get("sectionID") == 219
    assert api.dispatch("GET", "/rooms/99") == (None, 404)


# -- routing --------------------------------------------------------------------


def test_unknown_paths_are_404(api: Api) -> None:
    assert api.dispatch("GET", "/energy/consumption/summary") == (None, 404)  # M3
    assert api.dispatch("PATCH", "/devices/10") == (None, 404)
    assert api.dispatch("GET", "/no/such/endpoint") == (None, 404)


# -- integration: QAs through the engine ---------------------------------------


@pytest.mark.asyncio
async def test_qa_uses_api_offline(tmp_path, capsys) -> None:
    a = tmp_path / "a.lua"
    a.write_text(
        "local MYID\n"
        "function QuickApp:onInit()\n"
        "  MYID = self.id\n"
        "  self:internalStorageSet('k', 'v', false)\n"
        "end\n"
        "setTimeout(function()\n"
        "  local var = api.get('/plugins/'..MYID..'/variables/k')\n"
        "  print('VAR', var.value, fibaro.getGlobalVariable('night'))\n"
        "end, 20)\n"
    )
    b = tmp_path / "b.lua"
    b.write_text(
        "setTimeout(function()\n"
        "  local dev = api.get('/devices/5000')\n"
        "  print('DEV', dev.name)\n"
        "end, 30)\n"
    )
    engine = LuaEngine(seed=SEED)
    await engine.start()
    try:
        engine.start_qa(str(a), None, {}, str(a))
        engine.start_qa(str(b), None, {}, str(b))
        await asyncio.sleep(0.4)
    finally:
        await engine.stop()
    out = capsys.readouterr().out
    assert "VAR v false" in out
    assert "DEV a" in out


@pytest.mark.asyncio
async def test_scalar_debug_config_does_not_break_api_bridge(tmp_path, capsys) -> None:
    # regression: --%%debug:true used to leave a plain bool in the engine
    # config, and the api.debug log guard crashed dict-style .get() on it —
    # killing every QA right after onInit (initChildDevices calls api.get)
    script = tmp_path / "dbg.lua"
    script.write_text(
        "function QuickApp:onInit()\n"
        "  local dev = api.get('/devices/'..self.id)\n"
        "  print('DBG', dev.name)\n"
        "end\n"
    )
    engine = LuaEngine(config={"debug": True})  # the shape --%%debug:true used to produce
    await engine.start()
    try:
        engine.start_qa(str(script), None, {}, str(script))
        await asyncio.sleep(0.3)
    finally:
        await engine.stop()
    assert "DBG" in capsys.readouterr().out


def test_cli_seed_offline(tmp_path) -> None:
    script = tmp_path / "gv.lua"
    script.write_text("print('GV', fibaro.getGlobalVariable('night'))\n")
    seed = tmp_path / "seed.json"
    seed.write_text(json.dumps({"globalVariables": {"night": "false"}}))
    result = subprocess.run(
        [sys.executable, "-m", "flua", "--api", "local", "--seed", str(seed), str(script)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "GV false" in result.stdout


def test_cli_api_remote_rejected(tmp_path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    result = subprocess.run(
        [sys.executable, "-m", "flua", "--api", "remote", "-e", "exit(0)"],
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


# -- M2: actions, events, scenes, alarms, refreshStates, profiles ---------------


def test_device_action_emits(api: Api) -> None:
    api.register_qa(5000, "qa", None, {})
    assert api.dispatch("POST", "/devices/5000/action/turnOn", {"args": [1, 2]}) == (None, 202)
    assert api.emitted[0] == {
        "type": "deviceAction",
        "id": 5000,
        "action": "turnOn",
        "args": [1, 2],
    }
    assert api.emitted[1]["type"] == "refreshStateEvent"
    assert api.emitted[1]["event"]["type"] == "DeviceActionRanEvent"


def test_device_action_without_args(api: Api) -> None:
    api.register_qa(5000, "qa", None, {})
    assert api.dispatch("POST", "/devices/5000/action/setValue") == (None, 202)
    assert api.emitted[0]["args"] == []


def test_device_action_missing_device(api: Api) -> None:
    assert api.dispatch("POST", "/devices/99/action/turnOn", {}) == (None, 404)
    assert api.emitted == []


def test_group_action(api: Api) -> None:
    api.register_qa(5000, "a", None, {})
    api.register_qa(5001, "b", None, {})
    data, status = api.dispatch(
        "POST", "/devices/groupAction/setValue", {"devices": [5000, 5001, 9999], "args": [True]}
    )
    assert status == 202
    assert data == {"devices": [5000, 5001]}
    actions = [m for m in api.emitted if m["type"] == "deviceAction"]
    assert [m["id"] for m in actions] == [5000, 5001]


def test_custom_event(api: Api) -> None:
    # firing an uncreated event still 204s — creation is explicit, but the
    # live HC3 does not error either (verified 5.221)
    assert api.dispatch("POST", "/customEvents/wakeup") == (None, 204)
    created, status = api.dispatch("POST", "/customEvents", {"name": "wakeup"})
    assert status == 201 and created["name"] == "wakeup"
    # creation does not fire; the explicit POST does
    assert api.emitted == []
    assert api.dispatch("POST", "/customEvents/wakeup") == (None, 204)
    assert api.emitted == [{"type": "customEvent", "name": "wakeup"}]
    assert api.state.custom_events == [{"name": "wakeup"}]
    data, _ = api.dispatch("GET", "/refreshStates")
    assert data["events"] == [{"type": "CustomEvent", "data": {"name": "wakeup"}}]


def test_custom_event_crud(api: Api) -> None:
    # POST duplicate -> 409; PUT renames/describes (404 unknown, 409
    # collision); DELETE removes; the GET publish endpoint fires too
    api.dispatch("POST", "/customEvents", {"name": "a", "userDescription": "x"})
    assert api.dispatch("POST", "/customEvents", {"name": "a"})[1] == 409
    assert api.dispatch("PUT", "/customEvents/nope", {"userDescription": "y"})[1] == 404
    updated, status = api.dispatch("PUT", "/customEvents/a", {"userDescription": "y"})
    assert status == 200 and updated["userDescription"] == "y"
    api.dispatch("POST", "/customEvents", {"name": "b"})
    assert api.dispatch("PUT", "/customEvents/a", {"name": "b"})[1] == 409
    assert api.dispatch("DELETE", "/customEvents/nope")[1] == 204  # idempotent
    assert api.dispatch("DELETE", "/customEvents/b") == (None, 204)
    assert [e["name"] for e in api.state.custom_events] == ["a"]
    # GET /customEvents/{name}/publish fires (the HC3's second endpoint);
    # unknown-but-valid names still answer 204
    assert api.dispatch("GET", "/customEvents/nope/publish")[1] == 204
    assert api.dispatch("GET", "/customEvents/a/publish") == (None, 204)
    assert api.emitted == [{"type": "customEvent", "name": "a"}]
    # invalid names: 400 on create, 501 on the name-parameter routes (the
    # HC3's handler quirk — verified live)
    assert api.dispatch("POST", "/customEvents", {"name": "bad-name"})[1] == 400
    assert api.dispatch("POST", "/customEvents/bad-name")[1] == 501
    assert api.dispatch("PUT", "/customEvents/bad-name", {"userDescription": "x"})[1] == 501
    assert api.dispatch("GET", "/customEvents/bad-name")[1] == 501
    assert api.dispatch("DELETE", "/customEvents/bad-name")[1] == 501


def test_misc_system_endpoints(api: Api) -> None:
    # the GET endpoints dev/apitest.lua exercises — empty results are fine
    assert (
        api.dispatch("POST", "/customEvents", {"name": "testEvent", "userDescription": "x"})[1]
        < 206
    )
    for url in (
        "/customEvents",
        "/customEvents/testEvent",
        "/iosDevices",
        "/home",
        "/debugMessages",
        "/weather",
        "/alarms/v1/devices",
        "/notificationCenter",
        "/profiles/1",
        "/icons",
        "/users",
        "/energy/devices",
        "/panels/location",
        "/panels/climate",
        "/panels/climate/1",
        "/panels/notifications",
        "/panels/family",
        "/panels/sprinklers",
        "/panels/humidity",
        "/panels/favoriteColors",
        "/panels/favoriteColors/v2",
        "/diagnostics",
        "/settings/info",
        "/plugins/1/variables",
    ):
        _data, status = api.dispatch("GET", url)
        assert status < 206, f"{url} -> {status}"
    # shapes worth pinning
    home, _ = api.dispatch("GET", "/home")
    assert home["hcName"] == "HC3"
    assert home["defaultSensors"] == {"temperature": 0, "humidity": 0, "light": 0}
    info, _ = api.dispatch("GET", "/settings/info")
    assert info["defaultRoomId"] == 219
    assert info["sunsetHour"].count(":") == 1
    assert info["serialNumber"] == "HC3-00000000"
    assert info["platform"] == "HC3"
    users, _ = api.dispatch("GET", "/users")
    assert users[0]["name"] == "admin"


def test_put_configures_sim_world_values() -> None:
    # a test QA can PUT /settings/info, /home and the location panel to
    # set up the simulated controller at run time
    api = Api()
    api.dispatch("PUT", "/settings/info", {"hcName": "Villa", "skin": "dark"})
    info, _ = api.dispatch("GET", "/settings/info")
    assert info["hcName"] == "Villa" and info["skin"] == "dark"
    # hcName IS device 1's name on the HC3
    dev1, _ = api.dispatch("GET", "/devices/1")
    assert dev1["name"] == "Villa"
    # the virtual-clock fields ignore PUTs (they stay computed)
    api.dispatch("PUT", "/settings/info", {"sunriseHour": "99:99", "date": "nope"})
    info, _ = api.dispatch("GET", "/settings/info")
    assert info["sunriseHour"] != "99:99"
    assert info["date"] != "nope"
    api.dispatch("PUT", "/home", {"fireAlarmTemperature": 70, "currency": "SEK"})
    home, _ = api.dispatch("GET", "/home")
    assert home["fireAlarmTemperature"] == 70 and home["currency"] == "SEK"
    api.dispatch("PUT", "/panels/location/219", {"name": "Summer house", "radius": 300})
    panels, _ = api.dispatch("GET", "/panels/location")
    assert panels[0]["name"] == "Summer house" and panels[0]["radius"] == 300
    # the panel's lat/long stay driven by the configured location
    api.dispatch("PUT", "/settings/location", {"latitude": 55.6, "longitude": 12.9})
    panels, _ = api.dispatch("GET", "/panels/location")
    assert panels[0]["latitude"] == 55.6
    # unknown panels 404
    assert api.dispatch("PUT", "/panels/location/999", {"name": "x"})[1] == 404
    # PUT /weather (flua extension): override any field, defaults fill in
    api.dispatch("PUT", "/weather", {"Temperature": -5, "WeatherCondition": "Snowy"})
    weather, _ = api.dispatch("GET", "/weather")
    assert weather["Temperature"] == -5 and weather["WeatherCondition"] == "Snowy"
    assert weather["Humidity"] == 62.0  # untouched fields keep the defaults


def test_weather_online_serves_the_real_hc3_with_local_overrides(api: Api) -> None:
    # online mode: the HC3's weather provider owns the record — GET /weather
    # serves the controller's data; local PUT /weather overrides (flua-only
    # test injections) still merge on top, and change events report the
    # real oldValue. Offline (no remote) keeps the fake record.
    remote_calls: list[tuple[str, str]] = []

    class FakeRemote:
        base_url = "http://hc3/"

        def request(self, method: str, path: str, query=None, body=None, version=None):
            remote_calls.append((method, path))
            if method == "GET" and path == "/weather":
                return {
                    "ConditionCode": 40,
                    "WeatherCondition": "Rain",
                    "Temperature": 3.0,
                    "TemperatureUnit": "C",
                    "Humidity": 88.0,
                    "Wind": 11.0,
                    "WindUnit": "km/h",
                }, 200
            return None, 404

    api._remote = FakeRemote()  # type: ignore[attr-defined]
    weather, status = api.dispatch("GET", "/weather", None)
    assert status == 200
    assert weather["WeatherCondition"] == "Rain"
    assert weather["Temperature"] == 3.0
    # a local override still wins and reports the real oldValue
    api.dispatch("PUT", "/weather", {"Temperature": -5})
    weather, _ = api.dispatch("GET", "/weather", None)
    assert weather["Temperature"] == -5 and weather["WeatherCondition"] == "Rain"
    events = [entry for _, entry in api.state.events]
    assert [e["type"] for e in events] == ["WeatherChangedEvent"]
    assert events[0]["data"] == {"change": "Temperature", "oldValue": 3.0, "newValue": -5}
    assert remote_calls == [("GET", "/weather")] * 3  # GET, PUT's oldValue read, GET
    # a failed remote falls back to the fake record, still with overrides
    api._remote = None  # type: ignore[attr-defined]
    weather, _ = api.dispatch("GET", "/weather", None)
    assert weather["Temperature"] == -5 and weather["WeatherCondition"] == "Partly cloudy"


def test_put_weather_merges_and_emits_changed_events() -> None:
    # PUT /weather merges: only the fields in the body change, and each
    # actually-changed field emits one WeatherChangedEvent with
    # change/newValue/oldValue on the refreshStates feed — re-PUTting the
    # same value emits nothing
    api = Api()
    api.dispatch("PUT", "/weather", {"Humidity": 99})
    weather, _ = api.dispatch("GET", "/weather")
    assert weather["Humidity"] == 99
    assert weather["Temperature"] == 12.5  # untouched fields keep the defaults
    events = [entry for _, entry in api.state.events]
    assert [e["type"] for e in events] == ["WeatherChangedEvent"]
    assert events[0]["data"] == {"change": "Humidity", "oldValue": 62.0, "newValue": 99}
    # re-PUT the same value: no state change, no new event
    api.dispatch("PUT", "/weather", {"Humidity": 99})
    assert len(api.state.events) == 1
    # several changed fields -> one event each, only for those that changed
    api.dispatch("PUT", "/weather", {"Humidity": 80, "Temperature": 12.5, "Wind": 9.0})
    events = [entry for _, entry in api.state.events]
    assert [e["data"]["change"] for e in events] == ["Humidity", "Humidity", "Wind"]
    assert events[-1]["data"] == {"change": "Wind", "oldValue": 4.2, "newValue": 9.0}
    weather, _ = api.dispatch("GET", "/weather")
    assert weather["Humidity"] == 80 and weather["Temperature"] == 12.5
    # the events ride the refreshStates feed
    feed, _ = api.dispatch("GET", "/refreshStates")
    assert [e["type"] for e in feed["events"]] == ["WeatherChangedEvent"] * 3


def test_seeded_devices_react_to_light_actions() -> None:
    # layer 1 emulation: seeded physical devices behave without a QA
    api = Api(
        seed={
            "devices": [
                {"id": 100, "name": "Lamp", "type": "com.fibaro.binarySwitch"},
                {"id": 101, "name": "Dimmer", "type": "com.fibaro.multilevelSwitch"},
                {"id": 102, "name": "Sensor", "type": "com.fibaro.temperatureSensor"},
            ]
        }
    )
    api.dispatch("POST", "/devices/100/action/turnOn")
    assert api.dispatch("GET", "/devices/100")[0]["properties"]["value"] is True
    api.dispatch("POST", "/devices/100/action/turnOff")
    assert api.dispatch("GET", "/devices/100")[0]["properties"]["value"] is False
    api.dispatch("POST", "/devices/101/action/turnOn")
    assert api.dispatch("GET", "/devices/101")[0]["properties"]["value"] == 99
    api.dispatch("POST", "/devices/101/action/setValue", {"args": [42]})
    assert api.dispatch("GET", "/devices/101")[0]["properties"]["value"] == 42
    # a sensor stays inert (the catalog's interfaces are the gate)
    before = api.dispatch("GET", "/devices/102")[0]
    api.dispatch("POST", "/devices/102/action/turnOn")
    assert api.dispatch("GET", "/devices/102")[0] == before
    # the change rides the refreshStates feed
    feed, _ = api.dispatch("GET", "/refreshStates")
    assert any(
        e["type"] == "DevicePropertyUpdatedEvent" and e["objects"][0]["objectId"] == 100
        for e in feed["events"]
    )
    # a QA's actions still run the QA's code, never the default
    api.register_qa(5000, "qa", "com.fibaro.binarySwitch", {})
    api.dispatch("POST", "/devices/5000/action/turnOn")
    assert api.dispatch("GET", "/devices/5000")[0]["properties"]["value"] is False


def test_post_devices_creates_a_base_device(api: Api) -> None:
    # flua extension: POST /devices builds a base (non-plugin) device from
    # the type skeleton — the runtime equivalent of a db-seeded device
    device, status = api.dispatch(
        "POST", "/devices", {"name": "mydevice", "type": "com.fibaro.binarySwitch"}
    )
    assert status == 200
    device_id = device["id"]
    assert device_id >= 900000  # runtime-device namespace
    assert device["name"] == "mydevice"
    assert device["type"] == "com.fibaro.binarySwitch"
    assert device["isPlugin"] is False
    assert "quickApp" not in device["interfaces"]
    assert "light" in device["interfaces"]  # skeleton fields filled in
    assert device["properties"]["value"] is False  # catalog default
    # properties merge over the defaults; the device behaves (layer 1)
    device, _ = api.dispatch(
        "POST",
        "/devices",
        {"name": "bright", "type": "com.fibaro.multilevelSwitch", "properties": {"value": 42}},
    )
    assert device["properties"]["value"] == 42
    api.dispatch("POST", f"/devices/{device['id']}/action/turnOff")
    assert api.dispatch("GET", f"/devices/{device['id']}")[0]["properties"]["value"] == 0
    # the create event rides the refreshStates feed
    feed, _ = api.dispatch("GET", "/refreshStates")
    assert any(
        e["type"] == "DeviceCreatedEvent" and e["objects"][0]["objectId"] == device["id"]
        for e in feed["events"]
    )
    # errors: unknown type (with the catalog hint), missing name, bad body
    bad_type, status = api.dispatch("POST", "/devices", {"name": "x", "type": "com.nope.nope"})
    assert status == 400 and "flua --tool catalog" in bad_type["error"]
    assert api.dispatch("POST", "/devices", {"type": "com.fibaro.binarySwitch"})[1] == 400
    assert api.dispatch("POST", "/devices", {"name": "x", "type": 42})[1] == 400


def test_sim_world_default_shapes() -> None:
    api = Api()
    # device 1 is the zwave primary controller with virtual-time sun data
    dev1, status = api.dispatch("GET", "/devices/1")
    assert status == 200
    assert dev1["type"] == "com.fibaro.zwavePrimaryController"
    assert dev1["roomID"] == 219
    assert dev1["properties"]["sunriseHour"].count(":") == 1
    # settings/location carries the full shape with virtual date/time
    location, _ = api.dispatch("GET", "/settings/location")
    assert location["timezone"] == "Europe/Stockholm"
    assert location["latitude"] and location["longitude"]
    assert set(location["date"]) == {"day", "month", "year"}
    assert "hour" in location["time"] and "minute" in location["time"]
    # the home location panel follows the configured location
    panels, _ = api.dispatch("GET", "/panels/location")
    assert panels[0]["id"] == 219 and panels[0]["home"] is True
    assert panels[0]["latitude"] == location["latitude"]
    # the default room/section carry the HC3's full shape
    room, _ = api.dispatch("GET", "/rooms/219")
    assert room["isDefault"] is True and room["defaultSensors"]
    section, _ = api.dispatch("GET", "/sections/219")
    assert section["sortOrder"] == 1
    # weather serves stable fake data in the configured units
    weather, _ = api.dispatch("GET", "/weather")
    assert weather["Temperature"] is not None
    assert weather["WindUnit"] == "km/h"
    assert weather["WeatherCondition"] == "Partly cloudy"
    assert "WeatherConditionConverted" not in weather  # sim-only field, removed for parity
    assert weather["ConditionCode"] == 30  # partlyCloudy's code


class _ProxyHandler(BaseHTTPRequestHandler):
    seen_auth: list[str | None] = []

    def do_GET(self):
        _ProxyHandler.seen_auth.append(self.headers.get("Authorization"))
        if self.path.endswith("/icons"):
            payload = b'[{"id": 1, "name": "kawa"}]'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(payload)
            return
        if self.path.endswith("/blob"):
            payload = b"\x89PNG\r\n\x1a\n\xff\xfe"
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.end_headers()
            self.wfile.write(payload)
            return
        payload = b"hello-from-proxy"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args) -> None:
        pass


def test_proxy_fetch() -> None:
    # GET /proxy?url=... fetches server-side through the engine's HTTP client
    server = ThreadingHTTPServer(("127.0.0.1", 0), _ProxyHandler)
    threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    ).start()
    try:
        engine = LuaEngine()
        url = f"http://127.0.0.1:{server.server_port}/anything"
        body, status = engine.api.dispatch("GET", f"/proxy?url={url}")
        assert status == 200 and body == b"hello-from-proxy"
        # a binary body comes back byte-faithful (the HC3's api.get would
        # nil it — flua returns the raw bytes so QAs can fetch icons)
        body, status = engine.api.dispatch(
            "GET", f"/proxy?url=http://127.0.0.1:{server.server_port}/blob"
        )
        assert status == 200 and body == b"\x89PNG\r\n\x1a\n\xff\xfe"
        assert engine.api.dispatch("GET", "/proxy") == (None, 400)  # url required
        # embedded credentials: urllib does not consume userinfo URLs, so the
        # proxy strips them and injects Basic auth (percent-decoded) — the
        # HC3's restricted-endpoint workaround (zigbee API etc.)
        _ProxyHandler.seen_auth.clear()
        auth_url = (
            f"http://admin:Wollmar8592%21@127.0.0.1:{server.server_port}/api/zigbee/devices"
        )
        body, status = engine.api.dispatch("GET", f"/proxy?url={auth_url}")
        assert status == 200
        import base64
        expected = "Basic " + base64.b64encode(b"admin:Wollmar8592!").decode()
        assert _ProxyHandler.seen_auth == [expected]
        # HC3-relative URLs: 127.0.0.1 means "the controller itself" — in
        # online mode the fetch rewrites it to the configured HC3 address
        _ProxyHandler.seen_auth.clear()
        class _StubHc3:
            base_url = f"http://127.0.0.1:{server.server_port}"
            auth_header = "Basic " + base64.b64encode(b"admin:secret").decode()
        engine.hc3 = _StubHc3()
        body, status = engine.api.dispatch(
            "GET", "/proxy?url=http://admin:pass@127.0.0.1/api/zigbee/devices"
        )
        assert status == 200 and body == b"hello-from-proxy"  # reached the stub HC3
        # ... and the credentials survived the host rewrite (the 401 bug)
        assert _ProxyHandler.seen_auth == [
            "Basic " + base64.b64encode(b"admin:pass").decode()
        ]
        # the 11111 hack: a loopback-only credential-free URL (no userinfo)
        # goes to the controller's standard API with the configured creds
        _ProxyHandler.seen_auth.clear()
        body, status = engine.api.dispatch(
            "GET", "/proxy?url=http://127.0.0.1:11111/api/icons"
        )
        # ... and JSON bodies come back decoded, like the HC3's api.get
        assert status == 200 and body == [{"id": 1, "name": "kawa"}]
        assert _ProxyHandler.seen_auth == [
            "Basic " + base64.b64encode(b"admin:secret").decode()
        ]
        # port 11112 (the rumoured TLS twin) gets the same treatment
        _ProxyHandler.seen_auth.clear()
        body, status = engine.api.dispatch(
            "GET", "/proxy?url=http://127.0.0.1:11112/api/settings/network"
        )
        assert status == 200 and body == b"hello-from-proxy"
        assert _ProxyHandler.seen_auth == [
            "Basic " + base64.b64encode(b"admin:secret").decode()
        ]
    finally:
        server.shutdown()


def test_call_ui_event(api: Api) -> None:
    # GET /plugins/callUIEvent (the real HC3 endpoint): query-param driven
    # UI interaction delivered to the QA as a uiEvent message
    url = "/plugins/callUIEvent?deviceID=5000&elementName=B1&eventType=onReleased&value=42"
    assert api.dispatch("GET", url) == (None, 200)
    assert api.emitted == [
        {
            "type": "uiEvent",
            "deviceId": 5000,
            "elementName": "B1",
            "eventType": "onReleased",
            "value": "42",
        }
    ]
    # value is optional; deviceID/elementName/eventType are required
    api.emitted.clear()
    url = "/plugins/callUIEvent?deviceID=5000&elementName=B1&eventType=onReleased"
    assert api.dispatch("GET", url) == (None, 200)
    assert api.emitted == [
        {"type": "uiEvent", "deviceId": 5000, "elementName": "B1", "eventType": "onReleased"}
    ]
    assert api.dispatch("GET", "/plugins/callUIEvent?deviceID=5000") == (None, 400)
    assert api.dispatch(
        "GET", "/plugins/callUIEvent?deviceID=abc&elementName=B1&eventType=onReleased"
    ) == (None, 400)
    assert api.emitted == [
        {"type": "uiEvent", "deviceId": 5000, "elementName": "B1", "eventType": "onReleased"}
    ]


def test_scenes(api: Api) -> None:
    data, status = api.dispatch("GET", "/scenes")
    assert status == 200
    assert data[0]["name"] == "Evening"
    assert data[0]["running"] is False
    scene, status = api.dispatch("GET", "/scenes/5")
    assert status == 200 and scene["id"] == 5
    assert api.dispatch("POST", "/scenes/5/execute") == (None, 202)
    scene, _ = api.dispatch("GET", "/scenes/5")
    assert scene["running"] is True
    assert api.dispatch("POST", "/scenes/5/kill") == (None, 202)
    scene, _ = api.dispatch("GET", "/scenes/5")
    assert scene["running"] is False
    assert api.dispatch("POST", "/scenes/99/execute") == (None, 404)


def test_alarms_partition_arm_disarm(api: Api) -> None:
    # the sim starts partition-less (nothing auto-created); POST creates,
    # arm/disarm drive the state
    data, status = api.dispatch("GET", "/alarms/v1/partitions")
    assert status == 200 and data == []
    created, status = api.dispatch("POST", "/alarms/v1/partitions", {"name": "Home"})
    assert status == 201
    part_id = created["id"]
    assert api.dispatch("POST", f"/alarms/v1/partitions/{part_id}/actions/arm") == (None, 202)
    part, _ = api.dispatch("GET", f"/alarms/v1/partitions/{part_id}")
    assert part["armed"] is True
    assert api.dispatch("DELETE", f"/alarms/v1/partitions/{part_id}/actions/disarm") == (None, 202)
    part, _ = api.dispatch("GET", f"/alarms/v1/partitions/{part_id}")
    assert part["armed"] is False
    assert api.dispatch("POST", "/alarms/v1/partitions/actions/arm") == (None, 202)
    part, _ = api.dispatch("GET", f"/alarms/v1/partitions/{part_id}")
    assert part["armed"] is True
    assert api.dispatch("DELETE", "/alarms/v1/partitions/actions/disarm") == (None, 202)
    assert api.dispatch("POST", "/alarms/v1/partitions/99/actions/arm") == (None, 404)
    data, _ = api.dispatch("GET", "/alarms/v1/partitions/breached")
    assert data == []


def test_alarms_breached_from_seed() -> None:
    api = Api(seed={"alarms": [{"id": 3, "name": "Garage", "armed": True, "breached": True}]})
    data, status = api.dispatch("GET", "/alarms/v1/partitions/breached")
    # the real HC3 returns the breached partition IDS (array<integer>)
    assert status == 200 and data == [3]


def test_alarm_partition_breaches_when_a_sensor_does(api: Api) -> None:
    # a state partition with a sensor in its devices list: the sensor's
    # value IS the breach — flipping it breaches the partition and lands
    # the alarm events in the feed
    api.register_qa(5000, "motion", "com.fibaro.binarySensor", {"value": False})
    data, status = api.dispatch(
        "POST",
        "/alarms/v1/partitions",
        {"name": "Ground floor", "armDelay": 4, "breachDelay": 6, "devices": [5000]},
    )
    assert status == 201 and data["id"] == 1  # the sim starts partition-less
    partition_id = data["id"]
    p, _ = api.dispatch("GET", f"/alarms/v1/partitions/{partition_id}")
    assert p["breached"] is False and p["devices"] == [5000]
    api.dispatch(
        "POST",
        "/plugins/updateProperty",
        {"deviceId": 5000, "propertyName": "value", "value": True},
        qa_id=5000,
    )
    p, _ = api.dispatch("GET", f"/alarms/v1/partitions/{partition_id}")
    assert p["breached"] is True
    ids, _ = api.dispatch("GET", "/alarms/v1/partitions/breached")
    assert ids == [partition_id]
    types = [e[1]["type"] for e in api.state.events]
    assert "AlarmPartitionBreachedEvent" in types and "HomeBreachedEvent" in types


def test_alarm_partition_arm_while_breached_kicks_immediately(api: Api) -> None:
    # a breached sensor + arm => armed AND breached, right away (the
    # arm-while-open alarm)
    api.register_qa(5000, "door", "com.fibaro.doorSensor", {"value": True})
    data, _ = api.dispatch("POST", "/alarms/v1/partitions", {"name": "P", "devices": [5000]})
    partition_id = data["id"]
    p, _ = api.dispatch("GET", f"/alarms/v1/partitions/{partition_id}")
    assert p["breached"] is True  # the sensor was already breached
    api.dispatch("POST", f"/alarms/v1/partitions/{partition_id}/actions/arm")
    p, _ = api.dispatch("GET", f"/alarms/v1/partitions/{partition_id}")
    assert p["armed"] is True and p["breached"] is True
    types = [e[1]["type"] for e in api.state.events]
    assert "AlarmPartitionArmedEvent" in types
    assert "AlarmPartitionBreachedEvent" in types


def test_alarm_partition_try_arm(api: Api) -> None:
    # tryArm: the check-before-arm — blocked by breached sensors, arms when
    # they are clear
    api.register_qa(5000, "window", "com.fibaro.binarySensor", {"value": True})
    data, _ = api.dispatch(
        "POST", "/alarms/v1/partitions", {"name": "P", "armDelay": 30, "devices": [5000]}
    )
    partition_id = data["id"]
    result, status = api.dispatch(
        "POST", f"/alarms/v1/partitions/{partition_id}/actions/tryArm"
    )
    assert status == 200
    assert result["result"] == "armDelayed" and result["breachedDevices"] == [5000]
    assert result["armTime"] > 0
    p, _ = api.dispatch("GET", f"/alarms/v1/partitions/{partition_id}")
    assert p["armed"] is False  # the delay left it disarmed
    # the window closes: tryArm arms it
    api.dispatch(
        "POST",
        "/plugins/updateProperty",
        {"deviceId": 5000, "propertyName": "value", "value": False},
        qa_id=5000,
    )
    result, _ = api.dispatch("POST", f"/alarms/v1/partitions/{partition_id}/actions/tryArm")
    assert result["result"] == "armed"
    p, _ = api.dispatch("GET", f"/alarms/v1/partitions/{partition_id}")
    assert p["armed"] is True


def test_alarm_home_state_events_follow_transitions(api: Api) -> None:
    # the HC3's home-state event: only on TRANSITIONS of the house's armed
    # state, always HomeDisarmStateChangedEvent (no HomeArm variant), with
    # newValue/oldValue = the DISARMED state
    a, _ = api.dispatch("POST", "/alarms/v1/partitions", {"name": "A"})
    b, _ = api.dispatch("POST", "/alarms/v1/partitions", {"name": "B"})

    def home_events():
        return [
            e[1]
            for e in api.state.events
            if e[1]["type"] == "HomeDisarmStateChangedEvent"
        ]

    api.dispatch("POST", f"/alarms/v1/partitions/{a['id']}/actions/arm")
    events = home_events()
    assert len(events) == 1
    assert events[0]["data"] == {"newValue": False, "oldValue": True}  # now armed
    api.dispatch("POST", f"/alarms/v1/partitions/{b['id']}/actions/arm")
    assert len(home_events()) == 1  # already armed: no transition
    api.dispatch("DELETE", f"/alarms/v1/partitions/{a['id']}/actions/disarm")
    assert len(home_events()) == 1  # B still armed: no transition
    api.dispatch("DELETE", f"/alarms/v1/partitions/{b['id']}/actions/disarm")
    events = home_events()
    assert len(events) == 2
    assert events[1]["data"] == {"newValue": True, "oldValue": False}  # disarmed
    # and the HC3 never emits a HomeArmStateChangedEvent
    assert all(e[1]["type"] != "HomeArmStateChangedEvent" for e in api.state.events)


def test_alarm_partition_rejects_non_list_devices(api: Api) -> None:
    # a Lua off-by-one (devices[0] = id) JSON-encodes as an OBJECT — the
    # DTO's devices is an array of ids, so reject it instead of silently
    # misreading the keys
    data, status = api.dispatch(
        "POST", "/alarms/v1/partitions", {"name": "P", "devices": {"0": 5000}}
    )
    assert status == 400
    created, status = api.dispatch("POST", "/alarms/v1/partitions", {"name": "Q"})
    assert status == 201
    assert api.dispatch(
        "PUT", f"/alarms/v1/partitions/{created['id']}", {"devices": {"0": 5000}}
    ) == (None, 400)


def test_alarm_partition_delete_keeps_qa_owned(api: Api) -> None:
    data, _ = api.dispatch("POST", "/alarms/v1/partitions", {"name": "P"})
    assert api.dispatch("DELETE", f"/alarms/v1/partitions/{data['id']}") == (None, 204)
    assert api.dispatch("GET", f"/alarms/v1/partitions/{data['id']}") == (None, 404)
    # QA partitions own themselves: deleting one is a 404
    api.register_qa(
        5000, "QA partition", "com.fibaro.alarmPartition", {"armed": False, "alarm": False}
    )
    assert api.dispatch("DELETE", "/alarms/v1/partitions/5000") == (None, 404)


def test_refresh_states(api: Api) -> None:
    api.register_qa(5000, "qa", None, {})  # emits DeviceCreatedEvent (seq 1)
    assert api.dispatch(
        "POST",
        "/plugins/updateProperty",
        {"deviceId": 5000, "propertyName": "value", "value": True},
        qa_id=5000,
    ) == (None, 204)
    data, status = api.dispatch("GET", "/refreshStates")
    assert status == 200
    assert data["last"] == 2
    assert data["status"] == "IDLE"  # the real HC3's idle base shape
    assert isinstance(data["date"], str) and isinstance(data["timestamp"], int)
    assert isinstance(data["timestampMillis"], int)
    # state updates are EVENTS on the real HC3 (changes is UI noise)
    assert "changes" not in data
    events = data["events"]
    assert [e["type"] for e in events] == [
        "DeviceCreatedEvent",
        "DevicePropertyUpdatedEvent",
    ]
    assert events[0]["data"] == {"id": 5000}
    assert events[1]["sourceType"] == "system"
    assert events[1]["objects"] == [{"objectType": "device", "objectId": 5000}]
    assert events[1]["data"] == {
        "id": 5000,
        "property": "value",
        "newValue": True,
        "oldValue": False,
    }
    assert isinstance(events[1]["created"], int) and isinstance(events[1]["createdMillis"], int)
    # the same value again: no state change, no event (the user's rule)
    api.dispatch(
        "POST",
        "/plugins/updateProperty",
        {"deviceId": 5000, "propertyName": "value", "value": True},
        qa_id=5000,
    )
    data, _ = api.dispatch("GET", "/refreshStates?last=2")
    assert "events" not in data
    assert "changes" not in data  # nothing new: absent
    api.dispatch("POST", "/customEvents", {"name": "x"})  # create, no fire
    api.dispatch("POST", "/customEvents/x")  # fire the existing event
    data, _ = api.dispatch("GET", "/refreshStates?last=2")
    assert data["last"] == 3
    assert data["events"] == [{"type": "CustomEvent", "data": {"name": "x"}}]
    assert api.dispatch("GET", "/refreshStates?last=abc") == (None, 400)
    # configuration updates (name etc.) are the "changes" feed
    api.dispatch("PUT", "/devices/5000", {"name": "renamed"})
    data, _ = api.dispatch("GET", "/refreshStates?last=3")
    assert data["changes"] == [
        {"id": 5000, "name": "name", "newValue": "renamed", "oldValue": "qa"}
    ]


def test_device_created_and_removed_events(api: Api) -> None:
    # device creation/removal emits the HC3's DeviceCreatedEvent /
    # DeviceRemovedEvent into the refreshStates feed and the pump
    api.register_qa(5000, "qa", None, {})
    child, status = api.dispatch(
        "POST", "/plugins/createChildDevice", {"name": "light", "parentId": 5000}
    )
    assert status == 200  # the HC3 returns 200 (spec: 200/400/500)
    child_id = child["id"]
    assert api.dispatch("DELETE", f"/devices/{child_id}") == (None, 200)
    child2, _ = api.dispatch(
        "POST", "/plugins/createChildDevice", {"name": "fan", "parentId": 5000}
    )
    assert api.dispatch("DELETE", f"/plugins/removeChildDevice/{child2['id']}") == (None, 204)
    events = [entry for _, entry in api.state.events]
    assert [e["type"] for e in events] == [
        "DeviceCreatedEvent",  # the QA registered
        "DeviceCreatedEvent",  # child 'light'
        "DeviceRemovedEvent",  # DELETE /devices/{id}
        "DeviceCreatedEvent",  # child 'fan'
        "DeviceRemovedEvent",  # DELETE /plugins/removeChildDevice/{id}
    ]
    created_qa, created_light, removed_light, created_fan, removed_fan = events
    assert created_qa["data"] == {"id": 5000}
    assert created_light["data"] == {"id": child_id}
    assert created_fan["data"] == {"id": child2["id"]}
    # every event carries the sim's standard device-event envelope
    for entry in events:
        assert entry["sourceType"] == "system"
        assert entry["objects"] == [{"objectType": "device", "objectId": entry["data"]["id"]}]
        assert isinstance(entry["created"], int) and isinstance(entry["createdMillis"], int)
    # removed events carry the device's identity and location (children land
    # in the default room, like on the HC3)
    assert removed_light["data"] == {
        "id": child_id,
        "deviceName": "light",
        "type": "com.fibaro.binarySwitch",
        "roomId": 219,
        "roomName": "Default room",
        "sectionName": "Default section",
    }
    assert removed_fan["data"]["deviceName"] == "fan"
    assert removed_fan["data"]["id"] == child2["id"]
    # the route-emitted events also reached the pump (subscriber delivery);
    # the QA-registration event is handed to the pump by the engine instead
    pump_types = [m["event"]["type"] for m in api.emitted if m["type"] == "refreshStateEvent"]
    assert pump_types == [e["type"] for e in events[1:]]


def test_debug_messages(api: Api) -> None:
    # GET /debugMessages serves the console buffer in the HC3's
    # DebugMessagesDto shape with the HC3's query params
    data, status = api.dispatch("GET", "/debugMessages")
    assert status == 200 and data == {"nextLast": 0, "messages": []}
    now = 1000
    api.state.record_debug_message("warning", "tag0", "msg0", now)
    api.state.record_debug_message("debug", "tag1", "msg1", now + 1)
    api.state.record_debug_message("warning", "tag0", "msg2", now + 2)
    data, _ = api.dispatch("GET", "/debugMessages")
    assert data["nextLast"] == 3
    assert [m["id"] for m in data["messages"]] == [1, 2, 3]
    assert data["messages"][0] == {
        "id": 1,
        "timestamp": 1000,
        "type": "warning",
        "tag": "tag0",
        "message": "msg0",
    }
    # last: only newer messages (the HC3's poll pattern last=nextLast)
    data, _ = api.dispatch("GET", "/debugMessages?last=1")
    assert [m["id"] for m in data["messages"]] == [2, 3]
    # offset: the newest N; 0 means none; -1 (default) means all
    data, _ = api.dispatch("GET", "/debugMessages?offset=2")
    assert [m["id"] for m in data["messages"]] == [2, 3]
    data, _ = api.dispatch("GET", "/debugMessages?offset=0")
    assert data["messages"] == []
    # types: comma-separated, like the HC3's explode=false arrays
    data, _ = api.dispatch("GET", "/debugMessages?types=warning")
    assert [m["id"] for m in data["messages"]] == [1, 3]
    # filter: tags
    data, _ = api.dispatch("GET", "/debugMessages?filter=tag1")
    assert [m["id"] for m in data["messages"]] == [2]
    # from/to: timestamp bounds (inclusive)
    data, _ = api.dispatch("GET", "/debugMessages?from=1001&to=1002")
    assert [m["id"] for m in data["messages"]] == [2, 3]
    # bad numeric params are 400s
    assert api.dispatch("GET", "/debugMessages?last=abc") == (None, 400)
    # tags: the distinct QA tags seen so far
    tags, _ = api.dispatch("GET", "/debugMessages/tags")
    assert tags == ["tag0", "tag1"]
    # DELETE clears the buffer; ids keep growing so polling never replays
    assert api.dispatch("DELETE", "/debugMessages") == (None, 204)
    data, _ = api.dispatch("GET", "/debugMessages")
    assert data == {"nextLast": 0, "messages": []}
    api.state.record_debug_message("debug", "tag1", "msg3", now + 3)
    data, _ = api.dispatch("GET", "/debugMessages")
    assert data["messages"][0]["id"] == 4


def test_flua_system_log(api: Api) -> None:
    # GET /flua/systemLog: the structured lifecycle/crash feed (flua-only,
    # the machine-readable system log the HC3 lacks) — same poll pattern
    # as /debugMessages
    data, status = api.dispatch("GET", "/flua/systemLog")
    assert status == 200 and data == {"nextLast": 0, "entries": []}
    api.state.record_system_event("run_start", None, None, "", 1000)
    api.state.record_system_event("qa_load", 5000, "qa5000", "", 1001)
    api.state.record_system_event("qa_exit", 5000, "qa5000", "exit(1)", 1002, code=1)
    data, _ = api.dispatch("GET", "/flua/systemLog")
    assert data["nextLast"] == 3
    assert [e["event"] for e in data["entries"]] == ["run_start", "qa_load", "qa_exit"]
    first = data["entries"][0]
    assert first["id"] == 1 and isinstance(first["time"], str)
    assert first["qa"] is None and first["tag"] is None and first["code"] == 0
    assert first["detail"] == ""
    last = data["entries"][2]
    assert last["qa"] == 5000 and last["tag"] == "qa5000" and last["code"] == 1
    assert last["detail"] == "exit(1)"
    # last / offset polling, bad params, DELETE — same contract as debugMessages
    data, _ = api.dispatch("GET", "/flua/systemLog?last=1")
    assert [e["id"] for e in data["entries"]] == [2, 3]
    data, _ = api.dispatch("GET", "/flua/systemLog?offset=1")
    assert [e["id"] for e in data["entries"]] == [3]
    assert api.dispatch("GET", "/flua/systemLog?last=abc") == (None, 400)
    assert api.dispatch("DELETE", "/flua/systemLog") == (None, 204)
    data, _ = api.dispatch("GET", "/flua/systemLog")
    assert data == {"nextLast": 0, "entries": []}


def test_profiles(api: Api) -> None:
    # the HC3 shape: {profiles: [...], activeProfile: id}, entries carrying
    # the device/scene/zone membership lists
    data, status = api.dispatch("GET", "/profiles")
    assert status == 200 and data["activeProfile"] == 1
    (profile,) = data["profiles"]
    assert profile["id"] == 1 and profile["name"] == "Home"
    for key in ("iconId", "devices", "scenes", "climateZones", "partitions"):
        assert key in profile
    # like the HC3: every device except the controller (id 1) is a member,
    # each entry {id, action: null}
    assert profile["devices"] == [
        {"id": 10, "action": None},
        {"id": 20, "action": None},
    ]
    assert api.dispatch("POST", "/profiles/activeProfile/1") == (None, 202)
    assert api.dispatch("POST", "/profiles/activeProfile/99") == (None, 404)


# -- flua embedded (default) view ---------------------------------------------


def test_diagnostics_shape(api: Api) -> None:
    # the HC3 shape: per-CPU jiffy counters, a memory summary in percent,
    # and storage usage — not the old flat cpuLoad/memory/storage scalars
    data, status = api.dispatch("GET", "/diagnostics")
    assert status == 200
    assert isinstance(data["cpuLoad"], list) and data["cpuLoad"]
    assert data["cpuLoad"][0]["name"] == "cpu0"
    for key in ("user", "nice", "system", "idle"):
        assert isinstance(data["cpuLoad"][0][key], str)
    assert set(data["memory"]) == {"free", "cache", "buffers", "used"}
    assert data["storage"]["internal"][0]["name"] == "system"


def test_flua_devices_serves_emulated_devices_only(api: Api) -> None:
    # the viewer's channel: the sim's devices, never the online union
    data, status = api.dispatch("GET", "/flua/devices")
    assert status == 200
    assert [d["id"] for d in data] == [1, 10, 20]  # the HC3 itself + the seed's two


def test_embedded_ui_binary_switch(api: Api) -> None:
    api.state.register_qa(5000, "bs", "com.fibaro.binarySwitch", {"value": True})
    data, status = api.dispatch("GET", "/flua/embeddedUI")
    assert status == 200
    view = data["5000"]
    assert view["type"] == "com.fibaro.binarySwitch"
    names = [c["name"] for row in view["uiView"] for c in row["components"]]
    assert names == ["__binarysensorValue", "__turnOn", "__turnOff"]
    assert view["uiView"][1]["components"][0]["action"] == "turnOn"
    assert "TRUE" in view["values"]["__binarysensorValue"]["text"]
    # a property change re-resolves the watched label (green TRUE -> red FALSE)
    api.dispatch(
        "POST",
        "/plugins/updateProperty",
        {"deviceId": 5000, "propertyName": "value", "value": False},
        qa_id=5000,
    )
    data, _ = api.dispatch("GET", "/flua/embeddedUI")
    assert "FALSE" in data["5000"]["values"]["__binarysensorValue"]["text"]
    # the embedded elements never leak into the device structure (the HC3
    # adds them itself — they must not reach /devices or the .fqa export)
    device, _ = api.dispatch("GET", "/devices/5000")
    assert "__turnOn" not in json.dumps(device)
    assert "__binarysensorValue" not in json.dumps(device)


def test_embedded_ui_multilevel_switch(api: Api) -> None:
    api.state.register_qa(5001, "dimmer", "com.fibaro.multilevelSwitch", {"value": 50.5})
    data, _ = api.dispatch("GET", "/flua/embeddedUI")
    view = data["5001"]
    # the HC3 UI shows the dimmer value as an integer — no decimals
    assert view["values"]["__setValue"]["value"] == "51"
    assert view["values"]["__multiswitchValue"]["text"] == "51"
    slider = next(
        c for row in view["uiView"] for c in row["components"] if c["name"] == "__setValue"
    )
    assert slider["action"] == "setValue"


def test_embedded_ui_multilevel_sensor_unit(api: Api) -> None:
    # a multilevelSensor's unit property is appended to the rendered value
    api.state.register_qa(5003, "meter", "com.fibaro.multilevelSensor", {"value": 5.65})
    api.state.register_qa(
        5004, "energy", "com.fibaro.multilevelSensor", {"value": 5.65, "unit": "kWh"}
    )
    data, _ = api.dispatch("GET", "/flua/embeddedUI")
    # trailing zeros are stripped (the HC3's compact panel style)
    assert data["5003"]["values"]["__multisensorValue"]["text"] == "5.65"
    assert data["5004"]["values"]["__multisensorValue"]["text"] == "5.65kWh"


def test_embedded_ui_light_sensor(api: Api) -> None:
    # a lightSensor shows its live value (with the lux unit) in the panel —
    # the same label row the multilevelSensor gets, so a sensor QA with no
    # --%%u UI still renders its reading in the large panel
    api.state.register_qa(
        5005, "lux", "com.fibaro.lightSensor", {"value": 3.14159, "unit": "lux"}
    )
    data, status = api.dispatch("GET", "/flua/embeddedUI")
    assert status == 200
    view = data["5005"]
    row = view["uiView"][0]["components"][0]
    assert row["name"] == "__multisensorValue"
    assert view["values"]["__multisensorValue"]["text"] == "3.142lux"


def test_embedded_ui_state_rows_for_breach_alarm_player_weather(api: Api) -> None:
    # the large panel shows a status line for every sim device type: breach
    # sensors (value -> TRUE/FALSE), alarm partitions (armed), players
    # (transport state), weather (condition), value sensors (value + unit)
    api.state.register_qa(5002, "motion", "com.fibaro.motionSensor", {"value": True})
    api.state.register_qa(5003, "alarm", "com.fibaro.alarmPartition", {"armed": True})
    api.state.register_qa(5004, "player", "com.fibaro.player", {"state": "Play"})
    api.state.register_qa(
        5005, "weather", "com.fibaro.weather", {"WeatherCondition": "rain"}
    )
    api.state.register_qa(
        5006, "rain", "com.fibaro.rainSensor", {"value": 12.4, "unit": "mm"}
    )
    data, _ = api.dispatch("GET", "/flua/embeddedUI")
    assert "TRUE" in data["5002"]["values"]["__binarysensorValue"]["text"]
    assert "ARMED" in data["5003"]["values"]["__alarmArmed"]["text"]
    assert data["5004"]["values"]["__playerState"]["text"] == "Play"
    assert data["5005"]["values"]["__weatherCondition"]["text"] == "rain"
    assert data["5006"]["values"]["__multisensorValue"]["text"] == "12.4mm"


def test_embedded_ui_strips_insignificant_zeros(api: Api) -> None:
    # the HC3 panel style: 45.00 -> 45, 62.50 -> 62.5, 348.400 -> 348.4
    api.state.register_qa(5005, "temp", "com.fibaro.temperatureSensor", {"value": 45.0})
    api.state.register_qa(5006, "hum", "com.fibaro.humiditySensor", {"value": 62.5})
    api.state.register_qa(
        5007, "voltage", "com.fibaro.multilevelSensor", {"value": 348.4, "unit": "V"}
    )
    data, _ = api.dispatch("GET", "/flua/embeddedUI")
    assert data["5005"]["values"]["__temperatureSensor"]["text"] == "45°"
    assert data["5006"]["values"]["__humiditySensor"]["text"] == "62.5%"
    assert data["5007"]["values"]["__multisensorValue"]["text"] == "348.4V"


def test_route_classification() -> None:
    # state vs stub vs extension: the machine-readable split behind
    # --capabilities-json's rest table and the default-on stub warning
    from flua.api import route_classification

    assert route_classification("GET", "/alarms/v1/devices") == "stub"
    assert route_classification("GET", "/users") == "stub"
    assert route_classification("GET", "/panels/climate/3") == "stub"
    assert route_classification("GET", "/iosDevices") == "stub"
    assert route_classification("GET", "/devices/5") == "state"
    assert route_classification("GET", "/weather") == "state"
    assert route_classification("PUT", "/weather") == "extension"
    assert route_classification("POST", "/devices") == "extension"
    assert route_classification("GET", "/flua/devices") == "extension"
    assert route_classification("GET", "/nonsense/route") is None


def test_embedded_ui_only_plugin_devices(api: Api) -> None:
    # seed devices without a quickApp interface get no embedded view, even
    # when their type has one — the HC3 renders those itself
    api.state.register_qa(5002, "motion", "com.fibaro.binarySensor", {"value": True})
    data, _ = api.dispatch("GET", "/flua/embeddedUI")
    assert set(data) == {"5002"}  # seed lamp (10) / motion (20) are not plugins
    assert data["5002"]["values"]["__binarysensorValue"]["text"]


@pytest.mark.asyncio
async def test_qa_actions_and_events_offline(tmp_path, capsys) -> None:
    a = tmp_path / "a.lua"
    a.write_text(
        "setTimeout(function()\n"
        "  fibaro.call(5001, 'turnOn')\n"
        "  fibaro.callGroupAction('setValue', {devices = {5001}, args = {true}})\n"
        "  api.post('/customEvents', {name='wakeup'})  -- create, then fire\n"
        "  fibaro.emitCustomEvent('wakeup')\n"
        "  local rs = api.get('/refreshStates')\n"
        "  print('RS', type(rs.last) == 'number' and rs.last >= 1)\n"
        "end, 20)\n"
    )
    b = tmp_path / "b.lua"
    b.write_text(
        "function QuickApp:turnOn() print('B ON') end\n"
        "function QuickApp:setValue(v) self:updateProperty('value', v); print('B SET', v) end\n"
        "function QuickApp:onCustomEvent(name) print('CE', name) end\n"
    )
    engine = LuaEngine()
    await engine.start()
    try:
        engine.start_qa(str(a), None, {}, str(a))
        engine.start_qa(str(b), None, {}, str(b))
        await asyncio.sleep(0.4)
    finally:
        await engine.stop()
    out = capsys.readouterr().out
    assert "B ON" in out
    assert "B SET true" in out
    assert "CE wakeup" in out
    assert "RS true" in out


def test_embedded_ui_base_shutter(api: Api) -> None:
    # the shutter family's default row: glyph buttons for open / stop / close,
    # plus a position slider on the two positioned types
    positioned = ("com.fibaro.rollerShutter", "com.fibaro.remoteRollerShutter")
    for device_type in (
        "com.fibaro.baseShutter",
        "com.fibaro.rollerShutter",
        "com.fibaro.remoteBaseShutter",
        "com.fibaro.remoteRollerShutter",
    ):
        api.state.register_qa(5000, "shutter", device_type, {"value": 55})
        data, status = api.dispatch("GET", "/flua/embeddedUI")
        assert status == 200
        view = data["5000"]
        assert view["type"] == device_type
        rows = view["uiView"]
        buttons = [c for c in rows[0]["components"]]
        assert [c["name"] for c in buttons] == ["__open", "__stop", "__close"]
        assert [c["action"] for c in buttons] == ["open", "stop", "close"]
        assert [c["text"] for c in buttons] == ["▲", "■", "▼"]
        if device_type in positioned:
            assert len(rows) == 2
            slider = rows[1]["components"][0]
            assert slider["type"] == "slider" and slider["action"] == "setValue"
            # the watch tracks the position: value 55 -> the slider's value
            assert view["values"]["__setValue"]["value"] == "55"
        else:
            assert len(rows) == 1
    # embedded elements never leak into the device structure
    device, _ = api.dispatch("GET", "/devices/5000")
    assert "__open" not in json.dumps(device)


def test_embedded_ui_player(api: Api) -> None:
    # com.fibaro.player's default view: transport glyphs, a volume slider,
    # and mute/unmute buttons that pass their fixed value to setMute
    api.state.register_qa(5000, "player", "com.fibaro.player", {"volume": 42})
    data, status = api.dispatch("GET", "/flua/embeddedUI")
    assert status == 200
    view = data["5000"]
    rows = view["uiView"]
    # the transport state label first, then the media transport buttons
    state_row = rows[0]["components"]
    assert state_row[0]["name"] == "__playerState"
    transport = rows[1]["components"]
    assert [c["name"] for c in transport] == ["__prev", "__pause", "__play", "__stop", "__next"]
    assert [c["action"] for c in transport] == ["prev", "pause", "play", "stop", "next"]
    assert [c["text"] for c in transport] == ["⏮", "⏸", "▶", "⏹", "⏭"]
    slider = rows[2]["components"][0]
    assert slider["type"] == "slider" and slider["action"] == "setVolume"
    assert (slider["min"], slider["max"]) == (0, 100)
    assert view["values"]["__setVolume"]["value"] == "42"  # the volume watch
    mute_row = rows[3]["components"]
    assert mute_row[0]["name"] == "__unmute" and mute_row[0]["value"] == 0
    assert mute_row[1]["name"] == "__mute" and mute_row[1]["value"] == 1
    assert [c["action"] for c in mute_row] == ["setMute", "setMute"]
    assert [c["text"] for c in mute_row] == ["🔊", "🔇"]


def test_embedded_ui_color_controller(api: Api) -> None:
    # the HC3 client shape: On/Off buttons; red/green/blue/warmWhite sliders
    # driving setColorComponents with their component key as the JSON arg;
    # a brightness slider over setValue
    api.state.register_qa(5000, "color", "com.fibaro.colorController", {"value": 60})
    data, status = api.dispatch("GET", "/flua/embeddedUI")
    assert status == 200
    view = data["5000"]
    rows = view["uiView"]
    buttons = rows[0]["components"]
    assert [c["name"] for c in buttons] == ["__turnOff", "__turnOn"]
    assert [c["action"] for c in buttons] == ["turnOff", "turnOn"]
    assert [c["text"] for c in buttons] == ["Off", "On"]
    for index, key in enumerate(("red", "green", "blue", "warmWhite")):
        slider = rows[1 + index]["components"][0]
        assert slider["name"] == f"__{key}"
        assert slider["action"] == "setColorComponents"
        assert slider["argKey"] == key
        assert slider["max"] == 255
        # plain label only — the thumb already carries the color, no ■ square
        assert slider["text"] == ("Warm white" if key == "warmWhite" else key.capitalize())
        assert slider["color"]  # ... and a thumb color
    brightness = rows[5]["components"][0]
    assert brightness["name"] == "__setValue"
    assert brightness["action"] == "setValue"
    assert brightness["text"] == "Brightness"
    # the brightness watch follows the value property
    assert view["values"]["__setValue"]["value"] == "60"


def test_embedded_ui_color_sliders_follow_color(api: Api) -> None:
    # setColor(r,g,b,w) must move the viewer's RGB sliders: the watches
    # read colorComponents (dict) first, the "r,g,b,w" color string second
    api.state.register_qa(
        5000,
        "rgb",
        "com.fibaro.colorController",
        {
            "color": "255,0,0,0",
            "colorComponents": {"red": 255, "green": 0, "blue": 0, "warmWhite": 0},
        },
    )
    data, _ = api.dispatch("GET", "/flua/embeddedUI")
    values = data["5000"]["values"]
    assert values["__red"]["value"] == "255"
    assert values["__green"]["value"] == "0"
    assert values["__blue"]["value"] == "0"
    assert values["__warmWhite"]["value"] == "0"
    # string-only (a QA that updates just the color property)
    api.state.register_qa(
        5001, "rgb2", "com.fibaro.colorController", {"color": "0,128,0,200"}
    )
    data, _ = api.dispatch("GET", "/flua/embeddedUI")
    values = data["5001"]["values"]
    assert values["__red"]["value"] == "0"
    assert values["__green"]["value"] == "128"
    assert values["__blue"]["value"] == "0"
    assert values["__warmWhite"]["value"] == "200"


def test_embedded_ui_hvac_system_auto(api: Api) -> None:
    # the thermostat's default view, resolved per mode from the device
    # properties: setpoint steppers + target label, the setpoint slider, and
    # Auto/Off/Heat/Cool mode buttons driving setThermostatMode
    api.state.register_qa(
        5010,
        "thermostat",
        "com.fibaro.hvacSystemAuto",
        {
            "thermostatMode": "Auto",
            "heatingThermostatSetpoint": 20,
            "coolingThermostatSetpoint": 24,
            "hysteresis": 1,
            "unit": "C",
            "heatingThermostatSetpointCapabilitiesMin": 4,
            "heatingThermostatSetpointCapabilitiesMax": 30,
            "coolingThermostatSetpointCapabilitiesMin": 4,
            "coolingThermostatSetpointCapabilitiesMax": 30,
            "heatingThermostatSetpointStep": {"C": 0.5, "F": 1},
            "coolingThermostatSetpointStep": {"C": 0.5, "F": 1},
        },
    )
    data, status = api.dispatch("GET", "/flua/embeddedUI")
    assert status == 200
    view = data["5010"]
    rows = view["uiView"]

    def controls() -> tuple[dict, dict, dict, dict]:
        minus, label, plus = rows[0]["components"]
        return minus, label, plus, rows[1]["components"][0]

    # row 1: minus / target label / plus — in Auto the steppers move each
    # side of the deadband by hysteresis
    minus, label, plus, slider = controls()
    assert minus["action"] == "setHeatingThermostatSetpoint"
    assert minus["value"] == 19  # heating 20 - hysteresis 1
    assert plus["action"] == "setCoolingThermostatSetpoint"
    assert plus["value"] == 25  # cooling 24 + hysteresis 1
    assert label["text"] == "22°C"  # the average of 20 and 24
    # row 2: the setpoint slider — its range is inset by hysteresis so both
    # sides stay within the capabilities, and one drag moves both setpoints
    assert slider["min"] == 5
    assert slider["max"] == 29
    assert [c["action"] for c in slider["calls"]] == [
        "setHeatingThermostatSetpoint",
        "setCoolingThermostatSetpoint",
    ]
    assert [c["offset"] for c in slider["calls"]] == [-1, 1]
    # rows 3-4: the mode buttons
    modes = [c["value"] for row in rows[2:] for c in row["components"]]
    assert modes == ["Auto", "Off", "Heat", "Cool"]
    assert all(c["action"] == "setThermostatMode" for row in rows[2:] for c in row["components"])
    # live values: the label and slider position follow the displayed target
    assert view["values"]["__hvacSetpointValue"]["text"] == "22°C"
    assert view["values"]["__hvacSetpoint"]["value"] == "22"

    def set_mode(mode: str) -> None:
        api.dispatch(
            "POST",
            "/plugins/updateProperty",
            {"deviceId": 5010, "propertyName": "thermostatMode", "value": mode},
            qa_id=5010,
        )

    # Heat mode: both controls drive the heating side over the full range
    set_mode("Heat")
    data, _ = api.dispatch("GET", "/flua/embeddedUI")
    rows = data["5010"]["uiView"]
    minus, label, plus, slider = controls()
    assert minus["action"] == "setHeatingThermostatSetpoint"
    assert minus["value"] == 19.5  # heating 20 - step 0.5
    assert plus["value"] == 20.5
    assert slider["action"] == "setHeatingThermostatSetpoint"
    assert slider["min"] == 4 and slider["max"] == 30
    assert "calls" not in slider
    assert label["text"] == "20°C"  # heating is the heat-mode target

    # Cool mode drives the cooling side
    set_mode("Cool")
    data, _ = api.dispatch("GET", "/flua/embeddedUI")
    rows = data["5010"]["uiView"]
    minus, label, plus, slider = controls()
    assert minus["action"] == "setCoolingThermostatSetpoint"
    assert minus["value"] == 23.5  # cooling 24 - step 0.5
    assert slider["action"] == "setCoolingThermostatSetpoint"
    assert label["text"] == "24°C"

    # Off: the setpoint controls are disabled and the label shows no target
    set_mode("Off")
    data, _ = api.dispatch("GET", "/flua/embeddedUI")
    rows = data["5010"]["uiView"]
    minus, label, plus, slider = controls()
    assert minus["disabled"] and plus["disabled"] and slider["disabled"]
    assert label["text"] == "--"
    assert data["5010"]["values"]["__hvacSetpoint"]["value"] == ""


def test_embedded_ui_hvac_cool_heat(api: Api) -> None:
    # the single-side hvac variants reuse the auto panel: same steppers,
    # label and slider, but only their mode set's buttons — Cool gets
    # Off/Cool driving setCoolingThermostatSetpoint, Heat gets Off/Heat
    # driving setHeatingThermostatSetpoint
    api.state.register_qa(
        5011,
        "cooler",
        "com.fibaro.hvacSystemCool",
        {
            "thermostatMode": "Cool",
            "coolingThermostatSetpoint": 23,
            "unit": "C",
            "coolingThermostatSetpointCapabilitiesMin": 4,
            "coolingThermostatSetpointCapabilitiesMax": 30,
            "coolingThermostatSetpointStep": {"C": 0.5, "F": 1},
        },
    )
    api.state.register_qa(
        5012,
        "heater",
        "com.fibaro.hvacSystemHeat",
        {
            "thermostatMode": "Heat",
            "heatingThermostatSetpoint": 20,
            "unit": "C",
            "heatingThermostatSetpointCapabilitiesMin": 4,
            "heatingThermostatSetpointCapabilitiesMax": 30,
            "heatingThermostatSetpointStep": {"C": 0.5, "F": 1},
        },
    )
    data, status = api.dispatch("GET", "/flua/embeddedUI")
    assert status == 200

    cool = data["5011"]
    minus, label, plus = cool["uiView"][0]["components"]
    assert minus["action"] == "setCoolingThermostatSetpoint"
    assert minus["value"] == 22.5  # cooling 23 - step 0.5
    assert plus["action"] == "setCoolingThermostatSetpoint"
    assert plus["value"] == 23.5
    slider = cool["uiView"][1]["components"][0]
    assert slider["action"] == "setCoolingThermostatSetpoint"
    assert slider["min"] == 4 and slider["max"] == 30
    assert label["text"] == "23°C"
    # one mode row: Off and Cool (no Auto, no Heat)
    assert cool["uiView"][2:] == [
        {
            "style": {"weight": "1.0"},
            "type": "horizontal",
            "components": [
                {"type": "button", "name": "__modeOff", "text": "Off",
                 "action": "setThermostatMode", "value": "Off"},
                {"type": "button", "name": "__modeCool", "text": "Cool",
                 "action": "setThermostatMode", "value": "Cool"},
            ],
        }
    ]
    assert cool["values"]["__hvacSetpointValue"]["text"] == "23°C"
    assert cool["values"]["__hvacSetpoint"]["value"] == "23"

    heat = data["5012"]
    minus, label, plus = heat["uiView"][0]["components"]
    assert minus["action"] == "setHeatingThermostatSetpoint"
    assert minus["value"] == 19.5  # heating 20 - step 0.5
    assert plus["value"] == 20.5
    assert heat["uiView"][1]["components"][0]["action"] == "setHeatingThermostatSetpoint"
    assert label["text"] == "20°C"
    assert [c["value"] for c in heat["uiView"][2]["components"]] == ["Off", "Heat"]
    assert heat["values"]["__hvacSetpointValue"]["text"] == "20°C"

    # Off disables the setpoint controls on the single-side types too
    api.dispatch(
        "POST",
        "/plugins/updateProperty",
        {"deviceId": 5012, "propertyName": "thermostatMode", "value": "Off"},
        qa_id=5012,
    )
    data, _ = api.dispatch("GET", "/flua/embeddedUI")
    minus, label, plus = data["5012"]["uiView"][0]["components"]
    assert minus["disabled"] and plus["disabled"]
    assert data["5012"]["uiView"][1]["components"][0]["disabled"]
    assert label["text"] == "--"


def test_icons_served_offline_from_catalog(api: Api) -> None:
    # GET /icons serves the checked-in HC3 icon library (scripts/
    # extract_icons.py) so QA deviceIcon ids align with the real controller;
    # ?deviceType= filters to that type's sets and unknown types 404
    data, status = api.dispatch("GET", "/icons")
    assert status == 200
    assert set(data) == {"device", "room", "scene"}
    assert len(data["device"]) > 100
    entry = data["device"][0]
    assert {"id", "deviceType", "iconSetName"} <= set(entry)

    data, status = api.dispatch("GET", "/icons?deviceType=com.fibaro.binarySwitch")
    assert status == 200
    assert isinstance(data, list) and data
    assert all(e["deviceType"] == "com.fibaro.binarySwitch" for e in data)

    assert api.dispatch("GET", "/icons?deviceType=com.fibaro.noSuchType") == (None, 404)


def test_icon_map_serves_device_icon_lookup(api: Api) -> None:
    # GET /flua/iconMap: deviceIcon id -> {set, file} for the viewer's
    # <img> tags, plus each set's full file list for live state switching;
    # every catalog id maps to a set whose default file exists in its list
    data, status = api.dispatch("GET", "/flua/iconMap")
    assert status == 200
    assert data["icons"]["300"] == {"set": "ButtonSwitchV2", "file": "ButtonSwitchV2.svg"}
    assert "ButtonSwitchV20.svg" in data["sets"]["ButtonSwitchV2"]
    root = Path(__file__).resolve().parent.parent
    catalog = json.loads((root / "src/flua/devices/icons.json").read_text())["data"]["device"]
    manifest_files = json.loads(
        (root / "src/flua/devices/icon_manifest.json").read_text()
    )["files"]
    for entry in catalog:
        mapped = data["icons"].get(str(entry["id"]))
        assert mapped, f"catalog id {entry['id']} not mapped"
        assert mapped["set"] == entry["iconSetName"]
        assert mapped["file"] in manifest_files[entry["iconSetName"]]
        if re.fullmatch(r"^User\d+$", entry["iconSetName"]):
            # user-uploaded sets list only their provider family's state
            # files (single: base; binary: 0/100; multilevel: 0..100;
            # shutter: named states) — pinned against the production map
            from flua.devices import USER_FAMILY_STATES, USER_ICON_FAMILY

            family = USER_ICON_FAMILY.get(entry.get("deviceType", ""), "single")
            ext = os.path.splitext(mapped["file"])[1]
            expected = [f"{entry['iconSetName']}{s}{ext}" for s in USER_FAMILY_STATES[family]]
            if family in ("binary", "multilevel"):
                default = next(
                    n for n in expected if n.startswith(entry["iconSetName"] + "0.")
                )
            elif family == "baseShutter":
                default = next(
                    (
                        n
                        for n in expected
                        if n.startswith(entry["iconSetName"] + "Closed.")
                    ),
                    expected[0],
                )
            else:
                default = expected[0]
            assert data["sets"][entry["iconSetName"]] == expected
            assert mapped["file"] == default
        else:
            assert data["sets"][entry["iconSetName"]] == sorted(
                manifest_files[entry["iconSetName"]]
            )


def test_readonly_mode_refuses_remote_writes_at_the_gate() -> None:
    # --%%mode:readonly: GETs fall through to the remote HC3, mutating
    # verbs are refused with 403 before they ever reach the controller;
    # a non-readonly QA's writes pass unchanged
    calls: list[str] = []

    class _Remote:
        def request(self, method, path, query, body, version=None):
            calls.append(f"{method} {path}")
            return {}, 200

    class _Engine:
        clock = None

        def qa_is_offline(self, qa_id):
            return False

        def qa_is_readonly(self, qa_id):
            return qa_id == 5000

        def qa_readonly_call(self, qa_id):
            return False

        def mark_db_dirty(self):
            pass

        def trace_event(self, category, qa_id, data):
            pass

    api = Api()
    api._engine = _Engine()
    api._remote = _Remote()
    data, status = api.dispatch("GET", "/devices/45", qa_id=5000)
    assert status == 200
    assert calls == ["GET /devices/45"]
    data, status = api.dispatch("PUT", "/devices/45", {"name": "x"}, qa_id=5000)
    assert status == 403
    assert calls == ["GET /devices/45"]  # the write never reached the HC3
    data, status = api.dispatch("PUT", "/devices/45", {"name": "x"}, qa_id=5001)
    assert status == 200
    assert calls == ["GET /devices/45", "PUT /devices/45"]


def test_readonly_plus_call_unlocks_device_actions_only() -> None:
    # --%%mode:readonly+call: fibaro.call's POST /devices/{id}/action/
    # passes through (test code flips a light), every other mutating verb
    # stays refused — and plain readonly blocks even the action
    calls: list[str] = []

    class _Remote:
        def request(self, method, path, query, body, version=None):
            calls.append(f"{method} {path}")
            return {}, 200

    class _Engine:
        clock = None

        def qa_is_offline(self, qa_id):
            return False

        def qa_is_readonly(self, qa_id):
            return True

        def qa_readonly_call(self, qa_id):
            return qa_id == 5000

        def mark_db_dirty(self):
            pass

        def trace_event(self, category, qa_id, data):
            pass

    api = Api()
    api._engine = _Engine()
    api._remote = _Remote()
    data, status = api.dispatch("POST", "/devices/45/action/turnOn", {}, qa_id=5000)
    assert status == 200
    assert calls == ["POST /devices/45/action/turnOn"]
    data, status = api.dispatch("PUT", "/devices/45", {"name": "x"}, qa_id=5000)
    assert status == 403
    data, status = api.dispatch("DELETE", "/devices/45", qa_id=5000)
    assert status == 403
    assert calls == ["POST /devices/45/action/turnOn"]  # only the action went out
    data, status = api.dispatch("POST", "/devices/45/action/turnOn", {}, qa_id=5001)
    assert status == 403  # plain readonly refuses even the action
