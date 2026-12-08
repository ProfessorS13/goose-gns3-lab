/* Bounded NPS background fixture. Linux, C11; lengths and rates exclude FCS. */
#define _GNU_SOURCE
#include <arpa/inet.h>
#include <errno.h>
#include <inttypes.h>
#include <limits.h>
#include <linux/if_ether.h>
#include <linux/if_packet.h>
#include <linux/pkt_sched.h>
#include <linux/rtnetlink.h>
#include <net/if.h>
#include <net/if_arp.h>
#include <poll.h>
#include <signal.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <sys/un.h>
#include <time.h>
#include <unistd.h>

#define NS UINT64_C(1000000000)
#define MS UINT64_C(1000000)
#define LIVE_SLOT_NS UINT64_C(500000)
#define LIVE_WORK_FRAMES UINT64_C(32)
#define LIVE_PEAK_BURST_FRAMES UINT64_C(24)
#define LIVE_PEAK_KBPS UINT64_C(98000)
#define LIVE_SNDBUF_REQUEST (256 * 1024)
#define U PRIu64

struct fixture {
    const char *project;
    unsigned char src[6], dst[6];
};
static const struct fixture pairs[] = {
    {"star", {2,0x42,0x35,0x28,0x6f,0}, {2,0x42,0xef,0xcd,0xa3,0}},
    {"cascade", {2,0x42,0x85,0x6f,0xa4,0}, {2,0x42,0xef,0x34,0x69,0}},
    {"local", {2,0,0,0,3,1}, {2,0,0,0,3,2}}
};
static volatile sig_atomic_t stopped;
static void on_stop(int sig) { (void)sig; stopped = 1; }

