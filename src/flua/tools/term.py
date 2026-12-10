"""term: a terminal development dashboard for one QA (offline sim).

Runs one QA in the simulated HC3, auto-restarts it on save (``--watch``),
and shows three tabbed screens in a curses dashboard:

1. logs (upper) + refreshStates (lower) — independently scrollable,
2. the QA's UI elements and their live values,
3. the QA's files, with a key to update the project to the HC3.

Keys: 1/2/3 (or Tab) switch screen, f focuses the logs/events pane,
up/down scroll, r restart, enter uploads to the HC3, q quit.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import subprocess
import sys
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

_LOG_TAIL = 1000


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("file", help="the QA file to run")
    parser.add_argument(
        "--no-watch",
        action="store_true",
        help="don't auto-restart the QA when the file changes",
    )


def _short(value: object, limit: int = 40) -> str:
    text = repr(value) if not isinstance(value, str) else value
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _ui_lines(engine: LuaEngine, qa_id: int) -> list[str]:
    """``name (type): value`` for every UI element — the live value from
    the updateView state wins over the static text/value."""
    dev = engine.api.state.devices.get(int(qa_id))
    if dev is None:
        return []
    ui_view = (dev.get("properties") or {}).get("uiView")
    view = dev.get("view") or {}
    out: list[str] = []

    def value_of(component: dict) -> object:
        live = view.get(component.get("name")) or {}
        for key in ("text", "value", "source", "url", "data"):
            if key in live:
                return live[key]
        for key in ("text", "value", "source", "url"):
            if key in component:
                return component[key]
        return None

    def walk(node: object) -> None:
        if isinstance(node, dict):
            name, typ = node.get("name"), node.get("type")
            if name:
                val = value_of(node)
                suffix = f" = {_short(val)}" if val is not None else ""
                out.append(f"{name} ({typ}){suffix}")
            for child in node.values():
                walk(child)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(ui_view if isinstance(ui_view, list) else [])
    return out


def _file_lines(engine: LuaEngine, qa_id: int) -> list[tuple[str, str]]:
    """``(label, path)`` for the QA's files — main first, then extras."""
    entries = engine.qa_file_entries(int(qa_id)) or []
    lines: list[tuple[str, str]] = []
    for entry in entries:
        path = entry.get("path") or ""
        if entry.get("isMain"):
            lines.append((f"main  {Path(path).name}", path))
        else:
            lines.append((f"extra {Path(path).name}", path))
    return lines


def _event_line(envelope: dict) -> tuple[str, str]:
    """(event_type, compact line) for one refreshStates entry."""
    data = envelope.get("data") or {}
    objects = envelope.get("objects") or []
    device = objects[0].get("objectId") if objects else "?"
    event_type = envelope.get("type") or "Event"
    if "property" in data:
        return event_type, (
            f"{event_type} device={device} {data['property']}={data.get('newValue')!r}"
        )
    if "id" in data:
        return event_type, f"{event_type} device={device}"
    return event_type, f"{event_type} device={device}"


# log level letter + color pair (D/T/W/E/F)
_LEVELS = {
    "debug": ("D", 1),
    "trace": ("T", 2),
    "warning": ("W", 3),
    "error": ("E", 4),
    "info": ("F", 5),  # flua notices land on 'info'
}

# refreshStates event type -> color pair
_EVENT_COLORS = {
    "DevicePropertyUpdatedEvent": 6,
    "DeviceCreatedEvent": 1,
    "DeviceRemovedEvent": 4,
}


def _init_colors() -> None:
    if not curses.has_colors():
        return
    curses.start_color()
    try:
        curses.use_default_colors()
        bg = -1
    except Exception:
        bg = curses.COLOR_BLACK
    curses.init_pair(1, curses.COLOR_GREEN, bg)    # D
    curses.init_pair(2, curses.COLOR_BLUE, bg)     # T
    curses.init_pair(3, curses.COLOR_YELLOW, bg)   # W (orange-ish)
    curses.init_pair(4, curses.COLOR_RED, bg)      # E
    curses.init_pair(5, curses.COLOR_MAGENTA, bg)  # F (purple)
    curses.init_pair(6, curses.COLOR_CYAN, bg)     # refreshStates


def _segments(stdscr: curses.window, row: int, col: int, parts, width: int) -> None:
    """Render [(text, attr), ...] starting at col, truncated to width."""
    for text, attr in parts:
        if col >= width:
            return
        stdscr.addnstr(row, col, text[: width - col], width - col, attr)
        col += len(text)


