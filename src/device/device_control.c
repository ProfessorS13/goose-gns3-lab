#define _POSIX_C_SOURCE 200809L
#include "device_control.h"
#include "device_log.h"
#include <errno.h>
#include <fcntl.h>
#include <json-c/json.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <unistd.h>
#include <pthread.h>
#include <stdatomic.h>
#include <poll.h>
#include <time.h>

#define MAX_TIMED_ACTIONS 64
#define MAX_CONTROL_REQUEST_BYTES (128 * 1024)

typedef struct {
    PublicationRuntime *publication;
    uint64_t deadline;
    int64_t revision;
    SignalValue values[DEVICE_MAX_SIGNALS];
} TimedAction;

typedef enum { GET, SET, PREPARE, ARM, CANCEL, QUIESCE, INVALID } Command;
typedef enum { EMPTY, READY, REPLIED } Mailbox;

typedef struct {
    Command command;
    char id[65];
    const char *error;
    size_t count;
    TimedAction actions[MAX_TIMED_ACTIONS];
    uint32_t revision;
    bool publications_quiesced;
    uint64_t quiesce_before_ns, quiesce_after_ns;
    SignalValue values[DEVICE_MAX_SIGNALS];
} Request;

struct DeviceControlState {
    int fd;
    struct sockaddr_un address;
    char run[sizeof(((struct sockaddr_un *)0)->sun_path)];
    PublisherManager *manager;
    pthread_t worker;
    atomic_bool stop;
    atomic_uint mailbox;
    Request request;
    /* Only the runtime thread mutates the armed plan. */
    TimedAction queue[MAX_TIMED_ACTIONS];
    size_t action_count, next_action;
    char plan_id[65];
    bool armed;
};

static void finish_plan(DeviceControlState *control, uint64_t now_ms, const char *status)
{
    device_log_rt("TIMED_PLAN_FINISHED", NULL, now_ms, -1, false, 0, 0,
                  "id=%s status=%s processed=%zu total=%zu",
                  control->plan_id, status, control->next_action, control->action_count);
    control->action_count = 0;
    control->next_action = 0;
    control->armed = false;
}

