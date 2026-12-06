"""A/B readback and traffic acceptance on detached, task-owned switches and TAPs."""

import argparse
from collections import Counter
from contextlib import ExitStack
from decimal import Decimal
from hashlib import sha256
import json
import os
from pathlib import Path
import select
import shutil
import signal
import struct
import subprocess
from threading import Event, Thread
import time
from uuid import uuid4

from analyze_goose_capture import percentiles
from lab_ovs import ovs
from lab_qos import change_qos, read_qos, require_verified, restore_tc_policies
import ovs_tc


ROOT = Path(__file__).resolve().parents[1]
SYS = Path("/sys/class/net")
MACS = {"goose": "02:51:00:00:00:01", "background": "02:51:00:00:00:02"}
BPF = " or ".join("ether src " + mac for mac in MACS.values())
COUNT = 96
INTERVAL_NS = 2_000_000
LOADS = {"no_background": 0, "below_limit": 160, "overload": 1100}
VID, PCP = 100, 4


def run(*args):
    return subprocess.run(args, capture_output=True, text=True, timeout=15, check=True).stdout


def save(path, payload):
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def dissect(path, tshark, *options):
    with path.open("rb") as pcap:
        return subprocess.run([tshark, "-n", "-r", "-", *options], stdin=pcap, capture_output=True,
                              text=True, timeout=15, check=True).stdout


def fixture(path, number, tshark):
    saved = json.loads(dissect(path, tshark, "-c", str(number), "-Y",
                               f"frame.number == {number} && goose && !_ws.malformed", "-T", "jsonraw"))
    if len(saved) != 1:
        raise ValueError("Укажите номер корректно декодируемого кадра GOOSE.")
    layers = saved[0]["_source"]["layers"]
    original = bytes.fromhex(layers["frame_raw"][0])
    _, offset, width, *_ = layers["goose"]["goose.goosePdu_element"]["goose.sqNum_raw"]
    if (original[12:14] != b"\x81\x00" or original[16:18] != b"\x88\xb8"
            or original[0] & 1 == 0 or not 1 <= width <= 4 or offset + width > len(original)):
        raise ValueError("Для воспроизведения нужен один тег 802.1Q, multicast GOOSE и целочисленный sqNum.")
    packet = original[:6] + bytes.fromhex(MACS["goose"].replace(":", ""))
    packet += struct.pack("!HH", 0x8100, PCP << 13 | VID) + original[16:]
    return packet, offset, width, sha256(original).hexdigest()


def packets(packet, offset, width, background_bytes):
    # Preserve a positive BER INTEGER of the captured width without redundant octets.
    first = 1 << (8 * (width - 1))
    header = packet[:6] + bytes.fromhex(MACS["background"].replace(":", "")) + packet[12:16] + b"\x88\xb5"
    result = []
    for number in range(first, first + COUNT):
        goose = packet[:offset] + number.to_bytes(width, "big") + packet[offset + width:]
        bg = (header + struct.pack("!I", number)).ljust(background_bytes, b"\x00") if background_bytes else None
        result.append((number, goose, bg))
    return result


def disable_ipv6(name):
    path = Path("/proc/sys/net/ipv6/conf") / name / "disable_ipv6"
    if path.is_file():
        path.write_text("1")


def tap(name):
    import fcntl

    if (SYS / name).exists():
        raise ValueError(f"TAP уже существует: {name}")
    fd = os.open("/dev/net/tun", os.O_RDWR | os.O_NONBLOCK)
    try:
        fcntl.ioctl(fd, 0x400454CA, struct.pack("16sH", name.encode(), 0x1002 | 0x8000))
        disable_ipv6(name)
        run("ip", "link", "set", "dev", name, "up")
    except BaseException:
        os.close(fd)
        raise
    return fd


