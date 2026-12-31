"""Self-tests: the harness must catch bad output, slow tools, hangs and crashes. Uses FFmpeg on both sides, no blood-media.

Run: python3 test_parity.py
"""

import contextlib
import io
import json
import pathlib
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.dont_write_bytecode = True
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import cases
import checks
import inputs
import parity

FFMPEG, FFPROBE = shutil.which("ffmpeg"), shutil.which("ffprobe")
NEED_FFMPEG = unittest.skipUnless(FFMPEG and FFPROBE, "needs ffmpeg and ffprobe on PATH")


def sample(wall, other=0.0, code=0):
    return {"exit": code, "wall": wall, "cpu": wall, "rss_mib": 10, "other_cpu": other}


def timing(bm, ff, other=0.0):
    return {"warmup": {"bm": sample(bm[0]), "ff": sample(ff[0])},
            "samples": {"bm": [sample(x, other) for x in bm], "ff": [sample(x, other) for x in ff]}}


GOOD = {"ok": True, "reason": "", "metrics": {}}


def make_box(tag, payload=b"", ext=False, to_eof=False):
    if to_eof:
        return struct.pack(">I4s", 0, tag) + payload
    if ext:
        return struct.pack(">I4sQ", 1, tag, 16 + len(payload)) + payload
    return struct.pack(">I4s", 8 + len(payload), tag) + payload


class Verdicts(unittest.TestCase):
    def test_clear_win_and_loss(self):
        self.assertEqual(parity.judge(timing([1] * 5, [2] * 5), GOOD)["status"], "pass")
        r = parity.judge(timing([3] * 5, [2] * 5), GOOD)
        self.assertEqual((r["status"], r["ratio"], r["flags"]), ("slow", 1.5, []))

    def test_bad_output_never_passes_however_fast(self):
        r = parity.judge(timing([0.1] * 5, [2] * 5), {"ok": False, "reason": "lower quality", "metrics": {}})
        self.assertEqual((r["status"], r["reason"]), ("incomparable", "lower quality"))

    def test_close_or_disputed_results_are_borderline(self):
        self.assertIn("borderline", parity.judge(timing([0.97] * 5, [1] * 5), GOOD)["flags"])
        self.assertIn("borderline", parity.judge(timing([0.8, 0.8, 0.8, 1.2, 1.2], [1] * 5), GOOD)["flags"])

    def test_other_load_and_spread_are_noise(self):
        self.assertIn("noisy", parity.judge(timing([1] * 5, [2] * 5, other=0.3), GOOD)["flags"])
        self.assertIn("noisy", parity.judge(timing([1, 1.4, 0.7, 1.5, 0.6], [4] * 5), GOOD)["flags"])

    def test_single_busy_pair_and_pressure_count(self):
        t = timing([1] * 5, [2] * 5)
        t["samples"]["ff"][2]["other_cpu"] = 0.4
        self.assertIn("noisy", parity.judge(t, GOOD)["flags"])
        t = timing([1] * 5, [2] * 5)
        t["unsettled"] = True
        self.assertIn("noisy", parity.judge(t, GOOD)["flags"])

    def test_one_jiffy_slack_prevents_short_run_false_noise(self):
        # 80 ms on 1 CPU (8 ticks at 100 Hz): 1 extra busy tick is quantization jitter, not external load.
        self.assertEqual(parity.other_cpu_share(6, 8, 0.05, clk_tck=100), 0.0)
        self.assertEqual(parity.other_cpu_share(0, 0, 0.0, clk_tck=100), 0.0)
        # 3 extra busy ticks (30 ms - 10 ms slack = 20 ms over 80 ms) stays noisy.
        self.assertAlmostEqual(parity.other_cpu_share(8, 8, 0.05, clk_tck=100), 0.25)

    def test_exits(self):
        for code, status in ((3, "unsupported"), (2, "invalid-arg"), (1, "failed"), (-11, "failed"), ("timeout", "timeout")):
            t = timing([1], [1])
            t["warmup"]["bm"]["exit"] = code
            self.assertEqual(parity.judge(t, GOOD)["status"], status)
        # Exit 2 and 3 are blood-media-specific; FFmpeg failures always map to no-comparator.
        for code in (1, 2, 3):
            t = timing([1], [1])
            t["warmup"]["ff"]["exit"] = code
            self.assertEqual(parity.judge(t, GOOD)["status"], "no-comparator")

    def test_rerun_keeps_the_quieter_result(self):
        noisy, clean = ({**parity.judge(timing([1] * 5, [2] * 5, other=o), GOOD)} for o in (0.4, 0.0))
        self.assertTrue(parity.quieter(clean, noisy))
        self.assertFalse(parity.quieter(noisy, clean))

    def test_report_ranks_by_ratio_and_has_no_average(self):
        with tempfile.TemporaryDirectory() as d:
            d = pathlib.Path(d)
            (d / "cases").mkdir()
            tool = {"version": "x", "sha256": "0" * 64}
            ref = {"version": "ref-ff", "sha256": "1" * 64}
            (d / "meta.json").write_text(json.dumps({
                "tools": {"bm": tool, "ffmpeg": tool, "ref_ffmpeg": ref},
                "machine": {"cpu": "x"}, "cpus": [0], "threads_mode": "1", "label": "", "started": "",
            }))
            for name, wall in (("a", 3), ("b", 9), ("c", 1)):
                (d / "cases" / f"{name}.json").write_text(json.dumps({"id": name, "group": "g", **parity.judge(timing([wall] * 5, [2] * 5), GOOD)}))
            bad = timing([1], [1])
            bad["warmup"]["bm"]["exit"] = 2
            (d / "cases" / "d.json").write_text(json.dumps({"id": "d", "group": "g", **parity.judge(bad, GOOD)}))
            parity.report(d)
            text = (d / "summary.md").read_text()
            self.assertLess(text.index("| b |"), text.index("| a |"))
            self.assertIn("1 pass, 2 slower, 0 provisional", text)
            self.assertIn("1 invalid-arg", text)
            self.assertIn("## Invalid arguments", text)
            self.assertIn("Oracle FFmpeg: `ref-ff`", text)
            self.assertIn("threads mode: `1`", text)


