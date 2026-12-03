# Note: what the HC3's net.* modules are built from (LuaEnvironment field guide)

Status: reverse-engineered 2026-12-03 from the 5.221.21 `LuaEnvironment` binary
(aarch64 ELF, stripped) in the local rootfs. Method: string table + typeinfo +
relocation analysis, source comparison against websocketpp 0.8.2 and avhttp
v2.9.9, and the shipped plugin sources (`com.fibaro.sonosSystem`, `denonHeos`,
`nuvoPlayer`, …) as ground truth for the Lua-facing API. No live HC3 involved.

Everything below shares one `boost::asio` io_context. Fibaro's own layer is a
thin session framework (`ITCPSession` / `BaseTCPSession` / `TCPSession` /
`TCPSecureSession`) plus per-module wrappers; the third-party libraries do the
protocol work.

## net.HTTPClient — avhttp 2.9.9

- Library: **avhttp 2.9.9** (avplayer/avhttp, Boost.Asio async HTTP client).
  The binary carries the literal version string `avhttp/2.9.9` and the build
  paths `…/usr/include/avhttp/impl/http_stream.ipp`.
- Transport: `avhttp::detail::variant_stream<tcp_socket, ssl_stream>` — plain
  TCP or TLS; Fibaro's `HTTPClient` / `HTTPClient::Request` rides on
  `avhttp::http_stream` (`HTTPClient::handleOpen` is the async read handler).
- Features visible in the strings: chunked transfer decoding
  (`handle_chunked_size`, `handle_skip_crlf`), redirects + the full status
  phrase table, **SOCKS4/5 proxies** (`handle_socks_process`, "SOCKS
  unsupported version", "SOCKS username required", …), and TLS options straight
  from avhttp's ssl_stream: `use_certificate` / `add_certificate_authority`
  (client certs + CA) and `checkCertificate` — **off by default**, avhttp's own
  warning "Allowed to use unauthorized SSL certificates !" pins it.
- Streaming: Fibaro special-cases two content types — `text/event-stream`
  (SSE: line-delimited events) and `multipart/x-mixed-replace`
  (`boundary=` parsing, MJPEG-style) — on avhttp's three read modes
  (`transfer_all`, `transfer_at_least`, `read_until_delim_string`).
- Fibaro adds an `X-Fibaro-Version` header.

## net.WebSocketClient — websocketpp 0.8.2 + a Fibaro keepalive wrapper

- Library: **websocketpp 0.8.2** (zaphoyd/websocketpp; hybi13 processor, asio
  transport). Exact string matches against connection_impl.hpp: "connection::ping
  called from invalid state", "Warning: a pong_timeout_handler is set but the
  transport in use does not support timeouts.", "Pong timeout", "pong_timeout
  error: ".
- Lua surface (complete, from the method-name block): `isOpen`, `registerEvent`,
  `send`, `sendBinary`, `close`, `setPingInterval`, `setPongTimeout`,
  `enablePing`, `disablePing`, `setServerCACert`. Events: `connected`,
  `disconnected`, `error`, `dataReceived` (the Sonos plugin registers exactly
  these). Method names double as `std::domain_error` messages for
  invalid-state calls.
- Keepalive: Fibaro's `enablePing()`/`setPingInterval(seconds)` drive periodic
  `connection::ping()` calls; websocketpp arms a **per-ping pong timer**
  (`config::timeout_pong = 5000` ms, `setPongTimeout(milliseconds)` to change),
  and each new ping **cancels and re-arms** the previous timer. On timeout the
  pong-timeout handler fires (Fibaro surfaces "Pong timeout" through the
  `error` event) — **the connection is not closed**. flua's implementation
  follows all of this (see below).
- `send()` rejects non-UTF-8 with "payload is not valid UTF-8 - use
  sendBinary() to send binary data" — flua mirrors the message verbatim.
- HTTP proxy support through websocketpp's asio proxy write path; DNS resolve
  timeouts ("DNS resolution timed out").

## net.TCPSocket — Fibaro's own class (luabind), raw boost::asio

- No third-party library. `TCPSocket` is bound with **luabind** (the only
  module using it; the ws/mqtt modules use hand-rolled dispatch). Method
  strings: `read`, `readBytes`, `readUntil`, `write`, `cancel`, `close`;
  constructors/connects take an `OptionsGroup<TCPSocketOptionsGroup>`.
- Sits on Fibaro's session hierarchy (`TCPSession`, `TCPSecureSession` for
  TLS) over plain boost::asio TCP sockets.

