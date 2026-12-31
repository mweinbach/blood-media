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
INVALID_ARG_EXIT = 2  # blood-media: invalid argument or CLI usage
UNSUPPORTED_EXITS = {3}  # blood-media: operation or format not implemented
_BOUNDED_CACHE = {}


# Timing. This half runs as a small process of its own, so that a child's peak RSS is not the parent's.


def cpu_ticks(cpus=None):
    wanted = {f"cpu{c}" for c in cpus} if cpus else None
    sys_b = sys_t = pin_b = pin_t = 0
    for line in pathlib.Path("/proc/stat").read_text().splitlines():
        if not line.startswith("cpu"):
            break
        parts = line.split()
        if parts[0] == "cpu":
            vals = [int(x) for x in parts[1:9]]
            sys_t = sum(vals)
            sys_b = sys_t - vals[3] - vals[4]
            if wanted is None:
                return sys_b, sys_t
        elif wanted is not None and parts[0] in wanted:
            vals = [int(x) for x in parts[1:9]]
            tot = sum(vals)
            pin_t += tot
            pin_b += tot - vals[3] - vals[4]
    return (pin_b, pin_t, sys_b, sys_t) if wanted is not None else (sys_b, sys_t)


def other_cpu_share(busy_ticks, total_ticks, cpu_s, clk_tck=None):
    """Share of CPU time used by other processes, subtracting 1 jiffy of /proc/stat quantization slack."""
    hz = clk_tck or os.sysconf("SC_CLK_TCK")
    total_s = total_ticks / hz
    if total_s <= 0.0:
        return 0.0
    slack = 1.0 / hz
    return min(1.0, max(0.0, busy_ticks / hz - cpu_s - slack) / total_s)


def spawn(argv, cwd, stdin, timeout, env=None):
    """One process: (exit code or 'timeout', wall s, CPU s, peak RSS MiB). Its output goes to files in cwd."""
    proc_env = {**os.environ, **env} if env else None
    with open(stdin or os.devnull, "rb") as i, open(cwd / "stdout", "ab") as o, open(cwd / "stderr", "ab") as e:
        start = time.perf_counter()
        try:
            p = subprocess.Popen(argv, stdin=i, stdout=o, stderr=e, cwd=cwd, env=proc_env, start_new_session=True)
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


def launcher_rss_kib(work):
    """Peak RSS floor (KiB) inherited by a trivial child spawned from this measurement launcher."""
    probe_dir = work / "_rss_probe"
    shutil.rmtree(probe_dir, ignore_errors=True)
    probe_dir.mkdir(parents=True)
    try:
        _, _, _, rss_mib = spawn([shutil.which("true") or "/bin/true"], probe_dir, None, 5.0)
        return round(rss_mib * 1024)
    finally:
        shutil.rmtree(probe_dir, ignore_errors=True)


def run_side(steps, cwd, stdin, timeout, env=None, cpus=None):
    """All processes of one side in order. Reports the total wall and CPU time and the highest peak RSS."""
    shutil.rmtree(cwd, ignore_errors=True)
    cwd.mkdir(parents=True)
    t1 = cpu_ticks(cpus)
    start = time.perf_counter()
    cpu = rss = 0.0
    code = 0
    for argv in steps:
        code, _, c, r = spawn(argv, cwd, stdin, max(0.1, timeout - (time.perf_counter() - start)), env=env)
        cpu, rss = cpu + c, max(rss, r)
        if code != 0:
            break
    wall = time.perf_counter() - start
    t2 = cpu_ticks(cpus)
    hz = os.sysconf("SC_CLK_TCK")
    if cpus:
        other = max(other_cpu_share(t2[0] - t1[0], t2[1] - t1[1], cpu, hz),
                    other_cpu_share(t2[2] - t1[2], t2[3] - t1[3], cpu, hz))
    else:
        other = other_cpu_share(t2[0] - t1[0], t2[1] - t1[1], cpu, hz)
    return {"exit": code, "wall": wall, "cpu": cpu, "rss_mib": round(rss, 1), "other_cpu": round(other, 3)}


