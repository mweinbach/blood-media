# Hardware Acceleration Architecture (`media.hwaccel`)

The portable CLI and libraries use the pure-Blood `media.hwaccel.Accelerator` contract with `caps: []`. The default provider is `Accelerator.None`. The static catalog describes target APIs and default memory types. Use live device discovery for the current executable. `Accelerator.Emulated` is a test provider only.

## Apple Silicon on macOS

The opt-in `blood_media_macos.main` executable uses the Apple media engine for H.264/AVC and HEVC/H.265. Build natively on arm64 macOS with the Xcode Command Line Tools and Blood 0.0.22. The executable links VideoToolbox, CoreMedia, CoreVideo and CoreFoundation. The portable CLI, C ABI and WebAssembly builds keep their existing dependencies.

```sh
mkdir -p build
blood build blood_media_macos.main --release --opt 3 --lto off -o build/blood-media-macos
B=./build/blood-media-macos
"$B" hwaccels --implemented

# CPU encode, hardware encode, hardware decode, and hardware transcode
"$B" -i input.y4m -c:v h264 cpu.mp4
"$B" -i input.y4m -c:v h264_videotoolbox apple.mp4
"$B" -hwaccel videotoolbox -i apple.mp4 -c:v rawvideo decoded.y4m
"$B" -hwaccel videotoolbox -i apple.mp4 -c:v hevc_videotoolbox output.mp4
```

Use `-hwaccel videotoolbox` before `-i` for decoding. Use `-c:v h264_videotoolbox` or `-c:v hevc_videotoolbox` for encoding. Plain codec names select CPU encoding. At the default log level, the CLI prints the active backend for each video stage. An explicit request fails when the requested session cannot open. To allow software fallback at selection or open, pass `--hwaccel-fallback cpu`. A failure after the session starts stops the conversion. The CLI does not replay a partly consumed stream.

The adapter in `pkg/media/hwaccel/videotoolbox/` checks packet boundaries, parameter sets, resource limits and handles. The system framework bindings live in `apps/blood-media-macos/native/session.c`. The host wraps the provider in `Accelerator.Guarded`. It probes available operations locally, requires hardware at session creation and checks the active hardware property for each session. A VM or sandbox can deny access to the media engine. In that case the provider exposes no usable hardware for the blocked operation.

### Supported inputs and outputs

- Use progressive, video-range, 8-bit planar YUV 4:2:0. Dimensions must be even, from 16 through 4096 on each axis, and supported by the actual session. Individual codec, profile and system limits can be tighter.
- Decode accepts one complete access unit per packet with four-byte NAL lengths and one fixed set of parameter sets in avcC or hvcC. MP4 is the tested container. The synchronous provider emits one frame per access unit. Use CPU decoding for reordered streams, interlaced material, in-band parameter changes or Annex B.
- Encoding produces length-prefixed H.264 Baseline or HEVC Main with no B-frames. The muxer obtains the configuration record from the first real sample. Use MP4 output. Average bitrate maps to the VideoToolbox average bitrate property. Constant quality uses a linear mapping to Apple's quality scale and has no exact CRF equivalence.
- CPU-resident planes are copied to and from video-range NV12 pixel buffers, including when both stages use VideoToolbox. This path has no zero-copy filtering, Metal, HDR or 10-bit support. The catalog's `CVPixelBuffer` default describes the native API. Live codec capabilities report CPU memory at the Blood interface.

### Reproducing the software comparison

Run `./build/blood-media-macos bench-videotoolbox` on an idle Mac. No fixture downloads or retained media files are needed. The command generates 30 moving 1280×720 8-bit 4:2:0 frames at 30 fps, requests 3 Mb/s with a 60-frame keyframe interval, warms each path once and reports the median of three full in-memory transcodes. Timings include session setup, copies, demux, drain and mux. They exclude test pattern generation and disk I/O.

Both decoders read the same hardware-produced MP4. The command verifies frame counts, strict backend selection and equality of all decoded Y, U and V samples. It computes luma PSNR against the source using the software decoder for both encodes. Compare the reported byte counts and PSNR alongside fps. Short-clip bitrate control, quality, machine load and resolution affect these results. The synthetic clip provides a smoke test and a local comparison, with no claim of general codec conformance.

#### Example from an Apple M5 Max

This run used a native arm64 release build with Blood 0.0.22, optimization level 3 and LTO disabled. Each row covers a full in-memory video pipeline. Decode timings include Y4M output.

