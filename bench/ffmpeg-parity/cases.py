"""The benchmark matrix.

A case runs the same work through both tools. Arguments may hold {input name}, {out} (the output file),
{dir} (the output directory), {q} (a matched quality) and {jobs} (a JSON batch written before timing). A side is one argument list, or a
list of them when the comparable FFmpeg workflow needs several processes.
"""

import dataclasses
import typing

import checks as c
from inputs import CAPTION_CUES

Y4M = ["-f", "yuv4mpegpipe"]
QUIET = ["-y", "-hide_banner", "-nostdin", "-v", "error"]


@dataclasses.dataclass
class Case:
    id: str
    group: str
    bm: list
    ff: list
    out: str | None
    check: typing.Callable
    covers: tuple = ()
    stdin: str | None = None
    jobs: list | None = None
    ff_tool: str = "ffmpeg"
    # Not run by default: too slow for a routine pass, with the reason.
    slow: str | None = None


CASES: list[Case] = []


def add(id, group, bm, ff, out, check, **kw):
    CASES.append(Case(id, group, bm, ff, out, check, **kw))


def convert(id, group, args, out, check, bm=(), ff=(), **kw):
    """Use identical arguments except for explicitly specified options."""
    add(id, group, [*QUIET, *args, *bm, "{out}"], [*QUIET, *args, *ff, "{out}"], out, check, **kw)


# Video decode: the pictures must be the same as FFmpeg's, bit for bit where the standard says so.
for name, src, exact in (
    ("h264-720p", "h264_6s", None), ("h264-1080p", "h264_1080_4s", None), ("hevc-720p", "hevc", None),
    ("hevc-10bit-720p", "hevc10", None), ("vp9-720p", "vp9", None), ("vp8-720p", "vp8", None),
    ("av1-720p", "av1", None), ("mpeg2-720p", "mpeg2", 45), ("mpeg4-720p", "mpeg4", 45),
    ("mjpeg-720p", "mjpeg", 45), ("prores-720p", "prores", 45), ("ffv1-720p", "ffv1", None),
):
    codec = name.split("-")[0]
    fmt = [*(["-strict", "-1"] if "10bit" in name or codec == "prores" else []), *Y4M]
    convert(f"decode-{name}", "video decode", ["-i", f"{{{src}}}", "-an"], "out.y4m", c.video(exact), bm=Y4M, ff=fmt,
            covers=(f"dec:{codec}",))

# Decode the entire source, including delayed frames at EOF.
for src, count, dims in (
    ("h264_mp4", 600, (1280, 720)), ("h264_1080", 240, (1920, 1080)),
    ("short_gop", 300, (1280, 720)), ("long_gop", 300, (1280, 720)),
):
    convert(f"full-{src}", "full decode", ["-i", f"{{{src}}}", "-an"], "out.y4m",
            c.expected_video(c.video(), count, dims), bm=Y4M, ff=Y4M, covers=("dec:h264",))

for mode in ("bilinear", "bicubic"):
    graph = "scale=640:360:flags=" + mode
    for kind in ("raw", "encoded"):
        raw = kind == "raw"
        enc = Y4M if raw else ["-c:v", "libx264", "-crf", "23"]
        check = c.video(38) if raw else c.video_encode("h264_mp4", pre=f"trim=end=2,{graph},", codec="h264")
        vf = ["-vf", graph]
        convert(f"resize-{mode}-{kind}", "resize", ["-t", "2", "-i", "{h264_mp4}", "-an"],
                "out.y4m" if raw else "out.mp4", c.expected_video(check, 60, (640, 360)),
                bm=[*(["-s", "640x360"] if mode == "bilinear" else vf), *enc], ff=vf + enc, covers=("flt:scale",))

# Video encode at a set bitrate.
for name, enc, out, ff in (
    ("h264-3m", "libx264", "out.mp4", []),
    ("hevc-2m", "libx265", "out.mp4", ["-x265-params", "log-level=error"]),
    ("vp9-2m", "libvpx-vp9", "out.webm", []),
):
    codec = name.split("-")[0]
    convert(f"encode-{name}", "video encode", ["-i", "{v720}", "-c:v", enc, "-b:v", name.split("-")[1][:-1] + "M", "-g", "60",
            "-pix_fmt", "yuv420p"], out, c.video_encode("v720", codec=codec), ff=ff, covers=(f"enc:{codec}",))
