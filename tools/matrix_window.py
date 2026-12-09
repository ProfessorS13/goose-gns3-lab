"""Passive measurements on the fixed NPS fixture; admission/selection is owned by matrix_runner."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, ExitStack, nullcontext
from datetime import datetime, timezone
from functools import partial
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import time

import background_node as bg
from command_output import fail_command
from background_affinity import reserve_source_cpu
import live_contract as live
from matrix_runner import write_json
from matrix_runtime import STREAMS, active_sample, bg_state, git_head, ports_for, probe, protected, run
from nps_live_source_calibration import clock_pair, packets, wall_time
from nps_qos_compare import VOLATILE_QDISC_FIELDS
from project_isolation import _api, DEFAULT_GNS3
from run_artifact import canary_observation, evidence, SCHEMA_VERSION
from run_transport import analyze_transport
from scenario_traffic import TARGETS, fixture_sender
from measurement_qos import read_matrix


def sample_clock():
    attempts = []
    for _ in range(5):
        pair = clock_pair()
        attempts.append(pair)
        if pair["span_ns"] <= 25_000:
            break
    best = min(attempts, key=lambda a: a["span_ns"])
    return dict(best, retries=len(attempts) - 1, raw_max_bracket_ns=max(a["span_ns"] for a in attempts))


def wait_until(target_ns, cancelled):
    if cancelled.wait(max(0, (target_ns - time.monotonic_ns()) / 1e9)):
        raise InterruptedError("Measurement cancelled")


def queue_snapshot(roles):
    fields = ("packets", "bytes", "drops", "overlimits")
    ports, configs = {}, {}
    for role, (bridge, tap) in roles.items():
        first = time.monotonic_ns()
        qdiscs = json.loads(run("tc", "-s", "-j", "qdisc", "show", "dev", tap))
        classes = json.loads(run("tc", "-j", "class", "show", "dev", tap))
        index = int((Path("/sys/class/net") / tap / "ifindex").read_text())

        def stable(row):
            item = {
                k: v
                for k, v in row.items()
                if k not in VOLATILE_QDISC_FIELDS and k not in ("stats", "xstats")
            }
            if isinstance(item.get("options"), dict):
                item["options"] = {k: v for k, v in item["options"].items() if k != "direct_packets_stat"}
            return item

        configs[role] = {
            k: sorted((stable(r) for r in rows), key=lambda r: (r.get("handle", ""), r.get("parent", "")))
            for k, rows in (("qdisc", qdiscs), ("class", classes))
        }
        bands = {}
        for i in range(4):
            (leaf,) = [q for q in qdiscs if q["kind"] == "bfifo" and q.get("parent") == f"10:{i+1}"]
            bands[f"Q{i}"] = {k: leaf[k] for k in fields}
        (root,) = [q for q in qdiscs if q.get("root") and q["kind"] == "htb"]
        ports[role] = dict(
            ifindex=index,
            bridge=bridge,
            ifname=tap,
            mode="four_bands",
            bands=bands,
            root={k: root[k] for k in fields},
            read_mono_ns=[first, time.monotonic_ns()],
        )
    digest = hashlib.sha256(json.dumps(configs, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return dict(ports=ports, config=configs, qdisc_config_hash=digest)


def deltas(before, after):
    if before["qdisc_config_hash"] != after["qdisc_config_hash"]:
        raise ValueError("The kernel qdisc/class configuration changed during the window")

    def diff(a, b):
        values = {k: b[k] - v for k, v in a.items()}
        if min(values.values()) < 0:
            raise ValueError("Queue counter reset")
        return values

    result = {}
    for role, a in before["ports"].items():
        b = after["ports"][role]
        common = {k: a[k] for k in ("ifindex", "ifname", "bridge", "mode")}
        if any(b[k] != v for k, v in common.items()):
            raise ValueError(f"{role}: interface identity changed")
        result[role] = dict(
            **common,
            bands={k: diff(v, b["bands"][k]) for k, v in a["bands"].items()},
            root=diff(a["root"], b["root"]),
        )
    return result


def fdb_state(roles, target, *, only=None):
    snapshots = {}
    for bridge in sorted({b for b, _ in roles.values()}):
        if only is not None and bridge != only:
            continue
        output = protected("/usr/bin/ovs-appctl", "fdb/show", bridge)
        port_map = {
            r: int(protected("/usr/bin/ovs-vsctl", "get", "Interface", t, "ofport"))
            for r, (b, t) in roles.items()
            if b == bridge
        }
        hop = "uso1" if "uso1" in port_map else "transit_far"
        if port_map[hop] < 1:
            raise ValueError(f"{bridge}: invalid port number for {hop}")
        if not any(row.lower().split()[:4] == ["port", "vlan", "mac", "age"] for row in output.splitlines()):
            raise ValueError(f"{bridge}: unrecognized fdb/show format")
        observed = []
        for line in output.splitlines():
            fields = line.split()
            if len(fields) >= 3 and fields[1] == "0" and fields[2].lower() == target:
                if len(fields) != 4:
                    raise ValueError(f"{bridge}: malformed target FDB entry")
                observed.append(dict(port=fields[0], age=fields[3]))
        valid = len(observed) == 1 and observed[0]["port"] == str(port_map[hop])
        snapshots[bridge] = dict(
            output=output,
            ofports=port_map,
            expected_egress_role=hop,
            expected_egress_verified=valid,
            observed=observed,
        )
    return snapshots


@contextmanager
def fixture_route(win, ready, folder, roles):
    """Pin the VLAN 0 receiver route for the window and release entries we installed."""
    project = ready["project_id"]
    topology, _, target, target_tap = TARGETS[project]
    if (
        topology != win["topology"]
        or roles != ports_for(topology)
        or roles["uso1"][1] != target_tap
        or ready["macs"]["uso-01"].lower() != target
    ):
        raise ValueError("Unexpected NPS unicast route")
    original = fdb_state(roles, target)
    write_json(folder / "fdb-original.json", dict(project_id=project, mac=target, vlan=0, bridges=original))
    successful_writes = {}
    report = dict(mac=target, vlan=0, added={}, removed=[], errors=[])
    try:
        if win["generator_invoked"]:
            for bridge, entry in original.items():
                if len(entry["observed"]) > 1:
                    raise ValueError(f"{bridge}: ambiguous receiver FDB entries")
            for bridge, entry in original.items():
                current = fdb_state(roles, target, only=bridge)[bridge]
                hop = entry["expected_egress_role"]
                port_name = roles[hop][1]
                port = entry["ofports"][hop]
                expected = [dict(port=str(port), age="static")]
                if current["ofports"] != entry["ofports"] or len(current["observed"]) > 1:
                    raise ValueError(f"{bridge}: receiver route changed during preparation")
                if current["observed"] == expected:
                    continue
                # OVS 3.7.1 promotes or moves the entry directly, without a gap for flooding.
                protected("/usr/bin/ovs-appctl", "fdb/add", bridge, port_name, "0", target)
                successful_writes[bridge] = port
                active = fdb_state(roles, target, only=bridge)[bridge]
                if active["observed"] != expected or not active["expected_egress_verified"]:
                    # The readback identified no static entry that we can safely remove.
                    del successful_writes[bridge]
                    raise ValueError(
                        f"{bridge}: static receiver route not confirmed for {target}, VLAN 0, "
                        f"port {port_name} (ofport {port}); observed {active['observed']}"
                    )
                report["added"][bridge] = port
        yield
        if win["generator_invoked"]:
            for bridge, entry in fdb_state(roles, target).items():
                port = original[bridge]["ofports"][entry["expected_egress_role"]]
                expected = [dict(port=str(port), age="static")]
                if entry["observed"] != expected or not entry["expected_egress_verified"]:
                    raise ValueError(f"{bridge}: static receiver route did not persist for the full window")
    finally:
        # A successful write can be followed by a failed read. Check ownership
        # again before undoing it, even when the first readback was unavailable.
        for bridge, port in reversed(successful_writes.items()):
            try:
                actual = fdb_state(roles, target, only=bridge)[bridge]
                if not actual["observed"]:
                    continue
                if (
                    actual["observed"] != [dict(port=str(port), age="static")]
                    or not actual["expected_egress_verified"]
                ):
                    raise ValueError("entry changed externally; preserved")
                report["added"][bridge] = port
                protected("/usr/bin/ovs-appctl", "fdb/del", bridge, "0", target)
                report["removed"].append(bridge)
            except Exception as exc:
                report["errors"].append(f"{bridge}: {exc}")
        try:
            restored = fdb_state(roles, target)
            report["bridges"] = restored
            for bridge in successful_writes:
                if any(row["age"] == "static" for row in restored[bridge]["observed"]):
                    report["errors"].append(f"{bridge}: static receiver entry is present after release")
        finally:
            write_json(folder / "fdb-restored.json", report)
        if report["errors"]:
            raise ValueError(", ".join(report["errors"]))


@contextmanager
def captures(roles, folder, macs):
    kc, bg_mac = macs["kc-01"], macs["bg-01"]
    if not all(re.fullmatch(r"[a-f0-9]{2}(:[a-f0-9]{2}){5}", mac) for mac in (kc, bg_mac)):
        raise ValueError("Invalid fixture MAC")
    params = [
        (r, r, "in" if r == "kc" else "out", f"ether src {kc}", 2048) for r in ("kc", "uso1", "uso2", "uso3")
    ]
    params += [
        (r, t, d, f"ether src {bg_mac}", 48)
        for r, t, d in (
            ("offered", "bg", "in"),
            ("delivered", "uso1", "out"),
            ("witness2", "uso2", "out"),
            ("witness3", "uso3", "out"),
        )
    ]
    params.append(("canary", "kc", "in", "ether proto 0x88b8", 65535))
    bounds = {}
    with ExitStack() as stack:
        procs = []

        def capture_error(proc, label, err):
            fail_command(proc.returncode, proc.args, f"binary capture: {folder / (label + '.pcap')}",
                         err.read_bytes())

        def require_running(label, proc, err):
            if proc.poll() is not None:
                if proc.returncode:
                    capture_error(proc, label, err)
                raise ValueError(f"{label}: capture terminated before the end of the measurement")

        def stop(label, proc, err, exc_type, exc, tb):
            if proc.poll() is None:
                proc.send_signal(signal.SIGINT)
                try:
                    proc.wait(5)
                except subprocess.TimeoutExpired:
                    proc.terminate()
                    try:
                        proc.wait(5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(5)

            if proc.returncode and not (isinstance(exc, subprocess.CalledProcessError) and exc.cmd == proc.args):
                try:
                    capture_error(proc, label, err)
                except subprocess.CalledProcessError as cleanup_error:
                    if exc is None:
                        raise
                    if hasattr(exc, "add_note"):
                        exc.add_note(str(cleanup_error))

        for label, role, direction, capture_filter, size in params:
            tap = roles[role][1]
            err = folder / (label + ".stderr")
            out = stack.enter_context((folder / (label + ".pcap")).open("xb"))
            log = stack.enter_context(err.open("xb"))
            cmd = [
                *([] if os.geteuid() == 0 else ["sudo", "-n"]),
                "/usr/bin/tcpdump",
                "-n",
                "-p",
                "-Q",
                direction,
                "-B",
                "16384",
                "-s",
                str(size),
                "--time-stamp-precision=nano",
                "-i",
                tap,
                "-w",
                "-",
                capture_filter,
            ]
            proc = subprocess.Popen(cmd, stdout=out, stderr=log, env={**os.environ, "LC_ALL": "C"})
            stack.push(partial(stop, label, proc, err))
            procs.append((label, proc, err))
        for label, proc, err in procs:
            deadline = time.monotonic() + 8
            while "listening on" not in err.read_text(errors="replace"):
                if proc.poll() not in (None, 0):
                    capture_error(proc, label, err)
                if proc.returncode is not None or time.monotonic() >= deadline:
                    raise ValueError(f"{label}: capture not ready: {err.read_text(errors='replace')}")
                time.sleep(0.025)
            bounds[label] = dict(start_mono_ns=str(time.monotonic_ns()), end_mono_ns=None, capture_drops=None)
        for label, proc, err in procs:
            require_running(label, proc, err)
        yield bounds
        for label, proc, err in procs:
            require_running(label, proc, err)
            bounds[label]["end_mono_ns"] = str(time.monotonic_ns())
    for label, proc, err in procs:
        drops = re.findall(r"^(\d+) packets? dropped by kernel\s*$", err.read_text(), re.M)
        if len(drops) != 1:
            raise ValueError(f"{label}: incomplete tcpdump transcript")
        bounds[label]["capture_drops"] = int(drops[0])


def fixture_links(project, nodes):
    mapping = {
        (n["node_id"], p["port_number"]): p["interface"]
        for n in nodes
        for p in n["properties"].get("ports_mapping", [])
        if p.get("type") == "tap"
    }
    links = _api(DEFAULT_GNS3, "/" + project + "/links")
    for link in links:
        ends = [
            mapping[(e["node_id"], e["port_number"])]
            for e in link["nodes"]
            if (e["node_id"], e["port_number"]) in mapping
        ]
        if len(ends) == 1:
            link["tap"] = ends[0]
    return links


@contextmanager
def source_window(win, seconds, folder, ready, cancelled):
    project = ready["project_id"]
    nodes = _api(DEFAULT_GNS3, "/" + project + "/nodes")
    (node,) = [n for n in nodes if n["name"] == bg.NAME]
    target = {"container": ready["containers"]["uso-01"], "mac": ready["macs"]["uso-01"]}
    port_rows = {r["port"]: r["status"] for r in read_matrix(project)["ports"]}
    try:
        # fixture_sender validates pinned target identity, TAPs, path, live limits and ensure_binary.
        command, details = fixture_sender(
            project,
            nodes,
            fixture_links(project, nodes),
            port_rows,
            target,
            win["rate_kbps"],
            live.MATRIX_FRAME_BYTES,
            live.PCP,
            seconds,
        )
        write_json(folder / "source.json", details)
        journal = folder / "source.jsonl"
        with reserve_source_cpu(ready["containers"]["kc-01"]) as affinity:
            command[4:4] = ["taskset", "-c", str(affinity["source_cpu"])]
            with journal.open("xb") as out, (folder / "source.stderr").open("xb") as err:
                proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=out, stderr=err)
                try:
                    deadline = time.monotonic() + 8
                    while b"\n" not in journal.read_bytes():
                        if proc.poll() is not None or time.monotonic() >= deadline:
                            raise ValueError("Background source failed to report start")
                        wait_until(time.monotonic_ns() + 20_000_000, cancelled)
                    first = json.loads(journal.read_bytes().splitlines()[0])
                    if (
                        first["event"] != "started"
                        or first["rate_kbps"] != win["rate_kbps"]
                        or first["dst_mac"] != target["mac"]
                    ):
                        raise ValueError("Unexpected C generator start receipt")
                    if proc.poll() is not None:
                        raise ValueError("Background source stopped before measurement")
                    yield first["start_mono_ns"]
                    proc.wait(timeout=4)
                finally:
                    proc.stdin.close()  # the live ELF checks for EOF/HUP throughout its bounded run
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.terminate()
                        proc.wait(timeout=5)
                    if proc.returncode:
                        fail_command(proc.returncode, command, journal.read_bytes(),
                                     (folder / "source.stderr").read_bytes())
        finished = json.loads(journal.read_bytes().splitlines()[-1])
        if (
            finished["event"] != "finished"
            or finished["reason"] != "deadline"
            or finished["start_mono_ns"] != first["start_mono_ns"]
        ):
            raise ValueError("Missing or interrupted C generator finish receipt")
    finally:
        deadline = time.monotonic() + 5
        while True:
            try:
                restored = bg.source_qdisc(project, node, "restore")
                break
            except (ValueError, subprocess.CalledProcessError):
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.1)
        q, n = bg_state(project, node)
        if restored["qdisc"]["kind"] != "fq_codel" or q["kind"] != "fq_codel" or n:
            raise ValueError("bg-01 restoration failed")


def bg_packets(path, start, end, duration, source, target, expected_sent):
    seconds = [0] * duration
    seen = set()
    macs = bytes.fromhex((target + source).replace(":", ""))
    ether_type = bytes.fromhex(live.ETHERTYPE[2:])
    tagged = valid = duplicates = total = 0
    for at, length, frame in packets(path):
        vlan = frame[12:14] == bytes.fromhex("8100")
        kind = 16 if vlan else 12
        if frame[kind : kind + 2] != ether_type:
            continue
        total += 1
        if (
            frame[:12] != macs
            or length != live.MATRIX_FRAME_BYTES
            or len(frame) < kind + 14
            or frame[kind + 2 : kind + 6] != b"GNS3"
        ):
            raise ValueError(f"{path.name}: unexpected background frames")
        tagged += vlan and frame[14:16] == b"\x00\x00"
        seq = int.from_bytes(frame[kind + 6 : kind + 14], "big")
        if expected_sent is not None and not 1 <= seq <= expected_sent:
            raise ValueError(f"{path.name}: sequence outside the bounded source receipt")
        duplicates += seq in seen
        seen.add(seq)
        if start <= at < end:
            seconds[(at - start) * duration // (end - start)] += length
            valid += 1
    return dict(
        seconds=seconds,
        frames=valid,
        observed=total,
        pcp0=tagged,
        seq64=dict(duplicates=duplicates, gaps=expected_sent - len(seen) if expected_sent is not None else 0),
    )


def background(folder, win, seconds, start, end, ready, bounds):
    invoked = win["generator_invoked"]
    receipt = folder / "source.jsonl"
    sent = json.loads(receipt.read_bytes().splitlines()[-1])["sent"] if invoked else None
    samples = {}
    files = []
    for role in ("offered", "delivered", "witness2", "witness3"):
        path = folder / (role + ".pcap")
        samples[role] = bg_packets(
            path, start, end, seconds, ready["macs"]["bg-01"], ready["macs"]["uso-01"], sent
        )
        files.extend([evidence(path, folder), evidence(path.with_suffix(".stderr"), folder)])
    if any(bounds[r]["capture_drops"] for r in ("offered", "delivered")):
        raise ValueError("Background capture drops make seq64 accounting incomplete")
    if invoked:
        files.append(evidence(receipt, folder))
    totals = {}
    rates = {}
    for role in ("offered", "delivered"):
        sample = samples[role]
        size = sum(sample["seconds"])
        wire = size + sample["frames"] * live.L1_OVERHEAD_BYTES
        totals[role] = dict(
            frames=sample["frames"],
            l2_bytes=size,
            l1_bytes=wire,
            l2_mbps=size * 8 / seconds / 1e6,
            l1_mbps=wire * 8 / seconds / 1e6,
        )
        rates[role] = [v * 8 / 1e6 for v in sample["seconds"]]
    desired = win["rate_kbps"] / 1000
    source = samples["offered"]
    pacing = dict(
        seconds=[
            dict(index=i, offered_l2_mbps=o, delivered_l2_mbps=d)
            for i, (o, d) in enumerate(zip(rates["offered"], rates["delivered"]))
        ],
        mean_offered_l2_mbps=totals["offered"]["l2_mbps"],
        max_abs_deviation_pct=max(abs(v / desired - 1) * 100 for v in rates["offered"]) if desired else None,
        seq64={r: samples[r]["seq64"] for r in totals},
        pcp0_fraction=source["pcp0"] / source["observed"] if source["observed"] else None,
    )
    witnesses = [
        dict(
            port_role=f"uso{i}",
            matching_bg_frames=samples[f"witness{i}"]["observed"],
            capture_drops=bounds[f"witness{i}"]["capture_drops"],
            complete=bounds[f"witness{i}"]["capture_drops"] == 0,
        )
        for i in (2, 3)
    ]
    return dict(**totals, generator_invoked=invoked, pacing=pacing, evidence=files), witnesses


class Telemetry:
    def __init__(self, ready):
        self.cids = {n: cid for n, cid in ready["containers"].items() if n.startswith("uso-")}
        self.states = {}
        self.clocks = []
        self.series = {
            f"{n}/{sid}": dict(timeline=[], confrev_mismatches=0) for n in self.cids for sid in STREAMS
        }
        with ThreadPoolExecutor(max_workers=3) as pool:
            for n, info in zip(self.cids, pool.map(probe, self.cids.values())):
                self.states[n] = dict(
                    log=info["log"], offset=info["sample"]["offset"], latest=info["sample"]["latest"]
                )

    def read(self, n):
        state = self.states[n]
        r = probe(self.cids[n], state["log"], state["offset"])
        state["offset"] = r["offset"]
        state["latest"].update(r["latest"])
        return r

    def observe(self, start, seconds, cancelled):
        end = start + seconds * 10**9
        with ThreadPoolExecutor(max_workers=3) as pool:
            # Sample in the middle of each bin, then drain the last half-second of reject events.
            for i in range(seconds + 1):
                wait_until(min(end, start + i * 10**9 + 500_000_000), cancelled)
                self.clocks.append(sample_clock())
                for n, r in zip(self.cids, pool.map(self.read, self.cids)):
                    for sid in STREAMS:
                        pair = self.series[f"{n}/{sid}"]
                        pair["confrev_mismatches"] += sum(
                            start <= m * 1_000_000 < end for m in r["mismatch_times"].get(sid, [])
                        )
                        raw = self.states[n]["latest"].get(sid, {})
                        at = r["mono_ns"]
                        if i == seconds or not start <= at < end:
                            continue  # no samples outside the cohort; incomplete coverage fails the outcome
                        status = raw.get("status", "missing")
                        age = None
                        if "rx_ms" in raw:
                            age = at // 1_000_000 - raw["rx_ms"]
                            status = "active" if active_sample(raw, at) else "expired"
                        pair["timeline"].append(
                            dict(
                                mono_ns=str(at),
                                age_ms=age,
                                status=status,
                                **{k: raw.get(k) for k in ("sqNum", "stNum", "tal_ms")},
                            )
                        )

    def finish(self, folder):
        for pair in self.series.values():
            rows = pair["timeline"]
            ages = [r["age_ms"] for r in rows if r["age_ms"] is not None]
            sq = [r["sqNum"] for r in rows]
            pair.update(
                min_age_ms=min(ages, default=None),
                max_age_ms=max(ages, default=None),
                sq_delta=sq[-1] - sq[0] if sq and None not in sq and sq[-1] >= sq[0] else None,
                all_active=bool(rows) and all(r["status"] == "active" for r in rows),
            )
        path = folder / "telemetry.json"
        write_json(path, self.series)
        return dict(period_ms=1000, evidence=evidence(path, folder), pairs=self.series)


def acquire(win, timing, folder, ready, cancelled, notify):
    roles = ports_for(win["topology"])
    seconds = timing["measure_s"]
    head = git_head()
    notify("settle")
    wait_until(time.monotonic_ns() + timing["settle_s"] * 10**9, cancelled)
    times = []
    with fixture_route(win, ready, folder, roles), captures(roles, folder, ready["macs"]) as bounds:
        sampler = Telemetry(ready)
        first_fdb = fdb_state(roles, ready["macs"]["uso-01"])
        write_json(folder / "fdb-before.json", first_fdb)
        if win["generator_invoked"] and not all(s["expected_egress_verified"] for s in first_fdb.values()):
            raise ValueError(
                "The unicast destination was not learned on its expected OVS port before the window"
            )
        before = queue_snapshot(roles)
        write_json(folder / "queues-before.json", before)
        times.append(sample_clock())
        notify("measure")
        ctx = (
            source_window(win, seconds, folder, ready, cancelled)
            if win["generator_invoked"]
            else nullcontext()
        )
        with ctx as generated_start:
            start = generated_start if generated_start is not None else time.monotonic_ns()
            sampler.observe(start, seconds, cancelled)
            times.extend(sampler.clocks)
        end = start + seconds * 10**9
        notify("rx-tail")
        wait_until(end + timing["rx_tail_s"] * 10**9, cancelled)
        notify("queues")
        after = queue_snapshot(roles)
        last_fdb = fdb_state(roles, ready["macs"]["uso-01"])
        write_json(folder / "queues-after.json", after)
        write_json(folder / "fdb-after.json", last_fdb)
        times.append(sample_clock())
    clock_path = folder / "clocks.json"
    offsets = [a["wall_ns"] - a["mono_ns"] for a in times]
    clock = dict(
        vm_boot_id=Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
        source="Linux guest kernel CLOCK_REALTIME (TAP), bracketed CLOCK_MONOTONIC",
        precision_ns=1,
        offset_brackets=[
            dict(mono_ns=str(a["mono_ns"]), realtime_ns=str(a["wall_ns"]), span_ns=a["span_ns"])
            for a in times
        ],
        suitable_for_latency=max(offsets) - min(offsets) <= 1_000_000
        and max(t["span_ns"] for t in times) <= 100_000,
    )
    # Keep the v1.0 run brackets unchanged; the hashed evidence holds acquisition diagnostics.
    brackets = [dict(bracket, retries=a["retries"], raw_max_bracket_ns=a["raw_max_bracket_ns"])
                for bracket, a in zip(clock["offset_brackets"], times)]
    write_json(clock_path, dict(clock, offset_brackets=brackets))
    clock["evidence"] = evidence(clock_path, folder)
    left, right = times[0], times[-1]
    epoch_start = wall_time(start, left, right)
    epoch_end = wall_time(end, left, right)
    transport = analyze_transport(
        folder, epoch_start, epoch_end, timing["rx_tail_s"] * 10**9, clock=clock, capture_bounds=bounds
    )
    bg_block, witnesses = background(folder, win, seconds, epoch_start, epoch_end, ready, bounds)

    def ref(n):
        return evidence(folder / n, folder)

    canary = canary_observation(folder / "canary.pcap", epoch_start, epoch_end,
                                stderr_path=folder / "canary.stderr", capture_drops=bounds["canary"]["capture_drops"])
    canary_capture = dict(pcap=ref("canary.pcap"), stderr=ref("canary.stderr"), bounds=bounds["canary"])

    # Bind the original state and cleanup transcript to the hashed post-window snapshot.
    write_json(
        folder / "fdb-after.json",
        dict(bridges=last_fdb, original=ref("fdb-original.json"), restored=ref("fdb-restored.json")),
    )
    fdb = dict(
        before=ref("fdb-before.json"),
        after=ref("fdb-after.json"),
        witnesses=witnesses,
        expected_egress_verified=all(s["expected_egress_verified"] for s in last_fdb.values())
        if win["generator_invoked"]
        else None,
        zero_flood=not any(w["matching_bg_frames"] for w in witnesses) if win["generator_invoked"] else None,
    )
    window = {k: timing[k] for k in ("settle_s", "measure_s", "cooldown_s", "rx_tail_s")}
    window.update(
        measure_start_mono_ns=str(start),
        measure_end_mono_ns=str(end),
        started_at_utc=datetime.fromtimestamp(epoch_start / 1e9, timezone.utc)
        .isoformat()
        .replace("+00:00", "Z"),
    )
    notify("cooldown")
    wait_until(time.monotonic_ns() + timing["cooldown_s"] * 10**9, cancelled)
    return dict(
        metadata=dict(
            schema_version=SCHEMA_VERSION,
            mac_audit=ready["mac_audit"],
            canary_capture=canary_capture,
            **canary,
            git_head=head,
            elf_sha256=ready["elf_sha256"],
            device_elf_sha256=ready["device_elf_sha256"],
            kc01_sha256=ready["kc01_sha256"],
            qos_profile=dict(name="nps-100", qos_enabled=True, port_limit_mbps=100),
            qdisc_config_hash=before["qdisc_config_hash"],
            window=window,
            topology=win["topology"],
            scenario="stationary_background",
            rate_l2_mbps=win["rate_kbps"] / 1000,
            rate_l1_mbps=win["rate_l1_mbps"],
            port_percent=win["percent"],
            port_percent_basis="nominal_L2",
            frame_bytes=win["frame_bytes"],
        ),
        background=bg_block,
        queues=dict(
            before=ref("queues-before.json"), after=ref("queues-after.json"), ports=deltas(before, after)
        ),
        fdb=fdb,
        goose_transport=transport,
        telemetry=sampler.finish(folder),
    )
