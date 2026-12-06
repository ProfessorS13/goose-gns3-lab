#define _POSIX_C_SOURCE 200809L
#include "device_log.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdarg.h>
#include <errno.h>
#include <sys/stat.h>
#include <fcntl.h>
#include <time.h>
#include <unistd.h>
#include <pthread.h>
#include <stdatomic.h>
#include <semaphore.h>
#include <limits.h>
#define LOG_PATH_CAP 4096
#define LOG_QUEUE_CAPACITY 2048U
static char experiment_id[65],device_id[65],run_id[96];
static char directory[LOG_PATH_CAP],file_path[LOG_PATH_CAP],last_error[512];
static bool ready=false,ever_initialized=false;
static atomic_bool healthy=true, overflow=false, stopping=false;
static FILE *file=NULL;
static bool console_color=false;
static bool asynchronous;
static pthread_t writer;
static atomic_uint written, consumed;
static sem_t records_ready;
static atomic_bool notification_failed;
_Static_assert(LOG_QUEUE_CAPACITY + 1U <= _POSIX_SEM_VALUE_MAX,
               "one notification per queued record and one for shutdown must fit");

typedef struct {
    char event[96], stream[65];
    uint64_t now;
    int64_t epoch;
    bool sequence;
    uint32_t st, sq;
    const StreamConfig *dataset;
    union {
        char text[4096];
        SignalValue values[DEVICE_MAX_SIGNALS];
    } detail;
} LogRecord;

static LogRecord records[LOG_QUEUE_CAPACITY];

uint64_t device_log_monotonic_ns(void)
{
    struct timespec now;
    if (clock_gettime(CLOCK_MONOTONIC, &now)) return 0;
    return (uint64_t)now.tv_sec * 1000000000 + (uint64_t)now.tv_nsec;
}

static bool configure_console_color(void) {
    const char *mode=getenv("GOOSE_LOG_COLOR");
    const char *term=getenv("TERM");
    const char *no_color=getenv("NO_COLOR");
    if(!mode||!*mode||!strcmp(mode,"auto")) {
        console_color=isatty(STDOUT_FILENO)&&(!term||strcmp(term,"dumb"))&&!(no_color&&*no_color);
    } else if(!strcmp(mode,"always"))console_color=true;
    else if(!strcmp(mode,"never"))console_color=false;
    else {
        snprintf(last_error,sizeof(last_error),"GOOSE_LOG_COLOR must be auto, always or never");
        return false;
    }
    return true;
}
static const char *event_color(const char *event) {
    if(!strcmp(event,"PUBLISH_ATTEMPT"))return "\033[94m";
    if(!strcmp(event,"MESSAGE_RECEIVED"))return "\033[96m";
    if(!strcmp(event,"STATE_ACCEPTED"))return "\033[32m";
    if(!strcmp(event,"EXPIRED")||!strcmp(event,"MESSAGE_REJECTED"))return "\033[33m";
    if(!strcmp(event,"ERROR"))return "\033[31m";
    if(!strcmp(event,"PUBLICATION_SUMMARY")||!strcmp(event,"SUBSCRIPTION_SUMMARY"))return "\033[35m";
    if(!strcmp(event,"LOG_OPENED")||!strcmp(event,"CONFIG_ACCEPTED")||
       !strcmp(event,"DEVICE_STARTING")||!strcmp(event,"DEVICE_STARTED")||
       !strcmp(event,"DEVICE_STOPPED"))return "\033[36m";
    return "\033[37m";
}
static bool write_console(const char *line,size_t length,const char *event) {
    if(!console_color)return fwrite(line,1,length,stdout)==length;
    if(length>=8192)return false;
    size_t content_length=length;
    if(content_length&&line[content_length-1]=='\n')content_length--;
    char display[8256];
    int n=snprintf(display,sizeof(display),"%s%.*s\033[0m%s",
        event_color(event),(int)content_length,line,
        content_length<length?"\n":"");
    if(n<0||(size_t)n>=sizeof(display))return false;
    return fwrite(display,1,(size_t)n,stdout)==(size_t)n;
}
static bool fail(const char *operation) {
    snprintf(last_error,sizeof(last_error),"%s: %s",operation,strerror(errno));return false;
}
static bool token(const char *s,size_t capacity) {
    if(!s||!*s||strlen(s)>=capacity||!strcmp(s,".")||!strcmp(s,".."))return false;
    for(const unsigned char *p=(const unsigned char*)s;*p;p++)
        if(!((*p>='a'&&*p<='z')||(*p>='A'&&*p<='Z')||(*p>='0'&&*p<='9')||*p=='.'||*p=='_'||*p=='-'))return false;
    return true;
}
const char *device_log_error(void){
    if (atomic_load(&notification_failed)) return "telemetry notification failed";
    return atomic_load(&overflow)?"telemetry queue overflow; log incomplete":last_error;}