def _color(pair: int) -> int:
    return curses.color_pair(pair) if pair and curses.has_colors() else 0


def _window(rows: list, scroll: int, height: int) -> list:
    """The visible slice of ``rows`` scrolled up ``scroll`` lines from the tail."""
    if not rows:
        return []
    start = max(0, len(rows) - height - scroll)
    return rows[start : len(rows) - scroll]


def _draw(
    stdscr: curses.window,
    engine: LuaEngine,
    qa_id: int,
    path: str,
    tab: int,
    log_scroll: int,
    event_scroll: int,
    focus: int,
    ui_scroll: int,
    file_idx: int,
    watch: bool,
    status: str,
) -> None:
    stdscr.erase()
    height, width = stdscr.getmaxyx()

    info = engine.qa_info(qa_id) or {}
    name = info.get("name") or Path(path).stem
    screens = "1:logs  2:ui  3:files"
    header = f" flua term · {Path(path).name} · QA {qa_id} ({name}) · {screens} "
    stdscr.addnstr(0, 0, header[: width - 1], width - 1, curses.A_REVERSE)

    # ---- key bar (always) -------------------------------------------------
    keys = " 1/2/3:screen  f:focus  ↑↓:scroll  r:restart  enter:upload  q:quit "
    stdscr.addnstr(height - 1, 0, keys[: width - 1], width - 1, curses.A_REVERSE)

    if tab == 0:
        # logs (upper half) + refreshStates (lower half), separated by a line
        split = max(2, int(height * 0.5))
        log_top, log_bottom = 2, split
        ev_top = split + 2
        ev_bottom = height - 1  # events use every row down to the key bar

        messages = list(engine.api.state.debug_messages)[-_LOG_TAIL:]
        log_rows = []
        for msg in messages:
            stamp = time.strftime("%H:%M:%S", time.localtime(msg.get("timestamp") or 0))
            level = msg.get("type") or ""
            letter, color = _LEVELS.get(level, ("?", 5))
            tag = msg.get("tag") or ""
            body = msg.get("message", "")
            suffix = f" {tag}: {body}" if tag else f" {body}"
            log_rows.append([
                (f"[{stamp}]", 0),
                (f"[{letter}]", _color(color) | curses.A_BOLD),
                (suffix, 0),
            ])

        event_rows = []
        for _, envelope in engine.api.state.events:
            etype, line = _event_line(envelope)
            color = _EVENT_COLORS.get(etype, 0)
            event_rows.append([
                (etype, _color(color) | curses.A_BOLD),
                (line[len(etype):], 0),
            ])

        # pane titles (focused is highlighted; refreshStates count in cyan)
        log_title = f" logs ({len(log_rows)}) {'◄' if focus == 0 else ''} "
        ev_title = f" refreshStates ({len(event_rows)}) {'◄' if focus == 1 else ''} "
        stdscr.addnstr(1, 0, log_title[: width - 1], width - 1,
                       curses.A_REVERSE if focus == 0 else 0)
        stdscr.addnstr(split + 1, 0, ev_title[: width - 1], width - 1,
                       curses.A_REVERSE if focus == 1 else _color(6))

        # the divider between the two panes
        stdscr.addnstr(split, 0, "─" * (width - 1), width - 1)

        for row, segs in enumerate(_window(log_rows, log_scroll, log_bottom - log_top)):
            _segments(stdscr, log_top + row, 0, segs, width)
        for row, segs in enumerate(_window(event_rows, event_scroll, ev_bottom - ev_top)):
            _segments(stdscr, ev_top + row, 0, segs, width)

    elif tab == 1:
        lines = _ui_lines(engine, qa_id)
        body = _window(lines, ui_scroll, height - 5)
        for row, line in enumerate(body):
            stdscr.addnstr(1 + row, 0, line[: width - 1], width - 1)

    elif tab == 2:
        files = _file_lines(engine, qa_id)
        for row, (label, fpath) in enumerate(files):
            style = curses.A_REVERSE if row == file_idx else 0
            stdscr.addnstr(1 + row, 0, (label + "  " + fpath)[: width - 1], width - 1, style)
        if not files:
            stdscr.addnstr(1, 0, "no files", width - 1)

    # ---- status line (upload result etc.), drawn last so it wins -------
    if status:
        stdscr.addnstr(height - 2, 0, status[: width - 1], width - 1,
                       curses.A_BOLD | curses.A_REVERSE)

    stdscr.refresh()


