# Architecture

`blood-media` is structured as a layered, acyclic Blood workspace (`workspace.blood` -> `members: ["pkg/**", "apps/*"]`). Every library package lives under `pkg/media/` with matching `namespace media.*` so package names never collide with Blood's own `pkg/*` (`core`, `color`, `audio`, `image`, `flac`, `ffv1`, `timeline`).

## Dependency DAG

```mermaid
flowchart TD
    core["media.core (caps: [])"]
    hwaccel["media.hwaccel (caps: [])"]
    bits["media.bitstream (caps: [])"]
    io["media.io (caps: [])"]
    iofs["media.io.fs (caps: [.Fs])"]
    dsp["media.dsp (caps: [])"]
    color["media.color (caps: [])"]
    hdr["media.hdr (caps: [])"]
    spatial["media.spatial (caps: [])"]
    resample["media.resample (caps: [])"]
    container["media.container (caps: [])"]
    video["media.video + .{h264,hevc,vvc,av1,av2}"]
    audio["media.audio + .{aac,opus,dolby,dts,mpegh}"]
    image["media.image (caps: [])"]
    subtitle["media.subtitle (caps: [])"]
    filter["media.filter (caps: [])"]
    pipeline["media.pipeline (caps: [])"]
    registry["media.registry (caps: [])"]
    facade["media (umbrella facade, caps: [])"]
    cabi["media.cabi (C11 / WASM @export, caps: [])"]
    cli["apps/blood-media (CLI binary)"]

    hwaccel --> core
    bits --> core
    io --> core
    iofs --> io
    dsp --> core
    color --> dsp
    hdr --> color
    hdr --> bits
    spatial --> dsp
    spatial --> bits
    resample --> dsp
    container --> io
    container --> bits
    container --> hdr
    container --> spatial
    video --> dsp
    video --> bits
    video --> hdr
    audio --> dsp
    audio --> bits
    audio --> spatial
    image --> hdr
    image --> bits
    image --> dsp
    subtitle --> color
    subtitle --> bits
    filter --> hdr
    filter --> spatial
    filter --> resample
    filter --> subtitle
    filter --> hwaccel
    pipeline --> container
    pipeline --> filter
    pipeline --> hwaccel
    registry --> core
    facade --> pipeline
    facade --> registry
    facade --> video
    facade --> audio
    facade --> image
    facade --> hwaccel
    cabi --> facade
    cabi --> hwaccel
    cli --> facade
    cli --> iofs
    cli --> hwaccel
```

## Layer & capability rules

| Layer | Packages | Allowed `caps` | Allowed `ffi` |
|---|---|---|---|
| 0 — Foundation | `media.core`, `media.bitstream`, `media.io`, `media.hwaccel` | `[]` | None |
| 0 — OS I/O edge | `media.io.fs` (future: `media.io.net`) | `[.Fs]` (`[.Net]`) | None |
| 1 — Engines | `media.dsp`, `media.color`, `media.hdr`, `media.spatial`, `media.resample` | `[]` | None |
| 1 — Formats | `media.container`, `media.video*`, `media.audio*`, `media.image`, `media.subtitle` | `[]` | None |
| 1 — Orchestration | `media.filter`, `media.pipeline`, `media.registry` | `[]` | None |
| 2 — Blood facade | `media` | `[]` | None |
| 2 — C11 / WASM ABI | `media.cabi` | `[]` | Export-only `Ffi { symbols: ["bmedia_*"] }` |
| 2 — CLI | `apps/blood-media` | `[.Fs, .Stdio, .Env, .Clock, .Scheduler]` | None |

**Why `caps: []` everywhere in core?**
- Deterministic unit tests and fuzzing with zero filesystem or network access.
- Safe embedding in browsers (`wasm32-unknown-unknown`), sandboxed servers, and mobile apps.
- Compiler-enforced guarantee that a codec cannot open files, spawn processes, or phone home.

## Streaming I/O contract (`media.io`)

Demuxers and muxers never call `std.sys.Fs` directly. Instead they accept:
- `media.io.Source` / `media.io.Sink` (Blood `service`s wired via `provide` by `apps/blood-media` or a caller), or
- `media.io.MemoryCursor` / `[u8]` slices for bounded in-memory parsing and zero-overhead tests.

Non-seekable inputs (pipes, HTTP responses) return `Error.Unsupported` from `Source.seek`. Muxers writing formats that normally put the index at the front (e.g. MP4 `moov`) either seek back on close, emit fragmented output (`MuxOptions.fragmented`), or buffer according to `Limits`.

## Self-contained workspace vs. external `.Blood` packages

