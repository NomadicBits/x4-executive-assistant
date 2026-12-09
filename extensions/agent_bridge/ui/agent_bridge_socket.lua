-- agent_bridge_socket.lua
-- Self-contained non-blocking POSIX TCP server (127.0.0.1:9000) for native Linux
-- X4: Foundations.
--
-- Backend resolution order:
--   1. Native Lua 5.1 C module `./extensions/agent_bridge/c_fallback/libab_sock.so`
--      via `package.loadlib(..., "luaopen_ab_sock")` — sanctioned by X4 when
--      Protected UI Mode (`uisafemode`) is OFF.
--   2. Direct LuaJIT `ffi.C` / `ffi.load("libc.so.6")` — works in standalone
--      LuaJIT tests or unsandboxed environments.
--
-- Exposes `_G.AgentBridgeSocket` (and returns it if loaded via require).

local M = {
    host = "127.0.0.1",
    port = 9000,
    server_fd = -1,
    clients = {},        -- list of { fd, rx_buf, tx_buf, subscribed, closed }
    max_clients = 8,
    transport = "uninitialized",
    last_error = nil,
}

local backend = nil      -- table with { start, accept, recv, send, close }

local function log_msg(msg)
    if type(DebugError) == "function" then
        DebugError("[AgentBridgeSocket] " .. tostring(msg))
    end
end

