#ifndef GOOSE_DEVICE_CONTROL_H
#define GOOSE_DEVICE_CONTROL_H

#include "publisher_manager.h"
#include <sys/un.h>

typedef struct DeviceControlState DeviceControlState;
typedef struct { DeviceControlState *state; } DeviceControl;

bool device_control_open(DeviceControl *control, const char *directory, const char *run,
                         PublisherManager *manager, char *error, size_t error_size);
void device_control_tick(DeviceControl *control, uint64_t now_ns);
uint64_t device_control_deadline(const DeviceControl *control);
void device_control_close(DeviceControl *control);

#endif
