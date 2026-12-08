#ifndef SUBSCRIBE_FRESHNESS_H
#define SUBSCRIBE_FRESHNESS_H
#include <stdbool.h>
#include <stdint.h>
typedef enum {RX_WAITING,RX_ACTIVE,RX_EXPIRED} RxPhase;
typedef struct {RxPhase phase;uint64_t deadline;uint32_t pending_at_deadline;} RxFreshness;
static inline bool rx_expire(RxFreshness *s,uint64_t now) {
    if(s->phase==RX_ACTIVE&&now>=s->deadline){s->phase=RX_EXPIRED;return true;}return false;
}
static inline RxPhase rx_accept(RxFreshness *s,uint64_t now,uint32_t tal) {
    RxPhase old=s->phase;s->phase=RX_ACTIVE;s->deadline=now+(uint64_t)tal;
    s->pending_at_deadline=0;return old;
}

/* poll() can return for the timer just before a packet arrives. Probe the
 * nonblocking socket even without POLLIN when an active deadline is due.
 * On an overdue full batch, snapshot a conservative bound on the remaining
 * FIFO. Packets arriving later cannot keep a stale subscription alive. */
#define RX_BATCH_FRAMES 32
static inline bool rx_supervise_tick(RxFreshness *s, uint64_t now, bool readable,
                                     bool (*read_one)(void *), uint32_t (*queue_bound)(void *),
                                     void *context)
{
    if (!readable && (s->phase != RX_ACTIVE || now < s->deadline)) return false;
    for (unsigned n = 0; n < RX_BATCH_FRAMES; n++) {
        if (!read_one(context)) return rx_expire(s, now);
        if (s->pending_at_deadline && --s->pending_at_deadline == 0) return rx_expire(s, now);
    }
    if (s->phase == RX_ACTIVE && now >= s->deadline && !s->pending_at_deadline) {
        s->pending_at_deadline = queue_bound(context);
        if (!s->pending_at_deadline) return rx_expire(s, now);
    }
    return false;
}
#endif
