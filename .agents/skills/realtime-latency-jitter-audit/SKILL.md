---
name: realtime-latency-jitter-audit
description: Find real-time hot-path regressions in the GOOSE runtime and measure tail latency, jitter and retransmission gaps from Linux capture evidence.
---

# Real-Time GOOSE Audit

Read the root `AGENTS.md`. Begin with `python scripts/audit.py static`. A result with findings exits 1. Trace the call paths in C and the pinned libIEC61850, including TX/RX logging, scheduled DataSet replacement and boundary calls into control code. A lexical scan leaves indirect calls, kernel waits, and managed-runtime pauses to be checked separately.

## Measure on the test stand

- Use `capture --interface DEV --direction out --output tx.pcap` for a short, full-snaplen TX capture with a TCPdump host timestamp. Record stderr counters. Capture supports an optional bounded `--cpu-workers` stress-ng workload. For network load use the existing isolated GNS3 scenario workload. Keep its rate, observed load and archive ID alongside the baseline. The CLI does not enable promiscuous mode.
- Use `intervals tx.pcap --source-mac MAC --gocb-ref REF --intervals-ms 20,40,80,160 --tolerance-us N` with the actual release's configured gaps and predeclared tolerance. T0 is `sqNum=0` for a state. At least one complete epoch is required. Missing or duplicate observations are reported as unverified steps. Only use a publisher-side capture for the curve.
- Use `latency capture.pcapng --tx TX --rx RX --source-mac MAC --same-linux-clock --rx-before BEFORE.json --rx-after AFTER.json` with one common Linux clock verified from the archive, its TAP mapping, and read-only reports from `rt-env-preflight` bracketing the measured interval. Put TShark on PATH for paired analysis. The existing PCAPNG matcher supplies eligibility rules and exact frame evidence. Clock assertions and zero capture drops must be supported by the run.
- Report p50, p99, p99.9, max, and absolute adjacent delay variation separately. Nearest-rank p99.9 at fewer than 1000 samples can equal the maximum. Keep late frames, missing frames and capture ambiguity visible. The CLI distinguishes evidence quality from the predeclared `--min-on-time-fraction` threshold. Use identical capture locations, clocks and thresholds under baseline, CPU load and network load. Mean delay alone is insufficient.
