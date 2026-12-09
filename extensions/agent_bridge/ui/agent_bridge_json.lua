-- agent_bridge_json.lua
-- Minimal, dependency-free JSON encoder/decoder for X4 Foundations LuaJIT 5.1.
-- Exposes `_G.AgentBridgeJSON` (and returns it if loaded via require).

local M = {}

local escape_char_map = {
    ["\\"] = "\\\\",
    ["\""] = "\\\"",
    ["\b"] = "\\b",
    ["\f"] = "\\f",
    ["\n"] = "\\n",
    ["\r"] = "\\r",
    ["\t"] = "\\t",
}

local function escape_char(c)
    return escape_char_map[c] or string.format("\\u%04x", string.byte(c))
end

local function encode_string(s)
    return "\"" .. s:gsub("[%z\1-\31\\\"]", escape_char) .. "\""
end

local function is_array(t)
    local max_idx = 0
    local count = 0
    for k, _ in pairs(t) do
        if type(k) ~= "number" or k < 1 or math.floor(k) ~= k then
            return false, 0
        end
        if k > max_idx then
            max_idx = k
        end
        count = count + 1
    end
    if count == 0 then
        return false, 0
    end
    return max_idx == count, max_idx
end

local function encode_val(v, depth)
    if depth > 16 then
        return "\"<max_depth>\""
    end
    local tv = type(v)
    if tv == "nil" then
        return "null"
    elseif tv == "boolean" then
        return v and "true" or "false"
    elseif tv == "number" then
        if v ~= v or v == math.huge or v == -math.huge then
            return "null"
        end
        return string.format("%.14g", v)
    elseif tv == "string" then
        return encode_string(v)
    elseif tv == "table" then
        local arr, n = is_array(v)
        local parts = {}
        if arr then
            for i = 1, n do
                parts[i] = encode_val(v[i], depth + 1)
            end
            return "[" .. table.concat(parts, ",") .. "]"
        else
            for k, val in pairs(v) do
                if type(k) == "string" or type(k) == "number" then
                    parts[#parts + 1] = encode_string(tostring(k)) .. ":" .. encode_val(val, depth + 1)
                end
            end
            return "{" .. table.concat(parts, ",") .. "}"
        end
    else
        return encode_string(tostring(v))
    end
end

function M.encode(val)
    return encode_val(val, 0)
end

-- Simple recursive-descent JSON decoder
local parse_value

local function skip_ws(str, idx)
    local _, next_i = str:find("^[ \t\r\n]*", idx)
    return (next_i or (idx - 1)) + 1
end

local function parse_string(str, idx)
    idx = idx + 1 -- skip opening quote
    local res = {}
    local len = #str
    while idx <= len do
        local c = str:sub(idx, idx)
        if c == "\"" then
            return table.concat(res), idx + 1
        elseif c == "\\" then
            local nxt = str:sub(idx + 1, idx + 1)
            if nxt == "\"" or nxt == "\\" or nxt == "/" then
                res[#res + 1] = nxt
                idx = idx + 2
            elseif nxt == "b" then
                res[#res + 1] = "\b"
                idx = idx + 2
            elseif nxt == "f" then
                res[#res + 1] = "\f"
                idx = idx + 2
            elseif nxt == "n" then
                res[#res + 1] = "\n"
                idx = idx + 2
            elseif nxt == "r" then
                res[#res + 1] = "\r"
                idx = idx + 2
            elseif nxt == "t" then
                res[#res + 1] = "\t"
                idx = idx + 2
            elseif nxt == "u" then
                local hex = str:sub(idx + 2, idx + 5)
                local code = tonumber(hex, 16) or 32
                if code < 128 then
                    res[#res + 1] = string.char(code)
                elseif code < 2048 then
                    res[#res + 1] = string.char(192 + math.floor(code / 64), 128 + (code % 64))
                else
                    res[#res + 1] = string.char(
                        224 + math.floor(code / 4096),
                        128 + (math.floor(code / 64) % 64),
                        128 + (code % 64)
                    )
                end
                idx = idx + 6
            else
                error("Invalid escape sequence at position " .. idx)
            end
        else
            res[#res + 1] = c
            idx = idx + 1
        end
    end
    error("Unterminated JSON string")
end

local function parse_number(str, idx)
    local s, e = str:find("^-?%d+%.?%d*[eE]?[+-]?%d*", idx)
    if not s then
        error("Invalid number at position " .. idx)
    end
    local num = tonumber(str:sub(s, e))
    if not num then
        error("Malformed number at position " .. idx)
    end
    return num, e + 1
end

local function parse_array(str, idx)
    idx = skip_ws(str, idx + 1)
    local arr = {}
    if str:sub(idx, idx) == "]" then
        return arr, idx + 1
    end
    while true do
        local val
        val, idx = parse_value(str, idx)
        arr[#arr + 1] = val
        idx = skip_ws(str, idx)
        local c = str:sub(idx, idx)
        if c == "]" then
            return arr, idx + 1
        elseif c == "," then
            idx = skip_ws(str, idx + 1)
        else
            error("Expected ',' or ']' in array at position " .. idx)
        end
    end
end

local function parse_object(str, idx)
    idx = skip_ws(str, idx + 1)
    local obj = {}
    if str:sub(idx, idx) == "}" then
        return obj, idx + 1
    end
    while true do
        if str:sub(idx, idx) ~= "\"" then
            error("Expected string key in object at position " .. idx)
        end
        local key, val
        key, idx = parse_string(str, idx)
        idx = skip_ws(str, idx)
        if str:sub(idx, idx) ~= ":" then
            error("Expected ':' after key at position " .. idx)
        end
        idx = skip_ws(str, idx + 1)
        val, idx = parse_value(str, idx)
        obj[key] = val
        idx = skip_ws(str, idx)
        local c = str:sub(idx, idx)
        if c == "}" then
            return obj, idx + 1
        elseif c == "," then
            idx = skip_ws(str, idx + 1)
        else
            error("Expected ',' or '}' in object at position " .. idx)
        end
    end
end

parse_value = function(str, idx)
    idx = skip_ws(str, idx)
    local c = str:sub(idx, idx)
    if c == "\"" then
        return parse_string(str, idx)
    elseif c == "{" then
        return parse_object(str, idx)
    elseif c == "[" then
        return parse_array(str, idx)
    elseif c == "t" and str:sub(idx, idx + 3) == "true" then
        return true, idx + 4
    elseif c == "f" and str:sub(idx, idx + 4) == "false" then
        return false, idx + 5
    elseif c == "n" and str:sub(idx, idx + 3) == "null" then
        return nil, idx + 4
    elseif c == "-" or (c >= "0" and c <= "9") then
        return parse_number(str, idx)
    else
        error("Unexpected token '" .. c .. "' at position " .. idx)
    end
end

function M.decode(str)
    if type(str) ~= "string" then
        error("JSON input must be a string")
    end
    local val, _ = parse_value(str, 1)
    return val
end

_G.AgentBridgeJSON = M
return M
