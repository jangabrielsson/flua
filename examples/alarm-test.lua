--%%name:alarm-test
--%%type:com.fibaro.genericDevice
--%%debug:refreshState=true
--%%mode:online

local function countPartitions()
  local partitions = api.get("/alarms/v1/partitions")
  print("Partitions:",#partitions)
end

-------------- EOH -----------------
local function main()
  _FLUA.loadSimDevice("alarmPanel")
  countPartitions()

  api.post("/alarms/v1/partitions", {name='MyPartition'})
  countPartitions()

  _FLUA.loadQAfromString([[
    --%%name:Zone53
    --%%type:com.fibaro.alarmPartition

    function QuickApp:onInit()
      self:debug("Inited")
    end

    function QuickApp:arm() 
      self:updateProperty('armed',true) 
    end
    function QuickApp:disarm() 
      self:updateProperty('armed',false) 
    end
  ]])

  countPartitions()

  fibaro.call(5001, "arm")
end

function QuickApp:onInit()
  --main()
  local events = RefreshStateSubscriber()
  events:subscribe(
    function(event) return true end,
    function(event)
      print(json.encode(event))
    end
  )
  events:run()
end