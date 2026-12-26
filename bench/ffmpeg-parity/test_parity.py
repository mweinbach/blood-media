"""Self-tests: the harness must catch bad output, slow tools, hangs and crashes. Uses FFmpeg on both sides, no blood-media.

Run: python3 test_parity.py
"""

import contextlib
import io
import json
import pathlib
import shutil
import stat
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


def sample(wall, other=0.0, code=0):
    return {"exit": code, "wall": wall, "cpu": wall, "rss_mib": 10, "other_cpu": other}


def timing(bm, ff, other=0.0):
    return {"warmup": {"bm": sample(bm[0]), "ff": sample(ff[0])},
            "samples": {"bm": [sample(x, other) for x in bm], "ff": [sample(x, other) for x in ff]}}


GOOD = {"ok": True, "reason": "", "metrics": {}}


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

    def test_exits(self):
        for code, status in ((3, "unsupported"), (2, "unsupported"), (1, "failed"), (-11, "failed"), ("timeout", "timeout")):
            t = timing([1], [1])
            t["warmup"]["bm"]["exit"] = code
            self.assertEqual(parity.judge(t, GOOD)["status"], status)
        t["warmup"]["ff"]["exit"] = 1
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
            (d / "meta.json").write_text(json.dumps({"tools": {"bm": tool, "ffmpeg": tool}, "machine": {"cpu": "x"}, "cpus": [0], "label": "", "started": ""}))
            for name, wall in (("a", 3), ("b", 9), ("c", 1)):
                (d / "cases" / f"{name}.json").write_text(json.dumps({"id": name, "group": "g", **parity.judge(timing([wall] * 5, [2] * 5), GOOD)}))
            parity.report(d)
            text = (d / "summary.md").read_text()
            self.assertLess(text.index("| b |"), text.index("| a |"))
            self.assertIn("1 pass, 2 slower, 0 provisional", text)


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
        self.rejects(checks.video(), "o.y4m", good, [*good, "-frames:v", 59], "59 frames against")
        self.rejects(checks.video(), "o.y4m", good, [*good, "-vf", "eq=brightness=0.02"], "must be exact")
        self.rejects(checks.video(40), "o.y4m", good, [*good, "-vf", "eq=brightness=0.1"], "below 40")
        self.rejects(checks.video(), "o.nut", [*good, "-c:v", "rawvideo"], [*good, "-c:v", "rawvideo", "-vf", "setpts=PTS*1.02", "-fps_mode", "passthrough"], "timestamps drift")

    def test_output_clock_and_frame_count(self):
        good = ["-i", self.src["v.y4m"]]
        check = checks.expected_video(checks.video(), 60, (320, 180))
        self.accepts(check, "o.y4m", good)
        short = [*good, "-frames:v", 59]
        self.rejects(check, "o.y4m", short, short, "expected 60")
        wrong_clock = ["-r", 25, *good]
        self.rejects(check, "o.y4m", wrong_clock, wrong_clock, "expected 30 fps")

    def test_encoded_video(self):
        good = ["-i", self.src["v.y4m"], "-c:v", "libx264", "-b:v", "1M"]
        check = checks.video_encode("v.y4m", codec="h264")
        self.accepts(check, "o.mp4", good)
        self.rejects(check, "o.mp4", good, [*good, "-b:v", "500k"], "lower quality")
        self.rejects(check, "o.mp4", good, [*good, "-b:v", "2M"], "FFmpeg's size")
        self.rejects(check, "o.mp4", good, [*good, "-c:v", "mpeg4"], "codec is mpeg4")

    def test_still_finds_the_right_frame(self):
        still = lambda at, *extra: ["-ss", at, "-i", self.src["clip.mp4"], "-frames:v", 1, *extra]
        check = checks.still("clip.mp4", 1.5)
        self.assertEqual(self.accepts(check, "o.jpg", still(1.5, "-q:v", 3))["bm_frame"], 45)
        self.rejects(check, "o.jpg", still(1.5, "-q:v", 3), still(1.53, "-q:v", 3), "wrong frame: not 45 .*46")
        self.rejects(check, "o.jpg", still(1.5, "-q:v", 3), still(1.5, "-q:v", 25), "lower quality")
        self.rejects(check, "o.jpg", still(1.5, "-q:v", 3), still(1.5, "-s", "160x90"), "against")

    def test_quality_search(self):
        self.assertEqual(checks.lowest_equal(lambda q: q / 2, 40), 80)
        self.assertIsNone(checks.lowest_equal(lambda q: 30, 40))

    def test_audio(self):
        good = ["-i", self.src["a.wav"]]
        self.accepts(checks.audio_same(), "o.wav", good)
        self.rejects(checks.audio_same(), "o.wav", good, [*good, "-af", "volume=0.999"], "must be exact")
        self.rejects(checks.audio_same(40, 64), "o.wav", good, [*good, "-af", "adelay=200S:all=1,atrim=end_sample=144000"], "shifted by 200")
        self.rejects(checks.audio_same(40, 64), "o.wav", good, [*good, "-af", "atrim=end=2"], "samples against")
        self.accepts(checks.lossless_audio("a.wav", codec="flac"), "o.flac", good)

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

    def test_remux(self):
        good = ["-i", self.src["clip.ts"], "-c", "copy"]
        m = self.accepts(checks.remux(), "o.mp4", good)
        self.assertEqual(m["streams"], ["aac", "h264"])
        self.rejects(checks.remux(), "o.mp4", good, [*good, "-an"], "streams")
        self.rejects(checks.remux(), "o.mp4", good, [*good, "-frames:v", 40], "40 frames")
        late = ["-i", self.src["clip.ts"], "-itsoffset", 0.2, "-i", self.src["clip.ts"], "-map", "0:v", "-map", "1:a", "-c", "copy"]
        self.rejects(checks.remux(), "o.mkv", good, late, "shifted by")

    def test_hls(self):
        def cut(at):
            return ["-i", self.src["clip.ts"], "-c", "copy", "-f", "hls", "-hls_time", at, "-hls_list_size", 0, "-hls_segment_filename", "{dir}/s%d.ts"]
        self.assertEqual(self.accepts(checks.hls("copy", "o.m3u8"), "o.m3u8", cut(1))["bm_segments"], 2)
        ctx = self.context("o.m3u8", cut(1), cut(1))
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

    def run_one(self, body, *flags, busy=True):
        cases.CASES[:] = [cases.Case("tone", "test", ["-y", "-v", "error", "-f", "lavfi", "-i", "sine=d=2", "{out}"],
                                     ["-y", "-v", "error", "-f", "lavfi", "-i", "sine=d=2", "{out}"], "o.wav", checks.audio_same(), covers=("enc:pcm_s16le",))]
        results = self.dir / "results"
        shutil.rmtree(results, ignore_errors=True)
        argv = ["parity.py", "run", "--blood-media", str(self.stand_in(body)), "--ffmpeg", FFMPEG, "--ffprobe", FFPROBE, "--scratch", str(self.dir / "scratch"),
                "--results", str(results), "--pairs", "2", "--max-pairs", "2", "--quiet-wait", "0", "--even-if-busy", "--timeout", "10", *flags]
        if not busy:
            argv.remove("--even-if-busy")
        old, sys.argv = sys.argv, argv
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                parity.main()
        finally:
            sys.argv = old
        summary = (results / "summary.md").read_text()
        return json.loads((results / "cases" / "tone.json").read_text()), summary

    def test_good_slow_bad_and_unsupported(self):
        r, text = self.run_one(f'sleep 0.3; exec {FFMPEG} "$@"')
        self.assertEqual(r["status"], "slow")
        self.assertEqual(len(r["raw"]["samples"]["bm"]), 2)
        self.assertIn("Provisional measurements", text)
        r, _ = self.run_one(f'exec {FFMPEG} "${{@/d=2/d=1}}"')
        self.assertEqual(r["status"], "incomparable")
        self.assertNotIn("ratio", r)
        self.assertFalse(r["raw"]["samples"]["bm"])
        self.assertIn("44100 samples against 88200", r["reason"])
        r, _ = self.run_one("exit 0")
        self.assertEqual(r["status"], "incomparable")
        r, text = self.run_one('echo "not yet implemented" >&2; exit 3')
        self.assertEqual(r["status"], "unsupported")
        self.assertIn("not yet implemented", text)

    def test_busy_machine_is_left_alone(self):
        with mock.patch.object(parity, "other_load", return_value=0.9), self.assertRaises(FileNotFoundError):
            self.run_one("exit 0", "--max-load", "0.1", busy=False)

    @unittest.skipUnless(len(parity.bounded(["true"], "200M")) > 1, "needs a systemd user scope")
    def test_memory_limit(self):
        r, _ = self.run_one(f'{sys.executable} -c "x = bytearray(400 << 20)" || exit 9; exec {FFMPEG} "$@"', "--memory", "200M")
        self.assertEqual(r["status"], "failed")