def measure(job):
    """Warms every variant once, then times them interleaved with the order reversed each round."""
    cpus = job["cpus"]
    if cpus:
        os.sched_setaffinity(0, cpus)
    work = pathlib.Path(job["work"])
    names = list(job["variants"])
    result = {"samples": {n: [] for n in names}, "warmup": {}}

    def once(name):
        v = job["variants"][name]
        return run_side(v["steps"], work / name, v["stdin"], job["timeout"], env=v.get("env"), cpus=cpus)

    alive = []
    for n in names:
        result["warmup"][n] = once(n)
        if result["warmup"][n]["exit"] == 0:
            alive.append(n)
    if job.get("preflight"):
        result["launcher_rss_kib"] = launcher_rss_kib(work)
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
                    result["launcher_rss_kib"] = launcher_rss_kib(work)
                    return result
            if stalled() > 0.25:
                result["unsettled"] = True
    result["launcher_rss_kib"] = launcher_rss_kib(work)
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
            if bad in UNSUPPORTED_EXITS:
                kind = "unsupported"
            elif bad == INVALID_ARG_EXIT:
                kind = "invalid-arg"
            else:
                kind = "failed"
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
    p = subprocess.run([path, *args], stdin=subprocess.DEVNULL, capture_output=True, check=False, text=True, timeout=30)
    with open(path, "rb") as f:
        digest = hashlib.file_digest(f, "sha256").hexdigest()
    lines = p.stdout.splitlines()
    info = {"path": str(path), "sha256": digest, "bytes": os.path.getsize(path), "version": "\n".join(lines).strip() or "unknown"}
    config = next((line for line in lines if line.startswith("configuration:")), None)
    if config is not None:
        info["configuration"] = config
    libs = [line.strip() for line in lines if line.lstrip().startswith("lib") and "/" in line]
    if libs:
        info["libraries"] = libs
    return info


def psi_available():
    return any((pathlib.Path("/proc/pressure") / kind).is_file() for kind in ("memory", "io"))


def git_head():
    try:
        p = subprocess.run(["git", "-C", str(HERE), "rev-parse", "HEAD"],
                           stdin=subprocess.DEVNULL, capture_output=True, check=False, text=True, timeout=5)
        return p.stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


def machine():
    info = pathlib.Path("/proc/cpuinfo").read_text()
    model = next((x.split(":", 1)[1].strip() for x in info.splitlines() if x.startswith("model name")), platform.machine())
    raw_flags = set(next((x.split(":", 1)[1].split() for x in info.splitlines() if x.startswith("flags")), ()))
    cpu_flags = [f for f in ("sse4_2", "avx", "avx2", "fma", "bmi2", "avx512f", "avx512bw", "avx512vl", "avx512vnni") if f in raw_flags]
    memory = int(pathlib.Path("/proc/meminfo").read_text().split()[1]) // 1024
    return {"cpu": model, "logical_cpus": os.cpu_count(), "cpu_flags": cpu_flags, "memory_mib": memory,
            "clk_tck": os.sysconf("SC_CLK_TCK"), "kernel": platform.release(), "python": platform.python_version()}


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
    """Runs a case in a systemd user scope, where there is one: an optional memory cap (probe cached per limit)."""
    if not memory:
        return cmd
    if memory not in _BOUNDED_CACHE:
        prefix = ()
        if shutil.which("systemd-run"):
            cand = ("systemd-run", "--user", "--scope", "-q", "-p", f"MemoryMax={memory}", "-p", "MemorySwapMax=0")
            if subprocess.run([*cand, "true"], stdin=subprocess.DEVNULL, capture_output=True, check=False).returncode == 0:
                prefix = cand
        _BOUNDED_CACHE[memory] = prefix
    prefix = _BOUNDED_CACHE[memory]
    return [*prefix, *cmd] if prefix else cmd


def lavfi_escape(text):
    """Two-level escaping for a path embedded inside `-f lavfi -i movie=<path>`."""
    s = str(text).replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")
    for ch in ("\\", "'", ",", ";", "[", "]"):
        s = s.replace(ch, "\\" + ch)
    return s


