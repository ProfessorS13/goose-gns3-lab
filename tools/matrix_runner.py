"""Plan or acquire bounded, paired NPS measurements. --dry-run is entirely offline."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import signal
import threading
from uuid import uuid4

import live_contract as live


TOPOLOGIES = ("cascade", "star")


def plan_series(
    *,
    topologies=TOPOLOGIES,
    levels=None,
    repeats=3,
    settle_s=5,
    measure_s=None,
    cooldown_s=2,
    rx_tail_s=1,
    switch_estimate_s=20,
    stationary=False,
):
    if levels is None:
        levels = list(live.LEVELS)
    if measure_s is None:
        measure_s = live.DURATION_S_DEFAULT
    for name, items, choices in (("topologies", topologies, TOPOLOGIES), ("levels", levels, live.LEVELS)):
        if (
            not isinstance(items, (list, tuple))
            or not items
            or any(type(x) is not (str if name == "topologies" else int) or x not in choices for x in items)
            or len(set(items)) != len(items)
        ):
            raise ValueError(f"Unknown, empty or duplicate {name}")
    if type(stationary) is not bool or type(repeats) is not int or not 1 <= repeats <= 3:
        raise ValueError("Expected 1..3 repeats")
    if stationary and (len(levels), len(topologies), repeats) != (1, 1, 1):
        raise ValueError("A stationary run requires one topology, level and repeat")
    for value in (settle_s, cooldown_s, rx_tail_s, switch_estimate_s):
        if type(value) is not int or not 0 <= value <= 600:
            raise ValueError("Expected an integer interval between 0 and 600 seconds")
    if rx_tail_s < 1:
        raise ValueError("At least one second of receiver follow-up is required")
    timing = dict(
        settle_s=settle_s,
        measure_s=measure_s,
        cooldown_s=cooldown_s,
        rx_tail_s=rx_tail_s,
        switch_estimate_s=switch_estimate_s,
    )
    topologies = [name for name in TOPOLOGIES if name in topologies]
    windows = []
    switches = pair = 0
    initial = topologies[0] if stationary else "cascade"
    opened = initial
    for repeat in range(1, repeats + 1):
        for level in levels:
            pair += 1
            rate = live.matrix_rate_kbps(level)
            live.validate_live(rate, live.MATRIX_FRAME_BYTES, live.PCP, measure_s)
            for name in topologies:
                switches += opened != name
                opened = name
                windows.append(
                    dict(
                        index=len(windows) + 1,
                        pair=pair,
                        repeat=repeat,
                        topology=name,
                        percent=level,
                        rate_kbps=rate,
                        rate_l1_mbps=live.rate_l1_kbps(rate, live.MATRIX_FRAME_BYTES) / 1000,
                        frame_bytes=live.MATRIX_FRAME_BYTES,
                        generator_invoked=rate > 0,
                    )
                )
    switches += opened != "cascade"  # include the mandatory final return
    window_seconds = len(windows) * (settle_s + measure_s + cooldown_s + rx_tail_s)
    switch_seconds = switches * switch_estimate_s
    return dict(
        topologies=topologies,
        levels=list(levels),
        repeats=repeats,
        stationary=stationary,
        initial=initial,
        timing=timing,
        windows=windows,
        switches=switches,
        window_seconds=window_seconds,
        switch_seconds=switch_seconds,
        total_seconds=window_seconds + switch_seconds,
    )


def write_json(path, obj):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2, ensure_ascii=False, allow_nan=False) + "\n", encoding="utf-8")
    tmp.replace(path)


def execute_series(plan, folder, *, cancelled=None, progress=None, runtime=None):
    """Effects start only after canonical regeneration and admission. Caller owns the run folder."""
    from matrix_runtime import PreflightFailure
    from run_artifact import evidence, render_run

    selected = plan_series(
        **{k: plan[k] for k in ("topologies", "levels", "repeats", "stationary")}, **plan["timing"]
    )
    if plan != selected:
        raise ValueError("Run plan differs from the live contract")
    if runtime is None:
        from matrix_runtime import Runtime

        runtime = Runtime()
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    index_path = folder / "matrix-index.json"
    # Exclusive creation protects archived attempts from accidental reuse.
    with index_path.open("x", encoding="utf-8") as file:
        file.write("{}\n")
    cancelled = cancelled if cancelled is not None else threading.Event()
    run_id = str(uuid4())
    index = dict(series_id=run_id, plan=plan, windows=[], status="starting", restoration=None)
    write_json(index_path, index)
    plan_hash = hashlib.sha256(json.dumps(plan, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    def notify(phase, win=None):
        row = dict(
            phase=phase,
            n=len(plan["windows"]),
            total=len(plan["windows"]),
            k=win["index"] if win else 0,
            pair=win["pair"] if win else None,
            topology=win["topology"] if win else None,
            percent=win["percent"] if win else None,
            series_id=run_id,
            at_utc=datetime.now(timezone.utc).isoformat(),
        )
        write_json(folder / "progress.json", row)
        if progress is not None:
            progress(row)

    def checkpoint():
        if cancelled.is_set():
            raise InterruptedError("Matrix stopped")

    def ready_report(topology, path, phase):
        try:
            report = runtime.require_ready(topology)
        except PreflightFailure as exc:
            write_json(path.parent / "preflight-failed.json", dict(exc.report, phase=phase, error=str(exc)))
            raise
        write_json(path, report)
        return report

    try:
        checkpoint()
        with runtime.lease() as lease:
            runtime.admit(lease, plan["initial"])
            try:
                for win in plan["windows"]:
                    checkpoint()
                    name = win["topology"]
                    sub = folder / f"{win['index']:02}-{name}-{win['percent']}"
                    sub.mkdir()
                    notify("prepare", win)
                    with runtime.guard(name, sub, lease):
                        ready = ready_report(name, sub / "inventory.json", "prepare")
                        notify("window", win)
                        blocks = runtime.measure(
                            win, plan["timing"], sub, ready, cancelled, lambda s: notify(s, win)
                        )
                        notify("readback", win)
                        readback = ready_report(name, sub / "ac5-readback.json", "readback")
                        blocks["final_ac5_readback"] = dict(
                            status="pass",
                            project=readback["project_id"],
                            summary=evidence(sub / "ac5-readback.json", sub),
                        )
                    blocks["metadata"].update(
                        plan_hash=plan_hash,
                        run_id=str(uuid4()),
                        repeat=win["repeat"],
                        inventory=evidence(sub / "inventory.json", sub),
                        isolation_before=evidence(sub / "project-isolation-before.json", sub),
                        isolation_after=evidence(sub / "project-isolation-after.json", sub),
                    )
                    record = render_run(**blocks)
                    write_json(sub / "run.json", record)
                    outcome = record["outcomes"]["overall"]
                    index["windows"].append(
                        dict(**win, artifact=evidence(sub / "run.json", folder), status=outcome)
                    )
                    index["status"] = "running"
                    write_json(index_path, index)
                    if outcome == "fail":
                        raise ValueError(f"Window {win['index']} failed acceptance; see {sub.name}/run.json")
            finally:
                # The same exclusive lease covers restoration even after a preparation error or cancellation.
                area = folder / "restore-cascade"
                try:
                    notify("restore")
                finally:
                    try:
                        with runtime.guard("cascade", area, lease):
                            restored = ready_report("cascade", area / "ac5-readback.json", "restore")
                        index["restoration"] = evidence(area / "ac5-readback.json", folder)
                    except BaseException as exc:
                        index["restoration_error"] = f"{type(exc).__name__}: {exc}"
                        raise
        index["status"] = "warn" if any(r["status"] == "warn" for r in index["windows"]) else "pass"
    except BaseException as exc:
        index.update(
            status="cancelled" if isinstance(exc, (InterruptedError, KeyboardInterrupt)) else "failed",
            error=f"{type(exc).__name__}: {exc}",
        )
        raise
    finally:
        try:
            if index["restoration"]:
                lock = runtime.console_lock("cascade")
                index["console_lock_after"] = lock
                if lock.get("measurement_active") is not False or lock.get("blocked") is not False:
                    index["status"] = "failed"
                    raise ValueError(f"Cascade console remained locked: {lock}")
                final_path = folder / "restore-cascade" / "ac5-final.json"
                write_json(
                    final_path,
                    dict(
                        guarded_readback=index["restoration"],
                        console_lock=lock,
                        project=restored["project_id"],
                    ),
                )
                index["final_ac5_readback"] = evidence(final_path, folder)
        finally:
            write_json(index_path, index)
            notify(index["status"])
    return index


def describe(plan):
    lines = ["# pair repeat topology % kbps_L2 Mbps_L1 frame_bytes generator"]
    for row in plan["windows"]:
        lines.append(
            "{index:02} {pair:02} {repeat} {topology:7} {percent:2} {rate_kbps:5} "
            "{rate_l1_mbps:5.2f} {frame_bytes} ".format(**row)
            + ("on" if row["generator_invoked"] else "off")
        )
    lines.append(f"windows={len(plan['windows'])} switches={plan['switches']} (includes return to cascade)")
    lines.append(
        f"windows_s={plan['window_seconds']} switches_s={plan['switch_seconds']} total_s={plan['total_seconds']}"
    )
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--topologies", nargs="+", choices=TOPOLOGIES, default=TOPOLOGIES)
    parser.add_argument("--levels", nargs="+", type=int)
    parser.add_argument("--repeats", type=int)
    parser.add_argument("--settle-s", type=int, default=5)
    parser.add_argument("--measure-s", type=int, default=live.DURATION_S_DEFAULT)
    parser.add_argument("--cooldown-s", type=int, default=2)
    parser.add_argument("--rx-tail-s", type=int, default=1)
    parser.add_argument("--switch-estimate-s", type=int, default=20)
    parser.add_argument(
        "--stationary", action="store_true", help="Exactly one selected topology, level and repeat"
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--out", type=Path)
    args = vars(parser.parse_args())
    out, dry = args.pop("out"), args.pop("dry_run")
    if args["repeats"] is None:
        args["repeats"] = 1 if args["stationary"] else 3
    plan = plan_series(**args)
    if dry:
        print(describe(plan))
        return
    if not out:
        parser.error("--out is required for measurement")
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    execute_series(plan, out, cancelled=stop)


if __name__ == "__main__":
    main()
