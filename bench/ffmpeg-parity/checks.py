"""Output validation. FFmpeg is the independent decoder; an exit code alone never counts as correct.

A check receives a Ctx with both outputs and returns a dict of metrics, or raises Mismatch when the two
outputs do not represent the same work at the same quality.
"""

import array
import cmath
import contextlib
import functools
import hashlib
import json
import math
import operator
import os
import pathlib
import re
import select
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import urllib.parse
import xml.etree.ElementTree as ET
from fractions import Fraction
from itertools import count, pairwise

SIZE_SLACK = 1.03  # blood-media may be at most 3% larger
PSNR_SLACK = 0.1  # dB below FFmpeg on lossy video
SSIM_SLACK = 0.002
SNR_SLACK = 1.0  # dB below FFmpeg on lossy audio, per channel
SPECTRUM_SLACK = 0.5  # dB of extra log-spectral distance on lossy audio, per channel
STDIO_FILES = frozenset({"stdout", "stderr"})
CHUNK_BYTES = 65536
_TMP_SEQ = count()
_YUV_SETPARAMS = "setparams=range=tv:colorspace=bt709"


class Mismatch(Exception):
    def __init__(self, reason, metrics=None):
        super().__init__(reason)
        self.metrics = metrics or {}


@functools.lru_cache(maxsize=None)
def _cached_sha256(path, mtime_ns, byte_size):
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def file_sha256(path):
    p = pathlib.Path(path)
    st = p.stat()
    return _cached_sha256(str(p), st.st_mtime_ns, st.st_size)


@functools.lru_cache(maxsize=None)
def probe_ffmpeg(ffmpeg):
    """Probe cross-version FFmpeg CLI and filter flags (3.4 through master)."""
    exe = str(ffmpeg)
    base = [exe, "-nostdin", "-hide_banner", "-v", "error",
            "-f", "rawvideo", "-s", "16x16", "-pix_fmt", "yuv420p", "-i", "/dev/zero", "-frames:v", "1"]

    def ok(*extra):
        try:
            return subprocess.run([*base, *extra, "-f", "null", "-"],
                                  stdin=subprocess.DEVNULL, capture_output=True, check=False, timeout=30).returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    if ok("-fps_mode", "passthrough", "-enc_time_base", "demux", "-vf", _YUV_SETPARAMS):
        fps_mode, enc_time_base, has_setparams = "-fps_mode", "demux", True
    else:
        fps_mode = "-fps_mode" if ok("-fps_mode", "passthrough") else "-vsync"
        enc_time_base = "demux" if ok("-enc_time_base", "demux") else "-1"
        has_setparams = ok("-vf", _YUV_SETPARAMS)

    try:
        dec = subprocess.run([exe, "-nostdin", "-hide_banner", "-decoders"],
                             stdin=subprocess.DEVNULL, capture_output=True, check=False, text=True, timeout=30)
        has_dav1d = dec.returncode == 0 and bool(re.search(r"^\s*V\S+\s+libdav1d\b", dec.stdout, re.MULTILINE))
    except (OSError, subprocess.SubprocessError):
        has_dav1d = False

    return {
        "fps_mode": fps_mode,
        "enc_time_base": enc_time_base,
        "setparams": has_setparams,
        "libdav1d": has_dav1d,
    }


class Ctx:
    """Paths and tools for one check. `bm` and `ff` are output directories, `ref` maps input names to paths."""

    def __init__(self, ffmpeg, ffprobe, bm, ff, out, ref, work, cache=None, ffmpeg_sha=None):
        self.ffmpeg, self.ffprobe, self.out, self.ref = ffmpeg, ffprobe, out, ref
        self.ffmpeg_sha = ffmpeg_sha
        self.dirs = {"bm": pathlib.Path(bm), "ff": pathlib.Path(ff)}
        self.work = pathlib.Path(work)
        self.work.mkdir(parents=True, exist_ok=True)
        # Reference pictures are shared between cases and runs.
        self.cache = pathlib.Path(cache) if cache else self.work / "references"

    @property
    def ffmpeg_id(self):
        if not self.ffmpeg_sha:
            self.ffmpeg_sha = file_sha256(self.ffmpeg)
        return self.ffmpeg_sha

    @property
    def caps(self):
        return probe_ffmpeg(self.ffmpeg)

    def file(self, side, name=None):
        return self.dirs[side] / (name or self.out)

    def run(self, cmd, binary=False, clean=False):
        p = subprocess.run([str(c) for c in cmd], stdin=subprocess.DEVNULL, capture_output=True, check=False, timeout=120)
        err = p.stderr.decode(errors="replace")
        if p.returncode or (clean and err.strip()):
            raise Mismatch(f"{pathlib.Path(str(cmd[0])).name} rejected the output: {err.strip()[-300:]}")
        return p.stdout if binary else p.stdout.decode(errors="replace")

    def ff_run(self, *args, **kw):
        return self.run([self.ffmpeg, "-nostdin", "-hide_banner", "-v", "error", *args], **kw)

    def ff_stream_sha256(self, *args, clean=False, timeout=180):
        """Stream FFmpeg stdout in 64 KiB chunks into SHA-256 so parent RSS stays flat across posix_spawn/vfork."""
        cmd = [str(c) for c in (self.ffmpeg, "-nostdin", "-hide_banner", "-v", "error", *args)]
        digest = hashlib.sha256()
        total = 0
        deadline = time.monotonic() + timeout
        with tempfile.TemporaryFile() as ef:
            p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=ef)
            assert p.stdout is not None
            fd = p.stdout.fileno()
            try:
                while True:
                    rem = deadline - time.monotonic()
                    if rem <= 0 or not select.select([fd], [], [], rem)[0]:
                        raise subprocess.TimeoutExpired(cmd, timeout)
                    chunk = os.read(fd, CHUNK_BYTES)
                    if not chunk:
                        break
                    digest.update(chunk)
                    total += len(chunk)
                p.stdout.close()
                rc = p.wait(timeout=max(1.0, deadline - time.monotonic()))
            except BaseException:
                p.kill()
                p.wait()
                raise
            ef.seek(0)
            err = ef.read(8192).decode(errors="replace")
        if rc or (clean and err.strip()):
            raise Mismatch(f"{pathlib.Path(cmd[0]).name} rejected the output: {err.strip()[-300:]}")
        return total, digest.hexdigest()

    def ff_to_file(self, *args, clean=False, timeout=180):
        """Run FFmpeg writing directly to an output file without buffering stdout or stderr in Python memory."""
        cmd = [str(c) for c in (self.ffmpeg, "-nostdin", "-hide_banner", "-v", "error", *args)]
        with tempfile.TemporaryFile() as ef:
            p = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=ef,
                               check=False, timeout=timeout)
            ef.seek(0)
            err = ef.read(8192).decode(errors="replace")
        if p.returncode or (clean and err.strip()):
            raise Mismatch(f"{pathlib.Path(cmd[0]).name} rejected the output: {err.strip()[-300:]}")


