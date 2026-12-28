"""Offline checks of bench_report.py: python -I -B tools/bench_test.py. Starts no Hub."""
import contextlib
import copy
import io
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bench_report as report
from bench_fixture import CLIENT, CORE_SHA256, NAMES, plan
from bench_report import HostNoise, compare, match, summarize, thread_delta
from bench_rust import STEPS


def history(name):
    """A round of the first driver, which recorded less."""
    data = made(name, "old", python="3.12.13")
    for c in data["cycles"]:
        for key in ("steps", "observed", "socket_dropped_bytes"):
            del c[key]
    for key in ("scenario", "packages", "server"):
        del data[key]
    return data


def group(n, at):
    return dict(n=n, cpu=n * at / 100, rss=n << 20, threads=n, read=0, write=0, switches=n if at else 0)


def made(name, side, cpu=30, build="0", python="3.14.7"):
    """A valid full round."""
    cfg, rust = plan(name, False), side == "rust"
    kind = "agent" if name == "burst-agent" else "shell"
    size, child = cfg["sessions"], dict(python=python, flags=[1] * 4)
    times = [cfg["offset"] + i / cfg["hz"] for i in range(cfg["count"])]
    samples = []
    for at in range(0, cfg["seconds"] + 1, 3):
        s = dict(at=at, received_at=at, sockets=size, cpu_pct=cpu, seen=size * sum(t <= at for t in times),
                 job_cpu=at, live_bytes=7, sessions=size, active=size,
                 hub=group(1, at), aux=group(size + 1, at), engine=group(size, at))
        if rust and kind == "shell" and size:
            s["wrapper"] = group(size, at)
        if not rust:
            s |= dict(core=dict(alive=size, bytes_total=7), drops=0, version="1.3.7", extension="1.3.7")
        samples.append(s)
    idle = dict(hub=group(1, 0), aux=group(1, 0), engine=group(0, 0))
    c = dict(before=idle, after=idle, samples=samples, producer_s=[times] * size, checked=size * cfg["count"],
             duplicates=0, recovery_s=2, retired={}, notifications={}, socket_dropped_bytes=None if rust else 0,
             steps=dict.fromkeys(STEPS[kind], size),
             observed=[{k: cfg[k] for k in ("screen", "history", "sha256")} | child] if size else [])
    if name in ("burst", "burst-agent"):
        c["notifications"] = {state: dict(at=at, ready=size, ms=[90.] * size, commit_ms=[60.] * size)
                              for state, at in (("ask", 4), ("done", 6))}
    who = (dict(runtime="rust", engine=kind, build="release", hub_sha256=build * 64) if rust
           else dict(core_sha256=CORE_SHA256, server=dict(child, off_lock=[])))
    return dict(scenario=name, config=cfg, cycles=[copy.deepcopy(c) for _ in range(cfg["cycles"])], python=python, packages=CLIENT, **who,
                host_mode="paired", max_host_cpu=50, cpu_pct=cpu, end_cpu_pct=cpu, leftovers=0)