convert("encode-h264-crf23", "video encode", ["-i", "{v720}", "-c:v", "libx264", "-crf", "23", "-pix_fmt", "yuv420p"], "out.mp4",
        c.video_encode("v720", codec="h264"), covers=("enc:h264",))
for name, enc, out, args in (("av1", "libsvtav1", "out.mp4", ["-b:v", "800k"]), ("vp8", "libvpx", "out.webm", ["-b:v", "1M"]),
                             ("mpeg2", "mpeg2video", "out.ts", ["-b:v", "3M"]), ("mpeg1", "mpeg1video", "out.ts", ["-b:v", "3M"]),
                             ("mjpeg", "mjpeg", "out.mov", [])):
    convert(f"encode-{name}-360p", "video encode", ["-i", "{v360}", "-c:v", enc, *args], out,
            c.video_encode("v360", codec={"mpeg2": "mpeg2video", "mpeg1": "mpeg1video"}.get(name, name)),
            bm=["-q:v", "90"] if name == "mjpeg" else [], ff=["-q:v", "3"] if name == "mjpeg" else [], covers=(f"enc:{name}",))
for name, enc, out, codec in (("ffv1", "ffv1", "out.mkv", "ffv1"), ("huffyuv", "huffyuv", "out.avi", "huffyuv"),
                              ("utvideo", "utvideo", "out.avi", "utvideo"), ("magicyuv", "magicyuv", "out.avi", "magicyuv")):
    # HuffYUV has no 4:2:0, so both tools get 4:2:2 there.
    fmt = ["-vf", "format=yuv422p"] if name == "huffyuv" else []
    check = c.lossless_video("v360", codec) if not fmt else c.video(45)
    convert(f"encode-{name}-360p", "video encode", ["-i", "{v360}", *fmt, "-c:v", enc], out, check, covers=(f"enc:{name}",))

# A full transcode, the most common request of all.
convert("transcode-720p-to-360p", "video encode", ["-i", "{h264_mp4}", "-t", "5", "-vf", "scale=640:360:flags=bicubic", "-c:v", "libx264",
        "-b:v", "1M", "-g", "60", "-c:a", "copy"], "out.mp4", c.video_encode("h264_mp4", pre="trim=end=5,scale=640:360:flags=bicubic,", codec="h264", audio="copy"),
        covers=("enc:h264", "dec:h264", "flt:scale"))

# Filters over raw video, so the filter itself is most of the time.
for name, graph, tolerance, covers in (
    ("scale-down", "scale=640:360:flags=bicubic", 38, "scale"), ("scale-up", "scale=1920:1080:flags=bicubic", 38, "scale"),
    ("scale-bilinear", "scale=640:360:flags=bilinear", 38, "scale"), ("crop", "crop=640:360:320:180", None, "crop"),
    ("pad", "pad=1440:900:80:90", None, "pad"), ("rotate", "transpose=1", None, "transpose"), ("fps-15", "fps=15", None, "fps"),
    ("deinterlace", "bwdif", 45, "bwdif"), ("sharpen", "unsharp=5:5:1.0:5:5:0.0", 40, "unsharp"),
    ("yuv444", "format=yuv444p", 38, "format"), ("deband", "deband", 38, "deband"),
):
    # Y4M fixes one frame rate in its header, and blood-media writes the input's there. AVI keeps the frame times.
    raw, out = (["-c:v", "rawvideo"], "out.avi") if covers in ("fps", "bwdif") else (Y4M, "out.y4m")
    convert(f"filter-{name}", "filters", ["-i", "{v720}", "-vf", graph], out, c.video(tolerance), bm=raw, ff=raw,
            covers=(f"flt:{covers}",))
convert("filter-overlay", "filters", ["-i", "{v720}", "-i", "{v360}", "-filter_complex", "[0:v][1:v]overlay=40:30:shortest=1[v]", "-map", "[v]"],
        "out.y4m", c.video(40), bm=Y4M, ff=Y4M, covers=("flt:overlay",))
