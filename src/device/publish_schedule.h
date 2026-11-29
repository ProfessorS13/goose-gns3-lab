#ifndef PUBLISH_SCHEDULE_H
#define PUBLISH_SCHEDULE_H
#include <stdint.h>
#include <stddef.h>
typedef struct {uint64_t next_due_ns;size_t interval_index;} PublishSchedule;
static inline void publish_schedule_reset(PublishSchedule *s,uint64_t now_ns) {s->next_due_ns=now_ns;s->interval_index=0;}
static inline void publish_schedule_after_send(PublishSchedule *s,uint64_t after,const uint32_t *intervals,size_t count,uint32_t steady) {
    uint32_t delta=steady;
    if(s->interval_index<count) delta=intervals[s->interval_index++];
    s->next_due_ns=after+(uint64_t)delta*1000000;
}
#endif
