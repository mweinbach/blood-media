"""Output validation. FFmpeg is the independent decoder; an exit code alone never counts as correct.

A check receives a Ctx with both outputs and returns a dict of metrics, or raises Mismatch when the two
outputs do not represent the same work at the same quality.
"""

import array
import cmath
import hashlib
import json
import math
import operator
import pathlib
import re
import subprocess
import urllib.parse
import xml.etree.ElementTree as ET
from fractions import Fraction
from itertools import pairwise

SIZE_SLACK = 1.03  # blood-media may be at most 3% larger
PSNR_SLACK = 0.1  # dB below FFmpeg on lossy video
SSIM_SLACK = 0.002
SNR_SLACK = 1.0  # dB below FFmpeg on lossy audio, per channel
SPECTRUM_SLACK = 0.5  # dB of extra log-spectral distance on lossy audio, per channel


class Mismatch(Exception):
    def __init__(self, reason, metrics=None):
        super().__init__(reason)
        self.metrics = metrics or {}


class Ctx:
    """Paths and tools for one check. `bm` and `ff` are output directories, `ref` maps input names to paths."""

    def __init__(self, ffmpeg, ffprobe, bm, ff, out, ref, work, cache=None):
        self.ffmpeg, self.ffprobe, self.out, self.ref = ffmpeg, ffprobe, out, ref
        self.dirs = {"bm": pathlib.Path(bm), "ff": pathlib.Path(ff)}
        self.work = pathlib.Path(work)
        self.work.mkdir(parents=True, exist_ok=True)
        # Reference pictures are shared between cases and runs.
        self.cache = pathlib.Path(cache) if cache else self.work / "references"

    def file(self, side, name=None):
        return self.dirs[side] / (name or self.out)

    def run(self, cmd, binary=False, clean=False):
        p = subprocess.run([str(c) for c in cmd], capture_output=True, check=False, timeout=120)
        err = p.stderr.decode(errors="replace")
        if p.returncode or (clean and err.strip()):
            raise Mismatch(f"{pathlib.Path(str(cmd[0])).name} rejected the output: {err.strip()[-300:]}")
        return p.stdout if binary else p.stdout.decode(errors="replace")

    def ff_run(self, *args, **kw):
        return self.run([self.ffmpeg, "-nostdin", "-hide_banner", "-v", "error", *args], **kw)


def need(ok, reason, metrics=None):
    if not ok:
        raise Mismatch(reason, metrics)


def size(path):
    path = pathlib.Path(path)
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file()) if path.is_dir() else path.stat().st_size


def size_check(ctx, m, slack=SIZE_SLACK, out=None):
    b, f = size(ctx.file("bm", out)), size(ctx.file("ff", out))
    m.update(bm_bytes=b, ff_bytes=f, size_ratio=round(b / f, 4))
    need(b <= f * slack, f"output is {b / f:.3f}x FFmpeg's size", m)


# Video


def frames(ctx, path, stream="0:v:0", copy=False, extra=()):
    """[(pts seconds, bytes, md5)] of every decoded frame, or every packet with copy=True."""
    args = [*extra, "-i", path, "-map", stream]
    args += ["-c", "copy"] if copy else ["-fps_mode", "passthrough", "-enc_time_base", "demux"] if ":v" in stream else []
    text = ctx.ff_run(*args, "-f", "framemd5", "-", clean=not copy)
    base, rows = 1.0, []
    for line in text.splitlines():
        if line.startswith("#tb"):
            n, d = line.split()[-1].split("/")
            base = int(n) / int(d)
        elif line and line[0] != "#":
            f = [x.strip() for x in line.split(",")]
            rows.append((int(f[2]) * base, int(f[4]), f[5]))
    return rows


def same_times(b, f, m, tolerance=0.0015):
    m.update(bm_frames=len(b), ff_frames=len(f))
    need(f and len(b) == len(f), f"{len(b)} frames against FFmpeg's {len(f)}", m)
    m["start_offset_s"] = round(b[0][0] - f[0][0], 4)
    worst = max(abs((x[0] - b[0][0]) - (y[0] - f[0][0])) for x, y in zip(b, f, strict=True))
    m["max_time_error_ms"] = round(worst * 1000, 3)
    need(worst <= tolerance, f"timestamps drift by {worst * 1000:.1f} ms", m)


def compare_pictures(ctx, a, b, metric="psnr", pre_a="", pre_b=""):
    """Average PSNR or SSIM between two files, frame n against frame n."""
    graph = (f"[0:v]{pre_a}settb=1/30,setpts=N[a];[1:v]{pre_b}settb=1/30,setpts=N[b];[a][b]{metric}=eof_action=endall")
    p = subprocess.run([ctx.ffmpeg, "-nostdin", "-hide_banner", "-v", "info", "-i", str(a), "-i", str(b), "-lavfi", graph,
                        "-f", "null", "-"], capture_output=True, check=False, text=True, timeout=600)
    hit = re.search(r"average:(\S+)" if metric == "psnr" else r"All:(\S+)", p.stderr)
    need(p.returncode == 0 and hit, f"{metric} failed: {p.stderr.strip()[-300:]}")
    return min(float(hit[1]), 120.0)