convert("filter-denoise-nlmeans", "filters", ["-i", "{v360}", "-frames:v", "10", "-vf", "nlmeans"], "out.y4m", c.video(35), bm=Y4M, ff=Y4M,
        covers=("flt:nlmeans",), slow="expensive non-local means filter")

for name, graph, check in (
    ("volume", "volume=0.5", c.audio_same(65)), ("equalizer", "equalizer=f=1000:t=q:w=1:g=3", c.audio_same(70)),
    ("channel-swap", "pan=stereo|c0=c1|c1=c0", c.audio_same()), ("tempo", "atempo=1.25", c.signal_stats()),
    ("compressor", "acompressor", c.signal_stats(1.0)), ("loudnorm", "loudnorm=I=-16:TP=-1.5:LRA=11,aresample=48000", c.signal_stats(1.0)),
):
    convert(f"filter-{name}", "filters", ["-i", "{music}", "-af", graph], "out.wav", check, covers=(f"flt:{graph.split('=')[0]}",))
convert("resample-44100", "filters", ["-i", "{music}", "-ar", "44100"], "out.wav", c.audio_same(50, length_slack=256), covers=("flt:aresample",))
# FFmpeg's plain -ac 2 to 16 bits also turns the mix down so that it cannot clip. Its float path mixes at blood-media's level.
FLOAT_STEREO = ["-af", "aformat=sample_fmts=fltp:channel_layouts=stereo"]
convert("downmix-51-stereo", "filters", ["-i", "{surround}"], "out.wav", c.audio_same(40, length_slack=64), bm=["-ac", "2"], ff=FLOAT_STEREO,
        covers=("flt:aresample",))
# This stream asks for a quieter centre and surrounds than the default mix.
convert("downmix-eac3-stream-levels", "filters", ["-i", "{eac3_51}"], "out.wav", c.audio_same(20, length_slack=1536), bm=["-ac", "2"],
        ff=FLOAT_STEREO, covers=("dec:eac3", "flt:aresample"))

# Thumbnails. blood-media takes JPEG quality 1-100 and FFmpeg a quantizer 2-31, so {q} is searched before timing: the
# lowest quality that measures as good as FFmpeg's file.
JPEG = {"bm": ["-q:v", "{q}"], "ff": ["-q:v", "3"]}
for box, src in (("mp4", "h264_mp4"), ("ts", "h264_ts")):
    for label, at in (("keyframe", 8.0), ("mid-gop", 9.5), ("late", 18.3)):
        one = ["-an", "-frames:v", "1"]
        # FFmpeg's input seek on TS can land a GOP late. Seeking early and then trimming is its quickest right answer.
        seek = ["-ss", str(at), "-i", f"{{{src}}}"] if box == "mp4" else ["-ss", str(at - 3), "-i", f"{{{src}}}", "-ss", "3"]
        add(f"thumb-{box}-{label}", "stills", [*QUIET, "-ss", str(at), "-i", f"{{{src}}}", *one, *JPEG["bm"], "{out}"],
            [*QUIET, *seek, *one, *JPEG["ff"], "{out}"], "out.jpg", c.still(src, at), covers=("enc:jpeg", "dec:h264"))
convert("thumb-mp4-320x180", "stills", ["-ss", "9.5", "-i", "{h264_mp4}", "-an", "-frames:v", "1", "-s", "320x180"], "out.jpg",
        c.still("h264_mp4", 9.5, pre="scale=320:180:flags=bicubic,"), covers=("enc:jpeg", "dec:h264", "flt:scale"), **JPEG)
convert("thumb-hevc-png", "stills", ["-ss", "2.5", "-i", "{hevc}", "-an", "-frames:v", "1"], "out.png",
        c.still("hevc", 2.5, slack=1.1), covers=("enc:png", "dec:hevc"))

convert("thumb-long-gop", "stills", ["-ss", "8.2", "-i", "{long_gop}", "-an", "-frames:v", "1", "-s", "320x180"],
        "out.jpg", c.still("long_gop", 8.2, fps=30, pre="scale=320:180:flags=bicubic,"), **JPEG, covers=("enc:jpeg", "dec:h264"))