## net.UDPSocket — Fibaro's own class (luabind), boost::asio::ip::udp

- No third-party library. `UDPSocket` (luabind) with `sendTo`, `bind`,
  `set_option`, and a `broadcast` option; the boost::asio UDP reactive socket
  service + UDP resolver do the work. (Used by shipped plugins: nuvo,
  camerasFinder, DenonHeos — so it is a real HC3 API even though the class is
  thin.)

## mqtt.Client — async_mqtt (v3.1.1 + v5 machinery)

- Library: **async_mqtt** (redboltz/async_mqtt — the
  `mqtt::endpoint<Mutex, LockGuard, PacketIdBytes>` 3-parameter design; the
  predecessor mqtt_cpp had a 4-parameter endpoint including the socket type).
  Both `mqtt::v3_1_1::` and `mqtt::v5::` packet machinery is compiled in (v5
  properties, puback reason codes, …). Exact version not pinned — it is a
  numeric macro, not a string.
- Lua surface (from the option/name strings): `keepAlivePeriod`,
  `cleanSession`, `clientId`, `lastWill`; TLS options `allowUnauthorized`,
  `clientCertificate`, `certificateAuthority`, `useSNI`; `mqtt.QoS`
  (AT_MOST_ONCE/AT_LEAST_ONCE/EXACTLY_ONCE); `mqtt.ConnectReturnCode`
  (ACCEPTED … NOT_AUTHORIZED — v3.1.1 codes); schemes `mqtt`/`mqtts`; errors
  "MQTT client failed with error: " / "MQTT client not connected".
- Whether the Lua surface exposes MQTT 5 is not evident from the strings —
  everything user-visible there is v3.1.1-flavoured (which is what flua
  mirrors). See also docs/notes/notes-hc3-mqtt-tls.md for an HC3 MQTT-TLS
  field report (ALPN).

## Not present on the HC3: net.WebSocketServer / net.UDPServer

No `WebSocketServer` or `UDPServer` string exists anywhere in the binary, and
no shipped plugin uses either — while every other net.* module above has
string + plugin evidence. flua's `net.WebSocketServer`/`net.UDPServer` are
flua extensions, not HC3 ports.

## What flua implements (mapping + divergences)

- HTTPClient: Python `urllib` in worker threads behind the same Lua surface
  (timeout, `checkCertificate`, SSE — engine.py special-cases
  `text/event-stream`). Divergence: **no SOCKS** (the HC3's avhttp has SOCKS4/5
  built in); HTTP proxy credential rewriting exists.
- WebSocketClient: hand-rolled RFC 6455 client (`src/flua/websocket.py`,
  threads + write lock). Keepalive now matches the HC3 semantics established
  above: `enablePing`/`setPingInterval`/`disablePing`/`setPongTimeout` (ms,
  default 5000), per-ping cancel-and-rearm window, "Pong timeout" via the
  `error` event, connection stays open. Missing vs the HC3: `setServerCACert`
  and the `registerEvent` name (flua uses `addEventListener`).
- TCPSocket/UDPSocket: Python sockets; API surface per the HC3 (`read`/`write`
  aliases, `readUntil`, `sendTo`/`receive`, broadcast).
- mqtt.Client: minimal hand-rolled MQTT 3.1.1 (`src/flua/mqtt.py`, stdlib
  only — lupa stays the sole runtime dependency). No v5.

## Open questions

- The **default ping interval** for `enablePing()` — it lives in Fibaro's
  stripped wrapper (a periodic asio timer), not in websocketpp; no string,
  symbol, or relocation exposes it. flua uses 30 s (unverified).
- Whether the HC3's Lua `mqtt.Client` exposes MQTT 5 (the machinery is
  compiled in, but the visible Lua surface is v3.1.1).
- The HC3-side behaviour of calling a ws method in an invalid state (throws a
  domain_error whose message is the method name) — flua silently no-ops
  some of these instead.