class Lab:
    def __init__(self, stack, out, topology):
        self.token = uuid4().hex
        self.bridges = []
        self.fds = {}
        self.ports = {}
        self.links = {}
        self.isl = {}
        self.out = out
        self.initial = sorted(ovs("list-br").splitlines())
        stack.callback(self.close)
        left = self.bridge("a")
        self.right = left if topology == "star" else self.bridge("b")
        for index, role in enumerate(("goose", "background", "uso1", "uso2", "uso3")):
            name = "tap-" + self.token[:6] + str(index)
            self.ports[role] = name
            self.fds[role] = tap(name)
            self.attach(left if role in MACS else self.right, name)
        if topology == "cascade":
            names = "isl-a" + self.token[:6], "isl-b" + self.token[:6]
            if any((SYS / name).exists() for name in names):
                raise ValueError("Имена ISL заняты.")
            run("ip", "link", "add", names[0], "type", "veth", "peer", "name", names[1])
            self.links[names[0]] = ovs_tc.ifindex(names[0])
            for bridge, role, name in zip((left, self.right), ("isl_tx", "isl_rx"), names):
                disable_ipv6(name)
                run("ip", "link", "set", "dev", name, "up")
                self.isl[role] = name
                self.attach(bridge, name)
        save(out / "topology.json", {"name": topology, "bridges": self.bridges, "tap_roles": self.ports,
                                      "veth_roles": self.isl, "owner": self.token})

    def bridge(self, suffix):
        name = "ga-" + suffix + self.token[:7]
        if name in self.initial or (SYS / name).exists():
            raise ValueError(f"Имя моста занято: {name}")
        ovs("add-br", name, "--", "set", "Bridge", name, "datapath_type=system",
            "external_ids:goose-acceptance=" + self.token)
        self.bridges.append(name)
        disable_ipv6(name)
        return name

    @staticmethod
    def wait_port(name):
        until = time.monotonic() + 3
        while time.monotonic() < until:
            ofport = ovs("get", "Interface", name, "ofport").strip()
            if ofport.isdecimal() and int(ofport) > 0:
                return
            time.sleep(0.05)
        raise RuntimeError(f"У {name} нет рабочего номера OpenFlow.")

    @staticmethod
    def attach(bridge, name):
        ovs("add-port", bridge, name, "--", "set", "Port", name, "vlan_mode=trunk", "trunks=100",
            "other_config:priority-tags=never")
        Lab.wait_port(name)

    def close(self):
        issues = []
        for bridge in reversed(self.bridges):
            try:
                owner = ovs("get", "Bridge", bridge, "external_ids:goose-acceptance").strip().strip('"')
                if owner != self.token:
                    raise ValueError(f"Изменился владелец {bridge}.")
                ovs("del-br", bridge)
                lock = Path("/tmp") / f"goose-lab-qos-{bridge}.lock"
                if lock.is_file() and lock.stat().st_uid == os.getuid():
                    lock.unlink()
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                issues.append(str(error))
        for fd in self.fds.values():
            os.close(fd)
        for name, index in self.links.items():
            if (SYS / name).exists():
                if ovs_tc.ifindex(name) == index:
                    run("ip", "link", "del", "dev", name)
                else:
                    issues.append(f"Изменился ifindex {name}.")
        final = sorted(ovs("list-br").splitlines())
        remains = sorted(name for name in (*self.ports.values(), *self.isl.values()) if (SYS / name).exists())
        save(self.out / "cleanup.json", {"before": self.initial, "after": final, "remaining": remains, "issues": issues})
        if self.initial != final or remains or issues:
            raise RuntimeError("Чистое завершение изолированного опыта не подтверждено.")

    def readback(self):
        snapshot = read_qos(self.right, counters=True).public
        require_verified(snapshot)
        return snapshot["port_status"][self.ports["uso1"]]

    def apply(self, profile):
        port = self.ports["uso1"]
        requested = dict(profile, port=port)
        revision = read_qos(self.right).public["revision"]
        plan = change_qos(self.right, requested, revision, port=port, preview=True)
        change_qos(self.right, requested, revision, port=port, expected_state=plan["state_revision"])
        return requested, plan

    def recreate(self, profile):
        port = self.ports["uso1"]
        requested, _ = self.apply(profile)
        before = self.readback()
        revision = read_qos(self.right).public["revision"]
        stale = change_qos(self.right, requested, revision, port=port, preview=True)
        os.close(self.fds.pop("uso1"))
        self.fds["uso1"] = tap(port)
        self.wait_port(port)
        if ovs_tc.ifindex(port) == before["kernel"]["ifindex"]:
            raise AssertionError("Пересоздание TAP не подтверждено по ifindex.")
        revision = read_qos(self.right).public["revision"]
        try:
            change_qos(self.right, requested, revision, port=port, expected_state=stale["state_revision"])
        except ValueError as error:
            if "измени" not in str(error):
                raise
            rejection = str(error)
        else:
            raise AssertionError("План прежнего экземпляра TAP применился.")
        restore_tc_policies(self.right, {port})
        after = self.readback()
        if after["effective"] != before["effective"]:
            raise AssertionError("Параметры восстановленного Linux ETS отличаются от исходных.")
        save(self.out / "tap-recreation.json", {"before": before, "after": after, "stale_plan_error": rejection})


