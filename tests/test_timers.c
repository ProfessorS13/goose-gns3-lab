#include <assert.h>
#include "publish_schedule.h"
#include "subscribe_freshness.h"
typedef struct { RxFreshness *fresh; unsigned queued, calls, snapshots; uint64_t accepted_at_ms; bool accept_last; } TestQueue;
static uint32_t queue_bound(void *context) {
    TestQueue *q=context;
    q->snapshots++;
    return q->queued;
}
static bool read_frame(void *context) {
    TestQueue *q=context;
    q->calls++;
    if (!q->queued) return false;
    if (--q->queued == 0 && q->accept_last) rx_accept(q->fresh, q->accepted_at_ms, 1000);
    return true;
}

static void check_rx_tick(void) {
    RxFreshness s={0};
    TestQueue q={.fresh=&s,.queued=RX_BATCH_FRAMES+1,.accepted_at_ms=1501,.accept_last=true};
    rx_accept(&s, 500, 1000);
    assert(!rx_supervise_tick(&s, 1499, false, read_frame, queue_bound, &q) && q.calls==0);
    /* Timer-only wake with a late refresh behind other Ethernet frames. */
    assert(!rx_supervise_tick(&s, 1500, false, read_frame, queue_bound, &q));
    assert(q.calls==RX_BATCH_FRAMES && s.phase==RX_ACTIVE);
    assert(!rx_supervise_tick(&s, 1501, false, read_frame, queue_bound, &q));
    assert(!q.queued && s.phase==RX_ACTIVE && s.deadline==2501);
    q.queued=2; q.accept_last=false;
    assert(rx_supervise_tick(&s, 2501, true, read_frame, queue_bound, &q) && !q.queued);
    assert(!rx_supervise_tick(&s, 2502, false, read_frame, queue_bound, &q));
    q.queued=1;q.accept_last=true;q.accepted_at_ms=2600;
    assert(!rx_supervise_tick(&s, 2600, true, read_frame, queue_bound, &q) && s.phase==RX_ACTIVE);

    /* Rejects keep arriving after the snapshot. Supervision still expires
       exactly once, after examining all frames present at the boundary. */
    rx_accept(&s,3000,100);
    q.queued=2*RX_BATCH_FRAMES+1; q.accept_last=false; q.snapshots=0;
    assert(!rx_supervise_tick(&s,3100,true,read_frame,queue_bound,&q));
    assert(q.snapshots==1 && s.pending_at_deadline==RX_BATCH_FRAMES+1);
    q.queued+=RX_BATCH_FRAMES;
    assert(!rx_supervise_tick(&s,3101,true,read_frame,queue_bound,&q));
    q.queued+=RX_BATCH_FRAMES;
    assert(rx_supervise_tick(&s,3102,true,read_frame,queue_bound,&q));
    assert(q.snapshots==1 && q.queued==2*RX_BATCH_FRAMES && s.phase==RX_EXPIRED);
}
int main(void) {
    check_rx_tick();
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
