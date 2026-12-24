# blood-media

All-in-one, pure-Blood native rewrite of FFmpeg's media stack: containers, video, audio, image, and subtitle codecs (classic through HEVC, VVC, AV1, and AV2 v1.0.0), first-class HDR (HDR10, HLG, HDR10+, Eclipsa Video / ST 2094-50, Dolby Vision, ISO 21496-1 gain maps), high-resolution and spatial audio (IAMF / OAR, Ambisonics, ADM/BWF, Atmos/DTS:X/MPEG-H metadata & beds), filter graph, single CLI (`blood-media`), direct Blood embedding (`media`), and C11/WebAssembly embedding (`media.cabi`).

## Route

- **Before writing Blood code:** read the version-matched Blood skill (`~/.agents/skills/blood/SKILL.md` or run `blood guide`), plus `.agents/skills/blood-media-contributor/SKILL.md`.
- **Architecture, DAG & capability rules:** `docs/ARCHITECTURE.md`
- **Full format & spec matrix (plus oracle tools):** `docs/FORMATS.md`
- **HDR, Dolby Vision, color & gain maps:** `docs/HDR_AND_COLOR.md`
- **High-res audio, resampling, loudness & spatial audio:** `docs/AUDIO_AND_SPATIAL.md`
- **Conformance, differential oracles & fuzzing:** `docs/TESTING_AND_CONFORMANCE.md`
- **Parallel swarm waves, briefs & ownership rules:** `docs/SWARM_PLAYBOOK.md`
- **Cross-platform builds (Linux, macOS, Windows, mobile, WASM, C11):** `docs/PLATFORMS.md`
- **Hardware acceleration hooks (cross-OS / cross-silicon):** `docs/HWACCEL.md`
- **Live progress scoreboard (never copy counts into markdown):** run `blood run blood_media.main -- summary` (or `blood-media summary`).

## Workflow

```sh
blood test -k 'name' pkg/media/path/file_tests.blood   # inner loop (auto-syncs disk)
blood check && blood test && blood lint                # finish gate (must exit 0, 0 warnings/advice)
blood build blood_media.main -o build/blood-media      # release CLI binary
blood build media.cabi --emit cdylib \
  --emit-header include/generated/blood_media.h \
  -o build/libblood_media.so                           # C11 shared library + header
blood build media.cabi --emit staticlib \
  -o build/libblood_media.a                            # static archive (Linux ELF / Apple arm64)
```

Use `blood map pkg/media/core --sig` and `blood show --docs SYMBOL` to inspect live APIs instead of guessing.

## Package map

All library packages live under `pkg/media/` (`namespace media.*`) so they never collide with Blood's own `pkg/*` (`core`, `color`, `audio`, `image`, `flac`, `ffv1`, `timeline`).

- **Layer 0 (foundation):** `media.core`, `media.bitstream`, `media.io`, `media.hwaccel` (`caps: []`), `media.io.fs` (`caps: [.Fs]`)
- **Layer 1 (engines):** `media.dsp`, `media.color`, `media.hdr`, `media.spatial`, `media.resample`
- **Layer 1 (containers & codecs):** `media.container`, `media.video`, `media.video.{h264,hevc,vvc,av1,av2}`, `media.audio`, `media.audio.{aac,opus,dolby,dts,mpegh}`, `media.image`, `media.subtitle`
- **Layer 1 (processing & catalog):** `media.filter`, `media.pipeline`, `media.registry`
- **Layer 2 (surfaces):** `media` (umbrella facade), `media.cabi` (`ffi: Ffi { symbols: ["bmedia_*"] }`, `caps: []`), `apps/blood-media` (CLI binary, `entry: "blood_media.main"`)

## Non-negotiable invariants

