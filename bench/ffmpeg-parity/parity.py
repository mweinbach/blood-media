"""blood-media against FFmpeg: same input, same settings, same machine, checked output. See README.md."""

import argparse
import datetime
import fcntl
import fnmatch
import hashlib
import json
import os
import pathlib
import platform
import random
import select
import shutil
import signal
import statistics
import subprocess
import sys
import time

HERE = pathlib.Path(__file__).resolve().parent
BORDERLINE = 0.05  # a median ratio this close to 1 needs a rerun
BUSY_LIMIT = 0.10  # share of all CPU time used by other processes during a run
SPREAD_LIMIT = 0.10  # median absolute deviation over median
UNSUPPORTED_EXITS = {2, 3}  # blood-media: invalid argument or format, operation not implemented


# Timing. This half runs as a small process of its own, so that a child's peak RSS is not the parent's.


def cpu_ticks():
    f = [int(x) for x in pathlib.Path("/proc/stat").read_text().split("\n", 1)[0].split()[1:9]]
    return sum(f) - f[3] - f[4], sum(f)


def spawn(argv, cwd, stdin, timeout):
    """One process: (exit code or 'timeout', wall s, CPU s, peak RSS MiB). Its output goes to files in cwd."""
    with open(stdin or os.devnull, "rb") as i, open(cwd / "stdout", "ab") as o, open(cwd / "stderr", "ab") as e:
        start = time.perf_counter()
        try:
            p = subprocess.Popen(argv, stdin=i, stdout=o, stderr=e, cwd=cwd, start_new_session=True)
        except OSError as error:
            e.write(str(error).encode())
            return 127, 0.0, 0.0, 0.0
        fd = os.pidfd_open(p.pid)
        done = None
        try:
            done = select.select([fd], [], [], timeout)[0]
        finally:
            os.close(fd)
            # Also on the way out of an interrupted run: nothing may keep running behind it.
            if not done:
                os.killpg(p.pid, signal.SIGKILL)
        _, status, use = os.wait4(p.pid, 0)
        wall = time.perf_counter() - start
        p.returncode = os.waitstatus_to_exitcode(status)
    return p.returncode if done else "timeout", wall, use.ru_utime + use.ru_stime, use.ru_maxrss / 1024


def run_side(steps, cwd, stdin, timeout):
    """All processes of one side in order. Reports the total wall and CPU time and the highest peak RSS."""
    shutil.rmtree(cwd, ignore_errors=True)
    cwd.mkdir(parents=True)
    busy, total = cpu_ticks()
    start = time.perf_counter()
    cpu = rss = 0.0
    code = 0
    for argv in steps:
        code, _, c, r = spawn(argv, cwd, stdin, max(0.1, timeout - (time.perf_counter() - start)))
        cpu, rss = cpu + c, max(rss, r)
        if code != 0:
            break
    wall = time.perf_counter() - start
    busy2, total2 = cpu_ticks()
    other = max(0.0, (busy2 - busy) / os.sysconf("SC_CLK_TCK") - cpu) / max((total2 - total) / os.sysconf("SC_CLK_TCK"), 1e-3)
    return {"exit": code, "wall": wall, "cpu": cpu, "rss_mib": round(rss, 1), "other_cpu": round(min(other, 1.0), 3)}


def measure(job):
    """Warms every variant once, then times them interleaved with the order reversed each round."""
    if job["cpus"]:
        os.sched_setaffinity(0, job["cpus"])
    work = pathlib.Path(job["work"])
    names = list(job["variants"])
    result = {"samples": {n: [] for n in names}, "warmup": {}}

    def once(name):
        v = job["variants"][name]
        return run_side(v["steps"], work / name, v["stdin"], job["timeout"])

    alive = []
    for n in names:
        result["warmup"][n] = once(n)
        if result["warmup"][n]["exit"] == 0:
            alive.append(n)
    if job.get("preflight"):
        return result
    if "bm" in alive and "ff" in alive:
        slowest = sum(result["warmup"][n]["wall"] for n in alive)
        # Short cases get more pairs, because process start-up jitter is a larger part of them.
        rounds = max(job["pairs"], min(job["max_pairs"], int(job["budget"] / max(slowest, 1e-3))))
        for i in range(rounds):
            if stalled() > 0.25:
                result["unsettled"] = True
            for n in alive if i % 2 == 0 else alive[::-1]:
                s = once(n)
                result["samples"][n].append(s)
                if s["exit"] != 0:
                    return result
            if stalled() > 0.25:
                result["unsettled"] = True
    return result


