"""Reduce bench_terminal JSON to numeric per-round rows. Never echo paths or session data."""
import argparse
import json
import sys
from bisect import bisect_right
from pathlib import Path
from statistics import median, quantiles

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bench_fixture import CORE_SHA256, MAX_HOST_CPU, plan
from load_terminal_core import percentile


class HostNoise(ValueError):
    """A completed trial that cannot be paired under the predeclared limits."""


def host_profile(result, windows, smoke):
    strict = result.get("host_mode", "strict") == "strict"
    limit = result.get("max_host_cpu", MAX_HOST_CPU)
    if not (0 < limit <= MAX_HOST_CPU if strict else
            result["host_mode"] == "paired" and limit == 50):
        raise ValueError("unknown host policy")
    if not smoke and not 0 <= result["cpu_pct"] < limit:
        raise HostNoise("host CPU limit exceeded")
    loads = [result["cpu_pct"], *(s.get("cpu_pct", -1) for w in windows for s in w),
             result.get("end_cpu_pct", -1)]
    if any(not 0 <= v <= 100 for v in loads):
        raise ValueError("invalid host CPU window")
    if not smoke and (max(loads) >= limit if strict else loads[-1] >= 65):
        raise HostNoise(f"host CPU out of range: peak {max(loads)}, end {loads[-1]}")
    profiles = []
    for w in windows:
        # t=0 covers setup. Only full intervals enter the distribution.
        cpu = [s["cpu_pct"] for s in w[1:]]
        q = quantiles(cpu, n=100, method="inclusive")
        mid, p90, spread = median(cpu), q[89], q[74] - q[24]
        profiles.append(dict(median=round(mid, 2), p90=round(p90, 2), iqr=round(spread, 2)))
        if not smoke and (mid >= 55 or p90 >= 70 or spread > 15
                          or any(min(a, b) >= 80 for a, b in zip(cpu, cpu[1:]))):
            raise HostNoise(f"unstable host: {profiles[-1]}, peak {max(cpu)}")
    return [loads[0], min(loads[1:-1]), max(loads[1:-1]), loads[-1]], profiles


def summarize(result, smoke=False):
    cfg, cycles = result["config"], result["cycles"]
    if cfg != plan(cfg["name"], smoke):
        raise ValueError("configuration mismatch")
    size, seconds = cfg["sessions"], cfg["seconds"]
    if result["leftovers"] or len(cycles) != cfg["cycles"] or cfg["sockets"] != size:
        raise ValueError("incomplete run")
    windows = [c["samples"] for c in cycles]
    intervals = [b["at"] - a["at"] for w in windows for a, b in zip(w, w[1:])]
    if (any(len(w) != seconds // 3 + 1 for w in windows)
            or any(not abs(s["at"] - 3 * i) < .5 for w in windows for i, s in enumerate(w))
            or any(not 2.5 < dt < 3.5 for dt in intervals)):
        raise ValueError("invalid measurement window")
    loads, profiles = host_profile(result, windows, smoke)
    if (result["core_sha256"] != CORE_SHA256 or not result["python"].startswith("3.12.")
            or any(s["version"] != "1.3.7" or s["extension"] != "1.3.7" for w in windows for s in w)):
        raise ValueError("unexpected benchmark runtime")
    for c in cycles:
        if (len(c["producer_s"]) != size or c["checked"] != size * cfg["count"]
                or any(len(row) != cfg["count"] for row in c["producer_s"])
                or c["after"]["engine"]["n"] or c["retired"].get("sessions", 0)):
            raise ValueError("incomplete cycle")
        samples = c["samples"]
        if any(s["sessions"] != size or s["engine"]["n"] != size or s["hub"]["n"] != 1
               or s.get("active") != size or s.get("sockets") != size
               or s["core"].get("alive", 0) != size or s["drops"] or s["core"].get("panics")
               for s in samples):
            raise ValueError("invalid measurement window")
        if any(abs(at - cfg["offset"] - i / cfg["hz"]) >= .5
               for seq in c["producer_s"] for i, at in enumerate(seq)):
            raise ValueError("producer missed schedule")
        if cfg["name"] == "silent" and len({s["core"]["bytes_total"] for s in samples}) != 1:
            raise ValueError("output during silent measurement")

    def delta(get):
        return sum(get(w[-1]) - get(w[0]) for w in windows)

    row = dict(seconds=round(delta(lambda s: s["at"]), 3),
               interval_s=[round(min(intervals), 4), round(max(intervals), 4)],
               host_cpu_pct=loads, host_windows=profiles,
               peak_pending=max(sum(bisect_right(seq, s["received_at"]) for seq in c["producer_s"])
                                - s["seen"] for c in cycles for s in c["samples"]),
               checked=sum(c["checked"] for c in cycles),
               duplicates=sum(c["duplicates"] for c in cycles),
               recovery_s=max(c["recovery_s"] for c in cycles),
               after_mib=round(cycles[-1]["after"]["hub"]["rss"] / 2**20, 2),
               after_threads=cycles[-1]["after"]["hub"]["threads"])
    for group in ("hub", "aux", "engine"):
        items = [s[group] for w in windows for s in w]
        if any(s.get("switches", -1) < 0 for s in items) or any(w[0][group]["switches"] for w in windows):
            raise ValueError("invalid context switch delta")
        row[group] = dict(cpu_s=round(delta(lambda s: s[group]["cpu"]), 4),
                          switches=sum(s["switches"] for s in items),
                          peak_mib=round(max(s["rss"] for s in items) / 2**20, 2),
                          threads=max(s["threads"] for s in items),
                          read_kib=round(delta(lambda s: s[group]["read"]) / 1024, 2),
                          write_kib=round(delta(lambda s: s[group]["write"]) / 1024, 2))
    if cfg["name"] == "burst":
        for c in cycles:
            earliest = 3
            for state in ("ask", "done"):
                batch = c["notifications"][state]
                if (batch["ready"] != size or len(batch["ms"]) != size or batch["at"] < earliest
                        or any(not 0 <= ms < (seconds - batch["at"]) * 1000 for ms in batch["ms"])):
                    raise ValueError("invalid notification window")
                earliest = batch["at"] + max(batch["ms"]) / 1000
        for state in ("ask", "done"):
            delays = [v for c in cycles for v in c["notifications"][state]["ms"]]
            row[state + "_ms"] = [percentile(delays, p) for p in (50, 99)]
    return row


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    args = parser.parse_args()
    for path in sorted(args.folder.glob("*.json")):
        if not path.name.startswith("smoke-"):
            data = json.loads(path.read_text(encoding="utf-8"))
            print(data["config"]["name"], json.dumps(summarize(data)))
