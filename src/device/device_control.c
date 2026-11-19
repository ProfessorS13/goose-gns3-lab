#define _POSIX_C_SOURCE 200809L
#include "device_control.h"
#include "device_log.h"
#include <errno.h>
#include <fcntl.h>
#include <float.h>
#include <json-c/json.h>
#include <math.h>
#include <stdio.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <unistd.h>

bool device_control_open(DeviceControl *control, const char *directory, const char *run,
                         char *error, size_t error_size)
{
    struct stat info;
    if (directory[0] != '/' || (mkdir(directory, 0700) && errno != EEXIST) ||
        lstat(directory, &info) || !S_ISDIR(info.st_mode) ||
        info.st_uid != geteuid() || (info.st_mode & 0077)) {
        snprintf(error, error_size, "control directory must be private and owned by the device user");
        return false;
    }
    struct sockaddr_un address = {.sun_family = AF_UNIX};
    int length = snprintf(address.sun_path, sizeof(address.sun_path), "%s/%s.sock", directory, run);
    if (length < 0 || (size_t)length >= sizeof(address.sun_path)) {
        snprintf(error, error_size, "control socket path too long");
        return false;
    }
    int fd = socket(AF_UNIX, SOCK_DGRAM, 0);
    if (fd < 0 || fcntl(fd, F_SETFL, O_NONBLOCK) || fcntl(fd, F_SETFD, FD_CLOEXEC) ||
        bind(fd, (const struct sockaddr *)&address, sizeof(address))) {
        snprintf(error, error_size, "control socket: %s", strerror(errno));
        if (fd >= 0) close(fd);
        return false;
    }
    if (chmod(address.sun_path, 0600)) {
        snprintf(error, error_size, "control socket permissions: %s", strerror(errno));
        close(fd);
        unlink(address.sun_path);
        return false;
    }
    control->fd = fd;
    control->address = address;
    return true;
}

void device_control_close(DeviceControl *control)
{
    if (control->fd < 0) return;
    close(control->fd);
    unlink(control->address.sun_path);
    control->fd = -1;
}

static json_object *property(json_object *obj, const char *key, enum json_type type)
{
    json_object *value = NULL;
    return json_object_object_get_ex(obj, key, &value) && json_object_is_type(value, type) ? value : NULL;
}

static const char *string_property(json_object *obj, const char *key)
{
    json_object *value = property(obj, key, json_type_string);
    if (!value) return "";
    const char *text = json_object_get_string(value);
    return strlen(text) == (size_t)json_object_get_string_len(value) ? text : "";
}

static bool valid_request_id(const char *request_id)
{
    size_t length = strlen(request_id);
    return length > 0 && length <= 64 &&
        strspn(request_id, "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz-") == length;
}

static bool parse_value(SignalType type, json_object *value, SignalValue *out)
{
    switch (type) {
        case SIGNAL_BOOLEAN:
            if (!json_object_is_type(value, json_type_boolean)) return false;
            out->boolean = json_object_get_boolean(value);
            return true;
        case SIGNAL_INT32: {
            if (!json_object_is_type(value, json_type_int)) return false;
            int64_t value_i = json_object_get_int64(value);
            if (value_i < INT32_MIN || value_i > INT32_MAX) return false;
            out->integer = (int32_t)value_i;
            return true;
        }
        case SIGNAL_FLOAT32: {
            if (!json_object_is_type(value, json_type_int) && !json_object_is_type(value, json_type_double)) return false;
            double value_f = json_object_get_double(value);
            if (!isfinite(value_f) || fabs(value_f) > FLT_MAX) return false;
            out->real = (float)value_f;
            return true;
        }
    }
    return false;
}

static const char *replace_values(PublicationRuntime *publication, json_object *request,
                                  const char *id, uint64_t now)
{
    json_object *revision = property(request, "revision", json_type_int);
    json_object *values = property(request, "values", json_type_array);
    if (json_object_object_length(request) != 5 || !revision || !values || !valid_request_id(id))
        return "invalid_request";
    if (json_object_get_int64(revision) != publication->revision) return "revision_conflict";
    size_t count = publication->config->signal_count;
    if (json_object_array_length(values) != count) return "wrong_value_count";
    SignalValue candidate[DEVICE_MAX_SIGNALS] = {0};
    for (size_t i = 0; i < count; i++)
        if (!parse_value(publication->config->signals[i].type, json_object_array_get_idx(values, i), &candidate[i]))
            return "invalid_value";
    return publisher_replace_dataset(publication, candidate, now) ? NULL : "cannot_replace_dataset";
}

