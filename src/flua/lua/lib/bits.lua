-- bit32 + bit shims over Lua 5.4's native bitwise operators.
-- The HC3 (Lua 5.3) ships bit32; flua's Lua 5.4 removed it in favor of the
-- native & | ~ << >> operators. HC3 code — and bundled libraries like sha2
-- that probe for bit/bit32 and fall back to SLOW pure-Lua arithmetic when
-- neither exists — must keep the library calls, so flua provides these
-- fast native-backed shims globally in every QA environment.

local MASK32 = 0xffffffff

local function u32(x)
  -- normalize to bit32's unsigned 32-bit domain (0 .. 2^32-1)
  return x % 0x100000000
end

local function fold(op, a, b, ...)
  local r = op(u32(a), u32(b))
  for i = 1, select("#", ...) do
    r = op(r, u32(select(i, ...)))
  end
  return r
end

local bit32 = {}

function bit32.band(a, b, ...)
  return fold(function(x, y) return x & y end, a, b, ...)
end

function bit32.bor(a, b, ...)
  return fold(function(x, y) return x | y end, a, b, ...)
end

function bit32.bxor(a, b, ...)
  return fold(function(x, y) return x ~ y end, a, b, ...)
end

function bit32.bnot(a)
  return MASK32 & ~u32(a)
end

function bit32.lshift(a, n)
  if n < 0 then
    return bit32.rshift(a, -n) -- negative displacements shift the other way
  end
  return MASK32 & (u32(a) << n)
end

function bit32.rshift(a, n)
  if n < 0 then
    return bit32.lshift(a, -n)
  end
  return u32(a) >> n
end

function bit32.arshift(a, n)
  -- bit32's domain is unsigned 32-bit: the result is 0..2^32-1, the vacant
  -- left bits filled with copies of bit 31
  local x = u32(a)
  if n < 0 then
    return bit32.lshift(a, -n)
  end
  if n >= 32 then
    return x >= 0x80000000 and MASK32 or 0
  end
  if x < 0x80000000 then
    return x >> n
  end
  -- this runtime's >> fills zeros on negatives (logical), so fill the top
  -- n bits manually with the sign copies
  return MASK32 & ((x >> n) | (~0 << (32 - n)))
end

function bit32.lrotate(a, n)
  local x, m = u32(a), n % 32
  return MASK32 & ((x << m) | (x >> (32 - m)))
end

function bit32.rrotate(a, n)
  local x, m = u32(a), n % 32
  return MASK32 & ((x >> m) | (x << (32 - m)))
end

local function check_field(w, f)
  if w <= 0 or f < 0 or w + f > 32 then
    error("trying to access non-existent bits", 3)
  end
end

function bit32.extract(a, w, f)
  w, f = w or 1, f or 0
  check_field(w, f)
  return bit32.rshift(a, f) & ((1 << w) - 1)
end

function bit32.replace(a, v, w, f)
  w, f = w or 1, f or 0
  check_field(w, f)
  local mask = ((1 << w) - 1) << f
  return (u32(a) & ~mask) | ((u32(v) << f) & mask)
end

-- the HC2-era LuaBitOp spelling: bit.band/... plus rol/ror/bswap/tobit/tohex
local bit = {}
bit.band, bit.bor, bit.bxor = bit32.band, bit32.bor, bit32.bxor
bit.bnot = bit32.bnot
bit.lshift, bit.rshift, bit.arshift = bit32.lshift, bit32.rshift, bit32.arshift
bit.rol, bit.ror = bit32.lrotate, bit32.rrotate

function bit.tobit(x)
  x = u32(x) | 0 -- force integer, then the 32-bit SIGNED value
  return x >= 0x80000000 and (x - 0x100000000) or x
end

function bit.tohex(x, n)
  n = n or 8
  if x < 0 then
    x = x + 0x100000000
  end
  return string.format("%0" .. n .. "x", x):sub(-n)
end

function bit.bswap(x)
  x = u32(x)
  return ((x & 0x000000ff) << 24)
    | ((x & 0x0000ff00) << 8)
    | ((x & 0x00ff0000) >> 8)
    | ((x & 0xff000000) >> 24)
end

return { bit32 = bit32, bit = bit }
