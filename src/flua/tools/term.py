"""term: a terminal development dashboard for one QA (offline sim).

Runs one QA in the simulated HC3, auto-restarts it when its file changes
(the ``--watch`` behavior), and shows the console log tail plus a
refreshStates ticker in a curses dashboard. Phase 1 of a terminal mini-IDE:
keys ``r`` (restart), ``v`` (toggle the UI element list), ``q`` (quit). The
HC3-side views (log tail, upload/update) are later phases.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import threading
import time
from pathlib import Path

try:
    import curses
except ImportError:  # Windows: curses is not in the stdlib
    curses = None  # type: ignore[assignment]

from ..engine import LuaEngine

NAME = "term"
HELP = "a terminal dev dashboard for one QA: watch, log tail, refreshStates (offline sim)"

_LOG_TAIL = 300


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("file", help="the QA file to run")
    parser.add_argument(
        "--no-watch",
        action="store_true",
        help="don't auto-restart the QA when the file changes",
    )


def _ui_element_lines(engine: LuaEngine, qa_id: int) -> list[str]:
    """A flat ``name: type`` list for the QA's uiView (phase-1 UI view)."""
    dev = engine.api.state.devices.get(int(qa_id))
    if dev is None:
        return []
    ui_view = (dev.get("properties") or {}).get("uiView")
    out: list[str] = []

    def walk(value: object) -> None:
        if isinstance(value, dict):
            name = value.get("name")
            typ = value.get("type")
            if name:
                out.append(f"{name}: {typ}")
            for child in value.values():
                walk(child)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(ui_view if isinstance(ui_view, list) else [])
    return out


def _event_line(envelope: dict) -> str:
    """One refreshStates entry as a compact line."""
    data = envelope.get("data") or {}
    objects = envelope.get("objects") or []
    device = objects[0].get("objectId") if objects else "?"
    event_type = envelope.get("type") or "Event"
    if "property" in data:
        return f"{event_type} device={device} {data['property']}={data.get('newValue')!r}"
    if "id" in data:
        return f"{event_type} device={device}"
    return f"{event_type} device={device}"


def _draw(
    stdscr: curses.window,
    engine: LuaEngine,
    qa_id: int,
    path: str,
    show_ui: bool,
    watch: bool,
    event_count: int,
) -> None:
    stdscr.erase()
    height, width = stdscr.getmaxyx()

    info = engine.qa_info(qa_id) or {}
    name = info.get("name") or Path(path).stem
    mode = f"watch{'·ui' if show_ui else ''}" if watch else ("ui" if show_ui else "off")
    header = f" flua term · {Path(path).name} · QA {qa_id} ({name}) · {mode} "
    stdscr.addnstr(0, 0, header[: width - 1], width - 1, curses.A_REVERSE)

    # ---- log tail pane (top ~2/3) -------------------------------------------
    log_top = 1
    log_bottom = max(log_top + 1, int(height * 0.66))
    for line_no in range(log_top, log_bottom):
        stdscr.addnstr(line_no, 0, " " * (width - 1), width - 1)
    messages = list(engine.api.state.debug_messages)[-_LOG_TAIL:]
    visible = messages[-(log_bottom - log_top - 1) :] if log_bottom - log_top > 1 else []
    row = log_top
    for msg in visible:
        stamp = time.strftime("%H:%M:%S", time.localtime(msg.get("timestamp") or 0))
        tag = msg.get("tag") or ""
        msg_text = msg.get("message", "")
        line = f"[{stamp}] {tag}: {msg_text}" if tag else f"[{stamp}] {msg_text}"
        stdscr.addnstr(row, 0, line[: width - 1], width - 1)
        row += 1

    # ---- events ticker (a few lines above the key bar) ---------------------
    events = list(engine.api.state.events)
    bar = f" refreshStates · {event_count} events · {len(engine.api.state.devices)} devices "
    bar_row = height - 2
    stdscr.addnstr(bar_row, 0, bar[: width - 1], width - 1, curses.A_REVERSE)
    for i, (_, envelope) in enumerate(reversed(events[-3:])):
        line = _event_line(envelope)
        stdscr.addnstr(bar_row - 1 - i, 0, line[: width - 1], width - 1)

    # ---- UI element pane -----------------------------------------------------
    if show_ui:
        for i, line in enumerate(_ui_element_lines(engine, qa_id)):
            row = log_bottom + i
            if row >= bar_row - 4:
                break
            stdscr.addnstr(row, 0, line[: width - 1], width - 1)

    # ---- key bar --------------------------------------------------------------
    keys = " r:restart  v:ui  q:quit "
    stdscr.addnstr(height - 1, 0, keys[: width - 1], width - 1, curses.A_REVERSE)
    stdscr.refresh()


def run(parser: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    if curses is None:
        parser.error("--tool term needs a terminal (curses) — not available on this platform")
    path = str(Path(args.file).resolve())
    if not Path(path).exists():
        parser.error(f"cannot open {args.file}: no such file")

    # the QA's console output normally goes to stdout too; inside the curses
    # screen it would fight the redraws, so sink it (the log tail reads the
    # /debugMessages buffer, which is independent of the print stream)
    devnull = open(os.devnull, "w", encoding="utf-8")
    engine = LuaEngine(api_mode="local", log_stream=devnull)
    loop = asyncio.new_event_loop()

    async def _start() -> tuple[int, str]:
        await engine.start()
        qa_id, err = engine.load_qa_file(path)
        if qa_id is None:
            return -1, err or "cannot load the QA"
        engine.qa_keep_alive(qa_id)  # the run stays alive for watch/restart
        return int(qa_id), ""

    threading.Thread(target=loop.run_forever, name="flua-term", daemon=True).start()
    try:
        qa_id, start_err = asyncio.run_coroutine_threadsafe(_start(), loop).result(timeout=30)
    except BaseException as exc:  # pragma: no cover - startup is fast
        loop.call_soon_threadsafe(loop.stop)
        parser.error(f"cannot start the sim: {exc}")
    if qa_id == -1:
        loop.call_soon_threadsafe(loop.stop)
        parser.error(start_err)

    def restart() -> None:
        async def _run() -> None:
            try:
                engine.restart_qa(qa_id)
            except ValueError as exc:
                engine.post_log("error", f"[term] restart failed: {exc}")

        asyncio.run_coroutine_threadsafe(_run(), loop)

    mtime = os.path.getmtime(path)
    event_count = 0

    def _session(stdscr: curses.window) -> int:
        nonlocal mtime, event_count
        curses.curs_set(0)
        stdscr.nodelay(True)
        stdscr.keypad(True)
        show_ui = False
        while True:
            key = stdscr.getch()
            if key in (ord("q"), 27):  # q or Esc
                break
            if key == ord("r"):
                restart()
            elif key == ord("v"):
                show_ui = not show_ui

            if not args.no_watch:
                try:
                    now = os.path.getmtime(path)
                except OSError:
                    now = mtime
                if now != mtime:
                    mtime = now
                    time.sleep(0.2)  # let the editor finish writing
                    restart()

            event_count = len(engine.api.state.events)
            _draw(stdscr, engine, qa_id, path, show_ui, not args.no_watch, event_count)
            time.sleep(0.1)
        return 0

    try:
        code = curses.wrapper(_session)
    except KeyboardInterrupt:
        code = 0
    finally:
        async def _stop() -> None:
            await engine.stop()

        try:
            asyncio.run_coroutine_threadsafe(_stop(), loop).result(timeout=10)
        except BaseException:
            pass
        loop.call_soon_threadsafe(loop.stop)
        devnull.close()
    return code