static json_object *snapshot(PublicationRuntime *publication)
{
    json_object *result = json_object_new_object();
    json_object *values = json_object_new_array_ext((int)publication->config->signal_count);
    json_object_object_add(result, "revision", json_object_new_int64(publication->revision));
    json_object_object_add(result, "values", values);
    for (size_t i = 0; i < publication->config->signal_count; i++) {
        SignalValue value = publication->current[i];
        switch (publication->config->signals[i].type) {
            case SIGNAL_BOOLEAN: json_object_array_add(values, json_object_new_boolean(value.boolean)); break;
            case SIGNAL_INT32: json_object_array_add(values, json_object_new_int(value.integer)); break;
            case SIGNAL_FLOAT32: json_object_array_add(values, json_object_new_double(value.real)); break;
        }
    }
    return result;
}

static json_object *handle_request(json_object *request, PublisherManager *manager, uint64_t now)
{
    const char *action = string_property(request, "action");
    const char *stream = string_property(request, "stream");
    const char *id = string_property(request, "id");
    bool get = strcmp(action, "get") == 0;
    bool set = strcmp(action, "set") == 0;
    PublicationRuntime *publication = NULL;
    for (size_t i = 0; i < manager->count; i++)
        if (strcmp(stream, manager->items[i].config->stream_id) == 0) publication = &manager->items[i];

    const char *error = NULL;
    uint32_t previous = publication ? publication->revision : 0;
    if ((!get && !set) || (get && json_object_object_length(request) != 2)) error = "invalid_request";
    else if (!publication) error = "unknown_publication";
    else if (set) error = replace_values(publication, request, id, now);
    if (!get) {
        const char *logged_id = valid_request_id(id) ? id : "-";
        const char *logged_stream = publication ? publication->config->stream_id : NULL;
        if (error) device_logf("COMMAND_REJECTED", logged_stream, now, -1, false, 0, 0,
                              "id=%s reason=%s", logged_id, error);
        else device_logf("COMMAND_ACCEPTED", logged_stream, now, -1, false, 0, 0,
                         "id=%s revision=%u changed=%d", logged_id, publication->revision, previous != publication->revision);
    }
    if (!error) return snapshot(publication);
    json_object *reply = json_object_new_object();
    json_object_object_add(reply, "error", json_object_new_string(error));
    return reply;
}

void device_control_tick(DeviceControl *control, PublisherManager *manager, uint64_t now)
{
    if (control->fd < 0) return;
    char buffer[8192];
    struct sockaddr_un peer = {0};
    socklen_t peer_size = sizeof(peer);
    ssize_t size = recvfrom(control->fd, buffer, sizeof(buffer), MSG_TRUNC,
                            (struct sockaddr *)&peer, &peer_size);
    if (size < 0) return;
    json_object *request = NULL;
    if (size > 0 && (size_t)size <= sizeof(buffer)) {
        json_tokener *parser = json_tokener_new_ex(12);
        if (parser) {
            json_tokener_set_flags(parser, JSON_TOKENER_STRICT | JSON_TOKENER_VALIDATE_UTF8);
            request = json_tokener_parse_ex(parser, buffer, (int)size);
            if (json_tokener_get_error(parser) != json_tokener_success ||
                json_tokener_get_parse_end(parser) != (size_t)size) {
                json_object_put(request);
                request = NULL;
            }
            json_tokener_free(parser);
        }
    }
    json_object *response = handle_request(request, manager, now);
    const char *body = json_object_to_json_string_ext(response, JSON_C_TO_STRING_PLAIN);
    if (peer_size <= sizeof(peer))
        (void)sendto(control->fd, body, strlen(body), 0, (const struct sockaddr *)&peer, peer_size);
    json_object_put(response);
    json_object_put(request);
}
