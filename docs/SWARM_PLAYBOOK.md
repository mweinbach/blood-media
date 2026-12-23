# Agent Swarm Playbook

This document defines how to coordinate parallel coding agents (waves of up to 20 concurrent workers) to build out `blood-media` cleanly, with minimal merge conflicts and verifiable conformance at every wave.

## Rules of engagement

1. **One worker, one owned subtree.** A worker may only create/edit files inside its assigned `Owned Path` (plus its own `*_tests.blood`). Workers **never** edit `pkg/media/core/`, `pkg/media/bitstream/`, `pkg/media/io/`, `workspace.blood`, or `apps/blood-media/` unless that path is explicitly in their slice.
2. **Coordinator handles cross-cutting wiring.** If a worker discovers a missing type in `media.core`, it reports the minimal proposal in its completion message rather than editing `media.core` unilaterally (or Wave 1 adds it before Wave 2 starts).
3. **Registry updates:** Workers should only promote a format's `SupportLevel` in `pkg/media/registry/<category>.blood` when explicitly authorized in their brief **and** after conformance tests pass; otherwise report the exact line to update and let the coordinator batch registry promotions at the end of the wave to eliminate merge conflicts.
4. **Honest status only.** Never claim `Read`, `Write`, or `ReadWrite` for partial stubs or untested code paths. Return `fail .Unsupported` for unimplemented sub-profiles.
5. **Every worker runs the finish gate** on its own package (and the workspace if working in an isolated branch/share) before finishing:
   ```sh
   blood check && blood test && blood lint
   ```
6. **Workspace isolation:** When multiple swarm workers edit simultaneously, give each author `workspace: "share"` (or a separate git branch/worktree) and merge verified waves sequentially. Keep readers/verifiers on `inherit`.
7. **Always read the Blood skill first:** Every worker prompt tells the worker to inspect `~/.agents/skills/blood/SKILL.md` (or run `blood guide`) and `.agents/skills/blood-media-contributor/SKILL.md` before writing code.
8. **Wave cap:** Keep at most **12–16 active workers per wave** (comfortably below a 20-worker live ceiling, leaving headroom for 1–2 verifier agents and a coordinator). Kill finished workers only after merging their work.

## Ordered waves

### Wave 0 — Already completed (this scaffold)
- Workspace root (`workspace.blood`, `blood-lint.json`, `.gitignore`, `.gitattributes`, CI).
- Layer 0 (`media.core`, `media.bitstream`, `media.io`, `media.io.fs`) with exact `Rational`/`rescale_ts`, `Limits`, CICP, `SideData`, `BitPos`/`BitWriter`/`read_ue`/`read_se`/`read_uleb128`/`read_ebml_vint`/`FourCc`/`rbsp_unescape_into`, `MemoryCursor`, `Source`/`Sink`, `read_head`.
- Layer 1 package manifests and entry stubs, `media.color` PQ/HLG/sRGB curves, `media.hdr` `dvcC`/`mdcv`/`clli` parsers, `media.container` magic-byte probing (54 formats), `media.pipeline.hex_md5`, `media.registry` split catalog, umbrella `media`, `media.cabi` (`cdylib` + header + `staticlib`), and `apps/blood-media` CLI.