class Helpers(unittest.TestCase):
    def test_threads_mode_injection(self):
        ff_multi = [["ffmpeg", "-y", "-i", "a.y4m", "-i", "b.y4m", "-filter_complex", "[0][1]overlay", "out.y4m"],
                    ["ffprobe", "-v", "error", "a.y4m"],
                    ["ffmpeg", "-version"]]
        got, env = parity.apply_threads_mode(ff_multi, "ff", "1")
        self.assertEqual(env, {"OMP_NUM_THREADS": "1"})
        self.assertEqual(got[0], [
            "ffmpeg", "-filter_threads", "1", "-filter_complex_threads", "1", "-y",
            "-threads", "1", "-i", "a.y4m", "-threads", "1", "-i", "b.y4m",
            "-filter_complex", "[0][1]overlay", "-threads", "1", "out.y4m",
        ])
        self.assertEqual(got[1], ff_multi[1])
        self.assertEqual(got[2], ff_multi[2])

        bm_steps = [["bm", "-y", "-i", "a.y4m", "out.mp4"],
                    ["bm", "convert", "-i", "a.y4m", "out.mp4"],
                    ["bm", "probe", "--json", "a.mp4"],
                    ["bm", "agent", "run", "@jobs.json"]]
        got_bm, env_bm = parity.apply_threads_mode(bm_steps, "bm", "1")
        self.assertEqual(env_bm, {"BLOOD_THREADS": "1"})
        self.assertEqual(got_bm[0], ["bm", "-y", "-threads", "1", "-i", "a.y4m", "out.mp4"])
        self.assertEqual(got_bm[1], ["bm", "convert", "-threads", "1", "-i", "a.y4m", "out.mp4"])
        self.assertEqual(got_bm[2], bm_steps[2])
        self.assertEqual(got_bm[3], bm_steps[3])

        same, no_env = parity.apply_threads_mode(ff_multi, "ff", "auto")
        self.assertEqual((same, no_env), (ff_multi, None))

    def test_lavfi_escape_and_dav1d_expansion(self):
        raw = "/tmp/d:1,2[3] 4;5/a'b.ts"
        esc = parity.lavfi_escape(raw)
        self.assertEqual(esc, r"/tmp/d\\:1\,2\[3\] 4\;5/a\\\'b.ts")
        expanded = parity.fill(["@DAV1D", "-i", "{av1}", "movie={av1:lavfi}"], {"av1": raw}, "ffmpeg", has_dav1d=True)[0]
        self.assertEqual(expanded[:4], ["ffmpeg", "-c:v", "libdav1d", "-i"])
        self.assertEqual(expanded[5], f"movie={esc}")
        no_dav1d = parity.fill(["@DAV1D", "-i", "{av1}"], {"av1": "x"}, "ffmpeg", has_dav1d=False)[0]
        self.assertEqual(no_dav1d, ["ffmpeg", "-i", "x"])
        bm = parity.fill(["@DAV1D", "-i", "{av1}"], {"av1": "x"}, "bm", has_dav1d=True)[0]
        self.assertEqual(bm, ["bm", "-i", "x"])

    def test_bounded_probe_is_cached(self):
        parity._BOUNDED_CACHE.clear()
        self.addCleanup(parity._BOUNDED_CACHE.clear)
        with mock.patch.object(parity.shutil, "which", return_value="/usr/bin/systemd-run"), \
             mock.patch.object(parity.subprocess, "run", return_value=mock.Mock(returncode=0)) as mrun:
            c1 = parity.bounded(["echo", "a"], "512M")
            c2 = parity.bounded(["echo", "b"], "512M")
        self.assertEqual(mrun.call_count, 1)
        self.assertEqual(c1[0], "systemd-run")
        self.assertEqual(c2[-2:], ["echo", "b"])
        self.assertEqual(parity.bounded(["echo", "c"], ""), ["echo", "c"])

    def test_probe_ffmpeg_versions(self):
        checks.probe_ffmpeg.cache_clear()
        self.addCleanup(checks.probe_ffmpeg.cache_clear)

        def fake_run(ver):
            def _run(cmd, **_kw):
                if "-decoders" in cmd:
                    out = " V..... libdav1d             dav1d\n" if ver != "3.4" else " V..... h264\n"
                    return mock.Mock(returncode=0, stdout=out)
                if ver == "3.4":
                    ok = "-fps_mode" not in cmd and "demux" not in cmd and "setparams=range=tv:colorspace=bt709" not in cmd
                elif ver == "5.1":
                    ok = "demux" not in cmd
                else:
                    ok = True
                return mock.Mock(returncode=0 if ok else 1, stdout="")
            return _run

        for ver, want in (
            ("3.4", {"fps_mode": "-vsync", "enc_time_base": "-1", "setparams": False, "libdav1d": False}),
            ("5.1", {"fps_mode": "-fps_mode", "enc_time_base": "-1", "setparams": True, "libdav1d": True}),
            ("9.1", {"fps_mode": "-fps_mode", "enc_time_base": "demux", "setparams": True, "libdav1d": True}),
        ):
            with mock.patch.object(checks.subprocess, "run", side_effect=fake_run(ver)):
                self.assertEqual(checks.probe_ffmpeg(f"/fake/{ver}/ffmpeg"), want)

    def test_mp4_faststart_atom_walker(self):
        with tempfile.TemporaryDirectory() as d:
            p = pathlib.Path(d)
            (p / "fast.mp4").write_bytes(make_box(b"ftyp", b"isom") + make_box(b"moov", b"1234") + make_box(b"mdat", b"abcd"))
            self.assertEqual(checks.mp4_moov_before_mdat(p / "fast.mp4"), (True, 12, 24))
            (p / "slow.mp4").write_bytes(make_box(b"ftyp", b"isom") + make_box(b"mdat", b"abcd") + make_box(b"moov", b"1234"))
            self.assertEqual(checks.mp4_moov_before_mdat(p / "slow.mp4"), (False, 24, 12))
            (p / "ext.mp4").write_bytes(make_box(b"ftyp") + make_box(b"mdat", b"xyz", ext=True) + make_box(b"moov"))
            self.assertEqual(checks.mp4_moov_before_mdat(p / "ext.mp4"), (False, 27, 8))
            (p / "eof.mp4").write_bytes(make_box(b"ftyp") + make_box(b"moov") + make_box(b"mdat", b"rest", to_eof=True))
            self.assertEqual(checks.mp4_moov_before_mdat(p / "eof.mp4"), (True, 8, 16))
            (p / "none.mp4").write_bytes(make_box(b"ftyp") + make_box(b"mdat", b"abcd"))
            self.assertEqual(checks.mp4_moov_before_mdat(p / "none.mp4"), (False, None, 8))

    def test_size_excludes_top_level_stdio(self):
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            (root / "stdout").write_bytes(b"x" * 100)
            (root / "stderr").write_bytes(b"y" * 200)
            (root / "s0.ts").write_bytes(b"z" * 17)
            (root / "sub").mkdir()
            (root / "sub" / "stdout").write_bytes(b"w" * 5)
            self.assertEqual(checks.size(root), 22)

    def test_inputs_missing_output_raises_runtime_error(self):
        with tempfile.TemporaryDirectory() as d:
            target = pathlib.Path(d) / "missing.wav"
            with self.assertRaises(RuntimeError):
                inputs.run_ffmpeg(sys.executable, ["-c", "import sys; sys.exit(0)"], target)

    def test_still_references_key_and_same_dir_staging(self):
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            src = root / "src.y4m"
            src.write_bytes(b"YUV4MPEG2 W2 H2 F30:1\n")
            cache, work = root / "cache", root / "work"
            staged_parents = []

            def fake_to_file(*args, **_kw):
                out_pat = pathlib.Path(args[-1])
                staged_parents.append(out_pat.parent.parent)
                (out_pat.parent / "0.png").write_bytes(b"png")

            with mock.patch.object(checks, "probe_ffmpeg", return_value={"fps_mode": "-vsync", "enc_time_base": "-1", "setparams": False, "libdav1d": False}):
                c1 = checks.Ctx("/a/ff", "/a/fp", root / "bm", root / "ff", "o.png", {"s": src}, work, cache, ffmpeg_sha="a" * 64)
                c2 = checks.Ctx("/b/ff", "/b/fp", root / "bm", root / "ff", "o.png", {"s": src}, work, cache, ffmpeg_sha="b" * 64)
                with mock.patch.object(checks.Ctx, "ff_to_file", side_effect=fake_to_file):
                    r1, _, _ = checks.still_references(c1, "s", None, 30, "")
                    r2, _, _ = checks.still_references(c2, "s", None, 30, "")
            self.assertNotEqual(r1, r2)
            self.assertEqual(staged_parents, [cache, cache])

            # Failed extraction removes its staging directory from cache.
            c3 = checks.Ctx("/c/ff", "/c/fp", root / "bm", root / "ff", "o.png", {"s": src}, work, cache, ffmpeg_sha="c" * 64)
            with mock.patch.object(checks, "probe_ffmpeg", return_value={"fps_mode": "-fps_mode", "enc_time_base": "demux", "setparams": True, "libdav1d": True}), \
                 mock.patch.object(checks.Ctx, "ff_to_file", side_effect=checks.Mismatch("boom")), \
                 self.assertRaises(checks.Mismatch):
                checks.still_references(c3, "s", None, 30, "")
            self.assertEqual([p.name for p in cache.glob(".part-*")], [])

    def test_audio_copy_checks_packets_before_decode(self):
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            ctx = checks.Ctx("/a/ff", "/a/fp", root / "bm", root / "ff", "o.mp4", {}, root / "work")
            pkts = [(0.0, 100, "aaa"), (0.02, 100, "bbb")]
            with mock.patch.object(checks, "frames", return_value=pkts) as mframes, \
                 mock.patch.object(checks, "audio_same", side_effect=AssertionError("should not decode")):
                res = checks._audio_copy_check(ctx)
            self.assertTrue(res["packet_exact"])
            self.assertEqual(mframes.call_count, 2)

            diff_pkts = [(0.0, 100, "aaa"), (0.02, 100, "ccc")]
            with mock.patch.object(checks, "frames", side_effect=[pkts, diff_pkts]), \
                 mock.patch.object(checks, "audio_same", return_value=lambda _ctx: {"snr_between": [120.0]}):
                res = checks._audio_copy_check(ctx)
            self.assertFalse(res["packet_exact"])
            self.assertTrue(res["decoded_identical"])

    def test_output_sha256_none_when_no_output(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(parity.output_sha256(d, None))
            self.assertIsNone(parity.output_sha256(d, "missing.mp4"))
            p = pathlib.Path(d) / "a.bin"
            p.write_bytes(b"hello")
            self.assertEqual(len(parity.output_sha256(d, "a.bin")), 64)

    def test_oracle_isolation_and_dirs(self):
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            bins = {}
            for name, ver in (("bm", "bm 0.1"), ("ff", "ffmpeg 3.4\nconfiguration: --enable-x\nlibavutil 55/55"),
                              ("fp", "ffprobe 3.4"), ("rff", "ffmpeg 9.1\nconfiguration: --enable-y\nlibavutil 60/60"),
                              ("rfp", "ffprobe 9.1")):
                exe = root / name
                exe.write_text(f"#!/bin/sh\necho '{ver}'\n")
                exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
                bins[name] = str(exe)
            args = parity.parser().parse_args([
                "run", "--blood-media", bins["bm"], "--ffmpeg", bins["ff"], "--ffprobe", bins["fp"],
                "--ref-ffmpeg", bins["rff"], "--ref-ffprobe", bins["rfp"],
                "--scratch", str(root / "sc"), "--inputs-dir", str(root / "in"), "--work-dir", str(root / "wk"),
                "--results", str(root / "res"), "--memory", "",
            ])
            fake_caps = lambda p: {"fps_mode": "-fps_mode", "enc_time_base": "demux", "setparams": True, "libdav1d": p == bins["rff"]}
            with mock.patch.object(checks, "probe_ffmpeg", side_effect=fake_caps):
                bench = parity.Bench(args)
            self.assertEqual(bench.inputs.ffmpeg, bins["rff"])
            self.assertEqual(bench.inputs.dir, (root / "in").resolve())
            self.assertEqual(bench.work.parent, (root / "wk").resolve())
            case = cases.Case("t", "g", ["-i", "{srt}", "{out}"], ["-i", "{srt}", "{out}"], "o.vtt", checks.subtitles)
            ctx = bench.context(case)
            self.assertEqual((ctx.ffmpeg, ctx.ffprobe), (bins["rff"], bins["rfp"]))
            self.assertEqual(ctx.ffmpeg_id, inputs.sha256(bins["rff"]))
            with mock.patch.object(bench.inputs, "path", return_value=root / "cues.srt"):
                v = bench.variants(case)
            self.assertEqual(v["ff"]["steps"][0][0], bins["ff"])
            tid = parity.tool_id(bins["rff"])
            self.assertIn("configuration: --enable-y", tid["version"])
            self.assertEqual(tid["configuration"], "configuration: --enable-y")
            self.assertEqual(tid["libraries"], ["libavutil 60/60"])


class Timing(unittest.TestCase):
    def setUp(self):
        self.dir = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)

    def measure(self, bm, ff, **kw):
        variants = {k: {"steps": v, "stdin": None} for k, v in (("bm", bm), ("ff", ff))}
        job = {"work": str(self.dir), "variants": variants, "cpus": None, "timeout": 5, "pairs": 5, "max_pairs": 5, "budget": 0, **kw}
        (self.dir / "job.json").write_text(json.dumps(job))
        p = subprocess.run([sys.executable, "-I", "-S", parity.__file__, "_measure", str(self.dir / "job.json")], capture_output=True, check=False, text=True, timeout=60)
        return json.loads(p.stdout)

    def test_slow_tool_loses(self):
        r = parity.judge(self.measure([["sleep", "0.15"]], [["sleep", "0.05"]]), GOOD)
        self.assertEqual((r["status"], r["pairs"]), ("slow", 5))
        self.assertAlmostEqual(r["ratio"], 3, delta=0.8)

    def test_steps_add_up(self):
        t = self.measure([["sleep", "0.05"], ["sleep", "0.05"]], [["true"]])
        self.assertTrue(all(s["wall"] >= 0.1 for s in t["samples"]["bm"]))
        self.assertGreater(t["launcher_rss_kib"], 0)

    def test_hang_is_killed_with_its_children(self):
        t = self.measure([["sh", "-c", "sleep 987 & echo $! > child; wait"]], [["true"]], timeout=0.3)
        self.assertEqual(t["warmup"]["bm"]["exit"], "timeout")
        pid = int((self.dir / "bm/child").read_text())
        stat_file = pathlib.Path(f"/proc/{pid}/stat")
        if stat_file.exists():
            self.assertEqual(stat_file.read_text().split()[2], "Z")

    def test_missing_tool_and_failure_stop_the_case(self):
        t = self.measure([["/nonexistent/tool"]], [["false"]])
        self.assertEqual((t["warmup"]["bm"]["exit"], t["warmup"]["ff"]["exit"]), (127, 1))
        self.assertEqual(t["samples"], {"bm": [], "ff": []})

    def test_peak_rss_and_cpu(self):
        t = self.measure([[sys.executable, "-c", "x = bytearray(80 << 20); sum(range(3000000))"]], [["true"]], pairs=1, max_pairs=1)
        s = t["samples"]["bm"][0]
        self.assertGreater(s["rss_mib"], 80)
        self.assertGreater(s["cpu"], 0.02)
        self.assertLess(t["samples"]["ff"][0]["rss_mib"], s["rss_mib"])