const char *device_log_run(void){return ready?run_id:"uninitialized";}
const char *device_log_path(void){return ready?file_path:"";}
bool device_log_ok(void){return ready&&atomic_load(&healthy)&&!atomic_load(&overflow)&&!atomic_load(&notification_failed);}
bool device_log_set_directory(const char *value) {
    if(ever_initialized){snprintf(last_error,sizeof(last_error),"logging already initialized");return false;}
    if(!value||value[0]!='/'||strlen(value)>=sizeof(directory)){snprintf(last_error,sizeof(last_error),"log directory must be an absolute Linux path shorter than 4096 bytes");return false;}
    strcpy(directory,value);return true;
}
static bool mkdir_tree(const char *path) {
    char work[LOG_PATH_CAP];size_t n=strlen(path);
    if(!n||n>=sizeof(work)){errno=ENAMETOOLONG;return fail("directory path");}
    strcpy(work,path);
    for(size_t i=1;i<=n;i++) {
        if(work[i]!='/'&&work[i]!=0)continue;
        char saved=work[i];work[i]=0;
        if(work[0]) {
            if(mkdir(work,0750)&&errno!=EEXIST)return fail("mkdir");
            struct stat st;
            if(lstat(work,&st))return fail("lstat");
            if(!S_ISDIR(st.st_mode)){errno=ENOTDIR;return fail("log path component is not a real directory");}
        }
        work[i]=saved;
    }return true;
}
bool device_log_init(const char *experiment,const char *device,const char *run) {
    if(ever_initialized){snprintf(last_error,sizeof(last_error),"logging already initialized");return false;}
    if(!token(experiment,sizeof(experiment_id))||!token(device,sizeof(device_id))||!token(run,sizeof(run_id))){snprintf(last_error,sizeof(last_error),"invalid logging context");return false;}
    if(!configure_console_color())return false;
    if(!directory[0]) {
        const char *env=getenv("GOOSE_LOG_DIR");
        if(!device_log_set_directory(env&&*env?env:"/opt/goose-device/artifacts/logs"))return false;
    }
    char parent[LOG_PATH_CAP];int n=snprintf(parent,sizeof(parent),"%s/%s/%s",directory,experiment,device);
    if(n<0||(size_t)n>=sizeof(parent)){errno=ENAMETOOLONG;return fail("context path");}
    if(!mkdir_tree(parent))return false;
    n=snprintf(file_path,sizeof(file_path),"%s/%s.log",parent,run);
    if(n<0||(size_t)n>=sizeof(file_path)){errno=ENAMETOOLONG;return fail("log file path");}
    int fd=open(file_path,O_WRONLY|O_CREAT|O_EXCL|O_CLOEXEC|O_NOFOLLOW,0640);
    if(fd<0)return fail("open exclusive log file");
    file=fdopen(fd,"w");if(!file){int saved=errno;close(fd);errno=saved;return fail("fdopen");}
    if(setvbuf(file,NULL,_IOLBF,0)){fclose(file);file=NULL;snprintf(last_error,sizeof(last_error),"setvbuf failed");return false;}
    strcpy(experiment_id,experiment);strcpy(device_id,device);strcpy(run_id,run);ready=true;ever_initialized=true;healthy=true;return true;
}
static void io_failure(const char *operation) {
    if(atomic_load(&healthy)){
        (void)fail(operation);
        atomic_store(&healthy,false);
        fprintf(stderr,"LOG_IO_ERROR: %s\n",last_error);
    }
}
bool device_log_close(void) {
    device_log_stop_async();
    if(file){if(fclose(file))io_failure("close log file");file=NULL;}
    bool result=device_log_ok();ready=false;return result;
}
static void sanitize(const char *s,char *out,size_t capacity,bool *truncated) {
    size_t n=0;*truncated=false;if(!s)s="";
    while(*s) {
        unsigned char x=(unsigned char)*s++;const char *escape=NULL;char raw[2]={(char)x,0};
        if(x=='\n')escape="\\n";else if(x=='\r')escape="\\r";else if(x=='\t')escape="\\t";else if(x<32||x==127)escape="?";else escape=raw;
        size_t len=strlen(escape);if(n+len>=capacity){*truncated=true;break;}memcpy(out+n,escape,len);n+=len;
    }out[n]=0;
}
static void write_record(const char *event,const char *stream,uint64_t now,int64_t epoch,bool sequence,uint32_t st,uint32_t sq,const char *detail) {
    if(!ready){fputs("LOG_ERROR: context not initialized\n",stderr);return;}
    char extra[4096],ep[32]="NA",st_text[32]="NA",sq_text[32]="NA",line[8192];bool truncated=false;
    sanitize(detail,extra,sizeof(extra),&truncated);
    if(epoch>=0)snprintf(ep,sizeof(ep),"%lld",(long long)epoch);
    if(sequence){snprintf(st_text,sizeof(st_text),"%u",st);snprintf(sq_text,sizeof(sq_text),"%u",sq);}
    const char *name=token(event,96)?event:"INVALID_EVENT";
    const char *sid=stream?(token(stream,65)?stream:"INVALID_STREAM"):"NA";
    int n=snprintf(line,sizeof(line),"event=%s experiment=%s device=%s run=%s stream=%s mono_ms=%llu epoch=%s stNum=%s sqNum=%s detail_truncated=%u detail=%s\n",name,experiment_id,device_id,run_id,sid,(unsigned long long)now,ep,st_text,sq_text,truncated?1u:0u,extra);
    if(n<0||(size_t)n>=sizeof(line)){errno=EOVERFLOW;io_failure("format log record");return;}
    if(!write_console(line,(size_t)n,name)){errno=EIO;io_failure("write stdout");}
    if(file&&healthy) {
        if(fwrite(line,1,(size_t)n,file)!=(size_t)n||fflush(file))io_failure("write/flush log file");
    }
}

