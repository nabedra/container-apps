// SEC-019 traffic tool, one static binary, three modes. Linux only, libc only.
//
//   sec019net listen PORT LOGFILE ALLOWED_CSV DENIED_CSV
//       b: TCP accept loop (accepts and closes at once, so b closes first and the TIME_WAIT is b's) and a
//       UDP socket on PORT. Counts per source address. A source in DENIED_CSV is a leak: its first packets
//       are logged one per line ("LEAK <epoch_ns> tcp|udp <ip>"). One line per second with the counts.
//   sec019net flood DST PORT TCP_RATE UDP_RATE START_EPOCH_S SECONDS LOGFILE
//       c: raw TCP SYNs (rotating source ports, own checksum) and UDP datagrams (16 unconnected sockets)
//       from a pacing loop on an absolute schedule, sent with sendmmsg. One log line per second.
//   sec019net connector DST PORT RATE START_EPOCH_S SECONDS LOGFILE
//       a: RATE non-blocking connects per second on an absolute schedule. Each connect is logged (start
//       time, result, errno, latency) and then waits for the peer to close (EOF), then closes. A connect
//       fails when connect() reports an errno or when it does not complete within 10 s.
//
// Times are CLOCK_REALTIME (the machines share the host's clock).
#define _GNU_SOURCE
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <netinet/in.h>
#include <netinet/ip.h>
#include <netinet/tcp.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/epoll.h>
#include <sys/socket.h>
#include <sys/types.h>
#include <time.h>
#include <unistd.h>

static uint64_t now_ns(void) {
    struct timespec t;
    clock_gettime(CLOCK_REALTIME, &t);
    return (uint64_t)t.tv_sec * 1000000000ull + (uint64_t)t.tv_nsec;
}

static void sleep_until(uint64_t ns) {
    struct timespec t = {.tv_sec = (time_t)(ns / 1000000000ull), .tv_nsec = (long)(ns % 1000000000ull)};
    while (clock_nanosleep(CLOCK_REALTIME, TIMER_ABSTIME, &t, NULL) == EINTR) {}
}

static volatile sig_atomic_t stop_flag;
static void on_term(int s) { (void)s; stop_flag = 1; }

static void die(const char *what) {
    fprintf(stderr, "sec019net: %s: %s\n", what, strerror(errno));
    exit(2);
}

static FILE *open_log(const char *path) {
    FILE *f = fopen(path, "w");
    if (!f) die("open log");
    setvbuf(f, NULL, _IOFBF, 1 << 16);
    return f;
}

// ---------------------------------------------------------------- listen

struct src { uint32_t ip; char role; uint64_t tcp, udp, leaks_logged; };
static struct src srcs[64];
static int nsrc;

static struct src *find_src(uint32_t ip) {
    for (int i = 0; i < nsrc; i++) if (srcs[i].ip == ip) return &srcs[i];
    if (nsrc == 64) return &srcs[63];
    srcs[nsrc].ip = ip;
    srcs[nsrc].role = 'o';
    return &srcs[nsrc++];
}

static void add_csv(const char *csv, char role) {
    char *copy = strdup(csv), *save = NULL;
    for (char *tok = strtok_r(copy, ",", &save); tok; tok = strtok_r(NULL, ",", &save)) {
        struct in_addr a;
        if (inet_pton(AF_INET, tok, &a) != 1) { fprintf(stderr, "bad address %s\n", tok); exit(2); }
        find_src(a.s_addr)->role = role;
    }
    free(copy);
}

static void leak(FILE *log, struct src *s, const char *proto) {
    if (s->role == 'd' && s->leaks_logged < 50) {
        char b[32];
        inet_ntop(AF_INET, &s->ip, b, sizeof b);
        fprintf(log, "LEAK %llu %s %s\n", (unsigned long long)now_ns(), proto, b);
        s->leaks_logged++;
    }
}

static void print_second(FILE *log) {
    fprintf(log, "S %llu", (unsigned long long)(now_ns() / 1000000000ull));
    for (int i = 0; i < nsrc; i++) {
        char b[32];
        inet_ntop(AF_INET, &srcs[i].ip, b, sizeof b);
        fprintf(log, " %s:%c=%llu,%llu", b, srcs[i].role, (unsigned long long)srcs[i].tcp, (unsigned long long)srcs[i].udp);
    }
    fprintf(log, "\n");
    fflush(log);
}

