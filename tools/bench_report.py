"""Reduce bench_terminal JSON to numeric per-round rows. Never echo paths or session data.

Rounds are grouped by the SHA-256 of the build, the scenario and the conditions. With --old they
are matched one to one with a baseline of the same work, by the host load rules of
docs/rust-baseline.md. A round without a partner is listed and says nothing about a difference.
"""
import argparse
import json
import sys
from bisect import bisect_right
from functools import cache
from pathlib import Path
from statistics import median, quantiles

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bench_fixture import CLIENT, CORE_SHA256, MAX_HOST_CPU, NAMES, PYTHONS, plan
from bench_rust import STEPS
from load_terminal_core import percentile

GROUPS = ("hub", "aux", "engine", "wrapper")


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
    rust = result.get("runtime") == "rust"
    scenario = result.get("scenario", cfg["name"])  # The first old rounds have no other name.
    if scenario not in NAMES["rust" if rust else "old"] or cfg != plan(scenario, smoke):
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
    agent = scenario == "burst-agent"
    recorded = "packages" in result  # The first old rounds were checked by their driver only.
    child = dict(python=result["python"], flags=[1] * 4)
    if (result["python"] not in PYTHONS or recorded and result["packages"] != CLIENT
            or not recorded and (rust or result["python"] != "3.12.13")):
        raise ValueError("unregistered runtime")
    if recorded and not rust:
        server = dict(result["server"])
        # The packages of 3.12.13 differed from the release in places. 3.14.7 is the release's own set.
        if server.pop("off_lock") and result["python"] != "3.12.13" or server != child:
            raise ValueError("unregistered old Hub runtime")
    if rust:
        if (len(result["hub_sha256"]) != 64 or result["engine"] != ("agent" if agent else "shell")
                or not smoke and result["build"] == "debug"):
            raise ValueError("unexpected benchmark runtime")
    elif (result["core_sha256"] != CORE_SHA256
            or any(s["version"] != "1.3.7" or s["extension"] != "1.3.7" for w in windows for s in w)):
        raise ValueError("unexpected benchmark runtime")
    for c in cycles:
        if (len(c["producer_s"]) != size or c["checked"] != size * cfg["count"]
                or any(len(row) != cfg["count"] for row in c["producer_s"])
                or c["after"]["engine"]["n"] or c["retired"].get("sessions", 0)):
            raise ValueError("incomplete cycle")
        # The values that the engines read back.
        expected = [{k: cfg[k] for k in ("screen", "history", "sha256")} | child] if size else []
        if recorded and c["observed"] != expected:
            raise ValueError("wrong engine configuration")
        if c.get("socket_dropped_bytes") or bool(c["notifications"]) != (scenario in ("burst", "burst-agent")):
            raise ValueError("lost output or other work")
        samples = c["samples"]
        if any(s["sessions"] != size or s["engine"]["n"] != size or s["hub"]["n"] != 1
               or s.get("active") != size or s.get("sockets") != size
               for s in samples):
            raise ValueError("invalid measurement window")
        if rust:
            carried = 0 if agent else size
            if (c["steps"] != dict.fromkeys(STEPS[result["engine"]], size) or c["after"]["aux"]["n"] > c["before"]["aux"]["n"]
                    or any(s.get("wrapper", {}).get("n", 0) != carried for s in samples)):
                raise ValueError("unexpected steps, wrappers or leftover processes")
        elif any(s["core"].get("alive", 0) != size or s["drops"] or s["core"].get("panics") for s in samples):
            raise ValueError("invalid measurement window")
        if any(abs(at - cfg["offset"] - i / cfg["hz"]) >= .5
               for seq in c["producer_s"] for i, at in enumerate(seq)):
            raise ValueError("producer missed schedule")
        if cfg["name"] == "silent" and len({s["live_bytes"] if rust else s["core"]["bytes_total"] for s in samples}) != 1:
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
    if rust:
        # Null means that this build does not report it, not that nothing was lost.
        row["socket_dropped_bytes"] = max((c["socket_dropped_bytes"] for c in cycles), key=lambda v: v or 0)
    for group in (g for g in GROUPS if g in windows[0][0]):
        items = [s[group] for w in windows for s in w]
        if any(s.get("switches", -1) < 0 for s in items) or any(w[0][group]["switches"] for w in windows):
            raise ValueError("invalid context switch delta")
        row[group] = dict(cpu_s=round(delta(lambda s: s[group]["cpu"]), 4),
                          switches=sum(s["switches"] for s in items),
                          peak_mib=round(max(s["rss"] for s in items) / 2**20, 2),
                          threads=max(s["threads"] for s in items),
                          read_kib=round(delta(lambda s: s[group]["read"]) / 1024, 2),
                          write_kib=round(delta(lambda s: s[group]["write"]) / 1024, 2))
    if "job_cpu" in windows[0][0]:
        # What ended between two samples, such as a hook, is only in the total of the Job.
        groups = [g for g in GROUPS if g in row]
        total = delta(lambda s: s["job_cpu"])
        row["job_cpu_s"] = round(total, 4)
        row["ended_cpu_s"] = round(total - sum(row[g]["cpu_s"] for g in groups), 4) + 0.0  # no -0.0
    if cycles[0]["notifications"]:
        for c in cycles:
            earliest = 3
            for state in ("ask", "done"):
                batch = c["notifications"][state]
                if ((not rust and batch["ready"] != size) or len(batch["ms"]) != size or batch["at"] < earliest
                        or (rust and (len(batch["commit_ms"]) != size
                                      or any(not -2 < b <= a + 2 for a, b in zip(batch["ms"], batch["commit_ms"]))))
                        or any(not 0 <= ms < (seconds - batch["at"]) * 1000 for ms in batch["ms"])):
                    raise ValueError("invalid notification window")
                earliest = batch["at"] + max(batch["ms"]) / 1000
        for state in ("ask", "done"):
            delays = [v for c in cycles for v in c["notifications"][state]["ms"]]
            if not rust:
                row[state + "_ms"] = [percentile(delays, p) for p in (50, 99)]
                continue
            # Other names, because the old Hub was told of these events and had nothing to detect.
            commits = [v for c in cycles for v in c["notifications"][state]["commit_ms"]]
            for name, values in (("native", delays), ("detect", commits),
                                 ("deliver", [a - b for a, b in zip(delays, commits)])):
                row[f"{name}_{state}_ms"] = [percentile(values, p) for p in (50, 99)]
    return row


