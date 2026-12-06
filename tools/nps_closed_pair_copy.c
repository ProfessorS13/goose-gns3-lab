/* Receive synthetic socketpair datagrams on a fixed, disconnected two-TAP fixture.
 * The emitter never gets a TAP. This receiver creates no sockets or network devices.
 */
#define _GNU_SOURCE
#include <arpa/inet.h>
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <grp.h>
#include <inttypes.h>
#include <linux/if.h>
#include <linux/if_tun.h>
#include <poll.h>
#include <pthread.h>
#include <sched.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <stddef.h>
#include <time.h>
#include <unistd.h>

#define NS UINT64_C(1000000000)
#define PERIOD UINT64_C(5000000)
#define SIZE 1500
#define SHORT_MARK 130
#define LONG_MARK 653
#define MAXSEC 15
#define MAXMARK (MAXSEC*200)
#define BATCH 16
#define MAX_BATCHES 8
static const unsigned char bg_mac[12] = {2,0,0,0,3,2, 2,0,0,0,3,1};
static const unsigned char marker_mac[12] = {2,0,0,0,3,2, 2,0,0,0,3,0xa1};
struct observations {
    uint64_t in[MAXSEC], src[MAXSEC], out_bytes[MAXSEC], out_pkts[MAXSEC], received[MAXMARK];
    uint64_t bg_in, bg_out, last_bg, early, late, got;
    uint64_t handoff_bins[7], handoff_max, sampled_writes, write_max;
};
static const uint64_t handoff_bounds[] = {100000,500000,1000000,5000000,20000000,100000000};

