"""Join a scheduled GOOSE change with its first TX/RX and runtime evidence."""
from bisect import bisect_left
from collections import Counter, defaultdict

MS = 1_000_000
TT6_STREAM = "kc01.commands"
TT6_LIMIT_NS = 3 * MS
TIMING_FIELDS = {
    "TIMED_ACTION": ("deadline_ns", "loop_wake_ns", "decision_ns", "apply_before_ns", "apply_after_ns", "revision"),
    "PUBLISH_ATTEMPT": ("revision", "send_before_ns", "send_after_ns", "rc"),
    "RX_FRAME_ACCEPTED": ("socket_read_ns", "callback_ns", "accept_before_ns", "accept_after_ns"),
}


def timing_event(fields, detail, line, filename):
    event = fields["event"]
    if event not in TIMING_FIELDS or fields.get("stNum") == "NA" or fields.get("detail_truncated") != "0":
        return None
    values = dict(word.split("=", 1) for word in detail.split() if "=" in word)
    try:
        parsed = {name: int(values[name]) for name in TIMING_FIELDS[event]}
        st, sq = int(fields["stNum"]), int(fields["sqNum"])
    except (KeyError, ValueError):
        return None
    if not 0 < st < 2**32 or not 0 <= sq < 2**32:
        return None
    return dict(parsed, event=event, stream=fields["stream"], st=st, sq=sq,
                plan=values.get("id"), step=values.get("step"), status=values.get("status"),
                filename=filename, line=line)


class ClockBatches:
    """Observed envelope for wall-minus-monotonic offsets around each capture batch."""

    def __init__(self, rows, before, after, capture_offset):
        self.before, self.after = before, after
        for clock in (before, after):
            if (clock["boot_id"] != rows[0]["boot_id"] or
                    clock["monotonic_offset_ns"] != capture_offset):
                raise ValueError("Не подтверждены общие монотонные часы захвата и ВМ.")
        self.batches = []
        for row in rows:
            if row["event"] != "capture_batch":
                continue
            start, end = row["start_ns"], row["end_ns"]
            low = min(start - row["start_mono_ns"], end - row["end_mono_ns"])
            high = max(start - row["start_before_wall_ns"], end - row["before_wall_ns"])
            if (row["capture_gap"] or row["clock_step"] or high < low or high-low > MS or
                    start >= end or (self.batches and start != self.batches[-1][1])):
                raise ValueError("Не подтверждено непрерывное и точное соответствие часов захвата.")
            self.batches.append((start, end, low, high))
        self.ends = [batch[1] for batch in self.batches]

    def wall_to_mono(self, timestamp):
        index = bisect_left(self.ends, timestamp)
        if index >= len(self.batches) or timestamp < self.batches[index][0]:
            raise ValueError("Кадр находится вне измеренного интервала привязки часов.")
        _, _, low, high = self.batches[index]
        return timestamp-high, timestamp-low

    def relative_offsets(self, source, target):
        result = []
        for tap in (source, target):
            clocks = [r["tap_clocks"][tap] for r in (self.before, self.after)]
            if any(c["boot_id"] != self.before["boot_id"] for c in clocks):
                raise ValueError("Устройства и захват находятся на разных загрузках Linux.")
            if clocks[0] != clocks[1] or self.before["containers"][tap] != self.after["containers"][tap]:
                raise ValueError("Изменилась привязка устройства или его монотонные часы.")
            result.append(clocks[0]["monotonic_offset_ns"] - self.before["monotonic_offset_ns"])
        return tuple(result)


def tt6_delivery(source, receiver, offsets, observation, selection=None):
    """Count changed states. Select by publisher time and follow RX across t2."""
    source_offset, receiver_offset = offsets
    window_start, window_end = observation
    actions = [row for row in source if row["event"] == "TIMED_ACTION" and row["status"] == "applied"]
    occurrences = Counter(row["st"] for row in actions)
    sends, state_sends, receives = defaultdict(list), defaultdict(list), defaultdict(list)
    for row in source:
        if row["event"] == "PUBLISH_ATTEMPT" and row["rc"] == 0:
            sends[row["st"], row["revision"], row["sq"]].append(row)
            state_sends[row["st"], row["revision"]].append(row)
    for row in receiver:
        if row["event"] == "RX_FRAME_ACCEPTED":
            receives[row["st"]].append(row)
    rx_until = max((rx["accept_after_ns"] - receiver_offset for rows in receives.values() for rx in rows),
                   default=None)
    records = []
    for action in actions:
        start = action["apply_before_ns"] - source_offset
        applied = action["apply_after_ns"] - source_offset
        if selection and (applied < selection[0] or start >= selection[1]):
            continue
        row = {"step": action["step"], "st_num": action["st"], "status": "unverified",
               "apply_log": [action["filename"], action["line"]]}
        records.append(row)
        if not 0 < window_start <= start <= applied <= window_end or occurrences[action["st"]] != 1:
            row["reason"] = "invalid_action_window_or_repeated_state"
            continue
        if selection and not selection[0] <= start <= applied < selection[1]:
            row["reason"] = "action_straddles_selection"
            continue
        candidates = [rx for rx in receives.get(action["st"], ())
                      if rx["accept_after_ns"] - receiver_offset >= applied]
        if not candidates:
            deadline = applied + TT6_LIMIT_NS
            tx = [event for event in state_sends.get((action["st"], action.get("revision")), ())
                  if applied <= event["send_before_ns"] - source_offset <= event["send_after_ns"] - source_offset
                  <= window_end]
            if not tx:
                row["reason"] = "no_confirmed_tx"
            elif rx_until is None:
                row["reason"] = "no_rx_evidence"
            elif deadline > window_end or rx_until < deadline:
                row["reason"] = "insufficient_rx_follow_up"
            else:
                row["status"] = "not_observed"
                first_tx = min(tx, key=lambda event: event["send_before_ns"])
                row["tx_log"] = [first_tx["filename"], first_tx["line"]]
            continue
        rx = min(candidates, key=lambda event: event["accept_after_ns"])
        read, callback, first, last = (rx[key] - receiver_offset for key in
                                        ("socket_read_ns", "callback_ns", "accept_before_ns", "accept_after_ns"))
        tx = sends[action["st"], action["revision"], rx["sq"]]
        if (len(tx) != 1 or not applied <= tx[0]["send_before_ns"]-source_offset <= read <= callback <= first <= last
                or tx[0]["send_after_ns"] < tx[0]["send_before_ns"] or last > window_end):
            row["reason"] = "rx_without_confirmed_tx_or_invalid_timestamps"
            continue
        lower, upper = first - applied, last - start
        status = "on_time" if upper <= TT6_LIMIT_NS else "late" if lower > TT6_LIMIT_NS else "unverified"
        row.update(status=status, latency_ns=[lower, upper], sq_num=rx["sq"],
                   tx_log=[tx[0]["filename"], tx[0]["line"]], rx_log=[rx["filename"], rx["line"]])
        if status == "unverified":
            row["reason"] = "threshold_straddled"
    counts = Counter(row["status"] for row in records)
    late_or_missing = counts["late"] + counts["not_observed"]
    verdict = ("failed" if late_or_missing else "unverified" if counts["unverified"] or not records else "passed")
    return dict(status=verdict, limit_ns=TT6_LIMIT_NS, changes=len(records), records=records,
                **{key: counts[key] for key in ("on_time", "late", "not_observed", "unverified")})


