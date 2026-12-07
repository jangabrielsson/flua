"""QuickApp model: isolated environments, per-QA timers, config copy."""

import asyncio
import json
import logging
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytest.importorskip("lupa")

from flua.engine import LuaEngine  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent.parent


async def wait_until(predicate, timeout: float = 3.0) -> None:

    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition not met within timeout")
        await asyncio.sleep(0.01)


def qa_timer_count(engine: LuaEngine, qa_id: int) -> int:
    return engine.qa_timer_count(qa_id)


@pytest.mark.asyncio
async def test_update_property_device_icon_warns_on_unknown_id(tmp_path, capsys) -> None:
    # a QA setting a deviceIcon id the icon catalog does not know gets no
    # icon in the flua viewer — warn once so the placeholder-id case (a QA
    # with 'enter here the iconId when QA is running') is self-explanatory.
    # The update still applies: the HC3 renders its own icon for the id.
    script = tmp_path / "icon.lua"
    script.write_text(
        "--%%type:com.fibaro.binarySwitch\n"
        "function QuickApp:onInit()\n"
        "  self:updateProperty('deviceIcon', 999999)\n"
        "end\n"
    )
    engine = LuaEngine()
    await engine.start()
    try:
        engine.load_qa_file(str(script))
        await wait_until(lambda: not engine.has_pending_work())
        out = capsys.readouterr().out
        assert "deviceIcon 999999 is not in the icon catalog" in out
        device = engine.api.state.devices[5000]
        assert device["properties"]["deviceIcon"] == 999999  # applied, like the HC3
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_update_property_device_icon_known_id_is_silent(tmp_path, capsys) -> None:
    # a catalog id (751 = the generic device icon) must not warn
    script = tmp_path / "icon751.lua"
    script.write_text(
        "--%%type:com.fibaro.binarySwitch\n"
        "function QuickApp:onInit()\n"
        "  self:updateProperty('deviceIcon', 751)\n"
        "end\n"
    )
    engine = LuaEngine()
    await engine.start()
    try:
        engine.load_qa_file(str(script))
        await wait_until(lambda: not engine.has_pending_work())
        assert "deviceIcon" not in capsys.readouterr().out
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_qa_environments_are_isolated(tmp_path, capsys) -> None:
    a = tmp_path / "a.lua"
    a.write_text("x = 'from-a'\nsetTimeout(function() print('A', x) end, 20)\n")
    b = tmp_path / "b.lua"
    b.write_text("x = 'from-b'\nsetTimeout(function() print('B', x) end, 20)\n")
    engine = LuaEngine()
    await engine.start()
    try:
        id_a = engine.start_qa(str(a), None, {}, str(a))
        id_b = engine.start_qa(str(b), None, {}, str(b))
        assert id_a == 5000  # engine-assigned ids start at 5000
        assert id_b == 5001
        await wait_until(lambda: not engine.has_pending_work())
        # Python-side QA directory: ids in start order, resolved names, status
        assert engine.qa_ids() == [id_a, id_b]
        assert engine.qa_info(id_a)["name"] == "a"  # basename without suffix
        assert engine.qa_info(id_a)["loaded"] is True
        assert engine.qa_info(id_b)["name"] == "b"
        assert engine.qa_instance(id_a).name == "a"
        out = capsys.readouterr().out
        assert "A from-a" in out
        assert "B from-b" in out
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_qa_timers_are_tracked(tmp_path) -> None:
    a = tmp_path / "a.lua"
    a.write_text("setTimeout(function() end, 400)\nsetTimeout(function() end, 800)\n")
    b = tmp_path / "b.lua"
    b.write_text("setTimeout(function() end, 300)\n")
    engine = LuaEngine()
    await engine.start()
    try:
        id_a = engine.start_qa(str(a), None, {}, str(a))
        id_b = engine.start_qa(str(b), None, {}, str(b))
        # after the 0 ms bootstrap timers fire and the QAs schedule their
        # own timers, QA a tracks two and QA b tracks one
        await wait_until(
            lambda: qa_timer_count(engine, id_a) == 2 and qa_timer_count(engine, id_b) == 1
        )
        await wait_until(lambda: not engine.has_pending_work())
        assert qa_timer_count(engine, id_a) == 0  # fired timers untrack
        assert qa_timer_count(engine, id_b) == 0
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_qa_config_copy(tmp_path, capsys) -> None:
    a = tmp_path / "a.lua"
    a.write_text("print('CFG', _FLUA.config.name, _FLUA.config.speed)\n")
    engine = LuaEngine(speed=2.0, config={"speed": 2.0})
    await engine.start()
    try:
        # the CLI merges global config + the QA's local params into the copy
        engine.start_qa(str(a), None, {"speed": 2.0, "name": "qa-a"}, str(a))
        await wait_until(lambda: not engine.has_pending_work())
        assert "CFG qa-a 2.0" in capsys.readouterr().out
    finally:
        await engine.stop()


