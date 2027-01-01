# blood-media

An all-in-one native media toolkit with a clean-room, **pure-Blood** implementation of FFmpeg's container, codec, HDR, spatial audio, filter, and pipeline stack.

Build it as:
- A single native **`blood-media` CLI** binary
- A pure-Blood library (`media` or individual `media.*` packages, `caps: []`)
- A C11 shared library (`--emit cdylib --emit-header`) or static archive (`--emit staticlib`) via `media.cabi`
- A WebAssembly module (`--target wasm32-unknown-unknown --emit cdylib`) via `media.cabi` (requires Clang 19+ / `wasm-ld`; see [docs/PLATFORMS.md](docs/PLATFORMS.md))

> **Status:** Early workspace scaffold (`0.1.0-dev`), prepared for parallel implementation by an agent swarm. Run `blood run blood_media.main -- summary` (or `blood-media summary`) for live, honest counts of planned vs. implemented formats.

## Design goals

- **Pure Blood & portable:** Zero `unsafe`, zero C/C++/Rust codec dependencies, `caps: []` across the entire media core. Runs identically across Linux, macOS, Windows (experimental in Blood 0.x), Apple mobile/spatial targets, Android, and WebAssembly.
- **Every format, classic to 2026:** MP4/MOV/fMP4, Matroska/WebM, MPEG-TS/M2TS/PS, Ogg, WAV/RF64/BW64, AVI, AIFF/CAF, FLV/Enhanced RTMP, MXF, ASF, IAMF, FLAC/WavPack/DSF/DFF, HLS/DASH; video from raw/MPEG-1/2/4/ProRes/DNxHR/FFV1/VP8/VP9/H.264 to **HEVC (incl. MV-HEVC), VVC, AV1, and AV2 v1.0.0**; audio from PCM/DSD/FLAC/ALAC/MP3/Vorbis/AAC/xHE-AAC/Opus to **AC-3/E-AC-3/TrueHD/AC-4, DTS/DTS-HD MA, and MPEG-H 3D**; still/HDR images (PNG/APNG, JPEG/Ultra HDR, J2K/HTJ2K, JPEG XL, WebP, TIFF, OpenEXR, DPX, QOI, AVIF/AVIF2/HEIC); text & bitmap subtitles.
- **First-class HDR:** Static HDR10 (ST 2086 + CLLI), HLG, **HDR10+ (ST 2094-40)** & HDR10+ Advanced, **Dolby Vision** (`dvcC`/`dvvC`/`dvwC`, profiles 5/7/8/9/10/20, RPU, MEL/FEL, DV2 signaling), **Eclipsa Video (SMPTE ST 2094-50:2026)**, SL-HDR (ST 2094-20), HDR Vivid (CUVA), **ISO/TS 21496-1 gain maps**, and AFGS1/H.274/AV1 film grain — carried end-to-end as `SideData` and never silently dropped.
- **High-quality & spatial audio:** High-resolution PCM/DSD, polyphase Kaiser-windowed sinc resampling, noise-shaped dithering, ITU-R BS.1770 / EBU R128 loudness, **IAMF v1.1/v2.0 (Eclipsa Audio)**, **OAR v1.0**, Ambisonics (FOA/HOA), ADM/BWF & S-ADM, Atmos/JOC/TrueHD & DTS:X metadata/beds, VBAP/DBAP panning, and SOFA HRTF binaural rendering.
- **Safe on untrusted input:** Explicit `media.core.Limits` on every parser/decoder, Blood checked arithmetic by default, and mandatory differential-oracle + fuzz testing.

## Quick start

