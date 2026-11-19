#ifndef PUBLISHER_MANAGER_H
#define PUBLISHER_MANAGER_H
#include "device_config.h"
#include "publish_schedule.h"
#include "goose_publisher.h"
#include "linked_list.h"
#include <stdint.h>

typedef struct {
    const StreamConfig *config;
    GoosePublisher publisher;
    LinkedList values;
    SignalValue current[DEVICE_MAX_SIGNALS];
    uint32_t revision;
    PublishSchedule schedule;
    uint64_t attempts;
} PublicationRuntime;
typedef struct {
    const DeviceConfig *config;
    PublicationRuntime *items;
    size_t count;
} PublisherManager;

/* DeviceConfig must outlive manager. Init expects an empty manager. */
bool publisher_manager_init(PublisherManager *m,const DeviceConfig *config,uint64_t now,char *error,size_t error_size);
bool publisher_manager_tick(PublisherManager *m,uint64_t now,char *error,size_t error_size);
/* Called only by the runtime loop after validation of the entire candidate. */
bool publisher_replace_dataset(PublicationRuntime *p, const SignalValue *candidate, uint64_t now);
void publisher_manager_free(PublisherManager *m);
#endif
