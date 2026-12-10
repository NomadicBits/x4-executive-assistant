/*
 * ab_sock.c -- Self-contained Lua 5.1 / LuaJIT C module for X4: Foundations (Linux x86_64).
 *
 * Exposes `luaopen_ab_sock(lua_State *L)` loaded via X4's `package.loadlib`
 * (works natively when Protected UI Mode is disabled, even when X4's sandbox
 * restricts ffi.C/ffi.load).
 *
 * Uses only the stable Lua 5.1 C ABI symbols already exported by X4's
 * libluajit-5.1.so.2 and standard glibc POSIX sockets — zero external dev
 * packages required to compile.
 *
 * Build on Triton:
 *   gcc -O2 -shared -fPIC -o libab_sock.so ab_sock.c
 */

#include <arpa/inet.h>
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <netinet/in.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>
#include <sys/socket.h>
#include <unistd.h>

/* Minimal Lua 5.1 / LuaJIT 2.x C ABI declarations */
typedef struct lua_State lua_State;
typedef int (*lua_CFunction)(lua_State *L);
typedef ptrdiff_t lua_Integer;

extern void        lua_createtable(lua_State *L, int narr, int nrec);
extern void        lua_pushcclosure(lua_State *L, lua_CFunction fn, int n);
extern void        lua_setfield(lua_State *L, int idx, const char *k);
extern lua_Integer lua_tointeger(lua_State *L, int idx);
extern const char *lua_tolstring(lua_State *L, int idx, size_t *len);
extern void        lua_pushinteger(lua_State *L, lua_Integer n);
extern void        lua_pushlstring(lua_State *L, const char *s, size_t l);
extern void        lua_pushstring(lua_State *L, const char *s);
extern void        lua_pushboolean(lua_State *L, int b);
extern void        lua_pushnil(lua_State *L);

#define MAX_TRACKED_CLIENTS 64

/* Process-global FD registry: survives X4 Lua state teardowns on save-load / F9 / reloadui
 * so stale listening sockets and orphaned clients are closed automatically on re-init. */
static int g_server_fd = -1;
static int g_client_fds[MAX_TRACKED_CLIENTS];
static int g_clients_init = 0;

static void init_client_table(void) {
    if (!g_clients_init) {
        for (int i = 0; i < MAX_TRACKED_CLIENTS; i++) {
            g_client_fds[i] = -1;
        }
        g_clients_init = 1;
    }
}

static void track_client(int fd) {
    init_client_table();
    for (int i = 0; i < MAX_TRACKED_CLIENTS; i++) {
        if (g_client_fds[i] == -1) {
            g_client_fds[i] = fd;
            return;
        }
    }
}

static void untrack_fd(int fd) {
    if (fd < 0) return;
    if (fd == g_server_fd) {
        g_server_fd = -1;
        return;
    }
    init_client_table();
    for (int i = 0; i < MAX_TRACKED_CLIENTS; i++) {
        if (g_client_fds[i] == fd) {
            g_client_fds[i] = -1;
            return;
        }
    }
}

static void close_all_tracked(void) {
    init_client_table();
    for (int i = 0; i < MAX_TRACKED_CLIENTS; i++) {
        if (g_client_fds[i] >= 0) {
            close(g_client_fds[i]);
            g_client_fds[i] = -1;
        }
    }
    if (g_server_fd >= 0) {
        close(g_server_fd);
        g_server_fd = -1;
    }
}

/* Layer 1: automatically reap sockets when X4 tears down a Lua state and dlclose()s this .so */
__attribute__((destructor))
static void ab_sock_on_unload(void) {
    close_all_tracked();
}

/* Layer 3: if a prior unloaded Lua state left a listening socket on 127.0.0.1:port in this
 * process, find it via /proc/self/fd + getsockname() and close it so re-bind always succeeds. */
static void reclaim_process_listener(int port, int skip_fd) {
    DIR *dir = opendir("/proc/self/fd");
    if (!dir) return;
    int dfd = dirfd(dir);
    uint16_t target_port = htons((uint16_t)port);
    uint32_t target_addr = htonl(INADDR_LOOPBACK);

    struct dirent *ent;
    while ((ent = readdir(dir)) != NULL) {
        if (ent->d_name[0] < '0' || ent->d_name[0] > '9') continue;
        int fd = 0;
        for (const char *p = ent->d_name; *p >= '0' && *p <= '9'; p++) {
            fd = fd * 10 + (*p - '0');
        }
        if (fd <= 2 || fd == dfd || fd == skip_fd) continue;

        struct sockaddr_in sa;
        socklen_t salen = sizeof(sa);
        if (getsockname(fd, (struct sockaddr *)&sa, &salen) != 0) continue;
        if (sa.sin_family != AF_INET) continue;
        if (sa.sin_port != target_port || sa.sin_addr.s_addr != target_addr) continue;

        int listening = 0;
        socklen_t optlen = sizeof(listening);
        if (getsockopt(fd, SOL_SOCKET, SO_ACCEPTCONN, &listening, &optlen) == 0 && listening) {
            close(fd);
        }
    }
    closedir(dir);
}

