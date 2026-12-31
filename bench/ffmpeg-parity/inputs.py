"""Synthetic inputs, generated once with the reference FFmpeg and cached by recipe.

Nothing here is downloaded or copyrighted. Every recipe lists its own full FFmpeg arguments, and the
manifest records them with the SHA-256 of the file that came out.
"""

import hashlib
import json
import os
import pathlib
import subprocess

# Fractal detail, moving graphics and grain: neither flat enough nor random enough to favour one codec.
PICTURE = (
    "mandelbrot=s={w}x{h}:r=30:end_scale=0.02:maxiter=400,format=yuv420p[m];"
    "testsrc2=s={hw}x{hh}:r=30,format=yuv420p[t];"
    "[m][t]overlay=x='(W-w)/2+(W/5)*sin(t)':y='(H-h)/2':shortest=0,noise=alls=5:allf=t:all_seed=7,format=yuv420p"
)
MUSIC = (
    "aevalsrc='0.16*(sin(2*PI*220*t)+0.6*sin(2*PI*440*t+0.3)+0.4*sin(2*PI*1320*t))*(0.6+0.4*sin(2*PI*2.1*t))"
    "+0.07*sin(2*PI*(3000+800*sin(2*PI*0.4*t))*t)"
    "|0.16*(sin(2*PI*277*t)+0.5*sin(2*PI*554*t)+0.4*sin(2*PI*1662*t+1))*(0.6+0.4*cos(2*PI*1.7*t))"
    "+0.05*sin(2*PI*(5200+900*cos(2*PI*0.3*t))*t)':s=48000:d={d}[t];"
    "anoisesrc=c=pink:a=0.10:r=48000:d={d}:seed=11[l];anoisesrc=c=pink:a=0.10:r=48000:d={d}:seed=12[r];"
    "[l][r]join=inputs=2:channel_layout=stereo[n];[t][n]amix=inputs=2:normalize=0"
)
# A pulse train with drifting pitch through three formants, gated at a syllable rate, plus fricative noise.
VOICE = (
    "aevalsrc='0.9*pow(max(0,sin(2*PI*(118*t+6*sin(2*PI*0.7*t)))),12)*gt(sin(2*PI*2.3*t)+0.4*sin(2*PI*0.31*t),-0.2)'"
    ":s=48000:d={d},asplit=3[a][b][c];"
    "[a]bandpass=f=600:w=160[f1];[b]bandpass=f=1300:w=220,volume=0.7[f2];[c]bandpass=f=2600:w=300,volume=0.5[f3];"
    "anoisesrc=c=white:a=0.05:r=48000:d={d}:seed=5,highpass=f=3500,volume='0.8*gt(sin(2*PI*2.3*t+2.4),0.75)':eval=frame[fr];"
    "[f1][f2][f3][fr]amix=inputs=4:normalize=0,volume=2.2,alimiter=limit=0.8"
)
SURROUND = (
    "aevalsrc='0.2*sin(2*PI*311*t)*(0.7+0.3*sin(3*t))|0.2*sin(2*PI*523*t)*(0.7+0.3*cos(4*t))"
    "|0.25*sin(2*PI*830*t)*(0.6+0.4*sin(9*t))|0.35*sin(2*PI*47*t)|0.15*sin(2*PI*1510*t)|0.15*sin(2*PI*2210*t)'"
    ":c=5.1:s=48000:d={d}[t];"
    + "".join(f"anoisesrc=c=pink:a=0.05:r=48000:d={{d}}:seed={20 + i}[n{i}];" for i in range(5))
    + "anullsrc=r=48000:cl=mono:d={d}[n5];"
    "[n0][n1][n2][n5][n3][n4]join=inputs=6:channel_layout=5.1[n];"
    # Quiet enough that a stereo downmix without gain normalization does not clip.
    "[t][n]amix=inputs=2:normalize=0,volume=0.35"
)
X264 = ["-c:v", "libx264", "-preset", "medium", "-g", "60", "-keyint_min", "60", "-sc_threshold", "0", "-bf", "2", "-pix_fmt", "yuv420p"]


