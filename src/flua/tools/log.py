"""log: tail a QA's debug messages from the HC3 (Ctrl-C to stop).

The stream starts from the controller's current buffer — everything the
HC3 still holds for the QA, so messages logged between two commands
(uploadQA, then log) are not lost — and then polls for new ones with the
/ debugMessages id cursor. One tag filter, so only the QA's own lines
print; scene/other tags stay out.
"""

from __future__ import annotations

import argparse
import time
import urllib.parse
from datetime import datetime

from .common import hc3_engine

NAME = "log"
HELP = "tail a QA's debug messages from the HC3 (Ctrl-C to stop)"


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "qa",
        help="the QA's device id (1464), its tag (QUICKAPP1464), or an "
        "exact tag to filter on",
    )
    parser.add_argument(
        "--lines",
        type=int,
        default=None,
        help="initial history: the newest N buffered messages (default: "
        "everything the controller still holds)",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=1.0,
        help="poll interval in seconds (default 1)",
    )


def _fetch_page(engine, tag: str, last: int, lines: int | None) -> tuple[list[dict], int]:
    query: dict[str, str] = {"filter": tag, "last": str(last)}
    if lines is not None:
        query["offset"] = str(lines)
    url = "/debugMessages?" + urllib.parse.urlencode(query)
    data, status = engine.api.dispatch_hc3("GET", url, None)
    if status != 200:
        raise RuntimeError(f"GET {url} failed (HTTP {status})")
    messages = (data or {}).get("messages") or []
    next_last = (data or {}).get("nextLast")
    if next_last is None and messages:
        next_last = max(int(m.get("id") or 0) for m in messages)
    return messages, int(next_last or last)


def _print(messages: list[dict]) -> None:
    for message in messages:
        stamp = datetime.fromtimestamp(int(message.get("timestamp") or 0)).strftime(
            "%H:%M:%S"
        )
        print(f"[{stamp}][{message.get('type', '')}]: {message.get('message', '')}")


def run(parser: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    engine = hc3_engine(parser)
    tag = str(args.qa)
    if tag.isdigit():
        tag = f"QUICKAPP{tag}"
    print(f"flua log: tailing {tag} — Ctrl-C to stop")
    last = 0
    first = True
    try:
        while True:
            lines = args.lines if first else None  # history cap: first page only
            first = False
            messages, last = _fetch_page(engine, tag, last, lines)
            _print(messages)
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print("flua log: stopped")
    return 0
