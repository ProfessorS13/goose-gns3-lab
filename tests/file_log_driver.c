#include "device_log.h"
#include <stdio.h>
#include <string.h>
#include <unistd.h>
int main(int argc,char **argv) {
    const char *mode=argc>1?argv[1]:"normal";
    if(!strcmp(mode,"relative"))return device_log_set_directory("relative")?1:0;
    if(!strcmp(mode,"traversal"))return device_log_init("exp","..","run")?1:0;
    if(!device_log_init("exp","uso-01","run")){fprintf(stderr,"%s\n",device_log_error());return 3;}
    if(!strcmp(mode,"context")){fprintf(stderr,"PATH=%s\n",device_log_path());return device_log_close()?0:4;}
    device_log_event("STATE_ACCEPTED","uso01.measurements",123,1,true,2,3,"[0,0,false]");
    if(!strcmp(mode,"escape"))device_log_event("ERROR",NULL,124,-1,false,0,0,"A\nB\r\t");
    if(!strcmp(mode,"flush"))_exit(device_log_ok()?0:5);
    if(!device_log_close())return 4;
    return device_log_ok()?6:0;
}
