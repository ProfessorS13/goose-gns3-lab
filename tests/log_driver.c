#include "device_log.h"
#include <stdio.h>
#include <string.h>
int main(int argc,char **argv) {
    const char *arg=argc>1?argv[1]:"normal";
    if(!strcmp(arg,"invalid"))return device_log_init("bad\nvalue","uso-01","run-1")?1:0;
    if(!device_log_init("exp-007-unified-base","uso-01","dev-test"))return 2;
    if(!strcmp(arg,"double"))return device_log_init("other","other","other")?1:0;
    if(!strcmp(arg,"run")){puts(device_log_run());return 0;}
    if(!strcmp(arg,"escape")){device_log_event("ERROR",NULL,10,-1,false,0,0,"line1\nline2\r\t");return 0;}
    if(!strcmp(arg,"long")){char b[7000];memset(b,'x',sizeof(b)-1);b[sizeof(b)-1]=0;device_log_event("ERROR",NULL,10,-1,false,0,0,b);return 0;}
    if(!strcmp(arg,"format")){char b[3000];memset(b,'x',sizeof(b)-1);b[sizeof(b)-1]=0;device_logf("ERROR",NULL,10,-1,false,0,0,"%s",b);return 0;}
    device_log_event("MESSAGE_RECEIVED","uso01.measurements",123,2,true,1,7,"stage=library_callback");return 0;
}