# Images.
for name, src, out, exact, slack, extra in (
    ("jpg-to-png", "jpg", "out.png", 1, 1.1, {}), ("png-to-jpg", "png", "out.jpg", 0, 1.05, JPEG), ("png-to-bmp", "png", "out.bmp", 1, 1.05, {}),
    ("bmp-to-png", "bmp", "out.png", 1, 1.1, {}), ("png-to-qoi", "png", "out.qoi", 1, 1.05, {}), ("png-to-tiff", "png", "out.tiff", 1, 1.05, {}),
    ("png-to-ppm", "png", "out.ppm", 1, 1.05, {}), ("png-to-tga", "png", "out.tga", 1, 1.05, {}), ("png-to-gif", "png", "out.gif", 0, 1.1, {}),
    ("png-to-jp2", "png", "out.jp2", 0, 1.1, {}),
):
    to = out.split(".")[1]
    convert(f"image-{name}", "stills", ["-i", f"{{{src}}}"], out, c.still(src, exact=bool(exact), slack=slack),
            covers=(f"enc:{to}", f"dec:{name.split('-')[0]}"), **extra)
convert("image-12mp-resize", "stills", ["-i", "{bigjpg}", "-s", "1024x768"], "out.jpg", c.still("bigjpg", pre="scale=1024:768:flags=bicubic,"),
        covers=("dec:jpeg", "enc:jpeg", "flt:scale"), **JPEG)

# Audio encode against the uncompressed source.
for name, src, enc, rate, out in (
    ("opus-music-128k", "music", "libopus", "128k", "out.opus"),
    ("opus-voip-24k", "voice", "libopus", "24k", "out.opus"),
    ("ac3-stereo-192k", "music", "ac3", "192k", "out.ac3"), ("ac3-51-448k", "surround", "ac3", "448k", "out.ac3"),
    ("aac-128k", "music", "aac", "128k", "out.m4a"), ("mp3-192k", "music", "libmp3lame", "192k", "out.mp3"),
    ("vorbis-160k", "music", "vorbis", "160k", "out.ogg"),
):
    voip = "voip" in name
    ff = ["-application", "voip"] if voip else ["-strict", "-2"] if enc == "vorbis" else []
    convert(f"encode-{name}", "audio encode", ["-i", f"{{{src}}}", "-c:a", enc, "-b:a", rate], out, c.audio_encode(src), ff=ff,
            covers=(f"enc:{name.split('-')[0]}",))
for name, src, enc, out in (("flac", "music", "flac", "out.flac"), ("alac", "music", "alac", "out.m4a"), ("wavpack", "music", "wavpack", "out.wv"),
                            ("tta", "music", "tta", "out.tta")):
    convert(f"encode-{name}", "audio encode", ["-i", f"{{{src}}}", "-c:a", enc], out, c.lossless_audio(src, codec=enc), covers=(f"enc:{name}",))

# Audio decode against FFmpeg's decoder.
for name, src, check in (
    ("opus-music", "opus_music", c.audio_decode("music", 60, 960, ("opus_music", "libopus"))),
    ("opus-voip", "opus_voip", c.audio_decode("voice", 60, 960, ("opus_voip", "libopus"))),
    ("ac3-stereo", "ac3_20", c.audio_decode("music", 60, 1536)), ("ac3-51", "ac3_51", c.audio_decode("surround", 60, 1536)),
    ("eac3-51", "eac3_51", c.audio_decode("surround", 60, 1536)), ("aac", "aac", c.audio_decode("music", 60, 1024)),
    ("mp3", "mp3", c.audio_decode("music", 60, 1152)), ("vorbis", "vorbis", c.audio_decode("music", 60, 1024)),
    ("flac", "flac", c.audio_same()), ("alac", "alac", c.audio_same()), ("wavpack", "wavpack", c.audio_same()),
):
    convert(f"decode-{name}", "audio decode", ["-i", f"{{{src}}}", "-c:a", "pcm_s16le"], "out.wav", check,
            covers=(f"dec:{name.split('-')[0]}",))