def capture(stack, directory, role, device):
    packet_filter = f"ether src {MACS[role]}" if role in MACS else BPF
    with (directory / f"{role}.capture.log").open("wb") as log:
        process = subprocess.Popen(["tcpdump", "-Z", "root", "-p", "-n", "-U", "--immediate-mode", "-B", "4096",
                                    "--time-stamp-precision=nano", "-s", "0", "-i", device,
                                    "-w", directory / f"{role}.pcap", packet_filter],
                                   stdout=subprocess.DEVNULL, stderr=log)
    stack.callback(stop_capture, process)
    until = time.monotonic() + 4
    while time.monotonic() < until and process.poll() is None:
        if "listening on" in (directory / f"{role}.capture.log").read_text():
            return
        time.sleep(0.02)
    raise RuntimeError(f"Захват на {role} не подтвердил готовность.")


def stop_capture(process):
    if process.poll() is None:
        process.send_signal(signal.SIGINT)
    try:
        status = process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
        raise RuntimeError("Процесс захвата пришлось остановить принудительно.")
    if status:
        raise RuntimeError(f"tcpdump завершился с ошибкой {status}")


def wire(directory, role, tshark):
    if "0 packets dropped by kernel" not in (directory / f"{role}.capture.log").read_text().splitlines():
        raise AssertionError(f"{role}: полнота захвата не подтверждена.")
    fields = ("frame.time_epoch", "frame.len", "eth.src", "vlan.id", "vlan.priority",
              "goose.sqNum", "data.data", "_ws.malformed")
    args = [arg for field in fields for arg in ("-e", field)]
    raw = dissect(directory / f"{role}.pcap", tshark, "-T", "fields", "-E", "occurrence=f", *args)
    frames = {}
    for row in raw.splitlines():
        at, size, source, vlan, pcp, sq, data, malformed = row.split("\t")
        if malformed or (vlan, pcp) != (str(VID), str(PCP)) or source not in MACS.values():
            raise AssertionError((role, "VLAN/PCP или декодирование кадра", row))
        kind = "goose" if source == MACS["goose"] else "background"
        number = int(sq) if kind == "goose" else int(data.replace(":", "")[:8], 16)
        key = kind, number
        if key in frames:
            raise AssertionError((role, "повтор кадра", key))
        frames[key] = int(Decimal(at) * 1_000_000_000), int(size)
    return frames


def link_counters(ports):
    before = time.monotonic_ns()
    rows = json.loads(run("ip", "-j", "-s", "link", "show"))
    after = time.monotonic_ns()
    by_name = {row["ifname"]: row for row in rows}
    return {"monotonic_ns": [before, after],
            "links": {role: {"ifindex": by_name[dev]["ifindex"], **by_name[dev]["stats64"]}
                      for role, dev in ports.items()}}


def leaf_deltas(before, after):
    old = {row["id"]: row for row in before["queues"]}
    return {row["id"]: {key: row[key] - old[row["id"]][key] for key in ("packets", "bytes", "drops")}
            for row in after["queues"]}


def latency(source, receiver, kind):
    keys = sorted((key for key in source if key[0] == kind), key=lambda key: source[key][0])
    delays, jitter = [], []
    previous = None
    for key in keys:
        if key not in receiver:
            previous = None
            continue
        delay = receiver[key][0] - source[key][0]
        if delay < 0:
            raise AssertionError((kind, "отрицательная задержка"))
        delays.append(delay)
        if previous is not None:
            jitter.append(abs(delay - previous))
        previous = delay
    ranks = (50, 95, 99, 99.9)
    return {"offered": len(keys), "received": len(delays), "delay_us": percentiles(delays, ranks),
            "max_delay_us": max(delays) / 1000 if delays else None,
            "jitter_us": {"samples": len(jitter), **percentiles(jitter, ranks)}}


def clear_taps(lab):
    for fd in lab.fds.values():
        while select.select([fd], [], [], 0)[0]:
            os.read(fd, 65536)


def offer(lab, frames):
    start = time.monotonic_ns()
    for index, (_, goose, bg) in enumerate(frames):
        wait = start + index * INTERVAL_NS - time.monotonic_ns()
        if wait > 0:
            time.sleep(wait / 1_000_000_000)
        for kind, packet in zip(MACS, (goose, bg)):
            if packet is not None and os.write(lab.fds[kind], packet) != len(packet):
                raise RuntimeError(f"Неполная запись в {kind}.")
    return start, time.monotonic_ns()


