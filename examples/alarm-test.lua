--%%name:alarm-test
--%%type:com.fibaro.genericDevice
--%%debug:refreshState=true
--%%mode:offline
--%%warn:true

local function countPartitions()
  local partitions = api.get("/alarms/v1/partitions")
  print("Partitions:",#partitions)
end

-------------- EOH -----------------
local function main()
  _FLUA.loadSimDevice("alarmPanel")
  countPartitions() -- count = 0

  api.post("/alarms/v1/partitions", {name='MyPartition'})
  countPartitions() -- count = 1

  _FLUA.loadSimDevice('alarmPartition')
  countPartitions() -- count = 2

  fibaro.call(5001, "arm")

  local sensor = _FLUA.loadSimDevice('doorSensor')
  local part = api.get("/alarms/v1/partitions/1")
  part.devices[#part.devices + 1] = sensor -- Lua arrays are 1-indexed
  api.put("/alarms/v1/partitions/1", part) -- add sensor to partition

  api.post("/alarms/v1/partitions/1/actions/arm") -- arm partition

  fibaro.call(sensor,"breach") -- trigger sensor breach
end

function QuickApp:onInit()
  local events = RefreshStateSubscriber()
  events:subscribe(
    function(event) return true end,
    function(event)
      local t = event.type
      if t == "AlarmPartitionArmedEvent" then
        print("Armed",event.data.partitionId,event.data.armed)
      elseif t == 'HomeDisarmStateChangedEvent' then
        print("Home armed", not event.data.newValue)
      elseif t == 'AlarmPartitionBreachedEvent' then
        print("Breached",event.data.partitionId,event.data.breached)
      elseif t == 'HomeBreachedEvent' then
        print("Home breached",event.data.breached)
      end
    end
  )
  events:run()
  main()
end