1. **Pure Blood, zero `unsafe`, zero C codec libraries.** Every package under `pkg/media/` (except `media.cabi`'s `@export` boundary and `media.io.fs`'s `std.sys.Fs` wrapper) MUST stay `caps: []` with no `ffi`, no C/C++/Rust/asm wrappers, and no `std.os.Libc`. `media.hwaccel` (`pkg/media/hwaccel/`) is a pure-Blood `caps: []` contract package; optional native driver implementations belong only in future, isolated `pkg/media/hwaccel/<backend>/` packages and never replace the pure-Blood baseline.
2. **Self-contained workspace.** Keep `blood-media` free of external `.Blood` `package.lock` dependencies by default so it stays compatible with the latest Blood toolchain immediately (`std.compress` and `std.hash` are already in `std`). Do not add external deps without explicit maintainer approval.
3. **Zero-trust parsing (`media.core.Limits`).** Every demuxer, decoder, and metadata parser accepts `Limits` and validates dimensions, counts, and byte lengths *before* allocating. Never trust a length read from a bitstream. Add truncation/overflow/fuzz tests for every parser.
4. **Never silently drop `SideData`.** HDR static/dynamic metadata (ST 2086, CLLI, HDR10+, ST 2094-50, Dolby Vision config/RPU/EL, ISO 21496-1 gain map), film grain, rotation, ICC, captions, and spatial audio metadata (IAMF, ADM, Atmos/JOC, DTS:X, MPEG-H) travel on `StreamInfo`, `Packet`, and `Frame` as `media.core.SideData`. Remuxers and filters must preserve or explicitly transform them (e.g. `crop` adjusts Dolby Vision L5).
5. **Honest boundaries & honest status.**
   - Return `fail .Unsupported` for unimplemented formats/profiles — never fabricate silent PCM, blank frames, or fake success.
   - Only raise a format's `SupportLevel` in `pkg/media/registry/` after real conformance tests pass.
   - Never mislabel `LicenseClass` or claim decoding of proprietary/NDA-gated algorithms that are only parsed/passed through (e.g. certified Dolby Vision CMv4.0/DV2 authoring, proprietary Atmos/DTS:X spatial internals).
   - Never use `std.crypto` / `std.hash.Blake3` for security/DRM/TLS (unaudited in pre-alpha Blood); MD5/SHA-256/CRC-32 here are strictly for non-security media integrity (FLAC MD5, `framemd5`, RPU CRC).
6. **Clean-room, spec-driven implementation.** Implement from public specifications (RFC, ITU-T, ISO/IEC, SMPTE, ETSI, AOMedia). Use `ffmpeg`, `dav1d`, `aomdec`, `avmdec`, `HM`, `VTM`, `dovi_tool`, `hdr10plus_tool`, `flac`, `opusdec`, `iamf_tools`, etc. strictly as **black-box differential test oracles** — do not copy GPL/LGPL source code.
7. **SIMD kernels must keep scalar parity.** Tune hotspots with Blood `simd<T, N>` only after correctness is proven (and profiled). Every tuned kernel file must carry the 3-line `// Kernel:`, `// Reference:`, and `// Test:` header required by `blood guide style`.
8. **Respect Blood idioms and `blood-lint.json` (`{"lexicon": true}`).**
   - `pub` on exports and exported fields; `priv` on hidden items/fields.
   - `//` and `///` comments only (`/* */` is refused). No `let mut`; use call-site `mut` / `move`.
   - Avoid namespace stutter (`media.hdr.Format`, not `media.hdr.HdrFormat`), keep `@derive(Copy)` off structs > 64 bytes, and avoid wildcard `silent_catch` arms.
   - Avoid unrequested `.sh`/`.py` production tooling, and leave no stray files in `/tmp` or the repo root.
9. **Swarm file ownership.** One worker owns one package or one codec/container subfolder (e.g. `pkg/media/container/matroska/`). Never edit another worker's folder or `pkg/media/core/` unless explicitly assigned. Register completed items only in your category file under `pkg/media/registry/` (or leave registration to the wave coordinator).
