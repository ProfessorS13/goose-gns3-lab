#include "device_config.h"
#include <json-c/json.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdarg.h>
#include <ctype.h>
#include <math.h>
#include <float.h>

typedef struct { bool ok; char *error; size_t size; } Check;
static void bad(Check *c,const char *fmt,...) {
    if(c->ok && c->error && c->size) {
        va_list ap;va_start(ap,fmt);vsnprintf(c->error,c->size,fmt,ap);va_end(ap);
    }
    c->ok=false;
}
static bool shape(Check *c,struct json_object *o,const char *const *keys,size_t count) {
    if(!o || !json_object_is_type(o,json_type_object)) {bad(c,"expected object");return false;}
    if((size_t)json_object_object_length(o)!=count) {bad(c,"unexpected/missing object fields");return false;}
    for(size_t i=0;i<count;i++) {
        struct json_object *v=NULL;
        if(!json_object_object_get_ex(o,keys[i],&v)) {bad(c,"missing field: %s",keys[i]);return false;}
    }
    return true;
}
#define SHAPE(c,o,...) shape((c),(o),(const char *const[]){__VA_ARGS__},sizeof((const char *const[]){__VA_ARGS__})/sizeof(char *))
static struct json_object *field(Check *c,struct json_object *o,const char *key,enum json_type type) {
    struct json_object *v=NULL;
    if(!o || !json_object_object_get_ex(o,key,&v) || !json_object_is_type(v,type)) {bad(c,"missing/wrong type: %s",key);return NULL;}
    return v;
}
static const char *text(Check *c,struct json_object *o,const char *key,size_t max) {
    struct json_object *v=field(c,o,key,json_type_string);
    if(!v) return "";
    const char *s=json_object_get_string(v);
    size_t n=(size_t)json_object_get_string_len(v);
    if(!n || n>max || strlen(s)!=n) bad(c,"empty/too long/NUL string: %s",key);
    return s;
}
static bool identifier(const char *s) {
    size_t n=strlen(s);
    if(n<1 || n>64) return false;
    for(size_t i=0;i<n;i++) {
        unsigned char x=(unsigned char)s[i];
        bool alpha=(x>='a'&&x<='z')||(x>='A'&&x<='Z')||(x>='0'&&x<='9');
        if(!alpha && (i==0 || (x!='.'&&x!='_'&&x!='-'))) return false;
    }
    return true;
}
static bool hex_string(const char *s,size_t len) {
    if(strlen(s)!=len) return false;
    for(size_t i=0;i<len;i++) if(!((s[i]>='0'&&s[i]<='9')||(s[i]>='a'&&s[i]<='f'))) return false;
    return true;
}
static uint32_t uint_value(Check *c,struct json_object *o,const char *key,uint32_t lo,uint32_t hi) {
    struct json_object *v=field(c,o,key,json_type_int);
    if(!v) return 0;
    int64_t n=json_object_get_int64(v);
    if(n<(int64_t)lo || n>(int64_t)hi) {bad(c,"out of range: %s",key);return 0;}
    return (uint32_t)n;
}
static int hex_digit(char c)
{
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    if (c >= 'A' && c <= 'F') return c - 'A' + 10;
    return -1;
}

bool signal_parse_value(SignalType type, struct json_object *value, SignalValue *out)
{
    switch (type) {
        case SIGNAL_BOOLEAN:
            if (!json_object_is_type(value, json_type_boolean)) return false;
            out->boolean = json_object_get_boolean(value);
            return true;
        case SIGNAL_INT32:
        case SIGNAL_QUALITY: {
            if (!json_object_is_type(value, json_type_int)) return false;
            int64_t n = json_object_get_int64(value);
            if (type == SIGNAL_QUALITY) {
                if (n < 0 || n >= (1 << DEVICE_QUALITY_BITS)) return false;
                out->quality = (uint16_t)n;
            } else {
                if (n < INT32_MIN || n > INT32_MAX) return false;
                out->integer = (int32_t)n;
            }
            return true;
        }
        case SIGNAL_FLOAT32: {
            if (!json_object_is_type(value, json_type_int) && !json_object_is_type(value, json_type_double)) return false;
            double n = json_object_get_double(value);
            if (!isfinite(n) || fabs(n) > FLT_MAX) return false;
            out->real = (float)n;
            return true;
        }
        case SIGNAL_UTC_TIME: {
            if (!json_object_is_type(value, json_type_string) || json_object_get_string_len(value) != 16) return false;
            const char *s = json_object_get_string(value);
            for (size_t i = 0; i < sizeof(out->utc_time); i++) {
                int hi = hex_digit(s[2*i]), lo = hex_digit(s[2*i+1]);
                if (hi < 0 || lo < 0) return false;
                out->utc_time[i] = (uint8_t)((hi << 4) | lo);
            }
            return true;
        }
    }
    return false;
}

