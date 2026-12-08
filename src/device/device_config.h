#ifndef GOOSE_DEVICE_CONFIG_H
#define GOOSE_DEVICE_CONFIG_H
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#define DEVICE_MAX_STREAMS 64
#define DEVICE_MAX_SIGNALS 128
#define DEVICE_MAX_INTERVALS 1024
#define DEVICE_QUALITY_BITS 13

typedef enum { SIGNAL_BOOLEAN, SIGNAL_INT32, SIGNAL_FLOAT32, SIGNAL_QUALITY, SIGNAL_UTC_TIME } SignalType;
typedef union {
    bool boolean;
    int32_t integer;
    float real;
    uint16_t quality; /* IEC bit i (first transmitted bit = 0) is represented by 1 << i. */
    uint8_t utc_time[8]; /* Seconds, fraction and time quality in IEC UtcTime wire order. */
} SignalValue;
struct json_object;
bool signal_parse_value(SignalType type, struct json_object *value, SignalValue *out);
bool signal_values_equal(SignalType type, SignalValue a, SignalValue b);
static inline void signal_format_utc(const uint8_t octets[8], char text[17])
{
    static const char digits[] = "0123456789abcdef";
    for (size_t i = 0; i < 8; i++) {
        text[i * 2] = digits[octets[i] >> 4];
        text[i * 2 + 1] = digits[octets[i] & 15];
    }
    text[16] = '\0';
}
typedef struct {
    const char *name;
    SignalType type;
    SignalValue initial;
} SignalConfig;
typedef struct {
    const char *stream_id, *publisher;
    uint16_t appid;
    uint8_t destination_mac[6];
    const char *gocb_ref, *dataset_ref, *go_id;
    uint32_t conf_rev;
    bool vlan_enabled;
    uint16_t vid;
    uint8_t pcp;
    uint32_t steady_interval_ms, tal_ms;
    uint32_t *retransmission_intervals_ms;
    size_t interval_count;
    SignalConfig *signals;
    size_t signal_count;
} StreamConfig;
typedef struct {
    const char *project_id, *experiment_id, *source_project_sha256, *libiec61850_commit;
    const char *device_id, *interface_name;
    enum { ROLE_USO, ROLE_KC } role;
    bool duration_is_set;
    double duration_s;
    enum { END_CONTINUE_EXCHANGE, END_STOP_EXPERIMENT } on_scenario_end;
    StreamConfig *publications, *subscriptions;
    size_t publication_count, subscription_count;
    void *_document; /* Owned storage; do not access, copy, or mutate. */
} DeviceConfig;

/* out must be zero-initialized and empty. Free before loading another file.
 * All string pointers are owned by out and valid until device_config_free.
 * Configuration is immutable by contract. Never use initial as runtime state.
 */
bool device_config_load(const char *path, DeviceConfig *out, char *error, size_t error_size);
void device_config_free(DeviceConfig *config);
void device_config_print(const DeviceConfig *config);
#endif