static int set_nonblocking(int fd) {
    int flags = fcntl(fd, F_GETFL, 0);
    if (flags < 0) return -1;
    return fcntl(fd, F_SETFL, flags | O_NONBLOCK);
}

/* start(port) -> server_fd | (nil, errmsg) */
static int l_start(lua_State *L) {
    int port = (int)lua_tointeger(L, 1);
    if (port <= 0 || port > 65535) port = 9000;

    /* Always reap any orphaned server/client FDs left behind by a prior Lua state */
    close_all_tracked();

    int fd = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
    if (fd < 0) {
        lua_pushnil(L);
        lua_pushstring(L, strerror(errno));
        return 2;
    }

    /* Use SO_REUSEADDR only (NEVER SO_REUSEPORT, which causes Linux to load-balance
     * connections onto zombie listen sockets from torn-down Lua states). */
    int one = 1;
    setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));

    if (set_nonblocking(fd) < 0) {
        int e = errno;
        close(fd);
        lua_pushnil(L);
        lua_pushstring(L, strerror(e));
        return 2;
    }

    struct sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_port = htons((uint16_t)port);
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK); /* 127.0.0.1 only */

    if (bind(fd, (struct sockaddr *)&addr, sizeof(addr)) < 0) {
        if (errno == EADDRINUSE) {
            reclaim_process_listener(port, fd);
            if (bind(fd, (struct sockaddr *)&addr, sizeof(addr)) == 0) {
                goto bind_ok;
            }
        }
        int e = errno;
        close(fd);
        lua_pushnil(L);
        lua_pushstring(L, strerror(e));
        return 2;
    }

bind_ok:
    if (listen(fd, 8) < 0) {
        int e = errno;
        close(fd);
        lua_pushnil(L);
        lua_pushstring(L, strerror(e));
        return 2;
    }

    g_server_fd = fd;
    lua_pushinteger(L, fd);
    return 1;
}

/* accept(server_fd) -> client_fd | nil */
static int l_accept(lua_State *L) {
    int sfd = (int)lua_tointeger(L, 1);
    if (sfd < 0) {
        lua_pushnil(L);
        return 1;
    }
    int cfd = accept(sfd, NULL, NULL);
    if (cfd < 0) {
        lua_pushnil(L);
        return 1;
    }
    if (set_nonblocking(cfd) < 0) {
        close(cfd);
        lua_pushnil(L);
        return 1;
    }
    track_client(cfd);
    lua_pushinteger(L, cfd);
    return 1;
}

/* recv(client_fd) -> data_str (>0 bytes), "" (EAGAIN/EINTR), or nil (EOF/error) */
static int l_recv(lua_State *L) {
    int cfd = (int)lua_tointeger(L, 1);
    char buf[8192];
    ssize_t n = recv(cfd, buf, sizeof(buf), 0);
    if (n > 0) {
        lua_pushlstring(L, buf, (size_t)n);
        return 1;
    }
    if (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK || errno == EINTR)) {
        lua_pushlstring(L, "", 0);
        return 1;
    }
    lua_pushnil(L);
    return 1;
}

/* send(client_fd, data_str) -> bytes_sent (>=0, 0 on EAGAIN) | nil (error) */
static int l_send(lua_State *L) {
    int cfd = (int)lua_tointeger(L, 1);
    size_t len = 0;
    const char *data = lua_tolstring(L, 2, &len);
    if (!data || len == 0) {
        lua_pushinteger(L, 0);
        return 1;
    }
    ssize_t n = send(cfd, data, len, MSG_NOSIGNAL);
    if (n >= 0) {
        lua_pushinteger(L, (lua_Integer)n);
        return 1;
    }
    if (errno == EAGAIN || errno == EWOULDBLOCK || errno == EINTR) {
        lua_pushinteger(L, 0);
        return 1;
    }
    lua_pushnil(L);
    return 1;
}

/* close(fd) -> true */
static int l_close(lua_State *L) {
    int fd = (int)lua_tointeger(L, 1);
    if (fd >= 0) {
        untrack_fd(fd);
        close(fd);
    }
    lua_pushboolean(L, 1);
    return 1;
}

static void reg_fn(lua_State *L, const char *name, lua_CFunction fn) {
    lua_pushcclosure(L, fn, 0);
    lua_setfield(L, -2, name);
}

int luaopen_ab_sock(lua_State *L) {
    lua_createtable(L, 0, 5);
    reg_fn(L, "start", l_start);
    reg_fn(L, "accept", l_accept);
    reg_fn(L, "recv", l_recv);
    reg_fn(L, "send", l_send);
    reg_fn(L, "close", l_close);
    return 1;
}