bool signal_values_equal(SignalType type, SignalValue a, SignalValue b)
{
    switch (type) {
        case SIGNAL_BOOLEAN: return a.boolean == b.boolean;
        case SIGNAL_INT32: return a.integer == b.integer;
        case SIGNAL_FLOAT32: return memcmp(&a.real, &b.real, sizeof(a.real)) == 0;
        case SIGNAL_QUALITY: return a.quality == b.quality;
        case SIGNAL_UTC_TIME: return memcmp(a.utc_time, b.utc_time, sizeof(a.utc_time)) == 0;
    }
    return false;
}

static size_t ber_tlv_size(size_t content_size)
{
    /* A stream definition fits within 16-bit BER lengths. */
    size_t length_bytes = content_size < 128 ? 1 : (content_size < 256 ? 2 : 3);
    return 1 + length_bytes + content_size;
}

static bool fits_ethernet_payload(Check *c, const StreamConfig *s)
{
    /* Same worst-case BER bound as generate_dataset.max_frame_bytes.
       Include APPID/Length/Reserved (8 bytes) in the Ethernet MTU. */
    static const size_t content_bytes[] = {
        [SIGNAL_BOOLEAN] = 1, [SIGNAL_INT32] = 5, [SIGNAL_FLOAT32] = 5,
        [SIGNAL_QUALITY] = 3, [SIGNAL_UTC_TIME] = 8
    };
    size_t data_bytes = 0;
    for (size_t i = 0; i < s->signal_count; i++)
        data_bytes += ber_tlv_size(content_bytes[s->signals[i].type]);
    size_t references = ber_tlv_size(strlen(s->gocb_ref)) + ber_tlv_size(strlen(s->dataset_ref))
                      + ber_tlv_size(strlen(s->go_id));
    size_t fixed_fields = 5 * ber_tlv_size(5) + ber_tlv_size(8) + 2 * ber_tlv_size(1);
    size_t payload = 8 + ber_tlv_size(references + fixed_fields + ber_tlv_size(data_bytes));
    if (payload <= 1500) return true;
    bad(c, "%s: maximum GOOSE Ethernet payload %zu exceeds MTU 1500", s->stream_id, payload);
    return false;
}

