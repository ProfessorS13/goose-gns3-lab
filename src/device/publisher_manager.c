#define _POSIX_C_SOURCE 200809L
#include "publisher_manager.h"
#include "device_log.h"
#include "mms_value.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
static LinkedList build_dataset(PublicationRuntime *p)
{
    const StreamConfig *config = p->config;
    LinkedList head = LinkedList_create();
    if (!head) return NULL;
    LinkedList tail = head;
    for (size_t i = 0; i < config->signal_count; i++) {
        MmsValue *value = NULL;
        switch (config->signals[i].type) {
            case SIGNAL_BOOLEAN: value = MmsValue_newBoolean(p->current[i].boolean); break;
            case SIGNAL_INT32:
                value = MmsValue_newInteger(32);
                if (value) MmsValue_setInt32(value, p->current[i].integer);
                break;
            case SIGNAL_FLOAT32: value = MmsValue_newFloat(p->current[i].real); break;
            case SIGNAL_QUALITY:
                value = MmsValue_newBitString(DEVICE_QUALITY_BITS);
                if (value) MmsValue_setBitStringFromInteger(value, p->current[i].quality);
                break;
            case SIGNAL_UTC_TIME:
                value = MmsValue_newUtcTime(0);
                if (value) MmsValue_setUtcTimeByBuffer(value, p->current[i].utc_time);
                break;
        }
        p->elements[i] = value;
        if (value) tail = LinkedList_insertAfter(tail, value);
        if (!value || !tail) {
            if (value) MmsValue_delete(value);
            LinkedList_destroyDeep(head, (LinkedListValueDeleteFunction)MmsValue_delete);
            return NULL;
        }
    }
    return head;
}

bool publisher_replace_dataset(PublicationRuntime *p, const SignalValue *candidate, uint64_t now,
                               DatasetApplyTime *timing)
{
    size_t count = p->config->signal_count;
    size_t i = 0;
    while (i < count && signal_values_equal(p->config->signals[i].type, p->current[i], candidate[i])) i++;
    if (i == count) return true;
    if (p->revision == UINT32_MAX) return false;
    /* This thread owns the encoder, values and snapshots. The whole update
       becomes visible together before a publish or a control reply. */
    timing->before_ns = device_log_monotonic_ns();
    for (; i < count; i++) {
        switch (p->config->signals[i].type) {
            case SIGNAL_BOOLEAN: MmsValue_setBoolean(p->elements[i], candidate[i].boolean); break;
            case SIGNAL_INT32: MmsValue_setInt32(p->elements[i], candidate[i].integer); break;
            case SIGNAL_FLOAT32: MmsValue_setFloat(p->elements[i], candidate[i].real); break;
            case SIGNAL_QUALITY: MmsValue_setBitStringFromInteger(p->elements[i], candidate[i].quality); break;
            case SIGNAL_UTC_TIME: MmsValue_setUtcTimeByBuffer(p->elements[i], candidate[i].utc_time); break;
        }
    }
    memcpy(p->current, candidate, count * sizeof(*candidate));
    p->revision++;
    GoosePublisher_increaseStNum(p->publisher);
    publish_schedule_reset(&p->schedule, now);
    timing->after_ns = device_log_monotonic_ns();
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
        p->values=build_dataset(p);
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

bool publisher_manager_quiesce(PublisherManager *m)
{
    if (!m->quiesce_before_ns) {
        m->quiesce_before_ns = device_log_monotonic_ns();
        if (!m->quiesce_before_ns) return false;
        m->quiesce_after_ns = device_log_monotonic_ns();
    }
    return m->quiesce_after_ns >= m->quiesce_before_ns;
}

bool publisher_manager_tick(PublisherManager *m,uint64_t now,char *error,size_t size) {
    if (m->quiesce_before_ns) return true;
    for(size_t i=0;i<m->count;i++) {
        PublicationRuntime *p=&m->items[i];const StreamConfig *s=p->config;
        if(now<p->schedule.next_due_ns) continue;
        uint32_t st, sq;
        GoosePublisher_getSequence(p->publisher, &st, &sq);
        uint64_t before=device_log_monotonic_ns();
        if(!before) {snprintf(error,size,"monotonic clock failed");return false;}
        int rc=GoosePublisher_publish(p->publisher,p->values);p->attempts++;
        uint64_t after=device_log_monotonic_ns();
        device_log_rt("PUBLISH_ATTEMPT",s->stream_id,before/1000000,-1,true,st,sq,
                      "attempt=%llu rc=%d revision=%u send_before_ns=%llu send_after_ns=%llu",
                      (unsigned long long)p->attempts,rc,p->revision,
                      (unsigned long long)before,(unsigned long long)after);
        if(rc<0) {snprintf(error,size,"publish failed: %s",s->stream_id);return false;}
        if(!after) {snprintf(error,size,"monotonic clock failed");return false;}
        publish_schedule_after_send(&p->schedule,after,s->retransmission_intervals_ms,s->interval_count,s->steady_interval_ms);
    }
    return true;
}

uint64_t publisher_manager_deadline(const PublisherManager *m)
{
    if (m->quiesce_before_ns) return 0;
    uint64_t earliest = 0;
    for (size_t i = 0; i < m->count; i++) {
        uint64_t due = m->items[i].schedule.next_due_ns;
        if (!earliest || due < earliest) earliest = due;
    }
    return earliest;
}
