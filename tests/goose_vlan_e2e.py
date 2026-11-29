#!/usr/bin/env python3
"""Verify tagged and untagged GOOSE using real devices, veth and TShark."""
import argparse
from contextlib import ExitStack
from copy import deepcopy
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import time
from uuid import uuid4


ROOT = Path(__file__).resolve().parents[1]
FILTER = "ether proto 0x88b8 or (ether[12:2] = 0x8100 and ether[16:2] = 0x88b8)"


def terminate(proc, sig=signal.SIGTERM):
    if proc.poll() is None:
        proc.send_signal(sig)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
    return proc.returncode


def model(out, name, interface, tag, publish):
    filename = "uso-01.json" if publish else "kc-01.json"
    raw = json.loads((ROOT / "generated/multipub" / filename).read_bytes())
    field = "publications" if publish else "subscriptions"
    selected = deepcopy(next(s for s in raw[field] if s["stream_id"] == "uso01.probe"))
    selected["goose"]["vlan"] = {"enabled": tag is not None, "vid": tag[0] if tag else 0,
                                 "pcp": tag[1] if tag else 0}
    raw.update(publications=[selected] if publish else [], subscriptions=[] if publish else [selected])
    raw["device"]["interface"] = interface
    path = out / f"{name}.json"
    path.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")
    return path


