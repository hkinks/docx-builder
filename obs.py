"""obs.py: Prometheus-style metrics and structured (JSON line) logs. Stdlib only."""
import json, sys, threading, time


class Metrics:
    def __init__(self):
        self.lock = threading.Lock()
        self.counters, self.summaries, self.gauges = {}, {}, {}

    @staticmethod
    def _key(name, labels):
        return (name, tuple(sorted(labels.items())))

    def inc(self, name, n=1, **labels):
        with self.lock:
            k = self._key(name, labels)
            self.counters[k] = self.counters.get(k, 0) + n

    def observe(self, name, seconds, **labels):
        with self.lock:
            k = self._key(name, labels)
            c, s = self.summaries.get(k, (0, 0.0))
            self.summaries[k] = (c + 1, s + seconds)

    def gauge(self, name, fn):
        self.gauges[name] = fn

    @staticmethod
    def _fmt(name, labels, value):
        lab = ",".join(f'{k}="{v}"' for k, v in labels)
        return f"{name}{{{lab}}} {value}" if lab else f"{name} {value}"

    def render(self):
        lines = []
        with self.lock:
            for (name, labels), v in sorted(self.counters.items()):
                lines.append(self._fmt(f"docx_{name}_total", labels, v))
            for (name, labels), (c, s) in sorted(self.summaries.items()):
                lines.append(self._fmt(f"docx_{name}_seconds_count", labels, c))
                lines.append(self._fmt(f"docx_{name}_seconds_sum", labels, round(s, 3)))
        for name, fn in sorted(self.gauges.items()):
            try:
                lines.append(self._fmt(f"docx_{name}", (), fn()))
            except Exception:  # a backend may be unreachable; metrics must still render
                lines.append(f"# docx_{name} unavailable")
        return "\n".join(lines) + "\n"


METRICS = Metrics()
_log_lock = threading.Lock()


def log(event, **fields):
    line = json.dumps({"ts": round(time.time(), 3), "event": event, **fields}, default=str)
    with _log_lock:
        sys.stderr.write(line + "\n")
        sys.stderr.flush()