class Matrix(unittest.TestCase):
    def test_full_matrix(self):
        self.assertEqual(len({case.id for case in cases.CASES}), 139)
        self.assertEqual(len(parity.choose(cases.CASES, [], False)), 138)
        self.assertTrue({"short_gop", "long_gop"} <= inputs.recipes().keys())

    def test_every_input_is_defined(self):
        import re
        known = {*inputs.recipes(), *inputs.CUSTOM, "out", "dir", "jobs", "q"}
        for case in cases.CASES:
            used = set(re.findall(r"\{([a-z_0-9]+)\}", json.dumps([case.bm, case.ff, case.jobs])))
            self.assertLessEqual(used | ({case.stdin} if case.stdin else set()), known, case.id)

    def test_expanded_arguments(self):
        with tempfile.TemporaryDirectory() as d:
            args = parity.parser().parse_args(["run", "--blood-media", FFMPEG, "--scratch", d, "--results", d])
            bench = parity.Bench(args)
            bench.quality = 82
            with mock.patch.object(bench.inputs, "path", side_effect=lambda n: pathlib.Path(d) / n):
                for case in cases.CASES:
                    variants = bench.variants(case)
                    for side, variant in variants.items():
                        for step in variant["steps"]:
                            self.assertNotRegex(" ".join(step), r"[{}]", (case.id, side))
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
        for case in cases.CASES:
            self.assertNotIn("-preset", json.dumps(case.ff), case.id)
            self.assertNotIn("-threads", json.dumps(case.ff), case.id)


if __name__ == "__main__":
    unittest.main()