### Wave 1 — Shared primitives & engines (10 workers, run before Wave 2)
| Worker | Owned Path | Deliverables | Oracle / Done Gate |
|---|---|---|---|
| `bitstream-entropy` | `pkg/media/bitstream/entropy/` | CABAC core, VP8/VP9 bool coder, Daala multisymbol EC, rANS, canonical Huffman, Golomb-Rice, CRC-8/16/24/32-MPEG2/32-Ogg, RBSP escape | Round-trip + RFC/ITU vectors + fuzz |
| `io-layers` | `pkg/media/io/` | `Source.Memory`, `Sink.Memory`, `BufferedReader`, `BufferedWriter`, `BitSource`, plus `FileSource`/`FileSink` in `pkg/media/io/fs/` | Unit tests with `MemFs` & `MemoryCursor` |
| `dsp-transforms` | `pkg/media/dsp/transform/` | Radix-2/mixed-radix FFT/IFFT, MDCT/IMDCT, DCT/IDCT-II/III/IV (4/8/16/32/64), ADST/IADST, WHT, DWT 5/3 & 9/7, all window functions | Analytical round-trip (`< 1e-6`), exact integer butterfly tests |
| `dsp-filters` | `pkg/media/dsp/filter/` | Biquad, FIR/IIR, partitioned overlap-save FFT convolver, separable 2D convolution, SAD/SATD/SSE helpers | Impulse/frequency response & reference tests |
| `color-core` | `pkg/media/color/` | Remaining transfer curves (BT.709/1886/2020/LogC/S-Log3/V-Log/Apple Log), primaries + Bradford adaptation, YCbCr/YCgCo/ICtCp/Oklab/JzAzBz matrices, `.cube` LUT parser, pixel-format converter & scaler + dithering | Exact `f64` round-trips, `zimg`/`ffmpeg` oracle |
| `hdr-core` | `pkg/media/hdr/` | Dolby Vision RPU parser/validator/writer (CRC-32, mapping/MMR, NLQ, DM L0–L11/L254/L255, P7->P8.1, L5 crop), HDR10+ ST 2094-40 parser/writer/JSON, ST 2094-50 (Eclipsa), SL-HDR, HDR Vivid, ISO 21496-1 gain map, tone-mapping operators (BT.2390/BT.2446a/Spline/Hable/AgX/ST2094-40/50), HDR10+ <-> DV L1/L6 translation | `dovi_tool`, `hdr10plus_tool`, `ffmpeg` + prefix-truncation fuzz |
| `resample-core` | `pkg/media/resample/` | PCM format/layout converter, DSD1->PCM multi-stage FIR decimator, polyphase Kaiser-sinc resampler (`Quick`–`Mastering`, linear/min phase), RPDF/TPDF/Shibata dithering, ITU-R BS.1770-4/5 & EBU R128 + 4x true peak | `soxr`, EBU Tech 3341/3342 vectors (`+/- 0.1 LU`) |
| `spatial-core` | `pkg/media/spatial/` | Bed downmix/upmix (BS.775/BS.2051), Ambisonics (ACN/FuMa, SN3D/N3D, Wigner-D rotation, SAD/EPAD/AllRAD), VBAP 2D/3D & DBAP panning, binaural HRTF convolution + SOFA loader, ADM/BWF XML (`axml`/`chna`) parser | Analytical energy/symmetry tests + `ffmpeg` |
| `container-traits` | `pkg/media/container/contract.blood` | Canonical `Demuxer` / `Muxer` API conventions, shared packet/index/seek-table helpers, chapter/tag/attachment helpers | Compiles with 2 synthetic round-trip tests |
| `filter-runtime` | `pkg/media/filter/` | Graph execution (push/pull), pad format/color/HDR/layout negotiation, `-filter_complex` parser, `SideData` propagation rules | Multi-node synthetic graph tests |