Blood's upstream repository ships packages such as `ffv1`, `flac`, `color`, `image`, `timeline`, `brotli`, `lz4`, `xz`, `snappy`, `xml`, and `verify`. Because `blood-media` targets the **latest** pre-alpha Blood release and aims to build offline with zero lockfile drift, the workspace starts completely self-contained (relying only on Blood's `std`, which already includes `std.compress.{deflate,gzip,zstd}`, `std.hash.{crc32,crc32c,xxh64,blake3}`, `std.crypto.{md5,sha256}`, `std.json`, `std.bytes`, and `std.f64`). Adding an external `.Blood` dependency requires an explicit maintainer decision and `package.lock` update.

## `SideData` preservation contract

`media.core.SideData` is carried on `StreamInfo`, `Packet`, and `Frame` (`VideoFrame`, `AudioFrame`, `SubtitleFrame`).
- Demuxers preserve both recognized metadata (tagged with its exact `SideDataKind`) and unknown critical payload (e.g. `ItuTT35`, `Opaque`) up to `Limits.max_side_data_bytes`.
- `media.pipeline.SideDataPolicy.StrictPreserve` (default for remux) fails rather than silently discarding critical HDR or spatial metadata when the target container cannot carry it.
- Filters must propagate unaffected side data and update or invalidate affected side data (for example, `crop` updates Dolby Vision L5 active area; `tonemap` from PQ to SDR updates `ColorDescriptor` and strips obsolete ST 2086/CLLI/HDR10+/RPU side data).

## Untrusted-input safety (`media.core.Limits`)

Every parser/decoder takes a `media.core.Limits` (`default()` or `strict()`):
- Call `limits.check_dimensions(w, h)?` before allocating frame planes.
- Call `media.core.check_byte_limit(n, limits.max_packet_bytes)?` (or `max_extradata_bytes`, `max_frame_bytes`, `max_side_data_bytes`) before allocating variable-length buffers.
- Bound recursive container nesting (EBML, ISOBMFF, RIFF `LIST`, ADM XML) by `limits.max_depth`.
- Rely on Blood's default checked arithmetic (even in `--release`); use `@overflow(wrap)` only where a spec mandates wrap-around (e.g. CRCs, modular arithmetic).

## Parallelism & SIMD

- **Frame/tile/slice parallelism:** Handled inside `media.pipeline` and explicitly requested via `DecodeConfig.threads` / `EncodeConfig.threads` using Blood's structured concurrency (`std.tasks`). `threads == 1` must always remain strictly deterministic.
- **SIMD:** Keep a clean scalar reference implementation for every transform, motion-compensation, loop-filter, color-matrix, and resampling kernel. Add `simd<T, N>` kernels only in dedicated files annotated with the 3-line `// Kernel:`, `// Reference:`, and `// Test:` contract from `blood guide style`.

## C11 & WebAssembly ABI (`media.cabi`)

`media.cabi` follows Blood's `image.cabi` pattern:
- Non-generic `@export("bmedia_*")` functions, no `fails`, no `needs`.
- Caller-owned buffers and opaque handles (future: `bmedia_demuxer_*`, `bmedia_decoder_*`, `bmedia_pipeline_*`).
- `blood build media.cabi --emit cdylib --emit-header include/generated/blood_media.h` emits the C11 header automatically (use `--rt-prefix bmedia_rt_` when linking multiple Blood libraries into one host process).

## Optional future hardware acceleration

The pure-Blood hardware-acceleration service contract, backend/memory/interop catalog, `Accelerator.None` / `Accelerator.Guarded` layers, and opt-in `Accelerator.Emulated` test layer live in `media.hwaccel` (`pkg/media/hwaccel/`, `caps: []`, zero `unsafe`, zero FFI), wired into `media.filter`, `media.pipeline`, `media.cabi` (additive discovery/parsing exports with 0 `wasm32` host imports), and `apps/blood-media` (`provide { Accelerator.None }`). Concrete OS/silicon driver packages (VideoToolbox, Metal, VA-API, NVDEC/NVENC, oneVPL/QSV, AMF, D3D12VA, D3D11VA, MediaFoundation, Vulkan Video, Android MediaCodec, V4L2-M2M/Request, RKMPP, OpenCL, ROCm, WebCodecs, WebGPU) remain intentionally out of the core layers; when added, each lives in an isolated `pkg/media/hwaccel/<backend>/` package and falls back cleanly according to `FallbackPolicy`. See `docs/HWACCEL.md`.

## Package registry split (zero merge conflicts)

`pkg/media/registry/` is split into category files (`containers.blood`, `video.blood`, `audio.blood`, `image_subtitle.blood`, `filters.blood`, `registry.blood`) so parallel swarm workers promoting a format's `SupportLevel` rarely touch the same file. `blood-media summary` queries this registry live.
