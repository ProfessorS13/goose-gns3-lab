"""Calculate traffic samples from cumulative Linux TAP counters."""
from collections import deque


class TapHistory:
    window = 120
    counters = {"speed": "bytes", "packets": "packets", "drops": "dropped"}

    def __init__(self):
        self.points = deque(maxlen=self.window + 1)
        self.previous = None
        self.latest = None

    def add(self, now, interface=None, stats=None):
        if interface is None:
            if self.previous is not None:
                self.points.append({"at": now})
                self.previous = None
            self.latest = None
            return
        point = {"at": now}
        if self.previous:
            before, previous_interface, previous_stats = self.previous
            elapsed = now - before
            if interface == previous_interface and 0 < elapsed <= 6:
                point["interval_s"] = elapsed
                for metric, counter in self.counters.items():
                    rates = []
                    for direction in ("rx", "tx"):
                        first = previous_stats[direction].get(counter)
                        last = stats[direction].get(counter)
                        delta = None if first is None or last is None or last < first else last - first
                        rates.append(delta * 8 / 1000 / elapsed if metric == "speed" and delta is not None
                                     else delta / elapsed if metric == "packets" and delta is not None
                                     else delta)
                    point[metric] = rates
        self.previous = (now, interface, stats)
        self.points.append(point)
        self.latest = point

    def recent(self, now):
        while self.points and self.points[0]["at"] < now - self.window:
            self.points.popleft()
        return list(self.points)