static void write_dataset(const LogRecord *record)
{
    /* Each value fits 18 characters (quoted UTC time), plus a comma. */
    char detail[DEVICE_MAX_SIGNALS * 19 + 2] = "{";
    _Static_assert(sizeof(detail) <= 4096, "dataset text must fit write_record");
    size_t offset = 1;
    for (size_t i = 0; i < record->dataset->signal_count; i++) {
        if (i) detail[offset++] = ',';
        SignalValue value = record->detail.values[i];
        int length = -1;
        switch (record->dataset->signals[i].type) {
            case SIGNAL_BOOLEAN: length = snprintf(detail + offset, sizeof(detail) - offset, "%s", value.boolean ? "true" : "false"); break;
            case SIGNAL_INT32: length = snprintf(detail + offset, sizeof(detail) - offset, "%d", value.integer); break;
            case SIGNAL_FLOAT32: length = snprintf(detail + offset, sizeof(detail) - offset, "%.9g", value.real); break;
            case SIGNAL_QUALITY: length = snprintf(detail + offset, sizeof(detail) - offset, "%u", (unsigned)value.quality); break;
            case SIGNAL_UTC_TIME: {
                char stamp[17];
                signal_format_utc(value.utc_time, stamp);
                length = snprintf(detail + offset, sizeof(detail) - offset, "\"%s\"", stamp);
                break;
            }
        }
        if (length < 0 || (size_t)length >= sizeof(detail) - offset - 1) {
            errno = EOVERFLOW;
            io_failure("format dataset log record");
            return;
        }
        offset += (size_t)length;
    }
    detail[offset++] = '}';
    detail[offset] = '\0';
    write_record(record->event, record->stream, record->now, record->epoch,
                 true, record->st, record->sq, detail);
}

