---
name: goose-protocol-validator
description: Validate Ethernet IEC 61850 GOOSE PCAP or PCAPNG files with TShark, raw BER checks and publisher state progression. Use for release regressions and wire-format investigation.
---

# GOOSE Protocol Validator

Run `python scripts/validate.py capture.pcapng` on a continuous publisher-side capture from one release and one runtime. Use `--tshark` if the executable is outside PATH. Supply that run’s generated publisher JSON with repeatable `--model` to verify configured APPID/GoCB, confRev, DataSet reference and entry count.

- The default lab profile requires 802.1Q TPID `0x8100`, PCP 4–7 and ordinary operation. For a declared untagged profile use `--vlan optional`. VID 0 is a priority tag. Use `--min-pcp` for a different documented tag policy.
- Read the JSON output. All EtherType candidates must have a GOOSE dissection. Capture truncation, malformed dissection, invalid reserved/Simulation bits, inconsistent BER lengths, wrong UTC Timestamp size and a mismatched DataSet count are failures. The script records TimeQuality octets. Use `--require-synced` only when synchronization is part of the declared test.
- For complete TX evidence keep `--sequence strict`. A change starts at `sqNum=0`, a retransmission increments `sqNum`, and either counter wraps from max to 1 on an increment. The first observed frame can be between retransmissions. TAL is compared with the next observed interval only for a consecutive pair. For acceptance, require the transition under test with `--require-transition state_changes`, `st_wrap` or `sq_wrap`. Successful continuity covers only the frames observed in the selected capture.
- Use `--sequence observed` for incomplete captures or recipient-side fault experiments. A gap is an observation. It does not certify publisher sequencing. Split captures across process restarts and configuration changes. Save frame numbers and the exact captured file before investigating inconsistencies.

Refer to the [TShark GOOSE fields](https://www.wireshark.org/docs/dfref/g/goose.html) and [UCAIug procedures sGop2 and sGos1–6](https://redmine.ucaiug.org/attachments/download/3254/UCAITestProcedureServer61850-8-1Ed2Amd1_Rev1p3%28Released%29.pdf) for edition and test context.