static void check(int ok, const char *why) {
    if (!ok) { fprintf(stderr, "closed pair: %s (%s)\n", why, strerror(errno)); exit(1); }
}
static uint64_t number(const char *s) {
    char *end;
    errno = 0;
    unsigned long long value = strtoull(s, &end, 10);
    check(s[0] >= '0' && s[0] <= '9' && *end == 0 && !errno, "invalid integer");
    return value;
}
static uint64_t clock_ns(void) {
    struct timespec t;
    check(clock_gettime(CLOCK_MONOTONIC, &t) == 0, "monotonic clock");
    return (uint64_t)t.tv_sec*NS + (uint64_t)t.tv_nsec;
}
static double receiver_cpu(void) {
    struct timespec t;
    check(clock_gettime(CLOCK_PROCESS_CPUTIME_ID, &t) == 0, "receiver CPU clock");
    return (double)t.tv_sec + (double)t.tv_nsec / 1e9;
}
static uint64_t read64(const unsigned char *p) {
    uint64_t v = 0;
    for (int i=0; i<8; ++i) v = (v << 8) | p[i];
    return v;
}
static void put64(unsigned char *p, uint64_t v) {
    for (int i=7; i>=0; --i) { p[i] = (unsigned char)v; v >>= 8; }
}
static void verify_tap(int fd, const char *name, const struct stat *ns) {
    struct ifreq info = {0};
    struct stat devns;
    check(ioctl(fd, TUNGETIFF, &info) == 0 && strcmp(info.ifr_name, name) == 0 &&
          (info.ifr_flags & (IFF_TUN | IFF_TAP | IFF_NO_PI)) == (IFF_TAP | IFF_NO_PI), "unexpected TAP FD");
    int nsfd = ioctl(fd, TUNGETDEVNETNS);
    check(nsfd >= 0 && fstat(nsfd, &devns) == 0 && ns->st_dev == devns.st_dev && ns->st_ino == devns.st_ino,
          "TAP belongs to a different namespace");
    close(nsfd);
}
static void verify_fixture(int sock, int in, int out) {
    struct stat ns, init;
    check(stat("/proc/self/ns/net", &ns) == 0 && stat("/proc/1/ns/net", &init) == 0 &&
          (ns.st_dev != init.st_dev || ns.st_ino != init.st_ino), "must be outside the initial namespace");
    verify_tap(in, "tap-qin", &ns);
    verify_tap(out, "tap-qout", &ns);
    DIR *dir = opendir("/sys/class/net");
    check(dir != NULL, "fixture sysfs");
    struct dirent *entry;
    int count = 0;
    while ((entry = readdir(dir))) {
        const char *n = entry->d_name;
        if (n[0] == '.') continue;
        check(!strcmp(n,"lo") || !strcmp(n,"qbridge") || !strcmp(n,"tap-qin") || !strcmp(n,"tap-qout"),
              "outside interface present");
        ++count;
    }
    closedir(dir);
    check(count == 4, "incomplete fixture");
    int kind = 0;
    socklen_t len = sizeof(kind);
    struct sockaddr_un here, peer;
    socklen_t a = sizeof(here), b = sizeof(peer);
    check(getsockopt(sock,SOL_SOCKET,SO_TYPE,&kind,&len) == 0 && kind == SOCK_DGRAM &&
          getsockname(sock,(struct sockaddr *)&here,&a) == 0 && getpeername(sock,(struct sockaddr *)&peer,&b) == 0 &&
          here.sun_family == AF_UNIX && peer.sun_family == AF_UNIX && a == offsetof(struct sockaddr_un,sun_path) &&
          b == offsetof(struct sockaddr_un,sun_path), "requires an unnamed connected Unix datagram socketpair");
    check(setgroups(0, NULL) == 0 && setgid(65534) == 0 && setuid(65534) == 0, "drop privileges");
    check(geteuid() == 65534 && getegid() == 65534, "UID/GID change unconfirmed");
}
static int take(int fd, unsigned char *buf, size_t cap) {
    ssize_t n = read(fd,buf,cap);
    if (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK || errno == EINTR)) return 0;
    check(n > 0, "datagram read");
    return (int)n;
}
struct input_batch {
    struct mmsghdr messages[BATCH];
    struct iovec buffers[BATCH];
    unsigned char frames[BATCH][SIZE+1];
};
static int copy_ingress(int sock, int in, uint64_t start, uint64_t seconds, struct observations *s,
                        struct input_batch *batch) {
    int total = recvmmsg(sock,batch->messages,BATCH,MSG_DONTWAIT,NULL);
    if (total < 0 && (errno == EAGAIN || errno == EWOULDBLOCK || errno == EINTR)) return 0;
    check(total > 0,"socketpair batch read");
    for (int i=0; i<total; ++i) {
        unsigned char *frame = batch->frames[i];
        unsigned int n = batch->messages[i].msg_len;
        check(s->bg_in < (seconds*125000+11)/12, "fixture input count limit");
        check(n == SIZE && !memcmp(frame,bg_mac,12) && !memcmp(frame+12,"\x81\0\0\0\x88\xb5GNS3",10) &&
              read64(frame+22) == s->bg_in+1, "unexpected background identity or sequence");
        uint64_t stamp = read64(frame+30);
        check(stamp >= start && (stamp-start)/NS < seconds, "incorrect source timestamp");
        ++s->src[(stamp-start)/NS];
        uint64_t sample = (s->bg_in % 64 == 0) ? clock_ns() : 0;
        check(write(in,frame,SIZE) == SIZE, "short input TAP write");
        ++s->bg_in;
        uint64_t now = clock_ns();
        if (sample) {
            ++s->sampled_writes;
            if (now-sample > s->write_max) s->write_max = now-sample;
        }
        check(now >= stamp, "source/receiver clock inversion");
        uint64_t delay = now-stamp;
        if (delay > s->handoff_max) s->handoff_max = delay;
        size_t bin = 0;
        while (bin < sizeof(handoff_bounds)/sizeof(handoff_bounds[0]) && delay > handoff_bounds[bin]) ++bin;
        ++s->handoff_bins[bin];
        if (now < start) ++s->early;
        else if ((now-start)/NS >= seconds) ++s->late;
        else ++s->in[(now-start)/NS];
    }
    return total;
}
static void drain_output(int out, uint64_t start, uint64_t seconds, struct observations *s) {
    unsigned char frame[2048];
    for (int i=0; i<32; ++i) {
        int n = take(out,frame,sizeof(frame));
        if (!n) return;
        int payload = n >= 38 && frame[12] == 0x81 && !frame[13] ? 18 : 14;
        check(n >= payload+20 && frame[payload-2] == 0x88 && frame[payload-1] == 0xb5, "unexpected output frame");
        uint64_t seq = read64(frame+payload+4);
        if (!memcmp(frame,bg_mac,12) && !memcmp(frame+payload,"GNS3",4)) {
            check(seq > s->last_bg, "background reordered or duplicated");
            s->last_bg = seq;
            ++s->bg_out;
        } else {
            check(!memcmp(frame,marker_mac,12) && !memcmp(frame+payload,"QMRK",4) && s->got < MAXMARK,
                  "unexpected output marker");
            s->received[s->got++] = seq;
        }
        uint64_t now = clock_ns();
        if (now >= start && (now-start)/NS < seconds) {
            s->out_bytes[(now-start)/NS] += (uint64_t)n;
            ++s->out_pkts[(now-start)/NS];
        }
    }
}
struct output_task {
    int fd, cpu;
    uint64_t start, seconds;
    struct observations data;
};
static void pin_here(int cpu) {
    cpu_set_t mask, actual;
    check(cpu >= 0 && cpu < CPU_SETSIZE, "unsupported CPU");
    CPU_ZERO(&mask);
    CPU_SET(cpu,&mask);
    check(!pthread_setaffinity_np(pthread_self(),sizeof(mask),&mask) &&
          !pthread_getaffinity_np(pthread_self(),sizeof(actual),&actual) && CPU_EQUAL(&actual,&mask),
          "thread CPU affinity differs");
}
struct marker_task {
    int fd, cpu, pcp;
    uint64_t start, seconds, sent;
};
static void *marker_timer(void *arg) {
    struct marker_task *task = arg;
    pin_here(task->cpu);
    unsigned char frame[LONG_MARK] = {0};
    memcpy(frame,marker_mac,12);
    frame[12]=0x81; frame[14]=(unsigned char)(task->pcp << 5); frame[16]=0x88; frame[17]=0xb5;
    memcpy(frame+18,"QMRK",4);
    uint64_t end = task->start + task->seconds*NS;
    uint64_t planned = (task->seconds*NS-1)/PERIOD;
    for (uint64_t slot=1; slot <= planned; ++slot) {
        uint64_t deadline = task->start+slot*PERIOD;
        struct timespec when = {.tv_sec=(time_t)(deadline/NS),.tv_nsec=(long)(deadline%NS)};
        int rc;
        do { rc=clock_nanosleep(CLOCK_MONOTONIC,TIMER_ABSTIME,&when,NULL); } while (rc == EINTR);
        check(rc == 0, "marker timer");
        uint64_t stamp = clock_ns();
        if (stamp >= end) break;
        check(stamp >= deadline, "marker clock moved backward");
        // Emit at most once in the current scheduled slot. There are no catch-up bursts.
        slot = (stamp-task->start)/PERIOD;
        put64(frame+22,++task->sent);
        put64(frame+30,stamp);
        put64(frame+38,slot);
        ssize_t length = task->sent % 2 ? SHORT_MARK : LONG_MARK;
        check(write(task->fd,frame,(size_t)length) == length, "short marker write");
    }
    return NULL;
}
static void *output_reader(void *arg) {
    struct output_task *task = arg;
    pin_here(task->cpu);
    struct pollfd fd = {.fd=task->fd,.events=POLLIN};
    uint64_t limit = task->start + task->seconds*NS + NS/2;
    while (clock_ns() < limit) {
        int ready = poll(&fd,1,3);
        if (ready < 0 && errno == EINTR) continue;
        check(ready >= 0,"private output poll");
        if (fd.revents & POLLIN) drain_output(fd.fd,task->start,task->seconds,&task->data);
    }
    return NULL;
}
static void array(const char *name, const uint64_t *arr, uint64_t count) {
    printf(",\"%s\":[",name);
    for (uint64_t i=0;i<count;++i) printf("%s%" PRIu64, i?",":"", arr[i]);
    putchar(']');
}
int main(int argc, char **argv) {
    check(argc == 10, "expected socketpair FD, two TAP FDs, start ns, duration, marker PCP and three receiver CPUs");
    int sock = (int)number(argv[1]), in = (int)number(argv[2]), out = (int)number(argv[3]);
    uint64_t start = number(argv[4]), seconds = number(argv[5]), pcp = number(argv[6]);
    int cpu_in = (int)number(argv[7]), cpu_out = (int)number(argv[8]), cpu_marker = (int)number(argv[9]);
    check(cpu_in != cpu_out && cpu_in != cpu_marker && cpu_out != cpu_marker, "distinct receiver CPU affinities required");
    check((seconds == 2 || seconds == MAXSEC) && (pcp == 0 || pcp == 4) &&
          sock >= 3 && in >= 3 && out >= 3 && sock != in && in != out && sock != out, "unsupported fixture");
    verify_fixture(sock,in,out);
    double cpu_start = receiver_cpu();
    uint64_t now = clock_ns(), end = start+seconds*NS;
    check(now >= start && now-start < NS/2, "source epoch too old");
    struct input_batch batch = {0};
    for (int i=0; i<BATCH; ++i) {
        batch.buffers[i].iov_base = batch.frames[i];
        batch.buffers[i].iov_len = sizeof(batch.frames[i]);
        batch.messages[i].msg_hdr.msg_iov = &batch.buffers[i];
        batch.messages[i].msg_hdr.msg_iovlen = 1;
    }
    struct observations s = {0};
    struct output_task receiver = {.fd=out,.cpu=cpu_out,.start=start,.seconds=seconds};
    struct marker_task markers = {.fd=in,.cpu=cpu_marker,.pcp=(int)pcp,.start=start,.seconds=seconds};
    pthread_t reader, timer;
    check(pthread_create(&reader,NULL,output_reader,&receiver) == 0, "private output reader thread");
    check(pthread_create(&timer,NULL,marker_timer,&markers) == 0, "private marker timer thread");
    pin_here(cpu_in);
    struct pollfd input = {.fd=sock,.events=POLLIN};
    while (clock_ns() < end+NS/3) {
        int received = 0;
        for (int i=0; i<MAX_BATCHES; ++i) {
            received = copy_ingress(sock,in,start,seconds,&s,&batch);
            if (received < BATCH) break;
        }
        if (received == BATCH) continue;
        struct timespec timeout = {.tv_nsec=2000000};
        int rc = ppoll(&input,1,&timeout,NULL);
        if (rc < 0 && errno == EINTR) continue;
        check(rc >= 0 && !(input.revents & (POLLERR | POLLNVAL)), "socketpair readiness poll");
    }
    check(pthread_join(timer,NULL) == 0, "join private marker timer");
    check(pthread_join(reader,NULL) == 0, "join private output reader");
    uint64_t slots = (seconds*NS-1)/PERIOD;
    printf("{\"receiver_input_cpu\":%d,\"receiver_output_cpu\":%d,\"marker_timer_cpu\":%d"
           ",\"marker_scheduled_slots\":%" PRIu64 ",\"handoff_max_ns\":%" PRIu64
           ",\"tap_write_max_ns_one_in_64\":%" PRIu64 ",\"tap_write_samples\":%" PRIu64
           ",\"receiver_cpu_s\":%.9f,\"bg_input_packets\":%" PRIu64 ",\"bg_output_packets\":%" PRIu64
           ",\"ingress_before_window\":%" PRIu64 ",\"ingress_after_window\":%" PRIu64
           ",\"marker_in\":%" PRIu64 ",\"marker_slots_skipped\":%" PRIu64,
           cpu_in,cpu_out,cpu_marker,slots,s.handoff_max,s.write_max,s.sampled_writes,
           receiver_cpu()-cpu_start,s.bg_in,receiver.data.bg_out,s.early,s.late,markers.sent,slots-markers.sent);
    array("handoff_bin_upper_ns",handoff_bounds,sizeof(handoff_bounds)/sizeof(handoff_bounds[0]));
    array("handoff_bin_packets",s.handoff_bins,sizeof(s.handoff_bins)/sizeof(s.handoff_bins[0]));
    array("source_timestamp_packets_per_second",s.src,seconds);
    array("ingress_packets_per_second",s.in,seconds);
    array("output_bytes_per_second",receiver.data.out_bytes,seconds);
    array("output_packets_per_second",receiver.data.out_pkts,seconds);
    array("marker_out_sequence",receiver.data.received,receiver.data.got);
    puts("}");
    return 0;
}