@NEED_FFMPEG
class Outputs(unittest.TestCase):
    """Each validator accepts FFmpeg's own output and rejects a specific defect."""

    @classmethod
    def setUpClass(cls):
        cls.dir = pathlib.Path(tempfile.mkdtemp())
        cls.addClassCleanup(shutil.rmtree, cls.dir)
        cls.src = {k: cls.dir / f"src-{k}" for k in ("v.y4m", "a.wav", "s.wav", "clip.mp4", "clip.ts")}
        cls.ff("-f", "lavfi", "-i", "testsrc2=s=320x180:r=30:d=2,noise=alls=8:allf=t,format=yuv420p", cls.src["v.y4m"])
        cls.ff(*inputs.sound(inputs.MUSIC, 3), cls.src["a.wav"])
        cls.ff(*inputs.sound(inputs.SURROUND, 3), cls.src["s.wav"])
        cls.ff("-i", cls.src["v.y4m"], "-i", cls.src["a.wav"], "-shortest", "-c:v", "libx264", "-g", 30, "-c:a", "aac", cls.src["clip.mp4"])
        cls.ff("-i", cls.src["clip.mp4"], "-c", "copy", cls.src["clip.ts"])

    @staticmethod
    def ff(*args):
        subprocess.run([FFMPEG, "-y", "-nostdin", "-v", "error", *map(str, args)], check=True, stdout=subprocess.DEVNULL)

    def context(self, out, good, bad):
        root = pathlib.Path(tempfile.mkdtemp(dir=self.dir))
        for side, args in (("ff", good), ("bm", bad)):
            (root / side).mkdir()
            self.ff(*[str(a).replace("{dir}", str(root / side)) for a in args], root / side / out)
        return checks.Ctx(FFMPEG, FFPROBE, root / "bm", root / "ff", out, self.src, root / "check")

    def accepts(self, check, out, args):
        return check(self.context(out, args, args))

    def rejects(self, check, out, good, bad, reason):
        with self.assertRaisesRegex(checks.Mismatch, reason):
            check(self.context(out, good, bad))

    def test_decoded_video(self):
        good = ["-i", self.src["v.y4m"]]
        m = self.accepts(checks.video(), "o.y4m", good)
        self.assertEqual((m["identical_frames"], m["ff_frames"]), (60, 60))
        self.assertIn("color_range", m)
        self.assertIn("color_space", m)
        self.rejects(checks.video(), "o.y4m", good, [*good, "-frames:v", 59], "59 frames against")
        self.rejects(checks.video(), "o.y4m", good, [*good, "-vf", "eq=brightness=0.02"], "must be exact")
        self.rejects(checks.video(40), "o.y4m", good, [*good, "-vf", "eq=brightness=0.1"], "below 40")
        fps_flag = checks.probe_ffmpeg(FFMPEG)["fps_mode"]
        self.rejects(checks.video(), "o.nut", [*good, "-c:v", "rawvideo"], [*good, "-c:v", "rawvideo", "-vf", "setpts=PTS*1.02", fps_flag, "passthrough"], "timestamps drift")

    def test_output_clock_and_frame_count(self):
        good = ["-i", self.src["v.y4m"]]
        check = checks.expected_video(checks.video(), 60, (320, 180))
        self.accepts(check, "o.y4m", good)
        short = [*good, "-frames:v", 59]
        self.rejects(check, "o.y4m", short, short, "expected 60")
        wrong_clock = ["-r", 25, *good]
        self.rejects(check, "o.y4m", wrong_clock, wrong_clock, "expected 30 fps")

    def test_encoded_video_and_pix_fmt(self):
        good = ["-i", self.src["v.y4m"], "-c:v", "libx264", "-b:v", "1M", "-pix_fmt", "yuv420p"]
        check = checks.video_encode("v.y4m", codec="h264", pix_fmt="yuv420p")
        m = self.accepts(check, "o.mp4", good)
        self.assertIn("color_range", m)
        self.assertIn("delta_psnr", m)
        self.rejects(check, "o.mp4", good, [*good, "-b:v", "500k"], "lower quality")
        self.rejects(check, "o.mp4", good, [*good, "-b:v", "2M"], "FFmpeg's size")
        self.rejects(check, "o.mp4", good, [*good, "-c:v", "mpeg4"], "codec is mpeg4")
        # Catch same-byte-size pixel format mismatch (e.g. nv12 vs yuv420p).
        ctx = self.context("o.mp4", good, good)
        real_vs = checks._video_stream
        def fake_vs(c, p):
            s = dict(real_vs(c, p))
            if p == ctx.file("bm"):
                s["pix_fmt"] = "nv12"
            return s
        with mock.patch.object(checks, "_video_stream", side_effect=fake_vs), \
             self.assertRaisesRegex(checks.Mismatch, "pixel format is nv12"):
            check(ctx)

    def test_setparams_yuv_and_rgb24_jpeg_range(self):
        if not checks.probe_ffmpeg(FFMPEG)["setparams"]:
            self.skipTest("ffmpeg lacks setparams filter")
        root = pathlib.Path(tempfile.mkdtemp(dir=self.dir))
        unk, tv = root / "unk.y4m", root / "tv709.mp4"
        self.ff("-i", self.src["v.y4m"], "-frames:v", 4, unk)
        self.ff("-i", unk, "-vf", "setparams=range=tv:colorspace=bt709", "-c:v", "libx264", "-crf", 0, tv)
        ctx = checks.Ctx(FFMPEG, FFPROBE, root / "bm", root / "ff", "o.jpg", {"u": unk}, root / "check")
        graphs = []
        real_run = checks.subprocess.run
        def spy(cmd, **kw):
            if "-lavfi" in cmd:
                graphs.append(cmd[cmd.index("-lavfi") + 1])
            return real_run(cmd, **kw)
        with mock.patch.object(checks.subprocess, "run", side_effect=spy):
            score = checks.compare_pictures(ctx, tv, unk)
        self.assertEqual(score, 120.0)
        self.assertIn("setparams=range=tv:colorspace=bt709", graphs[-1])
        # Verify zero auto_scale insertion on the constructed YUV graph.
        vb = subprocess.run([FFMPEG, "-nostdin", "-hide_banner", "-v", "verbose", "-i", str(tv), "-i", str(unk),
                             "-lavfi", graphs[-1], "-f", "null", "-"], capture_output=True, text=True, check=False)
        self.assertNotIn("auto_scale", vb.stderr)

        # RGB24 JPEG comparison must NOT inject setparams and MUST catch tv->pc range bugs.
        ref_png, ok_jpg, bad_jpg = root / "ref.png", root / "ok.jpg", root / "bad.jpg"
        self.ff("-i", unk, "-frames:v", 1, "-vf", f"scale=flags={checks.PRECISE},format=rgb24", "-update", 1, ref_png)
        self.ff("-i", unk, "-frames:v", 1, "-q:v", 3, "-update", 1, ok_jpg)
        self.ff("-i", unk, "-frames:v", 1, "-vf", "setparams=range=pc", "-q:v", 3, "-update", 1, bad_jpg)
        pre_rgb = f"scale=flags={checks.PRECISE},format=rgb24,"
        with mock.patch.object(checks.subprocess, "run", side_effect=spy):
            p_ok = checks.compare_pictures(ctx, ok_jpg, ref_png, pre_a=pre_rgb)
            p_bad = checks.compare_pictures(ctx, bad_jpg, ref_png, pre_a=pre_rgb)
        self.assertNotIn("setparams", graphs[-1])
        self.assertGreater(p_ok - p_bad, 5.0)

    def test_still_finds_the_right_frame(self):
        still = lambda at, *extra: ["-ss", at, "-i", self.src["clip.mp4"], "-frames:v", 1, "-update", 1, *extra]
        check = checks.still("clip.mp4", 1.5)
        self.assertEqual(self.accepts(check, "o.jpg", still(1.5, "-q:v", 3))["bm_frame"], 45)
        self.rejects(check, "o.jpg", still(1.5, "-q:v", 3), still(1.53, "-q:v", 3), "wrong frame: not 45 .*46")
        self.rejects(check, "o.jpg", still(1.5, "-q:v", 3), still(1.5, "-q:v", 25), "lower quality")
        self.rejects(check, "o.jpg", still(1.5, "-q:v", 3), still(1.5, "-s", "160x90"), "against")

    def test_quality_search(self):
        self.assertEqual(checks.lowest_equal(lambda q: q / 2, 40), 80)
        self.assertIsNone(checks.lowest_equal(lambda q: 30, 40))

    def test_audio_and_full_bit_depth(self):
        good = ["-i", self.src["a.wav"]]
        self.accepts(checks.audio_same(), "o.wav", good)
        self.rejects(checks.audio_same(), "o.wav", good, [*good, "-af", "volume=0.999"], "must be exact")
        self.rejects(checks.audio_same(40, 64), "o.wav", good, [*good, "-af", "adelay=200S:all=1,atrim=end_sample=144000"], "shifted by 200")
        self.rejects(checks.audio_same(40, 64), "o.wav", good, [*good, "-af", "atrim=end=2"], "samples against")
        self.accepts(checks.lossless_audio("a.wav", codec="flac"), "o.flac", good)

        # s24le files differing only in the lowest 8 bits (identical after s16le truncation) must be rejected.
        root = pathlib.Path(tempfile.mkdtemp(dir=self.dir))
        for side, lsb in (("ff", 0x00), ("bm", 0x7F)):
            (root / side).mkdir()
            raw = root / f"{side}.s24"
            raw.write_bytes(bytes([lsb, 0x10, 0x00]) * 1024)
            self.ff("-f", "s24le", "-ar", 48000, "-ac", 1, "-i", raw, "-c:a", "pcm_s24le", root / side / "o.wav")
        ctx = checks.Ctx(FFMPEG, FFPROBE, root / "bm", root / "ff", "o.wav", self.src, root / "check")
        with self.assertRaisesRegex(checks.Mismatch, "must be exact"):
            checks.audio_same()(ctx)

        # f32le files differing only below 16-bit precision must also be rejected.
        root_f = pathlib.Path(tempfile.mkdtemp(dir=self.dir))
        for side, val in (("ff", 0.25), ("bm", 0.25 + 1e-6)):
            (root_f / side).mkdir()
            raw = root_f / f"{side}.f32"
            raw.write_bytes(struct.pack("<f", val) * 1024)
            self.ff("-f", "f32le", "-ar", 48000, "-ac", 1, "-i", raw, "-c:a", "pcm_f32le", root_f / side / "o.wav")
        ctxf = checks.Ctx(FFMPEG, FFPROBE, root_f / "bm", root_f / "ff", "o.wav", self.src, root_f / "check")
        with self.assertRaisesRegex(checks.Mismatch, "must be exact"):
            checks.audio_same()(ctxf)

    def test_encoded_audio(self):
        good = ["-i", self.src["a.wav"], "-c:a", "aac", "-b:a", "160k"]
        check = checks.audio_encode("a.wav")
        m = self.accepts(check, "o.m4a", good)
        self.assertEqual(m["bm_snr"], m["ff_snr"])
        self.rejects(check, "o.m4a", good, [*good, "-b:a", "48k"], "lower quality")
        self.rejects(check, "o.m4a", good, [*good, "-af", "lowpass=f=4000"], "lower quality")
        self.rejects(check, "o.m4a", good, [*good, "-af", "pan=stereo|c0=c1|c1=c0"], "channel order is \\[1, 0\\]")

    def test_surround_channel_order(self):
        good = ["-i", self.src["s.wav"], "-c:a", "ac3", "-b:a", "448k"]
        self.accepts(checks.audio_encode("s.wav"), "o.ac3", good)
        swapped = [*good, "-af", "pan=5.1|c0=c0|c1=c1|c2=c4|c3=c3|c4=c2|c5=c5"]
        self.rejects(checks.audio_encode("s.wav"), "o.ac3", good, swapped, "channel order")
        self.accepts(checks.audio_decode("s.wav", 200, 0), "o.wav", ["-i", self.src["s.wav"], "-c:a", "pcm_s16le"])

    def test_remux_and_faststart(self):
        good = ["-i", self.src["clip.ts"], "-c", "copy"]
        m = self.accepts(checks.remux(), "o.mp4", good)
        self.assertEqual(m["streams"], ["aac", "h264"])
        self.rejects(checks.remux(), "o.mp4", good, [*good, "-an"], "streams")
        self.rejects(checks.remux(), "o.mp4", good, [*good, "-frames:v", 40], "40 frames")
        late = ["-i", self.src["clip.ts"], "-itsoffset", 0.2, "-i", self.src["clip.ts"], "-map", "0:v", "-map", "1:a", "-c", "copy"]
        self.rejects(checks.remux(), "o.mkv", good, late, "shifted by")
        fast = [*good, "-movflags", "+faststart"]
        self.accepts(checks.remux(faststart=True), "o.mp4", fast)
        self.rejects(checks.remux(faststart=True), "o.mp4", fast, good, "faststart missing")

    def test_hls_and_stdio_excluded(self):
        def cut(at):
            return ["-i", self.src["clip.ts"], "-c", "copy", "-f", "hls", "-hls_time", at, "-hls_list_size", 0, "-hls_segment_filename", "{dir}/s%d.ts"]
        ctx = self.context("o.m3u8", cut(1), cut(1))
        ctx.file("bm", "stdout").write_bytes(b"X" * (1 << 20))
        ctx.file("bm", "stderr").write_bytes(b"Y" * (1 << 20))
        m = checks.hls("copy", "o.m3u8")(ctx)
        self.assertEqual((m["bm_segments"], m["size_ratio"]), (2, 1.0))
        ctx.file("bm", "s1.ts").unlink()
        with self.assertRaisesRegex(checks.Mismatch, "missing segment s1.ts"):
            checks.hls("copy", "o.m3u8")(ctx)
        self.rejects(checks.hls("copy", "o.m3u8"), "o.m3u8", cut(1), cut(2), "1 segments against 2")

    def test_probe_rational_clock(self):
        ctx = checks.Ctx(FFMPEG, FFPROBE, self.dir / "bm", self.dir / "ff", None, {}, self.dir / "probe")
        for side in ("bm", "ff"):
            ctx.dirs[side].mkdir()
            facts = {"streams": [{"codec_type": "video", "avg_frame_rate": "30000/1001"}], "format": {"duration": 2}}
            ctx.file(side, "stdout").write_text(json.dumps(facts))
        self.assertAlmostEqual(checks.probe(ctx)["fps"], 30000 / 1001)
        facts["streams"][0]["avg_frame_rate"] = "25/1"
        ctx.file("bm", "stdout").write_text(json.dumps(facts))
        with self.assertRaisesRegex(checks.Mismatch, "fps"):
            checks.probe(ctx)

    def test_loudness_and_cues(self):
        self.assertEqual(checks.cues("WEBVTT\n\n00:01.500 --> 00:03.000 line:10\n<i>A &amp; B</i>\n\n"), [(1.5, 3.0, "A & B")])
        a = [1000, -2000, 3000] * 100
        self.assertEqual(checks.snr(a, a), 120.0)
        self.assertAlmostEqual(checks.snr(a, [x // 10 * 9 for x in a]), 20.0, places=1)


@NEED_FFMPEG
class EndToEnd(unittest.TestCase):
    """The whole command line, with a stand-in for blood-media that hands the job to FFmpeg."""

    def setUp(self):
        self.dir = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        self.kept = list(cases.CASES)
        self.addCleanup(lambda: cases.CASES.__setitem__(slice(None), self.kept))

    def stand_in(self, body):
        tool = self.dir / "blood-media"
        tool.write_text(f"#!/bin/bash\ncase $1 in version|codecs|formats|filters) exit 0;; esac\n{body}\n")
        tool.chmod(tool.stat().st_mode | stat.S_IXUSR)
        return tool

    def run_one(self, body, *flags, busy=True, case=None, include_quiet_wait=True):
        cases.CASES[:] = [case or cases.Case("tone", "test", ["-y", "-v", "error", "-f", "lavfi", "-i", "sine=d=2", "{out}"],
                                             ["-y", "-v", "error", "-f", "lavfi", "-i", "sine=d=2", "{out}"], "o.wav", checks.audio_same(), covers=("enc:pcm_s16le",))]
        results = self.dir / "results"
        shutil.rmtree(results, ignore_errors=True)
        argv = ["parity.py", "run", "--blood-media", str(self.stand_in(body)), "--ffmpeg", FFMPEG, "--ffprobe", FFPROBE, "--scratch", str(self.dir / "scratch"),
                "--results", str(results), "--pairs", "2", "--max-pairs", "2", "--timeout", "10", *flags]
        if include_quiet_wait:
            argv += ["--quiet-wait", "0"]
        if busy:
            argv.append("--even-if-busy")
        old, sys.argv = sys.argv, argv
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                parity.main()
        finally:
            sys.argv = old
        cid = cases.CASES[0].id
        summary = (results / "summary.md").read_text()
        return json.loads((results / "cases" / f"{cid}.json").read_text()), summary

    def test_good_slow_bad_and_unsupported(self):
        r, text = self.run_one(f'sleep 0.3; exec {FFMPEG} "$@"', "--memory", "")
        self.assertEqual(r["status"], "slow")
        self.assertEqual(len(r["raw"]["samples"]["bm"]), 2)
        self.assertGreater(r["launcher_rss_kib"], 0)
        self.assertEqual(r["deterministic"], {"bm": True, "ff": True})
        self.assertIn("Provisional measurements", text)
        meta = json.loads((self.dir / "results" / "meta.json").read_text())
        for key in ("memory_enforced", "psi_available", "git_head", "threads_mode"):
            self.assertIn(key, meta)
        self.assertFalse(meta["memory_enforced"])
        self.assertIn("ref_ffmpeg", meta["tools"])
        self.assertIn("configuration", meta["tools"]["ffmpeg"])
        r, _ = self.run_one(f'exec {FFMPEG} "${{@/d=2/d=1}}"', "--memory", "")
        self.assertEqual(r["status"], "incomparable")
        self.assertNotIn("ratio", r)
        self.assertFalse(r["raw"]["samples"]["bm"])
        self.assertIn("44100 samples against 88200", r["reason"])
        r, _ = self.run_one("exit 0", "--memory", "")
        self.assertEqual(r["status"], "incomparable")
        r, text = self.run_one('echo "not yet implemented" >&2; exit 3', "--memory", "")
        self.assertEqual(r["status"], "unsupported")
        self.assertIn("not yet implemented", text)
        r, text = self.run_one('echo "bad flag" >&2; exit 2', "--memory", "")
        self.assertEqual(r["status"], "invalid-arg")
        self.assertIn("bad flag", text)

    def test_even_if_busy_skips_wait_when_quiet_wait_omitted(self):
        no_out = cases.Case("noop", "test", ["-version"], ["-version"], None, lambda _ctx: {"ok": 1}, covers=("test:noop",))
        with mock.patch.object(parity, "wait_until_quiet", side_effect=AssertionError("should skip wait")):
            r, _ = self.run_one(f'exec {FFMPEG} "$@"', "--memory", "", include_quiet_wait=False, case=no_out)
        self.assertIsNone(r["load_before"])
        self.assertEqual(r["deterministic"], {"bm": None, "ff": None})

    def test_busy_machine_is_left_alone(self):
        with mock.patch.object(parity, "other_load", return_value=0.9), self.assertRaises(FileNotFoundError):
            self.run_one("exit 0", "--max-load", "0.1", "--memory", "", busy=False)

    @unittest.skipUnless(len(parity.bounded(["true"], "200M")) > 1, "needs a systemd user scope")
    def test_memory_limit(self):
        r, _ = self.run_one(f'{sys.executable} -c "x = bytearray(400 << 20)" || exit 9; exec {FFMPEG} "$@"', "--memory", "200M")
        self.assertEqual(r["status"], "failed")


class Matrix(unittest.TestCase):
    def test_full_matrix(self):
        self.assertEqual(len({case.id for case in cases.CASES}), 145)
        self.assertEqual(len(parity.choose(cases.CASES, [], False)), 144)
        self.assertTrue({"short_gop", "long_gop"} <= inputs.recipes().keys())

    def test_every_input_is_defined(self):
        known = {*inputs.recipes(), *inputs.CUSTOM, "out", "dir", "jobs", "q"}
        for case in cases.CASES:
            used = set(re.findall(r"\{([a-z_0-9]+)(?::lavfi)?\}", json.dumps([case.bm, case.ff, case.jobs])))
            self.assertLessEqual(used | ({case.stdin} if case.stdin else set()), known, case.id)

    @NEED_FFMPEG
    def test_expanded_arguments(self):
        with tempfile.TemporaryDirectory() as d:
            args = parity.parser().parse_args(["run", "--blood-media", FFMPEG, "--scratch", d, "--results", d, "--memory", ""])
            bench = parity.Bench(args)
            bench.quality = 82
            with mock.patch.object(bench.inputs, "path", side_effect=lambda n: pathlib.Path(d) / n):
                for case in cases.CASES:
                    variants = bench.variants(case)
                    for side, variant in variants.items():
                        for step in variant["steps"]:
                            self.assertNotRegex(" ".join(step), r"[{}]|@DAV1D", (case.id, side))
                            self.assertIn(step[0], bench.tools.values())
                    if case.jobs:
                        jobs = json.loads((bench.work / "jobs.json").read_text())
                        self.assertEqual(len(jobs), len(variants["ff"]["steps"]))
                        for job in jobs:
                            self.assertNotRegex(str(list(job.values())), r"[{}]", case.id)

    def test_corrupt_cached_input_is_replaced(self):
        with tempfile.TemporaryDirectory() as d:
            source = inputs.Inputs(d, FFMPEG, "test")
            path = source.path("srt")
            digest = inputs.sha256(path)
            with path.open("r+b") as f:
                f.write(b"bad")
            self.assertEqual(inputs.sha256(source.path("srt")), digest)

    def test_default_comparator(self):
        by_id = {c.id: c for c in cases.CASES}
        for case in cases.CASES:
            ff_steps = case.ff if isinstance(case.ff[0], list) else [case.ff]
            bm_steps = case.bm if isinstance(case.bm[0], list) else [case.bm]
            self.assertNotIn("-threads", json.dumps(case.ff), case.id)
            self.assertNotIn("-threads", json.dumps(case.bm), case.id)
            self.assertNotIn("-update", json.dumps(case.bm), case.id)
            for step in (*ff_steps, *bm_steps):
                self.assertNotIn("-s", step, case.id)
            presets = [step[i + 1] for step in ff_steps for i, tok in enumerate(step[:-1]) if tok == "-preset"]
            if presets:
                self.assertIsNotNone(case.pinned_preset, case.id)
                self.assertEqual(presets, [case.pinned_preset], case.id)
                self.assertTrue(case.id == "encode-av1-360p" or case.id.endswith("-fast"), case.id)
            else:
                self.assertIsNone(case.pinned_preset, case.id)
            if case.group == "stills":
                self.assertIn("-update", ff_steps[0], case.id)
        self.assertIn("libvorbis", by_id["encode-vorbis-160k"].ff)
        self.assertNotIn("-strict", by_id["encode-vorbis-160k"].ff)
        self.assertIn("-row-mt", by_id["encode-vp9-2m"].ff)
        self.assertIn("@DAV1D", by_id["decode-av1-720p"].ff)
        self.assertNotIn("@DAV1D", by_id["decode-av1-720p"].bm)
        self.assertIn("-slicecrc", by_id["encode-ffv1-360p"].ff)
        self.assertIn("deflate", by_id["image-png-to-tiff"].ff)
        self.assertIn("-pred", by_id["image-png-to-jp2"].ff)
        self.assertIn("{q}", by_id["encode-mjpeg-360p"].bm)
        self.assertIn("framelog=verbose", json.dumps(by_id["loudness-ebur128"].ff))
        self.assertIn("-ar", by_id["filter-loudnorm"].ff)
        self.assertNotIn("aresample", json.dumps(by_id["filter-loudnorm"].ff))
        self.assertIn("aresample=44100:filter_size=112:cutoff=0.91:kaiser_beta=13", by_id["resample-44100"].ff)
        self.assertEqual(by_id["resample-44100"].bm[-3:], ["-ar", "44100", "{out}"])
        self.assertEqual(by_id["copy-ts-to-fmp4"].ff.count("-movflags"), 1)
        self.assertIn("frag_keyframe+empty_moov+default_base_moof+delay_moov", by_id["copy-ts-to-fmp4"].ff)
        self.assertIn("frag_keyframe+empty_moov+default_base_moof", by_id["copy-ts-to-fmp4"].bm)
        self.assertIn("-sws_flags", by_id["image-jpg-to-png"].ff)
        self.assertIn("bilinear+accurate_rnd+full_chroma_int", by_id["image-jpg-to-png"].ff)
        self.assertNotIn("-sws_flags", by_id["image-jpg-to-png"].bm)
        for cid in ("agent-ingest", "agent-quick-look"):
            self.assertIn("{q}", json.dumps(by_id[cid].jobs))
            self.assertTrue(callable(getattr(by_id[cid].check, "quality", None)), cid)

    def test_every_quality_hook_and_clip_max_lag(self):
        seen = []
        sub_q = lambda ctx: {}
        sub_q.quality = lambda ctx, side: (seen.append((ctx.out, side, ctx.work.name)), 42.5)[1]
        wrapped = checks.every(a=(None, lambda _c: {}), b=("thumb.jpg", sub_q))
        self.assertTrue(callable(wrapped.quality))
        # Two quality-bearing sub-checks remain ambiguous and do not expose .quality.
        self.assertFalse(hasattr(checks.every(a=("x.jpg", sub_q), b=("y.jpg", sub_q)), "quality"))
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            ctx = checks.Ctx("/a/ff", "/a/fp", root / "bm", root / "ff", "o.ts", {}, root / "w", ffmpeg_sha="0" * 64)
            self.assertEqual(wrapped.quality(ctx, "bm"), 42.5)
            self.assertEqual(seen, [("thumb.jpg", "bm", "b")])

            # Verify clip() forwards max_lag_samples strictly (default 4096 unchanged) and enforces abs(lag) <= limit.
            fake_rows = [(i / 30, 100, f"m{i}") for i in range(10)]
            calls = []
            def fake_audio_same(min_snr, length_slack=0, reach=None, skip_start_if_shifted=0, **_kw):
                calls.append((min_snr, length_slack, reach, skip_start_if_shifted))
                return lambda _ctx: {"snr_between": [120.0]}
            with mock.patch.object(checks, "frames", return_value=fake_rows), \
                 mock.patch.object(checks, "audio_same", side_effect=fake_audio_same):
                checks.clip(8, 6)(ctx)
                checks.clip(8, 6, max_lag_samples=9600)(ctx)
            self.assertEqual(calls, [(60, 4096, 4096, 0), (60, 9600, 9600, 1024)])

            # Verify audio_same strictly rejects abs(lag) > 9600 and skips skip_start_if_shifted only when lag != 0.
            info = {"sample_rate": "48000", "channels": "1", "codec_name": "aac", "sample_fmt": "fltp"}
            raw_a, raw_b = root / "a.f32", root / "b.f32"
            raw_a.write_bytes(b"\x00" * (4 * 30000))
            raw_b.write_bytes(b"\x00" * (4 * 30000))
            @contextlib.contextmanager
            def fake_pcm(_ctx, path, *_args, **_kw):
                yield 48000, info, (raw_a if "bm" in str(path) else raw_b), 30000, ("pcm_f32le", "f32le", 4, "f", True)
            with mock.patch.object(checks, "_probe_audio", return_value=info), \
                 mock.patch.object(checks, "_decoded_pcm", side_effect=fake_pcm), \
                 mock.patch.object(checks, "_busiest_file", return_value=0):
                with mock.patch.object(checks, "_lag_of_file", return_value=-9601), \
                     self.assertRaisesRegex(checks.Mismatch, "shifted by -9601"):
                    checks.audio_same(60, length_slack=9600, reach=9600, skip_start_if_shifted=1024)(ctx)
                skips = []
                def spy_snr(*args, **kw):
                    skips.append(kw.get("skip_start", 0))
                    return [120.0], [0.0]
                with mock.patch.object(checks, "_stream_snr_and_max_lsb", side_effect=spy_snr):
                    with mock.patch.object(checks, "_lag_of_file", return_value=0):
                        checks.audio_same(60, length_slack=9600, reach=9600, skip_start_if_shifted=1024)(ctx)
                    with mock.patch.object(checks, "_lag_of_file", return_value=-8192):
                        checks.audio_same(60, length_slack=9600, reach=9600, skip_start_if_shifted=1024)(ctx)
                self.assertEqual(skips, [0, 1024])


if __name__ == "__main__":
    unittest.main()
