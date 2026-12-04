"""flua --tool qaStatus: a QA's hub-side state (modified + main hash)."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

MAIN_CONTENT = "--%%name:Heating\nfunction QuickApp:onInit() print('hi') end\n"
MAIN_HASH = hashlib.sha256(MAIN_CONTENT.encode("utf-8")).hexdigest()

DEVICES = [
    {
        "id": 57,
        "name": "Heating",
        "type": "com.fibaro.deviceController",
        "modified": 1720000000000,
        "interfaces": ["quickApp"],
    },
    {"id": 12, "name": "Ceiling lamp", "type": "com.fibaro.binarySwitch",
     "interfaces": ["light"], "modified": 1710000000000},
]


class _MockHub(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        path = self.path.split("?")[0]
        if path == "/api/devices":
            body = DEVICES
        elif path == "/api/quickApp/57/files/main":
            body = {"name": "main", "type": "lua", "isMain": True, "content": MAIN_CONTENT}
        else:
            self.send_response(404)
            self.end_headers()
            return
        payload = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):  # silence request logs
        pass


def _fake_home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    return home


def _scrubbed() -> dict[str, str]:
    env = os.environ.copy()
    for key in ("HC3_URL", "HC3_HOST", "HC3_USER", "HC3_PASSWORD"):
        env.pop(key, None)
    return env


def _run(*argv: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "flua", "--tool", "qaStatus", *argv],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=120,
        env=_scrubbed(),
    )


def test_qa_status_reports_modified_and_main_hash(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(_fake_home(tmp_path)))
    server = ThreadingHTTPServer(("127.0.0.1", 0), _MockHub)
    threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    ).start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}"
        (tmp_path / ".env").write_text(
            f"HC3_URL={url}\nHC3_USER=admin\nHC3_PASSWORD=secret\n"
        )
        result = _run("57", cwd=tmp_path)
        assert result.returncode == 0, result.stdout + result.stderr
        payload = json.loads(result.stdout)
        assert payload == {
            "id": 57,
            "ok": True,
            "name": "Heating",
            "modified": 1720000000000,
            "mainHash": MAIN_HASH,
        }
    finally:
        server.shutdown()
        server.server_close()


def test_qa_status_unknown_qa_exits_1(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(_fake_home(tmp_path)))
    server = ThreadingHTTPServer(("127.0.0.1", 0), _MockHub)
    threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    ).start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}"
        (tmp_path / ".env").write_text(
            f"HC3_URL={url}\nHC3_USER=admin\nHC3_PASSWORD=secret\n"
        )
        result = _run("999", cwd=tmp_path)
        assert result.returncode == 1
        payload = json.loads(result.stdout)
        assert payload["ok"] is False
        assert "cannot read main" in payload["error"]
    finally:
        server.shutdown()
        server.server_close()


def test_qa_status_requires_hc3_url(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(_fake_home(tmp_path)))
    result = _run("57", cwd=tmp_path)
    assert result.returncode == 2
    assert "HC3_URL" in result.stderr
    assert result.stdout == ""
