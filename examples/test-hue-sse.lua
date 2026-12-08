--%%name:hue-sse
--%%type:com.fibaro.deviceController
--%%u:{label='status',text='connecting'}
--%%var:HOST=config.Hue_ip,"<hue-bridge-ip>"
--%%svar:KEY=config.Hue_user,"<hue-application-key>"
--%%var:WATCHDOG=900000
--%%var:TIMEOUT=3600000
--%%var:DEMO_MS=0
-- Example: Hue v2 SSE event stream (net.HTTPClient) with a watchdog +
-- Last-Event-ID reconnect — the robust pattern for a stream the server
-- never closes and the HC3 closes silently after TIMEOUT of inactivity.
--
-- Run with:
--   .venv/bin/flua examples/test-hue-sse.lua
--   .venv/bin/flua -D 'var:HOST="192.168.1.50"' -D 'svar:KEY="xxxx"' examples/test-hue-sse.lua
--   .venv/bin/flua -D 'var:DEMO_MS=60000' examples/test-hue-sse.lua
--
-- The QA reads its config from QuickApp variables (HC3-safe, not
-- os.getenv):
--   HOST      the bridge ip/hostname        (default 127.0.0.1: refuses
--            instantly offline so the reconnect loop demos cleanly)
--   KEY       the hue-application-key       (secret; empty = no auth)
--   WATCHDOG  reconnect if no event in this window, ms (default 15 min)
--   TIMEOUT   the HC3 stream inactivity timeout, ms (default 60 min)
--   DEMO_MS   flua-only demo leash: exit with a summary after N ms
--             (0 = run forever)
--
-- The design: the bridge deliberately never closes the stream, and the
-- HC3's HTTPClient has NO close() — so "reconnect" means start a fresh
-- request() and drop the old one's callbacks (the old connection ends on
-- its own). The watchdog reconnects before the HC3 timeout can fire, and
-- Last-Event-ID makes each reconnect lossless. Without a bridge the error
-- callback fires and the QA retries every few seconds — clean, no crash.

-- One raw SSE event block (the lines through the terminating blank line):
-- returns the data: payload (a JSON list of events) or nil for a
-- comment-only block (the ": hi" the bridge sends at connect). The event
-- id is a field INSIDE each JSON event, not an SSE id: line.
local function parseSseBlock(block)
  for line in (block .. "\n"):gmatch("([^\n]*)\n") do
    local field, value = line:match("^([^:]+):%s?(.*)$")
    if field == "data" then
      return value
    end
  end
  return nil
end

function QuickApp:onInit()
  self.host = self:getVariable("HOST") or "192.168.1.2"
  self.key = self:getVariable("KEY") or ""
  self.watchdogMs = tonumber(self:getVariable("WATCHDOG")) or 900000
  self.timeoutMs = tonumber(self:getVariable("TIMEOUT")) or 3600000
  self.demoMs = tonumber(self:getVariable("DEMO_MS")) or 0
  self.lastId = nil
  self.events = 0
  self.connects = 0
  self._watchdog = nil

  self:debug(string.format("hue-sse: host=%s watchdog=%dms timeout=%dms demo=%dms",
    self.host, self.watchdogMs, self.timeoutMs, self.demoMs))

  self.http = net.HTTPClient({ timeout = self.timeoutMs })
  self:startStream()

  -- flua demo leash: a finite run that reports and exits (0 = run forever)
  if self.demoMs > 0 and _FLUA then
    setTimeout(function()
      self:debug(string.format("hue-sse: demo summary — %d events over %dms", self.events, self.demoMs))
      exit(0)
    end, self.demoMs)
  end
end

function QuickApp:startStream()
  local headers = {
    Accept = "text/event-stream",
    ["Cache-Control"] = "no-cache",
    ["hue-application-key"] = self.key,
  }
  if self.lastId then
    headers["Last-Event-ID"] = self.lastId  -- resume where we left off
  end
  self.connects = self.connects + 1
  self:updateView("status", "text", "connecting #" .. tostring(self.connects))

  self.http:request("https://" .. self.host .. "/eventstream/clip/v2", {
    options = { headers = headers, checkCertificate = false },  -- Hue self-signed cert
    success = function(resp) self:onBlock(resp.data) end,
    error = function(err) self:onError(err) end,
  })
  self:kickWatchdog()
end

function QuickApp:onBlock(block)
  self:kickWatchdog()  -- any bytes from the bridge prove liveness
  local data = parseSseBlock(block)
  if not data then return end  -- ": hi" comment / keepalive

  local ok, messages = pcall(json.decode, data)
  if not ok or type(messages) ~= "table" then
    self:debug("hue-sse: unparseable event: " .. tostring(data):sub(1, 120))
    return
  end
  for _, msg in ipairs(messages) do
    if msg.id then self.lastId = msg.id end  -- uuid; last wins, sent as Last-Event-ID
    local mtype = msg.type or "?"
    self.events = self.events + 1
    self:debug(string.format("hue-sse: event #%d %s %s", self.events, mtype,
      tostring(json.encode(msg.data or {})):sub(1, 100)))
    self:updateView("status", "text",
      tostring(self.events) .. " events · last " .. mtype)
  end
end

-- The Hue event id is a UUID (opaque, not monotonic), so you cannot detect
-- lost events by comparing ids. The reconnect is lossless via Last-Event-ID
-- (the bridge replays everything after the given id) as long as its event
-- buffer did not overflow during the gap; for exactness after a long
-- outage, reconcile by GETting the resources you care about and comparing
-- against your cached state.

function QuickApp:onError(err)
  self:debug("hue-sse: stream error (" .. tostring(err):sub(1, 80) .. ") — reconnecting")
  self:reconnectSoon()
end

function QuickApp:reconnectSoon()
  -- no close() on HTTPClient: drop the old stream (its callbacks just stop
  -- mattering) and start a fresh one after a short backoff
  setTimeout(function() self:startStream() end, 5000)
end

function QuickApp:kickWatchdog()
  if self._watchdog then clearTimeout(self._watchdog) end
  self._watchdog = setTimeout(function()
    self:debug(string.format("hue-sse: no event for %dms — watchdog reconnect", self.watchdogMs))
    self:startStream()
  end, self.watchdogMs)
end