### Wave 2 — Core containers, lossless/essential codecs, subtitles & pipeline (16 workers)
| Worker | Owned Path | Deliverables | Oracle |
|---|---|---|---|
| `c-isobmff` | `pkg/media/container/isobmff/` | MP4/MOV/M4A/fMP4/CMAF demux+mux, `elst`, `stbl`, `moof`/`traf`, `dvcC`/`dvvC`/`dvwC`, `mdcv`, `clli`, `colr`, `amve`, `iacb`, codec config boxes, chapters/tags | `ffmpeg`, `ffprobe` |
| `c-matroska` | `pkg/media/container/matroska/` | MKV/WebM demux+mux, `Cues`, `Cluster`, `SimpleBlock`/`BlockGroup`, `BlockAdditionMapping` (DV/T.35), `Colour`/`MasteringMetadata`, chapters, attachments, tags, header-stripping/zlib | `ffmpeg`, `ffprobe` |
| `c-mpegts` | `pkg/media/container/mpegts/` | MPEG-TS/M2TS/MPEG-PS demux+mux, PAT/PMT/PCR/PES, dual-layer DV BL+EL | `ffmpeg` |
| `c-ogg` | `pkg/media/container/ogg/` | Ogg demux+mux, CRC-32, chaining, bisection granulepos seek | `ffmpeg` |
| `c-riff` | `pkg/media/container/riff/` | WAV/RF64/BW64 (`axml`/`chna`) + AVI/OpenDML demux+mux | `ffmpeg` |
| `c-caf-aiff` | `pkg/media/container/caf/` | AIFF/AIFC + CAF demux+mux | `ffmpeg` |
| `c-raw` | `pkg/media/container/legacy/` | IVF, Y4M, Annex-B, ADTS, native FLAC, MP3 (ID3v1/v2/APEv2/Xing/VBRI) demux+mux | `ffmpeg` |
| `s-iamf` | `pkg/media/spatial/iamf/` + `oar/` | IAMF v1.1/v2.0 (Eclipsa Audio) demux/mux + OAR v1.0 loudspeaker/binaural renderer | `iamf_tools`, `ffmpeg` |
| `v-raw-ffv1` | `pkg/media/video/{raw,ffv1,mjpeg}/` | RawVideo, FFV1 (v1/v3, bit-exact), MJPEG decode+encode | `ffmpeg` `framemd5` |
| `a-pcm-lossless` | `pkg/media/audio/{pcm,flac,alac}/` | All PCM + G.711, FLAC (RFC 9639, MD5, dec+enc), ALAC (dec+enc) | `flac`, `ffmpeg` |
| `a-opus` | `pkg/media/audio/opus/` | Opus (SILK, CELT, Hybrid, mapping 0/1/2/3/255) decode (and encode in Wave 3) | `opusdec`, RFC 8251 vectors |
| `a-mpeg-vorbis` | `pkg/media/audio/{mpeg,vorbis}/` | MP1/MP2/MP3 (gapless) + Vorbis decode (+ MP3/Vorbis encode in Wave 3) | `ffmpeg`, `mpg123`, `oggdec` |
| `a-aac` | `pkg/media/audio/aac/` | AAC-LC + ASC/ADTS/LATM decode (+ HE-AAC SBR/PS in Wave 3, encode in Wave 3/4) | `ffmpeg` |
| `img-core` | `pkg/media/image/{png,jpeg,gif,bmp,pnm,qoi}/` | PNG/APNG (`cICP`/`mDCV`/`cLLI`), JPEG (+ ISO 21496-1 gain map), GIF, BMP, PNM/PFM, QOI | `ffmpeg` |
| `sub-text` | `pkg/media/subtitle/{srt,webvtt,ass,tx3g}/` | SRT, WebVTT, ASS/SSA, `mov_text` (`tx3g`) parse+write+convert | `ffmpeg` |
| `pipe-remux-cli` | `pkg/media/pipeline/` + `apps/blood-media/` | Full `probe`, `remux`, `inspect-hdr`, `inspect-audio`, `h264/hevc_mp4toannexb`, `dovi_rpu`, `hdr10plus`, `aac_adtstoasc`, `extract_extradata`, `setts`, `framemd5` | `ffmpeg` differential remux |

*Milestone after Wave 2:* `blood-media` probes and remuxes real MP4/MKV/TS/WebM/WAV/FLAC/Ogg/AVI/IAMF files end-to-end with lossless HDR10/HDR10+/Dolby Vision/spatial metadata preservation, and decodes/encodes lossless audio/video, Opus, MP3, Vorbis, AAC-LC, and core images!

