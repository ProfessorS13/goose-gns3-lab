"""Shared matching rules for online and offline application receive evidence."""
from collections import Counter, defaultdict

MS = 1_000_000
EVENTS = {"RX_FRAME_ACCEPTED", "SUBSCRIPTION_ACTIVATED", "SUBSCRIPTION_EXPIRED", "SUBSCRIPTION_RECOVERED"}


def receive_event(fields):
    st, sq, mono, epoch = (int(fields[key]) for key in ("stNum", "sqNum", "mono_ms", "epoch"))
    if not (0 <= st < 2**32 and 0 <= sq < 2**32 and mono >= 0 and epoch >= 0):
        raise ValueError("Недопустимые значения счётчиков в журнале подписчика.")
    return {"event": fields["event"], "stream": fields["stream"], "run": fields["run"],
            "epoch": epoch, "mono_ms": mono, "st": st, "sq": sq}


def join_events(matches, events, offset, wait_ns):
    low, high = offset
    by_sequence = defaultdict(list)
    for index, event in enumerate(events):
        by_sequence[event["st"], event["sq"]].append(index)
    choices = []
    for (_, st, sq), arrival in matches:
        choices.append([index for index in by_sequence[int(st), int(sq)]
                        if events[index]["mono_ms"] * MS + low <= arrival + wait_ns
                        and (events[index]["mono_ms"] + 1) * MS + high > arrival])
    uses = Counter(index for candidates in choices for index in candidates)
    confirmed = [items[0] for items in choices if len(items) == 1 and uses[items[0]] == 1]
    lack = sum(not items for items in choices)
    return {"confirmed": len(confirmed), "unconfirmed": lack,
            "ambiguous": len(choices) - len(confirmed) - lack,
            "confirmed_by_run": dict(Counter(events[index]["run"] for index in confirmed))}

