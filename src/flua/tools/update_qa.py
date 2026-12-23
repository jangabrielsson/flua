"""updateQA: update an existing QA on the HC3 from an unpacked project."""

from __future__ import annotations

import argparse

from .common import build_fqa, hc3_engine
from .upload_qa import _update_existing

NAME = "updateQA"
HELP = "update an existing QA on the HC3 (files, name, UI properties, interfaces)"


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("qa_id", type=int, help="the QA's device id on the HC3")
    parser.add_argument("script", help="the QA main file")


def run(parser: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    engine = hc3_engine(parser)
    try:
        fqa, _ = build_fqa(args.script)
    except (FileNotFoundError, ValueError) as exc:
        parser.error(str(exc))
    return _update_existing(engine, parser, args.qa_id, fqa)