for name, src, enc, out, check in (
    ("s16-to-s24", "music", "pcm_s24le", "out.wav", c.audio_same()), ("s24-to-s16", "music24", "pcm_s16le", "out.wav", c.audio_same()),
    ("s16-to-f32", "music", "pcm_f32le", "out.wav", c.audio_same()), ("wav-to-aiff", "music", "pcm_s16be", "out.aiff", c.audio_same()),
    ("mulaw", "music", "pcm_mulaw", "out.wav", c.audio_encode("music")), ("adpcm-ima", "music", "adpcm_ima_wav", "out.wav", c.audio_encode("music")),
):
    convert(f"pcm-{name}", "audio decode", ["-i", f"{{{src}}}", "-c:a", enc], out, check, covers=(f"enc:{enc}",))

convert("cut-wav-exact", "audio decode", ["-ss", "3.217", "-t", "1.003", "-i", "{music}"], "out.wav", c.audio_same(), covers=("demux:wav",))

# Stream copy and container changes.
# FFmpeg cannot insert this filter by itself once the header is already written.
ASC = ["-bsf:a", "aac_adtstoasc"]
MP4_FRAG = ["-movflags", "frag_keyframe+empty_moov+default_base_moof"]
for name, src, out, args in (
    ("ts-to-ts", "h264_ts", "out.ts", []), ("ts-to-mp4", "h264_ts", "out.mp4", []), ("mp4-to-ts", "h264_mp4", "out.ts", []),
    ("mp4-to-mkv", "h264_mp4", "out.mkv", []), ("mkv-to-mp4", "h264_mkv", "out.mp4", []), ("ts-to-fmp4", "h264_ts", "out.mp4", MP4_FRAG),
    ("mp4-faststart", "h264_mp4", "out.mp4", ["-movflags", "+faststart"]), ("hevc-hdr10-ts-to-mp4", "hdr10_ts", "out.mp4", []),
    ("dvr-5min-ts-to-mp4", "dvr_ts", "out.mp4", ["-movflags", "+faststart"]), ("dvr-5min-ts-to-mkv", "dvr_ts", "out.mkv", []),
):
    convert(f"copy-{name}", "remux", ["-i", f"{{{src}}}", "-c", "copy", *args], out, c.remux(),
            ff=ASC if name == "ts-to-fmp4" else [], covers=(f"mux:{out.split('.')[1]}", f"demux:{name.split('-to-')[0].split('-')[-1]}"))
convert("copy-ts-clip", "remux", ["-ss", "8", "-t", "6", "-i", "{h264_ts}", "-c", "copy"], "out.ts", c.clip(8, 6), covers=("mux:ts",))
convert("copy-mp4-clip", "remux", ["-ss", "8", "-t", "6", "-i", "{h264_mp4}", "-c", "copy"], "out.mp4", c.clip(8, 6), covers=("mux:mp4",))
convert("copy-ts-stdin", "remux", ["-f", "mpegts", "-i", "pipe:0", "-c", "copy"], "out.ts", c.remux(), stdin="h264_ts", covers=("mux:ts",))
convert("extract-aac", "remux", ["-i", "{h264_mp4}", "-vn", "-c:a", "copy"], "out.m4a", c.audio_same(90, 64), covers=("mux:m4a",))
convert("subtitles-srt-to-vtt", "remux", ["-i", "{srt}"], "out.vtt", c.subtitles, covers=("dec:srt", "enc:webvtt"))