def match(old, new):
    """(old, new) indexes: most pairs, then the least sum of median differences. No round is used twice."""
    def cost(a, b):
        total = 0
        for x, y in zip(a["host_windows"], b["host_windows"], strict=True):
            strata = [sum(w["median"] >= edge for edge in (35, 45)) for w in (x, y)]
            apart = abs(x["median"] - y["median"])
            if strata[0] != strata[1] or apart > 5 or abs(x["p90"] - y["p90"]) > 10:
                return None
            total += apart
        return total

    @cache
    def best(i, used):
        if i == len(new):
            return 0, 0, ()
        options = [best(i + 1, used)]
        for j, row in enumerate(old):
            if not used >> j & 1 and (c := cost(row, new[i])) is not None:
                n, total, pairs = best(i + 1, used | 1 << j)
                options.append((n - 1, total + c, ((j, i), *pairs)))
        return min(options)
    return best(0, 0)[2]


def thread_delta(first, last):
    """CPU s and switches of the kinds of threads between two views of bench_terminal.thread_kinds()."""
    kinds = {}
    for tid, (kind, cpu, switches) in last.items():
        _, cpu0, switches0 = first.get(tid, (kind, 0, 0))
        row = kinds.setdefault(kind, dict(n=0, cpu_s=0, switches=0))
        row["n"] += 1
        row["cpu_s"] = round(row["cpu_s"] + cpu - cpu0, 4)
        row["switches"] += max(0, switches - switches0)
    return dict(kinds=kinds, ended=len(first.keys() - last.keys()))


def metrics(row):
    """The numbers of a round that may be compared. Latencies have a name of their own per scope."""
    flat = {f"{group}.{key}": value for group in GROUPS if group in row for key, value in row[group].items()}
    for key, value in row.items():
        if key.endswith("_ms"):
            flat |= {f"{key}.p50": value[0], f"{key}.p99": value[1]}
    return flat | {key: row[key] for key in ("job_cpu_s", "ended_cpu_s", "peak_pending", "recovery_s",
                                            "after_mib", "after_threads") if key in row}


def compare(old, new):
    """{metric: [old, new, new / old]} of what both sides measure."""
    old, new = metrics(old), metrics(new)
    return {key: [old[key], new[key], round(new[key] / old[key], 3) if old[key] else None]
            for key in old if key in new}


def load(folder, build=""):
    """{(build, scenario, conditions): group}. Two builds never share a group, nor do two Pythons or host policies."""
    groups = {}
    for path in sorted(folder.rglob("*.json"), key=lambda p: p.name):
        data = json.loads(path.read_text(encoding="utf-8"))
        rust = data.get("runtime") == "rust"
        digest = data["hub_sha256" if rust else "core_sha256"]
        if not digest.startswith(build):
            continue
        scenario = data.get("scenario", data["config"]["name"])
        if data.get("diagnose"):
            print("DIAGNOSIS", digest[:12], scenario, json.dumps([c["threads"] for c in data.get("cycles", [])]))
            continue
        # The first old rounds did not read back their runtime. They stay a group of their own.
        python = data["python"] + ("" if "packages" in data else " history")
        key = digest, scenario, (python, data["host_mode"], data["max_host_cpu"])
        group = groups.setdefault(key, dict(rows=[], rejected=[], failed=[], drivers=set(), build=data.get("build")))
        group["drivers"].add(data.get("driver_sha256", "unrecorded")[:12])
        if "reason" in data:
            group["failed" if path.name.startswith("failed-") else "rejected"].append(data["reason"])
            continue
        try:
            group["rows"].append(summarize(data))
        except (ValueError, KeyError) as exc:
            raise ValueError(f"{path.name} is no valid round: {exc!r}") from exc
    return groups