def backlog_samples(device, done, snapshots):
    while not done.is_set():
        first = time.monotonic_ns()
        try:
            rows = ovs_tc.tc_rows(device, "qdisc", "show")
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            snapshots.append({"monotonic_ns": [first, time.monotonic_ns()], "error": str(error)})
            return
        snapshots.append({"monotonic_ns": [first, time.monotonic_ns()], "qdisc": rows})
        done.wait(0.02)


def verify_trial(lab, variant, frames, got, before, after, counter_samples):
    offered = {kind: {(kind, number): len(packet) for number, goose, bg in frames
                      if (packet := goose if kind == "goose" else bg) is not None} for kind in MACS}
    if any({key: size for key, (_, size) in got[kind].items()} != data for kind, data in offered.items()):
        raise AssertionError("Входной захват не подтверждает одинаковый состав предложенной нагрузки.")
    source = got["goose"] | got["background"]
    outputs = {role: stream for role, stream in got.items() if role not in MACS}
    for role, stream in outputs.items():
        complete = stream.keys() <= source.keys() if role == "uso1" else stream.keys() == source.keys()
        if not complete or any(size != source[key][1] for key, (_, size) in stream.items()):
            raise AssertionError((role, "кадры отличаются от входных или контрольный путь потерял кадры"))
    if lab.isl:
        for role, direction in (("isl_tx", "tx"), ("isl_rx", "rx")):
            old, new = (sample["links"][role] for sample in counter_samples)
            if (old["ifindex"] != new["ifindex"] or new[direction]["packets"] - old[direction]["packets"] != len(source)):
                raise AssertionError((role, direction, "данные pcap и netdev различаются"))
    queue = leaf_deltas(before, after)
    assignment = {kind: 0 if variant == "B" and kind == "goose" else 2 for kind in MACS}
    want, received = Counter(), Counter()
    for kind, values in offered.items():
        want[assignment[kind]] += len(values)
    for kind, _ in got["uso1"]:
        received[assignment[kind]] += 1
    if before["state_revision"] != after["state_revision"] or any(
            row["packets"] != received[band] or row["packets"] + row["drops"] != want[band]
            for band, row in queue.items()):
        raise AssertionError((variant, "счётчики tc не согласованы с входом и выходом", queue))
    span = max(at for at, _ in source.values()) - min(at for at, _ in source.values())
    output = {role: {kind: latency(source, observations, kind) for kind in MACS}
              for role, observations in outputs.items()}
    offered_bytes = sum(size for _, size in source.values())
    summary = {"variant": variant, "offered_bytes": offered_bytes,
               "offered_window_ns": span + INTERVAL_NS, "offered_bps": offered_bytes * 8e9 / (span + INTERVAL_NS),
               "queues": queue, "points": output}
    if lab.isl:
        summary["isl_segment"] = {kind: latency(got["isl_tx"], got["isl_rx"], kind) for kind in MACS}
    return summary


def one_trial(lab, directory, variant, profile, frames, tshark):
    directory.mkdir()
    requested, plan = lab.apply(profile)
    save(directory / "profile.json", {"requested": requested, "plan": plan})
    # One warm-up of each active classifier path before starting the measured capture.
    offer(lab, frames[:1])
    time.sleep(0.12)
    clear_taps(lab)
    positions = {**lab.ports, **lab.isl}
    snapshots = []
    with ExitStack() as stack:
        for role, device in positions.items():
            capture(stack, directory, role, device)
        before = lab.readback()
        counters_before = link_counters(positions)
        done = Event()
        sampler = Thread(target=backlog_samples, args=(lab.ports["uso1"], done, snapshots), daemon=True)
        sampler.start()
        try:
            sending = offer(lab, frames)
        finally:
            done.set()
            sampler.join(timeout=10)
        # The active bands together hold at most 32 KiB at 2 Mbit/s.
        time.sleep(0.35)
        after = lab.readback()
        counters_after = link_counters(positions)
    clear_taps(lab)
    save(directory / "readback.json", {"before": before, "after": after, "sampled_backlog": snapshots,
                                       "send_monotonic_ns": sending})
    save(directory / "link-counters.json", {"before": counters_before, "after": counters_after})
    got = {role: wire(directory, role, tshark) for role in positions}
    summary = verify_trial(lab, variant, frames, got, before, after, (counters_before, counters_after))
    leaves = {row["id"]: [] for row in before["queues"]}
    for sample in snapshots:
        for row in sample.get("qdisc", ()):
            band = ovs_tc.band_id(row.get("parent"))
            if band in leaves and row["kind"] in {"bfifo", "pfifo"} and type(row.get("backlog")) is int:
                leaves[band].append(row["backlog"])
    summary["sampled_backlog_max_bytes"] = {band: max(values) if values else None for band, values in leaves.items()}
    save(directory / "summary.json", summary)
    return summary