class Report(unittest.TestCase):
    def test_valid_rounds(self):
        for side, names in NAMES.items():
            for name in names:
                summarize(made(name, side))
                summarize(made(name, side, python="3.12.13"))
        old, agent = summarize(history("burst")), summarize(made("burst-agent", "rust"))
        self.assertEqual(old["ask_ms"], [90, 90])
        # Latencies of a different scope never share a name.
        self.assertEqual((agent["native_ask_ms"], agent["detect_ask_ms"], agent["deliver_ask_ms"]),
                         ([90, 90], [60, 60], [30, 30]))
        self.assertFalse(old.keys() & {k for k in agent if k.endswith("_ms")})
        self.assertIsNone(agent["socket_dropped_bytes"])
        self.assertEqual(compare(old, summarize(made("burst-output", "rust")))["hub.cpu_s"], [0.6, 0.6, 1.0])

    def test_bad_rounds(self):
        last = dict(cycles=lambda r: r["cycles"][-1], sample=lambda r: r["cycles"][-1]["samples"][-1])
        for name, kind, where, change in (
                ("burst-agent", "rust", "cycles", dict(checked=1)), ("burst-agent", "rust", "cycles", dict(steps={"started": 80})),
                ("burst-agent", "rust", "cycles", dict(notifications={"ask": {}, "done": {}})),
                ("burst-agent", "rust", "sample", dict(wrapper=group(80, 30))),
                ("burst-output", "rust", "sample", dict(wrapper=group(79, 30))),
                ("silent", "rust", "sample", dict(live_bytes=8)), ("silent", "rust", "sample", dict(sockets=79)),
                ("silent", "rust", "sample", dict(engine=group(79, 30))),
                ("silent", "rust", "sample", dict(at=31)),
                ("silent", "rust", "cycles", dict(after=dict(hub=group(1, 0), aux=group(2, 0), engine=group(0, 0)))),
                ("silent", "rust", "cycles", dict(socket_dropped_bytes=1)),
                ("silent", "rust", "cycles", dict(observed=[])), ("burst-output", "old", "cycles", dict(notifications={"ask": {}})),
                ("silent", "old", "sample", dict(drops=1)), ("silent", "old", "sample", dict(core=dict(alive=79)))):
            with self.subTest(name=name, kind=kind, change=str(change)[:60]):
                result = made(name, kind)
                last[where](result).update(change)
                with self.assertRaises((ValueError, KeyError)):
                    summarize(result)
        for change in (dict(leftovers=1), dict(python="3.15.2"), dict(config=plan("burst", False)),
                       dict(python="3.12.13"), dict(python="3.14.6"), dict(packages=CLIENT | dict(psutil="7.2.1")),
                       dict(build="debug"), dict(scenario="burst")):
            with self.assertRaises(ValueError):
                summarize(made("silent", "rust") | change)
        child = dict(python="3.14.7", flags=[1] * 4)
        for server in (child | dict(off_lock=["click"]), child | dict(off_lock=[], python="3.12.13"),
                       child | dict(off_lock=[], flags=[1, 1, 0, 1])):
            with self.assertRaises(ValueError):
                summarize(made("silent", "old") | dict(server=server))
        with self.assertRaises(ValueError):
            summarize(history("silent") | dict(python="3.14.7"))
        with self.assertRaises(HostNoise):
            summarize(made("silent", "rust", cpu=56) | dict(cpu_pct=30))

    def read(self, *rounds, build="", kind=""):
        """load() of files that exist in memory only."""
        files = []
        for i, data in enumerate(rounds):
            path = mock.Mock(read_text=mock.Mock(return_value=json.dumps(data)))
            path.name = f"{kind}{i}.json"
            files.append(path)
        with contextlib.redirect_stdout(io.StringIO()):
            return report.load(mock.Mock(rglob=lambda _: files), build)

    def test_builds_and_scenarios_stay_apart(self):
        old = self.read(made("silent", "old"), made("burst", "old"), made("stream", "old"))
        new = self.read(*(made(name, "rust", build=b) for b in "ab" for name in ("silent", "burst-agent")))
        self.assertEqual(len(new), 4)
        states = {(b[:1], name): (state, len(pairs)) for (b, name, _), state, _, _, pairs in report.pair(old, new)}
        self.assertEqual(states, {
            ("a", "silent"): ("same work", 1), ("b", "silent"): ("same work", 1),
            ("a", "burst-agent"): ("no baseline of this work", 0), ("b", "burst-agent"): ("no baseline of this work", 0),
            ("c", "burst"): ("baseline only", 0), ("c", "stream"): ("baseline only", 0)})
        # An earlier hub.exe can be the baseline, but only one of them.
        with self.assertRaises(ValueError):
            report.pair(new, new)
        one = self.read(made("burst-agent", "rust", build="a"), made("burst-agent", "rust", build="b"), build="a")
        (*_, pairs), = report.pair(one, one)
        self.assertEqual(len(pairs), 1)
        strict = made("silent", "rust", cpu=20) | dict(host_mode="strict", max_host_cpu=25)
        (_, state, *_, pairs), *_ = report.pair(old, self.read(strict))
        self.assertEqual((state, pairs), ("other conditions", ()))

    def test_pythons_stay_apart(self):
        """The first rounds lie in the same folder as the new ones and pair with nothing."""
        rounds = [history("silent"), made("silent", "old", python="3.12.13"), made("silent", "old")]
        old, new = self.read(*rounds), self.read(made("silent", "rust"))
        self.assertEqual([k[2][0] for k in old], ["3.12.13 history", "3.12.13", "3.14.7"])
        states = [(key[2][0], state, len(pairs)) for key, state, _, _, pairs in report.pair(old, new)]
        self.assertEqual(states, [("3.14.7", "same work", 1), ("3.12.13 history", "baseline only", 0),
                                  ("3.12.13", "baseline only", 0)])
        (_, state, *_), *_ = report.pair(self.read(*rounds[:2]), new)
        self.assertEqual(state, "other conditions")

    def test_nothing_is_dropped_silently(self):
        noisy = made("silent", "rust", cpu=56) | dict(reason="host CPU")
        group, = self.read(made("silent", "rust"), noisy, dict(noisy, cycles=[])).values()
        self.assertEqual((len(group["rows"]), group["rejected"]), (1, ["host CPU"] * 2))
        group, = self.read(noisy, kind="failed-").values()
        self.assertEqual((group["rows"], group["failed"]), ([], ["host CPU"]))
        with self.assertRaises(ValueError):
            self.read(made("silent", "rust", cpu=56))
        diagnosis = made("silent", "rust") | dict(diagnose=True)
        for c in diagnosis["cycles"]:
            c["threads"] = {}
        self.assertEqual(self.read(diagnosis), {})
        out = io.StringIO()
        groups = self.read(made("silent", "rust"), made("burst-agent", "rust"), noisy)
        old = self.read(made("silent", "old"))
        with contextlib.redirect_stdout(out):
            report.tables(groups.items(), report.pair(old, groups))
        self.assertIn("| 1/1/0 |", out.getvalue())
        self.assertIn("| silent | 000000000000 | 3.14.7 | same work | 1 | Hub CPU s | 0（0） | 1（1） |", out.getvalue())

    def test_thread_delta(self):
        first = {1: ("ws", 1.0, 10), 2: ("ws", 1.0, 10), 3: ("core-read", 0.0, 5)}
        last = {1: ("ws", 1.5, 30), 3: ("core-read", 0.0, 5), 4: ("ws", 0.25, 7)}
        self.assertEqual(thread_delta(first, last), dict(ended=1, kinds={
            "ws": dict(n=2, cpu_s=.75, switches=27), "core-read": dict(n=1, cpu_s=0, switches=0)}))

    def test_match(self):
        def row(*medians, p90=50):
            return dict(host_windows=[dict(median=m, p90=p90, iqr=1) for m in medians])
        # The most pairs win over the closest one, and 34 and 36 lie in different strata.
        self.assertEqual(match([row(20), row(24)], [row(23), row(28)]), ((0, 0), (1, 1)))
        self.assertEqual(match([row(34)], [row(36)]), ())
        self.assertEqual(match([row(20)], [row(20), row(20)]), ((0, 0),))
        self.assertEqual(match([row(20)], [row(20, p90=61)]), ())
        self.assertEqual(match([row(20, 40)], [row(20, 46)]), ())


if __name__ == "__main__":
    unittest.main()