static int do_listen(int argc, char **argv) {
    if (argc != 6) return 2;
    int port = atoi(argv[2]);
    FILE *log = open_log(argv[3]);
    add_csv(argv[4], 'a');
    add_csv(argv[5], 'd');
    signal(SIGTERM, on_term);
    signal(SIGINT, on_term);
    struct sockaddr_in me = {.sin_family = AF_INET, .sin_port = htons((uint16_t)port)};
    int ls = socket(AF_INET, SOCK_STREAM | SOCK_NONBLOCK, 0), one = 1;
    setsockopt(ls, SOL_SOCKET, SO_REUSEADDR, &one, sizeof one);
    if (bind(ls, (struct sockaddr *)&me, sizeof me) || listen(ls, 4096)) die("tcp listen");
    int us = socket(AF_INET, SOCK_DGRAM | SOCK_NONBLOCK, 0);
    int rb = 4 << 20;
    setsockopt(us, SOL_SOCKET, SO_RCVBUF, &rb, sizeof rb);
    if (bind(us, (struct sockaddr *)&me, sizeof me)) die("udp bind");
    int ep = epoll_create1(0);
    struct epoll_event ev = {.events = EPOLLIN};
    ev.data.fd = ls; epoll_ctl(ep, EPOLL_CTL_ADD, ls, &ev);
    ev.data.fd = us; epoll_ctl(ep, EPOLL_CTL_ADD, us, &ev);
    fprintf(log, "READY %llu port %d\n", (unsigned long long)now_ns(), port);
    fflush(log);
    uint64_t next_print = (now_ns() / 1000000000ull + 1) * 1000000000ull;
    char buf[2048];
    while (!stop_flag) {
        struct epoll_event evs[64];
        int n = epoll_wait(ep, evs, 64, 100);
        for (int i = 0; i < n; i++) {
            if (evs[i].data.fd == ls) {
                for (;;) {
                    struct sockaddr_in peer;
                    socklen_t pl = sizeof peer;
                    int c = accept4(ls, (struct sockaddr *)&peer, &pl, SOCK_NONBLOCK);
                    if (c < 0) break;
                    struct src *s = find_src(peer.sin_addr.s_addr);
                    s->tcp++;
                    leak(log, s, "tcp");
                    close(c);  // b closes first
                }
            } else {
                for (;;) {
                    struct sockaddr_in peer;
                    socklen_t pl = sizeof peer;
                    ssize_t r = recvfrom(us, buf, sizeof buf, 0, (struct sockaddr *)&peer, &pl);
                    if (r < 0) break;
                    struct src *s = find_src(peer.sin_addr.s_addr);
                    s->udp++;
                    leak(log, s, "udp");
                }
            }
        }
        if (now_ns() >= next_print) {
            print_second(log);
            next_print += 1000000000ull;
        }
    }
    print_second(log);
    fprintf(log, "END %llu\n", (unsigned long long)now_ns());
    fclose(log);
    return 0;
}

// ---------------------------------------------------------------- flood

static uint16_t csum_fold(uint32_t sum) {
    while (sum >> 16) sum = (sum & 0xffff) + (sum >> 16);
    return (uint16_t)~sum;
}

static uint32_t csum_add(uint32_t sum, const void *data, size_t len) {
    const uint8_t *p = data;
    while (len > 1) { sum += (uint32_t)(p[0] << 8 | p[1]); p += 2; len -= 2; }
    if (len) sum += (uint32_t)(p[0] << 8);
    return sum;
}

#define BATCH 64
#define NUDP 16