def profiles():
    directory = ROOT / "configs/switches/presets"
    items = [json.loads((directory / f"8bb24153-9018-5b34-9d6d-5c3c0897430{index}.json").read_bytes())["ports"][0]["qos"]
             for index in (3, 4)]
    if (items[0]["pcp_to_queue"][PCP] != 2 or items[0]["tagged_goose_queue"] is not None
            or dict(items[0], tagged_goose_queue=0) != items[1] or items[1]["limit_kbps"] != 2000):
        raise ValueError("Профили 03/04 не соответствуют проверке A/B.")
    return dict(zip(("A", "B"), items))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixture-pcap", type=Path, required=True)
    parser.add_argument("--fixture-frame", type=int, default=1)
    parser.add_argument("--artifact-dir", type=Path)
    parser.add_argument("--topology", choices=("star", "cascade"), default="star")
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--tshark", default="tshark")
    parser.add_argument("--check", action="store_true", help="decode the fixture and validate profiles without changing OVS")
    args = parser.parse_args()
    if args.fixture_frame < 1 or args.repeats < 1:
        parser.error("Номер кадра и число повторов должны быть положительными.")
    packet, offset, width, fixture_hash = fixture(args.fixture_pcap, args.fixture_frame, args.tshark)
    variants = profiles()
    traffic = {name: packets(packet, offset, width, size) for name, size in LOADS.items()}
    offered = {name: {"sha256": sha256(b"".join(goose + (bg or b"") for _, goose, bg in frames)).hexdigest(),
                      "offered_bps_planned": (len(frames[0][1]) + len(frames[0][2] or b"")) * 8e9 / INTERVAL_NS}
               for name, frames in traffic.items()}
    if not offered["below_limit"]["offered_bps_planned"] < 2_000_000 < offered["overload"]["offered_bps_planned"]:
        parser.error("Размер шаблонного кадра не создаёт запланированные режимы нагрузки.")
    inputs = {"fixture_sha256": fixture_hash, "fixture_frame": args.fixture_frame, "offered": offered,
              "profiles": variants, "count": COUNT, "interval_ns": INTERVAL_NS}
    if args.check:
        print(json.dumps(inputs, ensure_ascii=False, indent=2))
        return
    if not args.artifact_dir or not hasattr(os, "geteuid") or os.geteuid() or not Path("/dev/net/tun").exists():
        parser.error("Для живой проверки нужны Linux, root, /dev/net/tun и --artifact-dir.")
    missing = [tool for tool in ("sudo", "ovs-vsctl", "ovs-ofctl", "ip", "tc", "tcpdump", "ethtool") if not shutil.which(tool)]
    if missing:
        parser.error("Не найдены утилиты: " + ", ".join(missing))
    out = args.artifact_dir.resolve()
    out.mkdir()
    inputs.update(kernel=os.uname().release, ovs=run("ovs-vsctl", "--version"), iproute2=run("tc", "-V"),
                  boot_id=Path("/proc/sys/kernel/random/boot_id").read_text().strip())
    save(out / "inputs.json", inputs)
    with ExitStack() as stack:
        lab = Lab(stack, out, args.topology)
        results = []
        for rep in range(1, args.repeats + 1):
            order = ("A", "B") if rep % 2 else ("B", "A")
            for load, frames in traffic.items():
                trials = {variant: one_trial(lab, out / f"{rep:02d}-{load}-{variant}", variant, variants[variant],
                                             frames, args.tshark) for variant in order}
                windows = [trial["offered_window_ns"] for trial in trials.values()]
                matched = max(windows) <= 1.10 * min(windows)
                confirmed = all((trial["offered_bps"] > 2_000_000) == (load == "overload") for trial in trials.values())
                results.append({"load": load, "repetition": rep, "order": order, "trials": trials,
                                "paired_rate_within_10pct": matched, "load_regime_confirmed": confirmed})
                save(out / "series.json", results)
        lab.recreate(variants["B"])
        one_trial(lab, out / "restored-B", "B", variants["B"], traffic["overload"], args.tshark)


if __name__ == "__main__":
    main()