def run(parser: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    if curses is None:
        parser.error("--tool term needs a terminal (curses) — not available on this platform")
    path = str(Path(args.file).resolve())
    if not Path(path).exists():
        parser.error(f"cannot open {args.file}: no such file")

    devnull = open(os.devnull, "w", encoding="utf-8")
    engine = LuaEngine(api_mode="local", log_stream=devnull)
    loop = asyncio.new_event_loop()

    async def _start() -> tuple[int, str]:
        await engine.start()
        qa_id, err = engine.load_qa_file(path)
        if qa_id is None:
            return -1, err or "cannot load the QA"
        engine.qa_keep_alive(qa_id)
        return int(qa_id), ""

    threading.Thread(target=loop.run_forever, name="flua-term", daemon=True).start()
    try:
        qa_id, start_err = asyncio.run_coroutine_threadsafe(_start(), loop).result(timeout=30)
    except BaseException as exc:  # pragma: no cover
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

    def upload() -> str:
        project_dir = str(Path(path).parent)
        try:
            proc = subprocess.run(
                [sys.executable, "-m", "flua", "--tool", "uploadQA", project_dir],
                capture_output=True,
                text=True,
                timeout=120,
            )
            out = (proc.stdout + proc.stderr).strip().splitlines()
            return out[-1][:200] if out else f"uploadQA exit {proc.returncode}"
        except subprocess.TimeoutExpired:
            return "uploadQA timed out"
        except OSError as exc:
            return f"uploadQA failed: {exc}"

    mtime = os.path.getmtime(path)

    def _session(stdscr: curses.window) -> int:
        nonlocal mtime
        _init_colors()
        curses.curs_set(0)
        stdscr.nodelay(True)
        stdscr.keypad(True)
        tab = 0
        log_scroll = 0
        event_scroll = 0
        focus = 0
        ui_scroll = 0
        file_idx = 0
        status = ""
        file_count = 0

        while True:
            key = stdscr.getch()
            if key in (ord("q"), 27):
                break
            if key in (ord("1"), ord("2"), ord("3")):
                tab = int(chr(key)) - 1
            elif key == 9:  # Tab
                tab = (tab + 1) % 3
            elif key == ord("f"):
                focus = 1 - focus
            elif key == ord("r"):
                restart()
            elif key == curses.KEY_UP:
                if tab == 0 and focus == 0:
                    log_scroll += 1
                elif tab == 0 and focus == 1:
                    event_scroll += 1
                elif tab == 1:
                    ui_scroll += 1
                elif tab == 2:
                    file_idx = max(0, file_idx - 1)
            elif key == curses.KEY_DOWN:
                if tab == 0 and focus == 0:
                    log_scroll = max(0, log_scroll - 1)
                elif tab == 0 and focus == 1:
                    event_scroll = max(0, event_scroll - 1)
                elif tab == 1:
                    ui_scroll = max(0, ui_scroll - 1)
                elif tab == 2:
                    file_idx = min(file_count - 1, file_idx + 1) if file_count else 0
            elif key in (curses.KEY_PPAGE,):
                if tab == 0 and focus == 0:
                    log_scroll += 10
                elif tab == 0 and focus == 1:
                    event_scroll += 10
            elif key == curses.KEY_NPAGE:
                if tab == 0 and focus == 0:
                    log_scroll = max(0, log_scroll - 10)
                elif tab == 0 and focus == 1:
                    event_scroll = max(0, event_scroll - 10)
            elif key in (10, 13):  # Enter
                if tab == 2:
                    status = "uploading to HC3…"
                    _draw(stdscr, engine, qa_id, path, tab, log_scroll, event_scroll,
                          focus, ui_scroll, file_idx, not args.no_watch, status)
                    status = upload()

            if not args.no_watch:
                try:
                    now = os.path.getmtime(path)
                except OSError:
                    now = mtime
                if now != mtime:
                    mtime = now
                    time.sleep(0.2)
                    restart()

            file_count = len(_file_lines(engine, qa_id))
            _draw(stdscr, engine, qa_id, path, tab, log_scroll, event_scroll,
                  focus, ui_scroll, file_idx, not args.no_watch, status)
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