def pair(old, new):
    """[(key of load(), state, old group, new group, pairs)] for every group of either side."""
    result, used = [], set()
    for key, group in new.items():
        partners = [k for k in old if k[1:] == key[1:]]
        if len(partners) > 1:
            raise ValueError(f"{key[1]}: several baselines, choose one with --old-build")
        used.update(partners)
        before = old[partners[0]] if partners else None
        state = ("same work" if partners else "other conditions" if any(k[1] == key[1] for k in old)
                 else "no baseline of this work")
        result.append((key, state, before, group, match(before["rows"], group["rows"]) if partners else ()))
    return result + [(key, "baseline only", group, None, ()) for key, group in old.items() if key not in used]


TABLE = {"Hub CPU s": "hub.cpu_s", "辅助 CPU s": "aux.cpu_s", "wrapper CPU s": "wrapper.cpu_s",
         "引擎 CPU s": "engine.cpu_s", "Hub 切换": "hub.switches", "Hub MiB": "hub.peak_mib",
         "Hub 线程": "hub.threads", "回收 s": "recovery_s"}


def span(values):
    values = [v for v in values if v is not None]
    return "—" if not values else "–".join(f"{v:.10g}" for v in dict.fromkeys((min(values), max(values))))


def tables(groups, pairings):
    """Markdown without paths or session data, for docs/rust-baseline.md."""
    print("| 场景 | 构建 | Python | 有效/剔除/失败 | 宿主 CPU 中位数 % |", *(f" {name} |" for name in TABLE), sep="")
    print("|---|---|---|---:|" + "---:|" * (len(TABLE) + 1))
    for (build, scenario, conditions), g in groups:
        flat = [metrics(row) for row in g["rows"]]
        cells = [scenario, f"{build[:12]} {g['build'] or ''}".strip(), conditions[0],
                 "/".join(str(len(g[k])) for k in ("rows", "rejected", "failed")),
                 span([w["median"] for row in g["rows"] for w in row["host_windows"]]),
                 *(span([m.get(key) for m in flat]) for key in TABLE.values())]
        print("|", " | ".join(cells), "|")
    print("\n| 场景 | 构建 | Python | 延迟 ms | P50 | P99 |\n|---|---|---|---|---:|---:|")
    for (build, scenario, conditions), g in groups:
        for key in (k for k in (g["rows"] or [{}])[0] if k.endswith("_ms")):
            print("|", " | ".join([scenario, build[:12], conditions[0], key,
                                    *(span([row[key][i] for row in g["rows"]]) for i in (0, 1))]), "|")
    if pairings:
        print("\n| 场景 | 构建 | Python | 状态 | 对数 | 指标 | 配对差中位数（范围） | 新/旧中位数（范围） |\n|---|---|---|---|---:|---|---:|---:|")
    for (build, scenario, conditions), state, old, new, pairs in pairings:
        rows = [compare(old["rows"][j], new["rows"][i]) for j, i in pairs]
        for name, key in TABLE.items() if rows else [("—", None)]:
            values = [row[key] for row in rows if key in row]
            if rows and not values:
                continue
            cells = []
            for numbers in ([b - a for a, b, _ in values], [r for *_, r in values if r is not None]):
                cells.append(f"{median(numbers):.4g}（{span([float(f'{v:.4g}') for v in numbers])}）" if numbers else "—")
            print("|", " | ".join([scenario, build[:12], conditions[0], state, str(len(pairs)), name, *cells]), "|")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--build", default="", help="only the build whose SHA-256 starts so")
    parser.add_argument("--old", type=Path, help="folder of the baseline: the old Hub or an earlier hub.exe")
    parser.add_argument("--old-build", default="", help="like --build, for the baseline")
    parser.add_argument("--markdown", action="store_true", help="tables instead of one JSON line per round")
    args = parser.parse_args()
    new = load(args.folder, args.build)
    old = load(args.old, args.old_build) if args.old else {}
    if not new or args.old and not old:
        raise SystemExit("no rounds of this build")
    pairings = pair(old, new) if old else []
    if args.markdown:
        return tables([*old.items(), *new.items()], pairings)
    for (build, scenario, conditions), g in [*old.items(), *new.items()]:
        print("GROUP", scenario, json.dumps(dict(build=build[:12], conditions=conditions, drivers=sorted(g["drivers"]),
                                                 rejected=g["rejected"], failed=g["failed"])))
        for row in g["rows"]:
            print(scenario, json.dumps(row))
    for (build, scenario, conditions), state, before, after, pairs in pairings:
        used = [{p[side] for p in pairs} for side in (0, 1)]
        free = [[row["host_windows"] for i, row in enumerate(g["rows"] if g else []) if i not in taken]
                for g, taken in zip((before, after), used)]
        print("MATCHED", scenario, json.dumps(dict(build=build[:12], conditions=conditions, state=state, pairs=len(pairs),
                                                   unmatched_old=free[0], unmatched_new=free[1])))
        for j, i in pairs:
            print("PAIR", scenario, build[:12], json.dumps(compare(before["rows"][j], after["rows"][i])))


if __name__ == "__main__":
    main()