static void *drain_records(void *unused)
{
    (void)unused;
    unsigned read = 0;
    for (;;) {
        bool stop = atomic_load_explicit(&stopping, memory_order_acquire);
        if (!stop) {
            while (sem_wait(&records_ready) < 0) {
                if (errno == EINTR) continue;
                io_failure("wait for telemetry");
                return NULL;
            }
            stop = atomic_load_explicit(&stopping, memory_order_acquire);
        }
        unsigned end = atomic_load_explicit(&written, memory_order_acquire);
        if (read == end) {
            if (stop) return NULL;
            continue;
        }
        const LogRecord *record = &records[read % LOG_QUEUE_CAPACITY];
        if (record->dataset) write_dataset(record);
        else write_record(record->event, record->stream[0] ? record->stream : NULL,
                          record->now, record->epoch, record->sequence, record->st, record->sq,
                          record->detail.text);
        atomic_store_explicit(&consumed, ++read, memory_order_release);
    }
}

bool device_log_start_async(void)
{
    if (asynchronous) return true;
    if (!device_log_ok()) return false;
    if (!atomic_is_lock_free(&written) || !atomic_is_lock_free(&consumed) ||
        !atomic_is_lock_free(&overflow) || !atomic_is_lock_free(&healthy) ||
        !atomic_is_lock_free(&notification_failed)) {
        snprintf(last_error, sizeof(last_error), "telemetry atomics are not lock-free");
        return false;
    }
    /* First-touch before the runtime loop. */
    memset(records, 0, sizeof(records));
    atomic_store(&written, 0);
    atomic_store(&consumed, 0);
    atomic_store(&stopping, false);
    atomic_store(&notification_failed, false);
    if (sem_init(&records_ready, 0, 0) < 0) return fail("init telemetry notification");
    int error = pthread_create(&writer, NULL, drain_records, NULL);
    if (error) {
        sem_destroy(&records_ready);
        errno = error;
        return fail("start telemetry writer");
    }
    asynchronous = true;
    return true;
}

void device_log_stop_async(void)
{
    if (!asynchronous) return;
    atomic_store_explicit(&stopping, true, memory_order_release);
    /* The only producer has stopped. Its record tokens precede this final wake. */
    if (sem_post(&records_ready) < 0) {
        io_failure("signal telemetry shutdown");
        pthread_cancel(writer);
    }
    pthread_join(writer, NULL);
    if (sem_destroy(&records_ready) < 0) io_failure("destroy telemetry notification");
    asynchronous = false;
}

static LogRecord *reserve_record(const char *event, const char *stream, uint64_t now,
                                 int64_t epoch, bool sequence, uint32_t st, uint32_t sq)
{
    unsigned index = atomic_load_explicit(&written, memory_order_relaxed);
    if (index - atomic_load_explicit(&consumed, memory_order_acquire) == LOG_QUEUE_CAPACITY) {
        atomic_store(&overflow, true);
        return NULL;
    }
    LogRecord *record = &records[index % LOG_QUEUE_CAPACITY];
    strcpy(record->event, token(event, sizeof(record->event)) ? event : "INVALID_EVENT");
    strcpy(record->stream, stream ? (token(stream, sizeof(record->stream)) ? stream : "INVALID_STREAM") : "");
    record->now = now;
    record->epoch = epoch;
    record->sequence = sequence;
    record->st = st;
    record->sq = sq;
    record->dataset = NULL;
    return record;
}