# Verdicts.


def median(samples, key):
    return statistics.median(s[key] for s in samples)


def spread(values):
    mid = statistics.median(values)
    return statistics.median(abs(v - mid) for v in values) / mid if mid else 0.0


def summarize(samples):
    walls = [s["wall"] for s in samples]
    return {"wall_s": round(statistics.median(walls), 5), "min_wall_s": round(min(walls), 5), "cpu_s": round(median(samples, "cpu"), 5),
            "rss_mib": median(samples, "rss_mib"), "spread": round(spread(walls), 4), "other_cpu": round(median(samples, "other_cpu"), 3)}


def judge(timing, check):
    """Status, ratio and flags of a case from its raw timings and its validation result."""
    warm, samples = timing["warmup"], timing["samples"]
    for side, tool in (("ff", "FFmpeg"), ("bm", "blood-media")):
        runs = [warm[side], *samples[side]]
        bad = next((r["exit"] for r in runs if r["exit"] != 0), 0)
        if bad == "timeout":
            return {"status": "timeout" if side == "bm" else "no-comparator", "reason": f"{tool} hit the time limit", "flags": []}
        if bad and side == "ff":
            return {"status": "no-comparator", "reason": f"FFmpeg exited with {bad}", "flags": []}
        if bad:
            kind = "unsupported" if bad in UNSUPPORTED_EXITS else "failed"
            return {"status": kind, "reason": f"blood-media exited with {bad}", "flags": []}
    if not check["ok"]:
        return {"status": "incomparable", "reason": check["reason"], "flags": []}
    bm, ff = summarize(samples["bm"]), summarize(samples["ff"])
    pairs = [b["wall"] / f["wall"] for b, f in zip(samples["bm"], samples["ff"], strict=True)]
    ratio = statistics.median(s["wall"] for s in samples["bm"]) / statistics.median(s["wall"] for s in samples["ff"])
    flags = []
    peak = max(s["other_cpu"] for runs in samples.values() for s in runs)
    if timing.get("unsettled") or peak > BUSY_LIMIT or max(bm["spread"], ff["spread"]) > SPREAD_LIMIT:
        flags.append("noisy")
    against = sum((p <= 1) != (ratio <= 1) for p in pairs)
    if abs(ratio - 1) <= BORDERLINE or against > len(pairs) // 5:
        flags.append("borderline")
    out = {"ratio": round(ratio, 4), "ratio_range": [round(min(pairs), 3), round(max(pairs), 3)], "pairs": len(pairs),
           "cpu_ratio": round(bm["cpu_s"] / max(ff["cpu_s"], 1e-6), 3), "bm": bm, "ff": ff, "flags": flags}
    if len(pairs) < 5:
        flags.append("smoke")
    return {"status": "pass" if ratio <= 1 else "slow", "reason": "", **out}


# Running.


def tool_id(path, args=("-version",)):
    p = subprocess.run([path, *args], capture_output=True, check=False, text=True, timeout=30)
    with open(path, "rb") as f:
        digest = hashlib.file_digest(f, "sha256").hexdigest()
    return {"path": str(path), "sha256": digest, "bytes": os.path.getsize(path), "version": "\n".join(p.stdout.splitlines()[:3]) or "unknown"}


def machine():
    info = pathlib.Path("/proc/cpuinfo").read_text()
    model = next((x.split(":", 1)[1].strip() for x in info.splitlines() if x.startswith("model name")), platform.machine())
    memory = int(pathlib.Path("/proc/meminfo").read_text().split()[1]) // 1024
    return {"cpu": model, "logical_cpus": os.cpu_count(), "memory_mib": memory, "kernel": platform.release(), "python": platform.python_version()}


