#ifndef SUBSCRIBE_FRESHNESS_H
#define SUBSCRIBE_FRESHNESS_H
#include <stdbool.h>
#include <stdint.h>
typedef enum {RX_WAITING,RX_ACTIVE,RX_EXPIRED} RxPhase;
typedef struct {RxPhase phase;uint64_t deadline;} RxFreshness;
static inline bool rx_expire(RxFreshness *s,uint64_t now) {
    if(s->phase==RX_ACTIVE&&now>=s->deadline){s->phase=RX_EXPIRED;return true;}return false;
}
static inline RxPhase rx_accept(RxFreshness *s,uint64_t now,uint32_t tal) {
    RxPhase old=s->phase;s->phase=RX_ACTIVE;s->deadline=now+(uint64_t)tal;return old;
}
#endif
