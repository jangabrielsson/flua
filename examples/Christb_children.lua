--@Christb Fibaro forum

--%%name:My Child UI image mgt
--%%type:com.fibaro.deviceController
--%%property:userDescription=Child UI image change test
--%%useUiView:false
--%%warn:true

--%%u:{label="Title0",classes={"labelXXL"},text="Test Child image change",textAlign="right"}
--%%u:{label="Title1",classes={"title"},text="Test Child image change",textAlign="center"}
--%%u:{label="Title2",text="Test Child image change",textAlign="left"}
--%%u:{button='b1',text='changeIcon',onReleased="b1",visible=true,color='red'}

--%%rsrc:Child1UI:{{text='1000',visible=true,button='add1000',onReleased='plus1000',color='green'},{text='100',visible=true,button='add100',onReleased='plus100',color='green'},{text='10',visible=true,button='add10',onReleased='plus10',color='green'},{text='1',visible=true,button='add1',onReleased='plus1',color='green'}}
--%%rsrc:Child1UI:{space="div1",classes={"borderTop"}}
--%%rsrc:Child1UI:{{text='http://hc3-00006080/assets/userIcons/devices/User1006/User1006.png',visible=true,label='pathText'}}
--%%rsrc:Child1UI:{{text='',visible=true,url='http://hc3-00006080/assets/userIcons/devices/User1006/User1006.png',image='Icon'}}

--%%rsrc:Child2UI:{label="Title1",classes={"title"},text="Test Child 2",textAlign="left"}
--%%rsrc:Child2UI:{button='child2Button',classes={"textPositionBelow"},text='New Child 2 button',onReleased='child2Button',visible=true,color='orange'}

--%%rsrc:Child3UI:{label="labelXXL",classes={"minMaxWords","invertFill","iconsMinusPlus","slatsAngle","title"},text="Test Child 3",textAlign="right"}
--%%rsrc:Child3UI:{switch='child3Button',classes={"textPositionBelow"},text='⏸️⏮️ New Child 3 button',onReleased='child3Button',visible=true,color='cyan',onReleased='child3Button',classes={"textPositionBelow","toggle"}}
--%%rsrc:Child3UI:{slider='slider3',text='Slider 3',classes={"thick","iconsMinusPlus"},onChanged="child3Slider",min=10,max=70,step="1",unit="%"}

--%%rsrc:Child4UI:{select='slct04',text='Choix du type 1',onToggled='selectB04',visible=true,options={{type='option',text='Module ou QA',value='device'},{type='option',text='Pièce',value='room'},{type='option',text='Scène',value='scene'}}}
--%%rsrc:Child4UI:{collapsible='favs',classes={'title'},text='Type here to toggle colapsing',collapsed=false,disabled=false,visible=true,components={{label='lbl',classes={"title"},text='Type selector below',visible=true},{select='slct05',text='Choix du type 2',onToggled='selectB05',visible=true,options={{type='option',text='Module ou QA',value='device'},{type='option',text='Pièce',value='room'},{type='option',text='Scène',value='scene'}}}}}

--  %%rsrc:Child5UI:{tabView='Child5Tabs',activeTab='Tab_2',visible=true,onTabChanged='tabChanged',tabs={{name='Tab_1',text='Onglet_1',components={{label='Tab1Label',classes={"glued"},text='Tab 1 content',visible=true},{button="tab1B1",color='yellow',text="Tab1 Button 1",onReleased="tab1B1"}}},{name='Tab_2',text='Onglet_2',components={{label='Tab2Label',text='Tab 2 content',visible=true},{button="tab2B1",classes={"textPositionBelow"},color='black',text="Tab2 Button 1",onReleased="tab2B1"}}},{name='Tab_3',text='Onglet_3',components={{label='Tab3Label',text='Tab 3 content',visible=true},{text='My image',visible=true,url='http://192.168.1.10/fibaro/n_vicons/User1005.png',image='Icon'}}}}}
--%%rsrc:Child5UI:{tabView='Child5Tabs',activeTab='Tab_2',visible=true,onTabChanged='tabChanged',tabs={{name='Tab_1',text='Onglet_1',components={{label='Tab1Label',classes={"glued"},text='Tab 1 content',visible=true},{button="tab1B1",color='yellow',text="Tab1 Button 1",onReleased="tab1B1"}}},{name='Tab_2',text='Onglet_2',components={{label='Tab2Label',text='Tab 2 content',visible=true},{button="tab2B1",classes={"textPositionBelow"},color='black',text="Tab2 Button 1",onReleased="tab2B1"}}},{name='Tab_3',text='Onglet_3',components={{label='Tab3Label',text='Tab 3 content',visible=true},{text='My image',visible=true,url='http://hc3-00006080/assets/userIcons/devices/User1019/User1019.png',image='Icon'}}}}}
-- in image directive aboce classe={imageS,M,L} is making the image smaller 

