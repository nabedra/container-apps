// SEC-019: listens to the kernel's nftables notifications (netlink NFNLGRP_NFTABLES) in the network namespace it
// runs in, and prints one line per message with CLOCK_REALTIME microseconds:
//   <t_us> <family> <type> <table|-> [<name>]       (type is NEWTABLE, DELTABLE, NEWCHAIN, DELCHAIN, NEWRULE, DELRULE,
//                                                    NEWSET, DELSET, NEWSETELEM, DELSETELEM, ...)
//   <t_us> - NEWGEN gen=<id> pid=<pid> proc=<name>   (one per committed transaction, after its other messages)
// A transaction (one `nft -f`) is every line since the previous NEWGEN line, up to its NEWGEN line. Needs CAP_NET_ADMIN.
// Usage: nftgen OUTFILE      (stops on SIGTERM)
#define _GNU_SOURCE
#include <arpa/inet.h>
#include <errno.h>
#include <linux/netlink.h>
#include <linux/netfilter/nfnetlink.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>

#ifndef SOL_NETLINK
#define SOL_NETLINK 270
#endif

static volatile sig_atomic_t stop_flag;
static void on_term(int s) { (void)s; stop_flag = 1; }

static const char *names[] = {"NEWTABLE", "GETTABLE", "DELTABLE", "NEWCHAIN", "GETCHAIN", "DELCHAIN", "NEWRULE", "GETRULE", "DELRULE", "NEWSET",
                              "GETSET", "DELSET", "NEWSETELEM", "GETSETELEM", "DELSETELEM", "NEWGEN", "GETGEN", "TRACE", "NEWOBJ", "GETOBJ", "DELOBJ"};

int main(int argc, char **argv) {
    if (argc != 2) { fprintf(stderr, "usage: nftgen OUTFILE\n"); return 2; }
    FILE *out = fopen(argv[1], "w");
    if (!out) { perror("open"); return 2; }
    setvbuf(out, NULL, _IOFBF, 1 << 16);
    signal(SIGTERM, on_term);
    signal(SIGINT, on_term);
    int s = socket(AF_NETLINK, SOCK_RAW, NETLINK_NETFILTER);
    if (s < 0) { perror("socket"); return 2; }
    int rb = 16 << 20;
    setsockopt(s, SOL_SOCKET, SO_RCVBUFFORCE, &rb, sizeof rb);
    struct sockaddr_nl sa = {.nl_family = AF_NETLINK};
    if (bind(s, (struct sockaddr *)&sa, sizeof sa)) { perror("bind"); return 2; }
    int group = 7;  // NFNLGRP_NFTABLES
    if (setsockopt(s, SOL_NETLINK, NETLINK_ADD_MEMBERSHIP, &group, sizeof group)) { perror("membership"); return 2; }
    struct timeval tv = {.tv_sec = 0, .tv_usec = 200000};
    setsockopt(s, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof tv);
    struct timespec ts;
    clock_gettime(CLOCK_REALTIME, &ts);
    fprintf(out, "%llu - READY\n", (unsigned long long)ts.tv_sec * 1000000ull + (unsigned long long)ts.tv_nsec / 1000);
    fflush(out);
    static char buf[1 << 20];
    unsigned long long enobufs = 0;
    while (!stop_flag) {
        ssize_t n = recv(s, buf, sizeof buf, 0);
        if (n < 0) {
            if (errno == ENOBUFS) { enobufs++; clock_gettime(CLOCK_REALTIME, &ts); fprintf(out, "%llu - ENOBUFS\n", (unsigned long long)ts.tv_sec * 1000000ull + (unsigned long long)ts.tv_nsec / 1000); continue; }
            if (errno == EAGAIN || errno == EINTR || errno == EWOULDBLOCK) { fflush(out); continue; }
            perror("recv");
            break;
        }
        clock_gettime(CLOCK_REALTIME, &ts);
        unsigned long long us = (unsigned long long)ts.tv_sec * 1000000ull + (unsigned long long)ts.tv_nsec / 1000;
        for (struct nlmsghdr *h = (struct nlmsghdr *)buf; NLMSG_OK(h, (unsigned)n); h = NLMSG_NEXT(h, n)) {
            if ((h->nlmsg_type >> 8) != NFNL_SUBSYS_NFTABLES) continue;
            unsigned type = h->nlmsg_type & 0xff;
            struct nfgenmsg *g = NLMSG_DATA(h);
            char *attrs = (char *)g + NLMSG_ALIGN(sizeof *g);
            int alen = (int)h->nlmsg_len - (int)((attrs) - (char *)h);
            char table[64] = "-", name[64] = "";
            unsigned gen = 0, pid = 0;
            char proc[64] = "";
            for (struct nlattr *a = (struct nlattr *)attrs; alen >= (int)sizeof *a && a->nla_len >= sizeof *a && (int)a->nla_len <= alen;
                 alen -= NLA_ALIGN(a->nla_len), a = (struct nlattr *)((char *)a + NLA_ALIGN(a->nla_len))) {
                int t = a->nla_type & 0x7fff, l = (int)a->nla_len - (int)sizeof *a;
                char *d = (char *)a + sizeof *a;
                if (type == 15) {  // NEWGEN
                    if (t == 1 && l == 4) gen = ntohl(*(uint32_t *)d);
                    if (t == 2 && l == 4) pid = ntohl(*(uint32_t *)d);
                    if (t == 3) { snprintf(proc, sizeof proc, "%.*s", l, d); }
                } else if (t == 1 && l > 0) {
                    snprintf(table, sizeof table, "%.*s", l, d);
                } else if (t == 2 && l > 0 && (type == 3 || type == 5 || type == 9 || type == 11)) {
                    snprintf(name, sizeof name, "%.*s", l, d);  // chain or set name
                }
            }
            const char *tn = type < sizeof names / sizeof *names ? names[type] : "OTHER";
            if (type == 15) fprintf(out, "%llu - NEWGEN gen=%u pid=%u proc=%s\n", us, gen, pid, proc);
            else fprintf(out, "%llu %u %s %s %s\n", us, g->nfgen_family, tn, table, name);
        }
    }
    clock_gettime(CLOCK_REALTIME, &ts);
    fprintf(out, "%llu - END enobufs=%llu\n", (unsigned long long)ts.tv_sec * 1000000ull + (unsigned long long)ts.tv_nsec / 1000, enobufs);
    fclose(out);
    return 0;
}