def test_cli_runs_multiple_qas_isolated(tmp_path) -> None:
    a = tmp_path / "a.lua"
    a.write_text(
        "--%%name:qa-a\nx = 'a'\nsetTimeout(function() print('A', x, _FLUA.config.name) end, 20)\n"
    )
    b = tmp_path / "b.lua"
    b.write_text(
        "--%%name:qa-b\n"
        "--%%instant:true\n"  # global param: copied up, last file wins
        "x = 'b'\n"
        "setTimeout(function() print('B', x, _FLUA.config.name); exit(0) end, 3600000)\n"
    )
    result = subprocess.run(
        [sys.executable, "-m", "flua", "--api", "local", str(a), str(b)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "A a qa-a" in result.stdout
    assert "B b qa-b" in result.stdout


def test_qa_g_aliases_its_own_environment(tmp_path) -> None:
    # the HC3 model: each QA is its own Lua state, _G IS its globals.
    # QA code using _G.xxx sees its own environment — writes stay inside
    # the QA, standard globals resolve through the same table
    a = tmp_path / "a.lua"
    a.write_text(
        "--%%name:g_a\n"
        "_G.marker = 'A'\n"
        "print('A', _G.marker, _G.print == print)\n"
        "exit(0)\n"
    )
    b = tmp_path / "b.lua"
    b.write_text(
        "--%%name:g_b\n"
        "print('B', tostring(_G.marker))\n"
        "exit(0)\n"
    )
    result = subprocess.run(
        [sys.executable, "-m", "flua", "--api", "local", str(a), str(b)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "A A true" in result.stdout  # _G is the QA's own environment
    assert "B nil" in result.stdout  # writes never leak into another QA


def test_qa_dofile_and_loadfile_run_in_qa_env(tmp_path) -> None:
    # dofile is rebound per QA (like require): a dofile'd file runs in the
    # QA's own environment and sees its globals. _FLUA.loadFile(path) is
    # the sanctioned loader for harness code — it returns a chunk bound to
    # the QA env. Raw load/loadfile still compile with the shared _G,
    # where fibaro/api/net are nil (pass the QA's _G explicitly there).
    a = tmp_path / "a.lua"
    a.write_text(
        "--%%name:loader_env\n"
        "local lib = _FLUA.mainPath .. 'lib.lua'\n"
        "local f = io.open(lib, 'w')\n"
        "f:write(\"print('LIB', fibaro ~= nil, api ~= nil, net ~= nil)\\n\")\n"
        "f:close()\n"
        "print('QA', fibaro ~= nil, api ~= nil)\n"
        "dofile(lib)\n"
        "local chunk = _FLUA.loadFile(lib)\n"
        "print('CHUNK', type(chunk))\n"
        "chunk()\n"
        "local raw = load(\"print('RAW', tostring(fibaro))\", 't')\n"
        "raw()\n"
        "os.remove(lib)\n"
        "exit(0)\n"
    )
    result = subprocess.run(
        [sys.executable, "-m", "flua", "--api", "local", str(a)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "QA true true" in result.stdout
    assert result.stdout.count("LIB true true true") == 2  # dofile + _FLUA.loadFile
    assert "CHUNK function" in result.stdout
    assert "RAW\tnil" in result.stdout  # raw load still compiles with the shared _G


@pytest.mark.asyncio
async def test_bundled_library_dollar_files(tmp_path, capsys) -> None:
    # --%%file:$name.lua loads a library bundled WITH flua
    # (src/flua/lua/lib, shipped in the wheel) — it behaves like any QA
    # file: loads before main, travels in the .fqa export
    script = tmp_path / "bundled.lua"
    script.write_text(
        "--%%name:bundled_test\n"
        "--%%type:com.fibaro.binarySwitch\n"
        "--%%file:$event_mgr.lua,evm\n"
        "-- --------------- EOH ---------------\n"
        "function QuickApp:onInit()\n"
        "  print('HAS', fibaro.EventMgr ~= nil, fibaro.midnight ~= nil)\n"
        "  exit(0)\n"
        "end\n"
    )
    engine = LuaEngine()
    await engine.start()
    try:
        qa_id, err = engine.load_qa_file(str(script))
        assert err is None, err
        await asyncio.sleep(0.3)
        # the bundled file is part of the QA's file set (it ships in .fqa)
        files = engine.qa_file_list(qa_id)
        assert {f["name"] for f in files} == {"main", "evm"}
        export = engine.qa_export(qa_id)
        assert "EventMgr" in next(f["content"] for f in export["files"] if f["name"] == "evm")
    finally:
        await engine.stop()
    out = capsys.readouterr().out
    assert "HAS true true" in out  # the bundled lib's globals are available


def test_bundled_library_errors(tmp_path) -> None:
    # a missing bundled lib or a path-escape attempt is a loud error
    engine = LuaEngine()
    bad = tmp_path / "bad.lua"
    bad.write_text(
        "--%%name:bad\n--%%file:$nope.lua,xxx\n-- --------------- EOH ---------------\n"
        "function QuickApp:onInit() end\n"
    )
    _qa_id, err = engine.load_qa_file(str(bad))
    assert err and "bundled library not found" in err
    escape = tmp_path / "esc.lua"
    escape.write_text(
        "--%%name:esc\n--%%file:$../evil.lua,xxx\n-- --------------- EOH ---------------\n"
        "function QuickApp:onInit() end\n"
    )
    _qa_id2, err2 = engine.load_qa_file(str(escape))
    assert err2 and "bad bundled library name" in err2


def test_include_directive_adds_files_to_a_qa(tmp_path) -> None:
    # a QA includes a defaults file whose --%%file entries append to the
    # QA's own files; both paths resolve relative to the main file
    (tmp_path / "defaults.lua").write_text("--%%file:extra.lua,extra\n")
    (tmp_path / "extra.lua").write_text("print('EXTRA LOADED')\nfibaro.foo = 'FOO'\n")
    (tmp_path / "lib.lua").write_text("print('LIB LOADED')\nfunction helper() return 42 end\n")
    (tmp_path / "main.lua").write_text(
        "--%%name:with_defaults\n"
        "--%%type:com.fibaro.binarySwitch\n"
        "--%%include:defaults.lua\n"
        "--%%file:lib.lua,lib\n"
        "-- --------------- EOH ---------------\n"
        "function QuickApp:onInit()\n"
        "  print('MAIN', fibaro.foo, helper())\n"
        "end\n"
    )
    result = subprocess.run(
        [sys.executable, "-m", "flua", "--api", "local", "main.lua"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "EXTRA LOADED" in result.stdout  # the included file's file loads first
    assert "LIB LOADED" in result.stdout  # the QA's own file still loads
    assert "MAIN FOO 42" in result.stdout  # both sets are available in main


def test_example_self_test_passes_and_exits_zero() -> None:
    # examples/selfTest.lua is the living fixture for the self-test pattern
    # (assert inside the QA, exit with the failure count): the example must
    # keep passing — it is the canonical sample agents copy from
    result = subprocess.run(
        [sys.executable, "-m", "flua", "--api", "local", "examples/selfTest.lua"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "PASS: the device is visible in the sim" in result.stdout
    assert "PASS: updateProperty round trip (50)" in result.stdout
    assert "failures: 0" in result.stdout


@pytest.mark.asyncio
async def test_example_label_svg_v1_route(tmp_path) -> None:
    # examples/label-svg.lua — the v1 label-HTML route for inline SVG art:
    # base64 <img> set as the label's text at boot (the known-good HC3
    # pattern, live-verified in the legacy view)
    engine = LuaEngine()
    await engine.start()
    try:
        qa_id = engine.load_qa_file(str(REPO_ROOT / "examples" / "label-svg.lua"))[0]

        def svg_set() -> bool:
            device, _ = engine.api.dispatch("GET", f"/devices/{qa_id}")
            label = device["properties"]["uiView"][0]["components"][0]
            return '<img src="data:image/svg+xml;base64,' in str(label["text"])

        await wait_until(svg_set)
        device, status = engine.api.dispatch("GET", f"/devices/{qa_id}")
        assert status == 200
        assert device["properties"]["useUiView"] is False  # deliberately v1
        label = device["properties"]["uiView"][0]["components"][0]
        assert label["type"] == "label"
        # the base64 payload decodes back to the SVG
        import base64

        payload = label["text"].split("base64,")[1].split('"')[0]
        assert base64.b64decode(payload).decode().strip().startswith("<svg")
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_example_ui3children_three_views_and_action_delivery(tmp_path, capsys) -> None:
    # examples/ui-3-children.lua — three children, one shared Child class:
    # A a tabbed uiView, B a collapsible, C a 6-button row + image; all
    # child-bound (actionName = the method) and a device action on C
    # delivers to the class (plain args).
    engine = LuaEngine()
    await engine.start()
    try:
        qa_id = engine.load_qa_file(str(REPO_ROOT / "examples" / "ui-3-children.lua"))[0]

        def three_children() -> bool:
            return (
                sum(
                    1
                    for d in engine.api.state.devices.values()
                    if d.get("parentId") == qa_id and d.get("id", 0) >= 900000
                )
                == 3
            )

        await wait_until(three_children)
        children = sorted(
            (
                d
                for d in engine.api.state.devices.values()
                if d.get("parentId") == qa_id and d.get("id", 0) >= 900000
            ),
            key=lambda d: d["name"],
        )
        assert [c["name"] for c in children] == ["A", "B", "C"]
        a, b, c = (c["id"] for c in children)
        dev_a, _ = engine.api.dispatch("GET", f"/devices/{a}")
        tv = dev_a["properties"]["uiView"][0]["components"][0]
        assert tv["type"] == "tabView"
        assert tv["eventBinding"]["onTabChanged"][0]["params"]["actionName"] == "tabChanged"
        dev_b, _ = engine.api.dispatch("GET", f"/devices/{b}")
        col = dev_b["properties"]["uiView"][0]["components"][0]
        assert col["type"] == "collapsible"
        play = col["components"][1]["components"][0]
        assert play["eventBinding"]["onReleased"][0]["params"]["actionName"] == "play"
        dev_c, _ = engine.api.dispatch("GET", f"/devices/{c}")
        row = dev_c["properties"]["uiView"][0]["components"]
        assert len(row) == 6 and all(comp["type"] == "button" for comp in row)
        assert row[0]["eventBinding"]["onReleased"][0]["params"]["actionName"] == "press"
        assert dev_c["properties"]["uiView"][1]["components"][0]["type"] == "image"
        # an action on C delivers to the shared Child class
        status = engine.api.dispatch("POST", f"/devices/{c}/action/press", {"args": []})[1]
        assert status == 202
        await asyncio.sleep(0.4)
        assert "C Button pressed" in capsys.readouterr().out
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_rsrc_directive_injects_fibaro_rsrc_and_child_ui(tmp_path) -> None:
    # --%%rsrc:name:{rows} compiles to a CHILD uiView reachable as
    # fibaro.RSRC.name in the running QA (no physical file), and a child
    # created from it gets the child bindings.
    script = tmp_path / "rsrc.lua"
    script.write_text(
        "--%%rsrc:guiChild1:{{button=\"b\",text=\"B\",onReleased=\"press\"}}\n"
        "function QuickApp:onInit()\n"
        "  self:createChildDevice({\n"
        "    name = 'A', type = 'com.fibaro.floodSensor',\n"
        "    initialProperties = { uiView = fibaro.RSRC.guiChild1 },\n"
        "  })\n"
        "end\n"
        "function QuickApp:press() end\n"
    )
    engine = LuaEngine()
    await engine.start()
    try:
        qa_id = engine.load_qa_file(str(script))[0]

        def child_ready() -> bool:
            return any(
                d.get("parentId") == qa_id and d.get("id", 0) >= 900000
                for d in engine.api.state.devices.values()
            )

        await wait_until(child_ready)
        child_id = next(
            d["id"]
            for d in engine.api.state.devices.values()
            if d.get("parentId") == qa_id and d.get("id", 0) >= 900000
        )
        device, _ = engine.api.dispatch("GET", f"/devices/{child_id}")
        btn = device["properties"]["uiView"][0]["components"][0]
        # the child model: actionName IS the method, json.array() for argless
        assert btn["eventBinding"]["onReleased"][0]["params"]["actionName"] == "press"
        assert btn["eventBinding"]["onReleased"][0]["params"]["args"] == []
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_repeated_rsrc_directives_extend_the_resource(tmp_path) -> None:
    # several --%%rsrc:<name>: directives accumulate rows under the name
    # (--%%u style — one directive is ONE row): a dict is a single element,
    # a list is several elements side by side
    script = tmp_path / "rsrc2.lua"
    script.write_text(
        "--%%rsrc:guiChild1:{{button=\"b\",text=\"B\",onReleased=\"press\"}}\n"
        "--%%rsrc:guiChild1:{{label=\"l\",text=\"L\"},{image=\"i\",url=\"x\"}}\n"
        "function QuickApp:onInit()\n"
        "  self:createChildDevice({\n"
        "    name = 'A', type = 'com.fibaro.floodSensor',\n"
        "    initialProperties = { uiView = fibaro.RSRC.guiChild1 },\n"
        "  })\n"
        "end\n"
        "function QuickApp:press() end\n"
    )
    engine = LuaEngine()
    await engine.start()
    try:
        qa_id = engine.load_qa_file(str(script))[0]

        def child_ready() -> bool:
            return any(
                d.get("parentId") == qa_id and d.get("id", 0) >= 900000
                for d in engine.api.state.devices.values()
            )

        await wait_until(child_ready)
        child_id = next(
            d["id"]
            for d in engine.api.state.devices.values()
            if d.get("parentId") == qa_id and d.get("id", 0) >= 900000
        )
        device, _ = engine.api.dispatch("GET", f"/devices/{child_id}")
        # two rows in directive order: the button row, then the
        # label-BESIDE-image row (the second directive's list shares a row)
        types = [
            [c["type"] for c in row["components"]]
            for row in device["properties"]["uiView"]
        ]
        assert types == [["button"], ["label", "image"]]
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_example_divider_child_ui(tmp_path) -> None:
    # examples/ui-divider.lua — the HC3's divider: a space element with
    # classes={'borderTop'} compiles to type space in the child's uiView
    engine = LuaEngine()
    await engine.start()
    try:
        qa_id = engine.load_qa_file(str(REPO_ROOT / "examples" / "ui-divider.lua"))[0]

        def child_ready() -> bool:
            return any(
                d.get("parentId") == qa_id and d.get("id", 0) >= 900000
                for d in engine.api.state.devices.values()
            )

        await wait_until(child_ready)
        child_id = next(
            d["id"]
            for d in engine.api.state.devices.values()
            if d.get("parentId") == qa_id and d.get("id", 0) >= 900000
        )
        device, _ = engine.api.dispatch("GET", f"/devices/{child_id}")
        rows = [
            [c["type"] for c in row["components"]]
            for row in device["properties"]["uiView"]
        ]
        assert rows == [["label"], ["space"], ["label"], ["space"], ["button"], ["space"]]
        dividers = [
            c
            for row in device["properties"]["uiView"]
            for c in row["components"]
            if c["type"] == "space" and c.get("classes") == ["borderTop"]
        ]
        assert len(dividers) == 2
        btn = next(
            c
            for row in device["properties"]["uiView"]
            for c in row["components"]
            if c["type"] == "button"
        )
        assert btn["eventBinding"]["onReleased"][0]["params"]["actionName"] == "press"
        assert btn["style"]["color"] == "#2e9e5b"
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_example_child_ui_action_delivery(tmp_path, capsys) -> None:
    # examples/child-ui.lua — the HC3-verified child UI model: the child's
    # uiView binds the child class's methods as actionNames directly (no
    # UIAction wrapper, no uiCallbacks), and a device action on the child
    # delivers to the class via callAction — exactly like the HC3's onAction
    engine = LuaEngine()
    await engine.start()
    try:
        qa_id = engine.load_qa_file(str(REPO_ROOT / "examples" / "child-ui.lua"))[0]

        def child_ready() -> bool:
            return any(
                d.get("parentId") == qa_id and d.get("id", 0) >= 900000
                for d in engine.api.state.devices.values()
            )

        await wait_until(child_ready)
        child_id = next(
            d["id"]
            for d in engine.api.state.devices.values()
            if d.get("parentId") == qa_id and d.get("id", 0) >= 900000
        )
        device, _ = engine.api.dispatch("GET", f"/devices/{child_id}")
        tv = device["properties"]["uiView"][0]["components"][0]
        assert tv["type"] == "tabView"
        btn = tv["tabs"][0]["components"][0]["components"][0]
        assert btn["eventBinding"]["onReleased"][0]["params"]["actionName"] == "turnOn"
        # a device action on the child routes to the child class's method
        status = engine.api.dispatch(
            "POST", f"/devices/{child_id}/action/turnOn", {"args": []}
        )[1]
        assert status == 202
        await asyncio.sleep(0.4)
        assert "Tabs child Turn On pressed" in capsys.readouterr().out
        # and a value-carrying action passes the arg through (tabChanged)
        engine.api.dispatch(
            "POST", f"/devices/{child_id}/action/tabChanged", {"args": ["settings"]}
        )
        await asyncio.sleep(0.4)
        assert "Tabs child TAB CHANGED TO settings" in capsys.readouterr().out
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_child_reusing_main_uiaction_ui_view_routes_to_main_callbacks(
    tmp_path, capsys
) -> None:
    # flua's sim routing for main-QA-style (UIAction) bindings on a child:
    # they resolve through the main QA's uiCallbacks, so the MAIN's method
    # runs. (The live-verified child model is direct actionName bindings
    # -> the child class's method; this pins the degenerate copy case's
    # sim behavior, not an HC3 contract.)
    script = tmp_path / "main.lua"
    script.write_text(
        '--%%u:{button="onBtn",text="On",onReleased="turnOn"}\n'
        "function QuickApp:onInit()\n"
        "  self:createChildDevice({\n"
        "    name = 'A', type = 'com.fibaro.floodSensor',\n"
        "    initialProperties = { uiView = self.properties.uiView },\n"
        "  })\n"
        "end\n"
        "function QuickApp:turnOn() print('MAIN TURN ON') end\n"
    )
    engine = LuaEngine()
    await engine.start()
    try:
        qa_id = engine.load_qa_file(str(script))[0]

        def child_ready() -> bool:
            return any(
                d.get("parentId") == qa_id and d.get("id", 0) >= 900000
                for d in engine.api.state.devices.values()
            )

        await wait_until(child_ready)
        child_id = next(
            d["id"]
            for d in engine.api.state.devices.values()
            if d.get("parentId") == qa_id and d.get("id", 0) >= 900000
        )
        engine.api.dispatch(
            "GET",
            f"/plugins/callUIEvent?deviceID={child_id}&elementName=onBtn"
            "&eventType=onReleased",
        )
        await asyncio.sleep(0.4)
        assert "MAIN TURN ON" in capsys.readouterr().out
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_example_ui_probe_compiles_data_uri_and_collapsible() -> None:
    # examples/ui-probe.lua — the HC3 upload-test fixture: an inline SVG
    # data-URI image, a network image, and a collapsible with a callback
    engine = LuaEngine()
    await engine.start()
    try:
        qa_id = engine.load_qa_file(str(REPO_ROOT / "examples" / "ui-probe.lua"))[0]
        # the QA keeps itself alive (keepAlive) — wait for onInit's
        # updateView to land instead of the pending-work drain

        def svg_url_set() -> bool:
            device, _ = engine.api.dispatch("GET", f"/devices/{qa_id}")
            url = device["properties"]["uiView"][0]["components"][0]["url"]
            return str(url).startswith("data:image/svg+xml;base64,")

        await wait_until(svg_url_set)
        device, status = engine.api.dispatch("GET", f"/devices/{qa_id}")
        assert status == 200
        ui_view = device["properties"]["uiView"]
        svg = ui_view[0]["components"][0]
        assert svg["type"] == "image"
        # the boot-time updateView set a base64 data URI (the utf8 form
        # showed a placeholder on the HC3 app — the probe tests base64)
        assert svg["url"].startswith("data:image/svg+xml;base64,")
        net = ui_view[1]["components"][0]
        assert net["type"] == "image" and net["url"].startswith("https://")
        label = ui_view[2]["components"][0]
        assert label["type"] == "label"
        assert '<img src="data:image/svg+xml;base64,' in label["text"]
        col = ui_view[3]["components"][0]
        assert col["type"] == "collapsible"
        assert {"callback": "play", "eventType": "onReleased", "name": "play"} in device[
            "properties"
        ]["uiCallbacks"]
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_example_ui_extras_updateview_reaches_collapsible_and_image() -> None:
    # examples/ui-extras.lua — the image/collapsible living fixture: its
    # updateView timer patches a label INSIDE the collapsible body and the
    # image's url, then the run drains cleanly
    engine = LuaEngine()
    await engine.start()
    try:
        qa_id = engine.load_qa_file(str(REPO_ROOT / "examples" / "ui-extras.lua"))[0]
        await wait_until(lambda: not engine.has_pending_work())
        device, status = engine.api.dispatch("GET", f"/devices/{qa_id}")
        assert status == 200
        ui_view = device["properties"]["uiView"]
        img = ui_view[0]["components"][0]
        assert img["type"] == "image"
        assert img["url"] == "https://placehold.co/120x80?text=flua!"  # updated
        col = ui_view[1]["components"][0]
        assert col["type"] == "collapsible" and col["name"] == "favs"
        label = col["components"][0]["components"][0]
        assert label["text"] == "updated from updateView"  # patched inside the body
        # the button inside the collapsible routes through uiCallbacks
        assert {"callback": "play", "eventType": "onReleased", "name": "play"} in device[
            "properties"
        ]["uiCallbacks"]
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_example_tabs_updateview_reaches_nested_elements() -> None:
    # examples/tabs.lua — the living tabView fixture: its updateView timers
    # switch activeTab and patch a label INSIDE a tab (the recursive uiView
    # updateView path), then the run drains cleanly
    engine = LuaEngine()
    await engine.start()
    try:
        # tabs.lua declares --%%keep-alive:true (the --ui demo stays up);
        # the override restores the drain this test checks — keep-alive is
        # not what the test pins
        qa_id = engine.load_qa_file(
            str(REPO_ROOT / "examples" / "tabs.lua"), ["keep-alive:false"]
        )[0]
        await wait_until(lambda: not engine.has_pending_work())
        device, status = engine.api.dispatch("GET", f"/devices/{qa_id}")
        assert status == 200
        tv = device["properties"]["uiView"][0]["components"][0]
        assert tv["type"] == "tabView"
        assert [t["name"] for t in tv["tabs"]] == ["control", "settings", "about"]
        assert tv["activeTab"] == "about"  # the 1000ms timer switched it
        control_rows = tv["tabs"][0]["components"]
        label = control_rows[0]["components"][0]
        assert label["text"] == "updated from updateView"  # patched inside the tab
    finally:
        await engine.stop()


def test_examples_qa_pair_calls_each_other() -> None:
    # examples/qa3.lua + qa4.lua: QAs find each other by name and drive each
    # other through fibaro.call (device actions via the pump).
    result = subprocess.run(
        [sys.executable, "-m", "flua", "--api", "local", "examples/qa3.lua", "examples/qa4.lua"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "qa4: turning qa-three on" in result.stdout
    assert "qa3: turned on" in result.stdout
    assert "qa4: got qa3 is on" in result.stdout
    assert "qa4: turning qa-three off" in result.stdout
    assert "qa3: turned off" in result.stdout


def test_example_api_first_qa_gets_5000_and_getvalue(tmp_path) -> None:
    # fibaro.getValue(self.id, "value") — the QA's OWN device, first QA = 5000.
    # Self-contained script (examples/api.lua is a run-forever demo now, and
    # shared example files must not couple the suite to their lifetime).
    script = tmp_path / "api-demo.lua"
    script.write_text(
        "--%%name:api-demo\n"
        "--%%type:com.fibaro.multilevelSwitch\n"
        "function QuickApp:onInit()\n"
        "  print('Value:', fibaro.getValue(self.id, 'value'))\n"
        "end\n"
    )
    result = subprocess.run(
        [sys.executable, "-m", "flua", "--api", "local", str(script)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "[api-demo5000]" in result.stdout
    assert "Value: 0" in result.stdout  # the multilevelSwitch skeleton default


def test_mobdebug_e_bootstrap_does_not_consume_qa_id(tmp_path) -> None:
    # the VS Code mobdebug extension launches interpreters as
    # -l <package> -e "<debugger bootstrap>" <script> — the bootstrap must
    # run as a main-state preamble, NOT as QA 5000, so the script keeps 5000
    script = tmp_path / "api-demo.lua"
    script.write_text(
        "--%%name:api-demo\nfunction QuickApp:onInit() print('BOOT') end\n"
    )
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "flua",
            "--api",
            "local",
            "-l",
            "mobdebug",
            "-e",
            'require("mobdebug")',
            str(script),
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "[api-demo5000]" in result.stdout
    assert "api-demo5001" not in result.stdout


def test_mobdebug_bootstrap_does_not_hide_main_script_mode(tmp_path) -> None:
    # the injected -e bootstrap is the first spec, but the engine mode still
    # follows the MAIN SCRIPT's --%%mode directive (the peek must skip the
    # bootstrap) — without HC3 credentials a missed peek would exit with the
    # HC3_URL error instead of running offline
    script = tmp_path / "main.lua"
    script.write_text("--%%mode:offline\nprint('RAN')\n")
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "flua",
            "-l",
            "mobdebug",
            "-e",
            'require("mobdebug")',
            str(script),
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "mode offline" in result.stdout
    assert "RAN" in result.stdout


def test_debug_skip_system_flag_and_directive_reach_config(tmp_path) -> None:
    # the debugger's step-into skip reads _FLUA.config['debug-skip-system'];
    # both spellings — the CLI flag and the QA directive — must land there
    flag_script = tmp_path / "flag.lua"
    flag_script.write_text(
        "function QuickApp:onInit()\n"
        "  print('SKIP', tostring(_FLUA.config['debug-skip-system']))\n"
        "end\n"
    )
    result = subprocess.run(
        [sys.executable, "-m", "flua", "--api", "local", "--debug-skip-system", str(flag_script)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "SKIP true" in result.stdout

    directive_script = tmp_path / "directive.lua"
    directive_script.write_text(
        "--%%debug-skip-system:true\n"
        "function QuickApp:onInit()\n"
        "  print('SKIP', tostring(_FLUA.config['debug-skip-system']))\n"
        "end\n"
    )
    result = subprocess.run(
        [sys.executable, "-m", "flua", "--api", "local", str(directive_script)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "SKIP true" in result.stdout


@pytest.mark.asyncio
async def test_fibaro_get_returns_value_and_modified(tmp_path, capsys) -> None:
    script = tmp_path / "g.lua"
    script.write_text(
        "function QuickApp:onInit()\n"
        "  local v, m = fibaro.get(self.id, 'value')\n"
        "  print('GET', v, type(m) == 'number')\n"
        "  print('GVAL', fibaro.getValue(self.id, 'value'))\n"
        "end\n"
    )
    engine = LuaEngine()
    await engine.start()
    try:
        engine.start_qa(str(script), None, {}, str(script))
        await wait_until(lambda: not engine.has_pending_work())
        out = capsys.readouterr().out
        assert "GET false true" in out
        assert "GVAL false" in out
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_tag_bound_before_qa_code_runs(tmp_path, capsys) -> None:
    # __TAG is <name><id> from the moment the QA's files execute — a QA may
    # have no onInit at all, but its logs still carry the QA tag (not FLUA)
    script = tmp_path / "tagged.lua"
    script.write_text(
        "--%%name:tagged\n"
        "print('TAG', __TAG)\n"
    )
    engine = LuaEngine()
    await engine.start()
    try:
        engine.start_qa(str(script), None, {}, str(script))
        await wait_until(lambda: not engine.has_pending_work())
    finally:
        await engine.stop()
    out = capsys.readouterr().out
    assert "TAG tagged5000" in out
    # the default fibaro debug tag (print routes through it) is the same
    assert "[tagged5000]" in out


# -- dynamic loading (loadQAfromFile / loadQAfromString) ------------------------


@pytest.mark.asyncio
async def test_dynamic_load_from_file(tmp_path, capsys) -> None:
    target = tmp_path / "loaded.lua"
    target.write_text(
        "--%%name:loaded-qa\n"
        "--%%type:com.fibaro.remoteColorController\n"
        "function QuickApp:turnOn() print('LOADED ON', self.id) end\n"
    )
    loader = tmp_path / "loader.lua"
    loader.write_text(
        "setTimeout(function()\n"
        "  local id, err = _FLUA.loadQAfromFile('" + str(target) + "')\n"
        "  print('GOT', id, err)\n"
        "  if id then\n"
        "    fibaro.call(id, 'turnOn') -- same callback: must reach the new QA\n"
        "    local dev = api.get('/devices/'..id)\n"
        "    print('DEV', dev.name, dev.type, dev.roomID)\n"
        "  end\n"
        "end, 20)\n"
    )
    engine = LuaEngine()
    await engine.start()
    try:
        engine.start_qa(str(loader), None, {}, str(loader))
        await wait_until(lambda: not engine.has_pending_work())
    finally:
        await engine.stop()
    out = capsys.readouterr().out
    assert "GOT 5001" in out
    assert "LOADED ON 5001" in out
    # --%% annotations from the loaded file drive name/type; the type
    # skeleton supplies the default room
    assert "DEV loaded-qa com.fibaro.remoteColorController 219" in out


@pytest.mark.asyncio
async def test_dynamic_load_fqa_from_file(tmp_path, capsys) -> None:
    # _FLUA.loadFQAfromFile: unpack a .fqa package to a temp dir, then the
    # loadQAfromFile pipeline (name/type come from the package header)
    pack = tmp_path / "pack.fqa"
    pack.write_text(
        json.dumps(
            {
                "name": "packed-qa",
                "type": "com.fibaro.binarySwitch",
                "files": [
                    {
                        "name": "main",
                        "isMain": True,
                        "content": "function QuickApp:turnOn() print('PACKED ON', self.id) end\n",
                    }
                ],
            }
        )
    )
    loader = tmp_path / "loader.lua"
    loader.write_text(
        "setTimeout(function()\n"
        "  local id, err = _FLUA.loadFQAfromFile('" + str(pack) + "')\n"
        "  print('GOT', id, err)\n"
        "  if id then\n"
        "    fibaro.call(id, 'turnOn')\n"
        "    local dev = api.get('/devices/'..id)\n"
        "    print('DEV', dev.name, dev.type)\n"
        "  end\n"
        "end, 20)\n"
    )
    engine = LuaEngine()
    await engine.start()
    try:
        engine.start_qa(str(loader), None, {}, str(loader))
        await wait_until(lambda: not engine.has_pending_work())
    finally:
        await engine.stop()
    out = capsys.readouterr().out
    assert "GOT 5001" in out
    assert "PACKED ON 5001" in out
    assert "DEV packed-qa com.fibaro.binarySwitch" in out


@pytest.mark.asyncio
async def test_dynamic_load_fqa_rejects_non_package(tmp_path, capsys) -> None:
    # a non-.fqa file is rejected with the CLI's error, not loaded as a QA
    plain = tmp_path / "plain.lua"
    plain.write_text("print('x')\n")
    loader = tmp_path / "loader.lua"
    loader.write_text(
        "setTimeout(function()\n"
        "  local id, err = _FLUA.loadFQAfromFile('" + str(plain) + "')\n"
        "  print('BAD', id, err)\n"
        "end, 20)\n"
    )
    engine = LuaEngine()
    await engine.start()
    try:
        engine.start_qa(str(loader), None, {}, str(loader))
        await wait_until(lambda: not engine.has_pending_work())
    finally:
        await engine.stop()
    out = capsys.readouterr().out
    assert "BAD nil" in out
    assert "cannot open" in out


@pytest.mark.asyncio
async def test_load_sim_device_bundled(capsys) -> None:
    # _FLUA.loadSimDevice(name): load a simulated device bundled with flua
    # (shipped in the wheel), drive it with fibaro.call in the same callback,
    # and get a Lua error for unknown/bad names
    loader_code = (
        "setTimeout(function()\n"
        "  local temp = _FLUA.loadSimDevice('temperatureSensor')\n"
        "  print('LOADED', temp)\n"
        "  fibaro.call(temp, 'setValue', 21.5, 'C')  -- delivered via the pump\n"
        "  local motion = _FLUA.loadSimDevice('motionSensor')\n"
        "  fibaro.call(motion, 'breach')\n"
        "  setTimeout(function()\n"
        "    local dev = api.get('/devices/'..temp)\n"
        "    print('DEV', dev.type, dev.properties.value, dev.properties.unit)\n"
        "    local mdev = api.get('/devices/'..motion)\n"
        "    print('BREACH', mdev.properties.value)\n"
        "    fibaro.call(motion, 'clearBreach')\n"
        "    setTimeout(function()\n"
        "      mdev = api.get('/devices/'..motion)\n"
        "      print('CLEAR', mdev.properties.value)\n"
        "      local ok, err = pcall(_FLUA.loadSimDevice, 'noSuchDevice')\n"
        "      print('ERR', ok, err)\n"
        "      local ok2, err2 = pcall(_FLUA.loadSimDevice, '../etc/passwd')\n"
        "      print('ERR2', ok2, err2)\n"
        "      _FLUA.exit(0)  -- the sim devices' keepalive never drains; end the run\n"
        "    end, 50)\n"
        "  end, 50)\n"
        "end, 20)\n"
    )
    engine = LuaEngine()
    await engine.start()
    try:
        engine.start_qa(None, loader_code, {}, "loader")
        await wait_until(lambda: not engine.is_running())
    finally:
        await engine.stop()
    out = capsys.readouterr().out
    # the loader is 5000; the sim devices get the next engine-assigned ids
    assert "LOADED 5001" in out
    assert "DEV com.fibaro.temperatureSensor 21.5 C" in out
    # the sensor's value IS the breach state (no separate breached property)
    assert "BREACH true" in out
    assert "CLEAR false" in out
    # unknown names throw (the message lists what is bundled)
    assert "ERR false loadSimDevice: unknown sim device 'noSuchDevice'" in out
    assert "temperatureSensor" in out
    # path traversal is refused
    assert "ERR2 false loadSimDevice: bad sim device name" in out


@pytest.mark.asyncio
async def test_load_sim_device_pinned_to_device_id(capsys) -> None:
    # --%%deviceId pins the QA to a fixed device id (layer-2 device
    # emulation): loadSimDevice's directives pin a bundled device to the
    # real house device's id — the sim device IS the QA at that id
    loader_code = (
        "setTimeout(function()\n"
        "  local lamp = _FLUA.loadSimDevice('binarySwitch', {'deviceId:45'})\n"
        "  print('PINNED', lamp)\n"
        "  setTimeout(function()\n"
        "    local dev = api.get('/devices/45')\n"
        "    print('DEV', dev.name, dev.type, dev.id)\n"
        "    _FLUA.exit(0)\n"
        "  end, 50)\n"
        "end, 20)\n"
    )
    engine = LuaEngine()
    await engine.start()
    try:
        engine.start_qa(None, loader_code, {}, "loader")
        await wait_until(lambda: not engine.is_running())
    finally:
        await engine.stop()
    out = capsys.readouterr().out
    assert "PINNED 45" in out
    assert "DEV BinarySwitch com.fibaro.binarySwitch 45" in out


@pytest.mark.asyncio
async def test_load_sim_device_resolves_type_through_base_chain(capsys) -> None:
    # a full device type name resolves through the catalog's base-type
    # chain to the bundled template that implements it (a Fibaro physical
    # model like FGMS001 IS a motionSensor)
    loader_code = (
        "setTimeout(function()\n"
        "  local ms = _FLUA.loadSimDevice('com.fibaro.FGMS001')\n"
        "  print('LOADED', ms)\n"
        "  setTimeout(function()\n"
        "    local dev = api.get('/devices/'..ms)\n"
        "    print('DEV', dev.type)\n"
        "    _FLUA.exit(0)\n"
        "  end, 50)\n"
        "end, 20)\n"
    )
    engine = LuaEngine()
    await engine.start()
    try:
        engine.start_qa(None, loader_code, {}, "loader")
        await wait_until(lambda: not engine.is_running())
    finally:
        await engine.stop()
    out = capsys.readouterr().out
    assert "LOADED 5001" in out
    assert "DEV com.fibaro.motionSensor" in out


@pytest.mark.asyncio
async def test_device_id_pin_replaces_seeded_device(capsys, caplog) -> None:
    # a pinned QA takes over a seeded plain device's id (the house JSON's
    # metadata entry makes way for the live QA) — with a warning
    seed = {"devices": [{"id": 45, "name": "Kitchen lamp", "type": "com.fibaro.binarySwitch"}]}
    loader_code = (
        "setTimeout(function()\n"
        "  local id = _FLUA.loadSimDevice('binarySwitch', {'deviceId:45'})\n"
        "  print('ID', id)\n"
        "  _FLUA.exit(0)\n"
        "end, 20)\n"
    )
    with caplog.at_level(logging.WARNING, logger="flua.engine"):
        engine = LuaEngine(seed=seed)
        await engine.start()
        try:
            engine.start_qa(None, loader_code, {}, "loader")
            await wait_until(lambda: not engine.is_running())
        finally:
            await engine.stop()
    out = capsys.readouterr().out
    assert "ID 45" in out
    assert any("replaces" in r.message and "Kitchen lamp" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_device_id_pin_rejects_bad_ids(capsys) -> None:
    # device 1 is the controller itself, non-integers are rejected, and a
    # pin onto a running QA's id is an error (via pcall: loadSimDevice
    # throws the ValueError message)
    loader_code = (
        "setTimeout(function()\n"
        "  local ok, err = pcall(_FLUA.loadSimDevice, 'binarySwitch', {'deviceId:1'})\n"
        "  print('ONE', ok, err)\n"
        "  local ok2, err2 = pcall(_FLUA.loadSimDevice, 'binarySwitch', {'deviceId:nope'})\n"
        "  print('NAN', ok2, err2)\n"
        "  local lamp = _FLUA.loadSimDevice('binarySwitch')\n"
        "  local ok3, err3 = pcall(_FLUA.loadSimDevice, 'binarySwitch', {'deviceId:'..lamp})\n"
        "  print('TAKEN', ok3, err3)\n"
        "  _FLUA.exit(0)\n"
        "end, 20)\n"
    )
    engine = LuaEngine()
    await engine.start()
    try:
        engine.start_qa(None, loader_code, {}, "loader")
        await wait_until(lambda: not engine.is_running())
    finally:
        await engine.stop()
    out = capsys.readouterr().out
    assert "ONE false" in out and "device 1 is the controller" in out
    assert "NAN false" in out and "integer device id" in out
    assert "TAKEN false" in out and "already a running QA's id" in out


@pytest.mark.asyncio
async def test_bit32_and_bit_shims(capsys) -> None:
    # bit32/bit shims over the native operators: the HC3 (Lua 5.3) ships
    # bit32 — HC3 code and bundled libs (sha2) probe for it and fall back
    # to slow pure-Lua arithmetic without it. The shims keep bit32's
    # unsigned-32-bit domain (arshift fills with copies of bit 31).
    loader_code = (
        "print('BAND', bit32.band(0xff, 0x0f), bit32.bor(1, 2), bit32.bxor(5, 3))\n"
        "print('SHIFT', bit32.lshift(1, 8), bit32.rshift(256, 4), bit32.arshift(0x80000000, 31))\n"
        "print('ROT', bit32.lrotate(1, 1), bit32.rrotate(1, 1), bit32.bnot(0))\n"
        "print('BIT', bit.band(12, 10), bit.tobit(2^31 + 5), bit.tohex(-1))\n"
        "print('EX', bit32.extract(0x12345678, 8, 16), bit32.replace(0x12345678, 0xff, 8, 8))\n"
        "_FLUA.exit(0)\n"
    )
    engine = LuaEngine()
    await engine.start()
    try:
        engine.start_qa(None, loader_code, {}, "loader")
        await wait_until(lambda: not engine.is_running())
    finally:
        await engine.stop()
    out = capsys.readouterr().out
    assert "BAND 15 3 6" in out
    assert "SHIFT 256 16 4294967295" in out
    assert "ROT 2 2147483648 4294967295" in out
    assert "BIT 8 -2147483643 ffffffff" in out
    assert "EX 52 305463160" in out


@pytest.mark.asyncio
async def test_debugger_toggle_noops_without_debugger(capsys) -> None:
    # _FLUA.debuggerOff/On drop/reinstall the mobdebug line hook around
    # heavy computations; without an attached debugger they must no-op
    loader_code = (
        "_FLUA.debuggerOff()\n"
        "print('OFF-OK')\n"
        "_FLUA.debuggerOn()\n"
        "print('ON-OK', _FLUA.debuggerAttached(), _FLUA.debuggerMask())\n"
        "_FLUA.exit(0)\n"
    )
    engine = LuaEngine()
    await engine.start()
    try:
        engine.start_qa(None, loader_code, {}, "loader")
        await wait_until(lambda: not engine.is_running())
    finally:
        await engine.stop()
    out = capsys.readouterr().out
    assert "OFF-OK" in out and "ON-OK false nil" in out


@pytest.mark.asyncio
async def test_alarm_partition_qa_tracked_and_armed(capsys) -> None:
    # a deployed com.fibaro.alarmPartition QA IS a partition: it appears in
    # the list, arm dispatches its own action (armed flips through the QA's
    # updateProperty), and the mirror emits the alarm events
    loader_code = (
        "setTimeout(function()\n"
        "  local p = _FLUA.loadSimDevice('alarmPartition', {'name:Garage'})\n"
        "  print('QA', p)\n"
        "  setTimeout(function()\n"
        "    local parts = api.get('/alarms/v1/partitions')\n"
        "    local found = nil\n"
        "    for _, x in ipairs(parts) do if x.id == p then found = x end end\n"
        "    print('INLIST', found ~= nil, found and found.name)\n"
        "    api.post('/alarms/v1/partitions/'..p..'/actions/arm')\n"
        "    setTimeout(function()\n"
        "      local x = api.get('/alarms/v1/partitions/'..p)\n"
        "      print('ARMED', x.armed)\n"
        "      _FLUA.exit(0)\n"
        "    end, 50)\n"
        "  end, 50)\n"
        "end, 20)\n"
    )
    engine = LuaEngine()
    await engine.start()
    try:
        engine.start_qa(None, loader_code, {}, "loader")
        await wait_until(lambda: not engine.is_running())
    finally:
        await engine.stop()
    out = capsys.readouterr().out
    assert "INLIST true Garage" in out
    assert "ARMED true" in out


@pytest.mark.asyncio
async def test_alarm_events_reach_subscribers(capsys) -> None:
    # arming a state-owned partition emits AlarmPartitionArmedEvent /
    # HomeArmStateChangedEvent to RefreshStateSubscribers (the pump's feed
    # sweep delivers every recorded event — the route never enqueues itself)
    loader_code = (
        "local seen = {}\n"
        "local sub = RefreshStateSubscriber()\n"
        "sub:subscribe(function() return true end, function(e) seen[#seen + 1] = e.type end)\n"
        "sub:run()\n"
        "setTimeout(function()\n"
        "  local p = api.post('/alarms/v1/partitions', {name = 'Home'})\n"
        "  api.post('/alarms/v1/partitions/' .. p.id .. '/actions/arm')\n"
        "  setTimeout(function()\n"
        "    print('SEEN', json.encode(seen))\n"
        "    _FLUA.exit(0)\n"
        "  end, 50)\n"
        "end, 20)\n"
    )
    engine = LuaEngine()
    await engine.start()
    try:
        engine.start_qa(None, loader_code, {}, "loader")
        await wait_until(lambda: not engine.is_running())
    finally:
        await engine.stop()
    out = capsys.readouterr().out
    assert "AlarmPartitionArmedEvent" in out and "HomeDisarmStateChangedEvent" in out


@pytest.mark.asyncio
async def test_load_sim_device_roller_shutter(capsys) -> None:
    # the rollerShutter sim device mirrors the HC3's quickapp template:
    # open/close move value (99/0), stop halts without changing it, setValue
    # positions 0-99 — and the skeleton's empty value must not crash it
    loader_code = (
        "setTimeout(function()\n"
        "  local shutter = _FLUA.loadSimDevice('rollerShutter')\n"
        "  print('LOADED', shutter)\n"
        "  fibaro.call(shutter, 'close')\n"
        "  setTimeout(function()\n"
        "    local dev = api.get('/devices/'..shutter)\n"
        "    print('CLOSED', dev.properties.value)\n"
        "    fibaro.call(shutter, 'open')\n"
        "    setTimeout(function()\n"
        "      dev = api.get('/devices/'..shutter)\n"
        "      print('OPEN', dev.properties.value)\n"
        "      fibaro.call(shutter, 'setValue', 42)\n"
        "      setTimeout(function()\n"
        "        dev = api.get('/devices/'..shutter)\n"
        "        print('SET', dev.properties.value)\n"
        "        fibaro.call(shutter, 'stop')\n"
        "        setTimeout(function()\n"
        "          dev = api.get('/devices/'..shutter)\n"
        "          print('STOP', dev.properties.value)\n"
        "          _FLUA.exit(0)\n"
        "        end, 50)\n"
        "      end, 50)\n"
        "    end, 50)\n"
        "  end, 50)\n"
        "end, 20)\n"
    )
    engine = LuaEngine()
    await engine.start()
    try:
        engine.start_qa(None, loader_code, {}, "loader")
        await wait_until(lambda: not engine.is_running())
    finally:
        await engine.stop()
    out = capsys.readouterr().out
    assert "LOADED 5001" in out
    assert "CLOSED 0" in out
    assert "OPEN 99" in out
    assert "SET 42" in out
    assert "STOP 42" in out  # stop halts, the position stays


@pytest.mark.asyncio
async def test_class_declaration_parentheses_rule(capsys) -> None:
    # HC3 class syntax: a bare `class "A"` declares a class without a
    # parent; if parentheses are given they must carry the parent —
    # `class "A"()` is an error (flua asserts the same as the HC3)
    loader_code = (
        "setTimeout(function()\n"
        "  local ok, err = pcall(function()\n"
        "    local C = class 'A'()  -- empty parentheses: no parent given\n"
        "  end)\n"
        "  print('EMPTY', ok, err)\n"
        "  class 'B'\n"
        "  function B:__init() end\n"
        "  class 'C'(B)\n"
        "  function C:__init(...) B.__init(self, ...) end\n"
        "  print('PARENT', C() ~= nil)\n"
        "  _FLUA.exit(0)\n"
        "end, 20)\n"
    )
    engine = LuaEngine()
    await engine.start()
    try:
        engine.start_qa(None, loader_code, {}, "loader")
        await wait_until(lambda: not engine.is_running())
    finally:
        await engine.stop()
    out = capsys.readouterr().out
    assert "EMPTY false" in out and "Parent class must be provided" in out
    assert "PARENT true" in out


@pytest.mark.asyncio
async def test_load_sim_device_color_controller_no_recursion(capsys) -> None:
    # the colorController sim device's setColor <-> setColorComponents pair
    # must terminate — the change guard mirrors the HC3 template (without
    # it the two methods recurse into a stack overflow)
    loader_code = (
        "setTimeout(function()\n"
        "  local rgb = _FLUA.loadSimDevice('colorController')\n"
        "  fibaro.call(rgb, 'setColor', 255, 0, 0, 0)\n"
        "  setTimeout(function()\n"
        "    local dev = api.get('/devices/'..rgb)\n"
        "    print('COLOR', dev.properties.color)\n"
        "    fibaro.call(rgb, 'setColorComponents', {red = 0, green = 255, blue = 0, white = 0})\n"
        "    setTimeout(function()\n"
        "      dev = api.get('/devices/'..rgb)\n"
        "      print('COLOR2', dev.properties.color)\n"
        "      _FLUA.exit(0)\n"
        "    end, 50)\n"
        "  end, 50)\n"
        "end, 20)\n"
    )
    engine = LuaEngine()
    await engine.start()
    try:
        engine.start_qa(None, loader_code, {}, "loader")
        await wait_until(lambda: not engine.is_running())
    finally:
        await engine.stop()
    out = capsys.readouterr().out
    assert "COLOR 255,0,0,0" in out
    assert "COLOR2 0,255,0,0" in out
    assert "stack overflow" not in out


@pytest.mark.asyncio
async def test_load_sim_device_with_directives(capsys) -> None:
    # the optional second argument overrides the device's --%% header, like
    # loadQAfromFile's: rename it and preset properties before it boots
    loader_code = (
        "setTimeout(function()\n"
        "  local t = _FLUA.loadSimDevice('temperatureSensor',\n"
        "    {'name:Hall temp', 'property:value=21.5', 'property:unit=C'})\n"
        "  setTimeout(function()\n"
        "    local dev = api.get('/devices/'..t)\n"
        "    print('DEV', dev.name, dev.properties.value, dev.properties.unit)\n"
        "    local ok, err = pcall(_FLUA.loadSimDevice, 'temperatureSensor', 'not-a-table')\n"
        "    print('BAD', ok, err)\n"
        "    _FLUA.exit(0)\n"
        "  end, 50)\n"
        "end, 20)\n"
    )
    engine = LuaEngine()
    await engine.start()
    try:
        engine.start_qa(None, loader_code, {}, "loader")
        await wait_until(lambda: not engine.is_running())
    finally:
        await engine.stop()
    out = capsys.readouterr().out
    assert "DEV Hall temp 21.5 C" in out
    assert "BAD false loadSimDevice: directives must be a table of strings" in out


@pytest.mark.asyncio
async def test_load_sim_device_alarm_endpoint(capsys) -> None:
    # the alarmEndpoint sim device: /alarms/v1/* serves built-in partitions,
    # deployed com.fibaro.alarmPartition QAs, and POST-created partitions —
    # arming a QA partition dispatches to the QA's own action
    loader_code = (
        "setTimeout(function()\n"
        "  _FLUA.loadSimDevice('alarmEndpoint')\n"
        "  local garden = _FLUA.loadSimDevice('alarmPartition', {'name:Garden'})\n"
        "  setTimeout(function()\n"
        "    local parts, s = api.get('/alarms/v1/partitions')\n"
        "    print('LIST', s, #parts, parts[1].name)\n"
        "    local _, s2 = api.post('/alarms/v1/partitions/' .. garden .. '/actions/arm')\n"
        "    print('ARM-QA', s2)\n"
        "    local p, s3 = api.post('/alarms/v1/partitions', {name = 'Garage'})\n"
        "    print('CREATE', s3, p.id, p.name)\n"
        "    local _, s4 = api.post('/alarms/v1/partitions/' .. p.id .. '/actions/arm')\n"
        "    print('ARM-CREATED', s4)\n"
        "    setTimeout(function()\n"
        "      local parts2, s6 = api.get('/alarms/v1/partitions')\n"
        "      local armed = {}\n"
        "      for _, p2 in ipairs(parts2) do armed[p2.name] = p2.armed end\n"
        "      print('LIST2', s6, json.encode(armed))\n"
        "      local gardenDev = api.get('/devices/' .. garden)\n"
        "      print('GARDEN-ARMED', gardenDev.properties.armed)\n"
        "      _FLUA.exit(0)\n"
        "    end, 100)\n"
        "  end, 100)\n"
        "end, 20)\n"
    )
    engine = LuaEngine()
    await engine.start()
    try:
        engine.start_qa(None, loader_code, {}, "loader")
        await wait_until(lambda: not engine.is_running())
    finally:
        await engine.stop()
    out = capsys.readouterr().out
    # the merged list: the deployed alarmPartition QA (the sim starts
    # partition-less — nothing is auto-created)
    assert "LIST 200 1 Garden" in out
    # arming the QA partition dispatches to the QA's own arm action
    assert "ARM-QA 202" in out
    assert "GARDEN-ARMED true" in out
    # POST creates a partition via the NATIVE route now (201 + {id}; the
    # endpoint's override only serves its own QA's calls) — arming it takes
    # effect
    assert "CREATE 201" in out
    assert "ARM-CREATED 202" in out
    assert "\"Garden\":true" in out and "\"Garage\":true" in out


@pytest.mark.asyncio
async def test_load_sim_device_alarm_endpoint_live_tracking(capsys) -> None:
    # deployed alarmPartition QAs are tracked live: a QA started AFTER the
    # endpoint is adopted via DeviceCreatedEvent, and direct arm/breach on
    # the QA (bypassing the endpoint) emit the alarm + home-level events
    loader_code = (
        "setTimeout(function()\n"
        "  _FLUA.loadSimDevice('alarmEndpoint')\n"
        "  setTimeout(function()\n"
        "    local garden = _FLUA.loadSimDevice('alarmPartition', {'name:Garden'})\n"
        "    setTimeout(function()\n"
        "      local parts, s = api.get('/alarms/v1/partitions')\n"
        "      print('LIST', s, #parts, parts[1] and parts[1].name)\n"
        "      fibaro.call(garden, 'arm')          -- direct: not via the endpoint\n"
        "      fibaro.call(garden, 'breached', true)\n"
        "      setTimeout(function()\n"
        "        local parts2 = api.get('/alarms/v1/partitions')\n"
        "        local state = {}\n"
        "        for _, p in ipairs(parts2) do\n"
        "          state[p.name] = tostring(p.armed) .. '/' .. tostring(p.breached)\n"
        "        end\n"
        "        print('LIST2', json.encode(state))\n"
        "        local feed = api.get('/refreshStates')\n"
        "        local types = {}\n"
        "        for _, e in ipairs(feed.events or {}) do types[#types + 1] = e.type end\n"
        "        print('FEED', json.encode(types))\n"
        "        _FLUA.exit(0)\n"
        "      end, 100)\n"
        "    end, 100)\n"
        "  end, 100)\n"
        "end, 20)\n"
    )
    engine = LuaEngine()
    await engine.start()
    try:
        engine.start_qa(None, loader_code, {}, "loader")
        await wait_until(lambda: not engine.is_running())
    finally:
        await engine.stop()
    out = capsys.readouterr().out
    # the late-started QA appears in the merged list
    assert "LIST 200 1 Garden" in out
    # direct QA arm/breach emit the partition-level and home-level events
    feed_line = next(line for line in out.splitlines() if "FEED " in line)
    for event_type in (
        "AlarmPartitionArmedEvent",
        "HomeDisarmStateChangedEvent",
        "AlarmPartitionBreachedEvent",
        "HomeBreachedEvent",
    ):
        assert event_type in feed_line
    # the cache reflects the QA's own transitions
    assert "\"Garden\":\"true/true\"" in out


@pytest.mark.asyncio
async def test_load_sim_device_alarm_panel(capsys) -> None:
    # the alarmPanel sim device: a UI over /alarms/v1/* — the select lists
    # the partitions, picking one updates the info label, Arm arms it
    loader_code = (
        "setTimeout(function()\n"
        "  _FLUA.loadSimDevice('alarmEndpoint')\n"
        "  _FLUA.loadSimDevice('alarmPanel')\n"
        "  local garden = _FLUA.loadSimDevice('alarmPartition', {'name:Garden'})\n"
        "  setTimeout(function()\n"
        "    local view = api.get('/plugins/getView?id=5002')\n"
        "    local texts = {}\n"
        "    for _, row in ipairs(view['$jason']['body']['sections']['items']) do\n"
        "      for _, c in ipairs(row['components']) do\n"
        "        if c.name == 'partition' then\n"
        "          for _, o in ipairs(c.options or {}) do texts[#texts + 1] = o.text end\n"
        "        end\n"
        "      end\n"
        "    end\n"
        "    print('OPTIONS', json.encode(texts))\n"
        "    api.get('/plugins/callUIEvent?deviceID=5002&elementName=partition'\n"
        "      .. '&eventType=onToggled&value=' .. garden)\n"
        "    setTimeout(function()\n"
        "      api.get('/plugins/callUIEvent?deviceID=5002&elementName=btnArm'\n"
        "        .. '&eventType=onReleased')\n"
        "      setTimeout(function()\n"
        "        local view2 = api.get('/plugins/getView?id=5002')\n"
        "        local info = ''\n"
        "        for _, row in ipairs(view2['$jason']['body']['sections']['items']) do\n"
        "          for _, c in ipairs(row['components']) do\n"
        "            if c.name == 'lblInfo' then info = c.text or '' end\n"
        "          end\n"
        "        end\n"
        "        print('INFO', info)\n"
        "        local gardenDev = api.get('/devices/' .. garden)\n"
        "        print('GARDEN-ARMED', gardenDev.properties.armed)\n"
        "        _FLUA.exit(0)\n"
        "      end, 100)\n"
        "    end, 100)\n"
        "  end, 100)\n"
        "end, 20)\n"
    )
    engine = LuaEngine()
    await engine.start()
    try:
        engine.start_qa(None, loader_code, {}, "loader")
        await wait_until(lambda: not engine.is_running())
    finally:
        await engine.stop()
    out = capsys.readouterr().out
    # the select lists the deployed Garden QA (the sim starts
    # partition-less)
    assert 'OPTIONS ["Garden"]' in out
    # picking Garden + pressing Arm drives the endpoint: label + device state
    assert "Garden (id" in out and "armed" in out
    assert "GARDEN-ARMED true" in out


@pytest.mark.asyncio
async def test_updateproperty_type_mismatch_warns(capsys) -> None:
    # updateProperty with a value that does not fit the schema's declared
    # type/enum warns (the HC3 coerces silently); fitting values stay quiet
    loader_code = (
        "--%%name:TypeWarn\n"
        "--%%type:com.fibaro.binarySwitch\n"
        "function QuickApp:onInit()\n"
        "  self:updateProperty('value', true)      -- bool: fine\n"
        "  self:updateProperty('value', 'yes')     -- mismatch\n"
        "  self:updateProperty('deviceRole', 'Lamp') -- out of enum\n"
        "  print('DONE', tostring(self.properties.value))\n"
        "  exit(0)\n"
        "end\n"
    )
    engine = LuaEngine()
    await engine.start()
    try:
        engine.start_qa(None, loader_code, {}, "typewarn")
        await wait_until(lambda: not engine.has_pending_work())
    finally:
        await engine.stop()
    out = capsys.readouterr().out
    assert "DONE yes" in out  # the HC3-style coercion still happened
    assert "property 'value' is declared bool, got str" in out
    assert "property 'deviceRole' value 'Lamp'" in out


@pytest.mark.asyncio
async def test_stub_api_warning_default_on_and_deduped(capsys) -> None:
    # a QA calling a shape-only stub route gets ONE warning per route (the
    # stubs answer 200 with plausible empty data); real routes stay silent
    loader_code = (
        "setTimeout(function()\n"
        "  local a, s1 = api.get('/alarms/v1/devices')\n"
        "  print('STUB', s1, json.encode(a))\n"
        "  local b, s2 = api.get('/alarms/v1/devices')  -- same route again\n"
        "  print('STUB2', s2, json.encode(b))\n"
        "  local c, s3 = api.get('/devices')\n"
        "  print('REAL', s3, type(c) == 'table')\n"
        "  _FLUA.exit(0)\n"
        "end, 20)\n"
    )
    engine = LuaEngine()
    await engine.start()
    try:
        engine.start_qa(None, loader_code, {}, "loader")
        await wait_until(lambda: not engine.is_running())
    finally:
        await engine.stop()
    out = capsys.readouterr().out
    # the stub still answers 200 with the HC3 shape
    assert "STUB 200" in out and "STUB2 200" in out and "REAL 200" in out
    # ...and warns exactly once for it, never for the real route
    assert out.count("shape-only stub") == 1
    assert "GET /alarms/v1/devices is a shape-only stub" in out
    assert "GET /devices is a shape-only stub" not in out


@pytest.mark.asyncio
async def test_stub_api_warning_opt_out(capsys) -> None:
    # --%%warn:stubApi=false silences the stub channel (the scalar
    # --%%warn:false silences everything); here the QA's config is passed
    # directly (the CLI parses code headers, the engine does not)
    loader_code = (
        "setTimeout(function()\n"
        "  local a, s = api.get('/alarms/v1/devices')\n"
        "  print('STUB', s, json.encode(a))\n"
        "  _FLUA.exit(0)\n"
        "end, 20)\n"
    )
    engine = LuaEngine()
    await engine.start()
    try:
        engine.start_qa(None, loader_code, {"warn": {"stubApi": False}}, "loader")
        await wait_until(lambda: not engine.is_running())
    finally:
        await engine.stop()
    out = capsys.readouterr().out
    assert "STUB 200" in out
    assert "shape-only stub" not in out


def test_cli_directive_injection(tmp_path) -> None:
    # -D/--directive injects --%% lines as if appended to every QA's header —
    # testing foreign code without editing it
    script = tmp_path / "app.lua"
    script.write_text(
        "--%%name:original\n"
        "print('OK')\n"
        "setTimeout(function()\n"
        "  local dev = api.get('/devices/'.._FLUA.qaId)\n"
        "  local qv = dev.properties.quickAppVariables[1]\n"
        "  print('X', qv and qv.name, qv and qv.value)\n"
        "  exit(0)\n"
        "end, 10)\n"
    )
    result = subprocess.run(
        [sys.executable, "-m", "flua", "-D", "name:injected", "-D", "var:x=42", str(script)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "[injected5000]: OK" in result.stdout  # the injected name wins
    assert "[injected5000]: X x 42" in result.stdout  # and the injected var exists
    # an empty -D is rejected up front
    result = subprocess.run(
        [sys.executable, "-m", "flua", "-D", "", str(script)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode != 0 and "-D needs a directive" in result.stderr


def test_cli_directory_override_file(tmp_path) -> None:
    # .flua-directives next to the main file overrides the QA's own header
    # (tester wins), and -D wins over the file — the zero-config way to test
    # foreign QAs from VS Code (no QA edits, no launch.json edits)
    script = tmp_path / "app.lua"
    script.write_text(
        "--%%name:original\n"
        "--%%var:host='old'\n"
        "print('OK')\n"
        "setTimeout(function()\n"
        "  local dev = api.get('/devices/'.._FLUA.qaId)\n"
        "  local qv = dev.properties.quickAppVariables[1]\n"
        "  print('X', dev.name, qv and qv.name, qv and qv.value)\n"
        "  exit(0)\n"
        "end, 10)\n"
    )
    (tmp_path / ".flua-directives").write_text(
        "--%%name:overridden\n--%%var:host='new'\n"
    )
    result = subprocess.run(
        [sys.executable, "-m", "flua", str(script)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "[overridden5000]: OK" in result.stdout  # the file wins over the header
    assert "[overridden5000]: X overridden host new" in result.stdout
    # -D wins over the override file (explicit beats implicit)
    result = subprocess.run(
        [sys.executable, "-m", "flua", "-D", "name:cli", str(script)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "[cli5000]: OK" in result.stdout
    assert "[cli5000]: X cli host new" in result.stdout  # the var override still applies


def test_cli_override_file_is_directory_scoped(tmp_path) -> None:
    # discovery keys on each main file's own directory: a run with two QAs
    # in two directories applies only the first directory's override file
    dir_a, dir_b = tmp_path / "a", tmp_path / "b"
    dir_a.mkdir()
    dir_b.mkdir()
    (dir_a / "app.lua").write_text(
        "--%%name:a-orig\nprint('OK')\n"
        "setTimeout(function() print('A', _FLUA.config.name); exit(0) end, 10)\n"
    )
    (dir_b / "app.lua").write_text(
        "--%%name:b-orig\nprint('OK')\n"
        "setTimeout(function() print('B', _FLUA.config.name); exit(0) end, 10)\n"
    )
    (dir_a / ".flua-directives").write_text("--%%name:a-over\n")
    result = subprocess.run(
        [sys.executable, "-m", "flua", str(dir_a / "app.lua"), str(dir_b / "app.lua")],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "A a-over" in result.stdout
    assert "B b-orig" in result.stdout


def test_cli_override_file_next_to_fqa_applies_inside_does_not(tmp_path) -> None:
    # for a .fqa script the override file is discovered next to the package,
    # not inside it — a bundled .flua-directives is the author's file, not
    # the tester's override
    pack = tmp_path / "pack.fqa"
    pack.write_text(
        json.dumps(
            {
                "name": "packed-qa",
                "type": "com.fibaro.binarySwitch",
                "files": [
                    {
                        "name": "main",
                        "isMain": True,
                        "content": "print('OK')\n"
                        "setTimeout(function() print('N', _FLUA.config.name); exit(0) end, 10)\n",
                    },
                    {
                        "name": ".flua-directives",
                        "isMain": False,
                        "content": "--%%name:inside\n",
                    },
                ],
            }
        )
    )
    (tmp_path / ".flua-directives").write_text("--%%name:outside\n")
    result = subprocess.run(
        [sys.executable, "-m", "flua", str(pack)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "N outside" in result.stdout  # the file next to the .fqa applied
    assert "inside" not in result.stdout  # the bundled file never auto-applies


@pytest.mark.asyncio
async def test_load_qa_from_string_directives_spawn_variants(tmp_path, capsys) -> None:
    # the directives array on loadQAfromString lets one code string spawn
    # several QAs under different names
    loader = tmp_path / "loader.lua"
    loader.write_text(
        "local code = [[--%%name:base\nfunction QuickApp:turnOn() print('HI', self.id) end]]\n"
        "setTimeout(function()\n"
        "  local a, ea = _FLUA.loadQAfromString(code, {[[name:alpha]]})\n"
        "  local b, eb = _FLUA.loadQAfromString(code, {[[name:beta]]})\n"
        "  print('IDS', a, ea, b, eb)\n"
        "  if a and b then\n"
        "    fibaro.call(a, 'turnOn')\n"
        "    fibaro.call(b, 'turnOn')\n"
        "    print('NAMES', api.get('/devices/'..a).name, api.get('/devices/'..b).name)\n"
        "  end\n"
        "end, 20)\n"
    )
    engine = LuaEngine()
    await engine.start()
    try:
        engine.start_qa(str(loader), None, {}, str(loader))
        await wait_until(lambda: not engine.has_pending_work())
    finally:
        await engine.stop()
    out = capsys.readouterr().out
    assert "IDS 5001 nil 5002 nil" in out
    assert "HI 5001" in out and "HI 5002" in out
    assert "NAMES alpha beta" in out


@pytest.mark.asyncio
async def test_device_created_and_removed_events_reach_subscribers(tmp_path, capsys) -> None:
    # a RefreshStateSubscriber sees DeviceCreatedEvent when another QA is
    # loaded and DeviceRemovedEvent when a device is deleted through the API
    target = tmp_path / "loaded.lua"
    target.write_text("--%%name:loaded-qa\nfunction QuickApp:onInit() end\n")
    watcher = tmp_path / "watcher.lua"
    watcher.write_text(
        "local sub = RefreshStateSubscriber()\n"
        "sub:subscribe(function(e)\n"
        "  return e.type == 'DeviceCreatedEvent' or e.type == 'DeviceRemovedEvent'\n"
        "end, function(e)\n"
        "  print('EVENT', e.type, e.data.id)\n"
        "end)\n"
        "sub:run()\n"
        "function QuickApp:onInit()\n"
        "  local id = _FLUA.loadQAfromFile('" + str(target) + "')\n"
        "  print('LOADED', id)\n"
        "  api.delete('/devices/'..id)\n"
        "end\n"
    )
    engine = LuaEngine()
    await engine.start()
    try:
        engine.start_qa(str(watcher), None, {}, str(watcher))
        await wait_until(lambda: not engine.has_pending_work())
    finally:
        await engine.stop()
    out = capsys.readouterr().out
    assert "LOADED 5001" in out
    assert "EVENT DeviceCreatedEvent 5001" in out
    assert "EVENT DeviceRemovedEvent 5001" in out


@pytest.mark.asyncio
async def test_debug_messages_record_qa_logs(tmp_path) -> None:
    # QA console lines land in GET /debugMessages with their tag and level
    # (print → debug, fibaro.warning → warning), and DELETE clears them
    script = tmp_path / "dbg.lua"
    script.write_text(
        "--%%name:dbg\n"
        "print('hello')\n"
        "fibaro.warning(__TAG, 'careful')\n"  # HC3 signature: fibaro.warning(tag, msg)
        "exit(0)\n"
    )
    engine = LuaEngine()
    await engine.start()
    try:
        engine.start_qa(str(script), None, {}, str(script))
        await wait_until(lambda: not engine.has_pending_work())
        data, status = engine.api.dispatch("GET", "/debugMessages")
        assert status == 200
        mine = [m for m in data["messages"] if m.get("tag") == "dbg5000"]
        assert [(m["type"], m["message"]) for m in mine] == [
            ("debug", "hello"),
            ("warning", "careful"),
        ]
        assert data["nextLast"] == data["messages"][-1]["id"]
        # the QA's tag shows up in the tags endpoint
        tags, status = engine.api.dispatch("GET", "/debugMessages/tags")
        assert status == 200 and "dbg5000" in tags
        # DELETE clears the buffer
        assert engine.api.dispatch("DELETE", "/debugMessages") == (None, 204)
        data, _ = engine.api.dispatch("GET", "/debugMessages")
        assert data["messages"] == []
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_system_log_records_lifecycle_and_crashes(tmp_path) -> None:
    # /flua/systemLog carries run_start/qa_load/run_stop for a clean run,
    # and crash entries with the QA tag for a failing callback
    script = tmp_path / "boom.lua"
    script.write_text(
        "--%%name:boom\n"
        "setTimeout(function() error('kaboom') end, 20)\n"
    )
    engine = LuaEngine()
    await engine.start()
    try:
        engine.start_qa(str(script), None, {}, str(script))
        await wait_until(lambda: not engine.has_pending_work())
        data, status = engine.api.dispatch("GET", "/flua/systemLog")
        assert status == 200
        events = [e["event"] for e in data["entries"]]
        assert "run_start" in events and "run_stop" not in events  # still running
        assert "qa_load" in events
        crashes = [e for e in data["entries"] if e["event"] == "crash"]
        assert crashes and crashes[0]["qa"] == 5000
        assert crashes[0]["tag"] == "boom5000"
        assert "kaboom" in crashes[0]["detail"]
        assert data["nextLast"] == data["entries"][-1]["id"]
    finally:
        await engine.stop()
        data, _ = engine.api.dispatch("GET", "/flua/systemLog")
        assert [e["event"] for e in data["entries"]][-1] == "run_stop"


@pytest.mark.asyncio
async def test_system_log_records_boot_failures(tmp_path) -> None:
    # a QA that cannot load (syntax error) records a qa_error entry
    script = tmp_path / "broken.lua"
    script.write_text("--%%name:broken\nthis is not lua\n")
    engine = LuaEngine()
    await engine.start()
    try:
        engine.start_qa(str(script), None, {}, str(script))
        await wait_until(lambda: not engine.has_pending_work())
        data, _ = engine.api.dispatch("GET", "/flua/systemLog")
        errors = [e for e in data["entries"] if e["event"] == "qa_error"]
        assert errors and errors[0]["qa"] == 5000
        assert errors[0]["tag"] == "broken5000"
        assert "boot failed" in errors[0]["detail"]
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_debug_messages_record_runtime_and_system_lines() -> None:
    # the console buffer is complete in both log modes: flua notices carry
    # the 'flua' tag, runtime-level lines (print from -e/runtime code) land
    # untagged, and QA lines are not double-recorded
    engine = LuaEngine()
    await engine.start()
    try:
        engine.post_log("info", "hello flua")
        engine.execute('print("from runtime")')
        await wait_until(lambda: not engine.has_pending_work())
        data, _ = engine.api.dispatch("GET", "/debugMessages")
        messages = data["messages"]
        system = [(m["type"], m["message"]) for m in messages if m.get("tag") == "flua"]
        assert ("info", "hello flua") in system
        runtime = [(m["type"], m["message"]) for m in messages if m.get("tag") is None]
        assert ("info", "from runtime") in runtime
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_syslog_file_records_system_events(tmp_path) -> None:
    # --syslog FILE: every system event as one JSON line — the complete
    # history, where /flua/systemLog is the bounded in-memory buffer
    syslog_path = tmp_path / "events.jsonl"
    script = tmp_path / "boom.lua"
    script.write_text(
        "--%%name:boom\nsetTimeout(function() error('kaboom') end, 20)\n"
    )
    engine = LuaEngine()
    engine.set_syslog(str(syslog_path))
    await engine.start()
    try:
        engine.start_qa(str(script), None, {}, str(script))
        await wait_until(lambda: not engine.has_pending_work())
    finally:
        await engine.stop()
    lines = [
        json.loads(line)
        for line in syslog_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    events = [entry["event"] for entry in lines]
    assert "run_start" in events and "qa_load" in events and "run_stop" in events
    crash = next(e for e in lines if e["event"] == "crash")
    assert crash["qa"] == 5000 and crash["tag"] == "boom5000"
    assert "kaboom" in crash["detail"]
    assert all("time" in e and "id" in e for e in lines)


@pytest.mark.asyncio
async def test_dynamic_load_from_string(tmp_path, capsys) -> None:
    loader = tmp_path / "loader.lua"
    loader.write_text(
        "setTimeout(function()\n"
        "  local id, err = _FLUA.loadQAfromString([[\n"
        "function QuickApp:setValue(v) print('STR QA', v) end\n"
        "]])\n"
        "  print('STRID', id, err)\n"
        "  fibaro.call(id, 'setValue', 42)\n"
        "end, 20)\n"
    )
    engine = LuaEngine()
    await engine.start()
    try:
        engine.start_qa(str(loader), None, {}, str(loader))
        await wait_until(lambda: not engine.has_pending_work())
        assert engine._temp_qa_paths == set()  # temp file consumed and removed
    finally:
        await engine.stop()
    out = capsys.readouterr().out
    assert "STRID 5001" in out
    assert "STR QA 42" in out


@pytest.mark.asyncio
async def test_inline_qa_directives_do_not_leak(tmp_path, capsys) -> None:
    # --%% lines inside an inline QA string must not bleed into the outer
    # QA's config; the EOH comment ends the outer header.
    loader = tmp_path / "loader.lua"
    loader.write_text(
        "--%%name:outer\n"
        "-- --------------- EOH ---------------\n"
        "setTimeout(function()\n"
        "  print('OUTER', _FLUA.config.name)\n"
        "  local id = _FLUA.loadQAfromString([[\n"
        "--%%name:inner\n"
        "function QuickApp:onInit() print('INNER', _FLUA.config.name) end\n"
        "]])\n"
        "  local dev = api.get('/devices/'..id)\n"
        "  print('INNERDEV', dev.name)\n"
        "end, 20)\n"
    )
    engine = LuaEngine()
    await engine.start()
    try:
        engine.load_qa_file(str(loader))  # parses the --%% header (EOH-aware)
        await wait_until(lambda: not engine.has_pending_work())
    finally:
        await engine.stop()
    out = capsys.readouterr().out
    assert "OUTER outer" in out  # not overwritten by the inner --%%name
    assert "INNER inner" in out  # the inner QA parsed its own header
    assert "INNERDEV inner" in out


@pytest.mark.asyncio
async def test_dynamic_load_missing_file(tmp_path, capsys) -> None:
    loader = tmp_path / "loader.lua"
    loader.write_text(
        "setTimeout(function()\n"
        "  local id, err = _FLUA.loadQAfromFile('/no/such/file.lua')\n"
        "  print('ERR', id == nil, err ~= nil)\n"
        "end, 20)\n"
    )
    engine = LuaEngine()
    await engine.start()
    try:
        engine.start_qa(str(loader), None, {}, str(loader))
        # wait for the work to complete instead of a fixed sleep: under
        # load the 20ms timer can fire after a 0.3s deadline
        await wait_until(lambda: not engine.has_pending_work())
    finally:
        await engine.stop()
    assert "ERR true true" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_dynamic_load_with_directives(tmp_path, capsys) -> None:
    # _FLUA.loadQAfromFile's second argument: a table of directive strings
    # added to the loaded QA as if appended to its --%% header. var merges
    # per variable (the file's own vars survive), scalars override.
    target = tmp_path / "target.lua"
    target.write_text(
        "--%%var:friend=1\n"
        "--%%var:greeting='from-file'\n"
        "-- --------------- EOH ---------------\n"
        "function QuickApp:onInit()\n"
        "  print('TVARS', self:getVariable('friend'), self:getVariable('greeting'))\n"
        "end\n"
    )
    loader = tmp_path / "loader.lua"
    loader.write_text(
        "setTimeout(function()\n"
        f"  local id, err = _FLUA.loadQAfromFile([[{target}]], {{[[var:friend=42]]}})\n"
        "  print('LOADED', id ~= nil, err == nil)\n"
        "  local id2, err2 = _FLUA.loadQAfromString([[\n"
        "function QuickApp:onInit() print('SVARS', self:getVariable('greeting')) end\n"
        "  ]], {[[var:greeting='hello']]})\n"
        "  print('LOADED2', id2 ~= nil, err2 == nil)\n"
        f"  local id3, err3 = _FLUA.loadQAfromFile([[{target}]], {{1}})\n"
        "  print('BAD', id3 == nil, err3 ~= nil)\n"
        "end, 20)\n"
    )
    engine = LuaEngine()
    await engine.start()
    try:
        engine.load_qa_file(str(loader))
        await wait_until(lambda: not engine.has_pending_work())
    finally:
        await engine.stop()
    out = capsys.readouterr().out
    # the dynamic directive overrides friend, the file's own greeting survives
    assert "TVARS 42 from-file" in out
    assert "SVARS hello" in out
    assert "LOADED true true" in out and "LOADED2 true true" in out
    assert "BAD true true" in out  # non-string entries are rejected
    # the dynamically added variable landed in the device, like --%%var
    device = engine.api.state.devices[5001]
    names = {v["name"]: v["value"] for v in device["properties"]["quickAppVariables"]}
    assert names == {"friend": 42, "greeting": "from-file"}


def test_svar_seeds_password_typed_variable(tmp_path) -> None:
    # --%%svar: the device entry carries type='password' (the HC3's web
    # quickvar editor masks it), while getVariable and the API still return
    # the real value. Plain --%%var entries stay untyped.
    script = tmp_path / "secret.lua"
    script.write_text(
        "--%%name:secret\n"
        "--%%svar:user='alice','<set user>'\n"
        "--%%var:user='shadow'\n"
        "--%%var:plain='bob'\n"
        "-- --------------- EOH ---------------\n"
        "function QuickApp:onInit()\n"
        "  print('GV', self:getVariable('user'), self:getVariable('plain'))\n"
        "  local dev = api.get('/devices/' .. self.id)\n"
        "  local entries = {}\n"
        "  for _, v in ipairs(dev.properties.quickAppVariables or {}) do entries[v.name] = v end\n"
        "  print('TYPED', entries.user and entries.user.type == 'password',"
        " entries.plain and entries.plain.type == nil)\n"
        "  exit(0)\n"
        "end\n"
    )
    result = subprocess.run(
        [sys.executable, "-m", "flua", "--nogreet", str(script)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "GV alice bob" in result.stdout
    assert "TYPED true true" in result.stdout


def test_example_dynamic_loading() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "flua", "--api", "local", "examples/dynamic.lua"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "file load: 5001" in result.stdout
    assert "string load: 5002" in result.stdout
    assert "qa3: turned on" in result.stdout
    assert "string QA: pong" in result.stdout
    assert "inline name: inline-qa" in result.stdout


def test_fibaro_log_lines_are_hc3_styled(tmp_path) -> None:
    script = tmp_path / "log.lua"
    script.write_text(
        'fibaro.debug("TAG", "Test debug")\n'
        'fibaro.trace("TAG", "Test trace")\n'
        'fibaro.warning("TAG", "Test warning")\n'
        'fibaro.error("TAG", "Test error")\n'
        "exit(0)\n"
    )
    result = subprocess.run(
        [sys.executable, "-m", "flua", "--api", "local", str(script)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    stamp = r"\[\d{2}\.\d{2}\.\d{4}\]\[\d{2}:\d{2}:\d{2}\]"
    plain_text = re.sub(r"\x1b\[[0-9;]*m", "", result.stdout)
    assert re.search(stamp + r"\[DEBUG  \]\[TAG\]: Test debug", plain_text)
    assert re.search(stamp + r"\[TRACE  \]\[TAG\]: Test trace", plain_text)
    assert re.search(stamp + r"\[WARNING\]\[TAG\]: Test warning", plain_text)
    assert re.search(stamp + r"\[ERROR  \]\[TAG\]: Test error", plain_text)
    # the palette: green DEBUG, cyan TRACE, orange WARNING, red ERROR,
    # gray date/tag — colors are on by default
    assert "\x1b[32m" in result.stdout
    assert "\x1b[36m" in result.stdout
    assert "\x1b[33m" in result.stdout
    assert "\x1b[31;1m" in result.stdout
    assert "\x1b[37m" in result.stdout

    # --color never produces plain output
    plain = subprocess.run(
        [sys.executable, "-m", "flua", "--api", "local", "--color", "never", str(script)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert plain.returncode == 0
    assert "\x1b[" not in plain.stdout


def test_print_binary_string_does_not_crash(tmp_path) -> None:
    # utf8.charpattern is a binary pattern (raw bytes, not valid UTF-8).
    # Printing it must not take the process down: the message bridge
    # hex-escapes invalid UTF-8 instead of raising during lupa's strict
    # decode (regression: UnicodeDecodeError -> exit code 1).
    result = subprocess.run(
        [sys.executable, "-m", "flua", "--api", "local", "-e", "print(utf8.charpattern)"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    plain_text = re.sub(r"\x1b\[[0-9;]*m", "", result.stdout)
    assert r"[\x00-\x7F\xC2-\xFD][\x80-\xBF]*" in plain_text
    assert "stack traceback" not in plain_text


def test_e_code_log_tag_is_qa_id_not_doubled(tmp_path) -> None:
    # -e code gets the auto-generated name QA (no file to derive one from);
    # the log tag is <name><id>, so it must read QA5000 — not QA50005000
    # (the name QA<id> + the appended id doubled it, a visible wart in
    # every -e log line; docs/tutorial/01-install.md shows the tag too).
    result = subprocess.run(
        [sys.executable, "-m", "flua", "--api", "local", "-e", "print(42)"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    plain_text = re.sub(r"\x1b\[[0-9;]*m", "", result.stdout)
    assert "[QA5000]" in plain_text
    assert "QA50005000" not in plain_text


def test_startup_greeting(tmp_path) -> None:
    script = tmp_path / "greet.lua"
    script.write_text("exit(0)\n")
    result = subprocess.run(
        [sys.executable, "-m", "flua", "--api", "local", str(script)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert re.search(
        r"flua \d+\.\d+\.\d+ \(Lua 5\.\d+, Python 3\.\d+\.\d+\), mode offline",
        result.stdout,
    )

    # --nogreet suppresses the greeting
    quiet = subprocess.run(
        [sys.executable, "-m", "flua", "--api", "local", "--nogreet", str(script)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert quiet.returncode == 0
    assert "flua 0.1.0, Lua" not in quiet.stdout


def test_example_qa_pair_runs_together() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "flua",
            "--api",
            "local",
            str(REPO_ROOT / "examples" / "qa1.lua"),
            str(REPO_ROOT / "examples" / "qa2.lua"),
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "qa-one: 1" in result.stdout
    assert "qa-two: 100" in result.stdout
    assert "qa-one: 2" in result.stdout
    assert "qa-two: 200" in result.stdout


def test_exit_terminates_only_the_calling_qa(tmp_path) -> None:
    # HC3 semantics: exit() terminates the QA that called it (each QA is its
    # own process on the HC3; flua runs them cooperatively). Its timers are
    # cancelled; the other QAs keep running.
    a = tmp_path / "a.lua"
    a.write_text(
        "print('A_START')\n"
        "setTimeout(function() print('A_LATE') end, 100)\n"  # cancelled on exit
        "setTimeout(function() print('A_EXIT'); exit(0) end, 10)\n"
    )
    b = tmp_path / "b.lua"
    b.write_text("setTimeout(function() print('B_DONE'); exit(0) end, 200)\n")
    result = subprocess.run(
        [sys.executable, "-m", "flua", "--api", "local", str(a), str(b)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "A_START" in result.stdout
    assert "A_EXIT" in result.stdout
    assert "A_LATE" not in result.stdout  # the QA's timers died with it
    assert "B_DONE" in result.stdout  # the other QA kept running


def test_exit_inside_interval_kills_the_interval(tmp_path) -> None:
    # regression: exit() from inside a setInterval callback used to be
    # followed by the interval's re-arm, which survived cancel_qa (the
    # re-arm is still a message, not a scheduled timer) and kept the QA
    # ticking forever — the process never drained
    script = tmp_path / "iv.lua"
    script.write_text(
        "local n = 0\n"
        "setInterval(function()\n"
        "  n = n + 1\n"
        "  print('tick', n)\n"
        "  if n >= 3 then exit(0) end\n"
        "end, 20)\n"
    )
    result = subprocess.run(
        [sys.executable, "-m", "flua", "--api", "local", str(script)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "tick 3" in result.stdout
    assert "tick 4" not in result.stdout  # the interval died with the QA


def test_os_exit_terminates_the_calling_qa(tmp_path) -> None:
    # os.exit() is the name real HC3 QAs use; flua's QA env shadows os so it
    # terminates the calling QA only — and its timers with it (the interval
    # re-arm after exit is refused, like exit())
    a = tmp_path / "a.lua"
    a.write_text(
        "local n = 0\n"
        "setInterval(function()\n"
        "  n = n + 1\n"
        "  print('A_TICK', n)\n"
        "  if n >= 2 then os.exit(0) end\n"
        "end, 10)\n"
    )
    b = tmp_path / "b.lua"
    b.write_text("setTimeout(function() print('B_DONE'); exit(0) end, 50)\n")
    result = subprocess.run(
        [sys.executable, "-m", "flua", "--api", "local", str(a), str(b)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "A_TICK 2" in result.stdout
    assert "A_TICK 3" not in result.stdout  # the interval died with the QA
    assert "B_DONE" in result.stdout  # the other QA kept running
    # os still works like os inside a QA (the shadow table falls back to the
    # shared virtual-clock os)
    c = tmp_path / "c.lua"
    c.write_text("print('C_TIME', os.time() > 0)\n")
    result = subprocess.run(
        [sys.executable, "-m", "flua", "--api", "local", str(c)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert "C_TIME true" in result.stdout


@pytest.mark.asyncio
async def test_type_reports_userdata_for_qa_objects(tmp_path, capsys) -> None:
    # the HC3's QuickApp objects are C userdata; flua's class() tables are
    # marked __USERDATA and the patched type() reports 'userdata' for them
    script = tmp_path / "t.lua"
    script.write_text(
        "function QuickApp:onInit()\n"
        "  print('SELF', type(self))\n"
        "  print('CLASS', type(QuickApp))\n"
        "  print('PLAIN', type({}))\n"
        "  print('NUM', type(42))\n"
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
    assert "SELF userdata" in out
    assert "CLASS userdata" in out
    assert "PLAIN table" in out
    assert "NUM number" in out


@pytest.mark.asyncio
async def test_exited_qa_restart_runs_timers_again(tmp_path, capsys) -> None:
    # after exit(), a restart revives the QA: the new code's timers must not
    # be refused as re-arms of a dead QA
    script = tmp_path / "r.lua"
    script.write_text(
        "local n = 0\n"
        "setInterval(function()\n"
        "  n = n + 1\n"
        "  print('tick', n)\n"
        "  if n >= 2 then exit(0) end\n"
        "end, 20)\n"
    )
    engine = LuaEngine()
    await engine.start()
    try:
        engine.start_qa(str(script), None, {}, str(script))
        await wait_until(lambda: not engine.has_pending_work())
        engine.restart_qa(5000)
        await wait_until(lambda: not engine.has_pending_work())
    finally:
        await engine.stop()
    out = capsys.readouterr().out
    assert out.count("tick 1") == 2  # once per run: the restart really re-ran
    assert out.count("tick 2") == 2


def test_exit_code_from_failing_qa_becomes_engine_exit_code(tmp_path) -> None:
    # a QA exiting nonzero marks the run failed (last failing QA wins)
    script = tmp_path / "failing.lua"
    script.write_text("setTimeout(function() exit(7) end, 10)\n")
    result = subprocess.run(
        [sys.executable, "-m", "flua", "--api", "local", str(script)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 7, result.stdout + result.stderr


def test_flua_table_is_per_qa(tmp_path) -> None:
    # each QA has its own _FLUA: qaId/config/arg are stable per QA even in
    # deferred reads, while the API itself is the shared engine table
    a = tmp_path / "a.lua"
    a.write_text(
        "--%%name:qa-a\n"
        "setTimeout(function()\n"
        "  print('A', _FLUA.qaId, _FLUA.config.name)\n"
        "  exit(0)\n"
        "end, 30)\n"
    )
    b = tmp_path / "b.lua"
    b.write_text(
        "--%%name:qa-b\n"
        "setTimeout(function()\n"
        "  print('B', _FLUA.qaId, _FLUA.config.name)\n"
        "  exit(0)\n"
        "end, 30)\n"
    )
    result = subprocess.run(
        [sys.executable, "-m", "flua", "--api", "local", str(a), str(b)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "A 5000 qa-a" in result.stdout
    assert "B 5001 qa-b" in result.stdout


def test_flua_host_ip_is_the_dev_machine(tmp_path) -> None:
    # _FLUA.hostIP: the LAN address of the machine running flua — QAs call
    # back to host services with it (127.0.0.1 when no interface reachable)
    from flua.proxy import local_ip

    script = tmp_path / "hostip.lua"
    script.write_text("print('HOSTIP', _FLUA.hostIP)\nexit(0)\n")
    result = subprocess.run(
        [sys.executable, "-m", "flua", "--api", "local", str(script)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"HOSTIP {local_ip()}" in result.stdout


def test_run_for_expiry_exits_nonzero(tmp_path) -> None:
    # a QA that never drains: --run-for's wall deadline cuts the run short
    # — that is a failure, not a green pass (the CI false-pass guard)
    hang = tmp_path / "hang.lua"
    hang.write_text(
        "--%%name:Hang\n"
        "function QuickApp:onInit() print('started, never exits') end\n"
        "setTimeout(function() print('later') end, 60000)\n"
    )
    result = subprocess.run(
        [sys.executable, "-m", "flua", "--run-for", "1", str(hang)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "wall cap reached with work pending" in result.stderr
    assert "started, never exits" in result.stdout  # the QA did run


def test_run_for_drained_qa_exits_zero(tmp_path) -> None:
    # the other side of the coin: a QA that finishes before the deadline
    # must still exit 0 (expiry only counts when work was cut short)
    quick = tmp_path / "quick.lua"
    quick.write_text("--%%name:Quick\nfunction QuickApp:onInit() print('done') end\n")
    result = subprocess.run(
        [sys.executable, "-m", "flua", "--run-for", "5", str(quick)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "done" in result.stdout


def test_step_mode_is_deadline_ordered_and_clock_coherent(tmp_path) -> None:
    # --step (plua speedTime semantics): timers fire one deadline at a time
    # and os.time() equals each fired deadline inside the callback — the
    # ER-style re-scheduling loop (delay computed from os.time()) lands on
    # exact absolute times, which --instant corrupts
    script = tmp_path / "step.lua"
    script.write_text(
        "--%%name:Step\n"
        "setTimeout(function() print('A', os.date('%H:%M:%S')) end, 3000)\n"
        "setTimeout(function() exit(0) end, 8000)\n"
        "local function loop()\n"
        "    print('tick', os.date('%H:%M:%S'))\n"
        "    setTimeout(loop, 5000)\n"
        "end\n"
        "setTimeout(loop, 2000)\n"
    )
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "flua",
            "--step",
            "--nogreet",
            "--start",
            "2027/01/01 12:00:00",
            str(script),
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "tick 12:00:02" in result.stdout
    assert "A 12:00:03" in result.stdout
    assert "tick 12:00:07" in result.stdout  # 02 + 5s — the clock stayed coherent
    assert "tick 12:00:12" not in result.stdout  # exit at :08 cut the run


def test_step_conflicts_with_instant_and_speed(tmp_path) -> None:
    script = tmp_path / "qa.lua"
    script.write_text("--%%name:QA\nfunction QuickApp:onInit() print('hi') end\n")
    for extra in (["--instant"], ["--speed", "60"]):
        result = subprocess.run(
            [sys.executable, "-m", "flua", "--step", *extra, str(script)],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert result.returncode == 2, result.stdout + result.stderr
        assert "mutually exclusive" in result.stderr or "cannot be combined" in result.stderr


def test_step_negative_run_for_fires_far_timers_and_exits_when_idle(tmp_path) -> None:
    # --step + --run-for -N: the negative form is a fixed-duration cap that
    # must not block the deadline jumps step mode exists for — the far
    # timer fires, and the run ends when idle instead of sitting out the
    # wall cap (the ER7 report: 30 s wall with no fire / 11 h hang)
    script = tmp_path / "step.lua"
    script.write_text(
        "--%%name:Step\n"
        "setTimeout(function() print('future fired') end, 9 * 3600 * 1000)\n"
        "print('booted')\n"
    )
    started = time.monotonic()
    result = subprocess.run(
        [sys.executable, "-m", "flua", "--step", "--run-for", "-30", str(script)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    wall = time.monotonic() - started
    assert result.returncode == 0, result.stdout + result.stderr
    assert "future fired" in result.stdout  # the 9h deadline jumped and fired
    assert "booted" in result.stdout
    assert wall < 10, f"run should end when idle, took {wall:.1f}s wall"


def test_step_negative_run_for_wall_cap_is_a_failure(tmp_path) -> None:
    # --step --run-for -N: an endless timer chain steps for at most N WALL
    # seconds — and when the cap cuts it short with work pending, that is
    # exit 1 (the CI false-pass guard), not a silent green
    script = tmp_path / "loop.lua"
    script.write_text(
        "--%%name:Loop\n"
        "local function loop()\n"
        "    setTimeout(loop, 1000)\n"
        "end\n"
        "setTimeout(loop, 1)\n"
    )
    result = subprocess.run(
        [sys.executable, "-m", "flua", "--step", "--run-for", "-1", str(script)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "wall cap reached with work pending" in result.stderr


def test_background_timers_fire_but_never_keep_the_run_alive(tmp_path) -> None:
    # _FLUA.background(fn): the tagged callback still fires while the run
    # lives, but once the real work drains the run exits 0 — even though
    # the housekeeping loop is still scheduled (EventRunner's midnight
    # scheduler under --step --run-for -N)
    script = tmp_path / "bg.lua"
    script.write_text(
        "--%%name:Bg\n"
        "local function loop()\n"
        "    print('bg tick')\n"
        "    setTimeout(loop, 5000)\n"
        "end\n"
        "setTimeout(_FLUA.background(loop), 500)  -- tagged once; reschedules inherit\n"
        "setTimeout(function() print('work done') end, 1000)\n"
    )
    result = subprocess.run(
        [sys.executable, "-m", "flua", "--step", "--run-for", "-5", str(script)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "bg tick" in result.stdout  # the housekeeping timer fired while alive
    assert "work done" in result.stdout


def test_background_only_qa_exits_immediately(tmp_path) -> None:
    # the tag's contract: a QA whose ONLY work is background drains at boot
    # (no --run-for) — a tagged timer never keeps a run alive
    script = tmp_path / "bg.lua"
    script.write_text(
        "--%%name:Bg\n"
        "setTimeout(_FLUA.background(function() print('never fired') end), 60000)\n"
        "print('booted')\n"
    )
    result = subprocess.run(
        [sys.executable, "-m", "flua", str(script)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "booted" in result.stdout
    assert "never fired" not in result.stdout


def test_step_rearming_engine_deterministically_rides_the_wall_cap(tmp_path) -> None:
    # the ER report: a daily rule that re-arms itself forever used to exit 0
    # at a RANDOM point (the idle check sampled the re-arm gap — 73–342
    # next-day re-fires). The settle streak makes the decision
    # deterministic: a re-arming engine rides the wall cap and exits 1
    script = tmp_path / "daily.lua"
    script.write_text(
        "--%%name:Daily\n"
        "local function daily()\n"
        "    local t = os.date('*t', os.time())\n"
        "    local next = os.time({year=t.year, month=t.month, day=t.day,"
        " hour=8, min=0, sec=0}) + 86400\n"
        "    setTimeout(daily, (next - os.time()) * 1000)\n"
        "end\n"
        "local t0 = os.date('*t', os.time())\n"
        "local first = os.time({year=t0.year, month=t0.month, day=t0.day,"
        " hour=8, min=0, sec=0})\n"
        "if first <= os.time() then first = first + 86400 end\n"
        "setTimeout(daily, (first - os.time()) * 1000)\n"
    )
    codes = set()
    for _ in range(4):
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "flua",
                "--step",
                "--run-for",
                "-1",
                "--start",
                "2027/01/01 07:59:58",
                str(script),
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=60,
        )
        codes.add(result.returncode)
    assert codes == {1}, f"expected deterministic exit 1, got {codes}"


def test_export_writes_raw_utf8_for_emoji(tmp_path) -> None:
    # the HC3's web importer does not decode \uXXXX surrogate pairs: .fqa
    # files must carry raw UTF-8 (ensure_ascii=False) or emojis outside the
    # BMP (🕒) get mangled on upload
    script = tmp_path / "emoji.lua"
    script.write_text('--%%name:Emoji\n--%%u:{label="L1",text="🕒 clock"}\nprint("🕒")\n')
    out = tmp_path / "emoji.fqa"
    result = subprocess.run(
        [sys.executable, "-m", "flua", "export", str(script), "-o", str(out)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    payload = out.read_text(encoding="utf-8")
    assert "🕒" in payload
    assert "\\ud83d" not in payload and "\\uD83D" not in payload


@pytest.mark.slow
def test_watch_survives_boot_errors_and_recovers(tmp_path) -> None:
    # --watch must not terminate on a QA boot error: the error is logged,
    # the process stays alive, and the next save with fixed code restarts
    # the QA (the editor workflow: break it, see the error, fix it)
    script = tmp_path / "qa.lua"
    script.write_text("--%%name:QA\nthis is not lua(\n")
    log = tmp_path / "out.log"
    with open(log, "w") as handle:
        proc = subprocess.Popen(
            [sys.executable, "-m", "flua", "--watch", "--nogreet", str(script)],
            cwd=REPO_ROOT,
            stdout=handle,
            stderr=subprocess.STDOUT,
            text=True,
        )
    try:
        deadline = time.monotonic() + 10.0
        while "Error loading" not in log.read_text():
            assert proc.poll() is None, "flua exited on a boot error in watch mode"
            assert time.monotonic() < deadline, "the boot error line never appeared"
            time.sleep(0.2)
        # fix the file: the next save must restart the QA — flua stays up
        script.write_text("--%%name:QA\nprint('FIXED')\n")
        deadline = time.monotonic() + 10.0
        while "FIXED" not in log.read_text():
            assert proc.poll() is None, "flua exited before the fixed save restarted"
            assert time.monotonic() < deadline, "the fixed code never ran"
            time.sleep(0.2)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


def test_engine_forces_c_locale_for_lua_patterns() -> None:
    # plua 1.2.79's fix, adopted: Lua's pattern classes (%s/%a/%d) are
    # libc ctype lookups — on Polish/UTF-8 locales isspace(0x85) is true,
    # and 0x85 is the second byte of UTF-8 'ą' (U+0105), so %S+ splits
    # multibyte characters mid-byte. The engine forces LC_CTYPE=C before
    # the Lua runtime exists, on every platform.
    import locale as _locale

    try:
        _locale.setlocale(_locale.LC_CTYPE, "en_US.UTF-8")
    except _locale.Error:
        pytest.skip("no en_US.UTF-8 locale available")
    engine = LuaEngine()
    assert _locale.setlocale(_locale.LC_CTYPE, None) in ("C", "C.UTF-8")  # forced
    # embedders keep UTF-8 text handling: a plain "C" locale on Python
    # <= 3.14 flips locale.getencoding() to ASCII and breaks
    # subprocess(text=True) decode — hence C.UTF-8 where available
    assert _locale.getencoding().lower() in ("utf-8", "utf8")
    lua = engine._lua
    # the reported symptom (pl_PL/Windows): 0x85 is the second byte of
    # UTF-8 'ą' — %s must not eat it, %S+ must not split mid-byte.
    # (macOS's C.UTF-8 still classifies high bytes as %a — a documented
    # platform limit, not asserted here.)
    assert lua.eval("('ą'):match('%s')") is None  # neither byte is a space
    assert lua.eval("('ą'):match('%S+') == 'ą'") is True  # no mid-byte split


@pytest.mark.asyncio
async def test_sim_device_sensor_ui(capsys) -> None:
    # the sensor sim devices carry a UI: binary sensors get Breach/Clear
    # buttons, multilevel ones a slider — and the viewer's callUIEvent
    # channel (a tap/drag in the web view) drives them, so the builder's
    # View UI tab is a working test bench
    loader_code = (
        "setTimeout(function()\n"
        "  local motion = _FLUA.loadSimDevice('motionSensor')\n"
        "  local temp = _FLUA.loadSimDevice('temperatureSensor')\n"
        "  setTimeout(function()\n"
        "    local mdev = api.get('/devices/'..motion)\n"
        "    print('MVIEW', json.encode(mdev.properties.viewLayout):find('btnBreach') ~= nil)\n"
        "    local tdev = api.get('/devices/'..temp)\n"
        "    print('TVIEW', json.encode(tdev.properties.viewLayout):find('valueSlider') ~= nil)\n"
        "    print('TDEFAULT', tostring(tdev.properties.value))\n"
        "    -- the viewer's channels: tap the breach button, drag the slider\n"
        "    api.get('/plugins/callUIEvent?deviceID='..motion"
        "      ..'&elementName=btnBreach&eventType=onReleased')\n"
        "    api.get('/plugins/callUIEvent?deviceID='..temp"
        "      ..'&elementName=valueSlider&eventType=onChanged&value=21.5')\n"
        "    setTimeout(function()\n"
        "      mdev = api.get('/devices/'..motion)\n"
        "      tdev = api.get('/devices/'..temp)\n"
        "      print('BREACHUI', tostring(mdev.properties.value))\n"
        "      print('SLIDERUI', tostring(tdev.properties.value))\n"
        "      _FLUA.exit(0)\n"
        "    end, 100)\n"
        "  end, 100)\n"
        "end, 20)\n"
    )
    engine = LuaEngine()
    await engine.start()
    try:
        engine.start_qa(None, loader_code, {}, "loader")
        await wait_until(lambda: not engine.is_running())
    finally:
        await engine.stop()
    out = capsys.readouterr().out
    assert "MVIEW true" in out  # the breach/clear buttons are in the view
    assert "TVIEW true" in out  # the slider is in the view
    assert "TDEFAULT 0" in out  # boot value is a number, not the skeleton's ""
    assert "BREACHUI true" in out  # the button breaches the sensor
    assert "SLIDERUI 21.5" in out  # the slider sets the value


@pytest.mark.asyncio
async def test_child_inherits_parent_use_ui_view(tmp_path) -> None:
    # the main QA's --%%useUiView flows to children it creates (the skeleton
    # would silently disagree); an explicit initialProperties value wins.
    script = tmp_path / "uv.lua"
    script.write_text(
        "--%%useUiView:true\n"
        "function QuickApp:onInit()\n"
        "  self:createChildDevice({ name = 'A', type = 'com.fibaro.floodSensor' })\n"
        "  self:createChildDevice({ name = 'B', type = 'com.fibaro.floodSensor',\n"
        "    initialProperties = { useUiView = false } })\n"
        "  self:createChildDevice({ name = 'C', type = 'com.fibaro.windowSensor',\n"
        "    initialProperties = { uiView = {{{label=\"lbl\"}}} } })\n"
        "end\n"
    )
    engine = LuaEngine()
    await engine.start()
    try:
        qa_id = engine.load_qa_file(str(script))[0]

        def three_children() -> bool:
            return (
                sum(
                    1
                    for d in engine.api.state.devices.values()
                    if d.get("parentId") == qa_id and d.get("id", 0) >= 900000
                )
                == 3
            )

        await wait_until(three_children)
        children = {
            d["name"]: d
            for d in engine.api.state.devices.values()
            if d.get("parentId") == qa_id and d.get("id", 0) >= 900000
        }
        assert children["A"]["properties"]["useUiView"] is True  # inherited
        assert children["B"]["properties"]["useUiView"] is False  # explicit wins
        assert children["C"]["properties"]["useUiView"] is True  # uiView-bearing => v2
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_example_list_data_push_and_item_action(tmp_path, capsys) -> None:
    # examples/list.lua — the data-bound list fixture: the template passes
    # through verbatim, updateView("data", rows) lands in device.view, and
    # a per-item action resolves the item's fields into the args.
    engine = LuaEngine()
    await engine.start()
    try:
        qa_id = engine.load_qa_file(str(REPO_ROOT / "examples" / "list.lua"))[0]

        def data_pushed() -> bool:
            view = engine.api.state.devices[qa_id].get("view") or {}
            return len((view.get("speakersVolumeList") or {}).get("data") or []) == 2

        await wait_until(data_pushed)
        device, _ = engine.api.dispatch("GET", f"/devices/{qa_id}")
        lst = device["properties"]["uiView"][0]["components"][0]
        assert lst["type"] == "list" and lst["name"] == "speakersVolumeList"
        # the template is verbatim: {{data.field}} intact
        template = lst["components"][0]["components"]
        assert template[0]["text"] == "{{data.playerName}}"
        assert template[1]["eventBinding"]["onReleased"][0]["params"]["args"] == [
            "{{data.playerId}}"
        ]
        # a per-item action: the QA method receives the plain args
        status = engine.api.dispatch(
            "POST", f"/devices/{qa_id}/action/setPlayerVolume", {"args": ["player2", "80"]}
        )[1]
        assert status == 202
        await asyncio.sleep(0.4)
        assert "VOL player2 80" in capsys.readouterr().out
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_example_list_child_bindings_and_data(tmp_path, capsys) -> None:
    # examples/list-child.lua — the list hosted on a CHILD: the template's
    # direct-action bindings survive the --%%rsrc child transform, the data
    # push lands on the child's view, and a per-item action delivers to the
    # child class with the resolved item id.
    engine = LuaEngine()
    await engine.start()
    try:
        qa_id = engine.load_qa_file(str(REPO_ROOT / "examples" / "list-child.lua"))[0]

        def child_ready() -> bool:
            return any(
                d.get("parentId") == qa_id and d.get("id", 0) >= 900000
                for d in engine.api.state.devices.values()
            )

        await wait_until(child_ready)
        child_id = next(
            d["id"]
            for d in engine.api.state.devices.values()
            if d.get("parentId") == qa_id and d.get("id", 0) >= 900000
        )

        def data_pushed() -> bool:
            view = engine.api.state.devices[child_id].get("view") or {}
            return len((view.get("speakersVolumeList") or {}).get("data") or []) == 2

        await wait_until(data_pushed)
        device, _ = engine.api.dispatch("GET", f"/devices/{child_id}")
        lst = device["properties"]["uiView"][0]["components"][0]
        assert lst["type"] == "list"
        # the child transform kept the template's direct bindings verbatim
        btn = lst["components"][0]["components"][1]
        assert btn["eventBinding"]["onReleased"][0]["params"]["actionName"] == "togglePlayerMute"
        assert btn["eventBinding"]["onReleased"][0]["params"]["args"] == ["{{data.playerId}}"]
        # a per-item action on the child delivers to the Child class
        status = engine.api.dispatch(
            "POST", f"/devices/{child_id}/action/togglePlayerMute", {"args": ["player1"]}
        )[1]
        assert status == 202
        await asyncio.sleep(0.4)
        assert "Speakers MUTE player1" in capsys.readouterr().out
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_hc3_sdk_globals_fibaro_sleep_and_encode_url(tmp_path, capsys) -> None:
    # the two SDK globals ported late: __fibaroSleep (HC3 C-level, flua
    # aliases fibaro.sleep) and encodeURL (the SDK's URL encoder — every
    # non-alphanumeric byte becomes %XX uppercase hex, nil stays nil)
    script = tmp_path / "sdk.lua"
    script.write_text(
        "print('URL', encodeURL('a b/c%'))\n"
        "print('NIL', encodeURL(nil))\n"
        "setTimeout(function()\n"
        "  __fibaroSleep(50)\n"
        "  print('SLEPT')\n"
        "end, 10)\n"
    )
    engine = LuaEngine()
    await engine.start()
    try:
        engine.start_qa(str(script), None, {}, str(script))
        await wait_until(lambda: not engine.has_pending_work())
        out = capsys.readouterr().out
        assert "URL a%20b%2Fc%25" in out
        assert "NIL nil" in out
        assert "SLEPT" in out
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_settimeout_error_callback_routes_handler_failures(tmp_path, capsys) -> None:
    # the HC3's C addTimer takes an optional error callback — a failing
    # timer handler routes there instead of the engine error handler
    script = tmp_path / "timerrcb.lua"
    script.write_text(
        "setTimeout(function() error('boom') end, 10, function(err)\n"
        "  print('CAUGHT', tostring(err))\n"
        "end)\n"
        "setTimeout(function() print('DONE') end, 30)\n"
    )
    engine = LuaEngine()
    await engine.start()
    try:
        engine.start_qa(str(script), None, {}, str(script))
        await wait_until(lambda: not engine.has_pending_work())
        out = capsys.readouterr().out
        assert "CAUGHT" in out and "boom" in out, out
        assert "DONE" in out, out  # the QA survived the handler error
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_setinterval_error_callback_routes_each_tick(tmp_path, capsys) -> None:
    script = tmp_path / "intervalrcb.lua"
    script.write_text(
        "local n = 0\n"
        "local ref\n"
        "ref = setInterval(function()\n"
        "  n = n + 1\n"
        "  error('tick')\n"
        "end, 20, function(err)\n"
        "  print('CAUGHT', n, tostring(err))\n"
        "  if n >= 2 then clearInterval(ref) end\n"
        "end)\n"
        "setTimeout(function() print('DONE', n) end, 100)\n"
    )
    engine = LuaEngine()
    await engine.start()
    try:
        engine.start_qa(str(script), None, {}, str(script))
        await wait_until(lambda: not engine.has_pending_work())
        out = capsys.readouterr().out
        assert "CAUGHT 1" in out and "tick" in out, out
        assert "CAUGHT 2" in out, out
        assert "DONE 2" in out, out
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_export_strips_the_generated_unpack_envelope(tmp_path) -> None:
    # download->edit->upload round trips must keep the controller's files
    # stable: a header-carrying main keeps its own header (patched for UI,
    # file map and pins — ONE EOH, no generated envelope on top), so the
    # export is the file itself; headerless mains get a marked envelope that
    # export strips; extras lose their prepended metadata.
    original_main = (
        "--%%name:ListFuns\n"
        "--%%description:kept custom\n"  # header-only directive: must survive
        "--%%deviceId:54\n"
        "--%%qaFile:main\n"
        "-- --------------- EOH ---------------\n"
        "function QuickApp:onInit() print('hi') end\n"
    )
    fqa = {
        "name": "ListFuns",
        "type": "com.fibaro.binarySensor",
        "apiVersion": "1.3",
        "initialProperties": {"useUiView": True},
        "files": [
            {"name": "main", "isMain": True, "type": "lua", "content": original_main},
            {"name": "foo", "type": "lua", "content": "FOO = true\n"},
        ],
    }
    engine = LuaEngine()
    await engine.start()
    try:
        main_path, err = engine.fqa_to_files(fqa, str(tmp_path), device_id=57)
        assert err is None, err
        disk = (tmp_path / "ListFuns_main_57.lua").read_text()
        # the user's header is kept, patched — exactly one EOH, no envelope
        assert disk.count("-- --------------- EOH ---------------") == 1
        assert "--%%description:kept custom" in disk
        assert "--%%deviceId:57" in disk and "--%%deviceId:54" not in disk
        assert "--%%file:ListFuns_foo_57.lua,foo" in disk
        assert "--%%flua-envelope:true" not in disk
        qa_id, load_err = engine.load_qa_file(main_path)
        assert load_err is None, load_err
        export = engine.qa_export(qa_id)
        by_name = {f["name"]: f["content"] for f in export["files"]}
        assert by_name["main"] == disk  # the file IS the export (no envelope)
        assert by_name["foo"] == "FOO = true\n"  # no deviceId/qaFile metadata lines
        # stable: a second export is identical
        export2 = engine.qa_export(qa_id)
        assert {f["name"]: f["content"] for f in export2["files"]} == by_name
    finally:
        await engine.stop()
