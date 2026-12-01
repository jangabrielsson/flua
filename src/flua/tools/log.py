"""log: tail a QA's debug messages from the HC3 (Ctrl-C to stop).

The stream starts from the controller's current buffer — everything the
HC3 still holds for the QA, so messages logged between two commands
(uploadQA, then log) are not lost — and then re-polls the newest page,
deduping by message id (the HC3's ``last``/``nextLast`` pair is a BACKWARD
cursor — the id of the next OLDER message — so a forward tail cannot use
it). One tag filter, so only the QA's own lines print; scene/other tags
stay out.
"""

from __future__ import annotations

import argparse
import time
import urllib.parse
from datetime import datetime

from .common import hc3_engine

NAME = "log"
HELP = "tail a QA's debug messages from the HC3 (Ctrl-C to stop)"

INITIAL_PAGE = 200  # first poll: the controller's whole buffer
STREAM_PAGE = 50  # later polls: the newest page (new arrivals)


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


def _fetch_page(engine, tag: str, page: int) -> list[dict]:
    url = "/debugMessages?" + urllib.parse.urlencode({"filter": tag, "offset": str(page)})
    data, status = engine.api.dispatch_hc3("GET", url, None)
    if status != 200:
        raise RuntimeError(f"GET {url} failed (HTTP {status})")
    return (data or {}).get("messages") or []


def run(parser: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    engine = hc3_engine(parser)
    tag = str(args.qa)
    if tag.isdigit():
        tag = f"QUICKAPP{tag}"
    print(f"flua log: tailing {tag} — Ctrl-C to stop")
    seen = 0
    first = True
    try:
        while True:
            page = args.lines if (first and args.lines is not None) else (
                INITIAL_PAGE if first else STREAM_PAGE
            )
            first = False
            messages = _fetch_page(engine, tag, page)
            # the response is newest-first; print only the new ids, in
            # chronological order
            fresh = [m for m in messages if int(m.get("id") or 0) > seen]
            for message in reversed(fresh):
                stamp = datetime.fromtimestamp(int(message.get("timestamp") or 0)).strftime(
                    "%H:%M:%S"
                )
                print(f"[{stamp}][{message.get('type', '')}]: {message.get('message', '')}")
            if fresh:
                seen = max(int(m.get("id") or 0) for m in fresh)
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print("flua log: stopped")
    return 0
