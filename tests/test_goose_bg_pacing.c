/* Exercise the exact live scheduler with a simulated clock and no network socket. */
#define main fixture_main
#include "../tools/goose_bg_source.c"
#undef main
#include <assert.h>

int main(void) {
    const uint64_t rate = 95000, unit = UINT64_C(1500) * 8 * MS;
    const uint64_t peak = live_peak_kbps(1500);
    const uint64_t bucket = LIVE_PEAK_BURST_FRAMES * unit;
    struct live_pacing p = {.credit = bucket, .peak_kbps = peak};
    uint64_t sent = 0, prev = 0, allowed = bucket;
    assert(peak == 98000);
    for (size_t size = 60; size <= 1518; ++size) {
        uint64_t ceiling = live_peak_kbps(size);
        assert(ceiling <= 98000 && ceiling * (size + 24) < UINT64_C(100000) * size);
    }
    for (uint64_t t = 0; t < 15 * NS; t += LIVE_SLOT_NS) {
        /* Deliberately skip 200 ms. All outstanding deadlines must remain payable. */
        if (t >= NS && t < NS + 200 * MS) continue;
        release_live_batch(&p, 0, t, sent, rate, unit);
        uint64_t due = ((t + 1) * rate - 1) / unit + 1;
        assert(p.next > t && p.next <= t + LIVE_SLOT_NS);
        if (t == NS + 200 * MS) assert(due - sent > 1500 && p.available == LIVE_PEAK_BURST_FRAMES);
        /* Verify that the observed sends conform to the peak envelope, including
           multiple work-loop calls at the same timestamp after the 200 ms delay. */
        allowed += (t - prev) * peak;
        if (allowed > bucket) allowed = bucket;
        prev = t;
        while (p.available) {
            assert(p.available <= LIVE_PEAK_BURST_FRAMES && sent + p.available <= due);
            assert(allowed >= unit);
            allowed -= unit;
            charge_live_frame(&p, unit);
            ++sent;
            release_live_batch(&p, 0, t, sent, rate, unit);
        }
        assert(sent <= due && !p.recheck_debt);
        if (t < NS || t >= 8 * NS) assert(sent == due);
        if (t >= NS + 200 * MS && t <= 7 * NS) assert(sent < due);
        release_live_batch(&p, 0, t+1000, sent, rate, unit);
        assert(!p.available);
    }
    assert(sent == (((15 * NS - LIVE_SLOT_NS + 1) * rate - 1) / unit) + 1);
    assert(p.slots == 29600 && p.skipped_ticks == 400 && p.largest_grant == LIVE_PEAK_BURST_FRAMES);
    puts("PASS: 200 ms debt fully repaid within 15 s, with bounded peak rate and burst");
    return 0;
}