def need(ok, reason, metrics=None):
    if not ok:
        raise Mismatch(reason, metrics)


def size(path, ignore=STDIO_FILES):
    """File byte size, or recursive directory byte size excluding top-level stdout/stderr capture files."""
    path = pathlib.Path(path)
    if not path.is_dir():
        return path.stat().st_size
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file() and not (p.parent == path and p.name in ignore))


def size_check(ctx, m, slack=SIZE_SLACK, out=None):
    b, f = size(ctx.file("bm", out)), size(ctx.file("ff", out))
    m.update(bm_bytes=b, ff_bytes=f)
    need(f > 0, "FFmpeg output is empty", m)
    m["size_ratio"] = round(b / f, 4)
    need(b <= f * slack, f"output is {b / f:.3f}x FFmpeg's size", m)


# Video


def frames(ctx, path, stream="0:v:0", copy=False, extra=()):
    """[(pts seconds, bytes, md5)] of every decoded frame, or every packet with copy=True."""
    args = [*extra, "-i", path, "-map", stream]
    if copy:
        args += ["-c", "copy"]
    elif ":v" in stream:
        caps = ctx.caps
        args += [caps["fps_mode"], "passthrough", "-enc_time_base", caps["enc_time_base"]]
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


def _is_yuv_pix_fmt(fmt):
    return bool(fmt) and fmt.startswith(("yuv", "nv12", "nv21", "p010", "p016", "yuyv", "uyvy", "yvyu")) and not fmt.startswith("yuvj")


def _can_normalize_yuv(ctx, sa, sb, pre_a, pre_b):
    if not ctx.caps["setparams"]:
        return False
    ranges = set()
    for info, pre in ((sa, pre_a), (sb, pre_b)):
        fmts = re.findall(r"\bformat=([a-z0-9_]+)", pre)
        if fmts:
            if not _is_yuv_pix_fmt(fmts[-1]):
                return False
            continue
        if not _is_yuv_pix_fmt(info.get("pix_fmt")):
            return False
        ranges.add(info.get("color_range", "unknown"))
    # Never mask an explicit full-range (pc) vs tv/unknown mismatch (e.g. JPEG/JFIF tv->pc bugs).
    return not ("pc" in ranges and ranges != {"pc"})


def compare_pictures(ctx, a, b, metric="psnr", pre_a="", pre_b="", normalize_yuv=None):
    """Average PSNR or SSIM between two files, frame n against frame n."""
    if normalize_yuv is None:
        fmts_a = re.findall(r"\bformat=([a-z0-9_]+)", pre_a)
        fmts_b = re.findall(r"\bformat=([a-z0-9_]+)", pre_b)
        if (fmts_a and not _is_yuv_pix_fmt(fmts_a[-1])) or (fmts_b and not _is_yuv_pix_fmt(fmts_b[-1])):
            use_sp = False
        elif not ctx.caps["setparams"]:
            use_sp = False
        else:
            sa = {} if fmts_a else _video_stream(ctx, a)
            sb = {} if fmts_b else _video_stream(ctx, b)
            use_sp = _can_normalize_yuv(ctx, sa, sb, pre_a, pre_b)
    else:
        use_sp = bool(normalize_yuv) and ctx.caps["setparams"]
    # Match VUI tags on YUV comparisons so FFmpeg 9.1+ does not auto-insert a bogus range/matrix auto_scale.
    sp = f"{_YUV_SETPARAMS}," if use_sp else ""
    graph = f"[0:v]{pre_a}{sp}settb=1/30,setpts=N[a];[1:v]{pre_b}{sp}settb=1/30,setpts=N[b];[a][b]{metric}=eof_action=endall"
    p = subprocess.run([ctx.ffmpeg, "-nostdin", "-hide_banner", "-v", "info", "-i", str(a), "-i", str(b), "-lavfi", graph,
                        "-f", "null", "-"], stdin=subprocess.DEVNULL, capture_output=True, check=False, text=True, timeout=600)
    hit = re.search(r"average:(\S+)" if metric == "psnr" else r"All:(\S+)", p.stderr)
    need(p.returncode == 0 and hit, f"{metric} failed: {p.stderr.strip()[-300:]}")
    return min(float(hit[1]), 120.0)


def expected_video(compare, count, dimensions):
    """Also verify the recipe itself, even when both outputs agree."""
    def check(ctx):
        m = compare(ctx)
        for side in ("bm", "ff"):
            stream = _video_stream(ctx, ctx.file(side))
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
        bs, fs = _video_stream(ctx, ctx.file("bm")), _video_stream(ctx, ctx.file("ff"))
        m["pix_fmt"] = {"bm": bs.get("pix_fmt"), "ff": fs.get("pix_fmt")}
        m["color_range"] = {"bm": bs.get("color_range", "unknown"), "ff": fs.get("color_range", "unknown")}
        m["color_space"] = {"bm": bs.get("color_space", "unknown"), "ff": fs.get("color_space", "unknown")}
        shape = [(s["width"], s["height"], s["pix_fmt"], s["codec_name"]) for s in (bs, fs)]
        need(shape[0] == shape[1] and b[0][1] == f[0][1] and b[0][1] >= min_bytes, "frame size, format or codec differs", m)
        m["identical_frames"] = sum(x[2] == y[2] for x, y in zip(b, f, strict=True))
        if m["identical_frames"] == len(f):
            return m
        norm = _can_normalize_yuv(ctx, bs, fs, "", "")
        m["psnr_between"] = compare_pictures(ctx, ctx.file("bm"), ctx.file("ff"), normalize_yuv=norm)
        need(min_psnr is not None, f"{len(f) - m['identical_frames']} of {len(f)} frames differ (must be exact)", m)
        need(m["psnr_between"] >= min_psnr, f"PSNR between outputs is {m['psnr_between']:.1f} dB, below {min_psnr}", m)
        return m
    return check


