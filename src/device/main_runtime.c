#define _POSIX_C_SOURCE 200809L
#include "device_config.h"
#include "device_control.h"
#include "publisher_manager.h"
#include "subscriber_manager.h"
#include "device_log.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <signal.h>
#include <time.h>
#include <errno.h>
#include <math.h>
#include <unistd.h>
#include <pthread.h>
#include <sys/timerfd.h>
static volatile sig_atomic_t running=1;
static void stop_requested(int n){(void)n;running=0;}
static uint64_t log_time(void){return device_log_monotonic_ns()/1000000;}

static uint64_t earlier(uint64_t current, uint64_t other)
{
    return other && other < current ? other : current;
}

static int sleep_until(uint64_t deadline)
{
    struct timespec until = {
        .tv_sec = (time_t)(deadline / 1000000000),
        .tv_nsec = (long)(deadline % 1000000000)
    };
    int error;
    do {
        error = clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &until, NULL);
    } while (error == EINTR && running);
    return error == EINTR ? 0 : error;
}

typedef struct {
    struct pollfd fds[DEVICE_MAX_STREAMS+1];
    nfds_t count;
    uint64_t armed_ns;
} RuntimeWait;

static bool prepare_rx_wait(RuntimeWait *wait, const SubscriberManager *subscribers)
{
    int timer = timerfd_create(CLOCK_MONOTONIC, TFD_NONBLOCK | TFD_CLOEXEC);
    if(timer<0)return false;
    wait->fds[0]=(struct pollfd){.fd=timer,.events=POLLIN};
    wait->count=subscribers->count+1;
    for(size_t i=0;i<subscribers->count;i++)
        wait->fds[i+1]=(struct pollfd){.fd=subscribers->items[i].fd,.events=POLLIN};
    return true;
}