-- ---------------------------------------------------------------------------
-- Backend 1: Native C module via package.loadlib (X4-compatible)
-- ---------------------------------------------------------------------------
local function try_load_c_module()
    if type(package) ~= "table" or type(package.loadlib) ~= "function" then
        return nil, "package.loadlib unavailable (Protected UI Mode enabled?)"
    end
    local paths = {
        "./extensions/agent_bridge/c_fallback/libab_sock.so",
        "extensions/agent_bridge/c_fallback/libab_sock.so",
    }
    local errs = {}
    for _, p in ipairs(paths) do
        local loader, err = package.loadlib(p, "luaopen_ab_sock")
        if type(loader) == "function" then
            local ok, mod = pcall(loader)
            if ok and type(mod) == "table" and type(mod.start) == "function" then
                M.transport = "lua_c_module"
                return mod, nil
            else
                errs[#errs + 1] = p .. ": init failed: " .. tostring(mod)
            end
        else
            errs[#errs + 1] = p .. ": " .. tostring(err)
        end
    end
    return nil, table.concat(errs, "; ")
end

-- ---------------------------------------------------------------------------
-- Backend 2: LuaJIT FFI fallback (for standalone LuaJIT tests)
-- ---------------------------------------------------------------------------
local function try_load_ffi_backend()
    local ok_ffi, ffi = pcall(require, "ffi")
    if not ok_ffi or not ffi then
        return nil, "ffi unavailable"
    end
    local cdefs = {
        [[
            typedef struct {
                uint16_t sin_family;
                uint8_t  sin_port[2];
                uint8_t  sin_addr[4];
                uint8_t  sin_zero[8];
            } ab_sockaddr_in;
        ]],
        [[int socket(int domain, int type, int protocol);]],
        [[int setsockopt(int sockfd, int level, int optname, const void *optval, uint32_t optlen);]],
        [[int bind(int sockfd, const void *addr, uint32_t addrlen);]],
        [[int listen(int sockfd, int backlog);]],
        [[int accept(int sockfd, void *addr, uint32_t *addrlen);]],
        [[long recv(int sockfd, void *buf, size_t len, int flags);]],
        [[long send(int sockfd, const void *buf, size_t len, int flags);]],
        [[int close(int fd);]],
        [[int fcntl(int fd, int cmd, ...);]],
    }
    for _, def in ipairs(cdefs) do
        pcall(ffi.cdef, def)
    end

    local lib = nil
    if pcall(function() return ffi.C.socket end) then
        lib = ffi.C
        M.transport = "luajit_ffi_libc"
    else
        local ok_g, g = pcall(ffi.load, "libc.so.6")
        if ok_g and g and pcall(function() return g.socket end) then
            lib = g
            M.transport = "luajit_ffi_glibc_so"
        end
    end
    if not lib then
        return nil, "ffi.C.socket and ffi.load('libc.so.6') unavailable"
    end

    local AF_INET, SOCK_STREAM, IPPROTO_TCP = 2, 1, 6
    local SOL_SOCKET, SO_REUSEADDR, SO_REUSEPORT = 1, 2, 15
    local F_GETFL, F_SETFL, O_NONBLOCK = 3, 4, 2048
    local MSG_NOSIGNAL, EAGAIN, EINTR = 16384, 11, 4
    local recv_buf = ffi.new("char[8192]")

    local function set_nb(fd)
        local flags = lib.fcntl(fd, F_GETFL, ffi.cast("int", 0))
        if flags < 0 then return false end
        return lib.fcntl(fd, F_SETFL, ffi.cast("int", bit.bor(flags, O_NONBLOCK))) >= 0
    end

    return {
        start = function(port)
            local fd = lib.socket(AF_INET, SOCK_STREAM, IPPROTO_TCP)
            if fd < 0 then return nil, "socket() errno=" .. tostring(ffi.errno()) end
            local one = ffi.new("int[1]", 1)
            lib.setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, one, ffi.sizeof("int"))
            lib.setsockopt(fd, SOL_SOCKET, SO_REUSEPORT, one, ffi.sizeof("int"))
            if not set_nb(fd) then
                lib.close(fd)
                return nil, "fcntl() failed"
            end
            local addr = ffi.new("ab_sockaddr_in")
            addr.sin_family = AF_INET
            addr.sin_port[0] = math.floor(port / 256)
            addr.sin_port[1] = port % 256
            addr.sin_addr[0], addr.sin_addr[1], addr.sin_addr[2], addr.sin_addr[3] = 127, 0, 0, 1
            if lib.bind(fd, addr, ffi.sizeof("ab_sockaddr_in")) < 0 then
                local e = ffi.errno()
                lib.close(fd)
                return nil, "bind() errno=" .. tostring(e)
            end
            if lib.listen(fd, 8) < 0 then
                local e = ffi.errno()
                lib.close(fd)
                return nil, "listen() errno=" .. tostring(e)
            end
            return fd
        end,
        accept = function(sfd)
            local cfd = lib.accept(sfd, nil, nil)
            if cfd < 0 then return nil end
            if not set_nb(cfd) then
                lib.close(cfd)
                return nil
            end
            return cfd
        end,
        recv = function(cfd)
            local n = tonumber(lib.recv(cfd, recv_buf, 8192, 0))
            if n > 0 then return ffi.string(recv_buf, n) end
            if n < 0 then
                local e = ffi.errno()
                if e == EAGAIN or e == EINTR then return "" end
            end
            return nil
        end,
        send = function(cfd, data)
            local n = tonumber(lib.send(cfd, data, #data, MSG_NOSIGNAL))
            if n >= 0 then return n end
            local e = ffi.errno()
            if e == EAGAIN or e == EINTR then return 0 end
            return nil
        end,
        close = function(fd)
            if fd >= 0 then lib.close(fd) end
            return true
        end,
    }, nil
end

local function resolve_backend()
    if backend ~= nil then
        return backend
    end
    local mod, err1 = try_load_c_module()
    if mod then
        backend = mod
        return backend
    end
    local fb, err2 = try_load_ffi_backend()
    if fb then
        backend = fb
        return backend
    end
    M.transport = "unavailable"
    M.last_error = "C module=(" .. tostring(err1) .. ") | FFI=(" .. tostring(err2) .. ")"
    return nil
end

-- ---------------------------------------------------------------------------
-- Public Server API
-- ---------------------------------------------------------------------------
function M.start(port)
    if port then
        M.port = port
    end
    if M.server_fd >= 0 then
        return true
    end
    local b = resolve_backend()
    if not b then
        log_msg("Failed to initialize socket backend: " .. tostring(M.last_error))
        return false
    end
    local fd, err = b.start(M.port)
    if not fd then
        M.last_error = "start(" .. tostring(M.port) .. ") failed: " .. tostring(err)
        log_msg(M.last_error)
        return false
    end
    M.server_fd = fd
    M.last_error = nil
    log_msg("Listening on 127.0.0.1:" .. tostring(M.port) .. " via " .. M.transport)
    return true
end

function M.queue_send(client, line)
    if not client or client.closed then
        return
    end
    if line:sub(-1) ~= "\n" then
        line = line .. "\n"
    end
    client.tx_buf = client.tx_buf .. line
end

function M.broadcast_event(line)
    for _, client in ipairs(M.clients) do
        if client.subscribed and not client.closed then
            M.queue_send(client, line)
        end
    end
end

local function close_client(b, client)
    if not client.closed and client.fd >= 0 then
        b.close(client.fd)
        client.fd = -1
        client.closed = true
    end
end

function M.shutdown()
    local b = backend
    if b then
        for _, client in ipairs(M.clients) do
            close_client(b, client)
        end
        if M.server_fd >= 0 then
            b.close(M.server_fd)
            M.server_fd = -1
        end
    end
    M.clients = {}
    log_msg("Socket server shut down cleanly.")
end

function M.poll(on_line, max_msgs_per_frame)
    if M.server_fd < 0 or not backend then
        return
    end
    local b = backend
    max_msgs_per_frame = max_msgs_per_frame or 8

    -- 1. Accept pending non-blocking connections
    while #M.clients < M.max_clients do
        local cfd = b.accept(M.server_fd)
        if not cfd then
            break
        end
        M.clients[#M.clients + 1] = {
            fd = cfd,
            rx_buf = "",
            tx_buf = "",
            subscribed = false,
            closed = false,
        }
        log_msg("Accepted local client fd=" .. tostring(cfd))
    end

    -- 2. Read inbound lines & flush outbound buffers
    local processed = 0
    local idx = 1
    while idx <= #M.clients do
        local client = M.clients[idx]
        if not client.closed then
            for _ = 1, 4 do
                local chunk = b.recv(client.fd)
                if chunk == nil then
                    close_client(b, client)
                    break
                elseif #chunk == 0 then
                    break
                else
                    client.rx_buf = client.rx_buf .. chunk
                    if #client.rx_buf > 262144 then
                        log_msg("Client exceeded 256KB rx buffer; closing fd=" .. tostring(client.fd))
                        close_client(b, client)
                        break
                    end
                end
            end
        end

        while (not client.closed) and processed < max_msgs_per_frame do
            local nl = client.rx_buf:find("\n", 1, true)
            if not nl then
                break
            end
            local line = client.rx_buf:sub(1, nl - 1):gsub("\r$", "")
            client.rx_buf = client.rx_buf:sub(nl + 1)
            processed = processed + 1
            if #line > 0 and type(on_line) == "function" then
                local ok, err = pcall(on_line, client, line)
                if not ok then
                    log_msg("Handler error: " .. tostring(err))
                end
            end
        end

        if (not client.closed) and #client.tx_buf > 0 then
            local sent = b.send(client.fd, client.tx_buf)
            if sent == nil then
                close_client(b, client)
            elseif sent > 0 then
                client.tx_buf = client.tx_buf:sub(sent + 1)
            end
        end

        if client.closed then
            table.remove(M.clients, idx)
        else
            idx = idx + 1
        end
    end
end

_G.AgentBridgeSocket = M
return M
