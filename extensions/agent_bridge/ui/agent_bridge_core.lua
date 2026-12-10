-- agent_bridge_core.lua
-- Main RPC dispatcher, X4 v9.00 state queries, Lua/MD cue bridge, and
-- frame-tick loop for the X4 Executive Assistant bridge mod.

local ffi = require("ffi")
local C = ffi.C

local JSON = _G.AgentBridgeJSON
local Sock = _G.AgentBridgeSocket

local BRIDGE_VERSION = "2.1.0-pack12"
local pending_reload = false
local reload_delay_frames = 0
local last_cue_result = nil

-- Safe FFI declarations (wrapped individually to avoid collisions with X4/other mods)
local x4_cdefs = {
    [[typedef uint64_t UniverseID;]],
    [[UniverseID GetPlayerID(void);]],
    [[UniverseID GetPlayerOccupiedShipID(void);]],
    [[UniverseID GetPlayerObjectID(void);]],
    [[UniverseID GetContextByClass(UniverseID componentid, const char* classname, bool includeself);]],
    [[bool IsGamePaused(void);]],
    [[bool IsPlayerInCombat(void);]],
    [[void SetGuidance(UniverseID componentid, UIPosRot offset);]],
    [[void EndGuidance(void);]],
    [[bool ToggleAutoPilot(bool checkonly);]],
    [[uint32_t GetNumAllFactionShips(const char* factionid);]],
    [[uint32_t GetAllFactionShips(UniverseID* result, uint32_t resultlen, const char* factionid);]],
    [[uint32_t GetNumAllFactionStations(const char* factionid);]],
    [[uint32_t GetAllFactionStations(UniverseID* result, uint32_t resultlen, const char* factionid);]],
    [[bool RemoveAllOrders(UniverseID controllableid);]],
    [[const char* GetComponentName(UniverseID componentid);]],
    [[const char* GetObjectIDCode(UniverseID objectid);]],
    [[const char* GetComponentClass(UniverseID componentid);]],
    [[uint32_t GetNumAllSectors(void);]],
}

for _, def in ipairs(x4_cdefs) do
    pcall(ffi.cdef, def)
end

local function log_msg(msg)
    if type(DebugError) == "function" then
        DebugError("[AgentBridge] " .. tostring(msg))
    end
end

local function safe_call(fn, ...)
    if type(fn) ~= "function" then
        return false, "function_unavailable"
    end
    return pcall(fn, ...)
end

local function id_to_str(uid)
    if uid == nil then
        return nil
    end
    local s = tostring(uid)
    -- Strip X4 LuaID "ID: " prefix and LuaJIT cdata ULL/LL suffix
    s = s:gsub("^ID:%s*", ""):gsub("ULL$", ""):gsub("LL$", "")
    if s == "0" or s == "" then
        return nil
    end
    return s
end