static bool wait_for_rx(RuntimeWait *wait, uint64_t deadline)
{
    if(wait->armed_ns!=deadline) {
        struct itimerspec until={.it_value={
            .tv_sec=(time_t)(deadline/1000000000),.tv_nsec=(long)(deadline%1000000000)
        }};
        if(timerfd_settime(wait->fds[0].fd,TFD_TIMER_ABSTIME,&until,NULL)<0)return false;
        wait->armed_ns=deadline;
    }
    int ready;
    do {
        ready=poll(wait->fds,wait->count,-1);
    } while(ready<0 && errno==EINTR && running);
    if(ready<0)return !running && errno==EINTR;
    if(wait->fds[0].revents&(POLLERR|POLLHUP|POLLNVAL))return false;
    if(wait->fds[0].revents&POLLIN) {
        uint64_t expirations;
        if(read(wait->fds[0].fd,&expirations,sizeof(expirations))!=(ssize_t)sizeof(expirations))
            return !running && errno==EINTR;
        wait->armed_ns=0;
    }
    return true;
}
static void usage(const char *p){fprintf(stderr,"Usage: %s --config DEVICE.json [--publish-only | --receive-only] [--duration-seconds N] [--log-dir /absolute/path] [--control-dir /absolute/private/path]\n       %s --check-config DEVICE.json\n",p,p);}
static bool parse_duration(const char *text,double *out) {
    if(!text||!*text)return false;
    char *end=NULL;errno=0;double n=strtod(text,&end);if(errno||end==text||*end||!isfinite(n)||n<=0)return false;*out=n;return true;
}
int main(int argc,char **argv) {
    const char *path=NULL;const char *log_dir=NULL;bool pub=true,rx=true,mode_set=false,cli_duration=false;double duration=0;
    const char *control_dir=NULL;
    DeviceControl control={0};
    RuntimeWait rx_wait={0};
    DeviceConfig config={0};char error[512]={0};
    if(argc==3&&!strcmp(argv[1],"--check-config")) {
        if(!device_config_load(argv[2],&config,error,sizeof(error))){fprintf(stderr,"CONFIG_ERROR: %s\n",error);return 1;}
        device_config_print(&config);puts("CONFIG_OK: typed device model loaded; no sockets, no publications, no scenario execution");device_config_free(&config);return 0;
    }
    for(int i=1;i<argc;i++) {
        if(!strcmp(argv[i],"--log-dir")&&i+1<argc&&!log_dir)log_dir=argv[++i];
        else if(!strcmp(argv[i],"--control-dir")&&i+1<argc&&!control_dir)control_dir=argv[++i];
        else if(!strcmp(argv[i],"--config")&&i+1<argc&&!path)path=argv[++i];
        else if(!strcmp(argv[i],"--duration-seconds")&&i+1<argc&&!cli_duration){if(!parse_duration(argv[++i],&duration)){usage(argv[0]);return 2;}cli_duration=true;}
        else if(!strcmp(argv[i],"--publish-only")&&!mode_set){pub=true;rx=false;mode_set=true;}
        else if(!strcmp(argv[i],"--receive-only")&&!mode_set){pub=false;rx=true;mode_set=true;}
        else{usage(argv[0]);return 2;}
    }
    if(!path){usage(argv[0]);return 2;}
    if(!device_config_load(path,&config,error,sizeof(error))){fprintf(stderr,"CONFIG_ERROR: %s\n",error);return 1;}
    size_t publications=pub?config.publication_count:0,subscriptions=rx?config.subscription_count:0;
    if(!publications&&!subscriptions){fprintf(stderr,"CONFIG_ERROR: selected mode has no streams\n");device_config_free(&config);return 1;}
    if(!cli_duration&&config.duration_is_set)duration=config.duration_s;
    uint64_t now=device_log_monotonic_ns();if(!now){device_config_free(&config);return 1;}
    char run[96];snprintf(run,sizeof(run),"dev-%ld-%llu",(long)getpid(),(unsigned long long)(now/1000000));
    if(log_dir&&!device_log_set_directory(log_dir)){fprintf(stderr,"LOG_ERROR: %s\n",device_log_error());device_config_free(&config);return 1;}
    if(!device_log_init(config.experiment_id,config.device_id,run)){fprintf(stderr,"LOG_ERROR: %s\n",device_log_error());device_config_free(&config);return 1;}
    struct sigaction action;memset(&action,0,sizeof(action));action.sa_handler=stop_requested;sigemptyset(&action.sa_mask);
    if(sigaction(SIGINT,&action,NULL)||sigaction(SIGTERM,&action,NULL)){device_log_event("ERROR",NULL,log_time(),-1,false,0,0,"reason=sigaction");device_config_free(&config);return 1;}
    setvbuf(stdout,NULL,_IOLBF,0);
    device_logf("LOG_OPENED",NULL,log_time(),-1,false,0,0,"path=%s",device_log_path());PublisherManager publishers={0};SubscriberManager subscribers={0};
    const char *mode=pub?(rx?"combined":"publish-only"):"receive-only";
    device_log_event("CONFIG_ACCEPTED",NULL,log_time(),-1,false,0,0,"stage=typed_loader validation=existing_profile_checks");
    device_logf("DEVICE_STARTING",NULL,log_time(),-1,false,0,0,"mode=%s publications=%zu subscriptions=%zu scenario=DISABLED duration_s=%.9g duration_source=%s",mode,publications,subscriptions,duration,cli_duration?"cli":(config.duration_is_set?"config":"none"));
    int result=1;const char *reason="initialization_error";
    if(subscriptions&&!subscriber_manager_init(&subscribers,&config,error,sizeof(error)))goto cleanup;
    if(subscriptions&&!prepare_rx_wait(&rx_wait,&subscribers)) {
        strcpy(error,"cannot create monotonic RX timer");goto cleanup;
    }
    now=device_log_monotonic_ns();
    if(!now){strcpy(error,"monotonic clock failed");goto cleanup;}
    if(publications&&!publisher_manager_init(&publishers,&config,now,error,sizeof(error)))goto cleanup;

    /* Workers inherit this mask. Only the loop thread handles stop signals. */
    sigset_t worker_signals, previous_mask;
    sigemptyset(&worker_signals);
    sigaddset(&worker_signals, SIGINT);
    sigaddset(&worker_signals, SIGTERM);
    if (pthread_sigmask(SIG_BLOCK, &worker_signals, &previous_mask)) {
        strcpy(error,"cannot configure worker signal mask");goto cleanup;
    }
    if(control_dir&&publications&&!device_control_open(&control,control_dir,run,&publishers,error,sizeof(error)))goto cleanup;
    uint64_t start=device_log_monotonic_ns();
    if(!start){strcpy(error,"monotonic clock failed");goto cleanup;}
    device_logf("DEVICE_STARTED",NULL,start/1000000,-1,false,0,0,"mode=%s publications=%zu subscriptions=%zu",mode,publications,subscriptions);
    if (!device_log_start_async()) {
        snprintf(error,sizeof(error),"%s",device_log_error());goto cleanup;
    }
    if (pthread_sigmask(SIG_SETMASK, &previous_mask, NULL)) {
        strcpy(error,"cannot restore runtime signal mask");goto cleanup;
    }

    const uint64_t service_period = 1000000;
    uint64_t service_due = start;
    uint64_t stop_due = 0;
    if (duration > 0 && duration < (double)((UINT64_MAX - start) / 1000000000))
        stop_due = start + (uint64_t)(duration * 1000000000.0);
    result=0;reason="signal";
    while(running) {
        if(!device_log_ok()){result=1;reason="logging_error";break;}
        now=device_log_monotonic_ns();
        if(!now){strcpy(error,"monotonic clock failed");result=1;reason="clock_error";break;}
        if(stop_due && now>=stop_due){reason="duration";break;}

        device_control_tick(&control,now);
        now=device_log_monotonic_ns();
        if(!now){strcpy(error,"monotonic clock failed");result=1;reason="clock_error";break;}
        if(publications&&!publisher_manager_tick(&publishers,now,error,sizeof(error))){result=1;reason="publication_error";break;}
        if(subscriptions&&!subscriber_manager_tick(&subscribers,rx_wait.fds+1,now/1000000,error,sizeof(error))){result=1;reason="subscription_error";break;}

        uint64_t after=device_log_monotonic_ns();
        if(!after){strcpy(error,"monotonic clock failed");result=1;reason="clock_error";break;}
        if(after>=service_due)service_due+=((after-service_due)/service_period+1)*service_period;
        uint64_t wake=earlier(service_due,device_control_deadline(&control));
        wake=earlier(wake,publisher_manager_deadline(&publishers));
        wake=earlier(wake,subscriber_manager_deadline(&subscribers));
        wake=earlier(wake,stop_due);
        if(subscriptions ? !wait_for_rx(&rx_wait,wake) : sleep_until(wake)!=0) {
            strcpy(error,"absolute wait failed");result=1;reason="clock_error";break;
        }
    }
cleanup:
    if(rx_wait.count)close(rx_wait.fds[0].fd);
    device_control_close(&control);
    device_log_stop_async();
    if(!device_log_ok() && !error[0]) {
        snprintf(error,sizeof(error),"%s",device_log_error());result=1;reason="logging_error";
    }
    if(result)device_logf("ERROR",NULL,log_time(),-1,false,0,0,"reason=%s message=%s",reason,error);
    if(publishers.items)for(size_t i=0;i<publishers.count;i++)device_logf("PUBLICATION_SUMMARY",publishers.items[i].config->stream_id,log_time(),-1,false,0,0,"attempts=%llu",(unsigned long long)publishers.items[i].attempts);
    if(subscribers.items)subscriber_manager_summary(&subscribers);
    publisher_manager_free(&publishers);subscriber_manager_free(&subscribers);
    if(!device_log_ok()){result=1;reason="logging_error";}
    device_logf("DEVICE_STOPPED",NULL,log_time(),-1,false,0,0,"reason=%s exit_code=%d",reason,result);
    if(!device_log_close()){fprintf(stderr,"LOG_CLOSE_ERROR: %s\n",device_log_error());result=1;}
    device_config_free(&config);return result;
}
