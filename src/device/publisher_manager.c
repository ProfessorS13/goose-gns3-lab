#define _POSIX_C_SOURCE 200809L
#include "publisher_manager.h"
#include "device_log.h"
#include "mms_value.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

static uint64_t clock_ms(void) {
    struct timespec t;
    if(clock_gettime(CLOCK_MONOTONIC,&t)) return 0;
    return (uint64_t)t.tv_sec*1000+(uint64_t)t.tv_nsec/1000000;
}

static LinkedList build_dataset(const StreamConfig *config, const SignalValue *values)
{
    LinkedList head = LinkedList_create();
    if (!head) return NULL;
    LinkedList tail = head;
    for (size_t i = 0; i < config->signal_count; i++) {
        MmsValue *value = NULL;
        switch (config->signals[i].type) {
            case SIGNAL_BOOLEAN: value = MmsValue_newBoolean(values[i].boolean); break;
            case SIGNAL_INT32: value = MmsValue_newIntegerFromInt32(values[i].integer); break;
            case SIGNAL_FLOAT32: value = MmsValue_newFloat(values[i].real); break;
        }
        if (value) tail = LinkedList_insertAfter(tail, value);
        if (!value || !tail) {
            if (value) MmsValue_delete(value);
            LinkedList_destroyDeep(head, (LinkedListValueDeleteFunction)MmsValue_delete);
            return NULL;
        }
    }
    return head;
}

static bool same_value(SignalType type, SignalValue left, SignalValue right)
{
    switch (type) {
        case SIGNAL_BOOLEAN: return left.boolean == right.boolean;
        case SIGNAL_INT32: return left.integer == right.integer;
        case SIGNAL_FLOAT32: return memcmp(&left.real, &right.real, sizeof(float)) == 0;
    }
    return false;
}

bool publisher_replace_dataset(PublicationRuntime *p, const SignalValue *candidate, uint64_t now)
{
    size_t count = p->config->signal_count;
    size_t i = 0;
    while (i < count && same_value(p->config->signals[i].type, p->current[i], candidate[i])) i++;
    if (i == count) return true;
    if (p->revision == UINT32_MAX) return false;
    LinkedList replacement = build_dataset(p->config, candidate);
    if (!replacement) return false;

    LinkedList previous = p->values;
    p->values = replacement;
    memcpy(p->current, candidate, count * sizeof(*candidate));
    p->revision++;
    GoosePublisher_increaseStNum(p->publisher);
    publish_schedule_reset(&p->schedule, now);
    LinkedList_destroyDeep(previous, (LinkedListValueDeleteFunction)MmsValue_delete);
    return true;
}

void publisher_manager_free(PublisherManager *m) {
    if(!m) return;
    if(m->items) for(size_t i=0;i<m->count;i++) {
        if(m->items[i].publisher) GoosePublisher_destroy(m->items[i].publisher);
        if(m->items[i].values) LinkedList_destroyDeep(m->items[i].values,(LinkedListValueDeleteFunction)MmsValue_delete);
    }
    free(m->items);memset(m,0,sizeof(*m));
}
bool publisher_manager_init(PublisherManager *m,const DeviceConfig *config,uint64_t now,char *error,size_t size) {
    if(!m || !config) {snprintf(error,size,"null manager/config");return false;}
    m->config=config;m->count=config->publication_count;
    if(!m->count) return true;
    m->items=calloc(m->count,sizeof(*m->items));
    if(!m->items) {snprintf(error,size,"runtime allocation failed");publisher_manager_free(m);return false;}
    for(size_t i=0;i<m->count;i++) {
        PublicationRuntime *p=&m->items[i];p->config=&config->publications[i];
        for (size_t j = 0; j < p->config->signal_count; j++) p->current[j] = p->config->signals[j].initial;
        p->values=build_dataset(p->config,p->current);
        if(!p->values) {snprintf(error,size,"dataset allocation failed");publisher_manager_free(m);return false;}
        publish_schedule_reset(&p->schedule,now);
    }
    /* No publish occurs until every configured publisher has been created. */
    for(size_t i=0;i<m->count;i++) {
        PublicationRuntime *p=&m->items[i];const StreamConfig *s=p->config;
        CommParameters cp={0};cp.appId=s->appid;memcpy(cp.dstAddress,s->destination_mac,6);
        cp.vlanId=s->vid;cp.vlanPriority=s->pcp;
        p->publisher=GoosePublisher_createEx(&cp,config->interface_name,s->vlan_enabled);
        if(!p->publisher) {snprintf(error,size,"publisher creation failed: %s (interface/capabilities)",s->stream_id);publisher_manager_free(m);return false;}
        GoosePublisher_setGoCbRef(p->publisher,(char*)s->gocb_ref);
        GoosePublisher_setDataSetRef(p->publisher,(char*)s->dataset_ref);
        GoosePublisher_setGoID(p->publisher,(char*)s->go_id);
        GoosePublisher_setConfRev(p->publisher,s->conf_rev);
        GoosePublisher_setTimeAllowedToLive(p->publisher,s->tal_ms);
    }
    return true;
}
bool publisher_manager_tick(PublisherManager *m,uint64_t now,char *error,size_t size) {
    for(size_t i=0;i<m->count;i++) {
        PublicationRuntime *p=&m->items[i];const StreamConfig *s=p->config;
        if(now<p->schedule.next_due_ms) continue;
        int rc=GoosePublisher_publish(p->publisher,p->values);p->attempts++;
        uint64_t after=clock_ms();
        device_logf("PUBLISH_ATTEMPT",s->stream_id,now,-1,false,0,0,"attempt=%llu rc=%d",(unsigned long long)p->attempts,rc);
        if(rc<0) {snprintf(error,size,"publish failed: %s",s->stream_id);return false;}
        if(!after) {snprintf(error,size,"monotonic clock failed");return false;}
        publish_schedule_after_send(&p->schedule,after,s->retransmission_intervals_ms,s->interval_count,s->steady_interval_ms);
    }
    return true;
}