def video_encode(source, pre="", audio=None, codec=None, slack=SIZE_SLACK, pix_fmt=None, normalize_range=False):
    """Same frames and times, no more bytes, and no worse PSNR or SSIM against the source."""
    pre_a = f"scale=flags={PRECISE},format=rgb24," if normalize_range else ""
    pre_b = f"{pre}scale=flags={PRECISE},format=rgb24," if normalize_range else pre

    def check(ctx):
        m = {}
        b, f = frames(ctx, ctx.file("bm")), frames(ctx, ctx.file("ff"))
        same_times(b, f, m)
        bs, fs = _video_stream(ctx, ctx.file("bm")), _video_stream(ctx, ctx.file("ff"))
        rs = _video_stream(ctx, ctx.ref[source])
        m["pix_fmt"] = {"bm": bs.get("pix_fmt"), "ff": fs.get("pix_fmt")}
        m["color_range"] = {"bm": bs.get("color_range", "unknown"), "ff": fs.get("color_range", "unknown"),
                            "ref": rs.get("color_range", "unknown")}
        m["color_space"] = {"bm": bs.get("color_space", "unknown"), "ff": fs.get("color_space", "unknown"),
                            "ref": rs.get("color_space", "unknown")}
        need((bs["width"], bs["height"]) == (fs["width"], fs["height"]) and b[0][1] == f[0][1],
             "frame size or pixel format differs", m)
        bp = (bs.get("pix_fmt") or "").replace("yuvj", "yuv") if normalize_range else bs.get("pix_fmt")
        fp = (fs.get("pix_fmt") or "").replace("yuvj", "yuv") if normalize_range else fs.get("pix_fmt")
        need(bp and bp == fp, f"pixel format is {bs.get('pix_fmt')}, FFmpeg's is {fs.get('pix_fmt')}", m)
        if pix_fmt:
            want_pf = pix_fmt.replace("yuvj", "yuv") if normalize_range else pix_fmt
            need(bp == want_pf, f"pixel format is {bs.get('pix_fmt')}, wanted {pix_fmt}", m)
        if codec:
            m["codec"] = bs["codec_name"]
            need(m["codec"] == codec, f"codec is {m['codec']}, wanted {codec}", m)
        info = {"bm": bs, "ff": fs}
        for side in ("bm", "ff"):
            norm = False if normalize_range else _can_normalize_yuv(ctx, info[side], rs, pre_a, pre_b)
            for metric in ("psnr", "ssim"):
                m[f"{side}_{metric}"] = compare_pictures(ctx, ctx.file(side), ctx.ref[source], metric,
                                                         pre_a=pre_a, pre_b=pre_b, normalize_yuv=norm)
        m["delta_psnr"] = round(m["bm_psnr"] - m["ff_psnr"], 4)
        m["delta_ssim"] = round(m["bm_ssim"] - m["ff_ssim"], 6)
        if audio == "copy":
            m["audio"] = _audio_copy_check(ctx)
        elif audio:
            m["audio"] = audio_quality(ctx, audio)
        b_size, f_size = size(ctx.file("bm")), size(ctx.file("ff"))
        m.update(bm_bytes=b_size, ff_bytes=f_size)
        need(f_size > 0, "FFmpeg output is empty", m)
        m["size_ratio"] = round(b_size / f_size, 4)
        for metric, slack_q in (("psnr", PSNR_SLACK), ("ssim", SSIM_SLACK)):
            need(m[f"bm_{metric}"] >= m[f"ff_{metric}"] - slack_q,
                 f"lower quality: {metric} {m[f'bm_{metric}']:.3f} against {m[f'ff_{metric}']:.3f} at {m['size_ratio']}x size", m)
        size_check(ctx, m, slack)
        return m

    def quality(ctx, side):
        norm = False if normalize_range else None
        return compare_pictures(ctx, ctx.file(side), ctx.ref[source], "psnr", pre_a=pre_a, pre_b=pre_b, normalize_yuv=norm)
    check.quality = quality
    return check


def lossless_video(source, codec, slack=1.05):
    def check(ctx):
        m = {}
        b, f = frames(ctx, ctx.file("bm")), frames(ctx, ctx.file("ff"))
        same_times(b, f, m)
        need([x[2] for x in b] == [x[2] for x in frames(ctx, ctx.ref[source])][:len(b)], "not lossless", m)
        need(_video_stream(ctx, ctx.file("bm"))["codec_name"] == codec, "wrong codec", m)
        size_check(ctx, m, slack)
        return m
    return check


def streams(ctx, path):
    return json.loads(ctx.run([ctx.ffprobe, "-v", "error", "-show_streams", "-of", "json", path]))["streams"]


def _video_stream(ctx, path):
    found = streams(ctx, path)
    vid = next((s for s in found if s.get("codec_type") == "video"), None)
    need(vid is not None, f"no video stream in {path}")
    return vid


def still_references(ctx, source, second, fps, pre):
    """Directory of the wanted source frame and its neighbours as PNG, the first index in it and the wanted index."""
    want = 0 if second is None else math.ceil(second * fps - 1e-6)
    first = max(0, want - 2)
    pick = f"select='between(n,{first},{first + 4})'," if second is not None else ""
    digest = file_sha256(ctx.ref[source])
    name = hashlib.sha256(f"{ctx.ffmpeg_id} {digest} {pick} {pre}".encode()).hexdigest()[:16]
    refs = ctx.cache / name
    refs.parent.mkdir(parents=True, exist_ok=True)
    if not refs.exists():
        # Stage inside refs.parent so the atomic rename stays on one filesystem (no EXDEV across --work-dir).
        part = pathlib.Path(tempfile.mkdtemp(prefix=f".part-{name}-", dir=refs.parent))
        try:
            ctx.ff_to_file("-y", "-i", ctx.ref[source], "-vf", f"{pick}{pre}scale=flags={PRECISE},format=rgb24",
                           ctx.caps["fps_mode"], "passthrough", *(["-frames:v", 1] if second is None else []),
                           "-start_number", first, part / "%d.png")
            try:
                part.rename(refs)
            except OSError:
                if refs.exists():
                    shutil.rmtree(part, ignore_errors=True)
                else:
                    raise
        except BaseException:
            shutil.rmtree(part, ignore_errors=True)
            raise
    return refs, first, want


def image_rgb24_sha256(ctx, path):
    """SHA-256 of a still decoded to RGB24, streamed in 64 KiB chunks."""
    total, digest = ctx.ff_stream_sha256("-i", path, "-frames:v", "1", "-vf", f"scale=flags={PRECISE},format=rgb24",
                                         "-f", "rawvideo", "-")
    need(total > 0, f"empty decoded image: {path}")
    return digest


PRECISE = "bicubic+accurate_rnd+full_chroma_int"