def expected_video(compare, count, dimensions):
    """Also verify the recipe itself, even when both outputs agree."""
    def check(ctx):
        m = compare(ctx)
        for side in ("bm", "ff"):
            stream = streams(ctx, ctx.file(side))[0]
            need(m[f"{side}_frames"] == count, f"expected {count} frames", m)
            need((stream["width"], stream["height"]) == dimensions, f"expected dimensions {dimensions}", m)
            n, d = map(int, stream["avg_frame_rate"].split("/"))
            need(d and n == 30 * d, "expected 30 fps", m)
        return m
    return check


def video(min_psnr=None, min_bytes=1):
    """Decoded or filtered pictures: identical, or within min_psnr of FFmpeg's where the operation is not exactly specified."""
    def check(ctx):
        m = {}
        b, f = frames(ctx, ctx.file("bm")), frames(ctx, ctx.file("ff"))
        same_times(b, f, m)
        shape = [(s["width"], s["height"], s["pix_fmt"], s["codec_name"])
                 for s in (streams(ctx, ctx.file(side))[0] for side in ("bm", "ff"))]
        need(shape[0] == shape[1] and b[0][1] == f[0][1] and b[0][1] >= min_bytes, "frame size, format or codec differs", m)
        m["identical_frames"] = sum(x[2] == y[2] for x, y in zip(b, f, strict=True))
        if m["identical_frames"] == len(f):
            return m
        m["psnr_between"] = compare_pictures(ctx, ctx.file("bm"), ctx.file("ff"))
        need(min_psnr is not None, f"{len(f) - m['identical_frames']} of {len(f)} frames differ (must be exact)", m)
        need(m["psnr_between"] >= min_psnr, f"PSNR between outputs is {m['psnr_between']:.1f} dB, below {min_psnr}", m)
        return m
    return check


def video_encode(source, pre="", audio=None, codec=None, slack=SIZE_SLACK):
    """Same frames and times, no more bytes, and no worse PSNR or SSIM against the source."""
    def check(ctx):
        m = {}
        b, f = frames(ctx, ctx.file("bm")), frames(ctx, ctx.file("ff"))
        same_times(b, f, m)
        need(b[0][1] == f[0][1], "frame size or pixel format differs", m)
        if codec:
            m["codec"] = streams(ctx, ctx.file("bm"))[0]["codec_name"]
            need(m["codec"] == codec, f"codec is {m['codec']}, wanted {codec}", m)
        for metric in ("psnr", "ssim"):
            for side in ("bm", "ff"):
                m[f"{side}_{metric}"] = compare_pictures(ctx, ctx.file(side), ctx.ref[source], metric, pre_b=pre)
        if audio == "copy":
            m["audio"] = audio_same()(ctx)
        elif audio:
            m["audio"] = audio_quality(ctx, audio)
        b_size, f_size = size(ctx.file("bm")), size(ctx.file("ff"))
        m.update(bm_bytes=b_size, ff_bytes=f_size, size_ratio=round(b_size / f_size, 4))
        for metric, slack_q in (("psnr", PSNR_SLACK), ("ssim", SSIM_SLACK)):
            need(m[f"bm_{metric}"] >= m[f"ff_{metric}"] - slack_q,
                 f"lower quality: {metric} {m[f'bm_{metric}']:.3f} against {m[f'ff_{metric}']:.3f} at {m['size_ratio']}x size", m)
        size_check(ctx, m, slack)
        return m
    return check


def lossless_video(source, codec, slack=1.05):
    def check(ctx):
        m = {}
        b, f = frames(ctx, ctx.file("bm")), frames(ctx, ctx.file("ff"))
        same_times(b, f, m)
        need([x[2] for x in b] == [x[2] for x in frames(ctx, ctx.ref[source])][:len(b)], "not lossless", m)
        need(streams(ctx, ctx.file("bm"))[0]["codec_name"] == codec, "wrong codec", m)
        size_check(ctx, m, slack)
        return m
    return check


def streams(ctx, path):
    return json.loads(ctx.run([ctx.ffprobe, "-v", "error", "-show_streams", "-of", "json", path]))["streams"]


def still_references(ctx, source, second, fps, pre):
    """Directory of the wanted source frame and its neighbours as PNG, the first index in it and the wanted index."""
    want = 0 if second is None else math.ceil(second * fps - 1e-6)
    first = max(0, want - 2)
    pick = f"select='between(n,{first},{first + 4})'," if second is not None else ""
    with open(ctx.ref[source], "rb") as f:
        digest = hashlib.file_digest(f, "sha256").hexdigest()
    name = hashlib.sha256(f"{digest} {pick} {pre}".encode()).hexdigest()[:16]
    refs = ctx.cache / name
    if not refs.exists():
        part = ctx.work / "refs"
        part.mkdir()
        # High-precision scaling, so that the reference favours neither side.
        ctx.ff_run("-y", "-i", ctx.ref[source], "-vf", f"{pick}{pre}scale=flags={PRECISE},format=rgb24", "-fps_mode", "passthrough",
                   *(["-frames:v", 1] if second is None else []), "-start_number", first, part / "%d.png")
        refs.parent.mkdir(exist_ok=True)
        part.rename(refs)
    return refs, first, want


PRECISE = "bicubic+accurate_rnd+full_chroma_int"