static void fail(const char *msg) {
    fprintf(stderr, "%s\n", msg);
    exit(EXIT_FAILURE);
}
static long number(const char *text, long min, long max) {
    if (!text[0] || strspn(text, "0123456789") != strlen(text)) fail("Expected an unsigned decimal integer");
    errno = 0;
    long value = strtol(text, NULL, 10);
    if (errno || value < min || value > max) fail("Argument outside the finite fixture range");
    return value;
}
static uint64_t now_ns(clockid_t clock) {
    struct timespec t;
    if (clock_gettime(clock, &t)) fail("clock_gettime failed");
    return (uint64_t)t.tv_sec * NS + (uint64_t)t.tv_nsec;
}
static void sleep_until(uint64_t deadline) {
    struct timespec t = {(time_t)(deadline / NS), (long)(deadline % NS)};
    int rc;
    do { rc = clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &t, NULL); } while (rc == EINTR && !stopped);
    if (rc && rc != EINTR) fail("clock_nanosleep failed");
}
static void put_u64(unsigned char *dst, uint64_t value) {
    for (int i = 7; i >= 0; --i) { dst[i] = (unsigned char)value; value >>= 8; }
}
static void mac_string(char result[18], const unsigned char mac[6]) {
    snprintf(result, 18, "%02x:%02x:%02x:%02x:%02x:%02x", mac[0], mac[1], mac[2], mac[3], mac[4], mac[5]);
}
struct bins {
    uint64_t index, sent, missed, cpu_ns;
};
static void emit_bins(struct bins *b, uint64_t start, uint64_t now, uint64_t duration,
                      uint64_t sent, uint64_t missed, size_t frame_bytes) {
    uint64_t complete = (now - start) / NS;
    if (complete > duration) complete = duration;
    if (complete <= b->index) return;
    uint64_t cpu = now_ns(CLOCK_PROCESS_CPUTIME_ID);
    int observed_cpu = complete == b->index + 1;
    while (b->index < complete) {
        uint64_t begin = start + b->index * NS;
        uint64_t count = sent - b->sent, l2 = count * frame_bytes, l1 = l2 + count * 24;
        ++b->index;
        printf("{\"event\":\"sample\",\"bin_index\":%" U ",\"bin_start_mono_ns\":%" U ",\"bin_end_mono_ns\":%" U
               ",\"mono_ns\":%" U ",\"elapsed_s\":%" U ",\"packets\":%" U ",\"l2_bytes\":%" U ",\"l1_bytes\":%" U
               ",\"l2_mbps\":%.9f,\"l1_mbps\":%.9f,\"sent\":%" U ",\"bytes\":%" U
               ",\"missed_deadlines\":%" U ",\"bin_missed_deadlines\":%" U ",",
               b->index, begin, begin + NS, now, b->index, count, l2, l1, (double)l2 * 8 / 1e6,
               (double)l1 * 8 / 1e6, sent, sent * frame_bytes, missed, missed - b->missed);
        if (observed_cpu)
            printf("\"process_cpu_s\":%.9f,\"process_cpu_pct\":%.6f}\n", (double)(cpu - b->cpu_ns) / NS,
                   100.0 * (double)(cpu - b->cpu_ns) / NS);
        else
            puts("\"process_cpu_s\":null,\"process_cpu_pct\":null}");
        b->sent = sent;
        b->missed = missed;
    }
    b->cpu_ns = cpu;
}
static int local_socket(const char *arg) {
    int fd = (int)number(arg, 3, INT_MAX), type;
    socklen_t len = sizeof(type);
    if (getsockopt(fd, SOL_SOCKET, SO_TYPE, &type, &len) || type != SOCK_DGRAM) fail("Expected SOCK_DGRAM socketpair");
    struct sockaddr_un here, peer;
    socklen_t a = sizeof(here), b = sizeof(peer);
    if (getsockname(fd, (struct sockaddr *)&here, &a) || getpeername(fd, (struct sockaddr *)&peer, &b) ||
        here.sun_family != AF_UNIX || peer.sun_family != AF_UNIX ||
        a != offsetof(struct sockaddr_un, sun_path) || b != offsetof(struct sockaddr_un, sun_path))
        fail("Only an unnamed connected AF_UNIX socketpair is accepted");
    return fd;
}
static void check_live_shaper(int ifindex) {
    /* Check the kernel's root qdisc in this network namespace before the first send. */
    int fd = socket(AF_NETLINK, SOCK_RAW | SOCK_CLOEXEC, NETLINK_ROUTE);
    struct timeval timeout = {.tv_sec = 2};
    struct sockaddr_nl kernel = {.nl_family = AF_NETLINK};
    struct { struct nlmsghdr h; struct tcmsg t; } request = {
        .h = {.nlmsg_len = NLMSG_LENGTH(sizeof(struct tcmsg)), .nlmsg_type = RTM_GETQDISC,
              .nlmsg_flags = NLM_F_REQUEST | NLM_F_DUMP, .nlmsg_seq = 1},
        .t = {.tcm_family = AF_UNSPEC, .tcm_ifindex = ifindex}};
    if (fd < 0 || setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout)) ||
        sendto(fd, &request, request.h.nlmsg_len, 0, (struct sockaddr *)&kernel, sizeof(kernel)) < 0)
        fail("Cannot verify the dedicated source shaper");
    for (;;) {
        union { struct nlmsghdr aligned; unsigned char data[16384]; } buf;
        int n = (int)recv(fd, buf.data, sizeof(buf.data), 0);
        if (n <= 0) fail("Missing source qdisc reply");
        for (struct nlmsghdr *h = &buf.aligned; NLMSG_OK(h, n); h = NLMSG_NEXT(h, n)) {
            if (h->nlmsg_type == NLMSG_DONE || h->nlmsg_type == NLMSG_ERROR)
                fail("Expected the dedicated root TBF (b603:, 135 Mbit/s, 4 MiB) on eth0");
            if (h->nlmsg_type != RTM_NEWQDISC || h->nlmsg_len < NLMSG_LENGTH(sizeof(struct tcmsg))) continue;
            struct tcmsg *t = NLMSG_DATA(h);
            if (t->tcm_ifindex != ifindex || t->tcm_parent != TC_H_ROOT || t->tcm_handle != 0xb6030000U) continue;
            int len = TCA_PAYLOAD(h), kind_ok = 0, rate_ok = 0;
            for (struct rtattr *a = TCA_RTA(t); RTA_OK(a, len); a = RTA_NEXT(a, len)) {
                if (a->rta_type == TCA_KIND && RTA_PAYLOAD(a) == 4 && !memcmp(RTA_DATA(a), "tbf", 4)) kind_ok = 1;
                if ((a->rta_type & NLA_TYPE_MASK) != TCA_OPTIONS) continue;
                int olen = RTA_PAYLOAD(a);
                for (struct rtattr *o = RTA_DATA(a); RTA_OK(o, olen); o = RTA_NEXT(o, olen)) {
                    if (o->rta_type == TCA_TBF_PARMS && RTA_PAYLOAD(o) >= sizeof(struct tc_tbf_qopt)) {
                        struct tc_tbf_qopt opts;
                        memcpy(&opts, RTA_DATA(o), sizeof(opts));
                        rate_ok = opts.rate.rate == 16875000 && opts.limit == 4194304;
                    }
                }
            }
            if (kind_ok && rate_ok) { close(fd); return; }
        }
    }
}