def picture(w, h, d):
    graph = PICTURE.format(w=w, h=h, hw=w // 2 // 2 * 2, hh=h // 2 // 2 * 2)
    return ["-f", "lavfi", "-t", str(d), "-i", graph]


def sound(graph, d):
    return ["-f", "lavfi", "-t", str(d), "-i", graph.format(d=d)]


def recipes():
    """name -> (file name, [names it needs], FFmpeg arguments with {dep} placeholders)."""
    r = {}

    def add(name, file, args, deps=()):
        r[name] = (file, list(deps), [str(a) for a in args])

    add("v720", "v720.y4m", [*picture(1280, 720, 4)])
    add("v360", "v360.y4m", [*picture(640, 360, 2)])
    add("music", "music.wav", [*sound(MUSIC, 60), "-c:a", "pcm_s16le"])
    add("voice", "voice.wav", [*sound(VOICE, 60), "-ac", 1, "-c:a", "pcm_s16le"])
    add("surround", "surround.wav", [*sound(SURROUND, 30), "-c:a", "pcm_s16le"])
    m, v, s = ["-i", "{music}"], ["-i", "{voice}"], ["-i", "{surround}"]
    # Video with sound, the shape most jobs see.
    add("h264_mp4", "h264_720.mp4",
        [*picture(1280, 720, 20), *m, "-shortest", *X264, "-b:v", "4M", "-c:a", "aac", "-b:a", "128k"], ["music"])
    add("h264_ts", "h264_720.ts", ["-i", "{h264_mp4}", "-c", "copy"], ["h264_mp4"])
    # Same ten seconds at 30 fps, with either one keyframe per second or one for the whole clip.
    for name, gop in (("short_gop", 30), ("long_gop", 300)):
        add(name, name + ".mp4", ["-i", "{h264_mp4}", "-an", "-frames:v", 300, "-c:v", "libx264",
            "-g", gop, "-keyint_min", gop, "-sc_threshold", 0, "-bf", 2, "-b:v", "4M"], ["h264_mp4"])
    # A keyframe every 59 frames, so segment targets never land on one.
    add("h264_gop59_ts", "h264_gop59.ts", ["-i", "{h264_mp4}", *X264[:4], "-g", 59, "-keyint_min", 59, *X264[8:], "-b:v", "4M", "-c:a", "copy"], ["h264_mp4"])
    add("h264_mkv", "h264_720.mkv", ["-i", "{h264_mp4}", "-c", "copy"], ["h264_mp4"])
    add("h264_1080", "h264_1080.mp4", [*picture(1920, 1080, 8), *X264, "-b:v", "8M", "-an"])
    # Whole GOPs, cut short because raw video is a gigabyte every few seconds.
    add("h264_6s", "h264_720_6s.mp4", ["-i", "{h264_mp4}", "-frames:v", 180, "-an", "-c", "copy"], ["h264_mp4"])
    add("h264_1080_4s", "h264_1080_4s.mp4", ["-i", "{h264_1080}", "-frames:v", 120, "-c", "copy"], ["h264_1080"])
    add("h264_eac3_ts", "h264_eac3.ts",
        ["-i", "{h264_mp4}", *s, "-map", "0:v", "-map", "1:a", "-c:v", "copy", "-c:a", "eac3", "-b:a", "384k", "-shortest",
         # The default mix levels, written out: otherwise FFmpeg asks for a quieter centre and surrounds.
         "-loro_cmixlev", 0.707, "-loro_surmixlev", 0.707, "-ltrt_cmixlev", 0.707, "-ltrt_surmixlev", 0.707], ["h264_mp4", "surround"])
    add("dvr_ts", "dvr_5min.ts",
        ["-stream_loop", 14, "-i", "{h264_eac3_ts}", "-c", "copy", "-t", 300], ["h264_eac3_ts"])
    src = ["-i", "{h264_1080}", "-an", "-t", 5, "-vf", "scale=1280:720"]
    add("hevc", "hevc_720.mp4", [*src, "-c:v", "libx265", "-preset", "medium", "-b:v", "2500k", "-tag:v", "hvc1",
                                 "-x265-params", "log-level=error"], ["h264_1080"])
    add("hevc10", "hevc10_720.mp4", [*src, "-c:v", "libx265", "-preset", "medium", "-b:v", "2500k", "-pix_fmt",
                                     "yuv420p10le", "-x265-params", "log-level=error"], ["h264_1080"])
    add("vp9", "vp9_720.webm", [*src, "-c:v", "libvpx-vp9", "-b:v", "2500k", "-cpu-used", 4, "-row-mt", 1], ["h264_1080"])
    add("vp8", "vp8_720.webm", [*src, "-c:v", "libvpx", "-b:v", "3M", "-cpu-used", 4], ["h264_1080"])
    add("av1", "av1_720.mp4", [*src, "-c:v", "libsvtav1", "-preset", 8, "-b:v", "2M"], ["h264_1080"])
    add("mpeg2", "mpeg2_720.ts", [*src, "-c:v", "mpeg2video", "-b:v", "8M", "-g", 15, "-bf", 2], ["h264_1080"])
    add("mpeg4", "mpeg4_720.avi", [*src, "-c:v", "mpeg4", "-b:v", "5M", "-g", 60], ["h264_1080"])
    add("mjpeg", "mjpeg_720.mov", [*src, "-c:v", "mjpeg", "-q:v", 3, "-pix_fmt", "yuvj420p"], ["h264_1080"])
    add("prores", "prores_720.mov", [*src, "-c:v", "prores_ks", "-profile:v", 2, "-pix_fmt", "yuv422p10le"], ["h264_1080"])
    add("ffv1", "ffv1_720.mkv", [*src, "-t", 3, "-c:v", "ffv1", "-level", 3, "-slices", 16], ["h264_1080"])
    # Compressed audio.
    add("opus_music", "music.opus", [*m, "-c:a", "libopus", "-b:a", "128k"], ["music"])
    add("opus_voip", "voice.opus", [*v, "-c:a", "libopus", "-b:a", "24k", "-application", "voip"], ["voice"])
    add("ac3_20", "stereo.ac3", [*m, "-c:a", "ac3", "-b:a", "192k"], ["music"])
    add("ac3_51", "surround.ac3", [*s, "-c:a", "ac3", "-b:a", "448k"], ["surround"])
    add("eac3_51", "surround.eac3", [*s, "-c:a", "eac3", "-b:a", "384k"], ["surround"])
    add("aac", "music.m4a", [*m, "-c:a", "aac", "-b:a", "160k"], ["music"])
    add("mp3", "music.mp3", [*m, "-c:a", "libmp3lame", "-b:a", "192k"], ["music"])
    add("flac", "music.flac", [*m, "-c:a", "flac"], ["music"])
    add("alac", "music_alac.m4a", [*m, "-c:a", "alac"], ["music"])
    add("wavpack", "music.wv", [*m, "-c:a", "wavpack"], ["music"])
    add("vorbis", "music.ogg", [*m, "-c:a", "libvorbis", "-b:a", "160k"], ["music"])
    add("music24", "music24.wav", [*m, "-c:a", "pcm_s24le"], ["music"])
    # Stills.
    still = ["-ss", 2, "-i", "{h264_1080}", "-frames:v", 1, "-update", 1]
    add("png", "photo.png", still, ["h264_1080"])
    add("jpg", "photo.jpg", [*still, "-q:v", 2], ["h264_1080"])
    add("bmp", "photo.bmp", still, ["h264_1080"])
    add("bigjpg", "photo_12mp.jpg", ["-i", "{png}", "-vf", "scale=4000:3000", "-q:v", 2, "-update", 1], ["png"])
    # HDR10 stream copy.
    add("hdr10_ts", "hdr10.ts",
        ["-i", "{h264_1080}", *m, "-map", "0:v", "-map", "1:a", "-t", 8, "-vf", "scale=1280:720",
         "-c:v", "libx265", "-preset", "fast", "-pix_fmt", "yuv420p10le", "-color_primaries", "bt2020",
         "-color_trc", "smpte2084", "-colorspace", "bt2020nc", "-x265-params",
         ("log-level=error:hdr10=1:repeat-headers=1:keyint=60:min-keyint=60:scenecut=0:"
         "master-display=G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(10000000,50):max-cll=1000,400"),
         "-c:a", "aac", "-b:a", "128k"], ["h264_1080", "music"])
    return r


CAPTION_CUES = [(45, 100, "FIRST CUE"), (130, 190, "SPANS THE CUT"), (230, 300, "THIRD CUE"),
                (330, 520, "A LONG CAPTION"), (560, 640, "LAST ONE")]


def caption_sei(frames=720):
    """One A/53 SEI NAL per frame that carries the CTA-608 CC1 pop-on cues above."""
    field = [(0, 0)] * frames

    def put(at, pairs):
        for k, p in enumerate(pairs):
            assert field[at + k] == (0, 0)
            field[at + k] = p

    def twice(*codes):
        return [c for code in codes for c in (code, code)]

    for show, hide, text in CAPTION_CUES:
        raw = text.encode() + b"\0" * (len(text) % 2)
        load = twice((0x14, 0x20), (0x14, 0x2E), (0x14, 0x70)) + [(raw[i], raw[i + 1]) for i in range(0, len(raw), 2)]
        put(show - len(load) - 4, load)
        put(show, twice((0x14, 0x2F)))
        put(hide, twice((0x14, 0x2C)))

    def parity(b):
        return b | (0 if b.bit_count() % 2 else 128)

    for a, b in field:
        cc = bytes([0xFC, parity(a), parity(b), 0xFD, 0x80, 0x80])
        body = bytes([0xB5, 0, 0x31]) + b"GA94\x03" + bytes([0x42, 0xFF]) + cc + b"\xFF"
        out, zeros = bytearray([6]), 0
        for c in bytes([4, len(body)]) + body + b"\x80":
            if zeros >= 2 and c <= 3:
                out.append(3)
                zeros = 0
            out.append(c)
            zeros = zeros + 1 if c == 0 else 0
        yield b"\0\0\0\1" + bytes(out)


def make_captions(ffmpeg, directory, target):
    """An H.264 TS with embedded captions. FFmpeg cannot author CTA-608, so the SEI is spliced in and x264 re-emits it."""
    plain, spliced = directory / "cc_plain.h264", directory / "cc_spliced.h264"
    run_ffmpeg(ffmpeg, ["-f", "lavfi", "-i", "testsrc2=s=1280x720:r=30:d=24", "-c:v", "libx264", "-preset", "ultrafast",
                        "-bf", "0", "-x264-params", "aud=1:slices=1", "-pix_fmt", "yuv420p"], plain)
    units = plain.read_bytes().split(b"\0\0\0\1\x09")[1:]
    with open(spliced, "wb") as f:
        f.writelines(b"\0\0\0\1\x09" + unit[:1] + sei + unit[1:] for unit, sei in zip(units, caption_sei(len(units)), strict=True))
    run_ffmpeg(ffmpeg, ["-r", "30", "-i", str(spliced), "-f", "lavfi", "-i", "sine=r=48000:d=24", "-map", "0:v", "-map", "1:a",
                        "-c:a", "aac", "-shortest", "-c:v", "libx264", "-preset", "veryfast", "-bf", "2", "-g", "60",
                        "-keyint_min", "60", "-sc_threshold", "0", "-a53cc", "1"], target)
    plain.unlink()
    spliced.unlink()


def make_subtitles(target):
    """Twenty thousand SubRip cues, about a megabyte."""
    def stamp(ms):
        return f"{ms // 3600000:02}:{ms // 60000 % 60:02}:{ms // 1000 % 60:02},{ms % 1000:03}"
    with open(target, "w", encoding="utf-8") as f:
        f.writelines(f"{i + 1}\n{stamp(i * 2000)} --> {stamp(i * 2000 + 1500)}\nLine {i} with some text\nand a second <i>row</i>\n\n" for i in range(20000))


CUSTOM = {"captions_ts": "captions.ts", "srt": "cues.srt"}


def run_ffmpeg(ffmpeg, args, target):
    cmd = [ffmpeg, "-y", "-nostdin", "-hide_banner", "-loglevel", "error", *args, str(target)]
    p = subprocess.run(cmd, capture_output=True, check=False, text=True, timeout=900)
    if p.returncode or not os.path.exists(target) or not os.path.getsize(target):
        raise RuntimeError(f"input generation failed: {' '.join(cmd)}\n{p.stderr[-2000:]}")


def sha256(path):
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


class Inputs:
    """Lazily generated inputs under one directory, with a manifest of recipe and hash for each."""

    def __init__(self, directory, ffmpeg, ffmpeg_id):
        self.dir = pathlib.Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.ffmpeg, self.ffmpeg_id = ffmpeg, ffmpeg_id
        self.recipes = recipes()
        self.manifest_path = self.dir / "manifest.json"
        self.reload()

    def reload(self):
        self.manifest = json.loads(self.manifest_path.read_text()) if self.manifest_path.exists() else {}

    def names(self):
        return [*self.recipes, *CUSTOM]

    def path(self, name):
        file = CUSTOM[name] if name in CUSTOM else self.recipes[name][0]
        target = self.dir / file
        if name in CUSTOM:
            deps, args = [], ["custom", pathlib.Path(__file__).read_text().split("CAPTION_CUES", 1)[1]]
        else:
            deps, args = self.recipes[name][1:]
        paths = {d: str(self.path(d)) for d in deps}
        chain = [self.manifest[d]["sha256"] for d in deps]
        key = hashlib.sha256(json.dumps([self.ffmpeg_id, args, chain]).encode()).hexdigest()
        have = self.manifest.get(name)
        if have and have["key"] == key and target.exists() and sha256(target) == have["sha256"]:
            return target
        part = target.with_name("part-" + target.name)
        if name == "captions_ts":
            make_captions(self.ffmpeg, self.dir, part)
        elif name == "srt":
            make_subtitles(part)
        else:
            # Only {dependency} is replaced: filter graphs carry their own punctuation.
            for d, p in paths.items():
                args = [a.replace("{" + d + "}", p) for a in args]
            run_ffmpeg(self.ffmpeg, args, part)
        part.replace(target)
        self.manifest[name] = {"key": key, "file": target.name, "bytes": target.stat().st_size, "sha256": sha256(target),
                               "recipe": args if name not in CUSTOM else f"inputs.py:{name}"}
        temp = self.manifest_path.with_suffix(".tmp")
        temp.write_text(json.dumps(self.manifest, indent=1))
        temp.replace(self.manifest_path)
        return target
