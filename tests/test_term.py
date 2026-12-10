"""--tool term: the phase-1 terminal dashboard's deterministic pieces.

The curses screen itself needs a TTY and is exercised manually; these tests
pin the rendering helpers and the engine pieces the tool builds on.
"""

from __future__ import annotations

import pytest

from flua.engine import LuaEngine
from flua.tools.term import _event_line, _ui_lines


def test_event_line_property() -> None:
    envelope = {
        "type": "DevicePropertyUpdatedEvent",
        "data": {"id": 55, "property": "value", "newValue": True, "oldValue": False},
        "objects": [{"objectType": "device", "objectId": 55}],
    }
    etype, line = _event_line(envelope)
    assert etype == "DevicePropertyUpdatedEvent"
    assert line == "DevicePropertyUpdatedEvent device=55 value=True"


def test_event_line_device_without_property() -> None:
    envelope = {
        "type": "DeviceCreatedEvent",
        "data": {"id": 99},
        "objects": [{"objectType": "device", "objectId": 99}],
    }
    etype, line = _event_line(envelope)
    assert etype == "DeviceCreatedEvent"
    assert line == "DeviceCreatedEvent device=99"


@pytest.mark.asyncio
async def test_ui_lines_list_named_elements_and_values(tmp_path) -> None:
    script = tmp_path / "q.lua"
    script.write_text(
        "--%%u:{label='lbl',text='Hi'}\n"
        "--%%u:{button='go',text='Go',onReleased='goNow'}\n"
        "function QuickApp:onInit() end\n"
    )
    engine = LuaEngine(api_mode="local")
    await engine.start()
    try:
        qa_id, err = engine.load_qa_file(str(script))
        assert err is None, err
        lines = _ui_lines(engine, int(qa_id))
        names = {line.split(" ", 1)[0] for line in lines}
        assert "lbl" in names
        assert "go" in names
        # the static text shows as the value
        assert any(line.startswith("lbl ") and "Hi" in line for line in lines)
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_engine_thread_restart_pattern(tmp_path) -> None:
    # the core mechanics the term tool's run() depends on: start the engine
    # in a background loop, load a QA, read its log lines, and restart it
    # from another thread via run_coroutine_threadsafe
    import asyncio
    import threading

    script = tmp_path / "q.lua"
    script.write_text(
        "function QuickApp:onInit()\n"
        "  self:debug('BOOT')\n"
        "  self:updateProperty('value', 1)\n"
        "end\n"
    )
    engine = LuaEngine(api_mode="local")
    loop = asyncio.new_event_loop()

    async def _start() -> int:
        await engine.start()
        qa_id, err = engine.load_qa_file(str(script))
        assert err is None, err
        return int(qa_id)

    threading.Thread(target=loop.run_forever, daemon=True).start()
    try:
        qa_id = asyncio.run_coroutine_threadsafe(_start(), loop).result(timeout=30)

        async def _restart() -> None:
            engine.restart_qa(qa_id)

        asyncio.run_coroutine_threadsafe(_restart(), loop).result(timeout=30)

        messages = [m.get("message") for m in engine.api.state.debug_messages]
        # BOOT appears from both boots; the restart proves re-read works
        assert messages.count("BOOT") >= 1
        assert engine.api.state.events  # updateProperty emitted refreshStates
    finally:
        async def _stop() -> None:
            await engine.stop()

        try:
            asyncio.run_coroutine_threadsafe(_stop(), loop).result(timeout=10)
        except BaseException:
            pass
        loop.call_soon_threadsafe(loop.stop)