# HLS and DASH.
VOD = ["-f", "hls", "-hls_time", "2", "-hls_list_size", "0", "-hls_playlist_type", "vod", "-hls_segment_filename"]
FMP4 = ["-f", "hls", "-hls_segment_type", "fmp4", "-hls_time", "2", "-hls_list_size", "0", "-hls_playlist_type", "vod", "-hls_segment_filename"]
STEREO = ["-c:v", "copy", "-c:a", "aac", "-ac", "2", "-ar", "48000", "-b:a", "128k"]
convert("hls-ts-copy", "streaming", ["-i", "{h264_ts}", "-c", "copy", *VOD, "{dir}/s%d.ts"], "index.m3u8", c.hls("copy"), covers=("mux:hls",))
convert("hls-fmp4-copy", "streaming", ["-i", "{h264_ts}", "-c", "copy", *FMP4, "{dir}/s%d.m4s"], "index.m3u8", c.hls("copy"), ff=ASC, covers=("mux:hls",))
convert("hls-ts-gop59", "streaming", ["-i", "{h264_gop59_ts}", "-c", "copy", *VOD, "{dir}/s%d.ts"], "index.m3u8", c.hls("copy"), covers=("mux:hls",))
convert("hls-ts-eac3-to-aac", "streaming", ["-i", "{h264_eac3_ts}", *STEREO, *VOD, "{dir}/s%d.ts"], "index.m3u8", c.hls("h264_eac3_ts"),
        covers=("mux:hls", "dec:eac3", "enc:aac"))
convert("hls-fmp4-eac3-to-aac", "streaming", ["-i", "{h264_eac3_ts}", *STEREO, *FMP4, "{dir}/s%d.m4s"], "index.m3u8", c.hls("h264_eac3_ts"),
        covers=("mux:hls", "dec:eac3", "enc:aac"))
convert("hls-live-stdin-eac3-to-aac", "streaming", ["-f", "mpegts", "-i", "-", *STEREO, "-f", "hls", "-hls_time", "2", "-hls_list_size", "24",
        "-hls_flags", "delete_segments+omit_endlist", "-hls_segment_filename", "{dir}/s%d.ts"], "index.m3u8", c.hls("h264_eac3_ts"), stdin="h264_eac3_ts", covers=("mux:hls", "dec:eac3", "enc:aac"))
DASH = ["-f", "dash", "-seg_duration", "2", "-window_size", "0"]
# FFmpeg's DASH muxer refuses the codec tag that MPEG-TS video arrives with.
AVC1 = ["-tag:v", "avc1"]
convert("dash-copy", "streaming", ["-i", "{h264_mp4}", "-c", "copy", *DASH], "manifest.mpd", c.dash(), covers=("mux:dash",))
convert("dash-eac3-to-aac", "streaming", ["-i", "{h264_eac3_ts}", *STEREO, *DASH], "manifest.mpd", c.dash("h264_eac3_ts"), ff=AVC1, covers=("mux:dash", "dec:eac3", "enc:aac"))
add("hls-captions", "streaming",
    [*QUIET, "-i", "{captions_ts}", "-c", "copy", "-hls_captions", "auto", "-master_pl_name", "master.m3u8", *VOD, "{dir}/s%d.ts", "{out}"],
    [[*QUIET, "-i", "{captions_ts}", "-c", "copy", "-master_pl_name", "master.m3u8", *VOD, "{dir}/s%d.ts", "{out}"],
     [*QUIET, "-f", "lavfi", "-i", "movie={captions_ts}[out0+subcc]", "-map", "0:s", "{dir}/captions.vtt"]],
    "index.m3u8", c.captions([(a / 30, z / 30, t) for a, z, t in CAPTION_CUES]), covers=("mux:hls", "dec:eia_608"))

# Analysis.
FACTS = ["-v", "error", "-show_format", "-show_streams", "-of", "json"]
for name, src in (("mp4", "h264_mp4"), ("ts", "h264_eac3_ts"), ("mkv", "h264_mkv"), ("dvr-ts", "dvr_ts")):
    add(f"probe-{name}", "analysis", ["probe", "--json", f"{{{src}}}"], [*FACTS, f"{{{src}}}"], None, c.probe, ff_tool="ffprobe",
        covers=(f"demux:{name.split('-')[-1]}",))
add("loudness-ebur128", "analysis", ["inspect-audio", "--json", "{h264_mp4}"],
    ["-hide_banner", "-nostdin", "-nostats", "-i", "{h264_mp4}", "-vn", "-af", "ebur128=peak=true:framelog=quiet", "-f", "null", "-"], None,
    c.loudness_integrated, covers=("flt:ebur128",))