def still(source, second=None, fps=30, pre="", exact=False, slack=1.05):
    """A still has the right size, the right source frame, and no worse quality for its bytes."""
    def score(ctx, side, frame):
        return compare_pictures(ctx, ctx.file(side), frame, pre_a=f"scale=flags={PRECISE},format=rgb24,")

    def check(ctx):
        m = {}
        info = {s: streams(ctx, ctx.file(s))[0] for s in ("bm", "ff")}
        dims = {s: (i["width"], i["height"]) for s, i in info.items()}
        m["dimensions"] = "x".join(map(str, dims["bm"]))
        need(dims["bm"] == dims["ff"], f"{dims['bm']} against {dims['ff']}", m)
        need(info["bm"]["codec_name"] == info["ff"]["codec_name"], "wrong image codec", m)
        refs, first, want = still_references(ctx, source, second, fps, pre)
        for side in ("bm", "ff"):
            scores = {n: score(ctx, side, refs / f"{n}.png") for n in range(first, first + 5) if (refs / f"{n}.png").exists()}
            m[f"{side}_frame"] = max(scores, key=scores.get)
            m[f"{side}_psnr"] = round(scores[want], 3)
        need(m["ff_frame"] == want, f"FFmpeg itself returned frame {m['ff_frame']}, expected {want}", m)
        need(m["bm_frame"] == want, f"wrong frame: not {want} (closest of its neighbours: {m['bm_frame']})", m)
        b, f = size(ctx.file("bm")), size(ctx.file("ff"))
        m.update(bm_bytes=b, ff_bytes=f, size_ratio=round(b / f, 4))
        need(m["bm_psnr"] >= m["ff_psnr"] - (0.05 if exact else 0.15), f"lower quality: PSNR {m['bm_psnr']} against {m['ff_psnr']} at {m['size_ratio']}x size", m)
        size_check(ctx, m, slack)
        return m

    def quality(ctx, side):
        refs, _, want = still_references(ctx, source, second, fps, pre)
        return score(ctx, side, refs / f"{want}.png")
    check.quality = quality
    return check


# Audio


def pcm(ctx, path, stream="0:a:0", extra=(), rate=None):
    """(sample rate, layout, [array per channel]) of the stream decoded to 16 bits by FFmpeg."""
    s = json.loads(ctx.run([ctx.ffprobe, "-v", "error", "-select_streams", "a:0", "-show_entries",
                            "stream=sample_rate,channels,channel_layout,codec_name", "-of", "json", path]))["streams"]
    need(s, f"no audio stream in {path}")
    s = s[0]
    resample = ["-ar", rate] if rate else []
    raw = ctx.ff_run(*extra, "-i", path, "-map", stream, *resample, "-c:a", "pcm_s16le", "-f", "s16le", "-",
                     binary=True, clean=True)
    data = array.array("h", raw)
    n = s["channels"]
    return int(rate or s["sample_rate"]), s, [data[c::n] for c in range(n)]