def fill(steps, names, tool, has_dav1d=False):
    """Argument lists ready to run. A step that already names ffmpeg or ffprobe keeps it."""
    steps = steps if isinstance(steps[0], list) else [steps]
    done = []
    for step in steps:
        raw_tool = step[0] if step[0] in ("ffmpeg", "ffprobe") else tool
        head = [] if step[0] in ("ffmpeg", "ffprobe") else [tool]
        args = []
        for tok in step:
            if tok == "@DAV1D":
                if has_dav1d and raw_tool == "ffmpeg":
                    args.extend(["-c:v", "libdav1d"])
                continue
            args.append(tok)
        for k, v in names.items():
            args = [a.replace("{" + k + ":lavfi}", lavfi_escape(v)).replace("{" + k + "}", str(v)) for a in args]
        done.append([*head, *args])
    return done


def apply_threads_mode(steps, side, mode):
    """Inject single-thread flags and env overrides when mode == '1'. Steps still carry logical head ('bm'/'ffmpeg'/'ffprobe')."""
    if mode != "1":
        return steps, None
    out = []
    if side == "ff":
        for step in steps:
            if step and step[0] == "ffmpeg" and "-i" in step and len(step) >= 3:
                cur = [step[0], "-filter_threads", "1", "-filter_complex_threads", "1"]
                for tok in step[1:-1]:
                    if tok == "-i":
                        cur.extend(["-threads", "1"])
                    cur.append(tok)
                cur.extend(["-threads", "1", step[-1]])
                out.append(cur)
            else:
                out.append(list(step))
        return out, {"OMP_NUM_THREADS": "1"}
    for step in steps:
        if len(step) > 1 and (step[1].startswith("-") or step[1] == "convert"):
            cur = list(step)
            idx = cur.index("-i") if "-i" in cur else (2 if cur[1] == "convert" else 1)
            cur[idx:idx] = ["-threads", "1"]
            out.append(cur)
        else:
            out.append(list(step))
    return out, {"BLOOD_THREADS": "1"}


def output_sha256(directory, out):
    """SHA-256 of the primary output file, or None when a case produces no named output file."""
    if not out:
        return None
    path = pathlib.Path(directory) / out
    if not path.is_file():
        return None
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