### Wave 3 — Flagship video codecs (H.264, AV1, VP8/VP9), cinema audio (Dolby/DTS), HDR images & core filters (14 workers)
Split massive video codecs internally (e.g. `h264` and `av1` get dedicated multi-pass workers or helper subagents):
- `v-h264-dec` (`pkg/media/video/h264/`): Baseline/Main/High/High 10/4:2:2/4:4:4 bit-exact decoder + SEI.
- `v-av1-dec` (`pkg/media/video/av1/`): Main/High/Professional (8/10/12-bit) bit-exact decoder + film grain + HDR OBUs + AVIF integration.
- `v-vp8-vp9` (`pkg/media/video/{vp8,vp9}/`): VP8 + VP9 (Profiles 0–3) bit-exact decoders.
- `v-mpeg12` (`pkg/media/video/mpeg12/`): MPEG-1/2 video decoder (+ encoder).
- `v-prores-ut` (`pkg/media/video/{prores,utvideo}/`): ProRes (422/4444/XQ) + UtVideo.
- `a-aac-he-enc` (`pkg/media/audio/aac/`): HE-AAC v1 (SBR), HE-AAC v2 (PS), LD/ELD, AAC-LC encoder.
- `a-dolby-core` (`pkg/media/audio/dolby/`): AC-3, E-AC-3, MLP/TrueHD bit-exact bed decoder + `truehd_core` BSF + Atmos JOC/FBA framing passthrough.
- `a-dts-core` (`pkg/media/audio/dts/`): DCA core, XXCH, X96, ExSS, `dca_core` BSF.
- `a-lossless-hi` (`pkg/media/audio/{wavpack,dsd,pcm}/`): WavPack 5, DSD64–1024, ADPCM IMA/MS, DSF/DFF/WV containers.
- `img-pro` (`pkg/media/image/{jxl,j2k,webp,tiff,exr,hdr,tga}/`): JPEG XL, JPEG 2000, WebP, TIFF, OpenEXR, Radiance HDR, TGA.
- `sub-bitmap-xml` (`pkg/media/subtitle/{ttml,cea,pgs,vobsub}/`): TTML/IMSC1, CEA-608/708, HDMV PGS, VobSub + SDR-in-HDR burn-in helper.
- `c-flv-heif` (`pkg/media/container/{flv,isobmff}/`): FLV + Enhanced RTMP v2, HEIF/HEIC/AVIF item-grid + `tmap` gain maps, `image2`.
- `flt-video-audio` (`pkg/media/filter/{video,audio,metrics}/`): `scale`, `crop` (with DV L5 update), `pad`, `transpose`, `fps`, `setpts`, `trim`, `overlay`, `colorspace`, `tonemap`, `lut3d`, `psnr`, `ssim`, `xpsnr`, `aresample`, `volume`, `loudnorm`, `ebur128`, `pan`, `equalizer`, `acompressor`, `convolver`, `binaural`, `iamf_render`, `ambi_rotate`, `testsrc`, `sine`.
- `pipe-transcode-cabi` (`pkg/media/pipeline/` + `pkg/media/cabi/`): Full multi-input transcode loop, `-map`, FFmpeg-compatible CLI flags, streaming `bmedia_demuxer_*` / `bmedia_decoder_*` / `bmedia_pipeline_*` C11/WASM ABI.

