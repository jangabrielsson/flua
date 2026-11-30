-- ackerman function
function ackermann(m, n)
  if m == 0 then
    return n + 1
  elseif n == 0 then
    return ackermann(m - 1, 1)
  else
    return ackermann(m - 1, ackermann(m, n - 1))
  end
end

-- test the ackermann function
local t0 = os.clock()
local s = ackermann(3, 7)
local t1 = os.clock()
print("Result:", s)
print("Time:", (t1 - t0) / 0.113633)