class Bench:
    def __init__(self, a):
        # Imported here so that the timing process stays small.
        import cases
        import checks
        import inputs
        self.a, self.cases, self.checks = a, cases, checks
        self.scratch = pathlib.Path(a.scratch).resolve()
        self.inputs_dir = pathlib.Path(a.inputs_dir).resolve() if getattr(a, "inputs_dir", None) else self.scratch / "inputs"
        work_root = pathlib.Path(a.work_dir).resolve() if getattr(a, "work_dir", None) else self.scratch / "work"
        self.work = work_root / str(os.getpid())
        self.ref_cache = self.scratch / "references"
        ref_ffmpeg = getattr(a, "ref_ffmpeg", None) or a.ffmpeg
        ref_ffprobe = getattr(a, "ref_ffprobe", None) or a.ffprobe
        self.tools = {k: str(pathlib.Path(shutil.which(v) or sys.exit(f"{v}: not found")).absolute())
                      for k, v in (("bm", a.blood_media), ("ffmpeg", a.ffmpeg), ("ffprobe", a.ffprobe),
                                   ("ref_ffmpeg", ref_ffmpeg), ("ref_ffprobe", ref_ffprobe))}
        self.ref_ffmpeg_sha = inputs.sha256(self.tools["ref_ffmpeg"])
        self.inputs = inputs.Inputs(self.inputs_dir, self.tools["ref_ffmpeg"], self.ref_ffmpeg_sha)
        self.ff_caps = checks.probe_ffmpeg(self.tools["ffmpeg"])
        self.ref_caps = self.ff_caps if self.tools["ref_ffmpeg"] == self.tools["ffmpeg"] else checks.probe_ffmpeg(self.tools["ref_ffmpeg"])
        self.threads_mode = getattr(a, "threads_mode", "auto")
        self.quiet_wait_explicit = a.quiet_wait is not None
        self.quiet_wait = 600.0 if a.quiet_wait is None else a.quiet_wait
        self.memory_enforced = bool(a.memory and len(bounded(["true"], a.memory)) > 1)
        self.quality = 90
        self.sources = {}

    def variants(self, case):
        """name -> steps, stdin and env for every timed command, with inputs generated and output paths filled in."""
        used = json.dumps([case.bm, case.ff, case.jobs])
        names = {n: self.inputs.path(n) for n in self.inputs.names() if "{" + n + "}" in used or "{" + n + ":lavfi}" in used}
        self.sources = {n: str(p) for n, p in names.items()}
        stdin = str(self.inputs.path(case.stdin)) if case.stdin else None
        commands = {"bm": (case.bm, "bm"), "ff": (case.ff, case.ff_tool)}
        out = {}
        for name, (steps, tool) in commands.items():
            cwd = self.work / name
            target = cwd / case.out if case.out else ""
            fields = {**names, "out": target, "dir": cwd, "jobs": self.work / "jobs.json", "q": self.quality}
            filled = fill(steps, fields, tool, has_dav1d=(name == "ff" and self.ff_caps["libdav1d"]))
            filled, env = apply_threads_mode(filled, name, self.threads_mode)
            for step in filled:
                step[0] = self.tools.get(step[0], step[0])
            entry = {"steps": filled, "stdin": stdin}
            if env:
                entry["env"] = env
            out[name] = entry
            if case.jobs and name == "bm":
                self.work.mkdir(parents=True, exist_ok=True)
                jobs = [{k: int(self.quality) if v == "{q}" else (fill([[str(v)]], fields, "")[0][1] if isinstance(v, str) else v)
                         for k, v in j.items()} for j in case.jobs]
                (self.work / "jobs.json").write_text(json.dumps(jobs))
        return out

    def match_quality(self, case):
        """Finds the blood-media setting that measures as good as FFmpeg's output, for encoders with unlike scales."""
        self.quality = 90
        if "{q}" not in json.dumps([case.bm, case.jobs]):
            return
        both = self.variants(case)

        def measured(side, q=0):
            self.quality = q
            v = self.variants(case)[side] if side == "bm" else both["ff"]
            if run_side(v["steps"], self.work / side, v["stdin"], self.a.timeout, env=v.get("env"), cpus=self.a.cpu_list)["exit"] != 0:
                raise self.checks.Mismatch(f"{side} failed")
            return case.check.quality(self.context(case), side)

        try:
            floor = measured("ff")
            # Search [50, 89] then [90, 98] to avoid bisecting across blood-media's q=90 4:2:0->4:4:4 JPEG switch.
            self.quality = (self.checks.lowest_equal(lambda q: measured("bm", q), floor, 50, 89)
                            or self.checks.lowest_equal(lambda q: measured("bm", q), floor, 90, 98) or 90)
        except self.checks.Mismatch:
            self.quality = 90  # the timed run will report the failure itself

    def context(self, case):
        return self.checks.Ctx(self.tools["ref_ffmpeg"], self.tools["ref_ffprobe"], self.work / "bm", self.work / "ff",
                               case.out, _Refs(self.inputs), self.work / "check", self.ref_cache,
                               ffmpeg_sha=self.ref_ffmpeg_sha)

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
        proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, check=False, text=True)
        if proc.returncode:
            raise RuntimeError(f"measurement process exited with {proc.returncode}: {proc.stderr[-300:]}")
        return json.loads(proc.stdout)

    def run_case(self, case):
        # Generation and validation can otherwise contend with another runner's timing.
        with open(self.a.lock, "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.inputs.reload()
            if not self.a.even_if_busy:
                load, quiet = wait_until_quiet(self.a.max_load, time.monotonic() + self.quiet_wait)
                if not quiet:
                    raise Busy(f"{load:.0%} CPU busy, {stalled():.0%} stalled on memory or disk")
            return self.run_locked(case)

    def run_locked(self, case):
        shutil.rmtree(self.work, ignore_errors=True)
        self.work.mkdir(parents=True)
        self.match_quality(case)
        variants = self.variants(case)
        job = {"work": str(self.work), "variants": variants, "cpus": self.a.cpu_list, "timeout": self.a.timeout,
               "pairs": self.a.pairs, "max_pairs": self.a.max_pairs, "budget": self.a.budget}
        record = {"id": case.id, "group": case.group, "covers": case.covers, "at": now(),
                  "threads_mode": self.threads_mode,
                  "commands": {k: v["steps"] for k, v in variants.items()}, "stdin": variants["bm"]["stdin"],
                  "inputs": {n: self.inputs.manifest[n]["sha256"] for n in {*self.sources, *([case.stdin] if case.stdin else [])}}}
        envs = {k: v["env"] for k, v in variants.items() if v.get("env")}
        if envs:
            record["env"] = envs
        if "{q}" in json.dumps([case.bm, case.jobs]):
            record["matched_quality"] = self.quality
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
            return {**record, "launcher_rss_kib": trial.get("launcher_rss_kib"),
                    **judge(trial, check), "check": check, "raw": trial}
        trial_sha = {s: output_sha256(self.work / s, case.out) for s in variants}

        if self.a.even_if_busy and not self.quiet_wait_explicit:
            load, quiet = None, True
        else:
            load, quiet = wait_until_quiet(self.a.max_load, time.monotonic() + self.quiet_wait)
            if not quiet and not self.a.even_if_busy:
                raise Busy(f"{load:.0%} CPU busy, {stalled():.0%} stalled on memory or disk")
        record.update(load_before=load, stalled_before=stalled())
        timing = self.execute(job)
        check = checked(timing)
        last_sha = {s: output_sha256(self.work / s, case.out) for s in variants}
        record["launcher_rss_kib"] = timing.get("launcher_rss_kib")
        record["deterministic"] = {s: (None if last_sha[s] is None or trial_sha[s] is None else last_sha[s] == trial_sha[s])
                                   for s in variants}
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
    seen_tools = {}
    tools_meta = {}
    for k, v in bench.tools.items():
        flag_args = ("version",) if k == "bm" else ("-version",)
        if (v, flag_args) not in seen_tools:
            seen_tools[v, flag_args] = tool_id(v, flag_args)
        tools_meta[k] = seen_tools[v, flag_args]
    meta = {"harness": source, "started": now(), "command": [sys.executable, *sys.argv], "tools": tools_meta,
            "caps": {"ffmpeg": bench.ff_caps, "ref_ffmpeg": bench.ref_caps},
            "machine": machine(), "cpus": a.cpu_list or sorted(os.sched_getaffinity(0)),
            "threads_mode": bench.threads_mode, "blood_threads_env": os.environ.get("BLOOD_THREADS"),
            "memory_enforced": bench.memory_enforced, "psi_available": psi_available(), "git_head": git_head(),
            "paths": {"scratch": str(bench.scratch), "inputs_dir": str(bench.inputs_dir), "work_dir": str(bench.work.parent)},
            "limits": {"timeout_s": a.timeout, "memory": a.memory, "memory_enforced": bench.memory_enforced}, "label": a.label}
    path = out / "meta.json"
    if path.exists():
        old = json.loads(path.read_text())
        if any(old.get(k) != meta[k] for k in ("harness", "cpus", "threads_mode", "blood_threads_env", "machine")):
            sys.exit("Runner or machine configuration changed. Use another --results directory.")
        if any(old.get("tools", {}).get(k, {}).get("sha256") != meta["tools"][k]["sha256"] for k in meta["tools"]):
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
    statuses = ("slow", "pass", "incomparable", "unsupported", "invalid-arg", "failed", "timeout", "no-comparator")
    by = {s: [r for r in rank if r["status"] == s] for s in statuses}
    clean = [r for r in by["pass"] if not r["flags"]]
    slower = [r for r in by["slow"] if not r["flags"]]
    rerun = [r for r in rank if r.get("ratio") is not None and r["flags"]]
    threads_mode = meta.get("threads_mode", "auto")
    text = [f"# blood-media against FFmpeg{': ' + meta['label'] if meta['label'] else ''}", "",
            f"{len(results)} cases: {len(clean)} pass, {len(slower)} slower, {len(rerun)} provisional, "
            + ", ".join(f"{len(by[s])} {s}" for s in ("incomparable", "unsupported", "invalid-arg", "failed", "timeout", "no-comparator")) + ".", "",
            f"Ratios are median elapsed time, blood-media over FFmpeg (threads mode: `{threads_mode}`); above 1 is slower. Each row stands alone: there is no average.", "",
            f"- blood-media: `{meta['tools']['bm']['version'].splitlines()[0]}`, sha256 `{meta['tools']['bm']['sha256'][:16]}`",
            f"- FFmpeg: `{meta['tools']['ffmpeg']['version'].splitlines()[0][:60]}`, sha256 `{meta['tools']['ffmpeg']['sha256'][:16]}`"]
    ref_ff = meta["tools"].get("ref_ffmpeg")
    if ref_ff and ref_ff["sha256"] != meta["tools"]["ffmpeg"]["sha256"]:
        text.append(f"- Oracle FFmpeg: `{ref_ff['version'].splitlines()[0][:60]}`, sha256 `{ref_ff['sha256'][:16]}`")
    text += [f"- Machine: {meta['machine']['cpu']}, {len(meta['cpus'])} CPUs allowed, {meta['started']}", ""]
    for title, rows in (("Slower than FFmpeg, slowest first", slower), ("Provisional measurements", rerun), ("Pass", clean)):
        if rows:
            text += [f"## {title}", "", *table(rows), ""]
    if by["incomparable"]:
        text += ["## Incomparable", "", *(f"- `{r['id']}`: {r['reason']}" for r in by["incomparable"]), ""]
    for title, key in (("Unsupported by blood-media", "unsupported"), ("Invalid arguments", "invalid-arg"),
                       ("Failed", "failed"), ("Timed out", "timeout"), ("No comparator", "no-comparator")):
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
    tools.add_argument("--ref-ffmpeg", default=None, help="FFmpeg used for fixture generation and validation (default: --ffmpeg)")
    tools.add_argument("--ref-ffprobe", default=None, help="ffprobe used for validation (default: --ffprobe)")
    tools.add_argument("--scratch", required=True, help="reusable directory for generated inputs, references and temporary output")
    tools.add_argument("--inputs-dir", default=None, help="directory for cached generated inputs (default: SCRATCH/inputs)")
    tools.add_argument("--work-dir", default=None, help="directory for per-run temporary outputs (default: SCRATCH/work)")
    tools.add_argument("--results", required=True, help="directory for one pair of binaries: raw JSON per case and the summary")
    r = sub.add_parser("run", parents=[tools], help="time and check cases")
    r.add_argument("case", nargs="*", help="case ids, globs or group names (default: all)")
    r.add_argument("--pairs", type=int, default=5, help="fewest timed pairs (default 5)")
    r.add_argument("--max-pairs", type=int, default=15)
    r.add_argument("--budget", type=float, default=6.0, help="seconds to spend on extra pairs of a short case")
    r.add_argument("--timeout", type=float, default=60.0, help="seconds for one side of one run")
    r.add_argument("--memory", default="4G", help="memory limit for a case (systemd scope); empty for none")
    r.add_argument("--cpus", dest="cpu_list", type=cpu_list, default=None, help="CPUs both tools may use, such as 0-3")
    r.add_argument("--threads-mode", choices=("auto", "1"), default="auto",
                   help="auto leaves default threading; 1 injects -threads 1 and single-thread filter/env flags")
    r.add_argument("--lock", default=None, help="file to flock while timing (default: SCRATCH/bench.lock)")
    r.add_argument("--max-load", type=float, default=0.10, help="share of busy CPU to wait out before a case")
    r.add_argument("--quiet-wait", type=float, default=None,
                   help="longest wait for a quiet machine before a case, in seconds (default 600; skipped when --even-if-busy is set alone)")
    r.add_argument("--even-if-busy", action="store_true", help="skip wait (unless --quiet-wait is given) and time anyway; busy runs are flagged noisy")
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
