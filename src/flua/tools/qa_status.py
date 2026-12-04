"""qaStatus: one QA's hub-side state — modified timestamp + main hash.

The data source for the extension's push-conflict check (and an agent
surface): the hub's modified timestamp from /devices and the sha256 of
the current main file content from /quickApp/{id}/files/main. The hash
matches the one the extension computes over the unpacked main file, so a
local edit or a web-editor change on the controller shows up as a hash
difference before upload.

Always prints one JSON document on stdout:

    {"id": 57, "name": "Heating", "modified": 1720000000000,
     "mainHash": "<sha256 hex>", "ok": true}
"""

from __future__ import annotations

import argparse
import hashlib
import json
from typing import Any

from ..environment import EnvChain
from ..hc3 import Hc3Remote

NAME = "qaStatus"
HELP = "a QA's hub-side state (modified timestamp + main hash) as one JSON document"


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("id", type=int, help="the QA's device id on the HC3")
    parser.add_argument(
        "--timeout",
        type=float,
        default=5.0,
        metavar="SECONDS",
        help="hub request timeout (default 5s)",
    )


def run(parser: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    chain = EnvChain()
    url = chain.get("HC3_URL")
    if not url:
        parser.error(
            "online mode requires HC3_URL (or HC3_HOST) in the environment — "
            "set HC3_URL/HC3_USER/HC3_PASSWORD in the .env chain"
        )
    remote = Hc3Remote(url, chain.get("HC3_USER"), chain.get("HC3_PASSWORD"), timeout=args.timeout)
    doc: dict[str, Any] = {"id": args.id, "ok": False}
    try:
        devices, status = remote.request("GET", "/devices")
    except Exception as exc:  # transport surprises: report, never crash
        doc["error"] = f"cannot list devices: {exc}"
        print(json.dumps(doc))
        return 1
    if status == 200 and isinstance(devices, list):
        for dev in devices:
            if isinstance(dev, dict) and dev.get("id") == args.id:
                doc["modified"] = dev.get("modified")
                doc["name"] = dev.get("name")
                break
    try:
        data, status = remote.request("GET", f"/quickApp/{args.id}/files/main")
    except Exception as exc:
        doc["error"] = f"cannot read main: {exc}"
        print(json.dumps(doc))
        return 1
    if status == 200 and isinstance(data, dict) and isinstance(data.get("content"), str):
        doc["mainHash"] = hashlib.sha256(data["content"].encode("utf-8")).hexdigest()
        doc["ok"] = True
    else:
        doc["error"] = f"cannot read main (HTTP {status})"
    print(json.dumps(doc))
    return 0 if doc["ok"] else 1