add("loudness-curve-50ms", "analysis", ["loudness", "-i", "{h264_eac3_ts}"],
    ["-v", "error", "-nostdin", "-copyts", "-i", "{h264_eac3_ts}", "-vn", "-af",
     "asetnsamples=n=2400:p=0,astats=metadata=1:reset=1,ametadata=print:key=lavfi.astats.Overall.RMS_level:file=-", "-f", "null", "-"],
    None, c.loudness_curve, covers=("flt:astats",))
add("framemd5-packets", "analysis", ["framemd5", "{h264_mp4}"],
    ["-v", "error", "-nostdin", "-i", "{h264_mp4}", "-map", "0", "-c", "copy", "-f", "framemd5", "-"], None, c.digest, covers=("mux:framemd5",))

# Agent batches: one process against the processes a caller would otherwise start.
THUMB = {"start": 9.5, "size": "320x180", "quality": 90}
OPUS = {"audio_codec": "opus", "sample_rate": 48000, "channels": 1, "audio_bitrate": "64k"}
F_THUMB = [*QUIET, "-ss", "9.5", "-i", "{h264_mp4}", "-an", "-frames:v", "1", "-s", "320x180", "-q:v", "3", "{dir}/thumb.jpg"]
F_MKV = [*QUIET, "-i", "{h264_mp4}", "-map", "0", "-c", "copy", "{dir}/copy.mkv"]
F_OPUS = [*QUIET, "-i", "{h264_mp4}", "-vn", "-c:a", "libopus", "-ar", "48000", "-ac", "1", "-b:a", "64k", "{dir}/sound.opus"]
C_THUMB = ("thumb.jpg", c.still("h264_mp4", 9.5, pre="scale=320:180:flags=bicubic,"))
C_MKV = ("copy.mkv", c.remux())
C_OPUS = ("sound.opus", c.audio_encode("h264_mp4"))
add("agent-ingest", "agent", ["agent", "run", "@{jobs}"], [["ffprobe", *FACTS, "{h264_mp4}"], F_OPUS, F_THUMB, F_MKV], None,
    c.every(probe=(None, c.probe), thumb=C_THUMB, copy=C_MKV, sound=C_OPUS), covers=("agent:batch",), jobs=[
        {"op": "probe", "input": "{h264_mp4}"}, dict(op="audio", input="{h264_mp4}", output="{dir}/sound.opus", **OPUS),
        dict(op="frame", input="{h264_mp4}", output="{dir}/thumb.jpg", **THUMB), {"op": "remux", "input": "{h264_mp4}", "output": "{dir}/copy.mkv"}])
add("agent-quick-look", "agent", ["agent", "run", "@{jobs}"], [["ffprobe", *FACTS, "{h264_mp4}"], F_THUMB, F_MKV], None,
    c.every(probe=(None, c.probe), thumb=C_THUMB, copy=C_MKV), covers=("agent:batch",), jobs=[
        {"op": "probe", "input": "{h264_mp4}"}, dict(op="frame", input="{h264_mp4}", output="{dir}/thumb.jpg", **THUMB),
        {"op": "remux", "input": "{h264_mp4}", "output": "{dir}/copy.mkv"}])
add("agent-social-clip", "agent", ["agent", "run", "@{jobs}"],
    [[*QUIET, "-ss", "4", "-t", "4", "-i", "{h264_mp4}", "-vf", "scale=640:360:flags=bicubic", "-an", "-c:v", "libx264", "-crf", "23", "{dir}/clip.mp4"],
     [*QUIET, "-i", "{h264_mp4}", "-vn", "-ac", "1", "-ar", "16000", "{dir}/speech.wav"]], None,
    c.every(clip=("clip.mp4", c.video_encode("h264_mp4", pre="trim=start=4:end=8,scale=640:360:flags=bicubic,", codec="h264")),
            speech=("speech.wav", c.audio_same(40, 64))), covers=("agent:batch",), jobs=[
        {"op": "video", "input": "{h264_mp4}", "output": "{dir}/clip.mp4", "start": 4, "duration": 4, "size": "640x360", "crf": 23, "mute": True, "video_codec": "h264"},
        {"op": "audio", "input": "{h264_mp4}", "output": "{dir}/speech.wav", "sample_rate": 16000, "channels": 1}])