static void commit_record(void)
{
    unsigned index = atomic_load_explicit(&written, memory_order_relaxed);
    atomic_store_explicit(&written, index + 1, memory_order_release);
    /* sem_post never waits for the writer. Each consumed token drains one slot. */
    if (asynchronous && sem_post(&records_ready) < 0)
        atomic_store_explicit(&notification_failed, true, memory_order_release);
}

void device_log_event(const char *event,const char *stream,uint64_t now,int64_t epoch,bool sequence,uint32_t st,uint32_t sq,const char *detail)
{
    if (!asynchronous) { write_record(event,stream,now,epoch,sequence,st,sq,detail); return; }
    LogRecord *record = reserve_record(event,stream,now,epoch,sequence,st,sq);
    if (!record) return;
    size_t length = detail ? strnlen(detail, sizeof(record->detail.text) - 1) : 0;
    if (length) memcpy(record->detail.text, detail, length);
    record->detail.text[length] = '\0';
    commit_record();
}

void device_log_dataset(const char *event,const StreamConfig *config,uint64_t now,int64_t epoch,
                        uint32_t st,uint32_t sq,const SignalValue *values)
{
    LogRecord *record = reserve_record(event, config->stream_id, now, epoch, true, st, sq);
    if (!record) return;
    record->dataset = config;
    memcpy(record->detail.values, values, config->signal_count * sizeof(*values));
    commit_record();
}

static char *append_number(char *out, const char *end, uint64_t value)
{
    char digits[20];
    size_t count = 0;
    do { digits[count++] = (char)('0' + value % 10); value /= 10; } while (value);
    while (count && out != end) *out++ = digits[--count];
    return out;
}

void device_log_rt(const char *event,const char *stream,uint64_t now,int64_t epoch,bool sequence,
                   uint32_t st,uint32_t sq,const char *format,...)
{
    LogRecord *record = reserve_record(event, stream, now, epoch, sequence, st, sq);
    if (!record) return;
    va_list args;
    va_start(args, format);
    char *out = record->detail.text;
    const char *end = out + sizeof(record->detail.text) - 1;
    while (*format && out != end) {
        if (*format != '%') { *out++ = *format++; continue; }
        format++;
        if (*format == 's') {
            const char *value = va_arg(args, const char *);
            while (*value && out != end) *out++ = *value++;
        } else if (*format == 'd') {
            int value = va_arg(args, int);
            if (value < 0) *out++ = '-';
            out = append_number(out, end, value < 0 ? 0u - (unsigned)value : (unsigned)value);
        } else if (*format == 'u') out = append_number(out, end, va_arg(args, unsigned));
        else if (!strncmp(format, "zu", 2)) { out = append_number(out, end, va_arg(args, size_t)); format++; }
        else if (!strncmp(format, "llu", 3)) { out = append_number(out, end, va_arg(args, unsigned long long)); format += 2; }
        else { strcpy(record->detail.text, "format_error"); out = record->detail.text + strlen(record->detail.text); break; }
        format++;
    }
    va_end(args);
    *out = '\0';
    commit_record();
}
void device_logf(const char *event,const char *stream,uint64_t now,int64_t epoch,bool sequence,uint32_t st,uint32_t sq,const char *format,...) {
    char detail[2048];va_list args;va_start(args,format);int n=vsnprintf(detail,sizeof(detail),format,args);va_end(args);
    if(n<0){device_log_event(event,stream,now,epoch,sequence,st,sq,"format_error");return;}
    if((size_t)n>=sizeof(detail)){static const char marker[]=" [detail_format_truncated]";memcpy(detail+sizeof(detail)-sizeof(marker),marker,sizeof(marker));}
    device_log_event(event,stream,now,epoch,sequence,st,sq,detail);
}
