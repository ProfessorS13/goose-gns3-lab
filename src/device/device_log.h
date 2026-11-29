#ifndef DEVICE_LOG_H
#define DEVICE_LOG_H
#include "device_config.h"
#include <stdbool.h>
#include <stdint.h>
#include <stddef.h>
bool device_log_set_directory(const char *directory);
bool device_log_init(const char *experiment,const char *device,const char *run);
const char *device_log_run(void);
const char *device_log_path(void);
const char *device_log_error(void);
bool device_log_ok(void);
bool device_log_start_async(void);
void device_log_stop_async(void);
bool device_log_close(void);
uint64_t device_log_monotonic_ns(void);
void device_log_event(const char *,const char *,uint64_t,int64_t,bool,uint32_t,uint32_t,const char *);
void device_logf(const char *,const char *,uint64_t,int64_t,bool,uint32_t,uint32_t,const char *,...);
/* Bounded integer/text formatting for the single data-plane producer. */
void device_log_rt(const char *,const char *,uint64_t,int64_t,bool,uint32_t,uint32_t,const char *,...)
    __attribute__((format(printf, 8, 9)));
void device_log_dataset(const char *,const StreamConfig *,uint64_t,int64_t,uint32_t,uint32_t,const SignalValue *);
#endif
