#define _POSIX_C_SOURCE 200809L
#include "subscriber_manager.h"
#include "device_log.h"
#include "hal_ethernet.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <math.h>
#include <unistd.h>
#include <errno.h>
#include <linux/if_ether.h>
#include <linux/sock_diag.h>
#include <sys/socket.h>
#include <asm/socket.h>
static uint64_t rx_now(void) {
    struct timespec t;if(clock_gettime(CLOCK_MONOTONIC,&t))return 0;
    return (uint64_t)t.tv_sec*1000+(uint64_t)t.tv_nsec/1000000;
}
static const char *phase_name(RxPhase p) {
    switch(p){case RX_WAITING:return "WAITING";case RX_ACTIVE:return "ACTIVE";case RX_EXPIRED:return "EXPIRED";}return "UNKNOWN";
}
static void event(SubscriptionRuntime *s,const char *name,const char *detail,uint32_t st,uint32_t sq) {
    device_log_rt(name,s->config->stream_id,rx_now(),(int64_t)s->epoch,true,st,sq,"%s",detail);
}
static void reject(SubscriptionRuntime *s,const char *why,uint32_t st,uint32_t sq) {s->rejected++;event(s,"MESSAGE_REJECTED",why,st,sq);}
static bool decode_dataset(const StreamConfig *c,MmsValue *values,SignalValue *out) {
    if(!values||MmsValue_getType(values)!=MMS_ARRAY||MmsValue_getArraySize(values)!=c->signal_count)return false;
    for(size_t i=0;i<c->signal_count;i++) {
        MmsValue *v=MmsValue_getElement(values,(int)i);if(!v)return false;
        MmsType type=MmsValue_getType(v);
        switch(c->signals[i].type) {
            case SIGNAL_BOOLEAN:
                if(type!=MMS_BOOLEAN)return false;
                out[i].boolean=MmsValue_getBoolean(v);
                break;
            case SIGNAL_INT32: {
                if(type!=MMS_INTEGER)return false;
                int64_t n=MmsValue_toInt64(v);if(n<INT32_MIN||n>INT32_MAX)return false;
                out[i].integer=(int32_t)n;break;
            }
            case SIGNAL_FLOAT32: {
                if(type!=MMS_FLOAT)return false;
                double n=MmsValue_toDouble(v);if(!isfinite(n)||n < -3.4028234663852886e38||n>3.4028234663852886e38)return false;
                out[i].real=(float)n;break;
            }
            case SIGNAL_QUALITY:
                if (type != MMS_BIT_STRING || MmsValue_getBitStringSize(v) != DEVICE_QUALITY_BITS) return false;
                out[i].quality = (uint16_t)MmsValue_getBitStringAsInteger(v);
                break;
            case SIGNAL_UTC_TIME:
                if (type != MMS_UTC_TIME) return false;
                memcpy(out[i].utc_time, MmsValue_getUtcTimeBuffer(v), sizeof(out[i].utc_time));
                break;
        }
    }return true;
}
static bool same_dataset(const StreamConfig *config, const SignalValue *first, const SignalValue *second)
{
    for (size_t i = 0; i < config->signal_count; i++) {
        if (!signal_values_equal(config->signals[i].type, first[i], second[i])) return false;
    }
    return true;
}
static void listener(GooseSubscriber sub,void *parameter) {
    SubscriptionRuntime *s=parameter;const StreamConfig *c=s->config;
    uint64_t callback_ns = s->owner->log_accepted_frames ? device_log_monotonic_ns() : 0;
    uint32_t st=GooseSubscriber_getStNum(sub),sq=GooseSubscriber_getSqNum(sub);
    s->received++;event(s,"MESSAGE_RECEIVED","stage=library_callback",st,sq);
    bool tagged=GooseSubscriber_isVlanSet(sub);
    uint16_t vid=GooseSubscriber_getVlanId(sub);
    unsigned pcp=GooseSubscriber_getVlanPrio(sub);
    if(tagged!=c->vlan_enabled || (tagged && vid!=c->vid)){
        reject(s,"reason=vlan",st,sq);return;
    }
    /* The decoder owns BER validation. Freshness and sequence belong to this
       subscription so recovery does not need to reopen a socket or allocate. */
    if(GooseSubscriber_getParseError(sub)!=GOOSE_PARSE_ERROR_NO_ERROR){reject(s,"reason=library_invalid",st,sq);return;}
    if(GooseSubscriber_isTest(sub)||GooseSubscriber_needsCommission(sub)){reject(s,"reason=test_or_ndsCom",st,sq);return;}
    if(GooseSubscriber_getConfRev(sub)!=c->conf_rev){reject(s,"reason=confRev",st,sq);return;}
    const char *ds=GooseSubscriber_getDataSet(sub),*goid=GooseSubscriber_getGoId(sub);
    if(!ds||!goid||strcmp(ds,c->dataset_ref)||strcmp(goid,c->go_id)){reject(s,"reason=references",st,sq);return;}
    uint32_t tal=GooseSubscriber_getTimeAllowedToLive(sub);if(!tal){reject(s,"reason=zero_TAL",st,sq);return;}
    MmsValue *values=GooseSubscriber_getDataSetValues(sub);
    SignalValue decoded[DEVICE_MAX_SIGNALS]={0};
    if(!decode_dataset(c,values,decoded)){reject(s,"reason=dataset",st,sq);return;}
    uint64_t stamp=GooseSubscriber_getTimestamp(sub);
    bool same=s->has_value&&st==s->last_st&&stamp==s->last_timestamp;
    if(same&&!same_dataset(c,s->last_accepted,decoded)){reject(s,"reason=inconsistent_state_identity",st,sq);return;}
    bool rollover=s->last_sq==UINT32_MAX&&sq==1;
    if(s->freshness.phase==RX_ACTIVE&&same&&sq<=s->last_sq&&!rollover){reject(s,"reason=nonincreasing_sequence",st,sq);return;}
    uint64_t now=rx_now();if(!now){s->owner->fatal=true;return;}
    uint64_t before_ns = s->owner->log_accepted_frames ? device_log_monotonic_ns() : 0;
    RxPhase old=rx_accept(&s->freshness,now,tal);
    if(!same) {
        memcpy(s->last_accepted,decoded,c->signal_count*sizeof(*decoded));
        s->has_value=true;s->last_st=st;s->last_timestamp=stamp;s->accepted++;
    }
    s->last_sq=sq;
    uint64_t after_ns = s->owner->log_accepted_frames ? device_log_monotonic_ns() : 0;
    if(old==RX_WAITING)event(s,"SUBSCRIPTION_ACTIVATED","",st,sq);
    else if(old==RX_EXPIRED)event(s,"SUBSCRIPTION_RECOVERED","policy=resync_after_expiry",st,sq);
    if(!same) {
        device_log_dataset("STATE_ACCEPTED",c,now,(int64_t)s->epoch,st,sq,decoded);
    }
    if (s->owner->log_accepted_frames) {
        device_log_rt("RX_FRAME_ACCEPTED", c->stream_id, now, (int64_t)s->epoch,
                    true, st, sq, "tal_ms=%u accept_before_ns=%llu accept_after_ns=%llu socket_read_ns=%llu callback_ns=%llu vlan_tagged=%u vid=%u pcp=%u", tal,
                    (unsigned long long)before_ns, (unsigned long long)after_ns,
                    (unsigned long long)s->socket_read_ns, (unsigned long long)callback_ns,
                    tagged ? 1u : 0u, (unsigned)vid, pcp);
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
        switch(c->signals[i].type) {
            case SIGNAL_BOOLEAN: v=MmsValue_newBoolean(false); break;
            case SIGNAL_INT32: v=MmsValue_newInteger(32); break;
            case SIGNAL_FLOAT32: v=MmsValue_newFloat(0.0f); break;
            case SIGNAL_QUALITY: v=MmsValue_newBitString(DEVICE_QUALITY_BITS); break;
            case SIGNAL_UTC_TIME: v=MmsValue_newUtcTime(0); break;
        }
        if(!v){close_slot(s);return false;}MmsValue_setElement(s->decode_values,(int)i,v);
    }
    s->receiver=GooseReceiver_create();if(!s->receiver){close_slot(s);return false;}
    GooseReceiver_setInterfaceId(s->receiver,s->owner->config->interface_name);
    s->subscriber=GooseSubscriber_create((char*)c->gocb_ref,s->decode_values);
    if(!s->subscriber){close_slot(s);return false;}
    GooseSubscriber_setDstMac(s->subscriber,(uint8_t*)c->destination_mac);GooseSubscriber_setAppId(s->subscriber,c->appid);
    GooseSubscriber_setListener(s->subscriber,listener,s);GooseReceiver_addSubscriber(s->receiver,s->subscriber);
    EthernetSocket socket=GooseReceiver_startThreadless(s->receiver);
    if(!socket){close_slot(s);return false;}
    s->started=true;
    s->fd=Ethernet_getSocketFd(socket);
    if(s->fd<0){close_slot(s);return false;}
    return true;
}
void subscriber_manager_free(SubscriberManager *m) {
    if(!m)return;
    if(m->items)for(size_t i=0;i<m->count;i++)close_slot(&m->items[i]);
    free(m->items);memset(m,0,sizeof(*m));
}
bool subscriber_manager_init(SubscriberManager *m,const DeviceConfig *config,char *error,size_t size) {
    if(!m||!config){snprintf(error,size,"null manager/config");return false;}
    m->config=config;m->count=config->subscription_count;
    const char *live_rx = getenv("GOOSE_LIVE_RX");
    m->log_accepted_frames = live_rx && strcmp(live_rx, "1") == 0;
    snprintf(m->run_id,sizeof(m->run_id),"%s",device_log_run());
    if(!m->count)return true;
    m->items=calloc(m->count,sizeof(*m->items));if(!m->items){snprintf(error,size,"allocation failed");return false;}
    for(size_t i=0;i<m->count;i++) {
        SubscriptionRuntime *s=&m->items[i];s->owner=m;s->config=&config->subscriptions[i];
        if(!open_slot(s)){snprintf(error,size,"receiver creation failed: %s",s->config->stream_id);subscriber_manager_free(m);return false;}
        device_log_event("SUBSCRIPTION_WAITING",s->config->stream_id,rx_now(),(int64_t)s->epoch,
                         false,0,0,"no_accepted_value");
    }return true;
}
static bool read_one_frame(void *context)
{
    SubscriptionRuntime *s=context;
    if (s->owner->fatal) return false;
    bool decoded;
    do {
        errno=0;
        decoded=GooseReceiver_tickWithTimestamp(s->receiver,
                    s->owner->log_accepted_frames ? &s->socket_read_ns : NULL);
    } while (!decoded && errno==EINTR);
    /* A rejected truncated datagram also consumed one FIFO slot. */
    if (decoded || errno==0) return true;
    if (errno!=EAGAIN && errno!=EWOULDBLOCK) s->owner->fatal=true;
    return false;
}
static uint32_t queued_frame_bound(void *context)
{
    SubscriptionRuntime *s=context;
    uint32_t memory[SK_MEMINFO_VARS];
    socklen_t size=sizeof(memory);
    if (getsockopt(s->fd, SOL_SOCKET, SO_MEMINFO, memory, &size) ||
        size < (SK_MEMINFO_RMEM_ALLOC+1)*sizeof(*memory)) {
        s->owner->fatal=true;
        return 0;
    }
    /* AF_PACKET charges the skb allocation to sk_rmem_alloc before queueing.
     * Our Ethernet filter requires at least ETH_HLEN bytes per queued frame.
     * Dividing by the header yields an upper bound independent of frame sizes. */
    return memory[SK_MEMINFO_RMEM_ALLOC] / ETH_HLEN;
}
bool subscriber_manager_tick(SubscriberManager *m,const struct pollfd *ready,uint64_t now,char *error,size_t size) {
    for(size_t i=0;i<m->count;i++) {
        SubscriptionRuntime *s=&m->items[i];
        if(ready[i].revents&(POLLERR|POLLHUP|POLLNVAL)){snprintf(error,size,"receiver socket failed: %s",s->config->stream_id);return false;}
        bool expired=rx_supervise_tick(&s->freshness,now,(ready[i].revents&POLLIN)!=0,
                                       read_one_frame,queued_frame_bound,s);
        if(m->fatal){snprintf(error,size,"fatal callback error");return false;}
        if(expired) {
            device_log_dataset("SUBSCRIPTION_EXPIRED",s->config,now,(int64_t)s->epoch,
                               s->last_st,s->last_sq,s->last_accepted);
            s->epoch++;
            event(s,"RECEIVER_REARMED","scope=one_subscription preserve_last_value reset_application_sequence",s->last_st,s->last_sq);
        }
    }return true;
}
uint64_t subscriber_manager_deadline(const SubscriberManager *m)
{
    uint64_t earliest = 0;
    for(size_t i=0;i<m->count;i++) {
        const RxFreshness *freshness=&m->items[i].freshness;
        if(freshness->phase==RX_ACTIVE && (!earliest || freshness->deadline<earliest))
            earliest=freshness->deadline;
    }
    return earliest*1000000;
}
void subscriber_manager_summary(const SubscriberManager *m) {
    for(size_t i=0;i<m->count;i++) {
        const SubscriptionRuntime *s=&m->items[i];
        device_logf("SUBSCRIPTION_SUMMARY",s->config->stream_id,rx_now(),(int64_t)s->epoch,s->has_value,s->last_st,s->last_sq,
            "received=%llu state_accepted=%llu rejected=%llu phase=%s",(unsigned long long)s->received,(unsigned long long)s->accepted,(unsigned long long)s->rejected,phase_name(s->freshness.phase));
    }
}