static bool parse_signals(Check *c,struct json_object *data,StreamConfig *s) {
    if(!data) return false;
    s->signal_count=json_object_array_length(data);
    if(s->signal_count<1 || s->signal_count>DEVICE_MAX_SIGNALS) {bad(c,"signal count must be 1..%d", DEVICE_MAX_SIGNALS);return false;}
    s->signals=calloc(s->signal_count,sizeof(*s->signals));
    if(!s->signals) {bad(c,"allocation failure");return false;}
    for(size_t i=0;i<s->signal_count;i++) {
        struct json_object *e=json_object_array_get_idx(data,i),*v=NULL;
        if(!SHAPE(c,e,"name","type","initial")) return false;
        SignalConfig *signal=&s->signals[i];
        signal->name=text(c,e,"name",64);
        const char *type=text(c,e,"type",16);
        if(!c->ok) return false;
        if(!identifier(signal->name)) {bad(c,"invalid signal name");return false;}
        for(size_t j=0;j<i;j++) if(!strcmp(s->signals[j].name,signal->name)) {bad(c,"duplicate signal name: %s",signal->name);return false;}
        json_object_object_get_ex(e,"initial",&v);
        if (!strcmp(type,"BOOLEAN")) signal->type=SIGNAL_BOOLEAN;
        else if (!strcmp(type,"INT32")) signal->type=SIGNAL_INT32;
        else if (!strcmp(type,"FLOAT32")) signal->type=SIGNAL_FLOAT32;
        else if (!strcmp(type,"QUALITY")) signal->type=SIGNAL_QUALITY;
        else if (!strcmp(type,"UTC_TIME")) signal->type=SIGNAL_UTC_TIME;
        else {bad(c,"unsupported signal type: %s",type);return false;}
        if (!signal_parse_value(signal->type, v, &signal->initial)) {
            bad(c, "invalid %s initial for %s", type, signal->name); return false;
        }
    }
    return true;
}
static bool parse_stream(Check *c,struct json_object *o,StreamConfig *s) {
    if(!SHAPE(c,o,"stream_id","publisher","goose","dataset")) return false;
    s->stream_id=text(c,o,"stream_id",64);s->publisher=text(c,o,"publisher",64);
    if(!c->ok) return false;
    if(!identifier(s->stream_id)||!identifier(s->publisher)) {bad(c,"invalid stream/publisher identifier");return false;}
    struct json_object *g=field(c,o,"goose",json_type_object);
    if(!SHAPE(c,g,"appid","destination_mac","gocb_ref","dataset_ref","go_id","conf_rev","vlan","timing")) return false;
    s->appid=(uint16_t)uint_value(c,g,"appid",0,65535);
    s->gocb_ref=text(c,g,"gocb_ref",129);s->dataset_ref=text(c,g,"dataset_ref",129);s->go_id=text(c,g,"go_id",129);
    s->conf_rev=uint_value(c,g,"conf_rev",1,UINT32_MAX);
    const char *mac=text(c,g,"destination_mac",17);
    if(!c->ok) return false;
    if(strlen(mac)!=17) {bad(c,"MAC length");return false;}
    for(size_t i=0;i<6;i++) {
        size_t pos=i*3;
        if(!isxdigit((unsigned char)mac[pos])||!isxdigit((unsigned char)mac[pos+1])||(i<5 && mac[pos+2]!=':')) {bad(c,"MAC syntax");return false;}
        char pair[3]={mac[pos],mac[pos+1],0};s->destination_mac[i]=(uint8_t)strtoul(pair,NULL,16);
    }
    if(s->destination_mac[0]!=1||s->destination_mac[1]!=12||s->destination_mac[2]!=205||s->destination_mac[3]!=1||s->destination_mac[4]>1) {bad(c,"MAC outside project profile");return false;}
    struct json_object *vlan=field(c,g,"vlan",json_type_object);
    if(!SHAPE(c,vlan,"enabled","vid","pcp")) return false;
    struct json_object *enabled=field(c,vlan,"enabled",json_type_boolean);
    if(enabled) s->vlan_enabled=json_object_get_boolean(enabled);
    s->vid=(uint16_t)uint_value(c,vlan,"vid",0,4094);s->pcp=(uint8_t)uint_value(c,vlan,"pcp",0,7);
    if(!c->ok) return false;
    if(!s->vlan_enabled && (s->vid||s->pcp)) {bad(c,"disabled VLAN requires zero VID/PCP");return false;}
    struct json_object *timing=field(c,g,"timing",json_type_object);
    if(!SHAPE(c,timing,"profile_kind","retransmission_intervals_ms","steady_interval_ms","tal_ms")) return false;
    const char *profile=text(c,timing,"profile_kind",16);
    bool nps=!strcmp(profile,"nps");
    if(!nps && strcmp(profile,"debug")) bad(c,"unsupported timing profile");
    s->steady_interval_ms=uint_value(c,timing,"steady_interval_ms",1,INT32_MAX);
    s->tal_ms=uint_value(c,timing,"tal_ms",1,UINT32_MAX);
    struct json_object *a=field(c,timing,"retransmission_intervals_ms",json_type_array);
    if(!c->ok || !a) return false;
    s->interval_count=json_object_array_length(a);
    if(s->interval_count<1||s->interval_count>DEVICE_MAX_INTERVALS) {bad(c,"interval count must be 1..1024");return false;}
    s->retransmission_intervals_ms=calloc(s->interval_count,sizeof(uint32_t));
    if(!s->retransmission_intervals_ms) {bad(c,"allocation failure");return false;}
    if(s->tal_ms<=s->steady_interval_ms) {bad(c,"TAL must exceed steady interval");return false;}
    for(size_t i=0;i<s->interval_count;i++) {
        struct json_object *x=json_object_array_get_idx(a,i);
        if(!json_object_is_type(x,json_type_int)) {bad(c,"interval type");return false;}
        int64_t n=json_object_get_int64(x);
        if(n<1||n>INT32_MAX||(uint64_t)n>=s->tal_ms) {bad(c,"interval range/TAL");return false;}
        if(nps && ((uint64_t)n>s->steady_interval_ms || (i && (uint64_t)n<s->retransmission_intervals_ms[i-1]))) {
            bad(c,"NPS intervals must be nondecreasing up to the steady interval"); return false;
        }
        s->retransmission_intervals_ms[i]=(uint32_t)n;
    }
    return parse_signals(c,field(c,o,"dataset",json_type_array),s) && fits_ethernet_payload(c,s);
}
static bool same_address(const StreamConfig *a,const StreamConfig *b) {
    return a->vlan_enabled==b->vlan_enabled && a->vid==b->vid && a->appid==b->appid && !memcmp(a->destination_mac,b->destination_mac,6);
}
static bool parse_stream_array(Check *c,struct json_object *root,const char *key,StreamConfig **out,size_t *count) {
    struct json_object *a=field(c,root,key,json_type_array);if(!a) return false;
    *count=json_object_array_length(a);
    if(*count>DEVICE_MAX_STREAMS) {bad(c,"at most 64 streams per direction");*count=0;return false;}
    if(!*count) return true;
    *out=calloc(*count,sizeof(**out));if(!*out) {bad(c,"allocation failure");*count=0;return false;}
    for(size_t i=0;i<*count;i++) {
        if(!parse_stream(c,json_object_array_get_idx(a,i),&(*out)[i])) return false;
        for(size_t j=0;j<i;j++) {
            if(!strcmp((*out)[i].stream_id,(*out)[j].stream_id)) {bad(c,"duplicate stream_id in %s",key);return false;}
            if(!strcmp((*out)[i].gocb_ref,(*out)[j].gocb_ref)||same_address(&(*out)[i],&(*out)[j])) {bad(c,"ambiguous stream identity in %s",key);return false;}
        }
    }
    return true;
}
static struct json_object *load_document(Check *c,const char *path) {
    FILE *f=fopen(path,"rb");if(!f) {bad(c,"cannot open config: %s",path);return NULL;}
    if(fseek(f,0,SEEK_END)) {fclose(f);bad(c,"cannot seek config");return NULL;}
    long n=ftell(f);
    if(n<1||n>1048576||fseek(f,0,SEEK_SET)) {fclose(f);bad(c,"config size must be 1..1048576 bytes");return NULL;}
    char *buf=calloc((size_t)n+1,1);
    if(!buf) {fclose(f);bad(c,"allocation failure");return NULL;}
    size_t got=fread(buf,1,(size_t)n,f);fclose(f);
    if(got!=(size_t)n || memchr(buf,0,(size_t)n)) {free(buf);bad(c,"config read/NUL error");return NULL;}
    struct json_tokener *t=json_tokener_new();
    if(!t) {free(buf);bad(c,"allocation failure");return NULL;}
    json_tokener_set_flags(t,JSON_TOKENER_STRICT|JSON_TOKENER_VALIDATE_UTF8);
    struct json_object *o=json_tokener_parse_ex(t,buf,(int)n+1);
    size_t end=json_tokener_get_parse_end(t);
    while(end<(size_t)n && isspace((unsigned char)buf[end])) end++;
    bool valid=json_tokener_get_error(t)==json_tokener_success && end>=(size_t)n && o && json_object_is_type(o,json_type_object);
    json_tokener_free(t);free(buf);
    if(!valid) {if(o) json_object_put(o);bad(c,"invalid JSON document");return NULL;}
    return o;
}
void device_config_free(DeviceConfig *d) {
    if(!d) return;
    StreamConfig *arrays[2]={d->publications,d->subscriptions};size_t counts[2]={d->publication_count,d->subscription_count};
    for(size_t k=0;k<2;k++) {
        if(arrays[k]) for(size_t i=0;i<counts[k];i++) {free(arrays[k][i].signals);free(arrays[k][i].retransmission_intervals_ms);}
        free(arrays[k]);
    }
    if(d->_document) json_object_put((struct json_object*)d->_document);
    memset(d,0,sizeof(*d));
}
bool device_config_load(const char *path,DeviceConfig *out,char *error,size_t size) {
    Check c={true,error,size};DeviceConfig d={0};
    if(error && size) error[0]=0;
    if(!out) {bad(&c,"null output");return false;}
    struct json_object *root=load_document(&c,path);d._document=root;
    if(!root) goto failure;
    if(!SHAPE(&c,root,"device_config_version","project_id","source_project_sha256","libiec61850_commit","experiment","device","publications","subscriptions")) goto failure;
    if(strcmp(text(&c,root,"device_config_version",16),"0.2")) bad(&c,"expected device config version 0.2");
    d.project_id=text(&c,root,"project_id",64);d.source_project_sha256=text(&c,root,"source_project_sha256",64);d.libiec61850_commit=text(&c,root,"libiec61850_commit",40);
    if(!c.ok) goto failure;
    if(!identifier(d.project_id)||!hex_string(d.source_project_sha256,64)||strcmp(d.libiec61850_commit,"6e265c54af66ea686453b6d31c4dcce1cf7ad2bd")) {bad(&c,"invalid project/hash/unsupported library commit");goto failure;}
    struct json_object *dev=field(&c,root,"device",json_type_object);
    if(!SHAPE(&c,dev,"device_id","role","interface")) goto failure;
    d.device_id=text(&c,dev,"device_id",64);d.interface_name=text(&c,dev,"interface",255);
    const char *role=text(&c,dev,"role",16);
    if(!c.ok) goto failure;
    if(!identifier(d.device_id)) {bad(&c,"invalid device_id");goto failure;}
    if(!strcmp(role,"uso")) d.role=ROLE_USO;
    else if(!strcmp(role,"kc")) d.role=ROLE_KC;
    else {bad(&c,"unsupported role");goto failure;}
    struct json_object *exp=field(&c,root,"experiment",json_type_object);
    if(!SHAPE(&c,exp,"experiment_id","duration_s","on_scenario_end")) goto failure;
    d.experiment_id=text(&c,exp,"experiment_id",64);
    const char *end=text(&c,exp,"on_scenario_end",32);
    if(!c.ok) goto failure;
    if(!identifier(d.experiment_id)) {bad(&c,"invalid experiment_id");goto failure;}
    if(!strcmp(end,"continue_exchange")) d.on_scenario_end=END_CONTINUE_EXCHANGE;
    else if(!strcmp(end,"stop_experiment")) d.on_scenario_end=END_STOP_EXPERIMENT;
    else {bad(&c,"unsupported scenario end policy");goto failure;}
    struct json_object *duration=NULL;json_object_object_get_ex(exp,"duration_s",&duration);
    if(duration) {
        if(!(json_object_is_type(duration,json_type_int)||json_object_is_type(duration,json_type_double))) {bad(&c,"duration type");goto failure;}
        d.duration_s=json_object_get_double(duration);d.duration_is_set=true;
        if(!isfinite(d.duration_s)||d.duration_s<=0) {bad(&c,"duration must be finite and positive");goto failure;}
    }
    if(!parse_stream_array(&c,root,"publications",&d.publications,&d.publication_count)) goto failure;
    if(!parse_stream_array(&c,root,"subscriptions",&d.subscriptions,&d.subscription_count)) goto failure;
    if(!d.publication_count&&!d.subscription_count) {bad(&c,"device has no streams");goto failure;}
    for(size_t i=0;i<d.publication_count;i++) if(strcmp(d.publications[i].publisher,d.device_id)) {bad(&c,"publication publisher differs from device_id");goto failure;}
    *out=d;return true;
failure:
    device_config_free(&d);return false;
}
static const char *type_name(SignalType t) {
    switch(t) {case SIGNAL_BOOLEAN:return "BOOLEAN";case SIGNAL_INT32:return "INT32";case SIGNAL_FLOAT32:return "FLOAT32";
        case SIGNAL_QUALITY:return "QUALITY";case SIGNAL_UTC_TIME:return "UTC_TIME";}
    return "UNKNOWN";
}
void device_config_print(const DeviceConfig *d) {
    printf("DEVICE id=%s role=%s interface=%s project=%s experiment=%s\n",d->device_id,d->role==ROLE_USO?"uso":"kc",d->interface_name,d->project_id,d->experiment_id);
    printf("MODEL publications=%zu subscriptions=%zu\n",d->publication_count,d->subscription_count);
    const StreamConfig *arrays[2]={d->publications,d->subscriptions};size_t counts[2]={d->publication_count,d->subscription_count};
    for(size_t k=0;k<2;k++) for(size_t i=0;i<counts[k];i++) {
        const StreamConfig *s=&arrays[k][i];
        printf("%s stream=%s publisher=%s APPID=%u confRev=%u signals=%zu intervals=%zu TAL_ms=%u vlan=%s\n",k?"SUB":"PUB",s->stream_id,s->publisher,(unsigned)s->appid,s->conf_rev,s->signal_count,s->interval_count,s->tal_ms,s->vlan_enabled?"enabled":"disabled");
        for(size_t j=0;j<s->signal_count;j++) {
            const SignalConfig *v=&s->signals[j];printf("  [%zu] %s %s initial=",j,v->name,type_name(v->type));
            if(v->type==SIGNAL_BOOLEAN) puts(v->initial.boolean?"true":"false");
            else if(v->type==SIGNAL_INT32) printf("%ld\n",(long)v->initial.integer);
            else if(v->type==SIGNAL_FLOAT32) printf("%.9g\n",(double)v->initial.real);
            else if(v->type==SIGNAL_QUALITY) printf("%u\n",(unsigned)v->initial.quality);
            else {char stamp[17];signal_format_utc(v->initial.utc_time,stamp);puts(stamp);}
        }
    }
}