def lag_of(ref, test, reach=4096, window=8192):
    """Samples by which `test` trails `ref`, found where the reference is loudest.

    Second differences flatten the spectrum: the raw correlation of a steady tone peaks at every period.
    """
    n = min(len(ref), len(test))
    if n <= window + 2 * reach:
        return 0
    starts = range(reach, n - window - reach, max(1, (n - window - 2 * reach) // 24))
    at = max(starts, key=lambda i: math.sumprod(ref[i:i + window:16], ref[i:i + window:16]))
    r, t = (whiten(x) for x in (ref[at:at + window], test[at - reach:at + window + reach]))
    window = len(r)
    return max(range(2 * reach), key=lambda k: math.sumprod(r, t[k:k + window])) - reach


def whiten(x):
    d = list(map(operator.sub, x[1:], x))
    return list(map(operator.sub, d[1:], d))


def busiest(channels):
    """The channel with the most high-frequency energy, where a delay shows most sharply."""
    part = [whiten(x[len(x) // 3:len(x) // 3 + 48000]) for x in channels]
    return max(range(len(part)), key=lambda c: math.sumprod(part[c], part[c]))


def align(ref, test, lag):
    a, b = (ref, test[lag:]) if lag >= 0 else (ref[-lag:], test)
    n = min(len(a), len(b))
    return a[:n], b[:n]


def snr(a, b):
    """Signal-to-error ratio of aligned 16-bit samples, in dB, capped at 120."""
    signal, other, cross = math.sumprod(a, a), math.sumprod(b, b), math.sumprod(a, b)
    error = signal + other - 2 * cross
    return 120.0 if error == 0 else 10 * math.log10(max(signal, 1) / error)


def fft(x):
    n = len(x)
    if n == 1:
        return x
    e, o = fft(x[::2]), fft(x[1::2])
    t = [w * v for w, v in zip(TWIDDLE[n], o, strict=True)]
    return [a + b for a, b in zip(e, t, strict=True)] + [a - b for a, b in zip(e, t, strict=True)]


TWIDDLE = {2 ** k: [cmath.exp(-2j * math.pi * i / 2 ** k) for i in range(2 ** (k - 1))] for k in range(1, 11)}
WINDOW = [0.5 - 0.5 * math.cos(2 * math.pi * i / 1024) for i in range(1024)]
BANDS = [2, 4, 6, 8, 11, 14, 18, 23, 29, 36, 45, 56, 70, 88, 110, 138, 172, 216, 270, 340, 430]


def spectrum_distance(a, b, count=60):
    """Mean log-spectral distance in dB over about 20 critical bands: catches lost bands that waveform SNR hides."""
    total, used = 0.0, 0
    for at in range(0, len(a) - 1024, max(1, (len(a) - 1024) // count)):
        x = a[at:at + 1024]
        if math.sumprod(x, x) < 1024 * 30 * 30:
            continue
        # Two real frames in one complex transform.
        z = fft([complex(p * w, q * w) for p, q, w in zip(x, b[at:at + 1024], WINDOW, strict=True)])
        d = 0.0
        for lo, hi in pairwise(BANDS):
            ea = sum(abs(z[k] + z[-k].conjugate()) ** 2 for k in range(lo, hi)) / 4
            eb = sum(abs(z[k] - z[-k].conjugate()) ** 2 for k in range(lo, hi)) / 4
            floor = 3e5 * (hi - lo)  # around -70 dBFS: below this a difference is inaudible
            d += (10 * math.log10((ea + floor) / (eb + floor))) ** 2
        total += math.sqrt(d / (len(BANDS) - 1))
        used += 1
    return total / used if used else 0.0


def channel_map(ref, out):
    """Index of the reference channel each output channel correlates with most."""
    result = []
    for o in out:
        eo = math.sumprod(o, o) or 1
        result.append(max(range(len(ref)), key=lambda c: abs(math.sumprod(ref[c], o)) / math.sqrt((math.sumprod(ref[c], ref[c]) or 1) * eo)))
    return result


def audio_same(min_snr=None, length_slack=0, stream="0:a:0", out=None):
    """Decoded audio equals FFmpeg's. Exact when min_snr is None, otherwise per-channel SNR between the two."""
    def check(ctx):
        rate, bs, b = pcm(ctx, ctx.file("bm", out), stream)
        frate, fs, f = pcm(ctx, ctx.file("ff", out), stream)
        m = {"bm_samples": len(b[0]), "ff_samples": len(f[0]), "layout": bs.get("channel_layout"), "rate": rate}
        need(bs["codec_name"] == fs["codec_name"], "audio codec differs", m)
        need(len(b[0]) and len(f[0]), "empty audio", m)
        need((rate, len(b)) == (frate, len(f)), f"{rate} Hz x{len(b)} against {frate} Hz x{len(f)}", m)
        pick = busiest(f)
        m["lag"] = 0 if min_snr is None else lag_of(f[pick], b[pick])
        need(abs(m["lag"]) <= length_slack, f"audio is shifted by {m['lag']} samples", m)
        need(abs(len(b[0]) - len(f[0])) <= length_slack, f"{len(b[0])} samples against {len(f[0])}", m)
        pairs = [align(y, x, m["lag"]) for x, y in zip(b, f, strict=True)]
        m["snr_between"] = [round(snr(*p), 1) for p in pairs]
        m["max_lsb"] = [max(map(abs, map(operator.sub, *p)), default=0) for p in pairs]
        if min_snr is None:
            need(max(m["max_lsb"]) == 0, f"samples differ by up to {max(m['max_lsb'])} LSB (must be exact)", m)
        else:
            need(min(m["snr_between"]) >= min_snr, f"SNR between outputs {min(m['snr_between'])} dB, below {min_snr}", m)
        return m
    return check


def audio_decode(source, min_snr, length_slack, oracle=None):
    """A lossy decoder. Close to FFmpeg's, or else no further from the truth than FFmpeg's.

    AC-3 fills empty bins with free-running dither and FFmpeg's own Opus decoder resamples SILK its own way, so two
    right decoders can differ. `oracle` is an FFmpeg decoder that is the reference implementation (libopus). Without
    one, both are held against the uncompressed original.
    """
    def check(ctx):
        try:
            return audio_same(min_snr, length_slack)(ctx)
        except Mismatch as e:
            m = e.metrics
            if "snr_between" not in m:
                raise
        if oracle:
            encoded, decoder = oracle
            truth = ctx.work / "oracle.wav"
            ctx.ff_run("-y", "-c:a", decoder, "-i", ctx.ref[encoded], "-c:a", "pcm_s16le", truth)
        else:
            truth = ctx.ref[source]
        ref = pcm(ctx, truth)[2]
        for side in ("bm", "ff"):
            channels = pcm(ctx, ctx.file(side))[2]
            pick = busiest(ref)
            lag = lag_of(ref[pick], channels[pick])
            m[f"{side}_snr"] = [round(snr(*align(r, x, lag)), 2) for r, x in zip(ref, channels, strict=True)]
        need(all(b >= f - 0.1 for b, f in zip(m["bm_snr"], m["ff_snr"], strict=True)), f"further from the truth: SNR {m['bm_snr']} against {m['ff_snr']} dB", m)
        return m
    return check


def audio_quality(ctx, source, out=None):
    """Both sides against the uncompressed source: channels, order, delay, SNR and spectrum."""
    outs = {s: pcm(ctx, ctx.file(s, out)) for s in ("bm", "ff")}
    rate, _, ref = pcm(ctx, source, rate=outs["ff"][0])
    m = {"rate": outs["bm"][0], "layout": outs["bm"][1].get("channel_layout"), "codec": outs["bm"][1]["codec_name"]}
    need(outs["bm"][0] == outs["ff"][0], "sample rate differs", m)
    need(len(outs["bm"][2]) == len(outs["ff"][2]), "channel count differs", m)
    need(outs["bm"][1].get("channel_layout") == outs["ff"][1].get("channel_layout"), "channel layout differs", m)
    need(m["codec"] == outs["ff"][1]["codec_name"], f"codec is {m['codec']}", m)
    if len(ref) != len(outs["ff"][2]):
        # A downmix has no uncompressed original, so FFmpeg's own downmix of the source stands in.
        ref = pcm_mix(ctx, source, len(outs["ff"][2]), rate)
    pick = busiest(ref)
    for side, (_, _, channels) in outs.items():
        lag = lag_of(ref[pick], channels[pick])
        pairs = [align(r, x, lag) for r, x in zip(ref, channels, strict=True)]
        m[f"{side}_lag"] = lag
        m[f"{side}_snr"] = [round(snr(*p), 2) for p in pairs]
        m[f"{side}_spectrum_db"] = [round(spectrum_distance(*p), 3) for p in pairs]
        m[f"{side}_samples"] = len(channels[0])
        mapping = channel_map([p[0][::1] for p in pairs], [p[1] for p in pairs])
        need(mapping == list(range(len(ref))), f"{side} channel order is {mapping}", m)
    need(abs(m["bm_lag"] - m["ff_lag"]) <= 2048, "excessive encoder delay", m)
    need(abs(m["bm_samples"] - m["ff_samples"]) <= 4096, "encoded duration differs", m)
    covered = len(outs["bm"][2][0]) - m["bm_lag"]
    need(covered >= min(len(ref[0]), len(outs["ff"][2][0]) - m["ff_lag"]) - 2048, "audio is cut short", m)
    for c, (b, f) in enumerate(zip(m["bm_snr"], m["ff_snr"], strict=True)):
        need(b >= f - SNR_SLACK, f"lower quality: channel {c} SNR {b} dB against {f} dB", m)
    for c, (b, f) in enumerate(zip(m["bm_spectrum_db"], m["ff_spectrum_db"], strict=True)):
        need(b <= f + SPECTRUM_SLACK, f"lower quality: channel {c} spectrum is {b} dB off against {f} dB", m)
    return m


def pcm_mix(ctx, source, channels, rate):
    # In float, as for a float encoder: FFmpeg scales a downmix to 16 bits down so that it can never clip.
    layout = {1: "mono", 2: "stereo"}[channels]
    raw = ctx.ff_run("-i", source, "-map", "0:a:0", "-af", f"aformat=sample_fmts=fltp:channel_layouts={layout}", "-ar", rate, "-c:a", "pcm_s16le", "-f", "s16le", "-", binary=True)
    data = array.array("h", raw)
    return [data[c::channels] for c in range(channels)]


def audio_encode(source, slack=SIZE_SLACK):
    def check(ctx):
        m = {"size_ratio": round(size(ctx.file("bm")) / size(ctx.file("ff")), 4)}
        try:
            m.update(audio_quality(ctx, ctx.ref[source]))
        except Mismatch as e:
            raise Mismatch(str(e), {**m, **e.metrics}) from None
        size_check(ctx, m, slack)
        return m
    return check


def lossless_audio(source, slack=SIZE_SLACK, codec=None):
    def check(ctx):
        m = audio_same()(ctx)
        ref = pcm(ctx, ctx.ref[source])[2]
        need(pcm(ctx, ctx.file("bm"))[2] == ref, "not lossless", m)
        if codec:
            got = streams(ctx, ctx.file("bm"))[0]["codec_name"]
            need(got == codec, f"codec is {got}, wanted {codec}", m)
        size_check(ctx, m, slack)
        return m
    return check


def signal_stats(stats_tolerance=0.3, length_slack=2400):
    """For filters with no exact definition (limiters, time stretch): same length, level and spectrum as FFmpeg's."""
    def check(ctx):
        rate, _, b = pcm(ctx, ctx.file("bm"))
        frate, _, f = pcm(ctx, ctx.file("ff"))
        m = {"bm_samples": len(b[0]), "ff_samples": len(f[0])}
        need((rate, len(b)) == (frate, len(f)), "rate or channel count differs", m)
        need(abs(len(b[0]) - len(f[0])) <= length_slack, f"{len(b[0])} samples against {len(f[0])}", m)
        level = [10 * math.log10(max(1, math.sumprod(x, x)) / max(1, math.sumprod(y, y)) * len(y) / len(x)) for x, y in zip(b, f, strict=True)]
        m["level_difference_db"] = [round(x, 2) for x in level]
        n = min(len(b[0]), len(f[0]))
        m["spectrum_db"] = [round(spectrum_distance(y[:n], x[:n]), 2) for x, y in zip(b, f, strict=True)]
        need(max(m["spectrum_db"]) <= 6, "spectrum differs by more than 6 dB", m)
        need(max(map(abs, level)) <= stats_tolerance, f"level differs by {max(map(abs, level)):.2f} dB", m)
        return m
    return check


# Containers


def remux(out=None, tolerance=0.0015, kinds=("v", "a")):
    """Same streams, packet counts, times and elementary data as FFmpeg's copy, decodable without a complaint."""
    def check(ctx):
        m = {}
        info = {s: streams(ctx, ctx.file(s, out)) for s in ("bm", "ff")}
        shape = {s: sorted((x["codec_type"], x.get("codec_name", "unknown " + x["codec_tag_string"])) for x in i) for s, i in info.items()}
        m["streams"] = [c for _, c in shape["bm"]]
        need(shape["bm"] == shape["ff"], f"streams {shape['bm']} against {shape['ff']}", m)
        framing = {s: [x["is_avc"] for x in i if "is_avc" in x] for s, i in info.items()}
        need(framing["bm"] == framing["ff"], "H.264 samples are Annex-B with no avcC, which this container does not allow", m)
        starts = {}
        for kind in kinds:
            if not any(x["codec_type"][0] == kind for x in info["ff"]):
                continue
            sel = f"0:{kind}:0"
            b, f = frames(ctx, ctx.file("bm", out), sel, copy=True), frames(ctx, ctx.file("ff", out), sel, copy=True)
            sub = m.setdefault(kind, {})
            same_times(b, f, sub, tolerance)
            starts[kind] = b[0][0] - f[0][0]
            sub["identical_packets"] = sum(x[2] == y[2] for x, y in zip(b, f, strict=True))
            if sub["identical_packets"] != len(f):
                # Parameter-set placement may differ between muxers. The decoded result may not.
                b, f = frames(ctx, ctx.file("bm", out), sel), frames(ctx, ctx.file("ff", out), sel)
                need([x[2] for x in b] == [x[2] for x in f], f"decoded {kind} differs from FFmpeg's copy", m)
                sub["decoded_identical"] = True
        if len(starts) == 2:
            m["av_sync_shift_ms"] = round((starts["v"] - starts["a"]) * 1000, 2)
            need(abs(m["av_sync_shift_ms"]) <= 25, f"audio and video shifted by {m['av_sync_shift_ms']} ms", m)
        size_check(ctx, m, out=out)
        return m
    return check


def clip(start, duration):
    """A stream-copied cut. It starts at the same picture as FFmpeg's and holds the requested span, give or take a reorder delay."""
    def check(ctx):
        m = {"requested_s": [start, duration]}
        b, f = frames(ctx, ctx.file("bm"), copy=True), frames(ctx, ctx.file("ff"), copy=True)
        m.update(bm_frames=len(b), ff_frames=len(f))
        need(b and abs(len(b) - len(f)) <= 3, f"{len(b)} frames against FFmpeg's {len(f)}", m)
        n = min(len(b), len(f)) - 3
        same = [(x[2], y[2]) for x, y in zip(frames(ctx, ctx.file("bm")), frames(ctx, ctx.file("ff")), strict=False)][:n]
        need(n > 0 and len(same) == n and all(x == y for x, y in same), "starts at a different picture", m)
        m["audio"] = audio_same(60, length_slack=4096)(ctx)
        return m
    return check


# Segmented output


def playlist(path):
    segments, tags = [], {}
    for line in pathlib.Path(path).read_text().splitlines():
        if line.startswith("#EXTINF:"):
            segments.append([float(line[8:].split(",")[0]), None])
        elif line.startswith("#") and ":" in line:
            k, v = line.split(":", 1)
            tags[k] = v
        elif line and line[0] != "#":
            segments[-1][1] = line
    return segments, tags


def hls(audio=None, name="index.m3u8", window=False):
    """Segments cut at the same times, all present, video bit-identical, audio copied or no worse than FFmpeg's encode."""
    def check(ctx):
        m = {}
        lists = {s: playlist(ctx.file(s, name)) for s in ("bm", "ff")}
        cuts = {s: [d for d, _ in v[0]] for s, v in lists.items()}
        m.update(bm_segments=len(cuts["bm"]), ff_segments=len(cuts["ff"]))
        need(len(cuts["bm"]) == len(cuts["ff"]), f"{len(cuts['bm'])} segments against {len(cuts['ff'])}", m)
        for _, uri in lists["bm"][0]:
            p = ctx.file("bm", name).parent / urllib.parse.unquote(uri)
            need(p.is_file() and p.stat().st_size, f"missing segment {uri}", m)
        m["max_cut_error_ms"] = round(1000 * max(abs(x - y) for x, y in zip(cuts["bm"], cuts["ff"], strict=True)), 1)
        need(m["max_cut_error_ms"] <= 50, f"segment lengths differ by {m['max_cut_error_ms']} ms", m)
        target = float(lists["bm"][1]["#EXT-X-TARGETDURATION"])
        need(all(round(d) <= target for d in cuts["bm"]), "EXT-X-TARGETDURATION is too small", m)
        ended = {s: "#EXT-X-ENDLIST" in ctx.file(s, name).read_text() for s in ("bm", "ff")}
        # An open playlist would also leave the decoder below waiting for more.
        need(ended["bm"] == ended["ff"], f"EXT-X-ENDLIST {'missing' if ended['ff'] else 'added'} once the input ended", m)
        if not ended["ff"]:
            for s in ("bm", "ff"):
                with ctx.file(s, name).open("a") as f:
                    f.write("#EXT-X-ENDLIST\n")
        b, f = (frames(ctx, ctx.file(s, name)) for s in ("bm", "ff"))
        same_times(b, f, m)
        need([x[2] for x in b] == [x[2] for x in f], "decoded video differs from FFmpeg's copy", m)
        if audio == "copy":
            a = {s: frames(ctx, ctx.file(s, name), "0:a:0") for s in ("bm", "ff")}
            same_times(a["bm"], a["ff"], m.setdefault("audio", {}))
            need([x[2] for x in a["bm"]] == [x[2] for x in a["ff"]], "decoded audio differs from FFmpeg's copy", m)
        elif audio:
            m["audio"] = audio_quality(ctx, ctx.ref[audio], name)
        m.update({f"{s}_bytes": size(ctx.dirs[s]) for s in ("bm", "ff")})
        m["size_ratio"] = round(m["bm_bytes"] / m["ff_bytes"], 4)
        need(m["size_ratio"] <= SIZE_SLACK, f"output is {m['size_ratio']}x FFmpeg's size", m)
        return m
    return check


def dash(audio=None, name="manifest.mpd"):
    """The manifest parses, and each representation's init plus media segments decodes to the right pictures and sound."""
    def check(ctx):
        m, joined = {}, {}
        for side in ("bm", "ff"):
            root = ET.parse(ctx.file(side, name)).getroot()
            need(root.tag.endswith("MPD"), "not a DASH manifest")
            m[f"{side}_representations"] = sum(e.tag.endswith("Representation") for e in root.iter())
            for i in (0, 1):
                parts = [ctx.file(side, f"init-stream{i}.m4s"), *sorted(ctx.dirs[side].glob(f"chunk-stream{i}-*.m4s"))]
                need(len(parts) > 1 and parts[0].exists(), f"{side}: representation {i} has no segments", m)
                m[f"{side}_segments_{i}"] = len(parts) - 1
                joined[side, i] = ctx.work / f"{side}-{i}.mp4"
                joined[side, i].write_bytes(b"".join(p.read_bytes() for p in parts))
        need(m["bm_representations"] == m["ff_representations"], "representation count differs", m)
        need(m["bm_segments_0"] == m["ff_segments_0"], "video segment count differs", m)
        b, f = frames(ctx, joined["bm", 0]), frames(ctx, joined["ff", 0])
        same_times(b, f, m)
        need([x[2] for x in b] == [x[2] for x in f], "decoded video differs from FFmpeg's copy", m)
        if audio:
            pair = Ctx(ctx.ffmpeg, ctx.ffprobe, ctx.work, ctx.work, None, ctx.ref, ctx.work)
            pair.file = lambda side, _=None: joined[side, 1]
            m["audio"] = audio_quality(pair, ctx.ref[audio])
        else:
            a = {s: frames(ctx, joined[s, 1], "0:a:0") for s in ("bm", "ff")}
            same_times(a["bm"], a["ff"], m.setdefault("audio", {}))
            need([x[2] for x in a["bm"]] == [x[2] for x in a["ff"]], "decoded audio differs", m)
        m.update({f"{s}_bytes": size(ctx.dirs[s]) for s in ("bm", "ff")})
        m["size_ratio"] = round(m["bm_bytes"] / m["ff_bytes"], 4)
        need(m["size_ratio"] <= SIZE_SLACK, f"output is {m['size_ratio']}x FFmpeg's size", m)
        return m
    return check


def cues(text):
    """[(start, end, text)] of an SRT or WebVTT document."""
    found = []
    for block in re.split(r"\r?\n\r?\n", text):
        hit = re.search(r"(?:(\d+):)?(\d+):(\d+)[.,](\d+) --> (?:(\d+):)?(\d+):(\d+)[.,](\d+)[^\n]*\n(.*)", block, re.DOTALL)
        if hit:
            g = hit.groups()
            t = [int(g[i] or 0) * 3600 + int(g[i + 1]) * 60 + int(g[i + 2]) + int(g[i + 3]) / 1000 for i in (0, 4)]
            body = re.sub(r"<[^>]+>|\{[^}]*\}|\\h", " ", g[8]).replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
            found.append((*t, " ".join(body.split())))
    return found


def captions(expected):
    """HLS as usual, plus every authored CTA-608 cue on both sides within two frames of its time."""
    def check(ctx):
        m = hls("copy")(ctx)
        # blood-media publishes a WebVTT rendition in segments; a cue that spans a cut repeats in the next one.
        vtts = sorted(p for p in ctx.dirs["bm"].rglob("*.vtt"))
        need(vtts, "no WebVTT captions were published", m)
        merged = {}
        for p in vtts:
            for a, z, text in cues(p.read_text()):
                at = merged.setdefault(text, [a, z])
                at[0], at[1] = min(at[0], a), max(at[1], z)
        ff = {t: (a, z) for a, z, t in cues(ctx.file("ff", "captions.vtt").read_text())}
        m.update(bm_cues=len(merged), ff_cues=len(ff))
        for _, _, text in expected:
            for side, got in (("bm", merged), ("ff", ff)):
                need(text in got, f"{side} lost the cue {text!r}", m)
        shift = {side: got[expected[0][2]][0] - expected[0][0] for side, got in (("bm", merged), ("ff", ff))}
        worst = max(abs(got[t][i] - target - shift[side])
                    for side, got in (("bm", merged), ("ff", ff))
                    for a, z, t in expected for i, target in enumerate((a, z)))
        m.update(cue_shift_s={k: round(v, 3) for k, v in shift.items()}, max_cue_error_ms=round(worst * 1000, 1))
        need(worst <= 0.07, f"cue times drift by {worst * 1000:.0f} ms", m)
        return m
    return check


def subtitles(ctx):
    b, f = (cues(ctx.file(s).read_text()) for s in ("bm", "ff"))
    m = {"bm_cues": len(b), "ff_cues": len(f)}
    need(f and b == f, "cues differ from FFmpeg's", m)
    return m


# Analysis


def probe(ctx):
    """The stream facts a caller acts on must agree with ffprobe."""
    b = json.loads(ctx.file("bm", "stdout").read_text())
    if "results" in b:
        b = b["results"][0]["media"]
    f = json.loads(ctx.file("ff", "stdout").read_text())
    m = {"streams": len(b["streams"])}
    need(len(b["streams"]) == len(f["streams"]), "stream count differs", m)
    for x, y in zip(sorted(b["streams"], key=lambda s: s["codec_type"]), sorted(f["streams"], key=lambda s: s["codec_type"]), strict=True):
        for key in ("codec_type", "codec_name", "width", "height", "channels", "sample_rate"):
            if y.get(key) is not None:
                need(str(x.get(key)) == str(y[key]), f"{key} is {x.get(key)}, ffprobe says {y[key]}", m)
        if y["codec_type"] == "video":
            n, d = map(int, y["avg_frame_rate"].split("/"))
            if d:
                value = x.get("avg_frame_rate") or x.get("fps")
                need(value and value != "0/0", "missing video frame rate", m)
                m["fps"] = float(Fraction(value))
                need(abs(m["fps"] - n / d) < 0.02, f"fps is {value}, ffprobe says {n / d}", m)
    want = float(f["format"].get("duration") or 0)
    got = (b["format"].get("duration_us") or 0) / 1e6 or float(b["format"].get("duration") or 0)
    m["duration_s"], m["ffprobe_duration_s"] = got, want
    need(abs(got - want) <= 0.1, f"duration is {got} s, ffprobe says {want} s", m)
    return m


def loudness_integrated(ctx):
    b = json.loads(ctx.file("bm", "stdout").read_text())["loudness"]
    text = ctx.file("ff", "stderr").read_text().rsplit("Summary:", 1)[-1]
    f = {k: float(re.search(rf"{k}:\s+(\S+)", text)[1]) for k in ("I", "LRA", "Peak")}
    m = {"bm": [b["integrated_lufs"], b["loudness_range_lu"], b["true_peak_dbtp"]], "ff": list(f.values())}
    need(abs(b["integrated_lufs"] - f["I"]) <= 0.11, "integrated loudness differs", m)
    need(abs(b["loudness_range_lu"] - f["LRA"]) <= 0.3, "loudness range differs", m)
    need(abs(b["true_peak_dbtp"] - f["Peak"]) <= 0.3, "true peak differs", m)
    return m


def loudness_curve(ctx):
    def rows(side):
        text = ctx.file(side, "stdout").read_text()
        times = [float(x) for x in re.findall(r"pts_time:(\S+)", text)]
        levels = [max(-120.0, float(x)) for x in re.findall(r"RMS_level=(\S+)", text)]
        return list(zip(times, levels, strict=True))
    b, f = rows("bm"), rows("ff")
    m = {"bm_windows": len(b), "ff_windows": len(f)}
    # The last window may be partial on one side only.
    need(f and abs(len(b) - len(f)) <= 1, f"{len(b)} windows against {len(f)}", m)
    m["max_db_error"] = round(max(abs(x[1] - y[1]) for x, y in zip(b[:-1], f[:-1], strict=False)), 3)
    m["max_time_error_ms"] = round(1000 * max(abs(x[0] - y[0]) for x, y in zip(b, f, strict=False)), 2)
    need(m["max_time_error_ms"] <= 1.5, f"window times differ by {m['max_time_error_ms']} ms", m)
    need(m["max_db_error"] <= 0.2, f"levels differ by {m['max_db_error']} dB", m)
    return m


def digest(ctx):
    """framemd5: same packets with the same hash. Header comments and column padding are free."""
    def rows(side):
        out = []
        for line in ctx.file(side, "stdout").read_text().splitlines():
            if line and line[0] != "#":
                f = [x.strip() for x in line.split(",")]
                out.append((f[0], f[2], f[4], f[5]))
        return sorted(out)
    b, f = rows("bm"), rows("ff")
    m = {"rows": len(b)}
    need(f and b == f, f"packet digests differ ({len(b)} rows against {len(f)})", m)
    return m


def every(**parts):
    """Several outputs from one workload, each with its own check: name='file' -> (path, check)."""
    def check(ctx):
        m = {}
        jobs = json.loads(ctx.file("bm", "stdout").read_text())["results"]
        need(len(jobs) == len(parts) and all(job["ok"] for job in jobs), "incomplete batch", m)
        for label, (out, one) in parts.items():
            sub = Ctx(ctx.ffmpeg, ctx.ffprobe, ctx.dirs["bm"], ctx.dirs["ff"], out, ctx.ref, ctx.work / label, ctx.cache)
            try:
                m[label] = one(sub)
            except Mismatch as e:
                raise Mismatch(f"{label}: {e}", {**m, label: e.metrics}) from None
        return m
    return check


def lowest_equal(quality, floor, low=50, high=98):
    """The smallest encoder setting whose measured quality reaches the floor, or None when even the highest does not."""
    if quality(high) < floor:
        return None
    while low < high:
        mid = (low + high) // 2
        low, high = (low, mid) if quality(mid) >= floor else (mid + 1, high)
    return high
