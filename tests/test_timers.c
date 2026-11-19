#include <assert.h>
#include "publish_schedule.h"
#include "subscribe_freshness.h"
int main(void) {
    uint32_t intervals[]={20,40,80,160};PublishSchedule a,b;
    publish_schedule_reset(&a,100);publish_schedule_reset(&b,100);
    assert(a.next_due_ms==100);publish_schedule_after_send(&a,101,intervals,4,1000);assert(a.next_due_ms==121);
    publish_schedule_after_send(&a,121,intervals,4,1000);assert(a.next_due_ms==161);
    publish_schedule_after_send(&a,161,intervals,4,1000);assert(a.next_due_ms==241);
    publish_schedule_after_send(&a,241,intervals,4,1000);assert(a.next_due_ms==401);
    publish_schedule_after_send(&a,401,intervals,4,1000);assert(a.next_due_ms==1401);
    assert(b.next_due_ms==100&&b.interval_index==0);
    RxFreshness x={0},y={0};assert(!rx_expire(&x,100000));
    assert(rx_accept(&x,100,3000)==RX_WAITING);assert(rx_accept(&y,100,2000)==RX_WAITING);
    assert(rx_accept(&y,2000,2000)==RX_ACTIVE);assert(rx_expire(&x,3100));
    assert(y.phase==RX_ACTIVE&&y.deadline==4000);assert(!rx_expire(&x,3500));
    assert(rx_accept(&x,3600,3000)==RX_EXPIRED);assert(x.deadline==6600&&y.deadline==4000);
    return 0;
}
