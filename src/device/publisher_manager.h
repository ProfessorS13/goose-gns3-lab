#ifndef PUBLISHER_MANAGER_H
#define PUBLISHER_MANAGER_H
#include "device_config.h"
#include "publish_schedule.h"
#include "goose_publisher.h"
#include "linked_list.h"
#include "mms_value.h"
#include <stdint.h>

typedef struct {
    const StreamConfig *config;
    GoosePublisher publisher;
    LinkedList values;
    MmsValue *elements[DEVICE_MAX_SIGNALS];
    SignalValue current[DEVICE_MAX_SIGNALS];
    uint32_t revision;
    PublishSchedule schedule;
    uint64_t attempts;
} PublicationRuntime;
typedef struct {
    const DeviceConfig *config;
    PublicationRuntime *items;
    size_t count;
    uint64_t quiesce_before_ns, quiesce_after_ns;
} PublisherManager;

typedef struct {
    uint64_t before_ns;
    uint64_t after_ns;
} DatasetApplyTime;

/* DeviceConfig must outlive manager. Init expects an empty manager. */
bool publisher_manager_init(PublisherManager *m,const DeviceConfig *config,uint64_t now,char *error,size_t error_size);
bool publisher_manager_tick(PublisherManager *m,uint64_t now,char *error,size_t error_size);
uint64_t publisher_manager_deadline(const PublisherManager *m);
/* Only the runtime thread can stop publication for the rest of this run. */
bool publisher_manager_quiesce(PublisherManager *m);
/* Called only by the runtime loop after validation of the entire candidate. */
bool publisher_replace_dataset(PublicationRuntime *p, const SignalValue *candidate, uint64_t now,
                               DatasetApplyTime *timing);
void publisher_manager_free(PublisherManager *m);
#endif
