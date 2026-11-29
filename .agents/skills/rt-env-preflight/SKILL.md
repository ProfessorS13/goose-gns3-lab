---
name: rt-env-preflight
description: Inspect the Linux process and virtual interface that will run or capture GOOSE, including capabilities, VLAN offloads, packet counters, CPU affinity and real-time scheduler.
---

# Real-Time Environment Preflight

Run `python scripts/preflight.py --interface DEV --pid PID` in the target Linux network namespace. Use the actual runtime or capture process PID. When omitted, the script reports its own process and says which PID it used.

- Review CAP_NET_RAW, CAP_NET_ADMIN, SCHED_FIFO and its effective priority, rtprio, affinity, multicast and promiscuity flags, C-tag/S-tag offloads, GRO/LRO, receive buffers, and interface RX counters. `--net-admin`, `--multicast`, `--promiscuous`, `--vlan-no-offload`, `--rmem-min BYTES`, `--require-fifo` and `--cpu N` make the selected test-plan requirements verifiable.
- An effective capability or rlimit indicates eligibility. Only the observed scheduler state and affinity describe the running process. For uncertain VLAN presentation, validate the actual tag and PCP in a controlled capture. An unavailable field must remain explicit.
- Save two JSON snapshots of the same receiving interface around the test for `realtime-latency-jitter-audit`. Require unchanged Linux boot ID, namespace and ifindex and a zero `rx_dropped` delta. Also collect capture drops and qdisc drops independently. The preflight only reads state, including on an explicitly selected physical interface.