--%%rsrc:Child6UI:{{text='Création d\'une table',classes={"labelXXL"},visible=true,label='title1',textAlign='center'}}
--%%rsrc:Child6UI:{{text='',visible=true,components={{text='A1',visible=true,label='A1'},{text='A2',visible=true,label='A2'},{text='A3',visible=true,label='A3'}},vertical='A'},{text='',visible=true,components={{text='B1',visible=true,label='B1'},{text='B2',visible=true,label='B2'},{text='B3',visible=true,label='B3'}},vertical='B'},{text='',visible=true,components={{text='C1',visible=true,label='C1'},{text='C2',visible=true,label='C2'},{text='C3',visible=true,label='C3'}},vertical='C'},{text='',visible=true,components={{text='D1',visible=true,label='D1'},{text='D2',visible=true,label='D2'},{text='D3',visible=true,label='D3'}},vertical='D'},{text='',visible=true,components={{text='E1',visible=true,label='E1'},{text='E2',visible=true,label='E2'},{text='E3',visible=true,label='E3'}},vertical='E'}}
--%%rsrc:Child6UI:{button='child6Button',classes={"textPositionAbove"},text='New Child 6 button',onReleased='child6Button',visible=true,color='green'}

--%%rsrc:Child7UI:{{text='Test of color ring',visible=true,label='lbl2'}}
--%%rsrc:Child7UI:{{text='',visible=true,colorSpace='RGB',colorPicker='colorRing',onChanged='ringChange'}}
--%%rsrc:Child7UI:{{text='',visible=true,classes={'borderBottom'},space='divider'}}
--%%rsrc:Child7UI:{{text='',visible=true,minTemperature='500',maxTemperature='5000',colorTemperature='2500',colorTemperaturePicker='temperaturePicker',onChanged='tempPickFun',init="k"}}

--%%proxy=true

ChildImage = {}
class "ChildImage"(QuickAppChild)
function ChildImage:__init(dev) QuickAppChild.__init(self, dev) end

-- the shared methods (plain args, no event table)
function ChildImage:tabChanged(tab)
    print(self.name, "TAB change to", tab)
end

function ChildImage:tab1B1()
    print("Tab1 button 1 pressed")
end

function ChildImage:tab2B1()
    print("Tab2 button 1 pressed")
end

function ChildImage:plus1000()
    print("Button 1000 pressed")
end

function ChildImage:plus100()  
    print("Button 100 pressed")
end
function ChildImage:plus10()  
    print("Button 10 pressed")
    self:changeIcon(10)
end

function ChildImage:plus1()  
    print("Button 1 pressed")
    self:changeIcon(1)
end

function ChildImage:changeIcon(qty)
    -- print("--- start incrementing icons ---")
    local i = 0

    local function updateNext()
        i = i + 1
        if i > qty then return end

        local url = "http://hc3-00006080/assets/userIcons/devices/User"..(1010+i)
        self:updateView("pathText", "text", url)
        self:updateView("Icon", "source", url)

        if i < qty then
            setTimeout(updateNext, 1000)
        end 
      end

    updateNext()     
end

function ChildImage:child2Button()
    print("Child 2 New button pressed")
end

function ChildImage:child3Slider(value)
    local level = tonumber(value)
    print("Child 3 slider:", level)
end

function ChildImage:child3Button()
    print("Child 3 New button pressed")
end

function ChildImage:selectB04(event)
    local choice=event and event.values and event.values[1]
      print("Choice 1 is:",json.encode(event))

end

function ChildImage:selectB05(event)
    local choice=event and event.values and event.values[1]
      print("Choice 2 is:",json.encode(event))

end

function ChildImage:ringChange(event)
    print("New color setting:",json.encode(event))
end

function ChildImage:tempPickFun(event)
    print("New temp:",event.."°C")
end

function ChildImage:child6Button()
  print("Child6Button pressed")
  local column = {"A","B","C","D","E"}
    for k,v in ipairs(column) do
        for i=1,3 do
         local value = math.random(1,100)
         print("Updating "..v..i.." with random value:",value)
            --fibaro.sleep(1000)
         self:updateView(v..i,"text",v ..i.." "..value)
        end
    end
    --self:updateView("A1","text","A1")
end

function ChildImage:turnOn()
  print("Child device ",self.name," is On")
end

function ChildImage:turnOff()
  print("Child device ",self.name," is Off")
end

function ChildImage:setValue(value)
  print("Child device 7",self.name," lightning changed to ",value)