local function clean_text(s)
    if type(s) ~= "string" then
        return s
    end
    -- Strip X4 color escape sequences (\027#RRGGBBAA# and \027X)
    return (s:gsub("\027#%x+#", ""):gsub("\027X", ""))
end

local function uid_to_lua_id(uid)
    local s = id_to_str(uid)
    if not s then
        return nil
    end
    if type(ConvertStringToLuaID) == "function" then
        local ok, lid = pcall(ConvertStringToLuaID, s)
        if ok and lid ~= nil then
            return lid
        end
    end
    return tonumber(s)
end

local function str_to_id(s)
    if s == nil then
        return nil
    end
    local cleaned = tostring(s):gsub("^ID:%s*", ""):gsub("ULL$", ""):gsub("LL$", "")
    if not cleaned:match("^%d+$") then
        return nil
    end
    if type(ConvertStringTo64Bit) == "function" then
        local ok_c, cid = pcall(ConvertStringTo64Bit, cleaned)
        if ok_c and cid ~= nil and cid ~= 0 then
            return cid
        end
    end
    local ok, val = pcall(function()
        return ffi.cast("UniverseID", tonumber(cleaned) or 0)
    end)
    if ok and val ~= 0 then
        return val
    end
    return nil
end

local function get_comp(uid, ...)
    local lid = uid_to_lua_id(uid)
    if lid == nil then
        return nil
    end
    local ok, r1, r2, r3, r4, r5, r6 = safe_call(GetComponentData, lid, ...)
    if not ok then
        return nil
    end
    return r1, r2, r3, r4, r5, r6
end

local function c_str(fn, uid)
    if uid == nil or uid == 0 then
        return nil
    end
    local ok, ptr = pcall(fn, uid)
    if ok and ptr ~= nil then
        local ok_s, str = pcall(ffi.string, ptr)
        if ok_s then
            return clean_text(str)
        end
    end
    return nil
end

local function get_game_time()
    local ok, t = safe_call(GetCurTime)
    if ok and type(t) == "number" then
        return t
    end
    local ok2, rt = safe_call(GetCurRealTime)
    if ok2 and type(rt) == "number" then
        return rt
    end
    return 0
end

local function get_player_credits()
    local ok, money = safe_call(GetPlayerMoney)
    if ok and type(money) == "number" then
        return money
    end
    return nil
end

local function get_player_ship_id()
    local ok, uid = pcall(function() return C.GetPlayerOccupiedShipID() end)
    if ok and uid ~= nil and uid ~= 0 then
        return uid
    end
    local ok2, uid2 = pcall(function() return C.GetPlayerObjectID() end)
    if ok2 and uid2 ~= nil and uid2 ~= 0 then
        return uid2
    end
    return nil
end

local function get_sector_of(uid)
    if not uid or uid == 0 then
        return nil, nil
    end
    local ok, sec_id = pcall(function()
        return C.GetContextByClass(uid, "sector", true)
    end)
    if ok and sec_id ~= nil and sec_id ~= 0 then
        local name = get_comp(sec_id, "name") or c_str(C.GetComponentName, sec_id)
        return sec_id, clean_text(name)
    end
    return nil, nil
end

local function is_autopilot_active()
    if type(GetAutoPilotTarget) == "function" then
        local ok, tgt = pcall(GetAutoPilotTarget)
        if ok and tgt ~= nil then
            return true, tgt
        end
    end
    return false, nil
end

local function list_sector_gates(sec_uid)
    local gates = {}
    local sec_lid = uid_to_lua_id(sec_uid)
    if not sec_lid or type(GetGates) ~= "function" then
        return gates
    end
    local ok_g, g_list = pcall(GetGates, sec_lid)
    if not ok_g or type(g_list) ~= "table" then
        return gates
    end
    for i = 1, math.min(#g_list, 20) do
        local g_lid = g_list[i]
        local ok_d, gname, gdest = safe_call(GetComponentData, g_lid, "name", "destination")
        if ok_d then
            local dest_uid = str_to_id(gdest)
            local dest_sec_uid, dest_sec_name = get_sector_of(dest_uid)
            gates[#gates + 1] = {
                gate_id = id_to_str(g_lid),
                name = clean_text(gname),
                destination_gate_id = id_to_str(gdest),
                destination_sector_id = id_to_str(dest_sec_uid),
                destination_sector = dest_sec_name,
            }
        end
    end
    return gates
end

local function find_sector_by_name(query)
    if type(query) ~= "string" or query == "" then
        return nil, nil
    end
    local needle = string.lower(query)
    -- 1. Check direct neighbor sectors via current sector gates first
    local ship_uid = get_player_ship_id()
    local cur_sec_uid = select(1, get_sector_of(ship_uid))
    if cur_sec_uid then
        local gates = list_sector_gates(cur_sec_uid)
        for _, g in ipairs(gates) do
            if g.destination_sector and string.find(string.lower(g.destination_sector), needle, 1, true) then
                -- Return the destination sector (or gate) UniverseID
                local sec_u = str_to_id(g.destination_sector_id) or str_to_id(g.gate_id)
                if sec_u then
                    return sec_u, g.destination_sector
                end
            end
        end
    end
    -- 2. Search all known clusters/sectors in the galaxy
    if type(GetClusters) == "function" and type(GetSectors) == "function" then
        local ok_c, clusters = pcall(GetClusters, true)
        if ok_c and type(clusters) == "table" then
            for _, cl in ipairs(clusters) do
                local ok_s, sectors = pcall(GetSectors, cl)
                if ok_s and type(sectors) == "table" then
                    for _, sec_lid in ipairs(sectors) do
                        local ok_n, sname = safe_call(GetComponentData, sec_lid, "name")
                        if ok_n and type(sname) == "string" then
                            local clean_name = clean_text(sname)
                            if string.find(string.lower(clean_name), needle, 1, true) then
                                local sec_u = str_to_id(sec_lid)
                                if sec_u then
                                    return sec_u, clean_name
                                end
                            end
                        end
                    end
                end
            end
        end
    end
    return nil, nil
end
local function get_player_ships_raw()
    local ok_n, count = pcall(function() return tonumber(C.GetNumAllFactionShips("player")) end)
    if not ok_n or not count or count <= 0 then
        return {}
    end
    local buf = ffi.new("UniverseID[?]", count)
    local ok_g, filled = pcall(function() return tonumber(C.GetAllFactionShips(buf, count, "player")) end)
    if not ok_g or not filled then
        return {}
    end
    local ships = {}
    for i = 0, filled - 1 do
        ships[#ships + 1] = buf[i]
    end
    return ships
end

local function get_player_stations_raw()
    local ok_n, count = pcall(function() return tonumber(C.GetNumAllFactionStations("player")) end)
    if not ok_n or not count or count <= 0 then
        return {}
    end
    local buf = ffi.new("UniverseID[?]", count)
    local ok_g, filled = pcall(function() return tonumber(C.GetAllFactionStations(buf, count, "player")) end)
    if not ok_g or not filled then
        return {}
    end
    local stations = {}
    for i = 0, filled - 1 do
        stations[#stations + 1] = buf[i]
    end
    return stations
end

local function find_player_station_by_name(query)
    if type(query) ~= "string" or query == "" then
        return nil
    end
    local needle = string.lower(query)
    for _, uid in ipairs(get_player_stations_raw()) do
        local nm = clean_text(get_comp(uid, "name") or c_str(C.GetComponentName, uid) or "")
        local ic = c_str(C.GetObjectIDCode, uid) or ""
        if string.find(string.lower(nm .. " " .. ic), needle, 1, true) then
            return uid
        end
    end
    return nil
end

local function find_player_commander_by_name(query)
    if type(query) ~= "string" or query == "" then
        return nil
    end
    local st = find_player_station_by_name(query)
    if st then
        return st
    end
    local needle = string.lower(query)
    for _, uid in ipairs(get_player_ships_raw()) do
        local nm = clean_text(c_str(C.GetComponentName, uid) or "")
        local ic = c_str(C.GetObjectIDCode, uid) or ""
        if string.find(string.lower(nm .. " " .. ic), needle, 1, true) then
            return uid
        end
    end
    return nil
end

local function get_commander_and_role(uid)
    local lid = uid_to_lua_id(uid)
    if not lid then
        return nil, nil, nil
    end
    local cmd_lid, assignment = get_comp(uid, "commander", "assignment")
    if cmd_lid == nil and type(GetCommander) == "function" then
        local ok_c, c_res = pcall(GetCommander, lid)
        if ok_c and c_res ~= nil then
            cmd_lid = c_res
        end
    end
    local cmd_id = id_to_str(cmd_lid)
    local cmd_name = nil
    if cmd_lid ~= nil then
        local ok_n, nm = safe_call(GetComponentData, cmd_lid, "name")
        if ok_n and type(nm) == "string" and nm ~= "" then
            cmd_name = clean_text(nm)
        end
    end
    local role = (type(assignment) == "string" and assignment ~= "") and string.lower(assignment) or nil
    return cmd_id, cmd_name, role
end

local function get_subordinates_summary(uid)
    local lid = uid_to_lua_id(uid)
    local subs = {}
    local counts = {
        total = 0,
        trade = 0,
        mining = 0,
        defence = 0,
        attack = 0,
        intercept = 0,
        bombard = 0,
        supply = 0,
        other = 0,
    }
    if not lid or type(GetSubordinates) ~= "function" then
        return subs, counts
    end
    local ok_s, sub_list = pcall(GetSubordinates, lid)
    if not ok_s or type(sub_list) ~= "table" then
        return subs, counts
    end
    for i = 1, #sub_list do
        local sub_lid = sub_list[i]
        local sub_uid = str_to_id(sub_lid)
        local ok_d, sname, sidcode, sassign = safe_call(GetComponentData, sub_lid, "name", "idcode", "assignment")
        local role = (ok_d and type(sassign) == "string" and sassign ~= "") and string.lower(sassign) or "other"
        counts.total = counts.total + 1
        if role == "trade" or role == "tradeforbuildstorage" then
            counts.trade = counts.trade + 1
        elseif role == "mining" or role == "mine" then
            counts.mining = counts.mining + 1
        elseif role == "defence" or role == "defend" then
            counts.defence = counts.defence + 1
        elseif role == "attack" then
            counts.attack = counts.attack + 1
        elseif role == "intercept" then
            counts.intercept = counts.intercept + 1
        elseif role == "bombard" then
            counts.bombard = counts.bombard + 1
        elseif role == "supply" then
            counts.supply = counts.supply + 1
        else
            counts.other = counts.other + 1
        end
        if #subs < 60 then
            subs[#subs + 1] = {
                ship_id = id_to_str(sub_lid),
                idcode = ok_d and sidcode or (sub_uid and c_str(C.GetObjectIDCode, sub_uid) or nil),
                name = clean_text(ok_d and sname or (sub_uid and c_str(C.GetComponentName, sub_uid) or "")),
                class = sub_uid and c_str(C.GetComponentClass, sub_uid) or nil,
                assignment = role,
            }
        end
    end
    return subs, counts
end

local function get_orders_summary(uid)
    local lid = uid_to_lua_id(uid)
    local current_order = nil
    local default_order = nil
    local order_count = 0

    if lid and type(GetOrders) == "function" then
        local ok_o, orders = pcall(GetOrders, lid)
        if ok_o and type(orders) == "table" then
            order_count = #orders
            if order_count > 0 and type(orders[1]) == "table" then
                current_order = orders[1].id or orders[1].name or orders[1].orderdef
            end
        end
    end
    if lid and type(GetDefaultOrder) == "function" then
        local ok_d, dord = pcall(GetDefaultOrder, lid)
        if ok_d and type(dord) == "table" then
            default_order = dord.id or dord.name or dord.orderdef
        elseif ok_d and type(dord) == "string" and dord ~= "" then
            default_order = dord
        end
    end
    return current_order, default_order, order_count
end

local function is_ship_idle(cmd_id, current_order, default_order, order_count)
    if cmd_id ~= nil then
        return false
    end
    if order_count and order_count > 0 then
        local lo = type(current_order) == "string" and string.lower(current_order) or ""
        if lo ~= "" and lo ~= "wait" and lo ~= "holdposition" and lo ~= "waitforrequest" then
            return false
        end
    end
    local ld = type(default_order) == "string" and string.lower(default_order) or ""
    if ld == "" or ld == "wait" or ld == "holdposition" or ld == "hold" then
        return true
    end
    return false
end

local function infer_ship_role_hint(name, macro)
    local hay = string.lower((name or "") .. " " .. (macro or ""))
    if hay:find("miner", 1, true) or hay:find("mineral", 1, true) or hay:find("gas", 1, true)
        or hay:find("drill", 1, true) or hay:find("manorina", 1, true) or hay:find("plutus", 1, true)
        or hay:find("crane", 1, true) or hay:find("magnetar", 1, true) or hay:find("chthonios", 1, true)
        or hay:find("wyvern", 1, true) or hay:find("alligator", 1, true) or hay:find("bologna", 1, true)
    then
        return "miner"
    end
    if hay:find("trans", 1, true) or hay:find("trade", 1, true) or hay:find("freight", 1, true)
        or hay:find("mercury", 1, true) or hay:find("demeter", 1, true) or hay:find("vulture", 1, true)
        or hay:find("ides", 1, true) or hay:find("shuyaku", 1, true) or hay:find("sonra", 1, true)
        or hay:find("heron", 1, true) or hay:find("helios", 1, true) or hay:find("boa", 1, true)
        or hay:find("barbarossa", 1, true) or hay:find("baldric", 1, true) or hay:find("okinawa", 1, true)
    then
        return "trader"
    end
    return "combat_or_utility"
end

local function describe_ship(uid)
    local name, idcode, hull, shield, macro =
        get_comp(uid, "name", "idcode", "hullpercent", "shieldpercent", "macro")
    name = clean_text(name) or c_str(C.GetComponentName, uid)
    idcode = idcode or c_str(C.GetObjectIDCode, uid)
    local class_name = c_str(C.GetComponentClass, uid)
    local _, sector_name = get_sector_of(uid)
    local pilot_lid, owner, cargo_cap = get_comp(uid, "assignedpilot", "owner", "cargocapacity")
    local pilot_name = nil
    if pilot_lid ~= nil then
        local ok_p, pn = safe_call(GetComponentData, pilot_lid, "name")
        if ok_p and type(pn) == "string" then
            pilot_name = clean_text(pn)
        end
    end
    local cmd_id, cmd_name, assignment = get_commander_and_role(uid)
    local _, sub_counts = get_subordinates_summary(uid)
    local cur_ord, def_ord, ord_cnt = get_orders_summary(uid)
    return {
        ship_id = id_to_str(uid),
        idcode = idcode,
        name = name,
        class = class_name,
        role_hint = infer_ship_role_hint(name, macro),
        macro = macro,
        owner = owner,
        sector = sector_name,
        hull_pct = hull,
        shield_pct = shield,
        pilot = pilot_name,
        cargo_capacity = cargo_cap,
        commander_id = cmd_id,
        commander_name = cmd_name,
        assignment = assignment,
        subordinate_count = sub_counts.total,
        current_order = cur_ord,
        default_order = def_ord,
        order_count = ord_cnt,
        is_idle = is_ship_idle(cmd_id, cur_ord, def_ord, ord_cnt),
    }
end

local RAW_MINABLE_WARES = {
    ore = true, silicon = true, ice = true, nividium = true,
    helium = true, methane = true, hydrogen = true, rawscrap = true,
}

local function inspect_station_wares(uid)
    local lid = uid_to_lua_id(uid)
    local wares = {}
    local starved_resources = {}
    local full_outputs = {}
    local needs_miners = false
    local has_outputs = false
    if not lid then
        return wares, starved_resources, full_outputs, needs_miners, has_outputs
    end

    local res_set, prod_set, trade_set = {}, {}, {}
    local ok_r, res_list, prod_list, trade_list = safe_call(GetComponentData, lid, "resources", "products", "tradewares")
    if ok_r then
        if type(res_list) == "table" then
            for _, w in ipairs(res_list) do res_set[tostring(w)] = true end
        end
        if type(prod_list) == "table" then
            for _, w in ipairs(prod_list) do prod_set[tostring(w)] = true end
        end
        if type(trade_list) == "table" then
            for _, w in ipairs(trade_list) do trade_set[tostring(w)] = true end
        end
    end

    local amounts = {}
    local capacities = {}
    if type(GetStorageData) == "function" then
        local ok_sd, sd = pcall(GetStorageData, lid)
        if ok_sd and type(sd) == "table" then
            -- X4 GetStorageData returns { estimated = ..., [i] = { name=..., capacity=..., stored=..., resources={...} } }
            -- or a flat ware-keyed table depending on UI build; handle both safely.
            for _, item in pairs(sd) do
                if type(item) == "table" then
                    if type(item.ware) == "string" then
                        amounts[item.ware] = tonumber(item.amount or item.stored) or 0
                        capacities[item.ware] = tonumber(item.capacity or item.maxamount) or 0
                    elseif type(item.resources) == "table" then
                        for _, r in ipairs(item.resources) do
                            if type(r) == "table" and type(r.ware) == "string" then
                                amounts[r.ware] = tonumber(r.amount or r.stored) or 0
                                capacities[r.ware] = tonumber(r.capacity or r.maxamount) or 0
                            end
                        end
                    end
                end
            end
        end
    end

    if type(GetCargo) == "function" then
        local ok_cg, cg = pcall(GetCargo, lid)
        if ok_cg and type(cg) == "table" then
            for w, amt in pairs(cg) do
                if type(w) == "string" and type(amt) == "number" then
                    amounts[w] = amounts[w] or amt
                end
            end
        end
    end

    local all_wares = {}
    for w in pairs(res_set) do all_wares[w] = true end
    for w in pairs(prod_set) do all_wares[w] = true end
    for w in pairs(trade_set) do all_wares[w] = true end
    for w in pairs(amounts) do all_wares[w] = true end

    for w in pairs(all_wares) do
        local is_res = res_set[w] == true
        local is_prod = prod_set[w] == true
        local role = "trade"
        if is_res and is_prod then
            role = "intermediate"
        elseif is_res then
            role = "resource"
        elseif is_prod then
            role = "product"
        end
        if is_res and RAW_MINABLE_WARES[string.lower(w)] then
            needs_miners = true
        end
        if is_prod then
            has_outputs = true
        end

        local amt = amounts[w] or 0
        local cap = capacities[w] or 0
        local fill_pct = (cap > 0) and math.floor((amt / cap) * 100 + 0.5) or nil

        if is_res and not is_prod and ((fill_pct ~= nil and fill_pct < 15) or (cap == 0 and amt == 0)) then
            starved_resources[#starved_resources + 1] = { ware = w, amount = amt, capacity = cap, fill_pct = fill_pct }
        end
        if is_prod and not is_res and fill_pct ~= nil and fill_pct >= 90 then
            full_outputs[#full_outputs + 1] = { ware = w, amount = amt, capacity = cap, fill_pct = fill_pct }
        end

        wares[#wares + 1] = {
            ware = w,
            role = role,
            amount = amt,
            capacity = cap,
            fill_pct = fill_pct,
        }
    end
    return wares, starved_resources, full_outputs, needs_miners, has_outputs
end

local function describe_station(uid, detailed)
    local name, idcode, owner, hull, money =
        get_comp(uid, "name", "idcode", "owner", "hullpercent", "money")
    name = clean_text(name) or c_str(C.GetComponentName, uid)
    idcode = idcode or c_str(C.GetObjectIDCode, uid)
    local _, sector_name = get_sector_of(uid)
    local mgr_lid, wf, wf_opt = get_comp(uid, "tradenpc", "workforce", "optimalworkforce")
    local mgr_name = nil
    if mgr_lid ~= nil then
        local ok_m, mn = safe_call(GetComponentData, mgr_lid, "name")
        if ok_m and type(mn) == "string" and mn ~= "" then
            mgr_name = clean_text(mn)
        end
    end

    local subs, sub_counts = get_subordinates_summary(uid)
    local wares, starved, full_out, needs_miners, has_outputs = inspect_station_wares(uid)

    local bottlenecks = {}
    for _, sr in ipairs(starved) do
        local pct_s = sr.fill_pct ~= nil and (tostring(sr.fill_pct) .. "%") or "empty"
        bottlenecks[#bottlenecks + 1] = "starved_input:" .. sr.ware .. " (" .. pct_s .. ")"
    end
    for _, fo in ipairs(full_out) do
        bottlenecks[#bottlenecks + 1] = "full_output:" .. fo.ware .. " (" .. tostring(fo.fill_pct) .. "%)"
    end
    if needs_miners and sub_counts.mining == 0 then
        bottlenecks[#bottlenecks + 1] = "no_assigned_miners"
    end
    if has_outputs and sub_counts.trade == 0 then
        bottlenecks[#bottlenecks + 1] = "no_assigned_traders"
    end
    if type(money) == "number" and money < 100000 and #wares > 0 then
        bottlenecks[#bottlenecks + 1] = "low_operating_budget"
    end

    local info = {
        station_id = id_to_str(uid),
        idcode = idcode,
        name = name,
        owner = owner,
        sector = sector_name,
        hull_pct = hull,
        credits = money,
        manager = mgr_name,
        workforce = wf,
        optimal_workforce = wf_opt,
        subordinate_counts = sub_counts,
        ware_count = #wares,
        starved_resources = starved,
        full_outputs = full_out,
        bottlenecks = bottlenecks,
    }
    if detailed then
        info.wares = wares
        info.subordinates = subs
    end
    return info
end

local function sanitize_logbook(entries)
    if type(entries) ~= "table" then
        return {}
    end
    local out = {}
    for i = 1, #entries do
        local e = entries[i]
        if type(e) == "table" then
            out[#out + 1] = {
                time = e.time,
                category = e.category,
                title = clean_text(e.title),
                text = clean_text(e.text),
                entityname = clean_text(e.entityname),
                factionname = clean_text(e.factionname),
                money = e.money,
            }
        end
    end
    return out
end

-- Registered MD cues advertised to `run_cue(cue="__list__")`
local REGISTERED_CUES = {
    {
        name = "ping_md",
        params = {},
        description = "Verify Lua -> MD -> Lua round-trip event bridge.",
    },
    {
        name = "alert_test",
        params = { message = "string (optional)" },
        description = "Emit a test proactive alert event to subscribed voice daemons.",
    },
    {
        name = "notify_status",
        params = { text = "string" },
        description = "Display a Mission Director HUD notification.",
    },
}

-- ===========================================================================
-- RPC Operation Handlers
-- ===========================================================================
local handlers = {}

function handlers.ping(_params)
    local paused = false
    local ok_p, p = pcall(function() return C.IsGamePaused() end)
    if ok_p then
        paused = p == true
    end
    return true, {
        version = BRIDGE_VERSION,
        transport = Sock.transport,
        game_time = get_game_time(),
        paused = paused,
        clients = #Sock.clients,
    }
end

function handlers.subscribe_events(params, client)
    local enabled = true
    if type(params) == "table" and params.enabled ~= nil then
        enabled = params.enabled == true
    end
    client.subscribed = enabled
    return true, { subscribed = client.subscribed }
end

function handlers.snapshot(params)
    local detail = (type(params) == "table" and params.detail) or "standard"
    local ship_uid = get_player_ship_id()
    local sec_uid, sec_name = get_sector_of(ship_uid)

    local in_combat = false
    local ok_c, cval = pcall(function() return C.IsPlayerInCombat() end)
    if ok_c then
        in_combat = cval == true
    end

    local paused = false
    local ok_p, pval = pcall(function() return C.IsGamePaused() end)
    if ok_p then
        paused = pval == true
    end

    local autopilot, ap_target = is_autopilot_active()
    local ap_target_name = nil
    if ap_target ~= nil then
        local ok_tn, tn = safe_call(GetComponentData, ap_target, "name")
        if ok_tn and type(tn) == "string" then
            ap_target_name = clean_text(tn)
        end
    end

    local snap = {
        detail = detail,
        game_time = get_game_time(),
        paused = paused,
        in_combat = in_combat,
        autopilot = autopilot,
        autopilot_target = ap_target_name,
        credits = get_player_credits(),
        sector_id = id_to_str(sec_uid),
        sector = sec_name,
        player_ship = ship_uid and describe_ship(ship_uid) or nil,
    }

    if detail == "standard" or detail == "full" then
        local ships = get_player_ships_raw()
        snap.fleet_count = #ships
        if detail == "full" then
            local rows = {}
            local limit = math.min(#ships, 100)
            for i = 1, limit do
                rows[#rows + 1] = describe_ship(ships[i])
            end
            snap.fleet = rows
        end

        local ok_lb, lb = safe_call(GetLogbook, 1, 5)
        if ok_lb and type(lb) == "table" then
            snap.recent_logbook = sanitize_logbook(lb)
        end
    end

    return true, snap
end

function handlers.fleet(params)
    params = type(params) == "table" and params or {}
    local sector_filter = params.sector and string.lower(tostring(params.sector)) or nil
    local name_filter = params.name_contains and string.lower(tostring(params.name_contains)) or nil
    local commander_filter = params.commander_id and tostring(params.commander_id) or nil
    local assignment_filter = params.assignment and string.lower(tostring(params.assignment)) or nil
    local class_filter = params.class_filter and string.lower(tostring(params.class_filter)) or nil
    local idle_only = params.idle_only == true
    local unassigned_only = params.unassigned_only == true
    local max_rows = tonumber(params.limit) or 100
    if max_rows < 1 then max_rows = 1 end
    if max_rows > 250 then max_rows = 250 end

    local raw = get_player_ships_raw()
    local total_fleet = #raw
    local matched = 0
    local out = {}
    for _, uid in ipairs(raw) do
        local keep = true
        if sector_filter then
            local _, sec_name = get_sector_of(uid)
            if not sec_name or not string.find(string.lower(sec_name), sector_filter, 1, true) then
                keep = false
            end
        end
        if keep and name_filter then
            local nm = c_str(C.GetComponentName, uid) or ""
            local ic = c_str(C.GetObjectIDCode, uid) or ""
            local hay = string.lower(nm .. " " .. ic)
            if not string.find(hay, name_filter, 1, true) then
                keep = false
            end
        end
        if keep and class_filter then
            local cls = string.lower(c_str(C.GetComponentClass, uid) or "")
            if not string.find(cls, class_filter, 1, true) then
                keep = false
            end
        end
        if keep and (commander_filter or assignment_filter or idle_only or unassigned_only) then
            local cmd_id, _, role = get_commander_and_role(uid)
            if commander_filter and cmd_id ~= commander_filter then
                keep = false
            end
            if keep and unassigned_only and cmd_id ~= nil then
                keep = false
            end
            if keep and assignment_filter and (not role or not string.find(role, assignment_filter, 1, true)) then
                keep = false
            end
            if keep and idle_only then
                local cur_ord, def_ord, ord_cnt = get_orders_summary(uid)
                if not is_ship_idle(cmd_id, cur_ord, def_ord, ord_cnt) then
                    keep = false
                end
            end
        end
        if keep then
            matched = matched + 1
            if #out < max_rows then
                out[#out + 1] = describe_ship(uid)
            end
        end
    end
    return true, {
        total_fleet_count = total_fleet,
        matched_count = matched,
        count = #out,
        truncated = matched > #out,
        ships = out,
    }
end

function handlers.fleet_hierarchy(params)
    params = type(params) == "table" and params or {}
    local max_groups = math.max(1, math.min(tonumber(params.limit) or 40, 100))

    local ships = get_player_ships_raw()
    local stations = get_player_stations_raw()
    local fleets = {}
    local idle_ships = {}
    local unassigned_count = 0

    for _, uid in ipairs(ships) do
        local cmd_id, _, _ = get_commander_and_role(uid)
        local subs, sub_counts = get_subordinates_summary(uid)
        if sub_counts.total > 0 and #fleets < max_groups then
            local _, sec_name = get_sector_of(uid)
            fleets[#fleets + 1] = {
                commander_type = "ship",
                commander_id = id_to_str(uid),
                idcode = c_str(C.GetObjectIDCode, uid),
                name = clean_text(get_comp(uid, "name") or c_str(C.GetComponentName, uid)),
                class = c_str(C.GetComponentClass, uid),
                sector = sec_name,
                subordinate_counts = sub_counts,
                subordinates_sample = subs,
            }
        end
        if cmd_id == nil then
            unassigned_count = unassigned_count + 1
            local cur_ord, def_ord, ord_cnt = get_orders_summary(uid)
            if is_ship_idle(cmd_id, cur_ord, def_ord, ord_cnt) and #idle_ships < 40 then
                idle_ships[#idle_ships + 1] = describe_ship(uid)
            end
        end
    end

    local station_groups = {}
    for _, st_uid in ipairs(stations) do
        local subs, sub_counts = get_subordinates_summary(st_uid)
        if #station_groups < max_groups then
            local _, sec_name = get_sector_of(st_uid)
            station_groups[#station_groups + 1] = {
                commander_type = "station",
                commander_id = id_to_str(st_uid),
                idcode = c_str(C.GetObjectIDCode, st_uid),
                name = clean_text(get_comp(st_uid, "name") or c_str(C.GetComponentName, st_uid)),
                sector = sec_name,
                subordinate_counts = sub_counts,
                subordinates_sample = subs,
            }
        end
    end

    return true, {
        total_ships = #ships,
        total_stations = #stations,
        unassigned_ship_count = unassigned_count,
        idle_ship_count = #idle_ships,
        ship_fleets = fleets,
        station_fleets = station_groups,
        idle_ships = idle_ships,
    }
end

function handlers.assign_subordinate(params)
    params = type(params) == "table" and params or {}
    local ship_uid = str_to_id(params.ship_id)
    if not ship_uid then
        return false, "Invalid or missing ship_id"
    end
    local ship_lid = uid_to_lua_id(ship_uid)
    if not ship_lid then
        return false, "Could not convert ship_id to X4 component"
    end

    local role = string.lower(tostring(params.assignment or "defence"))
    local cmd_uid = nil
    local cmd_lid = nil
    local cmd_label = nil
    if role ~= "none" and role ~= "unassign" then
        if params.commander_id and tostring(params.commander_id) ~= "" then
            cmd_uid = str_to_id(params.commander_id)
        end
        if not cmd_uid and params.commander_name and tostring(params.commander_name) ~= "" then
            cmd_uid = find_player_commander_by_name(tostring(params.commander_name))
        end
        if not cmd_uid then
            return false, "Could not resolve commander_id or commander_name"
        end
        cmd_lid = uid_to_lua_id(cmd_uid)
        cmd_label = clean_text(get_comp(cmd_uid, "name") or c_str(C.GetComponentName, cmd_uid))
    end

    local ok, err = safe_call(AddUITriggeredEvent, "AgentBridge", "assign_subordinate", { ship_lid, cmd_lid, role })
    if not ok then
        return false, "assign_subordinate MD dispatch failed: " .. tostring(err)
    end
    return true, {
        ship_id = id_to_str(ship_uid),
        commander_id = cmd_uid and id_to_str(cmd_uid) or nil,
        commander_name = cmd_label,
        assignment = role,
        dispatched_to_md = true,
    }
end

function handlers.stations(params)
    params = type(params) == "table" and params or {}
    local sector_filter = params.sector and string.lower(tostring(params.sector)) or nil
    local name_filter = params.name_contains and string.lower(tostring(params.name_contains)) or nil
    local max_rows = math.max(1, math.min(tonumber(params.limit) or 50, 150))

    local raw = get_player_stations_raw()
    local total = #raw
    local matched = 0
    local out = {}
    for _, uid in ipairs(raw) do
        local keep = true
        if sector_filter then
            local _, sec_name = get_sector_of(uid)
            if not sec_name or not string.find(string.lower(sec_name), sector_filter, 1, true) then
                keep = false
            end
        end
        if keep and name_filter then
            local nm = clean_text(get_comp(uid, "name") or c_str(C.GetComponentName, uid) or "")
            local ic = c_str(C.GetObjectIDCode, uid) or ""
            if not string.find(string.lower(nm .. " " .. ic), name_filter, 1, true) then
                keep = false
            end
        end
        if keep then
            matched = matched + 1
            if #out < max_rows then
                out[#out + 1] = describe_station(uid, false)
            end
        end
    end
    return true, {
        total_stations = total,
        matched_count = matched,
        count = #out,
        truncated = matched > #out,
        stations = out,
    }
end

function handlers.station_budget(params)
    params = type(params) == "table" and params or {}
    local uid = str_to_id(params.station_id)
    if not uid and type(params.station_name) == "string" and params.station_name ~= "" then
        uid = find_player_station_by_name(params.station_name)
    end
    if not uid then
        return false, "Invalid or missing station_id / station_name"
    end
    local amount = math.floor(tonumber(params.amount) or 0)
    if amount == 0 then
        return false, "amount must be a non-zero integer (+deposit to station, -withdraw to player)"
    end
    local st_lid = uid_to_lua_id(uid)
    local ok, err = safe_call(AddUITriggeredEvent, "AgentBridge", "station_budget", { st_lid, amount })
    if not ok then
        return false, "station_budget MD dispatch failed: " .. tostring(err)
    end
    return true, {
        station_id = id_to_str(uid),
        station_name = clean_text(get_comp(uid, "name") or c_str(C.GetComponentName, uid)),
        delta_credits = amount,
        dispatched_to_md = true,
    }
end

function handlers.logistics_audit(params)
    params = type(params) == "table" and params or {}
    local max_stations = math.max(1, math.min(tonumber(params.max_stations) or 25, 80))

    local raw_stations = get_player_stations_raw()
    local raw_ships = get_player_ships_raw()

    local bottlenecked = {}
    local healthy_count = 0
    for _, uid in ipairs(raw_stations) do
        local st = describe_station(uid, false)
        if #st.bottlenecks > 0 then
            if #bottlenecked < max_stations then
                bottlenecked[#bottlenecked + 1] = st
            end
        else
            healthy_count = healthy_count + 1
        end
    end

    local idle_miners = {}
    local idle_traders = {}
    local idle_other = 0
    local unassigned_total = 0
    for _, uid in ipairs(raw_ships) do
        local cmd_id = select(1, get_commander_and_role(uid))
        if cmd_id == nil then
            unassigned_total = unassigned_total + 1
            local cur_ord, def_ord, ord_cnt = get_orders_summary(uid)
            if is_ship_idle(cmd_id, cur_ord, def_ord, ord_cnt) then
                local nm = clean_text(c_str(C.GetComponentName, uid) or "")
                local macro = get_comp(uid, "macro")
                local hint = infer_ship_role_hint(nm, macro)
                local _, sec_name = get_sector_of(uid)
                local compact = {
                    ship_id = id_to_str(uid),
                    idcode = c_str(C.GetObjectIDCode, uid),
                    name = nm,
                    class = c_str(C.GetComponentClass, uid),
                    sector = sec_name,
                }
                if hint == "miner" and #idle_miners < 25 then
                    idle_miners[#idle_miners + 1] = compact
                elseif hint == "trader" and #idle_traders < 25 then
                    idle_traders[#idle_traders + 1] = compact
                else
                    idle_other = idle_other + 1
                end
            end
        end
    end

    return true, {
        empire_totals = {
            total_stations = #raw_stations,
            healthy_stations = healthy_count,
            bottlenecked_stations = #bottlenecked,
            total_ships = #raw_ships,
            unassigned_ships = unassigned_total,
            idle_miners = #idle_miners,
            idle_traders = #idle_traders,
            idle_other = idle_other,
            player_credits = get_player_credits(),
        },
        bottlenecked_stations = bottlenecked,
        available_idle_miners = idle_miners,
        available_idle_traders = idle_traders,
    }
end

function handlers.sector_info(params)
    params = type(params) == "table" and params or {}
    local sec_uid, sec_name = nil, nil
    if type(params.sector) == "string" and params.sector ~= "" then
        sec_uid, sec_name = find_sector_by_name(params.sector)
        if not sec_uid then
            return false, "Sector not found: " .. tostring(params.sector)
        end
    else
        local ship_uid = get_player_ship_id()
        sec_uid, sec_name = get_sector_of(ship_uid)
    end
    local owner, sunlight = get_comp(sec_uid, "owner", "sunlight")

    -- Enumerate stations and gates inside this sector via GetContainedObjectsByOwner / GetChildren
    local stations = {}
    local gates = {}
    local sec_lid = uid_to_lua_id(sec_uid)
    if sec_lid and type(GetContainedStations) == "function" then
        local ok_st, st_list = pcall(GetContainedStations, sec_lid, true)
        if ok_st and type(st_list) == "table" then
            for i = 1, math.min(#st_list, 40) do
                local st_lid = st_list[i]
                local st_name, st_idcode, st_owner, st_hull =
                    safe_call(GetComponentData, st_lid, "name", "idcode", "owner", "hullpercent")
                -- Note: safe_call returns (ok, r1, r2, ...)
                if st_name then
                    local ok_d, n, ic, ow, hu = safe_call(GetComponentData, st_lid, "name", "idcode", "owner", "hullpercent")
                    if ok_d then
                        stations[#stations + 1] = {
                            station_id = tostring(st_lid),
                            name = clean_text(n),
                            idcode = ic,
                            owner = ow,
                            hull_pct = hu,
                        }
                    end
                end
            end
        end
    end
    local gates = list_sector_gates(sec_uid)

    return true, {
        requested_sector = params.sector,
        sector_id = id_to_str(sec_uid),
        sector = sec_name,
        owner = owner,
        sunlight = sunlight,
        station_count = #stations,
        stations = stations,
        gate_count = #gates,
        gates = gates,
    }
end

function handlers.station_info(params)
    params = type(params) == "table" and params or {}
    local uid = str_to_id(params.station_id)
    if not uid and type(params.station_name) == "string" and params.station_name ~= "" then
        uid = find_player_station_by_name(params.station_name)
    end
    if not uid then
        return false, "Invalid or missing station_id / station_name"
    end
    return true, describe_station(uid, true)
end

function handlers.economy(params)
    params = type(params) == "table" and params or {}
    local ware_query = string.lower(tostring(params.ware or "")):gsub("%s+", "")
    local scope = tostring(params.scope or "current_sector")
    local max_offers = math.max(1, math.min(tonumber(params.limit) or 20, 50))

    -- Collect sector LuaIDs to inspect
    local sector_lids = {}
    if scope == "current_sector" or scope == "" then
        local ship_uid = get_player_ship_id()
        local cur_sec_uid = select(1, get_sector_of(ship_uid))
        local lid = uid_to_lua_id(cur_sec_uid)
        if lid then sector_lids[#sector_lids + 1] = lid end
    elseif scope == "galaxy" or scope == "all" then
        if type(GetClusters) == "function" and type(GetSectors) == "function" then
            local ok_c, clusters = pcall(GetClusters, true)
            if ok_c and type(clusters) == "table" then
                for _, cl in ipairs(clusters) do
                    local ok_s, secs = pcall(GetSectors, cl)
                    if ok_s and type(secs) == "table" then
                        for _, sec_lid in ipairs(secs) do
                            sector_lids[#sector_lids + 1] = sec_lid
                            if #sector_lids >= 40 then break end
                        end
                    end
                    if #sector_lids >= 40 then break end
                end
            end
        end
    else
        local found_uid = select(1, find_sector_by_name(scope))
        local lid = uid_to_lua_id(found_uid)
        if lid then sector_lids[#sector_lids + 1] = lid end
    end

    local buy_offers = {}
    local sell_offers = {}
    local scanned_stations = 0

    for _, sec_lid in ipairs(sector_lids) do
        local ok_sn, sec_name = safe_call(GetComponentData, sec_lid, "name")
        sec_name = ok_sn and clean_text(sec_name) or "Unknown"
        if type(GetContainedStations) == "function" then
            local ok_st, st_list = pcall(GetContainedStations, sec_lid, true)
            if ok_st and type(st_list) == "table" then
                for i = 1, math.min(#st_list, 30) do
                    local st_lid = st_list[i]
                    scanned_stations = scanned_stations + 1
                    local ok_d, st_name, st_owner = safe_call(GetComponentData, st_lid, "name", "owner")
                    st_name = ok_d and clean_text(st_name) or tostring(st_lid)
                    if type(GetTradeList) == "function" then
                        local ok_tl, offers = pcall(GetTradeList, st_lid)
                        if ok_tl and type(offers) == "table" then
                            for _, of in ipairs(offers) do
                                if type(of) == "table" then
                                    local ow = string.lower(tostring(of.ware or of.id or "")):gsub("%s+", "")
                                    local on = string.lower(tostring(of.name or "")):gsub("%s+", "")
                                    if ware_query == "" or ow == ware_query or string.find(ow, ware_query, 1, true) or string.find(on, ware_query, 1, true) then
                                        local row = {
                                            station_id = id_to_str(st_lid),
                                            station = st_name,
                                            owner = st_owner,
                                            sector = sec_name,
                                            ware = of.ware or of.id,
                                            amount = of.amount,
                                            price = of.price,
                                            relative_price = of.relprice,
                                        }
                                        if of.isbuyoffer or of.buyoffer then
                                            buy_offers[#buy_offers + 1] = row
                                        else
                                            sell_offers[#sell_offers + 1] = row
                                        end
                                    end
                                end
                            end
                        end
                    end
                end
            end
        end
    end

    -- Sort: best places to SELL to (highest buy price first), best places to BUY from (lowest sell price first)
    table.sort(buy_offers, function(a, b) return (tonumber(a.price) or 0) > (tonumber(b.price) or 0) end)
    table.sort(sell_offers, function(a, b) return (tonumber(a.price) or 1e12) < (tonumber(b.price) or 1e12) end)
    while #buy_offers > max_offers do table.remove(buy_offers) end
    while #sell_offers > max_offers do table.remove(sell_offers) end

    return true, {
        ware = params.ware,
        scope = scope,
        scanned_sectors = #sector_lids,
        scanned_stations = scanned_stations,
        best_buyers = buy_offers,
        best_sellers = sell_offers,
    }
end

function handlers.logbook(params)
    params = type(params) == "table" and params or {}
    local last_n = math.max(1, math.min(tonumber(params.last_n) or 20, 100))
    local ok, entries = safe_call(GetLogbook, 1, last_n, params.category)
    if not ok then
        return false, "GetLogbook unavailable in current UI context: " .. tostring(entries)
    end
    local cleaned = sanitize_logbook(entries)
    return true, { count = #cleaned, entries = cleaned }
end

function handlers.missions(_params)
    local ok, num = safe_call(GetNumMissions)
    if not ok then
        return false, "GetNumMissions unavailable: " .. tostring(num)
    end

    local active_mission_id = nil
    if type(GetActiveMissionID) == "function" then
        local ok_am, am_id = pcall(GetActiveMissionID)
        if ok_am and am_id ~= nil then
            active_mission_id = id_to_str(am_id)
        end
    end

    local list = {}
    local active_mission = nil
    local count = tonumber(num) or 0
    for i = 1, math.min(count, 50) do
        local ok_m, mid, name, desc, diff, mtype, faction, reward, rewardtext, objective, objectivetext, timeout, active =
            safe_call(GetMissionDetails, i)
        if ok_m then
            local mid_str = id_to_str(mid)
            local is_active = (active == true) or (active_mission_id ~= nil and active_mission_id == mid_str)

            local obj_step_text = nil
            local obj_target_id = nil
            local obj_target_name = nil
            local obj_target_sector = nil
            if mid ~= nil and type(GetMissionObjectiveStep3) == "function" then
                local ok_o, o1, o2, o3, o4 = safe_call(GetMissionObjectiveStep3, mid)
                if ok_o then
                    if type(o1) == "string" and o1 ~= "" then
                        obj_step_text = clean_text(o1)
                    elseif type(o2) == "string" and o2 ~= "" then
                        obj_step_text = clean_text(o2)
                    end
                    for _, cand in ipairs({ o2, o3, o4 }) do
                        if cand ~= nil and type(cand) ~= "string" and type(cand) ~= "boolean" then
                            local t_uid = str_to_id(cand)
                            if t_uid then
                                obj_target_id = id_to_str(t_uid)
                                local tn = get_comp(t_uid, "name") or c_str(C.GetComponentName, t_uid)
                                if type(tn) == "string" and tn ~= "" then
                                    obj_target_name = clean_text(tn)
                                end
                                local _, tsec = get_sector_of(t_uid)
                                obj_target_sector = tsec
                                break
                            end
                        end
                    end
                end
            end

            local entry = {
                id = mid_str,
                name = clean_text(name),
                description = clean_text(desc),
                difficulty = diff,
                type = mtype,
                faction = faction,
                reward = reward,
                reward_text = type(rewardtext) == "string" and clean_text(rewardtext) or nil,
                objective = type(objective) == "string" and clean_text(objective) or objective,
                objective_text = (type(objectivetext) == "string" and objectivetext ~= "" and clean_text(objectivetext)) or obj_step_text,
                timeout = type(timeout) == "number" and timeout or nil,
                active = is_active,
                target_id = obj_target_id,
                target_name = obj_target_name,
                target_sector = obj_target_sector,
            }
            list[#list + 1] = entry
            if is_active and active_mission == nil then
                active_mission = entry
            end
        end
    end
    return true, {
        count = #list,
        active_mission_id = active_mission_id or (active_mission and active_mission.id) or nil,
        active_mission = active_mission,
        missions = list,
    }
end

function handlers.order(params)
    params = type(params) == "table" and params or {}
    local ship_uid = str_to_id(params.ship_id)
    if not ship_uid then
        return false, "Invalid or missing ship_id"
    end
    local ship_lid = uid_to_lua_id(ship_uid)
    local order_name = string.lower(tostring(params.order or ""))
    if order_name == "stop" then
        local ok, res = pcall(function() return C.RemoveAllOrders(ship_uid) end)
        if not ok then
            return false, "RemoveAllOrders failed: " .. tostring(res)
        end
        return true, { ship_id = id_to_str(ship_uid), order = "stop", cleared = res == true }
    end

    -- Resolve target component: numeric ID, player station name, or sector name
    local target_uid = nil
    local raw_target = params.target and tostring(params.target) or ""
    if raw_target ~= "" then
        target_uid = str_to_id(raw_target)
        if not target_uid then
            target_uid = find_player_station_by_name(raw_target)
        end
        if not target_uid then
            target_uid = select(1, find_sector_by_name(raw_target))
        end
    end
    local target_lid = target_uid and uid_to_lua_id(target_uid) or nil
    local ware = tostring(params.ware or "")
    local set_default = params.set_default == true

    -- Dispatch positional tuple to MD AgentBridge_ShipOrder cue
    local ok, err = safe_call(
        AddUITriggeredEvent,
        "AgentBridge",
        "ship_order",
        { ship_lid, order_name, target_lid, ware, set_default }
    )
    if not ok then
        return false, "Failed to dispatch order to MD: " .. tostring(err)
    end
    return true, {
        ship_id = id_to_str(ship_uid),
        order = order_name,
        target_id = target_uid and id_to_str(target_uid) or nil,
        ware = ware ~= "" and ware or nil,
        set_default = set_default,
        dispatched_to_md = true,
    }
end

function handlers.autopilot(params)
    params = type(params) == "table" and params or {}
    local raw_dest = tostring(params.destination or ""):gsub("^%s+", ""):gsub("%s+$", "")
    local low = string.lower(raw_dest)

    -- Disengage autopilot
    if raw_dest == "" or low == "stop" or low == "off" or low == "cancel" or low == "disable" then
        local active = is_autopilot_active()
        if active then
            pcall(function() C.ToggleAutoPilot(false) end)
        end
        pcall(function() C.EndGuidance() end)
        return true, { autopilot = false, message = "Autopilot disengaged." }
    end

    -- Engage autopilot directly on the existing active mission/guidance target
    -- without calling C.SetGuidance to overwrite mission guidance.
    if low == "mission" or low == "objective" or low == "quest" or low == "guidance"
        or low:find("mission", 1, true) or low:find("objective", 1, true) or low:find("quest", 1, true)
    then
        local was_active = is_autopilot_active()
        if was_active then
            -- Reset autopilot onto the active mission guidance
            pcall(function() C.ToggleAutoPilot(false) end)
        end
        local ok_t, err_t = pcall(function() return C.ToggleAutoPilot(false) end)
        if not ok_t then
            return false, "ToggleAutoPilot failed: " .. tostring(err_t)
        end

        local now_active, ap_target = is_autopilot_active()
        local ap_target_name = nil
        local ap_target_sector = nil
        if ap_target ~= nil then
            local ok_tn, tn = safe_call(GetComponentData, ap_target, "name")
            if ok_tn and type(tn) == "string" and tn ~= "" then
                ap_target_name = clean_text(tn)
            end
            local ap_uid = str_to_id(ap_target)
            if ap_uid then
                local _, sname = get_sector_of(ap_uid)
                ap_target_sector = sname
            end
        end

        return true, {
            autopilot = now_active,
            mode = "mission_guidance",
            guidance_preserved = true,
            target_id = id_to_str(ap_target),
            target_name = ap_target_name or "active mission objective",
            destination_sector = ap_target_sector,
            message = now_active
                and ("Autopilot engaged toward active mission objective" .. (ap_target_name and (" (" .. ap_target_name .. ")") or "") .. ".")
                or "ToggleAutoPilot called for active mission guidance, but autopilot did not engage (ensure an active mission with guidance is set).",
        }
    end

    -- Resolve target UniverseID: (1) numeric ID, (2) "next sector"/gate, (3) sector name lookup
    local target_uid = str_to_id(raw_dest)
    local target_label = raw_dest
    local dest_sector_name = nil

    if not target_uid then
        local ship_uid = get_player_ship_id()
        local cur_sec_uid = select(1, get_sector_of(ship_uid))
        local gates = cur_sec_uid and list_sector_gates(cur_sec_uid) or {}

        if low:find("next", 1, true) or low:find("gate", 1, true) or low:find("neighbor", 1, true) or low:find("center", 1, true) then
            for _, g in ipairs(gates) do
                -- Prefer physical gate_id when destination sector is unexplored ("Unknown Sector")
                local is_unknown = (not g.destination_sector) or (g.destination_sector == "Unknown Sector")
                local cand = (not is_unknown and str_to_id(g.destination_sector_id)) or str_to_id(g.gate_id)
                if cand then
                    target_uid = cand
                    dest_sector_name = g.destination_sector or "adjacent sector"
                    target_label = (not is_unknown and g.destination_sector) or ("Jump Gate " .. tostring(g.gate_id))
                    break
                end
            end
        else
            local found_uid, found_name = find_sector_by_name(raw_dest)
            if found_uid then
                target_uid = found_uid
                dest_sector_name = found_name
                target_label = found_name or raw_dest
            end
        end
    else
        local nm = get_comp(target_uid, "name")
        if type(nm) == "string" and nm ~= "" then
            target_label = clean_text(nm)
        end
        local _, sname = get_sector_of(target_uid)
        dest_sector_name = sname
    end

    if not target_uid then
        return false, "Could not resolve autopilot destination '" .. raw_dest .. "'. Call get_sector_info first to see connected gates and sectors."
    end

    -- Set navigation guidance target, then engage autopilot via X4's ToggleAutoPilot(false)
    local ok_g, err_g = pcall(function()
        local offset = ffi.new("UIPosRot")
        C.SetGuidance(target_uid, offset)
    end)
    if not ok_g then
        return false, "SetGuidance failed: " .. tostring(err_g)
    end

    local was_active = is_autopilot_active()
    if was_active then
        -- Reset autopilot onto the newly updated guidance target
        pcall(function() C.ToggleAutoPilot(false) end)
    end
    local ok_t, err_t = pcall(function() return C.ToggleAutoPilot(false) end)
    if not ok_t then
        return false, "ToggleAutoPilot failed: " .. tostring(err_t)
    end

    local now_active = is_autopilot_active()
    return true, {
        autopilot = now_active,
        guidance_set = true,
        target_id = id_to_str(target_uid),
        target_name = target_label,
        destination_sector = dest_sector_name or target_label,
    }
end

function handlers.notify(params)
    params = type(params) == "table" and params or {}
    local text = tostring(params.text or ""):sub(1, 200)
    if #text == 0 then
        return false, "Empty notification text"
    end
    local ok, err = safe_call(AddUITriggeredEvent, "AgentBridge", "notify", text)
    if not ok then
        return false, "notify dispatch failed: " .. tostring(err)
    end
    return true, { notified = true, text = text }
end

function handlers.run_cue(params)
    params = type(params) == "table" and params or {}
    local cue = tostring(params.cue or "")
    if cue == "__list__" then
        return true, { cues = REGISTERED_CUES, last_cue_result = last_cue_result }
    end
    if cue == "" then
        return false, "Missing cue name"
    end
    local payload = JSON.encode({ cue = cue, params = params.params or {} })
    local ok, err = safe_call(AddUITriggeredEvent, "AgentBridge", "run_cue", payload)
    if not ok then
        return false, "run_cue dispatch failed: " .. tostring(err)
    end
    return true, { cue = cue, dispatched = true }
end

function handlers.reload_ui(_params)
    -- Defer actual shutdown + ReloadUI() by 2 frames so response flushes to client first
    pending_reload = true
    reload_delay_frames = 2
    return true, { reloading = true, message = "Closing bridge socket and triggering ReloadUI()." }
end

-- ===========================================================================
-- Message Dispatch & MD Event Callbacks
-- ===========================================================================
local function on_client_line(client, line)
    local ok_dec, req = pcall(JSON.decode, line)
    if not ok_dec or type(req) ~= "table" then
        Sock.queue_send(client, JSON.encode({ ok = false, error = "Invalid JSON request" }))
        return
    end

    local req_id = req.id
    local op = tostring(req.op or "")
    local fn = handlers[op]
    if not fn then
        Sock.queue_send(client, JSON.encode({
            id = req_id,
            ok = false,
            error = "Unknown operation: " .. op,
        }))
        return
    end

    local ok_run, success, data_or_err = pcall(fn, req.params, client)
    if not ok_run then
        Sock.queue_send(client, JSON.encode({
            id = req_id,
            ok = false,
            error = "Lua handler exception (" .. op .. "): " .. tostring(success),
        }))
        return
    end

    if success then
        Sock.queue_send(client, JSON.encode({ id = req_id, ok = true, data = data_or_err }))
    else
        Sock.queue_send(client, JSON.encode({ id = req_id, ok = false, error = tostring(data_or_err) }))
    end
end

local function on_md_alert(_event_name, param)
    local payload = tostring(param or "")
    -- Format from MD: "code|severity|message"
    local code, severity, message = payload:match("^([^|]+)|([^|]+)|(.*)$")
    if not code then
        code, severity, message = "md_alert", "info", payload
    end
    local frame = JSON.encode({
        event = "alert",
        code = code,
        severity = severity,
        message = message,
        game_time = get_game_time(),
    })
    Sock.broadcast_event(frame)
end

local function on_md_cue_result(_event_name, param)
    last_cue_result = {
        game_time = get_game_time(),
        result = tostring(param or ""),
    }
    log_msg("MD cue result: " .. last_cue_result.result)
end

local function on_update()
    Sock.poll(on_client_line, 8)
    if pending_reload then
        if reload_delay_frames > 0 then
            reload_delay_frames = reload_delay_frames - 1
        else
            pending_reload = false
            if type(ExecuteDebugCommand) == "function" then
                Sock.shutdown()
                ExecuteDebugCommand("reloadui", "")
            elseif type(ReloadUI) == "function" then
                Sock.shutdown()
                ReloadUI()
            else
                log_msg("reload_ui requested, but neither ExecuteDebugCommand nor ReloadUI is available; keeping socket open.")
            end
        end
    end
end

local function init()
    if type(RegisterEvent) == "function" then
        RegisterEvent("AgentBridge.Alert", on_md_alert)
        RegisterEvent("AgentBridge.CueResult", on_md_cue_result)
        RegisterEvent("reloadui", function()
            Sock.shutdown()
        end)
    end

    local started = Sock.start(9000)
    if started then
        if type(SetScript) == "function" then
            SetScript("onUpdate", on_update)
        end
        log_msg("Initialized v" .. BRIDGE_VERSION .. " on 127.0.0.1:9000 (" .. Sock.transport .. ")")
    else
        log_msg("Failed to start TCP listener: " .. tostring(Sock.last_error))
    end
end

init()