| Operation | Pure Blood | VideoToolbox | Speedup |
|---|---:|---:|---:|
| H.264 encode | 20.6 fps | 193.6 fps | 9.39× |
| H.264 decode | 433.5 fps | 1174.5 fps | 2.71× |
| HEVC encode | 16.3 fps | 167.7 fps | 10.27× |
| HEVC decode | 233.2 fps | 1323.7 fps | 5.68× |

Both decoders returned identical planes for all 30 frames of each hardware-produced file. The H.264 hardware encode used 421,602 bytes at 43.39 dB luma PSNR, versus 352,506 bytes at 48.61 dB for software. HEVC used 434,396 bytes at 46.60 dB on hardware and 371,082 bytes at 45.33 dB on software. The encoders produced different bitrates over this one-second clip, so the speed comparisons do not establish equal quality at a fixed output size.

## Architecture & layering

```mermaid
flowchart LR
    cli["apps/blood-media<br/>provide { Accelerator.None }"]
    drv["apps/blood-media-macos<br/>VideoToolbox host + Apple layer"]
    guard["Accelerator.Guarded<br/>(ResourceLimits + Limits)"]
    svc["media.hwaccel.Accelerator<br/>(caps: [], default None)"]
    flt["media.filter.negotiate<br/>(MemoryKind, HwUpload/Download/Map)"]
    pipe["media.pipeline<br/>HwRuntime, VideoDecoderSession,<br/>VideoEncoderSession, *_with_hw"]
    cabi["media.cabi<br/>bmedia_hwaccel_* (0 wasm imports)"]

    cli --> pipe
    drv --> pipe
    drv --> guard --> svc
    pipe --> svc
    pipe --> flt
    flt --> svc
    cabi --> pipe
```

- **Why `media.core.VideoFrame` stays strictly CPU-resident:** Blood uses `linear struct` + `defer` (not implicit `Drop` destructors). Keeping `VideoFrame` CPU-only guarantees that dropping a `VideoFrame` inside `media.filter` can never silently leak a GPU handle (`CVPixelBufferRef`, `VASurfaceID`, `VkImage`, `ID3D12Resource`, `AHardwareBuffer`, or `dma-buf` fd). Hardware-resident frames travel as `media.hwaccel.VideoFrameData.Hw(SurfaceFrame)` and are released via `Accelerator.release_surface(id)` (or `OwnedSurface` linear guard / `release_frame_list`).

## OS × silicon × backend matrix