def still(source, second=None, fps=30, pre="", exact=False, slack=1.05):
    """A still has the right size, the right source frame, and no worse quality for its bytes."""
    def score(ctx, side, frame):
        # Never apply YUV setparams on RGB24 still comparisons so JPEG tv->pc range bugs remain visible.
        return compare_pictures(ctx, ctx.file(side), frame, pre_a=f"scale=flags={PRECISE},format=rgb24,", normalize_yuv=False)

    def check(ctx):
        m = {}
        info = {s: _video_stream(ctx, ctx.file(s)) for s in ("bm", "ff")}
        dims = {s: (i["width"], i["height"]) for s, i in info.items()}
        m["dimensions"] = "x".join(map(str, dims["bm"]))
        m["pix_fmt"] = {s: info[s].get("pix_fmt") for s in ("bm", "ff")}
        m["color_range"] = {s: info[s].get("color_range", "unknown") for s in ("bm", "ff")}
        m["color_space"] = {s: info[s].get("color_space", "unknown") for s in ("bm", "ff")}
        need(dims["bm"] == dims["ff"], f"{dims['bm']} against {dims['ff']}", m)
        need(info["bm"]["codec_name"] == info["ff"]["codec_name"], "wrong image codec", m)
        refs, first, want = still_references(ctx, source, second, fps, pre)
        for side in ("bm", "ff"):
            scores = {n: score(ctx, side, refs / f"{n}.png") for n in range(first, first + 5) if (refs / f"{n}.png").exists()}
            m[f"{side}_frame"] = max(scores, key=scores.get)
            m[f"{side}_psnr"] = round(scores[want], 3)
        if exact and m["bm_psnr"] >= 120.0 and m["ff_psnr"] >= 120.0:
            m["bm_rgb24_sha256"] = image_rgb24_sha256(ctx, ctx.file("bm"))
            m["ff_rgb24_sha256"] = image_rgb24_sha256(ctx, ctx.file("ff"))
        need(m["ff_frame"] == want, f"FFmpeg itself returned frame {m['ff_frame']}, expected {want}", m)
        need(m["bm_frame"] == want, f"wrong frame: not {want} (closest of its neighbours: {m['bm_frame']})", m)
        b, f = size(ctx.file("bm")), size(ctx.file("ff"))
        m.update(bm_bytes=b, ff_bytes=f)
        need(f > 0, "FFmpeg output is empty", m)
        m["size_ratio"] = round(b / f, 4)
        need(m["bm_psnr"] >= m["ff_psnr"] - (0.05 if exact else 0.15), f"lower quality: PSNR {m['bm_psnr']} against {m['ff_psnr']} at {m['size_ratio']}x size", m)
        size_check(ctx, m, slack)
        return m

    def quality(ctx, side):
        refs, _, want = still_references(ctx, source, second, fps, pre)
        return score(ctx, side, refs / f"{want}.png")
    check.quality = quality
    return check


# Audio

S16_SPEC = ("pcm_s16le", "s16le", 2, "h", False)


def _probe_audio(ctx, path, stream="0:a:0"):
    sel = stream.removeprefix("0:") if ":" in stream else "a:0"
    found = json.loads(ctx.run([
        ctx.ffprobe, "-v", "error", "-select_streams", sel,
        "-show_entries", "stream=sample_rate,channels,channel_layout,codec_name,sample_fmt,bits_per_sample,bits_per_raw_sample",
        "-of", "json", path,
    ]))["streams"]
    need(found, f"no audio stream in {path}")
    return found[0]


def _pcm_spec(info):
    """(ffmpeg_codec, raw_fmt, bytes_per_sample, array_code, is_float) preserving full source precision."""
    sfmt = info.get("sample_fmt") or ""
    codec = info.get("codec_name") or ""
    if sfmt in ("dbl", "dblp") or "f64" in codec:
        return "pcm_f64le", "f64le", 8, "d", True
    if sfmt in ("flt", "fltp") or "f32" in codec:
        return "pcm_f32le", "f32le", 4, "f", True
    bits = int(info.get("bits_per_raw_sample") or info.get("bits_per_sample") or 0)
    if sfmt in ("s32", "s32p", "s64", "s64p") or bits > 16 or any(tag in codec for tag in ("s24", "s32")):
        return "pcm_s32le", "s32le", 4, "i", False
    if sfmt in ("u8", "u8p") or codec == "pcm_u8":
        return "pcm_u8", "u8", 1, "B", False
    return S16_SPEC


@contextlib.contextmanager
def _decoded_pcm(ctx, path, stream="0:a:0", extra=(), rate=None, spec=S16_SPEC, info=None, clean=True):
    """Decode audio to a temporary raw PCM file in ctx.work and unlink it on exit."""
    s = info if info is not None else _probe_audio(ctx, path, stream)
    codec, fmt, bps, code, is_float = spec
    resample = ["-ar", rate] if rate else []
    raw = ctx.work / f"pcm-{next(_TMP_SEQ)}.{fmt}"
    try:
        ctx.ff_to_file("-y", *extra, "-i", path, "-map", stream, *resample, "-c:a", codec, "-f", fmt, raw, clean=clean)
        channels = int(s["channels"])
        nframes = raw.stat().st_size // (bps * channels) if raw.exists() else 0
        yield int(rate or s["sample_rate"]), s, raw, nframes, (codec, fmt, bps, code, is_float)
    finally:
        raw.unlink(missing_ok=True)


@contextlib.contextmanager
def _decoded_pcm_mix(ctx, source, channels, rate):
    """Decode and downmix audio to a temporary 16-bit raw PCM file in ctx.work."""
    # In float, as for a float encoder: FFmpeg scales a downmix to 16 bits down so that it can never clip.
    layout = {1: "mono", 2: "stereo"}[channels]
    raw = ctx.work / f"pcm-mix-{next(_TMP_SEQ)}.s16le"
    try:
        ctx.ff_to_file("-y", "-i", source, "-map", "0:a:0", "-af", f"aformat=sample_fmts=fltp:channel_layouts={layout}",
                       "-ar", rate, "-c:a", "pcm_s16le", "-f", "s16le", raw)
        nframes = raw.stat().st_size // (2 * channels) if raw.exists() else 0
        yield raw, nframes
    finally:
        raw.unlink(missing_ok=True)


def _read_frames(path, start, nframes, channels, code, bps):
    bpf = channels * bps
    buf = array.array(code)
    if nframes <= 0:
        return buf
    with open(path, "rb") as f:
        f.seek(start * bpf)
        data = f.read(nframes * bpf)
    rem = len(data) % bpf
    if rem:
        data = data[:-rem]
    buf.frombytes(data)
    if sys.byteorder != "little" and bps > 1:
        buf.byteswap()
    return buf