static int do_flood(int argc, char **argv) {
    if (argc != 9) return 2;
    struct sockaddr_in dst = {.sin_family = AF_INET};
    if (inet_pton(AF_INET, argv[2], &dst.sin_addr) != 1) die("bad dst");
    int port = atoi(argv[3]);
    double tcp_rate = atof(argv[4]), udp_rate = atof(argv[5]);
    uint64_t start = (uint64_t)atoll(argv[6]) * 1000000000ull, dur = (uint64_t)atoll(argv[7]) * 1000000000ull;
    FILE *log = open_log(argv[8]);
    dst.sin_port = htons((uint16_t)port);
    struct sockaddr_in srcaddr;
    {
        int probe = socket(AF_INET, SOCK_DGRAM, 0);
        if (connect(probe, (struct sockaddr *)&dst, sizeof dst)) die("route probe");
        socklen_t l = sizeof srcaddr;
        getsockname(probe, (struct sockaddr *)&srcaddr, &l);
        close(probe);
    }
    char sb[32];
    inet_ntop(AF_INET, &srcaddr.sin_addr, sb, sizeof sb);
    int raw = socket(AF_INET, SOCK_RAW, IPPROTO_TCP);
    if (raw < 0) die("raw socket (needs CAP_NET_RAW)");
    int rb = 2304;
    setsockopt(raw, SOL_SOCKET, SO_RCVBUF, &rb, sizeof rb);
    int us[NUDP];
    for (int i = 0; i < NUDP; i++) us[i] = socket(AF_INET, SOCK_DGRAM, 0);
    fprintf(log, "START %llu src %s dst %s:%d tcp_rate %.0f udp_rate %.0f\n", (unsigned long long)now_ns(), sb, argv[2], port, tcp_rate, udp_rate);
    fflush(log);

    static uint8_t tbuf[BATCH][24];
    static struct iovec tio[BATCH], uio[BATCH];
    static struct mmsghdr tm[BATCH], um[BATCH];
    static char upay[BATCH][32];
    for (int i = 0; i < BATCH; i++) {
        tio[i].iov_base = tbuf[i]; tio[i].iov_len = sizeof tbuf[i];
        tm[i].msg_hdr.msg_name = &dst; tm[i].msg_hdr.msg_namelen = sizeof dst;
        tm[i].msg_hdr.msg_iov = &tio[i]; tm[i].msg_hdr.msg_iovlen = 1;
        uio[i].iov_base = upay[i];
        um[i].msg_hdr.msg_name = &dst; um[i].msg_hdr.msg_namelen = sizeof dst;
        um[i].msg_hdr.msg_iov = &uio[i]; um[i].msg_hdr.msg_iovlen = 1;
    }
    uint64_t tcp_sent = 0, udp_sent = 0, tcp_err = 0, udp_err = 0, tcp_sec = 0, udp_sec = 0, terr_sec = 0, uerr_sec = 0;
    uint64_t cur_sec = start / 1000000000ull, seq = 1, sport_ctr = 0, lateness_max = 0, last_errno = 0;
    uint32_t isn = (uint32_t)(now_ns() ^ 0x9e3779b9u);
    sleep_until(start);
    for (;;) {
        uint64_t t = now_ns();
        if (t >= start + dur) break;
        uint64_t el = t - start;
        uint64_t want_t = (uint64_t)((double)el * tcp_rate / 1e9), want_u = (uint64_t)((double)el * udp_rate / 1e9);
        // pace: at most BATCH per call, catch up in the next loop
        while (tcp_sent < want_t || udp_sent < want_u) {
            int nt = want_t > tcp_sent ? (int)(want_t - tcp_sent > BATCH ? BATCH : want_t - tcp_sent) : 0;
            int nu = want_u > udp_sent ? (int)(want_u - udp_sent > BATCH ? BATCH : want_u - udp_sent) : 0;
            if (nt) {
                for (int i = 0; i < nt; i++) {
                    struct tcphdr *h = (struct tcphdr *)tbuf[i];
                    memset(h, 0, 24);
                    uint16_t sp = (uint16_t)(20000 + (sport_ctr++ % 40000));
                    h->source = htons(sp); h->dest = htons((uint16_t)port);
                    h->seq = htonl(isn + (uint32_t)(seq++ * 7919)); h->doff = 6; h->syn = 1; h->window = htons(29200);
                    tbuf[i][20] = 2; tbuf[i][21] = 4; tbuf[i][22] = 0x05; tbuf[i][23] = 0xb4;  // MSS 1460
                    uint32_t sum = 0;
                    sum = csum_add(sum, &srcaddr.sin_addr, 4);
                    sum = csum_add(sum, &dst.sin_addr, 4);
                    sum += IPPROTO_TCP; sum += 24;
                    sum = csum_add(sum, tbuf[i], 24);
                    h->check = htons(csum_fold(sum));
                }
                int r = sendmmsg(raw, tm, (unsigned)nt, MSG_DONTWAIT);
                if (r < 0) { tcp_err += (uint64_t)nt; terr_sec += (uint64_t)nt; last_errno = (uint64_t)errno; tcp_sent += (uint64_t)nt; }
                else { tcp_sent += (uint64_t)nt; tcp_sec += (uint64_t)r; if (r < nt) { tcp_err += (uint64_t)(nt - r); terr_sec += (uint64_t)(nt - r); } }
            }
            if (nu) {
                for (int i = 0; i < nu; i++) {
                    int l = snprintf(upay[i], sizeof upay[i], "SEC019 c %llu", (unsigned long long)(udp_sent + (uint64_t)i));
                    uio[i].iov_len = (size_t)l;
                }
                int r = sendmmsg(us[(udp_sent / BATCH) % NUDP], um, (unsigned)nu, MSG_DONTWAIT);
                if (r < 0) { udp_err += (uint64_t)nu; uerr_sec += (uint64_t)nu; last_errno = (uint64_t)errno; udp_sent += (uint64_t)nu; }
                else { udp_sent += (uint64_t)nu; udp_sec += (uint64_t)r; if (r < nu) { udp_err += (uint64_t)(nu - r); uerr_sec += (uint64_t)(nu - r); } }
            }
            if (now_ns() - t > 50000000ull) break;
        }
        uint64_t t2 = now_ns();
        if (t2 > t && t2 - t > lateness_max) lateness_max = t2 - t;
        uint64_t sec = t2 / 1000000000ull;
        if (sec != cur_sec) {
            fprintf(log, "S %llu tcp %llu udp %llu tcp_err %llu udp_err %llu errno %llu loop_max_us %llu\n", (unsigned long long)cur_sec,
                    (unsigned long long)tcp_sec, (unsigned long long)udp_sec, (unsigned long long)terr_sec, (unsigned long long)uerr_sec,
                    (unsigned long long)last_errno, (unsigned long long)(lateness_max / 1000));
            fflush(log);
            tcp_sec = udp_sec = terr_sec = uerr_sec = 0; lateness_max = 0; cur_sec = sec;
        }
        sleep_until(t2 + 2000000ull);  // 2 ms tick
    }
    fprintf(log, "S %llu tcp %llu udp %llu tcp_err %llu udp_err %llu errno %llu loop_max_us %llu\n", (unsigned long long)cur_sec, (unsigned long long)tcp_sec,
            (unsigned long long)udp_sec, (unsigned long long)terr_sec, (unsigned long long)uerr_sec, (unsigned long long)last_errno, (unsigned long long)(lateness_max / 1000));
    fprintf(log, "END %llu tcp_total %llu udp_total %llu tcp_err_total %llu udp_err_total %llu\n", (unsigned long long)now_ns(), (unsigned long long)tcp_sent,
            (unsigned long long)udp_sent, (unsigned long long)tcp_err, (unsigned long long)udp_err);
    fclose(log);
    return 0;
}

