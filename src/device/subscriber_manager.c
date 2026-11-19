#define _POSIX_C_SOURCE 200809L
#include "subscriber_manager.h"
#include "device_log.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <math.h>
#include <unistd.h>
static uint64_t rx_now(void) {
    struct timespec t;if(clock_gettime(CLOCK_MONOTONIC,&t))return 0;
    return (uint64_t)t.tv_sec*1000+(uint64_t)t.tv_nsec/1000000;
}
static const char *phase_name(RxPhase p) {
    switch(p){case RX_WAITING:return "WAITING";case RX_ACTIVE:return "ACTIVE";case RX_EXPIRED:return "EXPIRED";}return "UNKNOWN";
}
static void event(SubscriptionRuntime *s,const char *name,const char *detail,uint32_t st,uint32_t sq) {
    bool sequence=strcmp(name,"SUBSCRIPTION_WAITING")!=0;
    device_log_event(name,s->config->stream_id,rx_now(),(int64_t)s->epoch,sequence,st,sq,detail);
}
static void reject(SubscriptionRuntime *s,const char *why,uint32_t st,uint32_t sq) {s->rejected++;event(s,"MESSAGE_REJECTED",why,st,sq);}
static bool values_valid(const StreamConfig *c,MmsValue *values) {
    if(!values||MmsValue_getType(values)!=MMS_ARRAY||MmsValue_getArraySize(values)!=c->signal_count)return false;
    for(size_t i=0;i<c->signal_count;i++) {
        MmsValue *v=MmsValue_getElement(values,(int)i);if(!v)return false;
        MmsType type=MmsValue_getType(v);
        switch(c->signals[i].type) {
            case SIGNAL_BOOLEAN:if(type!=MMS_BOOLEAN)return false;break;
            case SIGNAL_INT32: {
                if(type!=MMS_INTEGER)return false;
                int64_t n=MmsValue_toInt64(v);if(n<INT32_MIN||n>INT32_MAX)return false;break;
            }
            case SIGNAL_FLOAT32: {
                if(type!=MMS_FLOAT)return false;
                double n=MmsValue_toDouble(v);if(!isfinite(n)||n < -3.4028234663852886e38||n>3.4028234663852886e38)return false;break;
            }
        }
    }return true;
}
static void listener(GooseSubscriber sub,void *parameter) {
    SubscriptionRuntime *s=parameter;const StreamConfig *c=s->config;
    uint32_t st=GooseSubscriber_getStNum(sub),sq=GooseSubscriber_getSqNum(sub);
    s->received++;event(s,"MESSAGE_RECEIVED","stage=library_callback",st,sq);
    if(!GooseSubscriber_isValid(sub)){reject(s,"reason=library_invalid",st,sq);return;}
    if(GooseSubscriber_isTest(sub)||GooseSubscriber_needsCommission(sub)){reject(s,"reason=test_or_ndsCom",st,sq);return;}
    if(GooseSubscriber_getConfRev(sub)!=c->conf_rev){reject(s,"reason=confRev",st,sq);return;}
    const char *ds=GooseSubscriber_getDataSet(sub),*goid=GooseSubscriber_getGoId(sub);
    if(!ds||!goid||strcmp(ds,c->dataset_ref)||strcmp(goid,c->go_id)){reject(s,"reason=references",st,sq);return;}
    uint32_t tal=GooseSubscriber_getTimeAllowedToLive(sub);if(!tal){reject(s,"reason=zero_TAL",st,sq);return;}
    MmsValue *values=GooseSubscriber_getDataSetValues(sub);
    if(!values_valid(c,values)){reject(s,"reason=dataset",st,sq);return;}
    uint64_t stamp=GooseSubscriber_getTimestamp(sub);
    bool same=s->last_accepted&&st==s->last_st&&stamp==s->last_timestamp;
    if(same&&!MmsValue_equals(s->last_accepted,values)){reject(s,"reason=inconsistent_state_identity",st,sq);return;}
    if(s->freshness.phase==RX_ACTIVE&&same&&sq<=s->last_sq){reject(s,"reason=nonincreasing_sequence",st,sq);return;}
    MmsValue *copy=NULL;
    if(!same){copy=MmsValue_clone(values);if(!copy){event(s,"ERROR","reason=clone_allocation",st,sq);s->owner->fatal=true;return;}}
    uint64_t now=rx_now();if(!now){if(copy)MmsValue_delete(copy);s->owner->fatal=true;return;}
    RxPhase old=rx_accept(&s->freshness,now,tal);
    if(old==RX_WAITING)event(s,"SUBSCRIPTION_ACTIVATED","",st,sq);
    else if(old==RX_EXPIRED)event(s,"SUBSCRIPTION_RECOVERED","policy=resync_after_expiry",st,sq);
    if(!same) {
        if(s->last_accepted)MmsValue_delete(s->last_accepted);
        s->last_accepted=copy;s->last_st=st;s->last_timestamp=stamp;s->accepted++;
        char buf[2048];MmsValue_printToBuffer(copy,buf,sizeof(buf));event(s,"STATE_ACCEPTED",buf,st,sq);
    }
    s->last_sq=sq;
    if (s->owner->log_accepted_frames) {
        device_logf("RX_FRAME_ACCEPTED", c->stream_id, now, (int64_t)s->epoch,
                    true, st, sq, "tal_ms=%u", tal);
    }
}
static void close_slot(SubscriptionRuntime *s) {
    if(s->receiver){if(s->started)GooseReceiver_stopThreadless(s->receiver);GooseReceiver_destroy(s->receiver);}
    s->receiver=NULL;s->subscriber=NULL;s->started=false;
    if(s->decode_values)MmsValue_delete(s->decode_values);
    s->decode_values=NULL;
}
static bool open_slot(SubscriptionRuntime *s) {
    const StreamConfig *c=s->config;s->decode_values=MmsValue_createEmptyArray((int)c->signal_count);
    if(!s->decode_values)return false;
    for(size_t i=0;i<c->signal_count;i++) {
        MmsValue *v=NULL;
        switch(c->signals[i].type){case SIGNAL_BOOLEAN:v=MmsValue_newBoolean(false);break;case SIGNAL_INT32:v=MmsValue_newIntegerFromInt32(0);break;case SIGNAL_FLOAT32:v=MmsValue_newFloat(0.0f);break;}
        if(!v){close_slot(s);return false;}MmsValue_setElement(s->decode_values,(int)i,v);
    }
    s->receiver=GooseReceiver_create();if(!s->receiver){close_slot(s);return false;}
    GooseReceiver_setInterfaceId(s->receiver,s->owner->config->interface_name);
    s->subscriber=GooseSubscriber_create((char*)c->gocb_ref,s->decode_values);
    if(!s->subscriber){close_slot(s);return false;}
    GooseSubscriber_setDstMac(s->subscriber,(uint8_t*)c->destination_mac);GooseSubscriber_setAppId(s->subscriber,c->appid);
    GooseSubscriber_setListener(s->subscriber,listener,s);GooseReceiver_addSubscriber(s->receiver,s->subscriber);
    if(!GooseReceiver_startThreadless(s->receiver)){close_slot(s);return false;}
    s->started=true;return true;
}
void subscriber_manager_free(SubscriberManager *m) {
    if(!m)return;
    if(m->items)for(size_t i=0;i<m->count;i++){close_slot(&m->items[i]);if(m->items[i].last_accepted)MmsValue_delete(m->items[i].last_accepted);}
    free(m->items);memset(m,0,sizeof(*m));
}
bool subscriber_manager_init(SubscriberManager *m,const DeviceConfig *config,char *error,size_t size) {
    if(!m||!config){snprintf(error,size,"null manager/config");return false;}
    m->config=config;m->count=config->subscription_count;
    const char *live_rx = getenv("GOOSE_LIVE_RX");
    m->log_accepted_frames = live_rx && strcmp(live_rx, "1") == 0;
    snprintf(m->run_id,sizeof(m->run_id),"%s",device_log_run());
    if(!m->count)return true;
    for(size_t i=0;i<m->count;i++)if(config->subscriptions[i].vlan_enabled){snprintf(error,size,"tagged receive profile unsupported");return false;}
    m->items=calloc(m->count,sizeof(*m->items));if(!m->items){snprintf(error,size,"allocation failed");return false;}
    for(size_t i=0;i<m->count;i++) {
        SubscriptionRuntime *s=&m->items[i];s->owner=m;s->config=&config->subscriptions[i];
        if(!open_slot(s)){snprintf(error,size,"receiver creation failed: %s",s->config->stream_id);subscriber_manager_free(m);return false;}
        event(s,"SUBSCRIPTION_WAITING","no_accepted_value",0,0);
    }return true;
}
bool subscriber_manager_tick(SubscriberManager *m,uint64_t now,char *error,size_t size) {
    for(size_t i=0;i<m->count;i++) {
        SubscriptionRuntime *s=&m->items[i];
        if(rx_expire(&s->freshness,now)) {
            char buf[2048]="no_last_value";if(s->last_accepted)MmsValue_printToBuffer(s->last_accepted,buf,sizeof(buf));
            event(s,"SUBSCRIPTION_EXPIRED",buf,s->last_st,s->last_sq);close_slot(s);s->epoch++;
            if(!open_slot(s)){snprintf(error,size,"independent rearm failed: %s",s->config->stream_id);return false;}
            event(s,"RECEIVER_REARMED","scope=one_subscription preserve_last_value reset_library_sequence",s->last_st,s->last_sq);
        }
        GooseReceiver_tick(s->receiver);if(m->fatal){snprintf(error,size,"fatal callback error");return false;}
    }return true;
}
void subscriber_manager_summary(const SubscriberManager *m) {
    for(size_t i=0;i<m->count;i++) {
        const SubscriptionRuntime *s=&m->items[i];
        device_logf("SUBSCRIPTION_SUMMARY",s->config->stream_id,rx_now(),(int64_t)s->epoch,s->last_accepted!=NULL,s->last_st,s->last_sq,
            "received=%llu state_accepted=%llu rejected=%llu phase=%s",(unsigned long long)s->received,(unsigned long long)s->accepted,(unsigned long long)s->rejected,phase_name(s->freshness.phase));
    }
}