| Backend (`name`) | ID | Native API / library | Default memory | Decode mode | Target OS | Silicon vendors | Interop / sync |
|---|---:|---|---|---|---|---|---|
| `videotoolbox` | 2 | VideoToolbox / CoreVideo (`VideoToolbox.framework`) | `CvPixelBuffer` | Bitstream | macOS, iOS, iPadOS, tvOS, visionOS, Mac Catalyst, watchOS | Apple, Intel, AMD | `IoSurfaceId` / `IoSurfaceMachPort` (implicit) |
| `metal` | 3 | Metal / MPS (`Metal.framework`) | `MetalTexture` | Filter/compute | macOS, iOS, iPadOS, tvOS, visionOS, Mac Catalyst | Apple, Intel, AMD | `IoSurfaceId` / `CVMetalTextureCache` |
| `vaapi` | 4 | libva (`libva.so.2`) | `VaSurface` | Stateless | Linux, FreeBSD | Intel, AMD, NVIDIA (bridge), VirtIO | `DmaBufFd` + `SyncFileFd` / `VaSurfaceId` |
| `cuda` (`Nvcodec`) | 5 | nvcuvid / nvEncodeAPI / CUDA Driver (`libnvcuvid.so.1` / `nvcuvid.dll`) | `CudaDevice` | Hybrid | Linux, Windows | NVIDIA | `OpaqueFd` / `Win32NtHandle` / `Win32D3d11Texture` + timeline semaphore |
| `qsv` | 6 | oneVPL (`libvpl.so.2` / `libvpl.dll`) | `Opaque` | Bitstream | Linux, Windows | Intel | `VaSurfaceId` / `Win32D3d11Texture` |
| `amf` | 7 | AMD AMF (`amfrt64.dll` / `libamfrt64.so.1`) | `Opaque` | Bitstream | Windows, Linux | AMD | `Win32D3d11Texture` / `DmaBufFd` |
| `d3d12va` | 8 | `ID3D12VideoDevice` / `ID3D12VideoEncoder` (`d3d12.dll`) | `D3d12Resource` | Stateless | Windows | Intel, AMD, NVIDIA, Qualcomm, Microsoft | `Win32NtHandle` + `ID3D12Fence` timeline semaphore |
| `d3d11va` | 9 | `ID3D11VideoDevice` / DXGI (`d3d11.dll`) | `D3d11Texture2d` | Stateless | Windows | Intel, AMD, NVIDIA, Qualcomm, Microsoft | `Win32D3d11Texture` / `Win32NtHandle` |
| `mediafoundation` | 10 | `IMFTransform` / MFPlat (`mfplat.dll`) | `MediaFoundationSample` | Bitstream | Windows (incl. WoA) | Qualcomm, Intel, AMD, NVIDIA, Microsoft | DXGI device manager |
| `vulkan` | 11 | `VK_KHR_video_queue` / decode / encode (`libvulkan.so.1` / `vulkan-1.dll`) | `VulkanImage` | Stateless | Linux, Windows, Android, FreeBSD, macOS/iOS | NVIDIA, AMD, Intel, Qualcomm, Arm, Imagination, Apple, Samsung, Google | `DmaBufFd` / `Win32NtHandle` / `AHardwareBufferPtr` + timeline semaphore |
| `mediacodec` | 12 | `AMediaCodec` / `AHardwareBuffer` (`libmediandk.so`) | `AHardwareBuffer` | Bitstream | Android | Qualcomm, Google, MediaTek, Samsung, Arm, Rockchip, Amlogic | `AHardwareBufferPtr` + `SyncFileFd` |
| `v4l2m2m` | 13 | Linux V4L2 stateful M2M (`/dev/video*`) | `DmaBuf` | Bitstream | Linux | Broadcom, Qualcomm, MediaTek, Samsung, Amlogic, NXP, TI, NVIDIA, VirtIO | `DmaBufFd` |
| `v4l2request` | 14 | Linux V4L2 stateless Request API (`/dev/media*` + `/dev/video*`) | `DmaBuf` | Stateless | Linux | Rockchip, Allwinner, Broadcom, Amlogic, MediaTek, NXP, Qualcomm | `DmaBufFd` + `SyncFileFd` |
| `rkmpp` | 15 | Rockchip MPP / RGA (`librockchip_mpp.so.1`) | `MppBuffer` | Bitstream | Linux | Rockchip | `DmaBufFd` |
| `opencl` | 16 | OpenCL ICD (`libOpenCL.so.1` / `OpenCL.dll`) | `OpenClImage` | Filter/compute | Linux, Windows, Android, FreeBSD, macOS | Intel, AMD, NVIDIA, Qualcomm, Arm, Apple | `VaSurfaceId` / `OpaqueFd` / `cl_khr_sharing` |
| `webcodecs` | 17 | W3C WebCodecs (`VideoDecoder` / `VideoEncoder` / `ImageDecoder`) | `WebCodecsFrame` | Bitstream | Browser (`wasm32`) | Host-managed | `WebCodecsId` (via separate host-import package) |
| `webgpu` | 18 | W3C WebGPU (`GPUDevice` / WGSL) | `WebGpuTexture` | Filter/compute | Browser (`wasm32`), Linux, Windows, Android, macOS, iOS | Host-managed | `WebCodecsId` / native sharing |
| `drm` | 19 | Linux DRM PRIME (`libdrm.so.2`) | `DmaBuf` | Transfer/interop | Linux | All KMS/DRM SoCs & GPUs | `DmaBufFd` |
| `vdpau` | 20 | `libvdpau` (`libvdpau.so.1`) | `VdpauSurface` | Stateless | Linux, FreeBSD | NVIDIA, AMD | `OpaquePtr` (legacy decode) |
| `rocm` | 21 | AMD ROCm / HIP (`libamdhip64.so`) | `RocmDevice` | Filter/compute | Linux, Windows | AMD | `OpaqueFd` / `Win32NtHandle` |
| `custom` | 255 | Caller-supplied `Accelerator` layer (ASIC/FPGA/C-ABI/Wasm host) | `Opaque` | Bitstream | All | Any | `OpaquePtr` / `ExternalHandleKind` |

Special sentinel IDs: `none` (`0`, CPU baseline) and `auto` (`1`, preference-order selection).

## `std.os.target()` caveat (Blood `0.0.19`)

`TargetOs.current_compile_time()` uses Blood's intrinsic `std.os.target()` (`caps: []`, safe on `wasm32`), which currently exposes four coarse variants: `Linux`, `MacOs`, `Windows`, and `Wasm`. It folds **Android** into `.Linux` and **iOS / iPadOS / tvOS / visionOS / watchOS / Mac Catalyst** into `.MacOs`. Mobile/XR embedders and concrete backend layers should pass their exact `TargetOs` explicitly via `DeviceInfo.target_os` and `SelectionRequest.target_os` / `HwPipelineConfig.target_os` (or `--target android` / `--target ios` in `blood-media hwaccels`).