// ---------------------------------------------------------------- connector

enum { C_FREE = 0, C_CONNECTING, C_WAITEOF };
struct conn { int state; uint64_t seq, t_start, t_conn, deadline; };

static int do_connector(int argc, char **argv) {
    if (argc != 8) return 2;
    struct sockaddr_in dst = {.sin_family = AF_INET};
    if (inet_pton(AF_INET, argv[2], &dst.sin_addr) != 1) die("bad dst");
    dst.sin_port = htons((uint16_t)atoi(argv[3]));
    double rate = atof(argv[4]);
    uint64_t start = (uint64_t)atoll(argv[5]) * 1000000000ull, dur = (uint64_t)atoll(argv[6]) * 1000000000ull;
    FILE *log = open_log(argv[7]);
    uint64_t total = (uint64_t)(rate * (double)dur / 1e9);
    static struct conn conns[1 << 17];
    int ep = epoll_create1(0);
    uint64_t launched = 0, done = 0, ok = 0, failed = 0, unclean = 0, sec_ok = 0, sec_fail = 0, sec_launch = 0, cur_sec = start / 1000000000ull;
    fprintf(log, "START %llu dst %s:%s rate %.0f total %llu\n", (unsigned long long)now_ns(), argv[2], argv[3], rate, (unsigned long long)total);
    sleep_until(start);
    uint64_t last_scan = 0;
    int maxfd = 3;
    while (done < total || launched < total) {
        uint64_t t = now_ns();
        // launch every connect that is due
        while (launched < total && start + (uint64_t)((double)launched * 1e9 / rate) <= t) {
            int fd = socket(AF_INET, SOCK_STREAM | SOCK_NONBLOCK, 0);
            uint64_t st = now_ns();
            if (fd < 0 || fd >= (1 << 17)) {
                fprintf(log, "C %llu %llu err %d 0 none\n", (unsigned long long)launched, (unsigned long long)st, errno);
                failed++; sec_fail++; done++; launched++; sec_launch++;
                continue;
            }
            int r = connect(fd, (struct sockaddr *)&dst, sizeof dst);
            if (r < 0 && errno != EINPROGRESS) {
                fprintf(log, "C %llu %llu err %d 0 none\n", (unsigned long long)launched, (unsigned long long)st, errno);
                close(fd); failed++; sec_fail++; done++; launched++; sec_launch++;
                continue;
            }
            if (fd > maxfd) maxfd = fd;
            conns[fd] = (struct conn){C_CONNECTING, launched, st, 0, st + 10000000000ull};
            struct epoll_event ev = {.events = EPOLLOUT};
            ev.data.fd = fd;
            epoll_ctl(ep, EPOLL_CTL_ADD, fd, &ev);
            launched++; sec_launch++;
        }
        struct epoll_event evs[128];
        int n = epoll_wait(ep, evs, 128, 1);
        t = now_ns();
        for (int i = 0; i < n; i++) {
            int fd = evs[i].data.fd;
            struct conn *c = &conns[fd];
            if (c->state == C_CONNECTING) {
                int err = 0; socklen_t el = sizeof err;
                getsockopt(fd, SOL_SOCKET, SO_ERROR, &err, &el);
                if (err) {
                    fprintf(log, "C %llu %llu err %d %llu none\n", (unsigned long long)c->seq, (unsigned long long)c->t_start, err, (unsigned long long)((t - c->t_start) / 1000));
                    epoll_ctl(ep, EPOLL_CTL_DEL, fd, NULL); close(fd); c->state = C_FREE; failed++; sec_fail++; done++;
                } else {
                    c->t_conn = t; c->state = C_WAITEOF; c->deadline = t + 5000000000ull;
                    struct epoll_event ev = {.events = EPOLLIN};
                    ev.data.fd = fd;
                    epoll_ctl(ep, EPOLL_CTL_MOD, fd, &ev);
                    ok++; sec_ok++;
                }
            } else if (c->state == C_WAITEOF) {
                char b[64];
                ssize_t r = read(fd, b, sizeof b);
                if (r < 0 && (errno == EAGAIN || errno == EINTR)) continue;
                const char *close_state = r == 0 ? "eof" : "reset";
                if (r != 0) unclean++;
                fprintf(log, "C %llu %llu ok 0 %llu %s\n", (unsigned long long)c->seq, (unsigned long long)c->t_start, (unsigned long long)((c->t_conn - c->t_start) / 1000), close_state);
                epoll_ctl(ep, EPOLL_CTL_DEL, fd, NULL); close(fd); c->state = C_FREE; done++;
            }
        }
        if (t - last_scan > 100000000ull) {  // timeouts
            last_scan = t;
            for (int fd = 3; fd <= maxfd; fd++) {
                struct conn *c = &conns[fd];
                if (c->state == C_FREE || c->deadline > t) continue;
                if (c->state == C_CONNECTING) {
                    fprintf(log, "C %llu %llu err %d %llu none\n", (unsigned long long)c->seq, (unsigned long long)c->t_start, ETIMEDOUT, (unsigned long long)((t - c->t_start) / 1000));
                    failed++; sec_fail++;
                } else {
                    fprintf(log, "C %llu %llu ok 0 %llu noeof\n", (unsigned long long)c->seq, (unsigned long long)c->t_start, (unsigned long long)((c->t_conn - c->t_start) / 1000));
                    unclean++;
                }
                epoll_ctl(ep, EPOLL_CTL_DEL, fd, NULL); close(fd); c->state = C_FREE; done++;
            }
        }
        uint64_t sec = t / 1000000000ull;
        if (sec != cur_sec) {
            fprintf(log, "S %llu launched %llu ok %llu fail %llu\n", (unsigned long long)cur_sec, (unsigned long long)sec_launch, (unsigned long long)sec_ok, (unsigned long long)sec_fail);
            fflush(log);
            sec_ok = sec_fail = sec_launch = 0; cur_sec = sec;
        }
        if (launched >= total && done >= total) break;
        if (t > start + dur + 30000000000ull) break;
    }
    fprintf(log, "S %llu launched %llu ok %llu fail %llu\n", (unsigned long long)cur_sec, (unsigned long long)sec_launch, (unsigned long long)sec_ok, (unsigned long long)sec_fail);
    fprintf(log, "END %llu planned %llu launched %llu connected %llu failed %llu unclean_close %llu\n", (unsigned long long)now_ns(), (unsigned long long)total,
            (unsigned long long)launched, (unsigned long long)ok, (unsigned long long)failed, (unsigned long long)unclean);
    fclose(log);
    return 0;
}

int main(int argc, char **argv) {
    if (argc >= 2 && !strcmp(argv[1], "listen")) return do_listen(argc, argv);
    if (argc >= 2 && !strcmp(argv[1], "flood")) return do_flood(argc, argv);
    if (argc >= 2 && !strcmp(argv[1], "connector")) return do_connector(argc, argv);
    fprintf(stderr, "usage: see the comment at the top of sec019net.c\n");
    return 2;
}