end
-- end of children class  --- 
function QuickApp:colorView(libel,bold,taille,couleur,texte,valueColor,prefix)
      --print("colorView()1 ; couleur:-",couleur,"-") --Version 0.3
      if valueColor then
          local value="<font size="..taille.." color="..couleur..">"..(prefix or "").."</font><font size="..taille.." color="..valueColor..">"..texte.."</font>"
          if bold then value="<b>"..value.."</b>" end
          self:updateView(libel,"text",value)
      elseif bold==true then
          self:updateView(libel,'text',"<b><font size="..taille.." color="..couleur.."'>"..texte.."</font></b>")
          print("colorView() 2; libel: "..libel..", taille: "..taille..",couleur:"..couleur..",texte: "..texte)
      else
          self:updateView(libel,'text',"<font size="..taille.." color="..couleur..">"..texte.."</font>")
          print("colorView() 3; libel: "..libel..", taille: "..taille..",couleur:"..couleur..",texte: "..texte)
      end
end

function QuickApp:b1()
  print("Button b1 pressed")
  --self:changeIc(1) does not work in V1
  self:updateView("Title2","text","<img src='http://hc3-00006080/assets/userIcons/devices/User1015/User1015.png'>") --"<img src='http://
end

function QuickApp:changeIc(qty)
  print("--- start incrementing icons by " .. qty .. " ---")
  self.child1:changeIcon(qty)
end

function QuickApp:onInit()
  print("QA ",self.name," is starting")
  if _FLUA then _FLUA.keepAlive() end
  self:initChildDevices({
    ["com.fibaro.deviceController"] = ChildImage,
    ["com.fibaro.remoteColorController"] = ChildImage,
    ["com.fibaro.windowSensor"] = ChildImage,
  })
  local tmap = {}
  for _, c in pairs(self.childDevices) do tmap[c.type] = true end
  if not tmap["com.fibaro.deviceController"] then
    
    self.child1=self:createChildDevice(
      { name = "Child 1 - Image Changes", 
                type = "com.fibaro.deviceController",
                initialProperties = { uiView = fibaro.RSRC.Child1UI } }, ChildImage)

    self.child2=self:createChildDevice(
      { name = "Child 2 - Button Changes", 
                type = "com.fibaro.deviceController",
                initialProperties = { uiView = fibaro.RSRC.Child2UI } }, ChildImage)

    self.child3=self:createChildDevice(
      { name = "Child 3 - Slider", 
                type = "com.fibaro.deviceController",
                initialProperties = { uiView = fibaro.RSRC.Child3UI } }, ChildImage)

    self.child4=self:createChildDevice(
      { name = "Child 4 - Selector", 
                type = "com.fibaro.deviceController",
                initialProperties = { uiView = fibaro.RSRC.Child4UI } }, ChildImage)

    self.child5=self:createChildDevice(
      { name = "Child 5 - Tabs", 
                type = "com.fibaro.deviceController",
                initialProperties = { uiView = fibaro.RSRC.Child5UI } }, ChildImage)
              
    self.child6=self:createChildDevice(
      { name = "Child 6 - Tableau", 
                type = "com.fibaro.deviceController",
                initialProperties = { uiView = fibaro.RSRC.Child6UI } }, ChildImage)  
  end

  if not tmap["com.fibaro.remoteColorController"] then
       
    self.child7=self:createChildDevice(
      { name = "Child 7 - circles", 
                type = "com.fibaro.remoteColorController",
                initialProperties = { uiView = fibaro.RSRC.Child7UI } }, ChildImage)  
  end

  local child6 = nil
  for id,c in pairs(self.childDevices) do
    if c.name == "Child 6 - Tableau" then
      child6 = c
    end
  end

  self:colorView("Title0",true,5,"#FF0000","Test Parent image change","#0000FF")
  self:colorView("Title1",true,4,"#0000FF","Test Child image change","#FF0000")
  self:updateView("Title2","text","<img src='http://hc3-00006080/assets/userIcons/devices/User1020/User1020.png'>") --"<img src='http://192.168.1.10/fibaro/n_vicons/User1008.png'>")                
  -- fibaro.sleep(5000)
  -- self.child1:updateView("pathText","text","http://hc3-00006080/assets/userIcons/devices/User1021/User1021.png") --<img src='http://192.168.1.10/fibaro/n_vicons/User1008.png'>") --"http://192.168.1.10/fibaro/n_vicons/User1074.png")
  -- self.child1:updateView('Icon','source',"http://hc3-00006080/assets/userIcons/devices/User1021/User1021.png") --http://192.168.1.10/fibaro/n_vicons/User1074.png")

  -- if child6 then 
  --   local i = 0
  --   setInterval(function() 
  --     i = i + 1
  --     child6:updateView("B3","text","BXB " .. i) 
  --   end, 1000) 
  -- end
  
end