def run_case(out, binary, tx_tag, rx_tag, accepted):
    out.mkdir()
    unique = uuid4().hex[:8]
    tx, rx = "gx" + unique, "gr" + unique
    txns, rxns = "goose-vlan-tx-" + unique, "goose-vlan-rx-" + unique
    tx_root, rx_root = ["ip", "netns", "exec", txns], ["ip", "netns", "exec", rxns]
    tx_cfg = model(out, "tx", tx, tx_tag, True)
    rx_cfg = model(out, "rx", rx, rx_tag, False)
    env = dict(os.environ, GOOSE_LOG_COLOR="never", GOOSE_LIVE_RX="1")
    capture = out / "rx.pcap"
    with ExitStack() as stack:
        for ns in (txns, rxns):
            subprocess.run(["ip", "netns", "add", ns], check=True)
            stack.callback(subprocess.run, ["ip", "netns", "del", ns], check=True)
        # Both ends are owned by the new namespaces. No physical devices are changed.
        subprocess.run([*tx_root, "ip", "link", "add", tx, "type", "veth", "peer",
                        "name", rx, "netns", rxns], check=True)
        for ns, dev in ((txns, tx), (rxns, rx)):
            subprocess.run(["ip", "-n", ns, "link", "set", "dev", dev, "up"], check=True)
        for cfg in (rx_cfg, tx_cfg):
            subprocess.run([binary, "--check-config", cfg], check=True, stdout=subprocess.DEVNULL)
        with capture.open("wb") as wire, (out / "capture.txt").open("wb") as capture_log:
            sniffer = subprocess.Popen([*rx_root, "tcpdump", "--immediate-mode", "-ni", rx, "-s", "0", "-U",
                                        "--time-stamp-precision=nano", "-w", "-", FILTER],
                                       stdout=wire, stderr=capture_log)
        stack.callback(terminate, sniffer)
        for _ in range(150):
            if "listening on" in (out / "capture.txt").read_text(encoding="utf-8"):
                break
            if sniffer.poll() is not None:
                raise RuntimeError(f"{out.name}: tcpdump failed")
            time.sleep(.02)
        else:
            raise TimeoutError(f"{out.name}: capture readiness")
        with (out / "rx.log").open("wb") as output:
            receiver = subprocess.Popen([*rx_root, binary, "--config", rx_cfg, "--receive-only",
                                         "--log-dir", out / "records"], env=env, stdout=output, stderr=subprocess.STDOUT)
        stack.callback(terminate, receiver)
        for _ in range(150):
            if "event=DEVICE_STARTED " in (out / "rx.log").read_text(encoding="utf-8"):
                break
            if receiver.poll() is not None:
                raise RuntimeError(f"{out.name}: subscriber failed")
            time.sleep(.02)
        else:
            raise TimeoutError(f"{out.name}: subscriber readiness")
        with (out / "tx.log").open("wb") as output:
            subprocess.run([*tx_root, binary, "--config", tx_cfg, "--publish-only",
                            "--duration-seconds", "0.35", "--log-dir", out / "records"],
                           env=env, stdout=output, stderr=subprocess.STDOUT, timeout=5, check=True)
        time.sleep(.1)
        if terminate(sniffer, signal.SIGINT) != 0 or terminate(receiver) != 0:
            raise RuntimeError(f"{out.name}: capture or subscriber failed")

    with capture.open("rb") as wire:
        parsed = subprocess.check_output(
            ["tshark", "-nr", "-", "-Y", "goose || _ws.malformed", "-T", "fields",
             "-E", "occurrence=f", "-e", "goose.stNum", "-e", "goose.sqNum", "-e", "vlan.id",
             "-e", "vlan.priority", "-e", "_ws.malformed"], text=True, stdin=wire)
    (out / "decoded.tsv").write_text(parsed, encoding="utf-8")
    wire_rows = [line.split("\t") for line in parsed.splitlines()]
    if not wire_rows or any(row[-1] for row in wire_rows):
        raise AssertionError(f"{out.name}: missing or malformed GOOSE in PCAP")
    if "0 packets dropped by kernel" not in (out / "capture.txt").read_text():
        raise AssertionError(f"{out.name}: capture loss was not confirmed zero")
    sequence = set()
    for st, sq, vid, pcp, _ in wire_rows:
        tag = (int(vid), int(pcp)) if vid else None
        if tag != tx_tag:
            raise AssertionError((out.name, tag, tx_tag))
        sequence.add((st, sq))
    received = set()
    rejects = 0
    for line in (out / "rx.log").read_text(encoding="utf-8").splitlines():
        if line.startswith("event=RX_FRAME_ACCEPTED "):
            fields = dict(re.findall(r"(\w+)=([^ ]+)", line))
            actual = (int(fields["vid"]), int(fields["pcp"])) if fields["vlan_tagged"] == "1" else None
            if actual != tx_tag:
                raise AssertionError((out.name, actual, tx_tag))
            received.add((fields["stNum"], fields["sqNum"]))
        elif line.startswith("event=MESSAGE_REJECTED ") and "reason=vlan" in line:
            rejects += 1
    if accepted and received != sequence:
        raise AssertionError((out.name, "capture and application receive differ", sequence, received))
    if not accepted and (received or rejects != len(wire_rows)):
        raise AssertionError((out.name, "incorrect handling of tag mismatch", len(wire_rows), received, rejects))
    return {"case": out.name, "vid": tx_tag[0] if tx_tag else None, "pcp": tx_tag[1] if tx_tag else None,
            "captured": len(wire_rows), "accepted": len(received), "rejected_vlan": rejects}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--artifact-dir", type=Path, required=True)
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error("the test needs root to create and remove its own network namespaces")
    binary = args.binary.resolve(strict=True)
    artifacts = args.artifact_dir.resolve()
    artifacts.mkdir()
    cases = [
        ("untagged", None, None, True), ("priority-zero-tci", (0, 0), (0, 0), True),
        ("priority-pcp6", (0, 6), (0, 6), True), ("ordinary", (37, 4), (37, 4), True),
        ("maximum-vid", (4094, 7), (4094, 7), True), ("wrong-vid", (37, 4), (38, 4), False),
        ("expected-untagged", (0, 0), None, False), ("expected-tagged", None, (0, 0), False),
    ]
    results = [run_case(artifacts / name, binary, tx, rx, accept) for name, tx, rx, accept in cases]
    report = json.dumps(results, indent=2)
    (artifacts / "results.json").write_text(report + "\n", encoding="utf-8")
    print(report)


if __name__ == "__main__":
    main()