def other_load(seconds=1.0):
    a = cpu_ticks()
    time.sleep(seconds)
    b = cpu_ticks()
    return (b[0] - a[0]) / max(1, b[1] - a[1])


def stalled():
    """Share of the last ten seconds in which something waited for memory or disk: swapping ruins a timing more than CPU load."""
    worst = 0.0
    for kind in ("memory", "io"):
        path = pathlib.Path("/proc/pressure") / kind
        if path.exists():
            worst = max(worst, float(path.read_text().split("avg10=", 1)[1].split()[0]) / 100)
    return worst


def wait_until_quiet(limit, deadline):
    """Waits for the rest of the machine to go idle. Returns the last load seen and whether it was low enough."""
    while True:
        load = other_load()
        quiet = load <= limit and stalled() <= 0.25
        if quiet or time.monotonic() >= deadline:
            return round(load, 3), quiet
        time.sleep(2 + 3 * random.random())


def bounded(cmd, memory):
    """Runs a case in a systemd user scope, where there is one: an optional memory cap."""
    if memory and shutil.which("systemd-run"):
        prefix = ["systemd-run", "--user", "--scope", "-q", "-p", f"MemoryMax={memory}", "-p", "MemorySwapMax=0"]
        if subprocess.run([*prefix, "true"], capture_output=True, check=False).returncode == 0:
            return [*prefix, *cmd]
    return cmd


def fill(steps, names, tool):
    """Argument lists ready to run. A step that already names ffmpeg or ffprobe keeps it."""
    steps = steps if isinstance(steps[0], list) else [steps]
    done = []
    for step in steps:
        head = [] if step[0] in ("ffmpeg", "ffprobe") else [tool]
        args = list(step)
        for k, v in names.items():
            args = [a.replace("{" + k + "}", str(v)) for a in args]
        done.append([*head, *args])
    return done