def _iter_aligned(ref_path, ref_n, test_path, test_n, channels, lag, code, bps, chunk_bytes=CHUNK_BYTES, skip_start=0):
    r0, t0 = (0, lag) if lag >= 0 else (-lag, 0)
    r0 += skip_start
    t0 += skip_start
    rem = min(ref_n - r0, test_n - t0)
    if rem <= 0:
        return
    bpf = channels * bps
    step = max(1, chunk_bytes // bpf)
    with open(ref_path, "rb") as rf, open(test_path, "rb") as tf:
        rf.seek(r0 * bpf)
        tf.seek(t0 * bpf)
        while rem > 0:
            take = min(rem, step)
            rb, tb = array.array(code), array.array(code)
            rdata = rf.read(take * bpf)
            tdata = tf.read(take * bpf)
            got = min(len(rdata), len(tdata)) // bpf
            if got <= 0:
                break
            rb.frombytes(rdata[:got * bpf])
            tb.frombytes(tdata[:got * bpf])
            if sys.byteorder != "little" and bps > 1:
                rb.byteswap()
                tb.byteswap()
            yield rb, tb
            rem -= got


def pcm(ctx, path, stream="0:a:0", extra=(), rate=None, spec=S16_SPEC):
    """(sample rate, layout, [array per channel]) of the stream decoded via a temp file."""
    with _decoded_pcm(ctx, path, stream=stream, extra=extra, rate=rate, spec=spec) as (out_rate, s, raw, nframes, (_, _, bps, code, _)):
        n = int(s["channels"])
        data = _read_frames(raw, 0, nframes, n, code, bps)
        return out_rate, s, [data[c::n] for c in range(n)]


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


def _lag_of_file(ref_path, ref_n, test_path, test_n, channels, ch, code, bps, reach=4096, window=8192):
    n = min(ref_n, test_n)
    if n <= window + 2 * reach:
        return 0
    starts = range(reach, n - window - reach, max(1, (n - window - 2 * reach) // 24))

    def energy(i):
        sl = _read_frames(ref_path, i, window, channels, code, bps)[ch::channels][::16]
        return math.sumprod(sl, sl)

    at = max(starts, key=energy)
    r = whiten(_read_frames(ref_path, at, window, channels, code, bps)[ch::channels])
    t = whiten(_read_frames(test_path, at - reach, window + 2 * reach, channels, code, bps)[ch::channels])
    wlen = len(r)
    return max(range(2 * reach), key=lambda k: math.sumprod(r, t[k:k + wlen])) - reach


def whiten(x):
    d = list(map(operator.sub, x[1:], x))
    return list(map(operator.sub, d[1:], d))


def busiest(channels):
    """The channel with the most high-frequency energy, where a delay shows most sharply."""
    part = [whiten(x[len(x) // 3:len(x) // 3 + 48000]) for x in channels]
    return max(range(len(part)), key=lambda c: math.sumprod(part[c], part[c]))


def _busiest_file(path, nframes, channels, code, bps):
    start = nframes // 3
    buf = _read_frames(path, start, min(48000, nframes - start), channels, code, bps)
    part = [whiten(buf[c::channels]) for c in range(channels)]
    return max(range(channels), key=lambda c: math.sumprod(part[c], part[c]))


def align(ref, test, lag):
    a, b = (ref, test[lag:]) if lag >= 0 else (ref[-lag:], test)
    n = min(len(a), len(b))
    return a[:n], b[:n]


def snr(a, b):
    """Signal-to-error ratio of aligned 16-bit samples, in dB, capped at 120."""
    signal, other, cross = math.sumprod(a, a), math.sumprod(b, b), math.sumprod(a, b)
    error = signal + other - 2 * cross
    return 120.0 if error == 0 else min(120.0, 10 * math.log10(max(signal, 1) / error))


def _stream_snr_and_max_lsb(ref_path, ref_n, test_path, test_n, channels, lag, code, bps, is_float, skip_start=0):
    sig = [0.0 if is_float else 0] * channels
    err = [0.0 if is_float else 0] * channels
    max_diff = [0.0 if is_float else 0] * channels
    for rb, tb in _iter_aligned(ref_path, ref_n, test_path, test_n, channels, lag, code, bps, skip_start=skip_start):
        for c in range(channels):
            rc = rb[c::channels]
            tc = tb[c::channels]
            sig[c] += math.sumprod(rc, rc)
            if is_float or bps >= 4:
                diff = list(map(operator.sub, rc, tc))
                err[c] += math.sumprod(diff, diff)
                md = max(map(abs, diff), default=0)
            else:
                err[c] += math.sumprod(rc, rc) + math.sumprod(tc, tc) - 2 * math.sumprod(rc, tc)
                md = max(map(abs, map(operator.sub, rc, tc)), default=0)
            if md > max_diff[c]:
                max_diff[c] = md
    floor = 1e-18 if is_float else 1
    snrs = []
    for c in range(channels):
        if math.isnan(err[c]) or math.isnan(sig[c]):
            snrs.append(-120.0)
        elif err[c] <= 0:
            snrs.append(120.0)
        else:
            snrs.append(min(120.0, 10 * math.log10(max(sig[c], floor) / err[c])))
    lsbs = [round(x, 9) if is_float else int(x) for x in max_diff]
    return snrs, lsbs


def _stream_energies(path, nframes, channels, code, bps):
    totals = [0] * channels
    bpf = channels * bps
    step = max(1, CHUNK_BYTES // bpf)
    rem = nframes
    with open(path, "rb") as f:
        while rem > 0:
            take = min(rem, step)
            buf = array.array(code)
            data = f.read(take * bpf)
            got = len(data) // bpf
            if got <= 0:
                break
            buf.frombytes(data[:got * bpf])
            if sys.byteorder != "little" and bps > 1:
                buf.byteswap()
            for c in range(channels):
                ch = buf[c::channels]
                totals[c] += math.sumprod(ch, ch)
            rem -= got
    return totals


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


def _frame_spectrum_delta(x, y):
    # Two real frames in one complex transform.
    z = fft([complex(p * w, q * w) for p, q, w in zip(x, y, WINDOW, strict=True)])
    d = 0.0
    for lo, hi in pairwise(BANDS):
        ea = sum(abs(z[k] + z[-k].conjugate()) ** 2 for k in range(lo, hi)) / 4
        eb = sum(abs(z[k] - z[-k].conjugate()) ** 2 for k in range(lo, hi)) / 4
        floor = 3e5 * (hi - lo)  # around -70 dBFS: below this a difference is inaudible
        d += (10 * math.log10((ea + floor) / (eb + floor))) ** 2
    return math.sqrt(d / (len(BANDS) - 1))


def spectrum_distance(a, b, count=60):
    """Mean log-spectral distance in dB over about 20 critical bands: catches lost bands that waveform SNR hides."""
    total, used = 0.0, 0
    for at in range(0, len(a) - 1024, max(1, (len(a) - 1024) // count)):
        x = a[at:at + 1024]
        if math.sumprod(x, x) < 1024 * 30 * 30:
            continue
        total += _frame_spectrum_delta(x, b[at:at + 1024])
        used += 1
    return total / used if used else 0.0


def _spectrum_distance_files(ref_path, ref_n, test_path, test_n, channels, lag, count=60):
    r0, t0 = (0, lag) if lag >= 0 else (-lag, 0)
    n = min(ref_n - r0, test_n - t0)
    if n <= 1024:
        return [0.0] * channels
    step = max(1, (n - 1024) // count)
    totals, used = [0.0] * channels, [0] * channels
    bpf = channels * 2
    with open(ref_path, "rb") as rf, open(test_path, "rb") as tf:
        for at in range(0, n - 1024, step):
            rb, tb = array.array("h"), array.array("h")
            rf.seek((r0 + at) * bpf)
            rdata = rf.read(1024 * bpf)
            tf.seek((t0 + at) * bpf)
            tdata = tf.read(1024 * bpf)
            if len(rdata) < 1024 * bpf or len(tdata) < 1024 * bpf:
                break
            rb.frombytes(rdata)
            tb.frombytes(tdata)
            if sys.byteorder != "little":
                rb.byteswap()
                tb.byteswap()
            for c in range(channels):
                x = rb[c::channels]
                if math.sumprod(x, x) < 1024 * 30 * 30:
                    continue
                totals[c] += _frame_spectrum_delta(x, tb[c::channels])
                used[c] += 1
    return [totals[c] / used[c] if used[c] else 0.0 for c in range(channels)]


def channel_map(ref, out):
    """Index of the reference channel each output channel correlates with most."""
    result = []
    for o in out:
        eo = math.sumprod(o, o) or 1
        result.append(max(range(len(ref)), key=lambda c: abs(math.sumprod(ref[c], o)) / math.sqrt((math.sumprod(ref[c], ref[c]) or 1) * eo)))
    return result


def _stream_channel_map(ref_path, ref_n, test_path, test_n, channels, lag, code, bps):
    er = [0.0] * channels
    eo = [0.0] * channels
    cross = [[0.0] * channels for _ in range(channels)]
    for rb, tb in _iter_aligned(ref_path, ref_n, test_path, test_n, channels, lag, code, bps):
        rs = [rb[c::channels] for c in range(channels)]
        ts = [tb[c::channels] for c in range(channels)]
        for c in range(channels):
            er[c] += math.sumprod(rs[c], rs[c])
            eo[c] += math.sumprod(ts[c], ts[c])
        for o in range(channels):
            for c in range(channels):
                cross[o][c] += math.sumprod(rs[c], ts[o])
    return [max(range(channels), key=lambda c: abs(cross[o][c]) / math.sqrt((er[c] or 1) * (eo[o] or 1)))
            for o in range(channels)]


def audio_same(min_snr=None, length_slack=0, stream="0:a:0", out=None, reach=None, skip_start_if_shifted=0):
    """Decoded audio equals FFmpeg's at full source bit-depth. Exact when min_snr is None, else per-channel SNR."""
    def check(ctx):
        bs = _probe_audio(ctx, ctx.file("bm", out), stream)
        fs = _probe_audio(ctx, ctx.file("ff", out), stream)
        rate, frate = int(bs["sample_rate"]), int(fs["sample_rate"])
        bch, fch = int(bs["channels"]), int(fs["channels"])
        spec = _pcm_spec(fs)
        codec, fmt, bps, code, is_float = spec
        m = {"layout": bs.get("channel_layout"), "rate": rate, "sample_fmt": fmt}
        need(bs["codec_name"] == fs["codec_name"], "audio codec differs", m)
        need(bs.get("sample_fmt") == fs.get("sample_fmt")
             and int(bs.get("bits_per_raw_sample") or 0) == int(fs.get("bits_per_raw_sample") or 0),
             "audio sample format differs", m)
        need((rate, bch) == (frate, fch), f"{rate} Hz x{bch} against {frate} Hz x{fch}", m)
        bpf = bps * bch
        if min_snr is None:
            b_bytes, b_sha = ctx.ff_stream_sha256("-i", ctx.file("bm", out), "-map", stream, "-c:a", codec, "-f", fmt, "-", clean=True)
            f_bytes, f_sha = ctx.ff_stream_sha256("-i", ctx.file("ff", out), "-map", stream, "-c:a", codec, "-f", fmt, "-", clean=True)
            bn, fn = b_bytes // bpf, f_bytes // bpf
            m.update(bm_samples=bn, ff_samples=fn, lag=0, bm_pcm_sha256=b_sha, ff_pcm_sha256=f_sha)
            need(bn and fn, "empty audio", m)
            need(abs(bn - fn) <= length_slack, f"{bn} samples against {fn}", m)
            if bn == fn:
                if b_sha == f_sha:
                    m["snr_between"] = [120.0] * bch
                    m["max_lsb"] = [0] * bch
                    return m
                raise Mismatch(f"samples differ at {fmt} (must be exact)", m)
            with _decoded_pcm(ctx, ctx.file("bm", out), stream, spec=spec, info=bs) as (_, _, bp, bn, _), \
                 _decoded_pcm(ctx, ctx.file("ff", out), stream, spec=spec, info=fs) as (_, _, fp, fn, _):
                snrs, lsbs = _stream_snr_and_max_lsb(fp, fn, bp, bn, bch, 0, code, bps, is_float)
                m["snr_between"] = [round(x, 1) for x in snrs]
                m["max_lsb"] = lsbs
                need(max(lsbs) == 0, f"samples differ by up to {max(lsbs)} LSB (must be exact)", m)
                return m
        with _decoded_pcm(ctx, ctx.file("bm", out), stream, spec=spec, info=bs) as (_, _, bp, bn, _), \
             _decoded_pcm(ctx, ctx.file("ff", out), stream, spec=spec, info=fs) as (_, _, fp, fn, _):
            m.update(bm_samples=bn, ff_samples=fn)
            need(bn and fn, "empty audio", m)
            pick = _busiest_file(fp, fn, bch, code, bps)
            search_reach = 4096 if reach is None else reach
            m["lag"] = _lag_of_file(fp, fn, bp, bn, bch, pick, code, bps, reach=search_reach)
            need(abs(m["lag"]) <= length_slack, f"audio is shifted by {m['lag']} samples", m)
            need(abs(bn - fn) <= length_slack, f"{bn} samples against {fn}", m)
            skip = skip_start_if_shifted if m["lag"] != 0 else 0
            overlap = min(fn, bn) - abs(m["lag"]) if (m["lag"] == 0) else min(fn - max(0, -m["lag"]), bn - max(0, m["lag"]))
            need(overlap > skip, "audio overlap shorter than priming skip", m)
            snrs, lsbs = _stream_snr_and_max_lsb(fp, fn, bp, bn, bch, m["lag"], code, bps, is_float, skip_start=skip)
            m["snr_between"] = [round(x, 1) for x in snrs]
            m["max_lsb"] = lsbs
            need(min(m["snr_between"]) >= min_snr, f"SNR between outputs {min(m['snr_between'])} dB, below {min_snr}", m)
            return m
    return check


def _audio_copy_check(ctx, stream="0:a:0", out=None, paths=None):
    """Check copied audio packet framemd5 first before falling back to decoded comparison."""
    bp, fp = paths if paths else (ctx.file("bm", out), ctx.file("ff", out))
    sub = {}
    try:
        b_pkt, f_pkt = frames(ctx, bp, stream, copy=True), frames(ctx, fp, stream, copy=True)
        same_times(b_pkt, f_pkt, sub)
        sub["identical_packets"] = sum(x[2] == y[2] for x, y in zip(b_pkt, f_pkt, strict=True))
        if sub["identical_packets"] == len(f_pkt):
            sub["packet_exact"] = True
            return sub
        sub["packet_exact"] = False
    except Mismatch as e:
        sub["packet_exact"] = False
        sub["packet_reason"] = str(e)
    if paths:
        b_dec, f_dec = frames(ctx, bp, stream), frames(ctx, fp, stream)
        same_times(b_dec, f_dec, sub)
        need([x[2] for x in b_dec] == [x[2] for x in f_dec], "decoded audio differs from FFmpeg's copy", sub)
        sub["decoded_identical"] = True
        return sub
    sub.update(audio_same(stream=stream, out=out)(ctx))
    sub["decoded_identical"] = True
    return sub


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
        oracle_wav = None
        if oracle:
            encoded, decoder = oracle
            oracle_wav = ctx.work / f"oracle-{next(_TMP_SEQ)}.wav"
            ctx.ff_to_file("-y", "-c:a", decoder, "-i", ctx.ref[encoded], "-c:a", "pcm_s16le", oracle_wav)
            truth = oracle_wav
        else:
            truth = ctx.ref[source]
        try:
            with _decoded_pcm(ctx, truth) as (_, rs, rp, rn, (_, _, bps, code, is_float)):
                channels = int(rs["channels"])
                pick = _busiest_file(rp, rn, channels, code, bps)
                for side in ("bm", "ff"):
                    with _decoded_pcm(ctx, ctx.file(side)) as (_, _, sp, sn, _):
                        lag = _lag_of_file(rp, rn, sp, sn, channels, pick, code, bps)
                        snrs, _ = _stream_snr_and_max_lsb(rp, rn, sp, sn, channels, lag, code, bps, is_float)
                        m[f"{side}_snr"] = [round(x, 2) for x in snrs]
        finally:
            if oracle_wav is not None:
                oracle_wav.unlink(missing_ok=True)
        need(all(b >= f - 0.1 for b, f in zip(m["bm_snr"], m["ff_snr"], strict=True)), f"further from the truth: SNR {m['bm_snr']} against {m['ff_snr']} dB", m)
        return m
    return check


def audio_quality(ctx, source, out=None):
    """Both sides against the uncompressed source: channels, order, delay, SNR and spectrum."""
    with contextlib.ExitStack() as stack:
        br, bs, bp, bn, _ = stack.enter_context(_decoded_pcm(ctx, ctx.file("bm", out)))
        fr, fs, fp, fn, _ = stack.enter_context(_decoded_pcm(ctx, ctx.file("ff", out)))
        bch, fch = int(bs["channels"]), int(fs["channels"])
        m = {"rate": br, "layout": bs.get("channel_layout"), "codec": bs["codec_name"]}
        need(br == fr, "sample rate differs", m)
        need(bch == fch, "channel count differs", m)
        need(bs.get("channel_layout") == fs.get("channel_layout"), "channel layout differs", m)
        need(m["codec"] == fs["codec_name"], f"codec is {m['codec']}", m)
        ref_info = _probe_audio(ctx, source)
        if int(ref_info["channels"]) != fch:
            # A downmix has no uncompressed original, so FFmpeg's own downmix of the source stands in.
            rp, rn = stack.enter_context(_decoded_pcm_mix(ctx, source, fch, fr))
        else:
            _, _, rp, rn, _ = stack.enter_context(_decoded_pcm(ctx, source, rate=fr, info=ref_info))
        pick = _busiest_file(rp, rn, fch, "h", 2)
        for side, sp, sn in (("bm", bp, bn), ("ff", fp, fn)):
            lag = _lag_of_file(rp, rn, sp, sn, fch, pick, "h", 2)
            snrs, _ = _stream_snr_and_max_lsb(rp, rn, sp, sn, fch, lag, "h", 2, False)
            m[f"{side}_lag"] = lag
            m[f"{side}_snr"] = [round(x, 2) for x in snrs]
            m[f"{side}_spectrum_db"] = [round(x, 3) for x in _spectrum_distance_files(rp, rn, sp, sn, fch, lag)]
            m[f"{side}_samples"] = sn
            mapping = _stream_channel_map(rp, rn, sp, sn, fch, lag, "h", 2)
            need(mapping == list(range(fch)), f"{side} channel order is {mapping}", m)
        need(abs(m["bm_lag"] - m["ff_lag"]) <= 2048, "excessive encoder delay", m)
        need(abs(m["bm_samples"] - m["ff_samples"]) <= 4096, "encoded duration differs", m)
        covered = bn - m["bm_lag"]
        need(covered >= min(rn, fn - m["ff_lag"]) - 2048, "audio is cut short", m)
        for c, (b, f) in enumerate(zip(m["bm_snr"], m["ff_snr"], strict=True)):
            need(b >= f - SNR_SLACK, f"lower quality: channel {c} SNR {b} dB against {f} dB", m)
        for c, (b, f) in enumerate(zip(m["bm_spectrum_db"], m["ff_spectrum_db"], strict=True)):
            need(b <= f + SPECTRUM_SLACK, f"lower quality: channel {c} spectrum is {b} dB off against {f} dB", m)
        return m


def pcm_mix(ctx, source, channels, rate):
    with _decoded_pcm_mix(ctx, source, channels, rate) as (raw, nframes):
        data = _read_frames(raw, 0, nframes, channels, "h", 2)
        return [data[c::channels] for c in range(channels)]


def audio_encode(source, slack=SIZE_SLACK):
    def check(ctx):
        fb = size(ctx.file("ff"))
        need(fb > 0, "FFmpeg output is empty")
        m = {"size_ratio": round(size(ctx.file("bm")) / fb, 4)}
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
        rs = _probe_audio(ctx, ctx.ref[source])
        rc, rf, rbps, _, _ = _pcm_spec(rs)
        ref_bytes, ref_sha = ctx.ff_stream_sha256("-i", ctx.ref[source], "-map", "0:a:0", "-c:a", rc, "-f", rf, "-", clean=True)
        need(m["sample_fmt"] == rf and ref_sha == m["bm_pcm_sha256"]
             and ref_bytes == m["bm_samples"] * rbps * int(rs["channels"]), "not lossless", m)
        if codec:
            got = _probe_audio(ctx, ctx.file("bm"))["codec_name"]
            need(got == codec, f"codec is {got}, wanted {codec}", m)
        size_check(ctx, m, slack)
        return m
    return check


def signal_stats(stats_tolerance=0.3, length_slack=2400):
    """For filters with no exact definition (limiters, time stretch): same length, level and spectrum as FFmpeg's."""
    def check(ctx):
        with _decoded_pcm(ctx, ctx.file("bm")) as (br, bs, bp, bn, _), \
             _decoded_pcm(ctx, ctx.file("ff")) as (fr, fs, fp, fn, _):
            bch, fch = int(bs["channels"]), int(fs["channels"])
            m = {"bm_samples": bn, "ff_samples": fn}
            need((br, bch) == (fr, fch), "rate or channel count differs", m)
            need(abs(bn - fn) <= length_slack, f"{bn} samples against {fn}", m)
            eb = _stream_energies(bp, bn, bch, "h", 2)
            ef = _stream_energies(fp, fn, fch, "h", 2)
            level = [10 * math.log10(max(1, x) / max(1, y) * fn / max(1, bn)) for x, y in zip(eb, ef, strict=True)]
            m["level_difference_db"] = [round(x, 2) for x in level]
            m["spectrum_db"] = [round(x, 2) for x in _spectrum_distance_files(fp, fn, bp, bn, fch, 0)]
            need(max(m["spectrum_db"]) <= 6, "spectrum differs by more than 6 dB", m)
            need(max(map(abs, level)) <= stats_tolerance, f"level differs by {max(map(abs, level)):.2f} dB", m)
            return m
    return check


# Containers


def mp4_moov_before_mdat(path):
    """Walk top-level ISO BMFF boxes (handling 64-bit size==1 and EOF size==0) and check moov < mdat."""
    path = pathlib.Path(path)
    moov_off = mdat_off = None
    fsize = path.stat().st_size
    with open(path, "rb") as f:
        off = 0
        while off + 8 <= fsize:
            f.seek(off)
            box_size, box = struct.unpack(">I4s", f.read(8))
            if box_size == 1:
                if off + 16 > fsize:
                    break
                box_size = struct.unpack(">Q", f.read(8))[0]
            elif box_size == 0:
                box_size = fsize - off
            if box_size < 8 or off + box_size > fsize:
                break
            if box == b"moov" and moov_off is None:
                moov_off = off
            elif box == b"mdat" and mdat_off is None:
                mdat_off = off
            off += box_size
    return (moov_off is not None and mdat_off is not None and moov_off < mdat_off), moov_off, mdat_off


def remux(out=None, tolerance=0.0015, kinds=("v", "a"), faststart=False):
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
        if faststart:
            for side in ("bm", "ff"):
                ok_fs, moov_o, mdat_o = mp4_moov_before_mdat(ctx.file(side, out))
                m[f"{side}_faststart"] = {"ok": ok_fs, "moov_offset": moov_o, "mdat_offset": mdat_o}
                need(ok_fs, f"{side} faststart missing: moov={moov_o}, mdat={mdat_o}", m)
        size_check(ctx, m, out=out)
        return m
    return check


def clip(start, duration, max_lag_samples=4096):
    """A stream-copied cut. It starts at the same picture as FFmpeg's and holds the requested span, give or take a reorder delay."""
    def check(ctx):
        m = {"requested_s": [start, duration]}
        b, f = frames(ctx, ctx.file("bm"), copy=True), frames(ctx, ctx.file("ff"), copy=True)
        m.update(bm_frames=len(b), ff_frames=len(f))
        need(b and abs(len(b) - len(f)) <= 3, f"{len(b)} frames against FFmpeg's {len(f)}", m)
        n = min(len(b), len(f)) - 3
        same = [(x[2], y[2]) for x, y in zip(frames(ctx, ctx.file("bm")), frames(ctx, ctx.file("ff")), strict=False)][:n]
        need(n > 0 and len(same) == n and all(x == y for x, y in same), "starts at a different picture", m)
        # When one side trims extra pre-roll packets, its first decoded AAC frame lacks MDCT overlap history from the
        # dropped predecessor; skip that single 1024-sample priming frame only when max_lag_samples > 4096 and lag != 0.
        skip = 1024 if max_lag_samples > 4096 else 0
        m["audio"] = audio_same(60, length_slack=max_lag_samples, reach=max_lag_samples, skip_start_if_shifted=skip)(ctx)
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
            m["audio"] = _audio_copy_check(ctx, "0:a:0", paths=(ctx.file("bm", name), ctx.file("ff", name)))
        elif audio:
            m["audio"] = audio_quality(ctx, ctx.ref[audio], name)
        m.update({f"{s}_bytes": size(ctx.dirs[s]) for s in ("bm", "ff")})
        need(m["ff_bytes"] > 0, "FFmpeg output is empty", m)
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
                with open(joined[side, i], "wb") as dst:
                    for part in parts:
                        with open(part, "rb") as src:
                            shutil.copyfileobj(src, dst, CHUNK_BYTES)
        need(m["bm_representations"] == m["ff_representations"], "representation count differs", m)
        need(m["bm_segments_0"] == m["ff_segments_0"], "video segment count differs", m)
        b, f = frames(ctx, joined["bm", 0]), frames(ctx, joined["ff", 0])
        same_times(b, f, m)
        need([x[2] for x in b] == [x[2] for x in f], "decoded video differs from FFmpeg's copy", m)
        if audio:
            pair = Ctx(ctx.ffmpeg, ctx.ffprobe, ctx.work, ctx.work, None, ctx.ref, ctx.work, ctx.cache, ffmpeg_sha=ctx.ffmpeg_sha)
            pair.file = lambda side, _=None: joined[side, 1]
            m["audio"] = audio_quality(pair, ctx.ref[audio])
        else:
            m["audio"] = _audio_copy_check(ctx, "0:a:0", paths=(joined["bm", 1], joined["ff", 1]))
        m.update({f"{s}_bytes": size(ctx.dirs[s]) for s in ("bm", "ff")})
        need(m["ff_bytes"] > 0, "FFmpeg output is empty", m)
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
    m["max_db_error"] = round(max((abs(x[1] - y[1]) for x, y in zip(b[:-1], f[:-1], strict=False)), default=0.0), 3)
    m["max_time_error_ms"] = round(1000 * max((abs(x[0] - y[0]) for x, y in zip(b, f, strict=False)), default=0.0), 2)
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
            sub = Ctx(ctx.ffmpeg, ctx.ffprobe, ctx.dirs["bm"], ctx.dirs["ff"], out, ctx.ref,
                      ctx.work / label, ctx.cache, ffmpeg_sha=ctx.ffmpeg_sha)
            try:
                m[label] = one(sub)
            except Mismatch as e:
                raise Mismatch(f"{label}: {e}", {**m, label: e.metrics}) from None
        return m

    quals = [(label, out, one.quality) for label, (out, one) in parts.items() if hasattr(one, "quality")]
    if len(quals) == 1:
        label, out, qfn = quals[0]
        check.quality = lambda ctx, side: qfn(
            Ctx(ctx.ffmpeg, ctx.ffprobe, ctx.dirs["bm"], ctx.dirs["ff"], out, ctx.ref,
                ctx.work / label, ctx.cache, ffmpeg_sha=ctx.ffmpeg_sha), side)
    return check


def lowest_equal(quality, floor, low=50, high=98):
    """The smallest encoder setting whose measured quality reaches the floor, or None when even the highest does not."""
    if quality(high) < floor:
        return None
    while low < high:
        mid = (low + high) // 2
        low, high = (low, mid) if quality(mid) >= floor else (mid + 1, high)
    return high