def correlate(source, receiver, frames, clock, source_offset, receiver_offset, wait_ns):
    sends, receives, observed = defaultdict(list), defaultdict(list), defaultdict(list)
    for row in source:
        if row["event"] == "PUBLISH_ATTEMPT" and row["rc"] == 0 and row["sq"] == 0:
            sends[row["st"], row["revision"]].append(row)
    for row in receiver:
        if row["event"] == "RX_FRAME_ACCEPTED" and row["sq"] == 0:
            receives[row["st"]].append(row)
    for frame in frames:
        if int(frame["sq_num"]) == 0:
            observed[int(frame["st_num"])].append(frame)
    result = []
    for action in source:
        if action["event"] != "TIMED_ACTION" or action["status"] != "applied":
            continue
        deadline, wake, decision, apply_start, applied = (
            action[key]-source_offset for key in ("deadline_ns", "loop_wake_ns", "decision_ns",
                                                  "apply_before_ns", "apply_after_ns"))
        if not (0 < wake <= decision <= apply_start <= applied and 0 < deadline <= decision):
            continue
        candidates = sends[action["st"], action["revision"]]
        candidates = [send for send in candidates if applied <= send["send_before_ns"]-source_offset
                      <= send["send_after_ns"]-source_offset <= applied + wait_ns]
        if len(candidates) != 1:
            continue
        send = candidates[0]
        send_start, send_end = (send[key]-source_offset for key in ("send_before_ns", "send_after_ns"))
        matches = []
        for frame in observed[action["st"]]:
            tx_min, tx_max = clock.wall_to_mono(frame["tx_ns"])
            # In GNS3 the source TAP is beyond the asynchronous uBridge hop.
            if send_start <= tx_max and tx_min <= send_end + wait_ns:
                matches.append((frame, tx_min, tx_max))
        if len(matches) != 1:
            continue
        frame, tx_min, tx_max = matches[0]
        row = dict(plan=action["plan"], step=action["step"], st_num=action["st"],
                   loop_wake_late_ns=max(wake-deadline, 0), decision_late_ns=decision-deadline,
                   apply_ns=applied-apply_start, apply_end_to_send_ns=send_start-applied,
                   send_call_ns=send_end-send_start, tx_capture_ns=frame["tx_ns"],
                   tx_numbers=frame["tx_numbers"], rx_numbers=frame["rx_numbers"],
                   tx_clock_width_ns=tx_max-tx_min, action_log=[action["filename"], action["line"]],
                   send_begin_to_tx_capture_ns=[max(0, tx_min-send_start), tx_max-send_start],
                   send_log=[send["filename"], send["line"]], status="rx_not_observed",
                   log_excerpt=[action["text"], send["text"]])
        result.append(row)
        if frame["rx_ns"] is None:
            continue
        rx_min, rx_max = clock.wall_to_mono(frame["rx_ns"])
        row.update(wire_ns=frame["rx_ns"]-frame["tx_ns"], rx_clock_width_ns=rx_max-rx_min,
                   status="rx_log_not_matched")
        found = []
        for receive in receives[action["st"]]:
            read, callback, accept_start, accept_end = (
                receive[key]-receiver_offset for key in ("socket_read_ns", "callback_ns",
                                                         "accept_before_ns", "accept_after_ns"))
            if (0 < read <= callback <= accept_start <= accept_end and rx_min <= read
                    and accept_end <= rx_max + wait_ns):
                found.append((receive, read, callback, accept_start, accept_end))
        if len(found) != 1:
            if found:
                row["status"] = "rx_log_ambiguous"
            continue
        receive, read, callback, accept_start, accept_end = found[0]
        row.update(status="matched", rx_to_socket_read_ns=[max(0, read-rx_max), read-rx_min],
                   decode_ns=callback-read, validation_and_accept_ns=accept_end-callback,
                   deadline_to_accept_ns=accept_end-deadline,
                   receive_log=[receive["filename"], receive["line"]])
        row["log_excerpt"].append(receive["text"])
    return result