## Multi-backend stacking & handle tagging

Every concrete backend should be written as a **wrapping layer**:

```blood
pub layer Accelerator.Vaapi: Accelerator needs { Accelerator } { ... }
```

1. Tag every issued `DeviceId`, `PoolId`, `SurfaceId`, `DecoderId`, `EncoderId`, and `FilterId` using `encode_tagged_handle(backend, local_id)` (high 8 bits = `Backend.id()`, low 56 bits = non-zero backend-local handle or generation-tagged slot).
2. On `enumerate_devices()`, append this backend's devices to `Accelerator.enumerate_devices()?`.
3. On `open_device(spec)`, handle `spec.backend == <mine>` and forward all others inward.
4. On handle-taking operations, inspect `handle_backend(id.raw)` and forward unrecognized tags inward to `Accelerator`.
5. Stack layers over `Accelerator.None` and optionally wrap the outside in `Accelerator.Guarded(rlimits, climits)` to enforce `ResourceLimits` and `media.core.Limits` on every call and release invalid or over-limit backend-returned surfaces:

```blood
provide { media.hwaccel.Accelerator.None } {
    provide { media.hwaccel.Accelerator.Vaapi } {
        provide { media.hwaccel.Accelerator.Vulkan } {
            provide { media.hwaccel.Accelerator.Guarded(rlimits, climits) } {
                run_cli()?
            }
        }
    }
}
```

## Bitstream vs. stateless decode & framing BSFs

- **Bitstream decoders** (`VideoToolbox`, `Qsv`, `Amf`, `MediaFoundation`, `MediaCodec`, `V4l2M2m`, `Rkmpp`, `WebCodecs`): consume complete compressed `Packet` access units via `decoder_send_packet`. `VideoDecoderSession.open` inspects `CodecCap.framing` and calls `hw_required_framing_bsf` — if a backend requires `PacketFraming.AnnexB` and container extradata is length-prefixed (AVCC/HVCC/VVCC), it automatically initializes `h264_mp4toannexb`, `hevc_mp4toannexb`, or `vvc_mp4toannexb` via `BsfChain`.
- **Stateless decoders** (`Vaapi`, `D3d12va`, `D3d11va`, `Vulkan`, `V4l2Request`, `Vdpau`): accept parsed parameter buffers (`ParamKind` / `ParamBlob`), DPB `RefSurface` lists, and slice byte ranges via `decoder_submit_picture(decoder, PictureSubmit)`, reusing `blood-media`'s existing pure-Blood bitstream parsers in `media.video.{h264,hevc,vvc,av1,av2}` instead of linking C header parsers.
- **Zero-copy interop (`hwmap`):** Prefer `derive_device` + `map_surface` when two backends share a driver handle; otherwise use `export_surface` -> `ExternalSurfaceDesc` -> `import_surface`, honoring `SyncToken` (`wait_sync`) and storing raw OS pointers/fds strictly as opaque integer tokens outside `media.hwaccel`.
- **`SideData` preservation:** `VideoDecoderSession` attaches incoming packet `SideData` (ST 2086, CLLI, HDR10+, ST 2094-50, Dolby Vision RPU, captions) via `append_side_data_checked` so drivers that omit metadata cannot silently drop it; `upload_frame` and `download_frame` preserve `ColorDescriptor`, `Timestamp`, and `SideData` via `cpu_meta_to_surface` / `surface_to_cpu_frame`.

## Manifest templates for future backend packages

Concrete driver packages live in `pkg/media/hwaccel/<backend>/` (isolated from core `caps: []` packages). Because Blood's `Ffi` `Link` groups link settings by `common`, `macos`, `linux`, and `windows` (with `c_sources`, `include_dirs`, `c_flags`, `libs`, `lib_dirs`, `frameworks`, `ld_flags`):

### Linux VA-API / NVDEC / Vulkan / V4L2 / RKMPP (`pkg/media/hwaccel/vaapi/package.blood`)
```blood
Package {
    name: "media.hwaccel.vaapi"
    src: "."
    caps: [.Ffi]
    deps: [Dep { name: "media.core" }, Dep { name: "media.hwaccel" }]
    ffi: Ffi {
        symbols: ["bmedia_va_*"]
        link: Link {
            linux: LinkPlatform {
                c_sources: ["shim/va_shim.c"]
                libs: ["va", "va-drm", "drm"] // or dlopen at runtime to avoid hard SONAME dep
            }
        }
    }
}
```
- **NVDEC/NVENC:** `dlopen` `libnvcuvid.so.1` / `libnvidia-encode.so.1` (Linux) or `LoadLibraryW` `nvcuvid.dll` / `nvEncodeAPI64.dll` (Windows) so no CUDA SDK runtime is required at link time.
- **Vulkan Video:** `libs: ["vulkan"]` (or `vulkan-1` on Windows) + `VK_KHR_video_queue` function loading via `vkGetDeviceProcAddr`.
- **V4L2-M2M / V4L2-Request:** Linux `ioctl` shim over `/dev/video*` and `/dev/media*` (zero extra shared libraries).
- **RKMPP:** `libs: ["rockchip_mpp", "rga"]`.

