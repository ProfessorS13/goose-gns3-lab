#ifndef SUBSCRIBER_MANAGER_H
#define SUBSCRIBER_MANAGER_H
#include "device_config.h"
#include "subscribe_freshness.h"
#include "goose_receiver.h"
#include "goose_subscriber.h"
#include "mms_value.h"
#include <poll.h>
typedef struct SubscriberManager SubscriberManager;
typedef struct {
    SubscriberManager *owner;
    const StreamConfig *config;
    GooseReceiver receiver;
    GooseSubscriber subscriber;
    bool started;
    int fd;
    uint64_t socket_read_ns;
    MmsValue *decode_values;
    SignalValue last_accepted[DEVICE_MAX_SIGNALS];
    bool has_value;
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
bool subscriber_manager_tick(SubscriberManager *,const struct pollfd *,uint64_t,char *,size_t);
uint64_t subscriber_manager_deadline(const SubscriberManager *);
void subscriber_manager_summary(const SubscriberManager *);
void subscriber_manager_free(SubscriberManager *);
#endif
