---
name: l2-fault-injection
description: Exercise loss, duplication, reorder and jitter on a disposable Linux veth pair and inspect existing GOOSE negative-test evidence. Use only when explicitly invoked.
---

# Isolated L2 Fault Tests

Run `python scripts/lab.py plan` to review profiles before any change. Use `run --profile NAME --seed N` on the authorized Linux test host. The tool creates two private namespaces, gives each an endpoint of a fresh veth pair and installs netem only there. The pair has no uplink or default route. Use the optional observation window for authorized lab traffic inside those namespaces. Cleanup removes the created namespaces.

- Keep a clean baseline. Profiles cover isolated and burst loss, duplication, reorder, delay variation and a small bounded burst through a limited queue. The built-in ICMP probe verifies the link and reports the qdisc and interface counter deltas. It does not exercise GOOSE decoding. For GOOSE evidence separately record the applied profile, publisher and receiver logs, and captures inside both namespaces.
- Use `review --capture existing.pcapng --log receiver.log --conf-rev N --entries N` to inspect archived negative evidence. Use `--appid` for a specific flow when checking its expected confRev/count. Use `--require-case` for each expected finding, and `--stream` to scope TAL expiry in receiver events. Structural rejection and receiver state are separate observations. A short capture record can result from snaplen. A mismatched declared BER length is investigated offline using `goose-protocol-validator`.
- Negative protocol analysis here is offline. Preserve the capture and compare the recorded receiver outcome against the test’s expected state. The workflow supplies link effects for ordinary lab traffic and does not generate or transmit malformed protocol bytes.
