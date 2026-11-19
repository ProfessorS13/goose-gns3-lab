#ifndef SUBSCRIBER_MANAGER_H
#define SUBSCRIBER_MANAGER_H
#include "device_config.h"
#include "subscribe_freshness.h"
#include "goose_receiver.h"
#include "goose_subscriber.h"
#include "mms_value.h"
typedef struct SubscriberManager SubscriberManager;
typedef struct {
    SubscriberManager *owner;
    const StreamConfig *config;
    GooseReceiver receiver;
    GooseSubscriber subscriber;
    bool started;
    MmsValue *decode_values,*last_accepted;
    RxFreshness freshness;
    uint32_t last_st,last_sq;
    uint64_t last_timestamp,epoch,received,accepted,rejected;
} SubscriptionRuntime;
struct SubscriberManager {
    const DeviceConfig *config;
    SubscriptionRuntime *items;
    size_t count;
    bool fatal;
    bool log_accepted_frames;
    char run_id[96];
};
bool subscriber_manager_init(SubscriberManager *,const DeviceConfig *,char *,size_t);
bool subscriber_manager_tick(SubscriberManager *,uint64_t,char *,size_t);
void subscriber_manager_summary(const SubscriberManager *);
void subscriber_manager_free(SubscriberManager *);
#endif