static int live_socket(const struct fixture *f, struct sockaddr_ll *peer, int *lock) {
    /* One sender per dedicated container network namespace, including concurrent invocations. */
    struct sockaddr_un name = {.sun_family = AF_UNIX, .sun_path = "\0goose-bg-fixture"};
    *lock = socket(AF_UNIX, SOCK_DGRAM | SOCK_CLOEXEC, 0);
    if (*lock < 0 || bind(*lock, (struct sockaddr *)&name,
                         offsetof(struct sockaddr_un, sun_path) + sizeof("\0goose-bg-fixture") - 1))
        fail("Dedicated sender already in use");
    int fd = socket(AF_PACKET, SOCK_RAW | SOCK_CLOEXEC, 0);
    struct ifreq nic = {.ifr_name = "eth0"};
    if (fd < 0 || ioctl(fd, SIOCGIFHWADDR, &nic) || nic.ifr_hwaddr.sa_family != ARPHRD_ETHER ||
        memcmp(nic.ifr_hwaddr.sa_data, f->src, 6)) fail("Dedicated eth0 MAC does not match the selected project");
    if (ioctl(fd, SIOCGIFFLAGS, &nic) || !(nic.ifr_flags & IFF_UP) || (nic.ifr_flags & IFF_LOOPBACK))
        fail("Dedicated eth0 is not up");
    if (ioctl(fd, SIOCGIFINDEX, &nic)) fail("Cannot identify dedicated eth0");
    check_live_shaper(nic.ifr_ifindex);
    *peer = (struct sockaddr_ll){.sll_family = AF_PACKET, .sll_ifindex = nic.ifr_ifindex,
                                .sll_protocol = htons(ETH_P_8021Q), .sll_halen = ETH_ALEN};
    memcpy(peer->sll_addr, f->dst, ETH_ALEN);
    return fd;
}

struct live_pacing {
    uint64_t next, available, slots, skipped_ticks, worst_wakeup, max_debt, largest_grant;
    uint64_t credit, credit_at, peak_kbps;
    uint64_t eagain, enobufs;
    int recheck_debt, check_control;
};

static uint64_t live_peak_kbps(size_t frame_bytes) {
    /* Integer L2 kbit/s strictly below the 100-Mbit/s L1 budget for this size. */
    uint64_t wire_limit = (UINT64_C(100000) * frame_bytes - 1) / (frame_bytes + 24);
    return wire_limit < LIVE_PEAK_KBPS ? wire_limit : LIVE_PEAK_KBPS;
}

static void release_live_batch(struct live_pacing *p, uint64_t start, uint64_t now,
                               uint64_t sent, uint64_t rate, uint64_t unit) {
    uint64_t elapsed = now - start;
    /* Credit is denominated in kbit/s * ns; each successful frame costs unit.
       Update at every send opportunity, including while a prior grant is in use. */
    uint64_t cap = LIVE_PEAK_BURST_FRAMES * unit;
    uint64_t refill = p->credit + (now - p->credit_at) * p->peak_kbps;
    p->credit = refill < cap ? refill : cap;
    p->credit_at = now;
    if (now >= p->next) {
        uint64_t delay = now - p->next;
        p->skipped_ticks += delay / LIVE_SLOT_NS;
        if (delay > p->worst_wakeup) p->worst_wakeup = delay;
        p->next = start + (elapsed / LIVE_SLOT_NS + 1) * LIVE_SLOT_NS;
        ++p->slots;
    } else if (!p->recheck_debt) return;
    if (p->available) return;
    /* Never grant a future frame. The first is due at start. The integer expression handles
       the exact floor in the original rational deadline, including sub-nanosecond rounding. */
    uint64_t due = ((elapsed + 1) * rate - 1) / unit + 1;
    uint64_t debt = due - sent;
    if (debt > p->max_debt) p->max_debt = debt;
    /* Unserved debt remains in the absolute target schedule even when credit
       is exhausted. Sleep until the next monotonic slot for another grant. */
    p->available = debt < LIVE_WORK_FRAMES ? debt : LIVE_WORK_FRAMES;
    uint64_t funded = p->credit / unit;
    if (p->available > funded) p->available = funded;
    p->recheck_debt = p->available != 0;
    p->check_control = p->available == LIVE_PEAK_BURST_FRAMES;
    if (p->available > p->largest_grant) p->largest_grant = p->available;
}