### Wave 4 — HEVC/MV-HEVC, AV2 v1.0.0, encoders, DTS-HD MA, MPEG-H 3D, xHE-AAC, MXF & streaming (12 workers)
- `v-hevc-dec` (`pkg/media/video/hevc/`): Main/Main 10/12, RExt, MV-HEVC, DV `UNSPEC62`/`63`, bit-exact decoder + `hevc_mp4toannexb`.
- `v-av2-dec` (`pkg/media/video/av2/`): AOMedia AV2 v1.0.0 (2026) bit-exact decoder + AFGS1 + HDR OBUs + AVIF2.
- `v-h264-enc` (`pkg/media/video/h264/encode/`): Clean-room H.264 encoder (I/P/B, CRF/ABR/lossless, CABAC/CAVLC).
- `v-av1-enc` (`pkg/media/video/av1/encode/`): Clean-room AV1 encoder (8/10-bit, HDR metadata OBUs, tiles).
- `v-classic-mez` (`pkg/media/video/{mpeg4,vc1,theora,dnx,cineform,dv,huffyuv,magicyuv}/`): MPEG-4 Part 2, VC-1/WMV3, Theora, DNxHD/HR, CineForm, DV, HuffYUV, MagicYUV.
- `a-dts-hd` (`pkg/media/audio/dts/`): DTS-HD HRA, DTS-HD MA (XLL bit-exact lossless), LBR.
- `a-mpegh` (`pkg/media/audio/mpegh/`): MPEG-H 3D Audio (ISO/IEC 23008-3).
- `a-xheaac-opus-enc` (`pkg/media/audio/aac/usac/`, `pkg/media/audio/opus/encode/`): xHE-AAC/USAC decoder + Opus encoder.
- `a-classic-bt` (`pkg/media/audio/{ape,tta,wma,speech,bluetooth}/`): APE, TTA, WMA, AMR-NB/WB, Speex, G.722, SBC, LC3 + containers.
- `c-mxf-asf-stream` (`pkg/media/container/{mxf,asf,streaming}/`): MXF OP1a/OPAtom, ASF, HLS/DASH manifest parse+write, LATM.
- `hdr-dv-fel-adv` (`pkg/media/hdr/`): Dolby Vision FEL composition, P5 IPT-PQ-C2 reshaping pipeline, ST 2094-50 LUT/gain application, AFGS1 grain synthesis filter.
- `flt-advanced` (`pkg/media/filter/`): `bwdif`, `deband`, `unsharp`, `nlmeans`, `atempo`, `subtitles`, `filmgrain`, `st2094_50`/`av1_metadata`/`av2_metadata`/`vp9_superframe` BSFs.

### Wave 5 — VVC (H.266), HEVC/AV2 encoders, long-tail legacy, AC-4, DTS:X/Atmos extras & SIMD tuning (10+ workers)
- `v-vvc-dec` (`pkg/media/video/vvc/`): H.266 / VVC Main 10 / 4:4:4 bit-exact decoder + `vvc_mp4toannexb`.
- `v-hevc-av2-enc`: HEVC & AV2 clean-room encoders.
- `v-legacy-tail`: H.263, VP6, FLV1, Cinepak, MS-MPEG4, Lagarith, HAP, Dirac/VC-2, JPEG XS.
- `a-legacy-tail`: AC-4 (ETSI TS 103 190), E-AC-3 JOC (ETSI TS 103 420), DTS:X framing/MDA, TAK, ALS, Shorten, Musepack, ATRAC, GSM, G.726, LDAC/aptX.
- `c-img-sub-tail`: NUT, GXF, RM, SWF, MIDI, HTJ2K, JPEG XR, DPX, ICO, DVB Teletext/Subtitle, ARIB STD-B24, SAMI/MicroDVD/LRC, RTSP/RTP/RTCP/RTMP/SRT framing.
- `perf-simd-sweep`: Profile hot decode/encode/color/resample paths with `blood profile` and add `simd<T, N>` dual-path kernels (`// Kernel:` / `// Reference:` / `// Test:`).
- `perf-wasm-mobile`: Cross-compile & test `wasm32-unknown-unknown` (Clang 19+), `linux-arm64`, `macos-arm64`, `windows-x64`, `ios-arm64`, `android-arm64`.

---

## Ready-to-paste coordinator prompt (for `/swarm` later)