### Windows D3D12VA / D3D11VA / MediaFoundation / AMF / QSV (`pkg/media/hwaccel/d3d12va/package.blood`)
```blood
Package {
    name: "media.hwaccel.d3d12va"
    src: "."
    caps: [.Ffi]
    deps: [Dep { name: "media.core" }, Dep { name: "media.hwaccel" }]
    ffi: Ffi {
        symbols: ["bmedia_d3d12_*"]
        link: Link {
            windows: LinkPlatform {
                c_sources: ["shim/d3d12_shim.c"]
                libs: ["d3d12", "dxgi"] // d3d11+dxgi for D3D11VA; mfplat+mfuuid for MediaFoundation
            }
        }
    }
}
```

### Android MediaCodec (`pkg/media/hwaccel/mediacodec/package.blood`)
```blood
Package {
    name: "media.hwaccel.mediacodec"
    src: "."
    caps: [.Ffi]
    deps: [Dep { name: "media.core" }, Dep { name: "media.hwaccel" }]
    ffi: Ffi {
        symbols: ["bmedia_mc_*"]
        link: Link {
            linux: LinkPlatform {
                c_sources: ["shim/mc_shim.c"]
                libs: ["mediandk", "android"]
            }
        }
    }
}
```

### Browser WebCodecs / WebGPU (`pkg/media/hwaccel/webcodecs/package.blood`)
Keep `media.cabi` strictly `0` host imports. A browser build that opts into WebCodecs/WebGPU links a separate wrapper package declaring its `extern "C"` host-import bridge symbols (`bmedia_wc_*` / `bmedia_wgpu_*`) and storing opaque JS object table IDs in `DeviceId`/`SurfaceId` (local 56-bit slot) and `ExternalSurfaceDesc.handle_bits`.

## CLI & C-ABI surface

- **CLI:**
  - `blood-media hwaccels [--target <os>] [--all] [--implemented] [--json]`
  - `-init_hw_device type[=alias][:selector[,k=v...]|@source]`
  - `-filter_hw_device alias`
  - Per-input: `-hwaccel <name|auto|none>`, `-hwaccel_device <sel|alias>`, `-hwaccel_output_format <fmt|keep|cpu>`, `-extra_hw_frames <N>`
  - Hardware-suffixed codecs: `-c:v h264_videotoolbox`, `-c:v hevc_nvenc`, `-c:v av1_vaapi`, etc.
  - Fallback & transfer control: `--hwaccel-fallback strict|next|cpu|next-then-cpu` (explicit backend defaults to `strict`; `-hwaccel auto` defaults to `next-then-cpu`), `--no-hw-implicit-transfer`
  - An unavailable or unsupported explicit backend exits with code `3` and suggests `--hwaccel-fallback cpu`.
- **C-ABI (`media.cabi`, additive v1, `0` wasm imports):**
  - `HWACCEL_*` constants matching `BACKEND_ID_*`
  - `bmedia_hwaccel_count`, `bmedia_hwaccel_id_from_name`, `bmedia_hwaccel_name`, `bmedia_hwaccel_list_json`, `bmedia_hwaccel_preferred_for_target`, `bmedia_hwaccel_parse_codec`

## Differential testing against pure-Blood CPU

Before promoting any backend's `SupportLevel` above `Planned`:
1. Wrap the backend in `Accelerator.Guarded(ResourceLimits.strict(), Limits.strict())` and verify zero leaked handles on normal exit, EOF, truncation, and oversized/malformed inputs.
2. Decode conformance streams with `transcode_with_hw` (and `DownloadCpu`) and compare bit-exact `framemd5` (or PSNR/SSIM tolerance for lossy/rounding-permitted profiles) against pure-Blood `transcode` and external oracles (`ffmpeg`, `dav1d`, `HM`, `VTM`).
3. Verify zero-copy `decode -> hw filter -> encode` keeps `uploads == 0` and `downloads == 0` while preserving `SideData` (`MasteringDisplay`, `ContentLightLevel`, `Hdr10Plus`, `DolbyVisionRpu`) and `ColorDescriptor`.