static void charge_live_frame(struct live_pacing *p, uint64_t unit) {
    --p->available;
    p->credit -= unit;
}

static int send_buffer(int fd) {
    int bytes = 0;
    socklen_t len = sizeof(bytes);
    if (getsockopt(fd, SOL_SOCKET, SO_SNDBUF, &bytes, &len) || len != sizeof(bytes) || bytes <= 0)
        fail("Cannot read live socket send buffer");
    return bytes;
}

int main(int argc, char **argv) {
    if (argc != 7) fail("Usage: goose-bg-source {live star|cascade | local FD} RATE_KBPS BYTES PCP DURATION_S");
    int live = strcmp(argv[1], "live") == 0;
    if (!live && strcmp(argv[1], "local")) fail("Unknown mode");
    const struct fixture *f = &pairs[2];
    if (live) {
        if (!strcmp(argv[2], "star")) f = &pairs[0];
        else if (!strcmp(argv[2], "cascade")) f = &pairs[1];
        else fail("Unknown fixture project");
    }
    uint64_t rate = (uint64_t)number(argv[3], 0, live ? 95000 : 125000);
    size_t size = (size_t)number(argv[4], 60, 1518);
    unsigned int pcp = (unsigned int)number(argv[5], 0, 7);
    uint64_t seconds = (uint64_t)number(argv[6], 1, 120);
    if (live && (pcp != 0 || rate * (size + 24) >= UINT64_C(100000) * size))
        fail("Live control requires PCP 0 and less than 100 Mbit/s including L1 overhead");
    struct sockaddr_ll peer = {0};
    int lock = -1;
    int fd = live ? live_socket(f, &peer, &lock) : local_socket(argv[2]);
    int before_buf = 0, actual_buf = 0, request_buf = 0;
    if (live) {
        before_buf = send_buffer(fd);
        if (before_buf < 2 * LIVE_SNDBUF_REQUEST) {
            request_buf = LIVE_SNDBUF_REQUEST;
            if (setsockopt(fd, SOL_SOCKET, SO_SNDBUF, &request_buf, sizeof(request_buf)))
                fail("Cannot set live socket send buffer");
        }
        actual_buf = send_buffer(fd);
    }
    unsigned char frame[1518] = {0};
    memcpy(frame, f->dst, 6);
    memcpy(frame + 6, f->src, 6);
    frame[12] = 0x81; frame[14] = (unsigned char)(pcp << 5);
    frame[16] = 0x88; frame[17] = 0xb5;
    memcpy(frame + 18, "GNS3", 4);
    char src[18], dst[18];
    mac_string(src, f->src); mac_string(dst, f->dst);
    signal(SIGINT, on_stop);
    signal(SIGTERM, on_stop);
    setvbuf(stdout, NULL, _IOLBF, 0);
    uint64_t start = now_ns(CLOCK_MONOTONIC), cpu = now_ns(CLOCK_PROCESS_CPUTIME_ID);
    uint64_t end = start + seconds * NS, stop_check = start;
    uint64_t sent = 0, missed = 0, worst = 0, backpressure = 0;
    struct bins bins = {.cpu_ns = cpu};
    const uint64_t unit = (uint64_t)size * 8 * MS;
    struct live_pacing pacing = {.next = start, .credit = LIVE_PEAK_BURST_FRAMES * unit,
                                 .credit_at = start, .peak_kbps = live_peak_kbps(size)};
    const char *reason = "deadline";
    int error = 0;
    printf("{\"event\":\"started\",\"start_mono_ns\":%" U ",\"monotonic_s\":%.9f,\"frame_bytes\":%zu,"
           "\"rate_kbps\":%" U ",\"pcp\":%u,\"duration_s\":%" U ",\"src_mac\":\"%s\",\"dst_mac\":\"%s\"",
           start, (double)start / NS, size, rate, pcp, seconds, src, dst);
    if (live)
        printf(",\"pacing_slot_ns\":%" U ",\"work_block_frames\":%" U ",\"peak_kbps\":%" U
               ",\"peak_burst_frames\":%" U ",\"sndbuf_default_bytes\":%d,"
               "\"sndbuf_requested_bytes\":%d,\"sndbuf_effective_bytes\":%d",
               LIVE_SLOT_NS, LIVE_WORK_FRAMES, pacing.peak_kbps, LIVE_PEAK_BURST_FRAMES,
               before_buf, request_buf, actual_buf);
    puts("}");
    while (!stopped) {
        uint64_t now = now_ns(CLOCK_MONOTONIC);
        emit_bins(&bins, start, now, seconds, sent, missed, size);
        if (now >= end) break;
        if (live && (now >= stop_check || (!pacing.available && pacing.check_control))) {
            struct pollfd control = {.fd = STDIN_FILENO, .events = POLLIN};
            int rc = poll(&control, 1, 0);
            if (rc < 0 && errno != EINTR) { reason = "control_error"; error = 1; break; }
            if (rc > 0) { reason = "control"; break; }
            stop_check = now + 5 * MS;
        }
        /* Absolute rational deadlines preserve fractional intervals and debt from late wake-ups. */
        uint64_t due = rate ? start + sent * unit / rate : end;
        uint64_t allowed_at = due;
        if (live && rate) {
            release_live_batch(&pacing, start, now, sent, rate, unit);
            if (!pacing.available) allowed_at = pacing.next;
        }
        if (now < allowed_at) {
            uint64_t wake = allowed_at < end ? allowed_at : end;
            uint64_t sample = start + (bins.index + 1) * NS;
            if (sample < wake) wake = sample;
            if (live && stop_check < wake) wake = stop_check;
            sleep_until(wake);
            continue;
        }
        put_u64(frame + 22, sent + 1);
        put_u64(frame + 30, now);
        ssize_t n = sendto(fd, frame, size, MSG_DONTWAIT | MSG_NOSIGNAL,
                           live ? (struct sockaddr *)&peer : NULL, live ? sizeof(peer) : 0);
        if (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK || errno == ENOBUFS)) {
            ++backpressure;
            if (live) {
                if (errno == ENOBUFS) ++pacing.enobufs;
                else ++pacing.eagain;
                pacing.available = 0;
                pacing.recheck_debt = 0;
                pacing.check_control = 0;
            } else {
                sleep_until(now + 100000);
            }
            continue;
        }
        if (n < 0 && errno == EINTR) continue;
        if (n != (ssize_t)size) { perror("fixture datagram send"); reason = "send_error"; error = 1; break; }
        uint64_t late = now - due;
        if (late > worst) worst = late;
        if (late * rate >= unit) ++missed;  /* at least one full frame period late */
        if (live) charge_live_frame(&pacing, unit);
        ++sent;
    }
    uint64_t finish = now_ns(CLOCK_MONOTONIC);
    emit_bins(&bins, start, finish, seconds, sent, missed, size);
    printf("{\"event\":\"finished\",\"start_mono_ns\":%" U ",\"end_mono_ns\":%" U ",\"elapsed_s\":%.9f,"
           "\"sent\":%" U ",\"bytes\":%" U ",\"missed_deadlines\":%" U ",\"max_lateness_ns\":%" U ","
           "\"backpressure_retries\":%" U ",\"process_cpu_s\":%.9f,\"reason\":\"%s\"",
           start, finish, (double)(finish - start) / NS, sent, sent * size, missed, worst, backpressure,
           (double)(now_ns(CLOCK_PROCESS_CPUTIME_ID) - cpu) / NS, stopped ? "signal" : reason);
    if (live)
        printf(",\"pacing_slots\":%" U ",\"missed_pacing_ticks\":%" U ",\"max_tick_lateness_ns\":%" U
               ",\"max_due_frames\":%" U ",\"max_grant_frames\":%" U ",\"eagain_retries\":%" U
               ",\"enobufs_retries\":%" U, pacing.slots, pacing.skipped_ticks, pacing.worst_wakeup,
               pacing.max_debt, pacing.largest_grant, pacing.eagain, pacing.enobufs);
    puts("}");
    close(fd);
    if (lock >= 0) close(lock);
    return error;
}