static json_object *property(json_object *obj, const char *key, enum json_type type)
{
    json_object *value = NULL;
    if (!json_object_is_type(obj, json_type_object)) return NULL;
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

static const char *parse_values(PublicationRuntime *publication, json_object *values,
                                SignalValue *candidate)
{
    size_t count = publication->config->signal_count;
    if (json_object_array_length(values) != count) return "wrong_value_count";
    for (size_t i = 0; i < count; i++)
        if (!signal_parse_value(publication->config->signals[i].type, json_object_array_get_idx(values, i), &candidate[i]))
            return "invalid_value";
    return NULL;
}

static PublicationRuntime *find_stream(PublisherManager *manager, const char *stream)
{
    for (size_t i = 0; i < manager->count; i++)
        if (!strcmp(stream, manager->items[i].config->stream_id)) return &manager->items[i];
    return NULL;
}

static const char *decode_action(TimedAction *step, PublisherManager *manager, json_object *entry)
{
    if (!json_object_is_type(entry, json_type_object)) return "invalid_timed_action";
    json_object *deadline = property(entry, "deadline_ns", json_type_int);
    json_object *revision = property(entry, "revision", json_type_int);
    json_object *values = property(entry, "values", json_type_array);
    int64_t due = deadline ? json_object_get_int64(deadline) : 0;
    if (json_object_object_length(entry) != 4 || !revision || !values || due <= 0)
        return "invalid_timed_action";
    step->publication = find_stream(manager, string_property(entry, "stream"));
    if (!step->publication) return "unknown_publication";
    step->deadline = (uint64_t)due;
    step->revision = json_object_get_int64(revision);
    return parse_values(step->publication, values, step->values);
}

static const char *decode_plan(Request *request, PublisherManager *manager, json_object *obj)
{
    json_object *actions = property(obj, "actions", json_type_array);
    if (json_object_object_length(obj) != 3 || !actions) return "invalid_request";
    request->count = json_object_array_length(actions);
    if (!request->count || request->count > MAX_TIMED_ACTIONS) return "invalid_action_count";
    for (size_t i = 0; i < request->count; i++) {
        TimedAction *step = &request->actions[i];
        const char *error = decode_action(step, manager, json_object_array_get_idx(actions, i));
        if (error) return error;
        if (i && step->deadline < request->actions[i - 1].deadline) return "invalid_deadline";
        for (size_t j = i; j > 0 && request->actions[j - 1].deadline == step->deadline; j--)
            if (request->actions[j - 1].publication == step->publication) return "duplicate_timed_target";
    }
    return NULL;
}

/* Decoding only reads the immutable publication configuration. */
static const char *decode_request(Request *request, PublisherManager *manager, json_object *obj)
{
    const char *action = string_property(obj, "action");
    const char *id = string_property(obj, "id");
    bool valid_id = valid_request_id(id);
    strcpy(request->id, valid_id ? id : "-");
    if (!strcmp(action, "get")) request->command = GET;
    else if (!strcmp(action, "set")) request->command = SET;
    else if (!strcmp(action, "prepare")) request->command = PREPARE;
    else if (!strcmp(action, "arm")) request->command = ARM;
    else if (!strcmp(action, "cancel")) request->command = CANCEL;
    else if (!strcmp(action, "quiesce_publications")) request->command = QUIESCE;
    else request->command = INVALID;
    if (request->command == QUIESCE)
        return json_object_object_length(obj) == 1 ? NULL : "invalid_request";
    if (request->command >= PREPARE && request->command <= CANCEL) {
        if (!valid_id) return "invalid_request";
        if (request->command == PREPARE) return decode_plan(request, manager, obj);
        return json_object_object_length(obj) == 2 ? NULL : "invalid_request";
    }

    TimedAction *step = &request->actions[0];
    step->publication = find_stream(manager, string_property(obj, "stream"));
    if (request->command == INVALID || (request->command == GET && json_object_object_length(obj) != 2))
        return "invalid_request";
    if (!step->publication) return "unknown_publication";
    if (request->command == GET) return NULL;
    json_object *revision = property(obj, "revision", json_type_int);
    json_object *values = property(obj, "values", json_type_array);
    if (json_object_object_length(obj) != 5 || !revision || !values || !valid_id)
        return "invalid_request";
    step->revision = json_object_get_int64(revision);
    return parse_values(step->publication, values, step->values);
}

static const char *prepare_plan(DeviceControlState *control, const Request *request, uint64_t now_ns)
{
    if (control->manager->quiesce_before_ns) return "publications_quiesced";
    if (control->action_count) return "plan_busy";
    for (size_t i = 0; i < request->count; i++) {
        const TimedAction *step = &request->actions[i];
        if (step->deadline <= now_ns) return "invalid_deadline";
        if (step->revision != step->publication->revision) return "revision_conflict";
    }
    memcpy(control->queue, request->actions, request->count * sizeof(*control->queue));
    control->action_count = request->count;
    strcpy(control->plan_id, request->id);
    return NULL;
}

static void timed_request(DeviceControlState *control, Request *request, uint64_t now_ns)
{
    const char *error = request->error;
    const char *action = request->command == PREPARE ? "prepare" : request->command == ARM ? "arm" : "cancel";
    uint64_t now_ms = now_ns / 1000000;
    if (!error) {
        if (request->command == PREPARE) error = prepare_plan(control, request, now_ns);
        else if (!control->action_count || strcmp(control->plan_id, request->id)) error = "unknown_plan";
        else if (request->command == CANCEL) finish_plan(control, now_ms, "cancelled");
        else if (control->armed) error = "already_armed";
        else if (now_ns >= control->queue[0].deadline) error = "deadline_passed";
        else control->armed = true;
    }
    request->error = error;
    device_log_rt("TIMED_PLAN_COMMAND", NULL, now_ms, -1, false, 0, 0, "id=%s action=%s status=%s",
                  request->id, action, error ? error : "ok");
}

uint64_t device_control_deadline(const DeviceControl *control)
{
    const DeviceControlState *state = control->state;
    return state && state->action_count ? state->queue[state->next_action].deadline : 0;
}

static void apply_due_actions(DeviceControlState *control, uint64_t loop_wake_ns)
{
    uint64_t now_ns;
    while (control->armed && (now_ns = device_log_monotonic_ns()) &&
           now_ns >= control->queue[control->next_action].deadline) {
        TimedAction *step = &control->queue[control->next_action];
        PublicationRuntime *publication = step->publication;
        uint64_t now = now_ns / 1000000;
        DatasetApplyTime timing = {0};
        const char *status = "no_change";
        if (publication->revision != step->revision) status = "revision_conflict";
        else if (!publisher_replace_dataset(publication, step->values, now_ns, &timing))
            status = "cannot_replace_dataset";
        else if (publication->revision != step->revision) status = "applied";
        bool failed = strcmp(status, "no_change") && strcmp(status, "applied");
        control->next_action++;
        uint32_t st, sq;
        GoosePublisher_getSequence(publication->publisher, &st, &sq);
        device_log_rt("TIMED_ACTION", publication->config->stream_id, now, -1, timing.after_ns != 0, st, sq,
                    "id=%s step=%zu deadline_ns=%llu decision_ns=%llu status=%s revision=%u apply_before_ns=%llu apply_after_ns=%llu loop_wake_ns=%llu",
                    control->plan_id, control->next_action, (unsigned long long)step->deadline,
                    (unsigned long long)now_ns, status, publication->revision,
                    (unsigned long long)timing.before_ns, (unsigned long long)timing.after_ns,
                    (unsigned long long)loop_wake_ns);
        if (failed || control->next_action == control->action_count) {
            finish_plan(control, now, failed ? "failed" : "completed");
        } else {
            for (size_t i = control->next_action; i < control->action_count; i++)
                if (control->queue[i].publication == publication)
                    control->queue[i].revision = publication->revision;
        }
    }
}

static void quiesce_publications(DeviceControlState *control, Request *request)
{
    if (request->error) return;
    if (control->action_count) {
        request->error = "plan_busy";
        return;
    }
    PublisherManager *manager = control->manager;
    bool already_quiesced = manager->quiesce_before_ns != 0;
    if (!publisher_manager_quiesce(manager)) {
        request->error = "clock_error";
        return;
    }
    request->quiesce_before_ns = manager->quiesce_before_ns;
    request->quiesce_after_ns = manager->quiesce_after_ns;
    if (!already_quiesced)
        device_log_rt("PUBLICATIONS_QUIESCED", NULL, manager->quiesce_after_ns / 1000000, -1, false, 0, 0,
                      "quiesce_before_ns=%llu quiesce_after_ns=%llu",
                      (unsigned long long)manager->quiesce_before_ns, (unsigned long long)manager->quiesce_after_ns);
}

static void apply_request(DeviceControlState *control, Request *request, uint64_t now_ns)
{
    if (request->command >= PREPARE && request->command <= CANCEL) {
        timed_request(control, request, now_ns);
        return;
    }
    if (request->command == QUIESCE) {
        quiesce_publications(control, request);
        return;
    }
    TimedAction *step = &request->actions[0];
    PublicationRuntime *publication = step->publication;
    const char *stream = publication ? publication->config->stream_id : NULL;
    uint32_t previous = publication ? publication->revision : 0;
    DatasetApplyTime timing = {0};
    request->publications_quiesced = control->manager->quiesce_before_ns != 0;
    if (request->command == SET && !request->error) {
        if (request->publications_quiesced) request->error = "publications_quiesced";
        else if (step->revision != previous) request->error = "revision_conflict";
        else if (!publisher_replace_dataset(publication, step->values, now_ns, &timing))
            request->error = "cannot_replace_dataset";
    }
    uint64_t now_ms = now_ns / 1000000;
    if (request->command != GET) {
        if (request->error) device_log_rt("COMMAND_REJECTED", stream, now_ms, -1, false, 0, 0,
                                         "id=%s reason=%s", request->id, request->error);
        else device_log_rt("COMMAND_ACCEPTED", stream, now_ms, -1, false, 0, 0,
                           "id=%s revision=%u changed=%d apply_before_ns=%llu apply_after_ns=%llu",
                           request->id, publication->revision, previous != publication->revision,
                           (unsigned long long)timing.before_ns, (unsigned long long)timing.after_ns);
    }
    if (!request->error) {
        request->revision = publication->revision;
        memcpy(request->values, publication->current,
               publication->config->signal_count * sizeof(*request->values));
    }
}

static json_object *response(const Request *request, const char *run)
{
    json_object *result = json_object_new_object();
    if (request->error) {
        json_object_object_add(result, "error", json_object_new_string(request->error));
    } else if (request->command != GET && request->command != SET) {
        json_object_object_add(result, "status", json_object_new_string("ok"));
        if (request->command == QUIESCE) {
            json_object_object_add(result, "publications_quiesced", json_object_new_boolean(true));
            json_object_object_add(result, "run", json_object_new_string(run));
            json_object_object_add(result, "quiesce_before_ns", json_object_new_uint64(request->quiesce_before_ns));
            json_object_object_add(result, "quiesce_after_ns", json_object_new_uint64(request->quiesce_after_ns));
        }
    } else {
        const StreamConfig *config = request->actions[0].publication->config;
        json_object *values = json_object_new_array_ext((int)config->signal_count);
        json_object_object_add(result, "revision", json_object_new_int64(request->revision));
        if (request->command == GET)
            json_object_object_add(result, "publications_quiesced", json_object_new_boolean(request->publications_quiesced));
        json_object_object_add(result, "values", values);
        for (size_t i = 0; i < config->signal_count; i++) {
            SignalValue value = request->values[i];
            switch (config->signals[i].type) {
                case SIGNAL_BOOLEAN: json_object_array_add(values, json_object_new_boolean(value.boolean)); break;
                case SIGNAL_INT32: json_object_array_add(values, json_object_new_int(value.integer)); break;
                case SIGNAL_FLOAT32: json_object_array_add(values, json_object_new_double(value.real)); break;
                case SIGNAL_QUALITY: json_object_array_add(values, json_object_new_int(value.quality)); break;
                case SIGNAL_UTC_TIME: {
                    char stamp[17];
                    signal_format_utc(value.utc_time, stamp);
                    json_object_array_add(values, json_object_new_string(stamp));
                    break;
                }
            }
        }
    }
    return result;
}

static json_object *parse_datagram(const char *buffer, ssize_t size)
{
    if (size <= 0 || size > MAX_CONTROL_REQUEST_BYTES) return NULL;
    json_tokener *parser = json_tokener_new_ex(12);
    if (!parser) return NULL;
    json_tokener_set_flags(parser, JSON_TOKENER_STRICT | JSON_TOKENER_VALIDATE_UTF8);
    json_object *request = json_tokener_parse_ex(parser, buffer, (int)size);
    if (json_tokener_get_error(parser) != json_tokener_success ||
        json_tokener_get_parse_end(parser) != (size_t)size) {
        json_object_put(request);
        request = NULL;
    }
    json_tokener_free(parser);
    return request;
}

static void *serve_requests(void *argument)
{
    DeviceControlState *control = argument;
    struct pollfd socket_poll = {.fd = control->fd, .events = POLLIN};
    while (!atomic_load(&control->stop)) {
        if (poll(&socket_poll, 1, 5) <= 0 || !(socket_poll.revents & POLLIN)) continue;
        char buffer[MAX_CONTROL_REQUEST_BYTES];
        struct sockaddr_un peer = {0};
        socklen_t peer_size = sizeof(peer);
        ssize_t size = recvfrom(control->fd, buffer, sizeof(buffer), MSG_TRUNC,
                                (struct sockaddr *)&peer, &peer_size);
        if (size < 0) continue;
        json_object *obj = parse_datagram(buffer, size);
        control->request.error = decode_request(&control->request, control->manager, obj);
        json_object_put(obj);
        atomic_store_explicit(&control->mailbox, READY, memory_order_release);
        const struct timespec pause = {.tv_nsec = 100000};
        while (atomic_load_explicit(&control->mailbox, memory_order_acquire) != REPLIED) {
            if (atomic_load(&control->stop)) return NULL;
            nanosleep(&pause, NULL);
        }

        json_object *reply = response(&control->request, control->run);
        const char *body = json_object_to_json_string_ext(reply, JSON_C_TO_STRING_PLAIN);
        if (body && peer_size <= sizeof(peer))
            (void)sendto(control->fd, body, strlen(body), 0, (const struct sockaddr *)&peer, peer_size);
        json_object_put(reply);
        atomic_store_explicit(&control->mailbox, EMPTY, memory_order_release);
    }
    return NULL;
}

bool device_control_open(DeviceControl *control, const char *directory, const char *run,
                         PublisherManager *manager, char *error, size_t error_size)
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
    DeviceControlState *state = calloc(1, sizeof(*state));
    if (state) {
        state->fd = fd;
        state->address = address;
        strcpy(state->run, run);
        state->manager = manager;
        atomic_init(&state->stop, false);
        atomic_init(&state->mailbox, EMPTY);
        if (atomic_is_lock_free(&state->mailbox) && !pthread_create(&state->worker, NULL, serve_requests, state)) {
            control->state = state;
            return true;
        }
        free(state);
    }
    close(fd);
    unlink(address.sun_path);
    snprintf(error, error_size, "cannot start control worker with lock-free mailbox");
    return false;
}

void device_control_close(DeviceControl *control)
{
    DeviceControlState *state = control->state;
    if (!state) return;
    atomic_store(&state->stop, true);
    pthread_join(state->worker, NULL);
    if (state->action_count)
        finish_plan(state, device_log_monotonic_ns() / 1000000, "device_stopped");
    close(state->fd);
    unlink(state->address.sun_path);
    free(state);
    control->state = NULL;
}

void device_control_tick(DeviceControl *control, uint64_t now_ns)
{
    DeviceControlState *state = control->state;
    if (!state) return;
    if (state->action_count && !state->armed && now_ns >= device_control_deadline(control))
        finish_plan(state, now_ns / 1000000, "arm_timeout");
    apply_due_actions(state, now_ns);
    if (atomic_load_explicit(&state->mailbox, memory_order_acquire) == READY) {
        apply_request(state, &state->request, device_log_monotonic_ns());
        atomic_store_explicit(&state->mailbox, REPLIED, memory_order_release);
    }
}