class Bench:
    def __init__(self, a):
        # Imported here so that the timing process stays small.
        import cases
        import checks
        import inputs
        self.a, self.cases, self.checks = a, cases, checks
        self.scratch = pathlib.Path(a.scratch).resolve()
        self.work = self.scratch / "work" / str(os.getpid())
        self.tools = {k: str(pathlib.Path(shutil.which(v) or sys.exit(f"{v}: not found")).absolute())
                      for k, v in (("bm", a.blood_media), ("ffmpeg", a.ffmpeg), ("ffprobe", a.ffprobe))}
        self.inputs = inputs.Inputs(self.scratch / "inputs", self.tools["ffmpeg"], inputs.sha256(self.tools["ffmpeg"]))

    def variants(self, case):
        """name -> steps and stdin for every timed command, with inputs generated and output paths filled in."""
        used = json.dumps([case.bm, case.ff, case.jobs])
        names = {n: self.inputs.path(n) for n in self.inputs.names() if "{" + n + "}" in used}
        self.sources = {n: str(p) for n, p in names.items()}
        stdin = str(self.inputs.path(case.stdin)) if case.stdin else None
        commands = {"bm": (case.bm, "bm"), "ff": (case.ff, case.ff_tool)}
        out = {}
        for name, (steps, tool) in commands.items():
            cwd = self.work / name
            target = cwd / case.out if case.out else ""
            fields = {**names, "out": target, "dir": cwd, "jobs": self.work / "jobs.json", "q": self.quality}
            filled = fill(steps, fields, self.tools[tool])
            for step in filled:
                step[0] = self.tools.get(step[0], step[0])
            out[name] = {"steps": filled, "stdin": stdin}
            if case.jobs and name == "bm":
                self.work.mkdir(parents=True, exist_ok=True)
                jobs = [{k: fill([[str(v)]], fields, "")[0][1] if isinstance(v, str) else v for k, v in j.items()} for j in case.jobs]
                (self.work / "jobs.json").write_text(json.dumps(jobs))
        return out

    def match_quality(self, case):
        """Finds the blood-media setting that measures as good as FFmpeg's output, for encoders with unlike scales."""
        self.quality = 90
        if "{q}" not in json.dumps(case.bm):
            return
        both = self.variants(case)

        def measured(side, q=0):
            self.quality = q
            v = self.variants(case)[side] if side == "bm" else both["ff"]
            if run_side(v["steps"], self.work / side, v["stdin"], self.a.timeout)["exit"] != 0:
                raise self.checks.Mismatch(f"{side} failed")
            return case.check.quality(self.context(case), side)

        try:
            self.quality = self.checks.lowest_equal(lambda q: measured("bm", q), measured("ff")) or 90
        except self.checks.Mismatch:
            self.quality = 90  # the timed run will report the failure itself

    def context(self, case):
        return self.checks.Ctx(self.tools["ffmpeg"], self.tools["ffprobe"], self.work / "bm", self.work / "ff", case.out, _Refs(self.inputs),
                               self.work / "check", self.scratch / "references")

    def validate(self, case):
        """Validate real files made with the same arguments used for timing."""
        ctx = self.context(case)
        try:
            return {"ok": True, "reason": "", "metrics": case.check(ctx)}
        except self.checks.Mismatch as e:
            return {"ok": False, "reason": str(e), "metrics": e.metrics}
        except (OSError, subprocess.SubprocessError, ValueError, LookupError, TypeError, ArithmeticError) as e:
            return {"ok": False, "reason": f"validator error: {type(e).__name__}: {e}"[:500], "metrics": {}}

    def execute(self, job):
        path = self.work / "job.json"
        path.write_text(json.dumps(job))
        cmd = bounded([sys.executable, "-I", "-S", str(HERE / "parity.py"), "_measure", str(path)], self.a.memory)
        proc = subprocess.run(cmd, capture_output=True, check=False, text=True)
        if proc.returncode:
            raise RuntimeError(f"measurement process exited with {proc.returncode}: {proc.stderr[-300:]}")
        return json.loads(proc.stdout)

    def run_case(self, case):
        # Generation and validation can otherwise contend with another runner's timing.
        with open(self.a.lock, "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.inputs.reload()
            deadline = time.monotonic() + self.a.quiet_wait
            if not self.a.even_if_busy:
                load, quiet = wait_until_quiet(self.a.max_load, deadline)
                if not quiet:
                    raise Busy(f"{load:.0%} CPU busy, {stalled():.0%} stalled on memory or disk")
            return self.run_locked(case, deadline)

    def run_locked(self, case, deadline):
        shutil.rmtree(self.work, ignore_errors=True)
        self.work.mkdir(parents=True)
        self.match_quality(case)
        variants = self.variants(case)
        job = {"work": str(self.work), "variants": variants, "cpus": self.a.cpu_list, "timeout": self.a.timeout,
               "pairs": self.a.pairs, "max_pairs": self.a.max_pairs, "budget": self.a.budget}
        record = {"id": case.id, "group": case.group, "covers": case.covers, "at": now(),
                  "commands": {k: v["steps"] for k, v in variants.items()}, "stdin": variants["bm"]["stdin"],
                  "inputs": {n: self.inputs.manifest[n]["sha256"] for n in {*self.sources, *([case.stdin] if case.stdin else [])}}}
        if case.jobs:
            record["jobs"] = json.loads((self.work / "jobs.json").read_text())

        def checked(timing):
            runs = [*timing["warmup"].values(), *timing["samples"]["bm"], *timing["samples"]["ff"]]
            if any(r["exit"] != 0 for r in runs):
                record["stderr"] = {s: (self.work / s / "stderr").read_text(errors="replace")[-400:] for s in variants}
                return {"ok": False, "reason": "execution failed", "metrics": {}}
            return self.validate(case)

        trial = self.execute({**job, "preflight": True})
        check = checked(trial)
        if not check["ok"]:
            return {**record, **judge(trial, check), "check": check, "raw": trial}

        load, quiet = wait_until_quiet(self.a.max_load, deadline)
        if not quiet and not self.a.even_if_busy:
            raise Busy(f"{load:.0%} CPU busy, {stalled():.0%} stalled on memory or disk")
        record.update(load_before=load, stalled_before=stalled())
        timing = self.execute(job)
        check = checked(timing)
        record.update(judge(timing, check))
        if "ratio" in record and (not quiet or record["stalled_before"] > 0.25) and "noisy" not in record["flags"]:
            record["flags"].append("noisy")
        return {**record, "check": check, "raw": timing}


class Busy(Exception):
    """The machine did not go quiet in time."""


class _Refs(dict):
    """Input paths by name, generated on first use by a validator."""

    def __init__(self, inputs):
        self.inputs = inputs

    def __missing__(self, name):
        return self.inputs.path(name)


def now():
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def choose(cases, patterns, slow):
    named = [p for p in patterns if not any(ch in p for ch in "*?[")]
    picked = [x for x in cases if not patterns or any(fnmatch.fnmatch(x.id, p) or x.group == p for p in patterns)]
    missing = [p for p in patterns if not any(fnmatch.fnmatch(x.id, p) or x.group == p for x in cases)]
    if missing:
        sys.exit(f"no case matches: {', '.join(missing)}")
    return [x for x in picked if slow or not x.slow or x.id in named]


def load_results(directory):
    return {p.stem: json.loads(p.read_text()) for p in sorted((directory / "cases").glob("*.json"))}


def quieter(new, old):
    """Whether a rerun is better evidence than what is on file: fewer noise flags, then less interference."""
    def key(r):
        return ("noisy" in r["flags"], max(r["bm"]["other_cpu"], r["ff"]["other_cpu"])) if "bm" in r else (True, 1.0)
    if "bm" not in new or "bm" not in old:
        return True
    if "smoke" in new["flags"] and "smoke" not in old["flags"]:
        return False
    return key(new) <= key(old)


def cmd_run(a):
    bench = Bench(a)
    out = pathlib.Path(a.results).resolve()
    (out / "cases").mkdir(parents=True, exist_ok=True)
    source = {f: hashlib.sha256((HERE / f).read_bytes()).hexdigest() for f in ("parity.py", "cases.py", "checks.py", "inputs.py")}
    meta = {"harness": source, "started": now(), "command": [sys.executable, *sys.argv], "tools": {k: tool_id(v, ("version",) if k == "bm" else ("-version",)) for k, v in bench.tools.items()},
            "machine": machine(), "cpus": a.cpu_list or sorted(os.sched_getaffinity(0)), "blood_threads_env": os.environ.get("BLOOD_THREADS"),
            "limits": {"timeout_s": a.timeout, "memory": a.memory}, "label": a.label}
    path = out / "meta.json"
    if path.exists():
        old = json.loads(path.read_text())
        if any(old.get(k) != meta[k] for k in ("harness", "cpus", "blood_threads_env", "machine")):
            sys.exit("Runner or machine configuration changed. Use another --results directory.")
        if any(old["tools"][k]["sha256"] != meta["tools"][k]["sha256"] for k in meta["tools"]):
            sys.exit(f"{out} holds results for other binaries. Use another --results directory.")
        meta = {**old, "reruns": [*old.get("reruns", []), {"at": now(), "command": meta["command"]}]}
    path.write_text(json.dumps(meta, indent=1))
    done = load_results(out)
    picked = choose(bench.cases.CASES, a.case, a.slow)
    if a.flagged:
        picked = [x for x in picked if x.id in done and done[x.id].get("flags")]
    elif a.resume:
        picked = [x for x in picked if x.id not in done]
    try:
        for i, case in enumerate(picked, 1):
            started = time.monotonic()
            try:
                r = bench.run_case(case)
            except Busy as e:
                print(f"[{i}/{len(picked)}] stopped at {case.id}: {e}. Run again with --resume when the machine is quieter.", flush=True)
                break
            except (RuntimeError, subprocess.SubprocessError, OSError) as e:
                r = {"id": case.id, "group": case.group, "covers": case.covers, "status": "failed", "reason": f"harness: {e}"[:600], "flags": [], "at": now()}
            keep = case.id not in done or not a.flagged or quieter(r, done[case.id])
            if keep:
                (out / "cases" / f"{case.id}.json").write_text(json.dumps(r, indent=1))
            print(f"[{i}/{len(picked)}] {line(r)}{'' if keep else '  (kept the quieter earlier result)'}  {time.monotonic() - started:.0f}s", flush=True)
    finally:
        shutil.rmtree(bench.work, ignore_errors=True)
        report(out, bench)
    print(f"\n{out / 'summary.md'}")


# Reporting.


def line(r):
    ratio = f"{r['ratio']:6.2f}x" if "ratio" in r else "      -"
    flags = f" [{','.join(r['flags'])}]" if r["flags"] else ""
    return f"{r['id']:32} {r['status']:13} {ratio}{flags} {r['reason'][:110]}"


def cell(value, digits=3):
    return "-" if value is None else f"{value:.{digits}f}"


def key_metric(r):
    m = r.get("check", {}).get("metrics", {})
    found = []
    if "size_ratio" in m:
        found.append(f"size {m['size_ratio']}x")
    if "bm_psnr" in m:
        found.append(f"PSNR {m['bm_psnr']:.2f} / {m['ff_psnr']:.2f}")
    if "bm_snr" in m:
        found.append(f"SNR {min(m['bm_snr'])} / {min(m['ff_snr'])}")
    if "snr_between" in m:
        found.append(f"SNR to FF {min(m['snr_between'])}")
    if "psnr_between" in m:
        found.append(f"PSNR to FF {m['psnr_between']:.1f}")
    elif m.get("identical_frames") and m["identical_frames"] == m.get("ff_frames"):
        found.append("bit-exact")
    return ", ".join(found)


def table(rows):
    head = "| Case | BM/FF wall | pair range | BM s | FF s | CPU ratio | RSS MiB BM / FF | Output | Flags |"
    out = [head, "|" + "---|" * (head.count("|") - 1)]
    for r in rows:
        out.append(f"| {r['id']} | **{r['ratio']:.2f}** | {r['ratio_range'][0]:.2f}–{r['ratio_range'][1]:.2f} | {cell(r['bm']['wall_s'])} | {cell(r['ff']['wall_s'])} "
                   f"| {r['cpu_ratio']:.2f} | {r['bm']['rss_mib']:.0f} / {r['ff']['rss_mib']:.0f} | {key_metric(r)} | {', '.join(r['flags'])} |")
    return out


def report(out, bench=None):
    meta, results = json.loads((out / "meta.json").read_text()), load_results(out)
    rank = sorted(results.values(), key=lambda r: -r.get("ratio", 0))
    by = {s: [r for r in rank if r["status"] == s] for s in ("slow", "pass", "incomparable", "unsupported", "failed", "timeout", "no-comparator")}
    clean = [r for r in by["pass"] if not r["flags"]]
    slower = [r for r in by["slow"] if not r["flags"]]
    rerun = [r for r in rank if r.get("ratio") is not None and r["flags"]]
    text = [f"# blood-media against FFmpeg{': ' + meta['label'] if meta['label'] else ''}", "",
            f"{len(results)} cases: {len(clean)} pass, {len(slower)} slower, {len(rerun)} provisional, "
            + ", ".join(f"{len(by[s])} {s}" for s in ("incomparable", "unsupported", "failed", "timeout", "no-comparator")) + ".", "",
            "Ratios are median elapsed time, blood-media over default threaded FFmpeg; above 1 is slower. Each row stands alone: there is no average.", "",
            f"- blood-media: `{meta['tools']['bm']['version'].splitlines()[0]}`, sha256 `{meta['tools']['bm']['sha256'][:16]}`",
            f"- FFmpeg: `{meta['tools']['ffmpeg']['version'].splitlines()[0][:60]}`, sha256 `{meta['tools']['ffmpeg']['sha256'][:16]}`",
            f"- Machine: {meta['machine']['cpu']}, {len(meta['cpus'])} CPUs allowed, {meta['started']}", ""]
    for title, rows in (("Slower than FFmpeg, slowest first", slower), ("Provisional measurements", rerun), ("Pass", clean)):
        if rows:
            text += [f"## {title}", "", *table(rows), ""]
    if by["incomparable"]:
        text += ["## Incomparable", "", *(f"- `{r['id']}`: {r['reason']}" for r in by["incomparable"]), ""]
    for title, key in (("Unsupported by blood-media", "unsupported"), ("Failed", "failed"), ("Timed out", "timeout"), ("No comparator", "no-comparator")):
        if by[key]:
            text += [f"## {title}", ""]
            text += [f"- `{r['id']}`: {r['reason']} {' '.join(r.get('stderr', {}).get('bm' if key != 'no-comparator' else 'ff', '').split())[-200:]}" for r in by[key]] + [""]
    if bench:
        skipped = [x for x in bench.cases.CASES if x.id not in results]
        if skipped:
            text += ["## Cases not run", "", *(f"- `{x.id}`{': ' + x.slow if x.slow else ''}" for x in skipped), ""]
    (out / "summary.md").write_text("\n".join(text))
    (out / "results.json").write_text(json.dumps({"meta": meta, "cases": rank}, indent=1))


def cmd_list(a):
    import cases
    for x in choose(cases.CASES, a.case, True):
        print(f"{x.id:32} {x.group:13} {' '.join(x.covers)}{'  (slow: ' + x.slow + ')' if x.slow else ''}")


def cpu_list(text):
    cpus = set()
    for part in text.split(","):
        lo, _, hi = part.partition("-")
        cpus |= set(range(int(lo), int(hi or lo) + 1))
    return sorted(cpus)


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)
    tools = argparse.ArgumentParser(add_help=False)
    tools.add_argument("--blood-media", default="build/blood-media")
    tools.add_argument("--ffmpeg", default="ffmpeg")
    tools.add_argument("--ffprobe", default="ffprobe")
    tools.add_argument("--scratch", required=True, help="reusable directory for generated inputs and temporary output")
    tools.add_argument("--results", required=True, help="directory for one pair of binaries: raw JSON per case and the summary")
    r = sub.add_parser("run", parents=[tools], help="time and check cases")
    r.add_argument("case", nargs="*", help="case ids, globs or group names (default: all)")
    r.add_argument("--pairs", type=int, default=5, help="fewest timed pairs (default 5)")
    r.add_argument("--max-pairs", type=int, default=15)
    r.add_argument("--budget", type=float, default=6.0, help="seconds to spend on extra pairs of a short case")
    r.add_argument("--timeout", type=float, default=60.0, help="seconds for one side of one run")
    r.add_argument("--memory", default="4G", help="memory limit for a case (systemd scope); empty for none")
    r.add_argument("--cpus", dest="cpu_list", type=cpu_list, default=None, help="CPUs both tools may use, such as 0-3")
    r.add_argument("--lock", default=None, help="file to flock while timing (default: SCRATCH/bench.lock)")
    r.add_argument("--max-load", type=float, default=0.10, help="share of busy CPU to wait out before a case")
    r.add_argument("--quiet-wait", type=float, default=600.0, help="longest wait for a quiet machine before a case, in seconds")
    r.add_argument("--even-if-busy", action="store_true", help="time anyway when the wait runs out; results are flagged noisy")
    r.add_argument("--slow", action="store_true", help="include cases marked slow")
    r.add_argument("--resume", action="store_true", help="skip cases that already have a result")
    r.add_argument("--flagged", action="store_true", help="only rerun noisy or borderline cases, keeping the quieter result")
    r.add_argument("--label", default="", help="heading for the report, such as a commit")
    summary = sub.add_parser("report", help="rebuild the summary from the results on disk")
    summary.add_argument("--results", required=True)
    ls = sub.add_parser("list", help="list cases")
    ls.add_argument("case", nargs="*")
    return p


def main():
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    if sys.argv[1:2] == ["_measure"]:
        print(json.dumps(measure(json.loads(pathlib.Path(sys.argv[2]).read_text()))))
        return
    sys.dont_write_bytecode = True
    a = parser().parse_args()
    if a.command == "list":
        cmd_list(a)
    elif a.command == "report":
        report(pathlib.Path(a.results).resolve())
    else:
        if a.pairs < 1 or a.max_pairs < a.pairs:
            sys.exit("--pairs must be at least 1 and no more than --max-pairs")
        pathlib.Path(a.scratch).mkdir(parents=True, exist_ok=True)
        a.lock = a.lock or str(pathlib.Path(a.scratch) / "bench.lock")
        cmd_run(a)


if __name__ == "__main__":
    main()