```text
You are coordinating Wave <N> of `blood-media` (pure-Blood native FFmpeg rewrite).
1. Read `AGENTS.md`, `docs/ARCHITECTURE.md`, `docs/TESTING_AND_CONFORMANCE.md`, and `docs/SWARM_PLAYBOOK.md` (Wave <N>).
2. Run `blood run blood_media.main -- summary` to verify current baseline.
3. Spawn workers for Wave <N> using `workspace: "share"` (stay <= 16 concurrent authors, plus 1 verifier on `inherit` once workers finish). Use the worker brief template from `docs/SWARM_PLAYBOOK.md` with exact disjoint owned paths.
4. Keep every worker strictly inside its owned path; do NOT let workers edit `pkg/media/core/` or `pkg/media/registry/` concurrently. Collect any requested `media.core` additions and apply them cleanly in a single coordinator commit before merging workers that need them.
5. As each worker reports done, verify `blood check && blood test && blood lint` passes (0 warnings/advice), merge its changes into `main`, batch-update `pkg/media/registry/<category>.blood` honestly (never above what tests prove), verify `blood build blood_media.main` and `blood build media.cabi --emit cdylib`, kill finished workers to free slots, and push to `main`.
```

## Ready-to-paste worker brief template

```text
You own `<OWNED_PATH>` in `blood-media` (Wave <N>, task `<WORKER_NAME>`).

Read first:
- `AGENTS.md`
- `~/.agents/skills/blood/SKILL.md` (or run `blood guide`)
- `.agents/skills/blood-media-contributor/SKILL.md`
- `<RELEVANT_DOC>` (e.g. `docs/HDR_AND_COLOR.md` or `docs/AUDIO_AND_SPATIAL.md`)
- `docs/TESTING_AND_CONFORMANCE.md`

Scope & spec:
- Implement `<EXACT_DELIVERABLES>` strictly from public spec `<SPEC_CITATION>` (clean-room; NEVER copy GPL/LGPL code).
- Keep the package pure Blood, zero `unsafe`, zero FFI, `caps: []`.
- Enforce `media.core.Limits` before every allocation; return `fail .Unsupported` for unimplemented sub-profiles.
- Preserve all `media.core.SideData` (HDR10, HDR10+, ST 2094-50, Dolby Vision config/RPU/EL, gain maps, spatial metadata, captions, tags).

File ownership:
- Edit ONLY inside `<OWNED_PATH>`.
- Do NOT edit `pkg/media/core/`, `workspace.blood`, or `pkg/media/registry/` (instead list the exact `SupportLevel` promotion and any requested `media.core` change in your final message).

Done when:
1. `<OWNED_PATH>` implements `<DELIVERABLES>` and passes differential checks against `<ORACLE>` (if installed) plus inline unit tests, empty/1-byte/prefix-truncation tests, hostile `Limits` tests, and a seeded fuzz test.
2. `blood check && blood test && blood lint` exits 0 with 0 warnings/advice.
3. No leftover temp files or large binary fixtures.
4. Report: files added/changed, exact test counts, oracle commands/results, any remaining gaps/unsupported sub-profiles, and recommended `media.registry` status update.
```

## Known Blood toolchain notes (`0.0.19`)

- **Linux x86-64 requires `lld`:** GNU `ld.bfd` hits a TLS mismatch on `__blood_heap_allocs` during dev/test linking (`anomalyco/blood#59`, fixed on `dev` for `v0.0.20`). Installing `lld` resolves it automatically (already handled by `env-setup.sh` and CI).
- **Pre-alpha language syntax:** no `let mut`, no `/* */` comments, no `as` casts (use `.to_u64()`), no `+` on `str` (use `.push()` or `"$a$b"`), `"""` requires a newline right after the opening quotes, `pub`/`priv` on every item and struct field, `@derive(Copy)` rejected on `str` and warned on structs > 64 bytes, `blood-lint.json` enforces `{"lexicon": true}` (no namespace-stuttering type names like `media.hdr.HdrFormat`).
