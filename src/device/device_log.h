#ifndef DEVICE_LOG_H
#define DEVICE_LOG_H
#include <stdbool.h>
#include <stdint.h>
#include <stddef.h>
bool device_log_set_directory(const char *directory);
bool device_log_init(const char *experiment,const char *device,const char *run);
const char *device_log_run(void);
const char *device_log_path(void);
const char *device_log_error(void);
bool device_log_ok(void);
bool device_log_close(void);
void device_log_event(const char *,const char *,uint64_t,int64_t,bool,uint32_t,uint32_t,const char *);
void device_logf(const char *,const char *,uint64_t,int64_t,bool,uint32_t,uint32_t,const char *,...);
#endif