Use the latest [Blood](https://github.com/anomalyco/blood) toolchain and Clang 16+. The workspace has been tested with Blood `0.0.23`. For `wasm32-unknown-unknown`, use Clang 19+ and `wasm-ld`.

When upgrading from 0.0.22, run `blood update` and check `blood --version`. The workspace uses only local packages and the standard library, so there is no lockfile to refresh. Blood 0.0.23 [stores compiler caches outside the checkout](docs/PLATFORMS.md#workspace-cache).

```sh
# Check, test, and lint the workspace
blood check
blood test
blood lint

# Build the CLI binary
mkdir -p build include/generated
blood build blood_media.main -o build/blood-media
./build/blood-media summary
./build/blood-media probe sample.mkv --json
./build/blood-media formats --implemented
./build/blood-media codecs video

# Build the C11 shared library + generated header
ext=so
if [ "$(uname -s)" = Darwin ]; then ext=dylib; fi
blood build media.cabi --emit cdylib \
  --emit-header include/generated/blood_media.h \
  -o "build/libblood_media.$ext"

# Build a static archive (Linux ELF / Apple arm64)
blood build media.cabi --emit staticlib -o build/libblood_media.a
```

## Media jobs for agents

Use the CLI from a tool runner with JSON on stdin or pass a local job file. The same native pipeline handles regular CLI commands and agent requests.

```sh
./build/blood-media docs video
./build/blood-media agent docs search sample_rate
./build/blood-media agent tools
./build/blood-media agent plan '{"op":"video","input":"clip.mp4","output":"short.mp4","start":2,"duration":5,"video_codec":"h264"}'
./build/blood-media agent run '{"op":"image","input":"photo.png","output":"preview.jpg","size":"640x480"}'
```

See the [agent CLI guide](docs/AGENT_CLI.md) for JSON Schemas, ordered batches, video edits, thumbnails, audio extraction, replacement soundtracks and error handling.

## Raw Dolby audio and HLS output

The CLI reads raw AC-3 and E-AC-3 syncframes, including a 5.1 AC-3 core with dependent E-AC-3 rear channels. The demuxer keeps the core and its extensions together so the decoder can produce 7.1 PCM.

```sh
./build/blood-media convert -i input.eac3 -c:a pcm_s16le output.wav
```

For HLS, use a single streaming input. Video is copied, so keyframe spacing determines where segments can start. Audio can be copied, disabled with `-an`, or transcoded. These examples create a rolling TS playlist from stdin and a complete fragmented MP4 presentation from a file.

```sh
cat input.ts | ./build/blood-media convert -f mpegts -i - -c:v copy -c:a aac \
  -hls_time 2 -hls_list_size 5 -hls_flags delete_segments+omit_endlist live/index.m3u8

./build/blood-media convert -i input.ts -c:v copy -c:a aac -hls_segment_type fmp4 \
  -hls_playlist_type vod -hls_segment_filename 'clip_%05d.m4s' vod/index.m3u8
```

The CLI currently selects one audio stream. Segment filenames accept one `%d` or zero-padded `%0Nd` field. Keep segments beside the playlist or supply `-hls_base_url` for a separate media directory.

## Apple Silicon on macOS

The standard `blood-media` build on macOS automatically uses [VideoToolbox](docs/HWACCEL.md#apple-silicon-on-macos) for supported video operations. Check each Mac’s decode and encode support with the same executable.

```sh
mkdir -p build
./build/blood-media hwaccels --codecs
./build/blood-media hwaccels --codec av1 --json
./build/blood-media hwaccels --codec prores
./build/blood-media -i input.mp4 -c:v hevc output.mp4
./build/blood-media -hwaccel none -i input.mp4 -c:v hevc software.mp4
./build/blood-media -i input.y4m -c:v prores_videotoolbox -profile:v hq output.mov
./build/blood-media bench-videotoolbox --codec all
```

Each Mac reports decode and encode support separately, down to individual ProRes profiles. AV1 and VP9 are decode-only in this adapter. Plain codec names allow automatic hardware selection with CPU fallback. Explicit VideoToolbox requests require hardware unless you pass `--hwaccel-fallback cpu`. The benchmark times both backends and compares the decoded pixels. See the [supported formats and benchmark method](docs/HWACCEL.md#apple-silicon-on-macos).

## Live studio

Process a Y4M feed through a clocked graph, including optional switching to a second video source. Use `-` for the primary input or output to stream frames through pipes.

```sh
./build/blood-media studio -i camera.y4m -live '[in]temporaldenoise,clarity[out]' -delay 2 program.y4m
./build/blood-media studio --help
```

The [live studio guide](docs/LIVE_STUDIO.md) covers masks, scopes, live curves, capture, HDR, speech processing and hardware requirements. The [OBS AirPlay output](apps/blood-media/obs/README.md) builds separately.

## Documentation

| Document | Purpose |
|---|---|
| [AGENTS.md](AGENTS.md) | Repository routing, invariants, and contributor quick reference |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Workspace DAG, capability boundaries, I/O effects, `SideData`, `Limits`, C-ABI |
| [docs/FORMATS.md](docs/FORMATS.md) | Complete container, codec, HDR, spatial, image, subtitle, and filter roadmap |
| [docs/HDR_AND_COLOR.md](docs/HDR_AND_COLOR.md) | HDR metadata, Dolby Vision, tone mapping, gain maps, and proprietary boundaries |
| [docs/AUDIO_AND_SPATIAL.md](docs/AUDIO_AND_SPATIAL.md) | Resampling, loudness, IAMF/OAR, Ambisonics, ADM, Atmos/DTS:X, and binaural HRTF |
| [docs/TESTING_AND_CONFORMANCE.md](docs/TESTING_AND_CONFORMANCE.md) | Differential oracle verification, fuzzing, `Limits`, and SIMD kernel parity |
| [docs/SWARM_PLAYBOOK.md](docs/SWARM_PLAYBOOK.md) | Wave-by-wave swarm plan, worker slices, ownership rules, and brief templates |
| [docs/PLATFORMS.md](docs/PLATFORMS.md) | Cross-compilation targets, toolchain notes, and C/WASM/Blood embedding |

## Notice on pre-alpha Blood & licensing classes

- Blood itself is pre-alpha (`0.x`) with no backward-compatibility guarantees before 1.0, and its built-in cryptography/TLS is unaudited (`std.crypto.md5` is used here strictly for non-security media integrity checks like `framemd5` and FLAC MD5).
- Each format in `media.registry` and [docs/FORMATS.md](docs/FORMATS.md) carries an explicit `LicenseClass` (`open-royalty-free`, `open-standard`, `patent-encumbered`, `proprietary-spec`) so users know the exact specification and patent status of any codec they ship.

## License

blood-media is available under the [MIT License](LICENSE).
