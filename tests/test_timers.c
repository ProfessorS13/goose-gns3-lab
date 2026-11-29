#include <assert.h>
#include "publish_schedule.h"
#include "subscribe_freshness.h"
int main(void) {
    uint32_t intervals[]={20,40,80,160};PublishSchedule a,b;
    publish_schedule_reset(&a,100000000);publish_schedule_reset(&b,100000000);
    assert(a.next_due_ns==100000000);
    publish_schedule_after_send(&a,101000123,intervals,4,1000);assert(a.next_due_ns==121000123);
    publish_schedule_after_send(&a,121000123,intervals,4,1000);assert(a.next_due_ns==161000123);
    publish_schedule_after_send(&a,161000123,intervals,4,1000);assert(a.next_due_ns==241000123);
    publish_schedule_after_send(&a,241000123,intervals,4,1000);assert(a.next_due_ns==401000123);
    publish_schedule_after_send(&a,401000123,intervals,4,1000);assert(a.next_due_ns==1401000123);
    assert(b.next_due_ns==100000000&&b.interval_index==0);
    RxFreshness x={0},y={0};assert(!rx_expire(&x,100000));
    assert(rx_accept(&x,100,3000)==RX_WAITING);assert(rx_accept(&y,100,2000)==RX_WAITING);
    assert(rx_accept(&y,2000,2000)==RX_ACTIVE);assert(rx_expire(&x,3100));
    assert(y.phase==RX_ACTIVE&&y.deadline==4000);assert(!rx_expire(&x,3500));
    assert(rx_accept(&x,3600,3000)==RX_EXPIRED);assert(x.deadline==6600&&y.deadline==4000);
    return 0;
}
