"""Remote HC3 REST client (M3): the online half of the api dispatcher.

Blocking urllib calls — the api.* surface is synchronous (like on the HC3),
so a remote call blocks the calling QA's thread for the HTTP round trip.
LAN-local, typically a few milliseconds; the pump is frozen for the
duration (same documented exception as the debugger's sockets).

Safety: the HC3 locks itself after 4 failed credential attempts, so any
401/403 response aborts flua immediately through the on_auth_error hook —
it is never retried.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)


class Hc3Remote:
    def __init__(
        self,
        base_url: str,
        user: str | None = None,
        password: str | None = None,
        pin: str | None = None,
        on_auth_error: Callable[[int, str], None] | None = None,
        timeout: float = 10.0,
    ) -> None:
        base_url = base_url.rstrip("/")
        if base_url.endswith("/api"):
            base_url = base_url[: -len("/api")]
        self._base = base_url
        self._user = user
        self._password = password
        self._pin = pin
        self._on_auth_error = on_auth_error
        self._timeout = timeout

    @property
    def base_url(self) -> str:
        return self._base

    @property
    def auth_header(self) -> str | None:
        """The Basic auth header for the configured credentials (None when
        no user is set — the HC3 serves some endpoints anonymously)."""
        return self._auth_header()

    def _auth_header(self) -> str | None:
        if not self._user:
            return None
        token = base64.b64encode(f"{self._user}:{self._password or ''}".encode()).decode()
        return f"Basic {token}"

    def multipart(
        self,
        method: str,
        path: str,
        fields: list[tuple[str, str]] | None = None,
        files: list[tuple[str, str, str]] | None = None,
        timeout: float | None = None,
    ) -> tuple[Any, int]:
        """One multipart/form-data call — the HC3 web UI's wire format for
        POST /quickApp/import, which preserves an .fqa package verbatim
        (custom uiCallbacks names included) where the JSON POST /quickApp
        create re-derives them with generated defaults (live-verified
        5.22x, the mangled-button bug). ``fields`` are (name, value) form
        fields; ``files`` are (name, filename, content) file parts — the
        backend requires a filename on the file part (a filename-less part
        crashes the import handler with a bodyless 500, live-verified).
        ``X-Fibaro-Version: 2`` rides along like the web UI's interceptor."""
        boundary = "----flua" + uuid.uuid4().hex
        parts: list[str] = []
        for name, value in fields or []:
            parts.append(
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                f"{value}\r\n"
            )
        for name, filename, content in files or []:
            parts.append(
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"; '
                f'filename="{filename}"\r\n'
                f"Content-Type: application/octet-stream\r\n\r\n"
                f"{content}\r\n"
            )
        payload = ("".join(parts) + f"--{boundary}--\r\n").encode("utf-8")
        url = self._base + "/api" + path
        headers = {
            "Accept": "application/json",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "X-Fibaro-Version": "2",
        }
        auth = self._auth_header()
        if auth:
            headers["Authorization"] = auth
        request = urllib.request.Request(url, data=payload, headers=headers, method=method.upper())
        return self._exchange(request, method, path, url, timeout)

    def request(
        self,
        method: str,
        path: str,
        query: dict[str, str] | None = None,
        body: Any = None,
        timeout: float | None = None,
        version: str | None = "2",
    ) -> tuple[Any, int]:
        """One REST call -> (data, status). A 401/403 invokes the auth guard
        and aborts flua — never retried (the HC3 locks after 4 attempts).

        ``version`` rides as ``X-Fibaro-Version`` like the web UI's
        interceptor (default 2 — the shape the HC3 serves its own UI and
        QA context; some resources answer a different shape per version —
        GET /api/icons returns the type-definition table under 2 and the
        library dict under 1 — so callers needing the library shape pass
        version="1"). NEVER combine query params with X-Fibaro-Version 2
        on /api/icons — the controller hangs."""
        url = self._base + "/api" + path
        if query:
            # spaces as %20, not '+' (quote_via=quote): the HC3 decodes
            # %-escapes but not the form-style '+' (PLua's urlencode sends
            # %20 — names with spaces must match on the wire)
            url += "?" + urllib.parse.urlencode(query, quote_via=urllib.parse.quote)
        headers = {"Accept": "application/json"}
        if version is not None:
            headers["X-Fibaro-Version"] = version
        auth = self._auth_header()
        if auth:
            headers["Authorization"] = auth
        payload = None
        if body is not None:
            if isinstance(body, str):
                # raw string bodies go verbatim — the api.post data path
                # (httpx content=); no Content-Type, like httpx.
                payload = body.encode("utf-8")
            elif (
                method.upper() == "POST"
                and path.startswith("/quickApp")
                and isinstance(body, dict)
                and "file" in body
            ):
                # flua's offline convention {file = base64, roomId}: the real
                # HC3 takes the .fqa as the raw JSON body (verified against
                # the uploadFQA call: api.hc3.post("/quickApp/", fqaString)).
                # roomId rides the query string.
                try:
                    raw = str(body["file"])
                    payload = base64.b64decode(raw + "=" * (-len(raw) % 4))
                except (ValueError, binascii.Error):
                    return None, 400  # malformed base64: the HC3 is never called
                if body.get("roomId") is not None:
                    query = dict(query or {})
                    query.setdefault("roomId", str(int(body["roomId"])))
                    url = self._base + "/api" + path + "?" + urllib.parse.urlencode(
                        query, quote_via=urllib.parse.quote
                    )
            else:
                # raw UTF-8, not \uXXXX escapes: the HC3's JSON parser mangles
                # escaped non-ASCII (BMP -> Latin-1 low byte, surrogate pairs
                # -> garbage). Raw UTF-8 bytes round-trip whole (é and emoji
                # alike) — the "emojis broken in the viewer" report.
                payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
                headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=payload, headers=headers, method=method.upper())
        return self._exchange(request, method, path, url, timeout)

    def _exchange(
        self,
        request: urllib.request.Request,
        method: str,
        path: str,
        url: str,
        timeout: float | None = None,
    ) -> tuple[Any, int]:
        try:
            with urllib.request.urlopen(request, timeout=timeout or self._timeout) as response:
                status = response.status
                raw = response.read()
        except urllib.error.HTTPError as exc:
            status = exc.code
            raw = exc.read()
            # close the error response while its socket is alive — an
            # unclosed HTTPError finalized later (after the connection
            # died) raises from close() and triggers the unraisable-
            # exception warning at GC time
            exc.close()
        except Exception as exc:
            logger.debug("hc3 request failed for %s %s: %s", method, path, exc)
            return None, 0  # transport failure: no HTTP status
        if status in (401, 403):
            if self._on_auth_error is not None:
                self._on_auth_error(status, url)
            return None, status
        if not raw:
            return None, status
        try:
            return json.loads(raw.decode("utf-8")), status
        except ValueError:
            # some firmware serves non-ASCII names as Latin-1 bytes — a
            # broken UTF-8 byte fails the first parse (the 'P ö test'
            # report: the upload succeeded but the response did not parse).
            # Decode Latin-1 before giving up on JSON.
            try:
                return json.loads(raw.decode("latin-1")), status
            except ValueError:
                return raw.decode("utf-8", errors="replace"), status
