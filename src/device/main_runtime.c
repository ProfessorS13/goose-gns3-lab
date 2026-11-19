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
static volatile sig_atomic_t running=1;
static void stop_requested(int n){(void)n;running=0;}
static bool monotonic_ms(uint64_t *out) {
    struct timespec t;if(clock_gettime(CLOCK_MONOTONIC,&t))return false;
    *out=(uint64_t)t.tv_sec*1000+(uint64_t)t.tv_nsec/1000000;return true;
}
static uint64_t log_time(void){uint64_t now=0;(void)monotonic_ms(&now);return now;}
static void usage(const char *p){fprintf(stderr,"Usage: %s --config DEVICE.json [--publish-only | --receive-only] [--duration-seconds N] [--log-dir /absolute/path] [--control-dir /absolute/private/path]\n       %s --check-config DEVICE.json\n",p,p);}
static bool parse_duration(const char *text,double *out) {
    if(!text||!*text)return false;
    char *end=NULL;errno=0;double n=strtod(text,&end);if(errno||end==text||*end||!isfinite(n)||n<=0)return false;*out=n;return true;
}
int main(int argc,char **argv) {
    const char *path=NULL;const char *log_dir=NULL;bool pub=true,rx=true,mode_set=false,cli_duration=false;double duration=0;
    const char *control_dir=NULL;
    DeviceControl control={.fd=-1};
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
    uint64_t now=0,start=0;if(!monotonic_ms(&now)){device_config_free(&config);return 1;}
    char run[96];snprintf(run,sizeof(run),"dev-%ld-%llu",(long)getpid(),(unsigned long long)now);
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
    if(!monotonic_ms(&now)){snprintf(error,sizeof(error),"monotonic clock failed");goto cleanup;}
    if(publications&&!publisher_manager_init(&publishers,&config,now,error,sizeof(error)))goto cleanup;
    if(control_dir&&publications&&!device_control_open(&control,control_dir,run,error,sizeof(error)))goto cleanup;
    if(!monotonic_ms(&start)){snprintf(error,sizeof(error),"monotonic clock failed");goto cleanup;}
    device_logf("DEVICE_STARTED",NULL,start,-1,false,0,0,"mode=%s publications=%zu subscriptions=%zu",mode,publications,subscriptions);
    result=0;reason="signal";
    while(running) {
        if(!device_log_ok()){snprintf(error,sizeof(error),"%s",device_log_error());result=1;reason="logging_error";break;}
        if(!monotonic_ms(&now)){snprintf(error,sizeof(error),"monotonic clock failed");result=1;reason="clock_error";break;}
        if(duration>0&&(double)(now-start)/1000.0>=duration){reason="duration";break;}
        if(subscriptions&&!subscriber_manager_tick(&subscribers,now,error,sizeof(error))){result=1;reason="subscription_error";break;}
        if(!running)break;
        if(!monotonic_ms(&now)){snprintf(error,sizeof(error),"monotonic clock failed");result=1;reason="clock_error";break;}
        if(!device_log_ok()){snprintf(error,sizeof(error),"%s",device_log_error());result=1;reason="logging_error";break;}
        device_control_tick(&control,&publishers,now);
        if(!device_log_ok()){snprintf(error,sizeof(error),"%s",device_log_error());result=1;reason="logging_error";break;}
        if(publications&&!publisher_manager_tick(&publishers,now,error,sizeof(error))){result=1;reason="publication_error";break;}
        if(!device_log_ok()){snprintf(error,sizeof(error),"%s",device_log_error());result=1;reason="logging_error";break;}
        struct timespec pause={0,1000000};nanosleep(&pause,NULL);
    }
cleanup:
    device_control_close(&control);
    if(result)device_logf("ERROR",NULL,log_time(),-1,false,0,0,"reason=%s message=%s",reason,error);
    if(publishers.items)for(size_t i=0;i<publishers.count;i++)device_logf("PUBLICATION_SUMMARY",publishers.items[i].config->stream_id,log_time(),-1,false,0,0,"attempts=%llu",(unsigned long long)publishers.items[i].attempts);
    if(subscribers.items)subscriber_manager_summary(&subscribers);
    publisher_manager_free(&publishers);subscriber_manager_free(&subscribers);
    if(!device_log_ok()){result=1;reason="logging_error";}
    device_logf("DEVICE_STOPPED",NULL,log_time(),-1,false,0,0,"reason=%s exit_code=%d",reason,result);
    if(!device_log_close()){fprintf(stderr,"LOG_CLOSE_ERROR: %s\n",device_log_error());result=1;}
    device_config_free(&config);return result;
}
